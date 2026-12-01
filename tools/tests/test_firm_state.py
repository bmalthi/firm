"""The repository's packages are one development release."""

import tomllib
from pathlib import Path

from firm_sandbox.release import release_identifier

ROOT = Path(__file__).resolve().parents[2]


def test_package_versions_and_runtime_sandbox_pin_are_one_release():
    runtime = tomllib.loads((ROOT / "packages/firm-runtime/pyproject.toml").read_text())
    sandbox = tomllib.loads((ROOT / "packages/firm-sandbox/pyproject.toml").read_text())
    version = sandbox["project"]["version"]
    assert runtime["project"]["version"] == version
    assert f"firm-sandbox=={version}" in runtime["project"]["dependencies"]
    assert release_identifier() == version
