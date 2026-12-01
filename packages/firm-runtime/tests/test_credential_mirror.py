import io
import json
import os
import urllib.error
import urllib.request

import pytest

from firm_runtime.guest.credential_mirror import CredentialMirror, MirrorUnavailable


class Reply(io.BytesIO):
    """The host's 200 answer, as urllib hands it over."""

    status = 200


def test_mirror_updates_atomically_and_retains_access_on_transport_failure(tmp_path, monkeypatch):
    path = tmp_path / "auth.json"
    value = {"kind": "codex-json", "data": {"tokens": {"access_token": "first"}}}

    class Opener:
        def open(self, request, timeout):
            assert request.get_header("Authorization") == "Bearer credential-token"
            return Reply(json.dumps(value).encode())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: Opener())
    mirror = CredentialMirror(path, url="http://firm.test/credentials", token="credential-token")
    mirror.refresh()
    assert json.loads(path.read_bytes())["tokens"]["access_token"] == "first"
    assert path.stat().st_mode & 0o777 == 0o600
    value["data"]["tokens"]["access_token"] = "second"
    mirror.refresh()
    assert json.loads(path.read_bytes())["tokens"]["access_token"] == "second"
    before = path.read_bytes()
    monkeypatch.setattr(
        Opener, "open", lambda *_a, **_k: (_ for _ in ()).throw(OSError("private response"))
    )
    with pytest.raises(MirrorUnavailable):
        mirror.__enter__()
    assert path.read_bytes() == before


def test_mirror_writes_setup_token_into_given_env_and_polls_only_when_asked(
    tmp_path, monkeypatch
):
    class Opener:
        def open(self, request, timeout):
            return Reply(json.dumps({"kind": "oauth-token", "data": "fresh"}).encode())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: Opener())
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    child_env = {"PATH": "/usr/bin"}
    mirror = CredentialMirror(
        tmp_path / "auth", url="http://firm.test/credentials", token="run",
        env=child_env, start_polling=False, interval=3600,
    )
    with mirror:
        assert child_env == {"PATH": "/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "fresh"}
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
        assert mirror.thread is None
        mirror.start_polling()
        thread = mirror.thread
        mirror.start_polling()
        assert mirror.thread is thread and thread.is_alive()
    assert not thread.is_alive()


def test_renewable_claude_credentials_replace_a_staged_setup_token(tmp_path, monkeypatch):
    document = {"claudeAiOauth": {"accessToken": "fresh"}}

    class Opener:
        def open(self, request, timeout):
            return Reply(json.dumps({"kind": "credentials-json", "data": document}).encode())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: Opener())
    # Staged as a setup token; the owner switched the account to renewable login since.
    child_env = {"PATH": "/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "stale"}
    path = tmp_path / ".credentials.json"
    with CredentialMirror(path, url="http://firm.test/credentials", token="run",
                          env=child_env, start_polling=False):
        assert child_env == {"PATH": "/usr/bin"}
        assert json.loads(path.read_bytes()) == document


def test_mirror_auth_failure_emits_only_safe_code(tmp_path, monkeypatch, capsys):
    mirror = CredentialMirror(tmp_path / "auth", url="http://firm.test/credentials", token="secret")

    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                "private-url", 403, "private response", {}, io.BytesIO(b'{"private": 1}')
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: Opener())
    with pytest.raises(MirrorUnavailable) as raised:
        mirror.__enter__()
    assert raised.value.code == "authentication_failed"
    output = capsys.readouterr().out
    assert json.loads(output) == {"type": "error", "error": {"code": "authentication_failed"}}


@pytest.mark.parametrize("reply", [
    b"[]", b'{"kind": "codex-json"}', b'{"kind": "codex-json", "data": []}',
    b'{"kind": "oauth-token", "data": {}}', b'{"kind": "oauth-token", "data": ""}',
    b'{"kind": "elsewhere", "data": {}}', b'{"kind": [], "data": {}}',
    b'{"kind": "codex-json", "data": {"a": NaN}}', b'{"kind": "codex-json", "kind": "x"}',
    b'{"kind": "agy-access", "data": {"auth_method": "x", "token": []}}',
    b"[" * 5000 + b"]" * 5000, b"not json", b"\xff",
])
def test_a_reply_that_is_not_a_credential_is_unavailable_and_keeps_the_last(
    tmp_path, monkeypatch, reply
):
    path = tmp_path / "auth.json"
    path.write_bytes(b"kept")

    class Opener:
        def open(self, request, timeout):
            return Reply(reply)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: Opener())
    mirror = CredentialMirror(path, url="http://firm.test/credentials", token="run", env={})
    with pytest.raises(MirrorUnavailable):
        mirror.refresh()
    assert path.read_bytes() == b"kept" and mirror.env == {}


