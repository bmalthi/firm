"""The store refuses a database or durable directory that is a link."""
import pytest

from firm_runtime.store import Store
from firm_sandbox import RequestRefused
from firm_sandbox.firm_paths import FirmDirectory


def test_store_refuses_database_symlink(tmp_path):
    database = tmp_path / "durable" / "firm.sqlite3"
    database.parent.mkdir(mode=0o700)
    target = tmp_path / "external.sqlite3"
    target.write_bytes(b"external sentinel")
    database.symlink_to(target)
    with pytest.raises(ValueError, match="regular file"):
        Store(FirmDirectory(tmp_path))
    assert target.read_bytes() == b"external sentinel"


def test_store_refuses_durable_symlink(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (tmp_path / "durable").symlink_to(external)
    with pytest.raises(RequestRefused, match="owner-only"):
        Store(FirmDirectory(tmp_path))
    assert not list(external.iterdir())


def test_the_store_keeps_the_firm_its_database_belongs_to(tmp_path):
    store = Store(FirmDirectory(tmp_path / "firm", create=True))
    assert store.directory.root == (tmp_path / "firm").resolve()
    assert store.path == store.directory.database
    assert Store.scratch(tmp_path / "scratch.sqlite3").directory is None
