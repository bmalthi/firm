"""Sanitized evidence shared by the integrated provider acceptance checks."""

import copy
import json
import re
import tempfile
from pathlib import Path

from firm_runtime.agy_auth import profile_home
from firm_runtime.provider_contract import ProviderSetupError
from firm_runtime.providers import Providers
from firm_runtime.runtime import Runtime
from firm_runtime.store import Store
from tools.acceptance.agy_protocol import analyze

PROVIDERS = ("codex", "claude", "agy")
AGY_MODELS = {
    f"{model}-{effort}"
    for model in ("gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-4-argon")
    for effort in ("low", "medium", "high")
}


def selected_profile(source, name, provider=None):
    profile = dict(source["profiles"][name])
    profile.pop("alternates", None)
    if profile["provider"] not in PROVIDERS:
        raise ValueError("Unsupported acceptance provider")
    if provider is not None and profile["provider"] != provider:
        raise ValueError("--profile must select --provider")
    accounts = {key: source["accounts"][key] for key in profile["accounts"]}
    if profile["provider"] == "agy":
        for account in accounts.values():
            if account.get("provider") != "agy":
                raise ValueError("AGY acceptance requires AGY accounts")
            try:
                profile_home(account.get("auth_file", ""))
            except (ProviderSetupError, TypeError, ValueError):
                raise ValueError("AGY acceptance requires a dedicated profile auth_file") from None
    return profile, accounts


def preflight(config):
    """Refuse, before any evidence exists, a run whose provider preflight fails.

    This is the runtime's own `Providers.preflight`, run against a throwaway database
    holding `config`, so the holds a failure places land nowhere the run keeps. Like the
    other refusals it leaves nothing behind, and the same command can be retried once the
    owner has signed in again.
    """
    with tempfile.TemporaryDirectory(prefix="firm-acceptance-preflight-") as scratch:
        runtime = Runtime(Store.scratch(Path(scratch) / "firm.sqlite3"))
        runtime.lifecycle.initialize(
            "acceptance-preflight", "Provider preflight.", copy.deepcopy(config)
        )
        failures = Providers(runtime).preflight()["failures"]
    if failures:
        raise SystemExit(f"Provider preflight failed: {failures}; run `firm login` and retry")


def agy_projection_evidence(raw):
    """Check an AGY access projection; returns only fixed labels and booleans."""
    result = {'kind': 'agy-access', 'access_only': False,
              'no_refresh_token': False, 'no_email': False, 'passed': False}
    try:
        def unique(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError('duplicate key')
                value[key] = item
            return value
        document = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(document, dict) or not isinstance(document.get('token'), dict):
            return result
        token = document['token']
        result['no_refresh_token'] = token.get('refresh_token', '') == ''
        result['no_email'] = 'email' not in document and 'email' not in token
        result['access_only'] = (
            set(document) == {'auth_method', 'token'}
            and isinstance(document['auth_method'], str) and bool(document['auth_method'])
            and {'access_token', 'token_type', 'expiry'} <= set(token)
            and set(token) <= {'access_token', 'token_type', 'expiry',
                               'refresh_token', 'expires_in'}
            and isinstance(token['access_token'], str) and bool(token['access_token'].strip())
            and token['token_type'] == 'Bearer'
            and isinstance(token['expiry'], str) and bool(token['expiry'])
            and ('expires_in' not in token or
                 (type(token['expires_in']) is int and token['expires_in'] >= 0))
            and result['no_refresh_token'] and result['no_email'])
        result['passed'] = result['access_only']
    except (ValueError, TypeError, UnicodeError, RecursionError):
        pass
    return result


def agy_launch_evidence(spec):
    """Inspect the actual staged bytes, without re-projecting away a leak."""
    projection = agy_projection_evidence(spec.secrets.get("provider-auth", b""))
    try:
        argv = json.loads(spec.env.get("FIRM_AGY_ARGV", "null"))
        model = argv[argv.index("--model") + 1]
        model = model if model in AGY_MODELS else None
    except (ValueError, TypeError, AttributeError, IndexError):
        model = None
    mode = spec.env.get("FIRM_AGY_MODE")
    mode = mode if mode in {"role", "tool_free"} else None
    return {"provider": "agy", "route": "native-subscription", "mode": mode,
            "native_model": model, "credential_projection": projection,
            "quota": "unavailable", "context": "unavailable",
            "passed": projection["passed"] and model is not None and mode is not None}


def capture_agy_launches(box, directory):
    """Observe role/summary RunSpecs at the real sandbox boundary."""
    start, launches = box.start, {}

    def capture(spec):
        if "FIRM_AGY_MODE" in spec.env:
            receipt = agy_launch_evidence(spec)
            launches[spec.run_id] = receipt
            (directory / f"{spec.run_id}.launch.json").write_text(json.dumps(receipt, indent=2))
            if not receipt["passed"]:
                raise ValueError("AGY launch route or access projection failed acceptance")
        return start(spec)

    box.start = capture
    return launches


def agy_output_evidence(logs, *, expected_model=None, expected_id=None, exit_code=0):
    stream = logs
    lines = stream.splitlines(keepends=True)
    if lines and expected_id is not None:
        try:
            first = json.loads(lines[0])
        except (ValueError, UnicodeError):
            first = None
        # The launcher emits this before native output. Check its exact identity
        # before passing the native stream to the acceptance protocol parser.
        if first == {"type": "firm.agy_expected_session", "conversation_id": expected_id}:
            stream = b"".join(lines[1:])
    evidence = analyze(stream, exit_code, expected_conversation_id=expected_id)
    model = evidence["resolved_model"]
    model = model if model in AGY_MODELS else None
    return {
        "protocol_complete": evidence["protocol_complete"], "success": evidence["success"],
        "native_model": model, "model_matches": model is not None and model == expected_model,
        "resume_requested": expected_id is not None,
        "conversation_matches": evidence["protocol_complete"] if expected_id is not None else None,
        "tool_steps": sum(evidence["tool_steps"].values()),
        "failed_tool_steps": sum(evidence["failed_tool_steps"].values()),
        "firm_tool_seen": any(name.startswith("mcp_firm_") for name in evidence["tool_steps"]),
        "native_cumulative_usage": evidence["native_cumulative_usage"],
    }


def native_id_from_output(logs):
    """Keep a native ID only in memory for equality checks, never in JSON evidence."""
    for line in logs.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict) and event.get("event") == "init":
            value = event.get("conversation_id")
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
                return value
    return None
