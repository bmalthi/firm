"""Keep operator docs in step with the code constants they quote."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml

from firm_runtime.provider_definitions import MODEL_ALIASES, PROVIDER_DEFINITIONS
from firm_sandbox.egress_proxy import (
    BASELINE_HOSTS,
    PROVIDER_BASELINE_HOSTS,
    TOOLING_BASELINE_HOSTS,
)

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
LINUX_BASE = ROOT / "packages/firm-sandbox/src/firm_sandbox/assets/linux-base.yaml"
PROVIDER_LABELS = {"Claude": "claude", "Codex": "codex", "AGY": "agy"}
BACKTICKED = re.compile(r"`([^`]+)`")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _paragraph(text: str, start: str) -> str:
    """The whitespace-normalized paragraph that begins with ``start``."""
    begin = text.index(start)
    end = text.find("\n\n", begin)
    return " ".join(text[begin : end if end != -1 else None].split())


def test_documented_enforce_allowlist_matches_baseline_hosts():
    lines = _text(DOCS / "installation.md").splitlines()
    marker = 'Stricter opt-in (`egress = "enforce"`)'
    start = next(i for i, line in enumerate(lines) if marker in line)
    documented = set()
    for line in lines[start + 1 :]:
        if not line.startswith("  * **") or ":**" not in line:
            break
        documented.update(BACKTICKED.findall(line.split(":**", 1)[1]))
    assert documented == set(BASELINE_HOSTS)


HOST_ENTRY = re.compile(r"[*a-z0-9.-]+")


@pytest.mark.parametrize(
    ("constant", "hosts"),
    [("PROVIDER_BASELINE_HOSTS", PROVIDER_BASELINE_HOSTS),
     ("TOOLING_BASELINE_HOSTS", TOOLING_BASELINE_HOSTS)],
)
def test_design_lists_each_baseline_tranche_exactly(constant, hosts):
    (line,) = [
        line for line in _text(ROOT / "design/sandbox.md").splitlines()
        if f"`{constant}`" in line
    ]
    documented = {
        entry for entry in BACKTICKED.findall(line.split(":**", 1)[1])
        if HOST_ENTRY.fullmatch(entry)
    }
    assert documented == set(hosts)


def test_documented_staffing_models_match_provider_definitions():
    def staffing(provider: str) -> tuple[str, str, str]:
        definition = PROVIDER_DEFINITIONS[provider]
        return (
            definition.staffing_low.model,
            definition.staffing_medium.model,
            definition.staffing_high.model,
        )

    install = _paragraph(_text(DOCS / "installation.md"), "* **Single-model account override:**")
    documented = {
        PROVIDER_LABELS[label]: models
        for *models, label in re.findall(r"`([^`]+)` / `([^`]+)` / `([^`]+)` for (\w+)", install)
    }
    assert documented == {provider: list(staffing(provider)) for provider in PROVIDER_DEFINITIONS}

    runtime = _paragraph(_text(DOCS / "runtime.md"), "Codex uses Terra")
    for label, provider in PROVIDER_LABELS.items():
        sentence = re.search(rf"\b{label} uses (.+?)(?=; |\. |$)", runtime)
        assert sentence, f"docs/runtime.md does not name {label}'s staffing models"
        assert set(BACKTICKED.findall(sentence.group(1))) == set(staffing(provider)), label


def test_documented_model_aliases_match_provider_definitions():
    runtime = _paragraph(_text(DOCS / "runtime.md"), "Explicit profiles, `[summary]`, and `[llm]`")
    names = "|".join(PROVIDER_LABELS)
    lists = r"((?:`[^`]+`/)*`[^`]+`)"
    documented: dict[str, dict[str, str]] = {}
    for section in re.finditer(rf"\b({names}) resolves (.+?)(?=; |\(|\. |$)", runtime):
        aliases = documented.setdefault(PROVIDER_LABELS[section.group(1)], {})
        # "`a`/`b` and `c`/`d` to `x`/`y`" maps both alias lists onto the same models.
        mappings = re.findall(rf"{lists}(?: and {lists})? to {lists}", section.group(2))
        for *alias_lists, models_list in mappings:
            models_found = BACKTICKED.findall(models_list)
            for alias_list in filter(None, alias_lists):
                names_found = BACKTICKED.findall(alias_list)
                assert len(names_found) == len(models_found), section.group(0)
                aliases.update(zip(names_found, models_found, strict=True))
    assert documented == {provider: dict(MODEL_ALIASES[provider]) for provider in MODEL_ALIASES}
    assert set(documented) == set(PROVIDER_DEFINITIONS)


def _guest_tool_versions() -> dict[str, str]:
    environment = yaml.safe_load(_text(LINUX_BASE))
    script = "\n".join(
        str(item.get("script", "")) for item in environment.get("provision", [])
    )
    return {
        "Claude Code": re.search(r"CLAUDE_CODE_VERSION=(\S+)", script).group(1),
        "Codex CLI": re.search(r"CODEX_VERSION=(\S+)", script).group(1),
        "AGY CLI": re.search(r"antigravity-cli/(\d+\.\d+\.\d+)-", script).group(1),
        "Node": re.search(r"NODE_MAJOR=(\d+)", script).group(1),
    }


# How each document states a guest tool version; the host's own Node is not the guest's.
VERSION_PHRASES = {
    "Claude Code": (r"\bClaude Code (\d+\.\d+\.\d+)\b",),
    "Codex CLI": (r"\bCodex CLI (\d+\.\d+\.\d+)\b",),
    "AGY CLI": (r"\bAGY CLI (\d+\.\d+\.\d+)\b", r"guest package pins CLI (\d+\.\d+\.\d+)"),
    "Node": (r"newest Node (\d+)\b",),
}


def test_documented_guest_tool_versions_match_linux_base():
    versions = _guest_tool_versions()
    documents = [
        ROOT / "README.md", *sorted(DOCS.glob("*.md")), *sorted((ROOT / "design").glob("*.md"))
    ]
    found: dict[str, set[tuple[str, str]]] = {name: set() for name in versions}
    for document in documents:
        text = " ".join(_text(document).split())
        for name, patterns in VERSION_PHRASES.items():
            for pattern in patterns:
                found[name].update(
                    (document.relative_to(ROOT).as_posix(), version)
                    for version in re.findall(pattern, text)
                )
    for name, version in versions.items():
        assert found[name], f"no document states the {name} guest version"
        stale = sorted(entry for entry in found[name] if entry[1] != version)
        assert not stale, f"{name} is {version} in linux-base.yaml: {stale}"


def _markdown_files() -> list[Path]:
    files = [ROOT / "README.md"]
    for folder in ("docs", "design", "examples", "tools", "packages"):
        files.extend(sorted((ROOT / folder).rglob("*.md")))
    return files


LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize(
    "document", _markdown_files(), ids=lambda path: path.relative_to(ROOT).as_posix()
)
def test_relative_markdown_links_resolve(document: Path):
    text = FENCE.sub("", _text(document))
    broken = []
    for target in LINK.findall(text):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE) or target.startswith("#"):
            continue
        path = unquote(target.split("#", 1)[0])
        resolved = (ROOT / path.lstrip("/")) if path.startswith("/") else document.parent / path
        if not resolved.exists():
            broken.append(target)
    assert not broken, f"{document.relative_to(ROOT)} links to missing files: {broken}"
