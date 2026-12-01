"""What a check leaves in its evidence directory when it is refused, interrupted or stopped."""
import importlib
import json
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.acceptance import linux_base, recovery

ACCEPTANCE = Path(__file__).resolve().parents[1] / "acceptance"
MAC_CHECKS = sorted(
    path.stem for path in (ACCEPTANCE / "mac").glob("*.py")
    if path.stem not in {"__init__", "acceptance_common"}
)


class Untouched:
    """A sandbox a check may hold before its evidence exists, but not yet use."""

    config = SimpleNamespace(egress_mode="enforce")
    mac = None

    def __getattr__(self, name):
        pytest.fail(f"the check used its sandbox ({name}) before refusing its evidence")


@pytest.mark.parametrize("name", ["execution", "docker", "browser"])
@pytest.mark.parametrize("populated", [False, True])
def test_existing_evidence_is_refused_before_the_sandbox_is_used(
        tmp_path, monkeypatch, name, populated):
    module = importlib.import_module(f"tools.acceptance.{name}")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    if populated:
        (evidence / "result.json").write_text("previous result")
    monkeypatch.setattr(module, "Sandbox", lambda config: Untouched())
    monkeypatch.setattr(module.Config, "load", lambda path: None)
    (tmp_path / "firm").mkdir(mode=0o700)
    argv = [name, "--root", str(tmp_path / "firm"), "--evidence", str(evidence)]
    if name == "execution":
        argv.append("--replace")
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(FileExistsError):
        module.main()
    if populated:
        assert (evidence / "result.json").read_text() == "previous result"
    else:
        assert not list(evidence.iterdir())


@pytest.mark.parametrize("invalid", [False, True])
def test_agy_acceptance_validates_dedicated_profile(tmp_path, invalid):
    from firm_runtime.agy_auth import prepare_profile
    from tools.acceptance.provider_checks.acceptance_common import selected_profile

    auth = tmp_path / "profile/home/.gemini/antigravity-cli/antigravity-oauth-token"
    prepare_profile(auth)
    if invalid:
        auth = tmp_path / "ordinary/token"
    source = {"profiles": {"agy": {"provider": "agy", "accounts": ["test"]}},
              "accounts": {"test": {"provider": "agy", "auth_file": str(auth)}}}
    if invalid:
        with pytest.raises(ValueError, match="dedicated profile"):
            selected_profile(source, "agy")
    else:
        _, accounts = selected_profile(source, "agy")
        assert accounts["test"]["auth_file"] == str(auth)
        assert not auth.exists()


@pytest.mark.parametrize("name", MAC_CHECKS)
def test_a_mac_check_refused_by_its_preflight_leaves_no_evidence(tmp_path, monkeypatch, name):
    module = importlib.import_module(f"tools.acceptance.mac.{name}")
    box = SimpleNamespace(mac=None, linux=None)
    monkeypatch.setattr(module, "Sandbox", lambda config: box)
    monkeypatch.setattr(module.Config, "load", lambda path: None)
    evidence = tmp_path / "evidence"
    (tmp_path / "firm").mkdir(mode=0o700)
    argv = [name, "--root", str(tmp_path / "firm"), "--evidence", str(evidence)]
    if name == "helper_smoke":
        argv += ["--browser", "/Applications/Browser.app"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit, match="prepared Mac"):
        module.main()
    assert not evidence.exists()  # The same command can be retried.


def test_linux_base_saves_a_failing_verdict_when_interrupted(tmp_path, monkeypatch):
    def interrupted(root, index, report):
        raise KeyboardInterrupt

    monkeypatch.setattr(linux_base, "boot", interrupted)
    evidence = tmp_path / "evidence"
    monkeypatch.setattr(sys, "argv", [
        "linux_base", "--root", str(tmp_path / "firms"), "--evidence", str(evidence),
    ])
    with pytest.raises(KeyboardInterrupt):
        linux_base.main()
    result = json.loads((evidence / "result.json").read_text())
    assert result["passed"] is False and result["error"] == "KeyboardInterrupt: "


