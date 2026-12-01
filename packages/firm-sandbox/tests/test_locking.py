"""Host locks: owner-only files, never through a link, one lock per directory however named."""

import os

import pytest

from firm_sandbox.errors import RequestRefused
from firm_sandbox.host_paths import UnsafeDirectory
from firm_sandbox.locking import (
    LockBusy,
    UnsafeLock,
    hold,
    lifecycle_locked,
    locked,
    locked_if_free,
)


def test_a_lock_file_is_created_owner_only(tmp_path):
    locks = tmp_path / "locks"
    with locked(locks, "events"):
        pass
    assert locks.stat().st_mode & 0o777 == 0o700
    assert (locks / "events").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("unsafe", ["link", "open"])
@pytest.mark.parametrize("take", [
    lambda locks: locked(locks, "events"),
    lambda locks: locked_if_free(locks, "runtime-owner.lock"),
    lambda locks: lifecycle_locked(locks),
    lambda locks: hold(locks, "host.lock", timeout=0),
], ids=["locked", "locked_if_free", "lifecycle_locked", "hold"])
def test_a_lock_directory_that_is_a_link_or_open_to_others_is_refused(tmp_path, unsafe, take):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    locks = tmp_path / "locks"
    if unsafe == "link":
        locks.symlink_to(elsewhere, target_is_directory=True)
    else:
        locks.mkdir(mode=0o755)
    # A refusal in the sandbox's named set, as a busy lock is, never a bare RuntimeError.
    with pytest.raises(RequestRefused) as refused:
        with take(locks):
            pass
    assert refused.type is UnsafeDirectory
    # Refused as it is: nothing is made through the link or in the open directory.
    assert list(elsewhere.iterdir()) == [] and list(tmp_path.glob("locks/*")) == []
    assert locks.is_symlink() if unsafe == "link" else locks.stat().st_mode & 0o777 == 0o755


def test_a_free_lock_is_taken_and_a_held_one_is_reported_without_waiting(tmp_path):
    with locked_if_free(tmp_path / "locks", "runtime-owner.lock") as first:
        assert first
        with locked_if_free(tmp_path / "locks", "runtime-owner.lock") as second:
            assert not second
    with locked_if_free(tmp_path / "locks", "runtime-owner.lock") as again:
        assert again


@pytest.mark.parametrize("kind", ["link", "directory", "fifo"])
def test_a_lock_name_that_is_not_a_regular_file_is_refused(tmp_path, kind):
    """Refused as a named sandbox error, without following, blocking on or locking it."""
    locks = tmp_path / "locks"
    locks.mkdir(mode=0o700)
    target = tmp_path / "owner-file"
    target.write_text("preserve")
    if kind == "link":
        (locks / "events").symlink_to(target)
    elif kind == "directory":
        (locks / "events").mkdir()
    else:
        os.mkfifo(locks / "events")
    with pytest.raises(UnsafeLock):
        with locked(locks, "events"):
            pass
    with pytest.raises(RequestRefused):
        hold(locks, "events", timeout=0)
    assert target.read_text() == "preserve"


def test_a_held_lock_is_kept_across_calls_until_released(tmp_path):
    """The one form a lock held beyond a block takes: busy to everyone else, and free
    again once released, however often release is called."""
    first = hold(tmp_path / "locks", "host.lock", timeout=0)
    with pytest.raises(LockBusy):
        hold(tmp_path / "locks", "host.lock", timeout=0)
    with locked_if_free(tmp_path / "locks", "host.lock") as free:
        assert not free
    first.release()
    first.release()
    assert not first.held
    with hold(tmp_path / "locks", "host.lock", timeout=0) as again:
        assert again.held
    assert not again.held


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
