"""The firm directory value: one rule for the root, durable/ and locks/, the name of its
sandbox configuration, and the default firm ID."""

import itertools
import os
import stat

import pytest

from firm_sandbox import RequestRefused, host_paths
from firm_sandbox.firm_paths import (
    FirmDirectory,
    UnsafeFirmDirectory,
    config_file,
    default_firm_id,
    firm_identifier,
    holds_durable_entry,
)
from firm_sandbox.models import Config


def _state(root):
    """Every entry under ``root`` with its mode and modification time, links unfollowed."""
    entries = {}
    for directory, names, files in os.walk(root):
        for name in (".", *names, *files):
            info = os.lstat(os.path.join(directory, name))
            entries[os.path.join(directory, name)] = (info.st_mode, info.st_mtime_ns)
    return entries


def test_a_firm_without_durable_state_yet_is_valid_and_untouched(tmp_path):
    firm = FirmDirectory(tmp_path)
    assert firm.root == tmp_path.resolve()
    assert firm.durable == tmp_path.resolve() / "durable"
    assert firm.database == firm.durable / "firm.sqlite3"
    assert firm.locks == tmp_path.resolve() / "locks"
    assert firm.config == tmp_path.resolve() / "sandbox.toml"
    assert not firm.durable.exists() and not firm.locks.exists()


def test_a_firm_not_yet_held_names_the_same_configuration_without_any_check(tmp_path):
    shared = tmp_path / "not-yet-a-firm"
    assert config_file(shared) == shared / "sandbox.toml" and not shared.exists()
    shared.mkdir(mode=0o777)
    shared.chmod(0o777)
    assert config_file(shared) == shared / "sandbox.toml"
    shared.chmod(0o700)
    assert FirmDirectory(shared).config == config_file(shared).resolve()


def test_the_sandbox_configuration_names_the_same_layout(tmp_path):
    firm = FirmDirectory(tmp_path)
    firm.config.write_text('[firm]\nid = "demo"\n')
    config = Config.load(firm)
    assert (config.root, config.durable, config.locks) == (firm.root, firm.durable, firm.locks)


def test_the_firm_root_is_the_directory_never_a_linked_configurations_target(tmp_path):
    """The owner may keep sandbox.toml elsewhere and link it in: the firm stays where it
    was checked, and nothing goes beside the file the link names."""
    kept = tmp_path / "dotfiles"
    kept.mkdir(mode=0o700)
    (kept / "sandbox.toml").write_text('[firm]\nid = "alpha"\n')
    firm = FirmDirectory(tmp_path / "alpha", create=True)
    firm.config.symlink_to(kept / "sandbox.toml")
    config = Config.load(firm)
    assert (config.root, config.firm_id) == (firm.root, "alpha")
    elsewhere = tmp_path / "elsewhere.toml"
    elsewhere.write_text('[firm]\nid = "alpha"\n')
    assert Config.load(firm, elsewhere).root == firm.root
    assert [path.name for path in kept.iterdir()] == ["sandbox.toml"]


def test_create_makes_the_root_durable_and_locks_owner_only(tmp_path):
    firm = FirmDirectory(tmp_path / "new" / "firm", create=True)
    for path in (firm.root.parent, firm.root, firm.durable, firm.locks):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert FirmDirectory(firm.root).root == firm.root  # And it then passes as it is.


def test_a_durable_entry_of_any_kind_is_seen_without_following_it(tmp_path):
    assert not holds_durable_entry(tmp_path)
    (tmp_path / "durable").symlink_to(tmp_path / "missing", target_is_directory=True)
    assert holds_durable_entry(tmp_path)
    assert not (tmp_path / "missing").exists()


def test_a_missing_firm_directory_is_refused_without_create(tmp_path):
    with pytest.raises(UnsafeFirmDirectory, match="Firm directory must be a real") as error:
        FirmDirectory(tmp_path / "absent")
    assert error.value.path == tmp_path / "absent"
    assert not (tmp_path / "absent").exists()