def test_linux_base_cleanup_goes_through_the_verdict(tmp_path, monkeypatch):
    """A firm that booted well but would not stop fails the run as a cleanup error."""
    calls = []

    class Box:
        def __init__(self, config):
            self.name = f"firm-{len(calls)}"
            self.linux = SimpleNamespace(_shell=lambda *argv: SimpleNamespace(
                stdout=f"{self.name} {self.name}-{argv[-1]}".encode()))

        def up(self):
            return {"ready": True, "running": True, "network_ready": True}

        def down(self, force=False):
            calls.append(("down", force))
            if not force:
                raise RuntimeError("the guest did not stop")

        def state(self):
            return "stopped"

        def discard(self):
            calls.append("discard")

    monkeypatch.setattr(linux_base, "Sandbox", Box)
    monkeypatch.setattr(linux_base.Config, "load", lambda path: None)
    evidence, root = tmp_path / "evidence", tmp_path / "firms"
    monkeypatch.setattr(sys, "argv", [
        "linux_base", "--root", str(root), "--evidence", str(evidence),
    ])
    with pytest.raises(SystemExit):
        linux_base.main()
    result = json.loads((evidence / "result.json").read_text())
    assert result["passed"] is False
    assert result["results"][0]["booted"] is True
    assert {row["status"] for row in result["checks"].values()} == {"PASS"}
    assert result["cleanup_errors"] == ["stop firm-0: RuntimeError: the guest did not stop"]
    # The forced stop, the discard and the removal are still attempted.
    assert calls == [("down", False), ("down", True), "discard"]
    assert not (root / "firm-0").exists()


def test_recovery_verdict_fails_when_its_final_stop_is_interrupted(tmp_path, monkeypatch):
    """Every recovery step passed; Ctrl-C during the forced stop must not leave a pass."""
    evidence = tmp_path / "evidence"
    children = []

    class Process:
        def __init__(self, argv, **kwargs):
            children.append(argv)
            run = {"role_id": recovery.ROLE, "run_id": "run-1", "vm_generation": "g1"}
            (evidence / "ready.json").write_text(json.dumps(run))
            self.returncode = None

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -signal.SIGKILL

        def wait(self, timeout=None):
            return self.returncode

    states = iter([{"running": True}, {"running": False}])
    shell = SimpleNamespace(stdout=b"inactive\n", stderr=b"", returncode=1)
    stops = []

    def down(force=False):
        stops.append(force)
        if force:
            raise KeyboardInterrupt

    box = SimpleNamespace(
        up=lambda: None, status=lambda run: next(states), stop=lambda run: {"running": False},
        linux=SimpleNamespace(
            info=lambda: {"guest": {"roles": {recovery.ROLE: {"slice": "s", "account": "a"}}}},
            _shell=lambda *argv, **kwargs: shell,
        ),
        start=lambda spec: SimpleNamespace(run_id="check"), wait=lambda run, timeout: {
            "exit_code": 0}, logs=lambda run: b"", down=down, state=lambda: "stopped",
    )
    monkeypatch.setattr(recovery.subprocess, "Popen", Process)
    monkeypatch.setattr(recovery, "Sandbox", lambda config: box)
    monkeypatch.setattr(recovery.Config, "load", lambda path: None)
    (tmp_path / "firm").mkdir(mode=0o700)
    monkeypatch.setattr(sys, "argv", [
        "recovery", "--root", str(tmp_path / "firm"), "--evidence", str(evidence),
    ])
    with pytest.raises(KeyboardInterrupt):
        recovery.main()
    result = json.loads((evidence / "result.json").read_text())
    assert stops == [False, True]
    assert result["container_output_retained"] and result["vms_stopped"]
    assert result["passed"] is False
    assert result["cleanup_errors"] == ["stop VMs: KeyboardInterrupt: "]
    # The synthetic runtime is the same check, run as a module of the package.
    assert children[0][1:3] == ["-m", "tools.acceptance.recovery"]
