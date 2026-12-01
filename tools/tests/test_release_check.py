from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "release_check", Path(__file__).resolve().parents[1] / "release_check.py"
)
release_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_check)


@pytest.fixture
def synthetic_release(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    package = root / "packages/firm-runtime"
    source = package / "src/firm_runtime"
    (source / "resources").mkdir(parents=True)
    (source / "__init__.py").write_bytes(b"current module\n")
    (source / "resources/starter_mandate.md").write_bytes(b"current starter\n")
    package.mkdir(exist_ok=True)
    (package / "README.md").write_bytes(b"package README\n")
    (package / "pyproject.toml").write_bytes(b"[project]\nversion='0.1.0'\n")
    (root / "LICENSE").write_bytes(b"license\n")
    (root / "NOTICE").write_bytes(b"notice\n")
    monkeypatch.setattr(release_check, "ROOT", root)
    return root, package, source


def test_packaged_assets_are_read_from_the_current_root_without_finder_metadata(
    synthetic_release,
):
    _root, _package, source = synthetic_release
    (source / "resources/.DS_Store").write_bytes(b"finder")

    assert release_check.packaged_assets() == {
        "firm-runtime": ("firm_runtime/resources/starter_mandate.md",),
        "firm-sandbox": (),
    }
    assert ".DS_Store" not in "\n".join(release_check.package_source_files("firm-runtime"))


def _wheel(path: Path, source: Path, *, fault: str | None = None) -> None:
    headers = [
        "Name: firm-runtime",
        "Version: 0.1.0",
        "License-Expression: Apache-2.0",
        "Requires-Python: >=3.12",
        "Project-URL: Source, https://github.com/bmalthi/firm",
        "Requires-Dist: firm-sandbox==0.1.0",
    ]
    if fault != "no-content-type":
        headers.append("Description-Content-Type: text/markdown")
    readme = {"no-readme": "", "stale-readme": "old README\n"}.get(
        fault, (source.parents[1] / "README.md").read_text()
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "firm_runtime-0.1.0.dist-info/METADATA", "\n".join(headers) + "\n\n" + readme
        )
        archive.writestr("firm_runtime-0.1.0.dist-info/licenses/LICENSE", b"license\n")
        archive.writestr("firm_runtime-0.1.0.dist-info/licenses/NOTICE", b"notice\n")
        if fault == "finder":
            archive.writestr("firm_runtime/resources/.DS_Store", b"finder")
        for file in source.rglob("*"):
            if not file.is_file():
                continue
            relative = file.relative_to(source).as_posix()
            if fault == "missing" and relative.endswith("starter_mandate.md"):
                continue
            contents = file.read_bytes()
            if fault == "stale" and relative == "__init__.py":
                contents = b"stale module\n"
            archive.writestr(f"firm_runtime/{relative}", contents)


def _sdist(path: Path, package: Path, source: Path, *, fault: str | None = None) -> None:
    with tarfile.open(path, "w:gz") as archive:
        files = {}
        if fault == "nested-license":
            # A correct nested copy listed first must not stand in for a stale top-level file.
            files["tests/fixtures/LICENSE"] = b"license\n"
        files |= {
            "LICENSE": b"stale license\n" if fault == "nested-license" else b"license\n",
            "NOTICE": b"notice\n",
            "README.md": (package / "README.md").read_bytes(),
            "pyproject.toml": (package / "pyproject.toml").read_bytes(),
        }
        for file in source.rglob("*"):
            if file.is_file():
                relative = f"src/firm_runtime/{file.relative_to(source).as_posix()}"
                if fault == "missing" and relative.endswith("starter_mandate.md"):
                    continue
                contents = file.read_bytes()
                if fault == "stale" and relative.endswith("__init__.py"):
                    contents = b"stale module\n"
                files[relative] = contents
        if fault == "finder":
            files["tests/.DS_Store"] = b"finder"
        for name, contents in files.items():
            member = tarfile.TarInfo(f"firm-runtime-0.1.0/{name}")
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))


@pytest.mark.parametrize("artifact_kind", ["wheel", "sdist"])
@pytest.mark.parametrize("fault", [None, "stale", "missing"])
def test_release_archive_source_bytes_match_current_checkout(
    tmp_path, synthetic_release, artifact_kind, fault
):
    root, package, source = synthetic_release
    distribution = root / "dist"
    distribution.mkdir()
    if artifact_kind == "wheel":
        path = distribution / "firm_runtime-0.1.0-py3-none-any.whl"
        _wheel(path, source, fault=fault)
    else:
        path = distribution / "firm-runtime-0.1.0.tar.gz"
        _sdist(path, package, source, fault=fault)

    if fault is None:
        if artifact_kind == "wheel":
            release_check.verify_wheel(path, "firm-runtime", "0.1.0")
        else:
            release_check.verify_sdist(path, "firm-runtime", "0.1.0", rebuild=False)
    else:
        with pytest.raises(RuntimeError, match="current checkout|missing packaged files"):
            if artifact_kind == "wheel":
                release_check.verify_wheel(path, "firm-runtime", "0.1.0")
            else:
                release_check.verify_sdist(path, "firm-runtime", "0.1.0", rebuild=False)


