"""The acceptance checks' probe providers answer with the runtime's own result type.

The dispatcher reads every member of a `ProviderResult` (`interrupted` among them), so a
probe that returned a look-alike broke the live checks the first time the contract grew.
"""

import typing

import pytest

from firm_runtime.provider_contract import ErrorKind, FailureCategory, ProviderResult
from tools.acceptance import cleanup, dispatcher, llm_cli, probe, requests
from tools.acceptance.mac import all_stations, dispatcher_lease

PROVIDERS = [
    probe.ProbeProvider,
    dispatcher.ProbeProvider,
    cleanup.ProbeProvider,
    llm_cli.ProbeProvider,
    requests.ProbeProvider,
    all_stations.ProbeProvider,
    dispatcher_lease.ProbeProvider,
]
def completed(cls):
    """The log a completed probe prints: its marker row, and the Mac probes' event."""
    marker = getattr(cls, "marker", "complete")
    return f'{{"probe": "{marker}"}}\n{{"event": "complete"}}\n'.encode()


def provider(cls):
    if cls is llm_cli.ProbeProvider:
        # It keeps the verdict it judges, so it is built as the check builds it.
        return cls("codex", "nonce", 120)
    # The others' parse_result reads nothing their constructors (a firm, a box) set up.
    return cls.__new__(cls)


@pytest.mark.parametrize("cls", PROVIDERS, ids=lambda cls: f"{cls.__module__}")
@pytest.mark.parametrize("exit_code", [0, 1])
def test_every_probe_answers_a_failed_run_with_the_runtimes_result(cls, exit_code):
    result = provider(cls).parse_result(b"no marker here\n", exit_code)
    assert type(result) is ProviderResult
    assert result.success is False and result.interrupted is False
    assert result.error.kind in typing.get_args(ErrorKind)
    assert result.error.category in typing.get_args(FailureCategory)
    assert result.error.exit_code == exit_code


@pytest.mark.parametrize("complete, exit_code, message", [
    (False, 0, "The probe program exited 0 without printing its completion marker"),
    (True, 3, "The probe program printed its completion marker but exited 3"),
    (False, 3, "The probe program exited 3 without printing its completion marker"),
])
def test_a_failed_probe_says_whether_it_printed_its_marker_and_how_it_exited(
    complete, exit_code, message,
):
    error = probe.probe_result(complete, exit_code, name="probe").error
    assert error.message == message and error.exit_code == exit_code


def test_the_llm_cli_probe_keeps_the_verdict_from_the_output_the_runtime_judged():
    """The check reads its verdict from the bytes the runtime handed the provider, not
    from a sandbox call the dispatcher may not make: polls of the running run, its exit,
    and a later run without the marker."""
    judged = provider(llm_cli.ProbeProvider)
    marked = b'starting\n{"probe": "llm_cli", "fresh_ok": true}\n'
    for logs, exit_code in ((b"starting\n", 0), (b"starting\n", 0), (marked, 0), (marked, 0),
                            (b"second run\n", 1), (b'{"probe": "llm_cli"}\n', 0)):
        judged.parse_result(logs, exit_code)
    assert judged.verdict == {"probe": "llm_cli", "fresh_ok": True}


@pytest.mark.parametrize("cls", PROVIDERS, ids=lambda cls: f"{cls.__module__}")
def test_every_probe_answers_a_completed_run_with_the_runtimes_result(cls):
    result = provider(cls).parse_result(completed(cls), 0)
    assert type(result) is ProviderResult
    assert result.success is True and result.error is None
