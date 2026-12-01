import errno
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from firm_sandbox import host_paths
from firm_sandbox.errors import RequestRefused
from firm_sandbox.host_paths import (
    UnsafeDirectory,
    UnsafePrivateFile,
    atomic_write_bytes,
    atomic_write_json,
    create_if_absent,
    move_durably,
    private_directory,
    read_private_json,
    read_private_text,
    read_text_file,
)


def test_read_text_file_reads_regular_and_symlinked_regular_files(tmp_path: Path):
    source = tmp_path / "source.txt"
    source.write_text("hello\n")
    link = tmp_path / "link.txt"
    link.symlink_to(source)

    assert read_text_file(source) == "hello\n"
    assert read_text_file(link) == "hello\n"


def test_read_text_file_rejects_invalid_utf8(tmp_path: Path):
    path = tmp_path / "invalid.txt"
    path.write_bytes(b"\xff")

    with pytest.raises(ValueError, match="valid UTF-8"):
        read_text_file(path)


@pytest.mark.parametrize("operation", [
    "from firm_sandbox.host_paths import read_text_file; read_text_file(path)",
    "from firm_sandbox import Config; from firm_sandbox.firm_paths import FirmDirectory; "
    "Config.load(FirmDirectory(path.parent), path)",
])
def test_control_file_readers_reject_fifo_without_blocking(tmp_path: Path, operation):
    path = tmp_path / "pipe"
    os.mkfifo(path)

    result = subprocess.run(
        [sys.executable, "-c",
         "import sys; from pathlib import Path; path = Path(sys.argv[1]); " + operation,
         str(path)],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert "must be a regular file" in result.stderr


@pytest.mark.skipif(not Path("/dev/null").exists(), reason="device file unavailable")
def test_read_text_file_rejects_device_files():
    with pytest.raises(ValueError, match="regular file"):
        read_text_file(Path("/dev/null"))


def test_read_text_file_rejects_oversized_regular_files(tmp_path: Path):
    path = tmp_path / "large.txt"
    path.write_bytes(b"x" * 17)

    with pytest.raises(ValueError, match="exceeds 16 bytes"):
        read_text_file(path, limit=16)


# ---- private records ---------------------------------------------------------------


def test_private_json_reads_an_owner_controlled_record(tmp_path: Path):
    path = tmp_path / "record.json"
    path.write_text('{"runtime": "/private/tmp/x"}')
    assert read_private_json(path) == {"runtime": "/private/tmp/x"}
    with pytest.raises(FileNotFoundError):
        read_private_json(tmp_path / "absent.json")


@pytest.mark.parametrize("unsafe", ["link", "writable", "fifo", "oversized"])
def test_private_records_refuse_what_is_not_a_private_file(tmp_path: Path, unsafe):
    path = tmp_path / "record.json"
    if unsafe == "fifo":
        os.mkfifo(path)  # opened without blocking, then refused
    else:
        target = tmp_path / "target.json"
        target.write_text(json.dumps({"pad": "x" * (100 if unsafe == "oversized" else 1)}))
        if unsafe == "link":
            path.symlink_to(target)
        else:
            target.rename(path)
            if unsafe == "writable":
                path.chmod(0o622)
    with pytest.raises(UnsafePrivateFile):
        read_private_json(path, limit=64)


def test_private_text_can_be_read_whole_past_the_default_limit(tmp_path: Path):
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"x" * (host_paths.TEXT_FILE_LIMIT + 1))
    with pytest.raises(UnsafePrivateFile, match="exceeds"):
        read_private_text(path)
    assert len(read_private_text(path, limit=None)) == host_paths.TEXT_FILE_LIMIT + 1


