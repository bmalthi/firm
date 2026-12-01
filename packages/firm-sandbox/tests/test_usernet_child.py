"""The usernet reaper: Lima's usernet ends with the filter that started it.

macOS has no parent-death signal, so the filter holds the reaper's stdin; the reaper
ends usernet once that closes, on SIGTERM or SIGINT, or once usernet itself exits. A
stand-in ``limactl`` records how it was called and then waits.
"""

import json
import os
import signal
import subprocess
import sys
import time

import pytest

LIMACTL = """\
import json, os, sys, time
path = os.environ["LIMACTL_RECORD"]
with open(path + ".new", "w") as stream:
    json.dump({"pid": os.getpid(), "argv": sys.argv[1:]}, stream)
os.replace(path + ".new", path)
time.sleep(float(os.environ["LIMACTL_SECONDS"]))
"""


@pytest.fixture
def reaper(tmp_path):
    script = tmp_path / "limactl.py"
    script.write_text(LIMACTL)
    limactl = tmp_path / "limactl"
    limactl.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    limactl.chmod(0o700)
    record = tmp_path / "limactl.json"
    started = []

    def launch(seconds=600):
        env = {**os.environ, "FIRM_REAL_LIMACTL": str(limactl),
               "LIMACTL_RECORD": str(record), "LIMACTL_SECONDS": str(seconds)}
        process = subprocess.Popen(
            [sys.executable, "-I", "-m", "firm_sandbox.usernet_child",
             "--endpoint", "ep.sock", "--listen", "up.sock"],
            stdin=subprocess.PIPE, env=env,
        )
        started.append(process)
        deadline = time.monotonic() + 10
        while not record.exists():
            assert process.poll() is None and time.monotonic() < deadline, "usernet never ran"
            time.sleep(0.01)
        return process, json.loads(record.read_text())

    yield launch
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdin.close()


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_usernet_gets_the_filter_arguments_and_ends_when_the_filter_goes(reaper):
    process, usernet = reaper()
    assert usernet["argv"] == ["usernet", "--endpoint", "ep.sock", "--listen", "up.sock"]
    process.stdin.close()  # What a killed filter's exit does.
    assert process.wait(timeout=10) == 0
    assert gone(usernet["pid"])


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_stop_signal_ends_usernet_too(reaper, sig):
    process, usernet = reaper()
    process.send_signal(sig)
    assert process.wait(timeout=10) == 0
    assert gone(usernet["pid"])


def test_the_reaper_ends_once_usernet_has_exited(reaper):
    process, usernet = reaper(seconds=0)
    assert process.wait(timeout=10) == 0  # Its stdin is still open.
    assert gone(usernet["pid"])
