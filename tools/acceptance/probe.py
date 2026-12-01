"""What the Linux dispatcher checks share: a deterministic probe provider and the drain.

Not itself a check. Each check subclasses `ProbeProvider` with its own `build_spec`.
"""

import json
import time
from types import SimpleNamespace


def probe_rows(logs, marker):
    """The JSON object lines in `logs` whose `probe` field is `marker`; others are skipped."""
    rows = []
    for line in logs.splitlines():
        if not line.startswith(b"{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("probe") == marker:
            rows.append(row)
    return rows


class ProbeProvider:
    """Runs a deterministic guest program; it succeeds when the program prints its marker."""

    name = model = "probe"
    marker = "complete"
    failure = SimpleNamespace(kind="probe", category="unknown")

    def validate_credentials(self):
        return None

    def build_summary_spec(self, request, layout):
        raise NotImplementedError("probe only executes roles")

    def parse_summary(self, logs, exit_code):
        raise NotImplementedError("probe only executes roles")

    def parse_usage(self, logs):
        return None

    def parse_tool_calls(self, logs):
        return {}

    def parse_subscription(self, logs):
        return None

    def parse_result(self, logs, exit_code):
        complete = bool(probe_rows(logs, self.marker))
        return SimpleNamespace(
            provider_session_id=None,
            success=exit_code == 0 and complete,
            error=None if complete else self.failure,
        )


def drain(runtime, dispatcher, seconds=60):
    """Stop dispatching and tick until the runtime has stopped; TimeoutError after `seconds`."""
    dispatcher.stop()
    deadline = time.monotonic() + seconds
    while (state := runtime.status()["state"]) != "stopped":
        if time.monotonic() > deadline:
            raise TimeoutError(f"Runtime drain did not finish in {seconds} s (state {state})")
        dispatcher.tick()
        time.sleep(0.2)
