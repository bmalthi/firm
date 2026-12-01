"""The one install contract of both guest controllers: staged files are checked against
the host's bytes before any is installed."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from firm_sandbox import guest_control, linux_vm, mac_vm

# A checker that reads the lines as both VMs' do (GNU sha256sum on Linux, shasum on the
# Mac): the Mac's where the host has it, as a macOS host does, else GNU's.
CHECKER = "/usr/bin/shasum -a 256" if shutil.which("/usr/bin/shasum") else "sha256sum"


def _run(lines, tmp_path):
    """The install lines under ``set -eu``, with ``install`` standing in as an echo."""
    return subprocess.run(
        ["/bin/sh", "-c", f"set -eu\n{lines}\n"], cwd=tmp_path, capture_output=True, text=True,
        timeout=30, check=False,
    )


@pytest.mark.parametrize("driver", [linux_vm, mac_vm])
def test_a_staged_copy_that_differs_from_the_hosts_bytes_is_never_installed(tmp_path, driver):
    source = tmp_path / "controller.py"
    source.write_bytes(b"the controller")
    files = guest_control.controller_files(source, driver.CONTROLLER)
    staged = {path: str(tmp_path / f"staged-{index}") for index, path in enumerate(files)}
    for path, content in files.items():
        Path(staged[path]).write_bytes(content)
    lines = guest_control.staged_install(
        files, staged, checksum=CHECKER, install="echo installed", group="wheel"
    )
    intact = _run(lines, tmp_path)
    assert intact.returncode == 0, intact.stderr
    controller, decoder = files
    assert intact.stdout.splitlines() == [
        f"installed -m 755 -o root -g wheel {staged[controller]} {controller}",
        f"installed -m 644 -o root -g wheel {staged[decoder]} {decoder}",
    ]
    # A copy cut short on its way, or either file changed after staging.
    for path in files:
        Path(staged[path]).write_bytes(files[path][:-1])
        refused = _run(lines, tmp_path)
        assert refused.returncode != 0 and "installed" not in refused.stdout
        Path(staged[path]).write_bytes(files[path])
