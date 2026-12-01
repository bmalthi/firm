from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Sequence
from pathlib import Path

import yaml

from .errors import SandboxUnavailable
from .host_paths import atomic_write_text, read_private_text


def resize_instance(instance: Path, cpus: int, memory_gib: int) -> None:
    """Write new CPU and memory settings into a stopped Lima instance's definition.

    Only these two keys change, so the guest keeps its disk, identity and boot
    policy; the caller owns the record that says what the VM was created with. A
    definition that is not the owner's is refused as it is (``UnsafePrivateFile``, a
    ``RequestRefused``); one Lima cannot have written is ``SandboxUnavailable``.
    """
    definition = instance / "lima.yaml"
    try:
        config = yaml.safe_load(read_private_text(definition))
    except yaml.YAMLError as exc:
        raise SandboxUnavailable(f"Unreadable Lima instance definition: {exc}") from exc
    if not isinstance(config, dict):
        raise SandboxUnavailable("Lima instance definition is not a mapping")
    config.update(cpus=cpus, memory=f"{memory_gib}GiB")
    atomic_write_text(definition, yaml.safe_dump(config, sort_keys=False))


def mac_sudo_command(*argv: str) -> str:
    """Build a Mac guest sudo command using the control account's private password file.

    sudo is named by its absolute path, so the control account's PATH never picks it.
    sudo reads the password from the file on its stdin, and would hand that open file
    to the command as its own stdin: anything the command starts, a station's Homebrew
    included, could rewind it and read the password. So the command is started by a
    shell that first puts /dev/null there.
    """
    command = shlex.join(["/usr/bin/sudo", "-k", "-S", "-p", "",
                          "/bin/sh", "-c", 'exec "$@" 0</dev/null', "sh", *argv])
    return command + " < /Users/firmvm/password"


def parse_lima_list(raw: bytes | str) -> list[dict]:
    """Decode Lima's object, array, or newline-delimited JSON list response.

    Lima describes instances from the owner's own files, never from a guest, so its
    output is owner-trusted and needs no untrusted-JSON decoder. A listing that is not
    one or more instance records is ``SandboxUnavailable``: the host's Lima did not
    answer with one.
    """
    try:
        if isinstance(raw, bytes):
            raw = raw.decode(errors="strict")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = [json.loads(line) for line in raw.splitlines() if line.strip()]
    except ValueError as exc:
        raise SandboxUnavailable(
            f"Lima's instance listing is not JSON ({exc}); check `limactl list --json`"
        ) from exc
    rows = value if isinstance(value, list) else [value]
    if not rows or any(not isinstance(row, dict) for row in rows):
        raise SandboxUnavailable(
            "Lima's instance listing holds no instance records; check `limactl list --json`"
        )
    return rows


def lima_status(row: dict) -> str:
    """Map a ``parse_lima_list`` row's status to ``"running"``, ``"stopped"``, or its raw text.

    Lima's status casing is not a contract callers should depend on, so the two
    recognized states are normalized; any other status (Broken, Installing,
    Unknown, ...) is returned unchanged for the caller to report or raise on.
    """
    status = str(row.get("status", ""))
    lowered = status.lower()
    if lowered in ("running", "stopped"):
        return lowered
    return status


class CommandError(SandboxUnavailable):
    """A host command the sandbox ran (Lima, ssh, a guest shell) exited with a failure."""


class VMStateError(SandboxUnavailable):
    """Lima reports an instance that needs recovery before normal operation."""

    def __init__(self, status):
        self.status = status
        super().__init__(f"VM state needs recovery: {status}")


class Commands:
    def __init__(self, env: dict[str, str]):
        self.env = env

    def run(
        self,
        argv: Sequence[str],
        *,
        input: bytes | None = None,
        check: bool = True,
        timeout: float | None = 120,
        merge_output: bool = False,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        """Run ``argv`` in this runner's environment, with ``env`` added for this one call."""
        result = subprocess.run(
            list(argv),
            input=input,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_output else subprocess.PIPE,
            env={**self.env, **env} if env else self.env,
            timeout=timeout,
        )
        if check and result.returncode:
            # Never include stdin or the complete command: both can contain credentials.
            # Merged, the diagnostics are in stdout and stderr is None.
            output = result.stdout if merge_output else result.stderr
            detail = (output or b"").decode(errors="replace").strip()
            raise CommandError(f"{argv[0]} failed ({result.returncode}): {detail}")
        return result
