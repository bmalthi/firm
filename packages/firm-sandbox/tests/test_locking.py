"""Host locks: owner-only files, never through a link, one lock per directory however named."""

import errno

import pytest

from firm_sandbox.locking import LockBusy, lifecycle_locked, locked


def test_a_lock_file_is_created_owner_only(tmp_path):
    locks = tmp_path / "locks"
    with locked(locks, "events"):
        pass
    assert locks.stat().st_mode & 0o777 == 0o700
    assert (locks / "events").stat().st_mode & 0o777 == 0o600


def test_a_lock_name_that_is_a_link_is_refused(tmp_path):
    locks = tmp_path / "locks"
    locks.mkdir(mode=0o700)
    target = tmp_path / "owner-file"
    target.write_text("preserve")
    (locks / "events").symlink_to(target)
    with pytest.raises(OSError) as raised:
        with locked(locks, "events"):
            pass
    assert raised.value.errno == errno.ELOOP
    assert target.read_text() == "preserve"


def test_a_held_lock_refuses_a_bounded_wait(tmp_path):
    with locked(tmp_path / "locks", "hosts"):
        with pytest.raises(LockBusy):
            with locked(tmp_path / "locks", "hosts", timeout=0.05):
                pass
    with locked(tmp_path / "locks", "hosts", timeout=0.05):
        pass


def test_shared_holders_coexist(tmp_path):
    with locked(tmp_path / "locks", "events", shared=True):
        with locked(tmp_path / "locks", "events", shared=True, timeout=0.05):
            pass


def test_a_nested_lifecycle_lock_named_through_a_link_is_the_same_lock(tmp_path):
    locks = tmp_path / "locks"
    alias = tmp_path / "alias"
    alias.symlink_to(locks, target_is_directory=True)
    with lifecycle_locked(locks, exclusive=True):
        # Spelled differently, it is still the one already held, not a second waiter.
        with lifecycle_locked(alias, exclusive=True, timeout=0.05):
            pass


def test_a_shared_lifecycle_lock_cannot_be_upgraded(tmp_path):
    with lifecycle_locked(tmp_path / "locks"):
        with pytest.raises(RuntimeError, match="upgrade"):
            with lifecycle_locked(tmp_path / "locks", exclusive=True):
                pass


def test_a_lifecycle_lock_held_elsewhere_refuses_a_bounded_wait(tmp_path):
    with locked(tmp_path / "locks", "lifecycle"):
        with pytest.raises(LockBusy):
            with lifecycle_locked(tmp_path / "locks", timeout=0.05):
                pass
