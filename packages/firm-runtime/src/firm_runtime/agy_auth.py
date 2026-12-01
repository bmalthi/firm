"""Native subscription credentials and private, host-owned AGY profiles."""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from firm_sandbox.host_paths import UnsafeDirectory, atomic_write_bytes, private_directory

from .credential_files import failure as credential_failure
from .credential_files import read_private_credential
from .provider_contract import ProviderSetupError

TOKEN_PATH = Path(".gemini/antigravity-cli/antigravity-oauth-token")
# Native tokens are read once and last about an hour; start with nearly a full token.
RENEWAL_MARGIN = 50 * 60
RENEWAL_TIMEOUT = 30
KEYCHAIN_SANDBOX = '(version 1)(allow default)(deny process-exec (literal "/usr/bin/security"))'


def failure(code, *, transient=False):
    return ProviderSetupError(
        category="transient" if transient else "auth",
        code=code,
        message="AGY subscription credentials require native renewal or isolated login",
    )


def access_projection(document):
    """Allowlist the native token envelope; renewal authority stays on the host."""
    if not isinstance(document, dict) or not isinstance(document.get("token"), dict):
        raise failure("credential_invalid")
    token, method = document["token"], document.get("auth_method")
    if not isinstance(method, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", method):
        raise failure("credential_invalid")
    access, expiry = token.get("access_token"), token.get("expiry")
    if (
        not isinstance(access, str)
        or not access.strip()
        or token.get("token_type") != "Bearer"
        or not isinstance(expiry, str)
    ):
        raise failure("credential_invalid")
    try:
        timestamp = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError
        expires_at = timestamp.timestamp()
    except (ValueError, OverflowError, OSError):
        raise failure("credential_invalid_expiry") from None
    projected = {
        "access_token": access,
        "token_type": "Bearer",
        "expiry": expiry,
        "refresh_token": "",
    }
    if "expires_in" in token:
        lifetime = token["expires_in"]
        if type(lifetime) is not int or lifetime < 0:
            raise failure("credential_invalid_expiry")
        projected["expires_in"] = lifetime
    return {
        "kind": "agy-access",
        "data": {"auth_method": method, "token": projected},
        "expires_at": expires_at,
    }


def _private(path, *, create):
    """``host_paths.private_directory`` for one profile directory, as setup errors."""
    try:
        exists = private_directory(path, create=create)
    except UnsafeDirectory:
        raise failure("credential_profile_invalid") from None
    except OSError:
        raise failure("credential_profile_unreadable") from None
    if not exists:
        raise failure("credential_profile_unreadable")


def _holds_home(directory):
    """Whether the owner's HOME is ``directory`` or inside it, compared by directory
    identity, so no other spelling of HOME (case, a firmlink) can pass for another."""
    try:
        target = os.stat(directory)
    except FileNotFoundError:
        return False
    except OSError:
        raise failure("credential_profile_unreadable") from None
    home = Path.home().resolve()
    for candidate in (home, *home.parents):
        try:
            if os.path.samestat(os.stat(candidate), target):
                return True
        except OSError:
            continue
    return False


def _layout(auth_file):
    """The token path and its dedicated profile home.

    The profile's own directory, the home's parent, must be private, so it must not be
    or contain the user's HOME.
    """
    path = Path(auth_file).expanduser()
    if len(path.parents) < 3:
        raise failure("credential_profile_invalid")
    home = path.parents[2]
    if not path.is_absolute() or path != home / TOKEN_PATH or home.name != "home":
        raise failure("credential_profile_invalid")
    if _holds_home(home.parent):
        raise failure("credential_profile_invalid")
    return path, home


def profile_home(auth_file):
    """Require the dedicated native layout, never the user's ordinary HOME.

    Every directory down to the token is checked unfollowed and never changed: each
    must already be a private directory of this user. No ordinary AGY state is read.
    """
    path, home = _layout(auth_file)
    for directory in (home.parent, home, home / ".gemini", path.parent):
        _private(directory, create=False)
    return home


def environment(home):
    """Equivalent to env -i: no inherited keys, cloud routing, or keyring env."""
    result = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
    }
    result["USER"] = result["LOGNAME"] = pwd.getpwuid(os.getuid()).pw_name
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR"):
        path = home / key.lower()
        _private(path, create=True)
        result[key] = str(path)
    return result


