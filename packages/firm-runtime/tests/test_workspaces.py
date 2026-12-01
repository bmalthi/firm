
import pytest
from runtime_test_support import make_runtime

from firm_runtime.errors import FirmError
from firm_runtime.store import Store
from firm_runtime.workspaces import (
    ensure_runtime_role,
    grants_for,
    provision_runtime_role,
    sandbox_config,
    sandbox_role_id,
    workspace_path,
)
from firm_sandbox import Config, Layout
from firm_sandbox.file_server import FileServer
from firm_sandbox.firm_paths import config_file
from tools.test_support.linux_stand_in import local_runner


def file_server(root):
    """The packaged file server against a local tree; its guest steps run in simulation."""
    tree = root / "tree"
    tree.mkdir(exist_ok=True)
    files = FileServer(Config(root), local_runner(tree))
    files.start()
    files.tree = tree
    return files


def work(files, employee_id):
    return files.tree / workspace_path(files, employee_id)


@pytest.fixture
def firm(tmp_path):
    tmp_path.chmod(0o700)
    files = file_server(tmp_path)
    runtime = make_runtime(
        tmp_path,
        {
            "max_active": 8,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": {}},
        },
        mandate="Build", store=Store.scratch(tmp_path / ".state/runtime.sqlite3"),
    )
    runtime.discovery.files = files
    provision_runtime_role(runtime.store, tmp_path, "founder", files=files)
    runtime.lifecycle.provision_role = lambda employee_id: provision_runtime_role(
        runtime.store, tmp_path, employee_id, files=files
    )
    return runtime, tmp_path


def hire(runtime, parent, slug):
    return runtime.lifecycle.hire(parent, slug, "Work", request_id=slug)["employee_id"]


def test_hire_returns_only_after_friendly_workspace_is_usable(firm):
    runtime, root = firm
    eng = hire(runtime, "founder", "engineering")
    api = hire(runtime, eng, "api")
    hire(runtime, "founder", "finance")
    grants = grants_for(runtime.store, api, Layout())
    assert grants.organization.address == "founder/engineering/api"
    assert grants.references == {
        "private": Layout().private,
        "scratch": Layout().scratch,
        "workspace": "/home/firmrole/drive/org/founder/engineering/api/work",
        "drive": Layout().drive,
        "organization": Layout().organization,
        "shared": Layout().shared,
    }
    assert workspace_path(runtime.discovery.files, api) == (
        "org/founder/engineering/api/work"
    )
    assert work(runtime.discovery.files, api).is_dir()
    assert runtime.discovery.files.credentials(sandbox_role_id(api)).user.startswith("firmfile-")


def test_rehire_waits_for_retired_descendant_but_not_active_ancestor(firm):
    runtime, root = firm
    manager = hire(runtime, "founder", "engineering")
    analyst = hire(runtime, manager, "api")
    files = runtime.discovery.files
    (work(files, analyst) / "result.md").write_text("completed work")
    runtime.start()
    invocations = []
    while invocation := runtime.admit():
        runtime.mark_started(invocation.activation_id)
        invocations.append(invocation)
    runtime.lifecycle.fire(manager, analyst, reason="Finished", request_id="retire-analyst")
    runtime.lifecycle.fire("founder", manager, reason="Finished", request_id="retire-manager")
    for invocation in invocations:
        if invocation.employee_id == manager:
            runtime.finish(invocation.activation_id, "completed")
    with pytest.raises(FirmError, match="retired subtree roles"):
        runtime.lifecycle.hire("founder", "engineering", "New work", request_id="replace")
    analyst_invocation = next(item for item in invocations if item.employee_id == analyst)
    runtime.finish(analyst_invocation.activation_id, "completed")
    replacement = runtime.lifecycle.hire("founder", "engineering", "New work", request_id="replace")
    assert work(files, replacement["employee_id"]).is_dir()
    archived = workspace_path(files, analyst)
    assert archived.startswith("org/.retired/")
    assert (files.tree / archived / "result.md").read_text() == "completed work"
    with runtime.store.read() as db:
        assert db.execute(
            "SELECT 1 FROM activations WHERE employee_id='founder' AND state='running'"
        ).fetchone()


def test_hierarchy_authority_cannot_drift_from_manager_relationship(firm):
    runtime, _ = firm
    eng = hire(runtime, "founder", "engineering")
    analyst = hire(runtime, eng, "api")
    with runtime.store.transaction() as db:
        db.execute("UPDATE roles SET manager_id='founder' WHERE employee_id=?", (analyst,))
    with pytest.raises(FirmError, match="workspace hierarchy"):
        grants_for(runtime.store, analyst, Layout())
    with pytest.raises(FirmError, match="workspace hierarchy"):
        ensure_runtime_role(runtime.store, firm[1], analyst, files=runtime.discovery.files)


