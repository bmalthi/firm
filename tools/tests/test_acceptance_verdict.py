"""The one verdict every acceptance check writes: false on disk until the run ended well."""

import ast
import json
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tools.acceptance import verdict

ACCEPTANCE = Path(__file__).resolve().parents[1] / "acceptance"
Verdict, shut_down = verdict.Verdict, verdict.shut_down


def saved(evidence):
    return json.loads((evidence / "result.json").read_text())


@pytest.fixture
def saves(monkeypatch):
    """Every document the verdict saves, in order."""
    documents = []
    write = verdict.atomic_write_text

    def record(path, text):
        documents.append(json.loads(text))
        write(path, text)

    monkeypatch.setattr(verdict, "atomic_write_text", record)
    return documents


def test_the_evidence_directory_is_created_owner_only_with_a_false_verdict(tmp_path):
    evidence = tmp_path / "evidence"
    report = Verdict(evidence, root="firm")
    assert stat.S_IMODE(evidence.stat().st_mode) == 0o700
    assert saved(evidence) == {"root": "firm", "passed": False}
    assert report.path == evidence / "result.json" and report.passed is False


def test_existing_evidence_is_refused_and_left_as_it_was(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "result.json").write_text("previous result")
    with pytest.raises(FileExistsError):
        Verdict(evidence)
    assert (evidence / "result.json").read_text() == "previous result"
    Verdict(evidence, exist_ok=True)  # `provider.py --resume` reopens its own evidence.
    assert saved(evidence) == {"passed": False}


def test_the_verdict_fields_are_its_own(tmp_path):
    with pytest.raises(KeyError, match="passed"):
        Verdict(tmp_path / "evidence", passed=True)
    assert not (tmp_path / "evidence").exists()
    report = Verdict(tmp_path / "evidence")
    for name in ("passed", "checks", "error", "cleanup_errors"):
        with pytest.raises(KeyError):
            report[name] = True
        with pytest.raises(KeyError):
            report.update({name: True})
    assert saved(tmp_path / "evidence") == {"passed": False}


def test_evidence_is_saved_as_it_is_recorded(tmp_path):
    evidence = tmp_path / "evidence"
    report = Verdict(evidence)
    report["stage"] = "booted"
    report.update({"runs": [1]}, role="probe")
    assert saved(evidence) == {"passed": False, "stage": "booted", "runs": [1], "role": "probe"}
    assert report["role"] == "probe" and "runs" in report and report.get("missing") is None


def test_a_run_that_ends_well_is_passed_only_by_the_last_save(tmp_path, saves):
    evidence = tmp_path / "evidence"
    seen_during_cleanup = []
    with Verdict(evidence, ("one",)) as report:
        try:
            report["stage"] = "done"
            report.check("one", True)
        finally:
            report.cleanup("stop", lambda: seen_during_cleanup.append(saved(evidence)["passed"]))
    assert report.passed is True and saved(evidence)["passed"] is True
    assert seen_during_cleanup == [False]
    assert [document["passed"] for document in saves] == [False] * (len(saves) - 1) + [True]


POINTS = ("body", "first cleanup", "second cleanup")
FAILURES = (RuntimeError("boom"), KeyboardInterrupt(), SystemExit("refused"))


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("failure", FAILURES, ids=lambda error: type(error).__name__)
def test_a_failure_of_any_kind_anywhere_never_reads_as_a_pass(tmp_path, saves, point, failure):
    evidence = tmp_path / "evidence"
    ran = []

    def step(name):
        ran.append(name)
        if name == point:
            raise failure

    if point == "body" or not isinstance(failure, Exception):
        expected = type(failure)  # The check's own failure, or an interrupt, propagates.
    else:
        expected = SystemExit  # A cleanup that failed alone still fails the process.
    with pytest.raises(expected) as raised:
        with Verdict(evidence, ("one",)) as report:
            try:
                report.check("one", True)
                step("body")
            finally:
                report.cleanup("first", step, "first cleanup")
                report.cleanup("second", step, "second cleanup")
    assert ran == list(POINTS)  # Every cleanup step is attempted.
    assert not any(document["passed"] for document in saves)
    result = saved(evidence)
    assert result["passed"] is False and report.passed is False
    if point == "body":
        assert result["error"] == verdict.describe(failure)
        assert "cleanup_errors" not in result
    else:
        name = point.split()[0]
        assert result["cleanup_errors"] == [f"{name}: {verdict.describe(failure)}"]
        assert "error" not in result
        if expected is SystemExit and isinstance(failure, Exception):
            assert raised.value.code == 1


