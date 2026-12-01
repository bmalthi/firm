"""The runtime's tests drive the file server through the sandbox's guest simulation.

``linux_guest_sim`` lives with the sandbox's tests, never in an installed package;
appended, so no module here is shadowed by one of the sandbox's tests.
"""

import sys
from pathlib import Path

SANDBOX_TESTS = Path(__file__).resolve().parents[2] / "firm-sandbox" / "tests"
if str(SANDBOX_TESTS) not in sys.path:
    sys.path.append(str(SANDBOX_TESTS))
