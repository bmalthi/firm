"""The repository's packages are one development release under one license."""

import tomllib
from pathlib import Path

import pytest

from firm_sandbox.release import release_identifier

ROOT = Path(__file__).resolve().parents[2]
WORKSPACE = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["uv"]["workspace"]


def test_package_versions_and_runtime_sandbox_pin_are_one_release():
    runtime = tomllib.loads((ROOT / "packages/firm-runtime/pyproject.toml").read_text())
    sandbox = tomllib.loads((ROOT / "packages/firm-sandbox/pyproject.toml").read_text())
    version = sandbox["project"]["version"]
    assert runtime["project"]["version"] == version
    assert f"firm-sandbox=={version}" in runtime["project"]["dependencies"]
    assert release_identifier() == version


@pytest.mark.parametrize("filename", ["LICENSE", "NOTICE"])
def test_package_license_files_match_the_repository_root(filename):
    root = (ROOT / filename).read_bytes()
    assert root
    assert WORKSPACE["members"]
    for package in WORKSPACE["members"]:
        assert (ROOT / package / filename).read_bytes() == root, package