def test_atomic_writes_are_owner_only_and_leave_no_staging(tmp_path: Path, umask):
    path = tmp_path / "file-server.json"
    path.write_text("old")
    path.chmod(0o644)
    umask(0)
    atomic_write_json(path, {"password": "secret"}, indent=2)
    assert json.loads(path.read_text()) == {"password": "secret"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["file-server.json"]


def test_an_atomic_write_replaces_a_link_rather_than_writing_through_it(tmp_path: Path):
    target = tmp_path / "owner-file"
    target.write_bytes(b"preserve")
    path = tmp_path / "record"
    path.symlink_to(target)
    atomic_write_bytes(path, b"new")
    assert not path.is_symlink() and path.read_bytes() == b"new"
    assert target.read_bytes() == b"preserve"


def test_a_failed_atomic_write_keeps_the_old_file_and_no_staging(tmp_path: Path, monkeypatch):
    path = tmp_path / "vm.json"
    path.write_text("old")

    def fail(*_args):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(host_paths.os, "fsync", fail)
    with pytest.raises(OSError):
        atomic_write_bytes(path, b"new")
    assert path.read_text() == "old"
    assert [entry.name for entry in tmp_path.iterdir()] == ["vm.json"]



def test_private_directory_creates_an_owner_only_directory(tmp_path: Path):
    path = tmp_path / "a" / "b"
    assert private_directory(path) is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    # The parents it had to make are owner-only too, though only the leaf is checked.
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert private_directory(path) is True  # An existing private directory is accepted.
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    assert private_directory(shared / "state") is True
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755  # An existing parent is left alone.


def test_a_directory_others_may_read_is_still_never_writable_by_them(tmp_path: Path):
    path = tmp_path / "firms"
    assert private_directory(path, others_may_read=True) is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o700  # What Firm makes is still private.
    path.chmod(0o755)
    assert private_directory(path, others_may_read=True) is True
    for mode in (0o775, 0o757):
        path.chmod(mode)
        with pytest.raises(UnsafeDirectory):
            private_directory(path, others_may_read=True)
        assert stat.S_IMODE(path.stat().st_mode) == mode


def test_private_directory_without_create_only_checks(tmp_path: Path):
    path = tmp_path / "state"
    assert private_directory(path, create=False) is False
    assert not path.exists()
    path.mkdir(mode=0o700)
    assert private_directory(path, create=False) is True


@pytest.mark.parametrize("create", [True, False])
@pytest.mark.parametrize("unsafe", ["link", "group-readable", "world-writable", "file"])
def test_private_directory_refuses_and_never_changes_what_exists(tmp_path: Path, unsafe, create):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o755)
    path = tmp_path / "state"
    if unsafe == "link":
        path.symlink_to(elsewhere, target_is_directory=True)
    elif unsafe == "file":
        path.write_text("")
    else:
        path.mkdir(mode=0o700)
        path.chmod(0o750 if unsafe == "group-readable" else 0o703)
    before = path.lstat()
    with pytest.raises((UnsafeDirectory, FileExistsError)) as error:
        private_directory(path, create=create)
    if unsafe != "file" or not create:
        assert error.type is UnsafeDirectory
    after = path.lstat()
    # Firm tightens only what it creates: an existing directory is refused as it is.
    assert (after.st_mode, after.st_mtime_ns) == (before.st_mode, before.st_mtime_ns)
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o755
    assert list(elsewhere.iterdir()) == []


def test_create_if_absent_creates_once_and_never_replaces_or_follows(tmp_path: Path):
    path = tmp_path / "firm.json"
    assert create_if_absent(path, b"first") is True
    assert path.read_bytes() == b"first" and path.stat().st_mode & 0o777 == 0o600
    assert create_if_absent(path, b"second") is False
    assert path.read_bytes() == b"first"
    dangling = tmp_path / "link"
    dangling.symlink_to(tmp_path / "elsewhere")
    assert create_if_absent(dangling, b"x") is False
    assert not (tmp_path / "elsewhere").exists()
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["firm.json", "link"]

# ---- moves across volumes ----------------------------------------------------------


@pytest.fixture
def cross_volume(monkeypatch):
    """Every rename of a source fails as it does between volumes; the move's own staging
    names start with a dot and still rename, as they do beside their destination."""
    real = os.replace

    def replace(source, destination, **kwargs):
        if not Path(source).name.startswith("."):
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
        return real(source, destination, **kwargs)

    monkeypatch.setattr(host_paths.os, "replace", replace)


def instance_tree(path: Path) -> Path:
    path.mkdir(mode=0o700)
    (path / "lima.yaml").write_text("os: Darwin\n")
    (path / "nested").mkdir()
    (path / "nested" / "basedisk").write_bytes(b"base")
    (path / "link").symlink_to("lima.yaml")
    return path


def staging_left(parent: Path) -> list[str]:
    return [entry.name for entry in parent.iterdir() if entry.name.startswith(".")]


@pytest.mark.parametrize("existing", [False, True])
def test_a_directory_moves_across_volumes_into_a_missing_or_empty_destination(
    tmp_path: Path, cross_volume, existing
):
    source = instance_tree(tmp_path / "workspace")
    destination = tmp_path / "published" / "image"
    if existing:
        # mac_image.build_base_image creates and validates this empty directory first.
        destination.mkdir(mode=0o700, parents=True)
    move_durably(source, destination)
    assert not source.exists()
    assert (destination / "lima.yaml").read_text() == "os: Darwin\n"
    assert (destination / "nested" / "basedisk").read_bytes() == b"base"
    assert os.readlink(destination / "link") == "lima.yaml"
    assert destination.stat().st_mode & 0o777 == 0o700
    assert staging_left(destination.parent) == []


@pytest.mark.parametrize("occupied", ["entry", "file", "writable"])
def test_a_directory_is_never_moved_over_an_occupied_destination(
    tmp_path: Path, cross_volume, occupied
):
    source = instance_tree(tmp_path / "workspace")
    destination = tmp_path / "image"
    if occupied == "file":
        destination.write_text("someone else's")
    else:
        destination.mkdir()
        if occupied == "entry":
            (destination / "keep").write_text("someone else's")
        else:
            destination.chmod(0o777)
    # A refusal, so an operation's failing_as_unavailable lets it pass as itself.
    with pytest.raises(RequestRefused, match="already exists"):
        move_durably(source, destination)
    assert (source / "lima.yaml").read_text() == "os: Darwin\n"
    assert staging_left(tmp_path) == []


