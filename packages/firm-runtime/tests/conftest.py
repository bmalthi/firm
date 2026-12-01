import re

import pytest

from firm_runtime.prompt_resources import prompt, render

HEADING = re.compile(r"^(#{1,6}) +(.+?) *$", re.MULTILINE)
IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*")


class MarkedPrompts:
    """Prompt text resolved by its markers rather than its wording.

    Prompt tests check what the runtime assembles: which named resource blocks a prompt
    contains, which headed sections it has, and which machine-readable names (tools,
    fields, codes) it mentions. Editing a sentence inside a block changes none of these.
    """

    @staticmethod
    def sections(text: str) -> dict[str, str]:
        """Each markdown heading's title mapped to the text under it."""
        found = list(HEADING.finditer(text))
        return {
            heading[2]: text[heading.end():following.start() if following else len(text)].strip()
            for heading, following in zip(found, [*found[1:], None], strict=True)
        }

    @staticmethod
    def identifiers(text: str) -> set[str]:
        """Whole tokens, so ``host`` is not found inside ``network_host``."""
        return set(IDENTIFIER.findall(text))

    @staticmethod
    def blocks(text: str, group: str, *keys: str, **values) -> set[str]:
        """Which of the group's named templates appear, rendered exactly, in the text."""
        return {key for key in keys if render(group, key, **values) in text}

    @staticmethod
    def restated(source: str, text: str, words: int = 4) -> set[str]:
        """Runs of ``words`` consecutive words from resource ``source`` that recur in text."""
        def normalized(value):
            return re.sub(r"[^\w'’ -]", " ", value).split()

        tokens = normalized(prompt(source))
        haystack = f" {' '.join(normalized(text))} "
        runs = (" ".join(tokens[i:i + words]) for i in range(len(tokens) - words + 1))
        return {run for run in runs if f" {run} " in haystack}


@pytest.fixture(autouse=True)
def temporary_home(tmp_path_factory, monkeypatch):
    """Point HOME, and so ``Path.home()`` and ``~``, at a fresh directory for every test.

    No runtime test may read or write the developer's real home. The owner credentials
    directory (``accounts.CREDENTIALS_DIR``, also used by ``github_app``) is a ``~`` path
    expanded at use, so saved logins and App keys land here too. A test that needs a
    particular home sets HOME itself afterwards, which overrides this one. Module-level
    constants computed at import time keep the value they were built with.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def marked_prompts() -> MarkedPrompts:
    return MarkedPrompts()
