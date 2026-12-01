"""Scripts the host copies into the role VM and runs there.

Each module is standard library only and never imports the host package; the
launchers and the LLM CLI load ``guest_support`` from their own directory, and
``guest_support`` loads the sandbox's ``strict_json`` from its own. This package's
``__init__`` runs on the host only.
"""

from pathlib import Path

from firm_sandbox import strict_json

from . import guest_support


def support_files() -> dict[str, bytes]:
    """The helpers every staged guest script loads by path, under the names it loads them.

    Every spec that stages a guest script stages these beside it.
    """
    return {
        "guest-support": Path(guest_support.__file__).read_bytes(),
        "strict-json": Path(strict_json.__file__).read_bytes(),
    }
