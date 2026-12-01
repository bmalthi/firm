"""The repository's example mandates initialize a firm with the starter configuration."""

import json
import sys
from pathlib import Path

import pytest

from firm_runtime import accounts
from firm_runtime.cli import main
from firm_runtime.onboarding import generated_files

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
MANDATES = sorted(EXAMPLES.glob("*/mandate.md"))


def _invoke(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["firm", *map(str, args)])
    main()
    return json.loads(capsys.readouterr().out)


def test_examples_have_mandates():
    assert (EXAMPLES / "miniature-city" / "mandate.md") in MANDATES


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("mandate", MANDATES, ids=lambda path: path.parent.name)
def test_example_mandate_initializes_with_starter_configuration(
    tmp_path, monkeypatch, capsys, provider, mandate
):
    monkeypatch.setattr(accounts, "CREDENTIALS_DIR", tmp_path / "credentials")
    directory = tmp_path / f"2026-09-22_{mandate.parent.name}"
    directory.mkdir()
    files = generated_files(directory, provider, mandate.read_text())
    for name in ("firm.toml", "mandate.md"):
        path = directory / name
        path.write_text(files[path])
    result = _invoke(monkeypatch, capsys, "init", directory)
    assert result["firm"]["firm_id"] == directory.name
    assert result["firm"]["state"] == "stopped"
    assert _invoke(monkeypatch, capsys, "status", directory)["active"] == []