@pytest.mark.parametrize(
    "fault, message",
    [
        ("no-content-type", "Markdown README description"),
        ("no-readme", "README description"),
        ("stale-readme", "README description"),
        ("finder", "Finder metadata"),
    ],
)
def test_wheel_requires_markdown_readme_and_rejects_finder_metadata(
    synthetic_release, fault, message
):
    root, _package, source = synthetic_release
    path = root / "firm_runtime-0.1.0-py3-none-any.whl"
    _wheel(path, source, fault=fault)
    with pytest.raises(RuntimeError, match=message):
        release_check.verify_wheel(path, "firm-runtime", "0.1.0")


@pytest.mark.parametrize(
    "fault, message",
    [("finder", "Finder metadata"), ("nested-license", "stale or different LICENSE")],
)
def test_sdist_checks_top_level_files_and_rejects_finder_metadata(
    synthetic_release, fault, message
):
    root, package, source = synthetic_release
    path = root / "firm-runtime-0.1.0.tar.gz"
    _sdist(path, package, source, fault=fault)
    with pytest.raises(RuntimeError, match=message):
        release_check.verify_sdist(path, "firm-runtime", "0.1.0", rebuild=False)


@pytest.mark.parametrize("tag", ["", "{version}", "vv{version}", "v{version}.post1"])
def test_release_tag_must_be_the_exact_v_prefixed_version(monkeypatch, tag):
    project = release_check.ROOT / "packages/firm-runtime/pyproject.toml"
    version = tomllib.loads(project.read_text())["project"]["version"]
    monkeypatch.setattr(
        release_check, "run", lambda *args, **kwargs: pytest.fail("must refuse before building")
    )
    with pytest.raises(RuntimeError, match="does not match release v"):
        release_check.main(["--tag", tag.format(version=version)])


def test_sdist_tests_install_the_unpacked_tree_and_run_its_own_suite_there(
    tmp_path, synthetic_release, monkeypatch
):
    root, package, source = synthetic_release
    (root / "pyproject.toml").write_text(
        '[dependency-groups]\ndev = ["firm-runtime", "httpx", "pytest>=9,<10", "ruff>=0.16,<1"]\n'
    )
    (package / "tests").mkdir()
    sdist = root / "firm-runtime-0.1.0.tar.gz"
    _sdist(sdist, package, source)
    sandbox_wheel = root / "dist/firm_sandbox-0.1.0-py3-none-any.whl"
    temporary = tmp_path / "sdist-tests"
    temporary.mkdir()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "owner-secret")
    commands = []

    def record(command, *, cwd, env=None):
        commands.append((command, cwd, env))
        return "12 passed in 0.10s\n" if "pytest" in command else ""

    monkeypatch.setattr(release_check, "run", record)
    result = release_check.run_sdist_tests(sdist, "firm-runtime", [sandbox_wheel], temporary)

    project = temporary / "source/firm-runtime-0.1.0"
    venv, install, tests = commands
    assert venv[0][:2] == ["uv", "venv"]
    python = str(temporary / "venv/bin/python")
    assert install[0] == [
        "uv", "pip", "install", "--python", python,
        str(project), str(sandbox_wheel), "httpx", "pytest>=9,<10",
    ]
    assert (project / "pyproject.toml").read_bytes() == (package / "pyproject.toml").read_bytes()
    assert tests[0][:3] == [python, "-I", "-m"] and tests[0][3] == "pytest"
    assert tests[0][-2:] == ["-m", "not integration"]
    assert tests[1] == project
    for _command, _cwd, env in (install, tests):
        assert env["HOME"] == str(temporary / "home")
        assert "ANTHROPIC_API_KEY" not in env
    assert result == {
        "package": "firm-runtime", "sdist": sdist.name, "result": "12 passed in 0.10s"
    }