@pytest.mark.parametrize("where", ["source", "inside"])
def test_a_special_file_is_refused_and_the_source_left_whole(tmp_path: Path, cross_volume, where):
    if where == "source":
        source = tmp_path / "fifo"
        os.mkfifo(source)
    else:
        source = instance_tree(tmp_path / "workspace")
        os.mkfifo(source / "nested" / "fifo")
    destination = tmp_path / "durable" / "moved"
    destination.parent.mkdir()
    with pytest.raises(RequestRefused, match="special file"):
        move_durably(source, destination)
    assert os.path.lexists(source) and not destination.exists()
    assert staging_left(destination.parent) == []


def test_a_file_moves_across_volumes_over_an_existing_regular_file(tmp_path: Path, cross_volume):
    """Lima rewrites lima.yaml in the short runtime; it replaces the durable copy."""
    source = tmp_path / "runtime" / "lima.yaml"
    source.parent.mkdir()
    source.write_text("new Lima metadata")
    source.chmod(0o644)
    destination = tmp_path / "durable" / "lima.yaml"
    destination.parent.mkdir()
    destination.write_text("old Lima metadata")
    move_durably(source, destination)
    assert not source.exists()
    assert destination.read_text() == "new Lima metadata"
    assert destination.stat().st_mode & 0o777 == 0o644
    assert staging_left(destination.parent) == []


def test_a_file_is_never_moved_over_a_directory(tmp_path: Path, cross_volume):
    source = tmp_path / "lima.yaml"
    source.write_text("metadata")
    (tmp_path / "durable").mkdir()
    with pytest.raises(RequestRefused, match="already exists"):
        move_durably(source, tmp_path / "durable")
    assert source.read_text() == "metadata"


@pytest.mark.darwin  # fcopyfile is Darwin's
def test_a_sparse_disk_stays_sparse_across_volumes(tmp_path: Path, cross_volume):
    source = tmp_path / "instance"
    source.mkdir(mode=0o700)
    size = 256 * 1024 * 1024
    with (source / "disk").open("wb") as disk:
        disk.write(b"head")
        disk.seek(size - 4)
        disk.write(b"tail")
    if (source / "disk").stat().st_blocks * 512 >= size:
        pytest.skip("this volume does not keep sparse files")
    destination = tmp_path / "durable" / "instance"
    move_durably(source, destination)
    disk = destination / "disk"
    assert disk.stat().st_size == size
    assert disk.stat().st_blocks * 512 < 16 * 1024 * 1024
    with disk.open("rb") as copy:
        assert copy.read(4) == b"head"
        copy.seek(size - 4)
        assert copy.read(4) == b"tail"


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_the_destination_directory_is_flushed_before_the_source_is_deleted(
    tmp_path: Path, cross_volume, monkeypatch, kind
):
    if kind == "file":
        source = tmp_path / "lima.yaml"
        source.write_text("metadata")
    else:
        source = instance_tree(tmp_path / "workspace")
    destination = tmp_path / "durable" / source.name
    flushed = []
    real_fcntl, real_fsync = host_paths.fcntl.fcntl, host_paths.os.fsync

    def record(fd):
        assert stat.S_ISDIR(os.fstat(fd).st_mode)
        flushed.append((os.fstat(fd).st_ino, source.exists()))

    def fcntl(fd, command, *args):
        if command == getattr(host_paths.fcntl, "F_FULLFSYNC", None):
            record(fd)
        return real_fcntl(fd, command, *args)

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            record(fd)
        return real_fsync(fd)

    monkeypatch.setattr(host_paths.fcntl, "fcntl", fcntl)
    monkeypatch.setattr(host_paths.os, "fsync", fsync)
    descriptors = set(os.listdir("/dev/fd"))
    move_durably(source, destination)
    assert flushed == [(destination.parent.stat().st_ino, True)]
    assert not source.exists()
    assert set(os.listdir("/dev/fd")) == descriptors


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_a_failed_copy_closes_its_descriptors_and_leaves_the_source_whole(
    tmp_path: Path, cross_volume, monkeypatch, kind
):
    if kind == "file":
        source = tmp_path / "lima.yaml"
        source.write_text("metadata")
    else:
        source = instance_tree(tmp_path / "workspace")

    def fail(_source_fd, _destination_fd):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(host_paths, "_fcopyfile", fail)
    descriptors = set(os.listdir("/dev/fd"))
    destination = tmp_path / "durable" / source.name
    with pytest.raises(OSError):
        move_durably(source, destination)
    assert set(os.listdir("/dev/fd")) == descriptors
    assert source.exists() and not destination.exists()
    assert staging_left(destination.parent) == []