@pytest.mark.parametrize("provider,document", [
    ("claude", "setup-token"),
    ("claude", {"claudeAiOauth": {"accessToken": "access", "refreshToken": "host-secret",
                                 "expiresAt": 4102444800000, "scopes": ["user:inference"]}}),
    ("codex", {"tokens": {"access_token": "access", "refresh_token": "host-secret",
                          "account_id": "account"}, "auth_mode": "chatgpt"}),
    ("codex", {"OPENAI_API_KEY": "api-key", "tokens": {"refresh_token": "host-secret"}}),
    ("agy", {"auth_method": "oauth-personal", "email": "host-identity", "token": {
        "access_token": "access", "refresh_token": "host-secret", "token_type": "Bearer",
        "expiry": "2100-01-01T00:00:00Z", "expires_in": 3600}}),
])
def test_real_backend_projection_delivered_by_copied_standalone_assets(
    tmp_path, provider, document
):
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    from firm_runtime import agy_auth
    from firm_runtime.credential_store import CredentialStore
    from firm_runtime.guest import credential_mirror, support_files

    source = Path(credential_mirror.__file__).parent
    guest = tmp_path / "guest"
    guest.mkdir()
    for name in ("credential_mirror", "claude_launch", "codex_launch", "agy_launch", "llm_cli"):
        shutil.copyfile(source / f"{name}.py", guest / f"{name}.py")
    # Staged under their credential names, beside the launchers that load them by path.
    for name, data in support_files().items():
        (guest / name).write_bytes(data)
    auth = (tmp_path / "profile/home" / agy_auth.TOKEN_PATH if provider == "agy"
            else tmp_path / "host-auth")
    store = CredentialStore(provider, auth)
    raw = document.encode() if isinstance(document, str) else json.dumps(document).encode()
    store.save(raw)
    snapshot = store.snapshot(margin=None)
    assert set(snapshot) == {"kind", "data", "expires_at"}
    assert "host-secret" not in json.dumps(snapshot)
    assert "host-identity" not in json.dumps(snapshot)
    script = '''import importlib.abc, io, json, os, runpy, sys
from pathlib import Path
class RefuseHost(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] in ("firm_runtime", "firm_sandbox"):
            raise AssertionError("guest imported host package")
sys.meta_path.insert(0, RefuseHost())
root = Path(sys.argv[1])
for name in ("claude_launch", "codex_launch", "agy_launch", "llm_cli"):
    runpy.run_path(str(root / (name + ".py")))
mirror = runpy.run_path(str(root / "credential_mirror.py"))
snapshot = json.load(sys.stdin)
class Reply(io.BytesIO):
    status = 200
class Opener:
    def open(self, request, timeout):
        assert request.get_header("Authorization") == "Bearer guest-token"
        return Reply(json.dumps(snapshot).encode())
import urllib.request
urllib.request.build_opener = lambda *_: Opener()
path = root / "auth"
mirror["CredentialMirror"](path, url="http://firm.test/credentials", token="guest-token").refresh()
if snapshot["kind"] == "oauth-token":
    print(json.dumps(os.environ["CLAUDE_CODE_OAUTH_TOKEN"]))
else:
    assert path.stat().st_mode & 0o777 == 0o600
    print(path.read_text())
assert not any(name.partition(".")[0] in ("firm_runtime", "firm_sandbox") for name in sys.modules)
'''
    result = subprocess.run([sys.executable, "-I", "-S", "-c", script, str(guest)],
                            input=json.dumps(snapshot), text=True, capture_output=True,
                            cwd=guest, check=True, timeout=10)
    assert json.loads(result.stdout) == snapshot["data"]