def prepare_profile(auth_file):
    path, home = _layout(auth_file)
    # The credential area's ancestors may be ordinary owner directories. Every
    # directory inside the dedicated profile is private and cannot be a symlink: Firm
    # makes those that are missing, ancestors included, and refuses, never changes,
    # those that exist.
    for directory in (home.parent, home, home / ".gemini", path.parent, home / ".gemini/config"):
        _private(directory, create=True)
    for relative, value in (
        (".gemini/antigravity-cli/settings.json", {"useG1Credits": False}),
        (".gemini/config/config.json", {"userSettings": {"useAiCredits": False}}),
    ):
        target = home / relative
        document = {}
        if target.exists() or target.is_symlink():
            try:
                document = json.loads(read_private_credential(target, "AGY settings"))
            except ProviderSetupError:
                raise
            except (ValueError, RecursionError):
                raise failure("credential_profile_settings_changed") from None
            if not isinstance(document, dict):
                raise failure("credential_profile_settings_changed")
        # Native models rewrites this file; own only billing keys, preserving native settings.
        if "userSettings" in value:
            settings = document.setdefault("userSettings", {})
            if not isinstance(settings, dict):
                raise failure("credential_profile_settings_changed")
            settings.update(value["userSettings"])
        else:
            document.update(value)
        atomic_write_bytes(target, json.dumps(document).encode())
    return home


def native_command():
    executable = shutil.which("agy")
    if not executable:
        raise failure("credential_native_cli_missing")
    return executable


def host_argv(arguments, *, executable=None):
    """Keep native file fallback without allowing macOS Keychain access or UI."""
    command = [executable or native_command(), *arguments]
    if sys.platform != "darwin":
        return command
    sandbox = "/usr/bin/sandbox-exec"
    if not os.access(sandbox, os.X_OK):
        raise ProviderSetupError(
            category="auth",
            code="credential_sandbox_missing",
            message="AGY host login and renewal require /usr/bin/sandbox-exec on macOS",
        )
    return [sandbox, "-p", KEYCHAIN_SANDBOX, *command]


def read_native(auth_file):
    """Native writes may be incomplete; classify decoding as retryable, never prose."""
    profile_home(auth_file)
    raw = read_private_credential(Path(auth_file), "AGY")
    try:
        document = json.loads(raw)
        access_projection(document)
    except ProviderSetupError:
        # A complete document that is not a valid token stays an authentication failure.
        raise
    except (ValueError, TypeError, RecursionError):
        raise failure("credential_read_unavailable", transient=True) from None
    return raw, document


def _wait_native(process):
    # Keep the leader unreaped until helpers are killed: its PID cannot be reused.
    try:
        deadline = time.monotonic() + RENEWAL_TIMEOUT
        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("agy models", RENEWAL_TIMEOUT)
            time.sleep(0.05)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin returns EPERM for a group containing only zombies. Keep the
            # leader unreaped while checking; never ignore a live helper's denial.
            if sys.platform != "darwin":
                raise
            states = subprocess.check_output(
                ["/bin/ps", "-g", str(process.pid), "-o", "stat="],
                text=True, stderr=subprocess.DEVNULL, timeout=5,
            ).split()
            if not states or any(not state.startswith("Z") for state in states):
                raise
        process.wait()
    return process.returncode


def renew(auth_file, *, executable=None):
    """Native non-inference renewal. Caller holds the account credential lock."""
    command = host_argv(["models"], executable=executable)
    home = prepare_profile(auth_file)
    try:
        process = subprocess.Popen(
            command,
            env=environment(home), cwd=home,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True, umask=0o077,
        )
        if _wait_native(process) != 0:
            raise failure("credential_refresh_unavailable", transient=True)
        return read_native(auth_file)[1]
    except ProviderSetupError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise failure("credential_refresh_unavailable", transient=True) from None
    finally:
        prepare_profile(auth_file)


FORCED_EXPIRY = "2000-01-01T00:00:00Z"


def _expiry_backup(auth_file):
    return Path(auth_file).with_name(".firm-agy-expiry-backup")