def test_rehire_rewrites_archived_attachment_paths_only_for_archived_prefix(firm):
    import json

    runtime, _ = firm
    runtime.start()
    eng = hire(runtime, "founder", "engineering")
    inv = runtime.admit()
    assert inv.employee_id == "founder"
    runtime.mark_started(inv.activation_id)
    eng_inv = runtime.admit()
    assert eng_inv.employee_id == eng
    runtime.mark_started(eng_inv.activation_id)

    m_arch = runtime.messaging.send(
        "founder", [eng], [], "See archived files", request_id="m-arch-msg"
    )["message_id"]
    m_keep = runtime.messaging.send(
        "founder", [eng], [], "See unrelated files", request_id="m-keep-msg"
    )["message_id"]
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE messages SET attachments_json=? WHERE message_id=?",
            (
                json.dumps(
                    [
                        {"path": "org/founder/engineering/work/spec.md", "name": "spec.md"},
                        {"path": "org/founder/engineering", "name": "root"},
                    ]
                ),
                m_arch,
            ),
        )
        db.execute(
            "UPDATE messages SET attachments_json=? WHERE message_id=?",
            (
                json.dumps(
                    [
                        {"path": "org/founder/engineering-two/work/keep.md", "name": "keep.md"},
                        {"path": "shared/deliverable.txt", "name": "deliverable.txt"},
                    ]
                ),
                m_keep,
            ),
        )

    runtime.lifecycle.fire("founder", eng, reason="Replaced", request_id="fire-eng")
    runtime.finish(eng_inv.activation_id, "completed")
    runtime.lifecycle.hire("founder", "engineering", "Replacement work", request_id="rehire-eng")
    prev_sandbox = sandbox_role_id(eng)
    with runtime.store.read() as db:
        arch = json.loads(
            db.execute(
                "SELECT attachments_json FROM messages WHERE message_id=?", (m_arch,)
            ).fetchone()[0]
        )
        keep = json.loads(
            db.execute(
                "SELECT attachments_json FROM messages WHERE message_id=?", (m_keep,)
            ).fetchone()[0]
        )
    assert arch == [
        {"path": f"org/.retired/{prev_sandbox}/work/spec.md", "name": "spec.md"},
        {"path": f"org/.retired/{prev_sandbox}", "name": "root"},
    ]
    assert keep == [
        {"path": "org/founder/engineering-two/work/keep.md", "name": "keep.md"},
        {"path": "shared/deliverable.txt", "name": "deliverable.txt"},
    ]


def test_rehire_heals_archived_attachments_after_rolled_back_hire_retry(firm):
    import json

    runtime, _ = firm
    runtime.start()
    eng = hire(runtime, "founder", "engineering")
    inv = runtime.admit()
    assert inv.employee_id == "founder"
    runtime.mark_started(inv.activation_id)
    eng_inv = runtime.admit()
    assert eng_inv.employee_id == eng
    runtime.mark_started(eng_inv.activation_id)

    msg = runtime.messaging.send(
        "founder", [eng], [], "See archived files", request_id="m-retry-arch"
    )["message_id"]
    with runtime.store.transaction() as db:
        db.execute(
            "UPDATE messages SET attachments_json=? WHERE message_id=?",
            (
                json.dumps(
                    [{"path": "org/founder/engineering/work/spec.md", "name": "spec.md"}]
                ),
                msg,
            ),
        )

    runtime.lifecycle.fire("founder", eng, reason="Replaced", request_id="fire-eng-retry")
    runtime.finish(eng_inv.activation_id, "completed")
    with pytest.raises(RuntimeError, match="rollback"):
        with runtime.store.transaction():
            runtime.lifecycle.hire(
                "founder", "engineering", "First replacement attempt", request_id="rehire-fail"
            )
            raise RuntimeError("rollback")

    runtime.lifecycle.hire(
        "founder", "engineering", "Retried replacement", request_id="rehire-ok"
    )
    prev_sandbox = sandbox_role_id(eng)
    with runtime.store.read() as db:
        raw = db.execute(
            "SELECT attachments_json FROM messages WHERE message_id=?", (msg,)
        ).fetchone()[0]
        arch = json.loads(raw)
    assert arch == [{"path": f"org/.retired/{prev_sandbox}/work/spec.md", "name": "spec.md"}]