def test_release_runs_each_sdist_suite_with_only_its_sibling_wheels(
    tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    distribution = root / "dist"
    distribution.mkdir(parents=True)
    pin = 'dependencies = ["firm-sandbox==0.1.0"]'
    for name, extra in (("firm-runtime", pin), ("firm-sandbox", "")):
        project = root / "packages" / name
        project.mkdir(parents=True)
        (project / "pyproject.toml").write_text(f'[project]\nversion = "0.1.0"\n{extra}\n')
        module = name.replace("-", "_")
        (distribution / f"{module}-0.1.0-py3-none-any.whl").write_bytes(b"wheel")
        (distribution / f"{module}-0.1.0.tar.gz").write_bytes(b"sdist")
    monkeypatch.setattr(release_check, "ROOT", root)
    monkeypatch.setattr(release_check, "run", lambda command, **kwargs: "")
    monkeypatch.setattr(
        release_check, "verify_wheel",
        lambda path, name, version: {"file": f"dist/{path.name}", "sha256": path.name},
    )
    monkeypatch.setattr(
        release_check, "verify_sdist",
        lambda path, name, version, rebuild: {"sha256": path.name},
    )
    monkeypatch.setattr(release_check, "smoke_install", lambda *args: {"installed": True})
    suites = {}

    def run_sdist_tests(sdist, name, dependencies, temporary):
        suites[name] = (sdist.name, [path.name for path in dependencies])
        return {"package": name}

    monkeypatch.setattr(release_check, "run_sdist_tests", run_sdist_tests)

    assert release_check.main(["--no-build"]) == 0
    assert suites == {
        "firm-runtime": ("firm_runtime-0.1.0.tar.gz", ["firm_sandbox-0.1.0-py3-none-any.whl"]),
        "firm-sandbox": ("firm_sandbox-0.1.0.tar.gz", []),
    }
    evidence = json.loads((distribution / "release-evidence.json").read_text())
    assert evidence["checks"]["sdist_tests"] == "passed"
    assert set(evidence["sdist_test_details"]) == set(release_check.PACKAGES)

    suites.clear()
    assert release_check.main(["--no-build", "--no-install"]) == 0
    assert suites == {}
    evidence = json.loads((distribution / "release-evidence.json").read_text())
    assert evidence["checks"]["sdist_tests"] == "skipped"


def test_sdist_test_requirements_are_the_dev_group_without_workspace_packages_or_ruff():
    requirements = release_check.sdist_test_requirements()
    assert any(requirement.startswith("pytest") for requirement in requirements)
    assert not [
        requirement for requirement in requirements
        if requirement.startswith(("ruff", *release_check.PACKAGES))
    ]


def test_isolated_install_resolves_repository_wheel_paths_before_changing_cwd(
    tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    wheel = root / "dist/firm_runtime-0.1.0-py3-none-any.whl"
    wheel.parent.mkdir(parents=True)
    wheel.write_bytes(b"synthetic wheel")
    temporary = tmp_path / "install"
    temporary.mkdir()
    monkeypatch.setattr(release_check, "ROOT", root)
    monkeypatch.setenv("OPENAI_API_KEY", "owner-openai-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "owner-claude-secret")
    monkeypatch.setenv("FIRM_CREDENTIALS_DIR", str(tmp_path / "owner-credentials"))
    commands = []

    def record(command, *, cwd, env=None):
        commands.append((command, cwd, env))
        if len(command) >= 2 and command[1] == "init":
            return json.dumps({"firm": {"firm_id": Path(command[2]).name}})
        if len(command) >= 2 and command[1] == "analyze":
            return json.dumps({"coverage": {"complete": True}})
        return ""

    monkeypatch.setattr(release_check, "run", record)

    def check(command, *, cwd, env, check, capture_output, text):
        assert capture_output
        assert command[1:3] == ["check", str(temporary / "2026-10-28_release-smoke")]
        assert env["HOME"] == str(temporary / "home")
        assert env["XDG_CONFIG_HOME"] == str(temporary / "home/.config")
        assert env["XDG_DATA_HOME"] == str(temporary / "home/.local/share")
        assert "OPENAI_API_KEY" not in env
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
        assert "FIRM_CREDENTIALS_DIR" not in env
        return subprocess.CompletedProcess(
            command,
            0,
            json.dumps(
                {
                    "initialized": True,
                    "ok": True,
                    "checks": [
                        {"check": name, "status": "good"}
                        for name in (
                            "directory",
                            "database",
                            "mandate",
                            "firm_config",
                            "firm_config_consistency",
                            "mandate_consistency",
                            "sandbox_config",
                        )
                    ]
                    + [{"check": "credentials", "status": "skipped"}],
                }
            ),
            "",
        )

    monkeypatch.setattr(release_check.subprocess, "run", check)
    release_check.smoke_install(
        [Path("dist/firm_runtime-0.1.0-py3-none-any.whl")],
        {"firm-runtime": "0.1.0", "firm-sandbox": "0.1.0"},
        temporary,
    )

    install = next(
        command for command, _cwd, _env in commands if command[1:3] == ["pip", "install"]
    )
    assert install[-1] == str(wheel.resolve())
    assert Path(install[-1]).is_file()
    assert commands[1][1] == temporary
    firm_commands = {
        command[1]
        for command, _cwd, _env in commands
        if len(command) > 1 and Path(command[0]).name == "firm"
    }
    assert {"init", "analyze"} <= firm_commands
    assert "starter_mandate.md" in "\n".join(
        command[-1] for command, _cwd, _env in commands if "-c" in command
    )
