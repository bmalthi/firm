"""The filter process's entry point, as HostNetwork.start() runs it:
``python -I -m firm_sandbox.network_main <network.json>``."""

import runpy
import subprocess
import sys


def test_run_as_a_program_it_serves_the_configuration_it_is_given(monkeypatch, tmp_path):
    served = []
    monkeypatch.setattr("firm_sandbox.host_network.serve", served.append)
    monkeypatch.setattr(sys, "argv", ["network_main", str(tmp_path / "network.json")])
    runpy.run_module("firm_sandbox.network_main", run_name="__main__")
    assert served == [tmp_path / "network.json"]


def test_imported_it_starts_nothing(monkeypatch):
    served = []
    monkeypatch.setattr("firm_sandbox.host_network.serve", served.append)
    runpy.run_module("firm_sandbox.network_main")
    assert served == []


def test_the_filter_process_fails_on_a_configuration_it_cannot_read(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", "-m", "firm_sandbox.network_main", str(tmp_path / "none.json")],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0
    assert "FileNotFoundError" in result.stderr