def restore_expiry(auth_file, *, replace):
    """Recover an interrupted metadata edit before another locked credential read."""
    backup = _expiry_backup(auth_file)
    if not backup.exists() and not backup.is_symlink():
        return
    try:
        saved = json.loads(read_private_credential(backup, "AGY expiry backup"))
        raw, document = read_native(auth_file)
        token = document["token"]
        if token["expiry"] == FORCED_EXPIRY and token["access_token"] == saved["access_token"]:
            restored = {**document, "token": {**token, "expiry": saved["expiry"]}}
            access_projection(restored)
            if not replace(raw, restored):
                raise failure("credential_refresh_conflict", transient=True)
        backup.unlink()
    except ProviderSetupError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise failure("credential_restore_unavailable", transient=True) from None


def force_renew(auth_file, *, replace):
    """Expire only native cache metadata, under the caller's credential lock."""
    restore_expiry(auth_file, replace=replace)
    raw, original = read_native(auth_file)
    prior = access_projection(original)
    backup = _expiry_backup(auth_file)
    atomic_write_bytes(
        backup,
        json.dumps({key: original["token"][key] for key in ("access_token", "expiry")}).encode(),
    )
    cached = {**original, "token": {**original["token"], "expiry": FORCED_EXPIRY}}
    # Native models otherwise renews only inside 300s. expires_in is unchanged.
    try:
        if not replace(raw, cached):
            raise failure("credential_refresh_conflict", transient=True)
        renewed = renew(auth_file)
        if access_projection(renewed)["expires_at"] <= prior["expires_at"]:
            raise failure("credential_refresh_invalid", transient=True)
        return renewed
    except ProviderSetupError:
        raise
    except (OSError, ValueError):
        raise failure("credential_refresh_unavailable", transient=True) from None
    finally:
        # The backup also survives SIGKILL and is restored on the next locked pass.
        restore_expiry(auth_file, replace=replace)


def read_auth(path):
    profile_home(path)
    return read_private_credential(path, "AGY")


def project(raw):
    try:
        text = raw.decode() if isinstance(raw, bytes) else raw
        document = json.loads(text)
        if not isinstance(document, dict):
            raise ValueError
    except (UnicodeError, ValueError, AttributeError, TypeError):
        raise credential_failure("credential_invalid") from None
    return access_projection(document)


def snapshot(files, force, *, margin, clock, refresh):
    """Native renewal and interrupted-write recovery, independent of HTTP refresh."""
    profile_home(files.path)
    try:
        raw, document = read_native(files.path)
        snapshot = access_projection(document)
    except ProviderSetupError:
        pass  # A native mid-write gets a second read under the renewal lock.
    else:
        backup = _expiry_backup(files.path)
        if (not force and not backup.exists() and not backup.is_symlink()
                and (margin is None or snapshot["expires_at"] >= clock() + margin)):
            return snapshot
    with files.locked():
        restore_expiry(files.path, replace=files.replace)
        for _ in range(3):
            raw, document = read_native(files.path)
            current = access_projection(document)
            if not force and (margin is None or current["expires_at"] >= clock() + margin):
                return current
            try:
                renewed = force_renew(files.path, replace=files.replace)
            except (ProviderSetupError, OSError) as exc:
                if isinstance(exc, OSError):
                    exc = credential_failure("credential_persist_unavailable", transient=True)
                if read_native(files.path)[1] != document:
                    force = False
                    continue
                # Native CLI has no structured HTTP rejection; do not infer from prose.
                if exc.category == "transient":
                    # A forced renewal replaces a token the provider refused: never
                    # hand that same token back because it still looks fresh.
                    if not force and current["expires_at"] > clock() + 300:
                        return current
                    if current["expires_at"] <= clock():
                        raise credential_failure("credential_refresh_rejected") from None
                raise exc from None
            native, native_document = read_native(files.path)
            if native_document != renewed:
                force = False
                continue
            result = project(native)
            if result["expires_at"] <= clock():
                raise credential_failure("credential_refresh_invalid", transient=True)
            try:
                if files.replace(native, renewed):
                    return result
            except OSError:
                raise credential_failure("credential_persist_unavailable", transient=True) from None
            force = False
    raise credential_failure("credential_refresh_conflict", transient=True)
