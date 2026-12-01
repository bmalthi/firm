"""suite.sh, the shared start of every Swift suite, ends a suite that is signalled."""

import subprocess
import sys
from pathlib import Path

import pytest

SUITE = Path(__file__).resolve().parent / "suite.sh"


@pytest.mark.skipif(sys.platform != "darwin", reason="the suites build under /private/tmp")
@pytest.mark.parametrize("signal", ["HUP", "INT", "TERM"])
def test_a_signalled_suite_stops_and_removes_its_build(tmp_path, signal):
    script = tmp_path / "test-signalled.sh"
    script.write_text(
        f'. "{SUITE}"\n'
        'echo "$suite_build"\n'
        f"kill -s {signal} $$\n"
        "echo continued\n"
    )
    result = subprocess.run(["sh", str(script)], capture_output=True, text=True, timeout=30)
    build, *rest = result.stdout.splitlines()
    assert rest == []  # Nothing after the signal ran, so no later check can read as passed.
    assert result.returncode != 0
    assert not Path(build).exists()
