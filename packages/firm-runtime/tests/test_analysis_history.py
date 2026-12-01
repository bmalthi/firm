"""Analysis history recording: the event-field allowlist and the observer's write skip."""

import json

import pytest
from runtime_test_support import analysis_system

from firm_runtime import analysis_history, analysis_observer
from firm_runtime.store import OWNER


def test_record_refuses_payload_keys_outside_the_allowlist(tmp_path):
    runtime, _, _ = analysis_system(tmp_path)
    with runtime.store.transaction() as db:
        with pytest.raises(ValueError, match="unknown analysis event fields: secret"):
            analysis_history._record(db, 1001, "role.held", "founder", secret="x")
        # Nested keys are checked too, and the guarded form logs instead of raising.
        assert analysis_history.record(db, 1001, "role.held", "founder", reason={"x": 1}) is None
    assert analysis_history.recording_failed(runtime.store.path)


def test_an_owner_retry_records_its_event_without_a_gap(tmp_path):
    runtime, _, _ = analysis_system(tmp_path)
    with runtime.store.transaction() as db:
        db.execute("UPDATE roles SET hold_reason='attempts_exhausted' WHERE employee_id='founder'")
        episode = runtime.store.role(db, "founder")["recovery_episode"]
    runtime.retry(OWNER, "founder", episode, "retry")
    with runtime.store.read() as db:
        (payload,) = db.execute(
            "SELECT payload_json FROM analysis_events WHERE kind='role.retry_authorized'"
        ).fetchone()
    assert json.loads(payload)["immediate"] is False
    assert not analysis_history.recording_failed(runtime.store.path)


def test_unchanged_sample_opens_no_write_transaction(tmp_path, monkeypatch):
    runtime, now, _ = analysis_system(tmp_path)
    observer = analysis_observer.AnalysisObserver(runtime.store, None)
    observer.sample()
    assert not observer.failed

    opened = []
    transaction = runtime.store.transaction

    def counted():
        opened.append(True)
        return transaction()

    monkeypatch.setattr(runtime.store, "transaction", counted)
    now[0] += 5
    observer.sample()
    assert opened == [] and not observer.failed

    # A pending gap marker is still written although no role changed.
    observer.failed = True
    observer.sample()
    assert opened == [True] and not observer.failed