def test_an_unreached_or_failed_check_fails_the_run(tmp_path, capsys):
    evidence = tmp_path / "evidence"
    with pytest.raises(SystemExit) as raised:
        with Verdict(evidence, ("one", "two", "three", "four"), root="firm") as report:
            assert report.check("one", True, {"value": 1})
            report.skip("two", "No [mac] is configured")
            assert not report.attempt("three", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
            with pytest.raises(KeyError):
                report.check("undeclared", True)
    assert raised.value.code == 1
    result = saved(evidence)
    assert result["root"] == "firm" and result["passed"] is False
    assert result["checks"] == {
        "one": {"status": "PASS", "value": 1},
        "two": {"status": "SKIPPED", "reason": "No [mac] is configured"},
        "three": {"status": "FAIL", "error": "RuntimeError: boom"},
        "four": {"status": "FAIL", "reason": "Not reached"},
    }
    output = capsys.readouterr().out
    assert "PASS one" in output and f"FAIL {evidence / 'result.json'}" in output


def test_skipped_checks_still_pass(tmp_path):
    with Verdict(tmp_path / "evidence", ("one", "two")) as report:
        report.check("one", True)
        report.skip("two", "not configured")
    assert saved(tmp_path / "evidence")["passed"] is True


class Box:
    def __init__(self, *, fail=None, state="stopped"):
        self.calls, self.fail, self._state = [], fail, state

    def down(self, force=False):
        self.calls.append(force)
        if self.fail is not None and (force is False or self.fail is KeyboardInterrupt):
            raise self.fail()

    def state(self):
        return self._state


@pytest.mark.parametrize("force", [False, True])
def test_shut_down_passes_only_when_both_vms_stopped(tmp_path, force):
    box = Box()
    with Verdict(tmp_path / "evidence") as report:
        shut_down(report, box, force=force)
    assert box.calls == [force] and saved(tmp_path / "evidence")["passed"] is True


def test_a_vm_left_running_fails_the_verdict(tmp_path):
    with pytest.raises(SystemExit):
        with Verdict(tmp_path / "evidence") as report:
            shut_down(report, Box(state="running"))
    assert saved(tmp_path / "evidence")["cleanup_errors"] == [
        "stop VMs: RuntimeError: The VMs are running after cleanup"
    ]


def test_a_failed_graceful_stop_is_forced_and_still_fails(tmp_path):
    box = Box(fail=RuntimeError)
    with pytest.raises(SystemExit):
        with Verdict(tmp_path / "evidence") as report:
            shut_down(report, box)
    assert box.calls == [False, True]
    assert saved(tmp_path / "evidence")["passed"] is False


def test_an_interrupted_shut_down_is_raised_again_after_the_verdict_is_saved(tmp_path):
    box = Box(fail=KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        with Verdict(tmp_path / "evidence") as report:
            shut_down(report, box, force=True)
    result = saved(tmp_path / "evidence")
    assert result["passed"] is False
    assert result["cleanup_errors"] == ["stop VMs: KeyboardInterrupt: "]


def test_a_named_shut_down_reports_under_its_name(tmp_path):
    with pytest.raises(SystemExit):
        with Verdict(tmp_path / "evidence") as report:
            shut_down(report, Box(state="running"), name="stop firm-3")
    assert saved(tmp_path / "evidence")["cleanup_errors"] == [
        "stop firm-3: RuntimeError: The VMs are running after cleanup"
    ]


def test_cleanups_from_parallel_threads_are_each_recorded(tmp_path):
    def fail(index):
        raise RuntimeError(f"firm-{index}")

    with pytest.raises(SystemExit):
        with Verdict(tmp_path / "evidence") as report:
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda index: report.cleanup(f"stop {index}", fail, index),
                              range(64)))
    assert sorted(saved(tmp_path / "evidence")["cleanup_errors"]) == sorted(
        f"stop {index}: RuntimeError: firm-{index}" for index in range(64)
    )


def _entry_point(tree):
    """The name of the function a module's ``if __name__ == "__main__":`` block calls."""
    for node in tree.body:
        if isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'":
            call = node.body[0].value if isinstance(node.body[0], ast.Expr) else None
            return call.func.id if isinstance(call, ast.Call) else "<not a call>"
    return None


def _opens_a_verdict(function):
    """Whether ``function`` runs under ``with Verdict(...)``."""
    return any(
        isinstance(node, ast.With) and any(
            isinstance(item.context_expr, ast.Call)
            and ast.unparse(item.context_expr.func) == "Verdict"
            for item in node.items
        )
        for node in ast.walk(function)
    )


def verdict_problems(root):
    """``(checks, problems)`` for the acceptance modules under ``root``: each module that
    runs as a check, and each way one does not report through the one verdict."""
    checks, problems = [], []
    for path in sorted(root.rglob("*.py")):
        name = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text())
        if name != "verdict.py" and any(
            isinstance(node, ast.Constant) and node.value == "result.json"
            for node in ast.walk(tree)
        ):
            problems.append(f"{name} names the verdict's file itself")
        entry = _entry_point(tree)
        if entry is None:
            continue  # Shared code, run only as part of a check.
        checks.append(name)
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        if entry not in functions:
            problems.append(f"{name} runs {entry}, which it does not define")
        elif not _opens_a_verdict(functions[entry]):
            problems.append(f"{name}'s {entry} does not run under one Verdict")
    return checks, problems


def test_every_check_writes_its_verdict_through_the_shared_object():
    """Every module that runs as a check runs its entry point under ``Verdict``, and no
    module but the verdict's own names the file it writes."""
    checks, problems = verdict_problems(ACCEPTANCE)
    assert {"execution.py", "console_browser.py", "mac/station_sessions.py"} <= set(checks)
    assert problems == []


@pytest.mark.parametrize(("source", "problem"), [
    ("def main():\n    with Verdict(args.evidence) as report:\n        run(report)\n"
     "if __name__ == '__main__':\n    main()\n", None),
    ("def main():\n    with (Verdict(evidence) as report, other()):\n        run(report)\n"
     "if __name__ == '__main__':\n    main()\n", None),
    ("def helper(report):\n    report['x'] = 1\n", None),
    ("def main():\n    run()\nif __name__ == '__main__':\n    main()\n",
     "check.py's main does not run under one Verdict"),
    ("def main():\n    (evidence / 'result.json').write_text('{}')\n"
     "if __name__ == '__main__':\n    main()\n", "check.py names the verdict's file itself"),
    ("if __name__ == '__main__':\n    run()\n", "check.py runs run, which it does not define"),
])
def test_the_check_sees_a_check_that_does_not_use_the_verdict(tmp_path, source, problem):
    (tmp_path / "check.py").write_text(source)
    _checks, problems = verdict_problems(tmp_path)
    assert (problem in problems) if problem else problems == []
