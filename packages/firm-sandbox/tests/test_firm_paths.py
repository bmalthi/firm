"""The firm directory and its durable directory must be the owner's real directories."""

import pytest

from firm_sandbox.firm_paths import validate_firm_directories


def test_a_firm_without_durable_state_yet_is_valid(tmp_path):
    assert validate_firm_directories(tmp_path) is False
    (tmp_path / "durable").mkdir(mode=0o700)
    assert validate_firm_directories(tmp_path) is True


def test_a_missing_firm_directory_is_refused(tmp_path):
    with pytest.raises(ValueError, match="Firm directory must be a real"):
        validate_firm_directories(tmp_path / "absent")


@pytest.mark.parametrize("target", ["firm", "durable"])
@pytest.mark.parametrize("kind", ["symlink", "file", "group-writable", "world-writable"])
def test_a_substituted_or_shared_directory_is_refused(tmp_path, target, kind):
    firm = tmp_path / "firm"
    firm.mkdir(mode=0o700)
    path = firm if target == "firm" else firm / "durable"
    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    if kind == "symlink":
        if target == "firm":
            firm.rmdir()
        path.symlink_to(real)
    elif kind == "file":
        if target == "firm":
            firm.rmdir()
        path.write_text("")
    else:
        path.mkdir(exist_ok=True)
        path.chmod(0o770 if kind == "group-writable" else 0o707)
    label = "Firm directory" if target == "firm" else "Firm durable directory"
    with pytest.raises(ValueError, match=f"{label} must be a real, owner-controlled directory"):
        validate_firm_directories(firm)
    assert list(real.iterdir()) == []  # Nothing was written through the link.


def test_a_directory_of_another_user_is_refused(tmp_path, monkeypatch):
    from firm_sandbox import firm_paths

    monkeypatch.setattr(firm_paths.os, "getuid", lambda: tmp_path.stat().st_uid + 1)
    with pytest.raises(ValueError, match="owner-controlled"):
        validate_firm_directories(tmp_path)
