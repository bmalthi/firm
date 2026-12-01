import asyncio
import contextvars
import sqlite3

import pytest

from firm_runtime.store import Store


def value(db):
    return db.execute("SELECT next_number FROM employee_sequence").fetchone()[0]


def test_nested_reads_share_snapshot_while_independent_writer_commits(tmp_path):
    reader = Store.scratch(tmp_path / "firm.sqlite3")
    writer = Store.scratch(reader.path)
    with reader.read() as outer:
        assert value(outer) == 1
        with writer.transaction() as db:
            db.execute("UPDATE employee_sequence SET next_number=2")
        with reader.read() as nested:
            assert value(nested) == 1
            assert nested is outer
        assert value(outer) == 1
    with reader.read() as db:
        assert value(db) == 2


def test_read_scope_rejects_writes_and_transaction_upgrade(tmp_path):
    store = Store.scratch(tmp_path / "firm.sqlite3")
    with store.read() as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("UPDATE employee_sequence SET next_number=2")
        with pytest.raises(RuntimeError, match="read.*transaction"):
            with store.transaction():
                pytest.fail("read scope must not pretend it owns an IMMEDIATE transaction")
        with pytest.raises(RuntimeError, match="registration transaction"):
            store.allocate_employee_id(db)
        assert not store.path.with_name(store.path.name + ".employee-sequence").exists()
    with store.transaction() as db:
        db.execute("UPDATE employee_sequence SET next_number=3")
    with store.read() as db:
        assert value(db) == 3


@pytest.mark.parametrize("rollback", [False, True])
def test_nested_mutations_and_reads_share_outer_write_ownership(tmp_path, rollback):
    store = Store.scratch(tmp_path / "firm.sqlite3")
    trace = []
    try:
        with store.transaction() as outer:
            outer.set_trace_callback(trace.append)
            outer.execute("UPDATE employee_sequence SET next_number=2")
            with store.transaction() as nested:
                assert nested is outer
                nested.execute("UPDATE employee_sequence SET next_number=3")
            with store.read() as reader:
                assert reader is outer
                assert value(reader) == 3
            if rollback:
                raise ValueError("rollback")
    except ValueError:
        pass
    assert [sql for sql in trace if sql in {"COMMIT", "ROLLBACK"}] == [
        "ROLLBACK" if rollback else "COMMIT"
    ]
    with store.read() as db:
        assert value(db) == (1 if rollback else 3)


def test_failed_nested_scope_rolls_back_only_its_own_writes(tmp_path):
    store = Store.scratch(tmp_path / "firm.sqlite3")
    with store.transaction() as outer:
        outer.execute("UPDATE employee_sequence SET next_number=2")
        with pytest.raises(ValueError):
            with store.transaction() as nested:
                nested.execute("UPDATE employee_sequence SET next_number=3")
                with store.transaction() as deeper:
                    deeper.execute("UPDATE employee_sequence SET next_number=4")
                raise ValueError("inner failure")
        assert value(outer) == 2
        with store.transaction() as later:
            later.execute("UPDATE employee_sequence SET next_number=5")
    with store.read() as db:
        assert value(db) == 5


def test_after_commit_runs_in_order_once_unbound_and_closed(tmp_path):
    store = Store.scratch(tmp_path / "firm.sqlite3")
    seen = []

    def first():
        # The committed connection is no longer bound: this is a fresh transaction.
        with store.transaction() as db:
            seen.append(("first", value(db)))
            db.execute("UPDATE employee_sequence SET next_number=9")

    with store.transaction() as db:
        db.execute("UPDATE employee_sequence SET next_number=2")
        store.after_commit(first)
        with store.transaction():
            store.after_commit(lambda: seen.append(("second", None)))
        assert seen == []
    assert seen == [("first", 2), ("second", None)]
    with store.read() as db:
        assert value(db) == 9


def test_after_commit_is_dropped_by_rollback_and_failures_do_not_escape(tmp_path):
    store = Store.scratch(tmp_path / "firm.sqlite3")
    seen = []
    with store.transaction():
        with pytest.raises(ValueError):
            with store.transaction():
                store.after_commit(lambda: seen.append("rolled back savepoint"))
                raise ValueError
        store.after_commit(lambda: seen.append("kept"))
    with pytest.raises(ValueError):
        with store.transaction():
            store.after_commit(lambda: seen.append("rolled back transaction"))
            raise ValueError

    def broken():
        raise RuntimeError("side effect failed")

    with store.transaction():
        store.after_commit(broken)
        store.after_commit(lambda: seen.append("after broken"))
    store.after_commit(lambda: seen.append("no transaction"))
    assert seen == ["kept", "after broken", "no transaction"]


def test_context_copies_never_observe_each_others_scopes(tmp_path):
    # asyncio.to_thread and anyio workers run in a copy of the caller's context.
    store = Store.scratch(tmp_path / "firm.sqlite3")
    with store.transaction() as outer:
        outer_frame = store._connection.get()
        copied = contextvars.copy_context()
        nested = store.transaction()
        assert copied.run(nested.__enter__) is outer
        assert copied.run(store._connection.get).depth == 1
        assert store._connection.get() is outer_frame and outer_frame.depth == 0
        copied.run(nested.__exit__, None, None, None)
        assert copied.run(store._connection.get) is outer_frame

    def worker():
        return store._connection.get()

    async def main():
        with store.read():
            frame = store._connection.get()
            assert await asyncio.to_thread(worker) is frame

    asyncio.run(main())
    assert store._connection.get() is None


def secrets(store):
    with store.read() as db:
        return dict(db.execute("SELECT name,value FROM runtime_secrets").fetchall())


def test_file_server_identity_is_fresh_for_a_new_store_and_stable_on_reopen(tmp_path):
    store = Store.scratch(tmp_path / "firm.sqlite3")
    first = secrets(store)
    assert set(first) == {"file_server_identity"}
    assert len(bytes.fromhex(first["file_server_identity"])) == 32
    assert secrets(Store.scratch(store.path)) == first


def test_an_older_store_keeps_its_file_server_identity_on_upgrade(tmp_path):
    store = Store.scratch(tmp_path / "firm.sqlite3")
    with store.transaction() as db:
        db.execute("DELETE FROM runtime_secrets")
        db.execute("INSERT INTO runtime_secrets VALUES('discovery_cursor',?)", ("ab" * 32,))
    legacy = secrets(store)["discovery_cursor"]
    upgraded = secrets(Store.scratch(store.path))
    assert upgraded == {"discovery_cursor": legacy, "file_server_identity": legacy}


def test_write_scope_reserves_writer_before_first_mutation(tmp_path):
    store = Store.scratch(tmp_path / "firm.sqlite3")
    other = sqlite3.connect(store.path, timeout=0.01, isolation_level=None)
    try:
        with store.transaction():
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
    finally:
        other.close()
