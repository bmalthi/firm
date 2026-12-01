"""The session check reads a sandbox CLI refusal the way the CLI writes one.

The check runs the real ``firm_sandbox.cli`` and decides on its exit status and its
``refused [code]:`` line. Anything the process wrote to stderr before that line, such
as a logged warning, must not change the answer.
"""

import sys

import pytest

from firm_sandbox import RequestRefused, SandboxUnavailable, cli
from firm_sandbox.errors import STATION_BUSY
from tools.acceptance.mac.station_sessions import refused

WARNING = "Mac relay master did not close: TimeoutExpired"


def answer(monkeypatch, capsys, raised, *, warned):
    """What the CLI answers when its command logs ``WARNING`` first, then raises."""

    def run(args):
        if warned:
            print(WARNING, file=sys.stderr)
        raise raised

    monkeypatch.setattr(cli, "_run_command", run)
    monkeypatch.setattr(sys, "argv", ["firm-sandbox", "up"])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    return {"returncode": exited.value.code, "stderr": capsys.readouterr().err}


@pytest.mark.parametrize("warned", [False, True], ids=["alone", "after-a-warning"])
def test_a_refusal_is_read_by_its_code_wherever_its_line_falls(monkeypatch, capsys, warned):
    busy = answer(monkeypatch, capsys, RequestRefused("The station is busy", code=STATION_BUSY),
                  warned=warned)
    assert refused(busy) and refused(busy, STATION_BUSY)
    assert not refused(busy, "needs_recovery")
    plain = answer(monkeypatch, capsys, RequestRefused("Start the firm first"), warned=warned)
    assert refused(plain) and not refused(plain, STATION_BUSY)


@pytest.mark.parametrize("warned", [False, True], ids=["alone", "after-a-warning"])
def test_a_failure_or_a_success_is_never_a_refusal(monkeypatch, capsys, warned):
    failed = answer(monkeypatch, capsys, SandboxUnavailable("refused [station_busy]: no"),
                    warned=warned)
    assert failed["returncode"] == 1 and not refused(failed)
    assert not refused({"returncode": 0, "stderr": "refused [station_busy]: earlier\n"})