def test_ready_workspace_reuse_needs_no_writer_guest_call_or_file_lock(firm, monkeypatch):
    runtime, root = firm
    files = runtime.discovery.files

    def unexpected(*args, **kwargs):
        raise AssertionError("ready workspace reuse must only read")

    monkeypatch.setattr(runtime.store, "transaction", unexpected)
    monkeypatch.setattr(files, "_lock", unexpected)
    monkeypatch.setattr(files, "run", unexpected)
    assert ensure_runtime_role(runtime.store, root, "founder", files=files) == "org/founder/work"


def test_unreplayed_workspace_falls_back_to_serialized_provisioning(firm):
    runtime, root = firm
    original = runtime.discovery.files
    files = FileServer(original.config, original.run)
    assert ensure_runtime_role(runtime.store, root, "founder", files=files) == "org/founder/work"
    assert files._ready_roles == {"r-founder"}


def test_retry_after_hiring_transaction_rollback_archives_orphaned_workspace(firm):
    runtime, root = firm
    files = runtime.discovery.files
    with pytest.raises(RuntimeError, match="rollback"):
        with runtime.store.transaction():
            original = hire(runtime, "founder", "analyst")
            (work(files, original) / "orphaned.md").write_text("preserved")
            raise RuntimeError("rollback")
    retry = hire(runtime, "founder", "analyst")
    assert retry != original
    assert work(files, retry).is_dir()
    assert not (work(files, retry) / "orphaned.md").exists()
    archived = workspace_path(files, original)
    assert archived.startswith("org/.retired/")
    assert (files.tree / archived / "orphaned.md").read_text() == "preserved"


def test_different_hire_after_rollback_gets_its_own_workspace(firm):
    runtime, root = firm
    with pytest.raises(RuntimeError, match="rollback"):
        with runtime.store.transaction():
            original = hire(runtime, "founder", "first")
            raise RuntimeError("rollback")
    different = hire(runtime, "founder", "second")
    assert different != original
    files = runtime.discovery.files
    assert workspace_path(files, different) == "org/founder/second/work"
    assert workspace_path(files, original) == "org/founder/first/work"


def test_storage_names_keep_short_employee_ids_readable():
    assert sandbox_role_id("founder") == "r-founder"
    assert sandbox_role_id("e123") == "r-e123"
    assert sandbox_role_id("unsafe/identity").startswith("r-")
    assert "/" not in sandbox_role_id("unsafe/identity")


def test_workspace_ownership_cannot_be_adopted_by_a_different_runtime_database(firm, tmp_path):
    runtime, root = firm
    employee = hire(runtime, "founder", "analyst")
    original = work(runtime.discovery.files, employee)
    (original / "retained.md").write_text("belongs to original firm")
    other = make_runtime(
        tmp_path,
        {
            "max_active": 1,
            "staffing": False,
            "founder_profile": "default",
            "profiles": {"default": {}},
        },
        name="other", mandate="Other work",
        store=Store.scratch(tmp_path / "different/runtime.sqlite3"),
    )
    with pytest.raises(FirmError, match="different runtime database"):
        provision_runtime_role(other.store, root, "founder", files=runtime.discovery.files)
    assert (original / "retained.md").read_text() == "belongs to original firm"


def test_a_refused_lock_directory_fails_provisioning_as_a_firm_error(firm):
    """The directory owner's refusal is one of the sandbox's named errors, so the runtime
    reports it as it reports any other refused file server request."""
    runtime, root = firm
    (root / "locks").chmod(0o755)
    try:
        with pytest.raises(FirmError, match="workspace provisioning failed: Unsafe host"):
            hire(runtime, "founder", "engineering")
    finally:
        (root / "locks").chmod(0o700)


def test_sandbox_config_loads_the_bound_firm_or_refuses_as_a_firm_error(tmp_path):
    with pytest.raises(FirmError, match="unreadable sandbox configuration"):
        sandbox_config(tmp_path)
    config_file(tmp_path).write_text('[firm]\nid = "demo"\n')
    assert sandbox_config(tmp_path).firm_id == "demo"
    config_file(tmp_path).write_text("[firm]\ncpus = 0\n")
    with pytest.raises(FirmError, match="unreadable sandbox configuration"):
        sandbox_config(tmp_path)
    with pytest.raises(FirmError, match="absolute"):
        sandbox_config("relative/firm")
    # A firm directory open to others is the directory's refusal, reported the same way.
    tmp_path.chmod(0o755)
    try:
        with pytest.raises(FirmError, match="must be a real, private, owner-only directory"):
            sandbox_config(tmp_path)
    finally:
        tmp_path.chmod(0o700)
