"""The execution check, run against a real Sandbox over the shared Linux VM stand-in.

Everything the check asks of the firm is the sandbox's own code down to the guest
controller (``tools.test_support.linux_stand_in``): its runs start, are settled and stop in the
stand-in's guest, the replacement discards the guest and boots a new one, and the two
refusals the check waits for are the sandbox's own: a launch once the VM's network
boundary is gone, and a run of a discarded VM generation. Only what a VM itself
provides is simulated, and what the roles' commands do: each finishes, printing
``ok``, once the host has seen it running, but for a ``sleep 300``, which runs until
it is stopped.
"""

import json
from types import SimpleNamespace

from firm_sandbox.file_server import FileServer
from tools.acceptance import execution
from tools.acceptance.verdict import Verdict
from tools.test_support.linux_stand_in import simulated_sandbox


class Commands:
    """The roles' commands, ended as the host polls: put in front of the guest-control
    channel, each run's process finishes when it is asked about a second time."""

    def __init__(self, firm, guest):
        self.guest, self.channel, self.seen = guest, firm.linux.popen_factory, set()

    def argv(self, run_id):
        return next(argv for argv, options in self.guest.spawned
                    if options.get("env", {}).get("FIRM_RUN_ID") == run_id)

    def __call__(self, argv, *, stdin, **options):
        request = json.loads(stdin.read())
        stdin.seek(0)
        run_id = request.get("run_id")
        if request["operation"] == "status" and run_id in self.seen:
            if "sleep 300" not in " ".join(self.argv(run_id)):
                self.guest.role_process(run_id).exit(b"ok\n", 0)
                self.guest.supervisors[run_id].join(10)
        elif request["operation"] == "status":
            self.seen.add(run_id)
        return self.channel(argv, stdin=stdin, **options)


def test_the_check_passes_against_the_sandboxs_own_runs_and_refusals(tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    with simulated_sandbox(tmp_path, monkeypatch, firm_id="test") as (firm, guest):
        # The file server's guest steps run in the stand-in's guest; it opens no SSH
        # forwards, which are host processes outside the VM.
        firm._file_server = FileServer(
            firm.config, lambda request: firm.linux.rpc("files", **request),
            forwards=lambda port: [],
        )
        firm.linux.popen_factory = Commands(firm, guest)
        with Verdict(evidence) as report:
            execution.run_check(SimpleNamespace(evidence=evidence), firm, report)
    result = json.loads((evidence / "result.json").read_text())
    assert result["passed"] is True
    assert result["concurrent"] and len(set(result["concurrent"])) == 2
    assert result["independent_stop"]["slice_after_stop"] == "inactive"
    assert result["independent_stop"]["usage"]["cpu_usec"] is not None
    assert any("network boundary is unavailable" in reason
               for reason in result["filter_loss_blocks_launch"])
    assert result["replacement"]["generation"] != result["boot"]["generation"]
    assert result["replacement"]["guest"]["roles"] == {}
    assert result["replacement_clean"] == "ok\n"
