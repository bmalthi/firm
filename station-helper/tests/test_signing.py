"""The local signing identity leaves no key material behind, however setup ends.

signing.py drives openssl and security; these tests stand in for both, so they run
without touching the owner's keychains.
"""

import hashlib
import importlib.util
import json
import shlex
import stat
import subprocess
from pathlib import Path

import pytest

SIGNING = Path(__file__).resolve().parents[1] / "signing.py"
LOGIN = "/Users/owner/Library/Keychains/login.keychain-db"


def load_signing():
    spec = importlib.util.spec_from_file_location("station_helper_signing", SIGNING)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Tools:
    """openssl and security as signing.py calls them, with an optional failing step."""

    def __init__(self, fail=None):
        self.fail = fail
        self.search_list = [LOGIN]
        self.calls = []

    def __call__(self, *argv, **kwargs):
        self.calls.append(argv)
        step = " ".join(argv[:2] if argv[0].endswith("openssl") else argv[1:2])
        if argv[1:2] == ("list-keychains",) and "-s" in argv:
            step = "list-keychains -s"
        if self.fail and step == self.fail:
            raise subprocess.CalledProcessError(1, argv, stderr=b"failed")
        option = dict(zip(argv, argv[1:], strict=False))
        if argv[1:2] == ("list-keychains",):
            if "-s" in argv:
                self.search_list = list(argv[argv.index("-s") + 1 :])
                return b""
            return " ".join(shlex.quote(path) for path in self.search_list).encode()
        if argv[0].endswith("openssl") and argv[1] == "req":
            Path(option["-keyout"]).write_text("PRIVATE KEY")
            Path(option["-out"]).write_text("CERTIFICATE")
        elif argv[0].endswith("openssl") and argv[1] == "pkcs12":
            Path(option["-out"]).write_bytes(b"P12 WITH KEY")
        elif argv[0].endswith("openssl") and argv[1] == "x509":
            return b"DER"
        elif argv[1] == "create-keychain":
            Path(argv[-1]).write_bytes(b"KEYCHAIN")
            # As macOS may, add the new keychain to the user's search list.
            self.search_list.append(argv[-1])
        return b""


@pytest.fixture
def signing():
    return load_signing()


def install(signing, monkeypatch, tools):
    monkeypatch.setattr(signing, "run", tools)
    return tools


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def test_create_keeps_the_key_only_in_the_keychain(signing, monkeypatch, tmp_path):
    tools = install(signing, monkeypatch, Tools())
    root = tmp_path / "signing"
    result = signing.create(root)
    assert sorted(path.name for path in root.iterdir()) == [
        "certificate.cnf", "certificate.pem", "helper.keychain-db", "identity.json",
    ]
    assert all(mode(path) == 0o600 for path in root.iterdir())
    assert mode(root) == 0o700
    assert result == {
        "identity": hashlib.sha1(b"DER").hexdigest().upper(),
        "keychain": str(root / "helper.keychain-db"),
        "certificate": str(root / "certificate.pem"),
        "trust_settings_changed": False,
    }
    assert json.loads((root / "identity.json").read_text()) == result
    assert tools.search_list == [LOGIN]


@pytest.mark.parametrize("step", ["/usr/bin/openssl pkcs12", "import", "set-key-partition-list"])
def test_failed_setup_still_removes_key_material(signing, monkeypatch, tmp_path, step):
    tools = install(signing, monkeypatch, Tools(fail=step))
    root = tmp_path / "signing"
    with pytest.raises(subprocess.CalledProcessError):
        signing.create(root)
    assert not (root / "private.pem").exists()
    assert not (root / "identity.p12").exists()
    assert all(mode(path) == 0o600 for path in root.iterdir())
    assert tools.search_list == [LOGIN]


def test_key_material_is_removed_before_the_search_list_is_restored(
    signing, monkeypatch, tmp_path
):
    # Restoring the search list can fail; it must not leave the key on disk when it does.
    tools = install(signing, monkeypatch, Tools(fail="list-keychains -s"))
    root = tmp_path / "signing"
    with pytest.raises(subprocess.CalledProcessError):
        signing.create(root)
    assert not (root / "private.pem").exists()
    assert not (root / "identity.p12").exists()
    assert tools.calls[-1][1:2] == ("list-keychains",)


def test_create_never_replaces_an_identity(signing, monkeypatch, tmp_path):
    tools = install(signing, monkeypatch, Tools())
    root = tmp_path / "signing"
    root.mkdir()
    with pytest.raises(ValueError, match="existing identities are never replaced"):
        signing.create(root)
    (tmp_path / "link").symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="existing identities are never replaced"):
        signing.create(tmp_path / "link")
    assert tools.calls == []


def test_unlock_requires_owner_only_files(signing, monkeypatch, tmp_path):
    tools = install(signing, monkeypatch, Tools())
    root = tmp_path / "signing"
    root.mkdir(mode=0o700)
    keychain = root / "helper.keychain-db"
    keychain.write_bytes(b"KEYCHAIN")
    keychain.chmod(0o600)
    assert signing.unlock(root) == {"unlocked": str(keychain)}
    assert tools.calls == [
        ("/usr/bin/security", "unlock-keychain", "-p", signing.LOCAL_PASSWORD, str(keychain))
    ]
    keychain.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only regular file"):
        signing.unlock(root)
    keychain.unlink()
    keychain.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="owner-only regular file"):
        signing.unlock(root)
    root.chmod(0o755)
    with pytest.raises(ValueError, match="Signing directory must be owner-only"):
        signing.unlock(root)
    assert len(tools.calls) == 1
