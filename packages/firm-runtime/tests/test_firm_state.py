"""The store refuses a database or durable directory that is a link."""
import pytest

from firm_runtime.store import Store


def test_store_refuses_database_symlink(tmp_path):
    database = tmp_path / "durable" / "firm.sqlite3"
    database.parent.mkdir()
    target = tmp_path / "external.sqlite3"
    target.write_bytes(b"external sentinel")
    database.symlink_to(target)
    with pytest.raises(ValueError, match="regular file"):
        Store(database)
    assert target.read_bytes() == b"external sentinel"


def test_store_refuses_durable_symlink(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (tmp_path / "durable").symlink_to(external)
    with pytest.raises(ValueError, match="owner-controlled"):
        Store(tmp_path / "durable" / "firm.sqlite3")
    assert not list(external.iterdir())