def test_a_refused_firm_directory_is_the_owners_refusal_not_a_bad_argument(tmp_path):
    """Callers catch the sandbox's refusal kind, as for any other unsafe host directory;
    a ValueError stays a programming error."""
    with pytest.raises(RequestRefused) as error:
        FirmDirectory(tmp_path / "absent")
    assert isinstance(error.value, UnsafeFirmDirectory)
    assert not isinstance(error.value, ValueError)


SHARED_BITS = (0o040, 0o020, 0o010, 0o004, 0o002, 0o001, 0o077, 0o055)
KINDS = [
    "symlink", "dangling-symlink", "file", "fifo",
    *(f"mode-{bits:03o}" for bits in SHARED_BITS),
]


@pytest.mark.parametrize(
    ("target", "kind", "create"),
    list(itertools.product(["firm", "durable", "locks"], KINDS, [False, True])),
)
def test_hostile_roots_durables_and_locks_are_refused_and_left_as_they_are(
    tmp_path, target, kind, create
):
    """Every way a firm root, durable/ or locks/ can be substituted or shared, with and
    without ``create``: refused with the owner's action, and nothing changed or written
    anywhere."""
    firm = tmp_path / "firm"
    firm.mkdir(mode=0o700)
    if target == "locks":
        (firm / "durable").mkdir(mode=0o700)
    path = firm if target == "firm" else firm / target
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o755)
    if target == "firm" and kind in {"symlink", "dangling-symlink", "file", "fifo"}:
        firm.rmdir()
    if kind == "symlink":
        path.symlink_to(elsewhere, target_is_directory=True)
    elif kind == "dangling-symlink":
        path.symlink_to(tmp_path / "missing", target_is_directory=True)
    elif kind == "file":
        path.write_text("")
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir(mode=0o700, exist_ok=True)
        path.chmod(0o700 | int(kind.removeprefix("mode-"), 8))
    before = _state(tmp_path)
    label = {"firm": "Firm directory", "durable": "Firm durable directory",
             "locks": "Firm lock directory"}[target]
    with pytest.raises(UnsafeFirmDirectory) as error:
        FirmDirectory(firm, create=create)
    assert str(error.value).startswith(f"{label} must be a real, private, owner-only directory")
    assert error.value.path == path
    assert f"chmod 700 {path}" in error.value.action
    assert _state(tmp_path) == before


@pytest.mark.parametrize("create", [False, True])
def test_a_directory_of_another_user_is_refused(tmp_path, monkeypatch, create):
    other = tmp_path.stat().st_uid + 1
    monkeypatch.setattr(host_paths.os, "getuid", lambda: other)
    with pytest.raises(UnsafeFirmDirectory, match="owner-only"):
        FirmDirectory(tmp_path, create=create)
    monkeypatch.undo()
    assert not (tmp_path / "durable").exists()


def test_the_default_firm_id_is_the_lower_cased_directory_name(tmp_path):
    assert default_firm_id(tmp_path / "Weekly-Planner") == "weekly-planner"
    assert default_firm_id(tmp_path / "2026-10-31_demo-firm") == "2026-10-31_demo-firm"
    assert default_firm_id(tmp_path / "Demo" / "..") == default_firm_id(tmp_path)
    assert FirmDirectory(tmp_path / "Demo", create=True).default_firm_id == "demo"


@pytest.mark.parametrize(
    "name", ["My Firm", "firm.v2", "a--b", "-a", "a_", "x" * 65, "café", "a b", "ﬁrm"]
)
def test_a_name_that_cannot_be_an_id_gives_the_refusal_never_an_id(tmp_path, name):
    with pytest.raises(ValueError, match="cannot be used as a firm ID") as error:
        default_firm_id(tmp_path / name)
    assert repr(name) in str(error.value)


def test_the_default_id_and_the_loader_share_one_grammar(tmp_path):
    for name in ("a", "a-b_c", "x" * 64, "2026", "My-Firm", "x" * 65, "a.b", "a--b", "A_"):
        try:
            expected = firm_identifier(name.lower())
        except ValueError:
            with pytest.raises(ValueError, match="cannot be used as a firm ID"):
                default_firm_id(tmp_path / name)
        else:
            assert default_firm_id(tmp_path / name) == expected
