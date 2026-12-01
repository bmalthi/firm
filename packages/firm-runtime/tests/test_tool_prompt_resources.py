import json
from importlib.resources import files

import pytest

from firm_runtime.errors import ConfigurationError, FirmError
from firm_runtime.mcp_server import MANDATE_GUIDANCE, TOOL_DESCRIPTIONS, _rendered
from firm_runtime.prompt_resources import prompt, render
from firm_runtime.role_output import render_tool_result
from firm_runtime.runtime import Runtime
from firm_runtime.store import Store


def common_standing() -> str:
    """Common standing resources, for wording that must hold across all of them."""
    return "\n\n".join(prompt(n) for n in (
        "standing-physics.md", "standing-good-worker.md", "standing-limits.md"
    ))


def test_tool_descriptions_are_resource_backed_and_keep_registered_operations():
    resources = json.loads(prompt("tools.json"))
    expected_names = {
        "send",
        "reply",
        "peek",
        "introduce",
        "read",
        "dismiss",
        "clear",
        "set_reminder",
        "list_reminders",
        "cancel_reminder",
        "hire",
        "renew_temporary",
        "promote",
        "get_role",
        "find_roles",
        "org_tree",
        "revise_mandate",
        "fire",
        "retry",
        "handoff",
        "create_repository",
        "request_access",
        "mac_acquire", "mac_release", "mac_status",
        "desktop_status", "desktop_apps", "desktop_windows", "desktop_inspect",
        "desktop_launch", "desktop_action", "desktop_focus", "desktop_type", "desktop_press_key",
        "desktop_capture", "desktop_click", "desktop_drag", "desktop_scroll",
        "desktop_tap_sequence", "desktop_close_apps",
    }
    assert set(TOOL_DESCRIPTIONS) == expected_names
    assert MANDATE_GUIDANCE == resources["mandate_guidance"]
    for name in expected_names - {"hire", "revise_mandate"}:
        assert TOOL_DESCRIPTIONS[name] == resources[name]
    assert TOOL_DESCRIPTIONS["hire"] == render("tools", "hire", mandate_guidance=MANDATE_GUIDANCE)
    assert TOOL_DESCRIPTIONS["revise_mandate"] == render(
        "tools", "revise_mandate", mandate_guidance=MANDATE_GUIDANCE
    )
    assert "${" not in "".join(TOOL_DESCRIPTIONS.values())


def test_request_access_names_its_kinds_resources_and_refusals(marked_prompts):
    text = TOOL_DESCRIPTIONS["request_access"]
    preamble, kinds = text.split("Kinds:")
    assert {"kind", "resource", "purpose", "request_id"} <= marked_prompts.identifiers(preamble)
    assert {"network_host", "github_repository"} <= marked_prompts.identifiers(kinds)
    assert not {"network_host", "github_repository"} & marked_prompts.identifiers(preamble)
    assert {
        "granted", "pending", "cause", "refused",
        "access_kind_unknown", "access_resource_invalid", "github_not_configured",
        "github_unavailable", "access_denied",
    } <= marked_prompts.identifiers(kinds)
    assert "ask the owner" not in text.lower()


def test_mail_tool_descriptions_explain_deliverable_attachments(marked_prompts):
    for name in ("send", "reply"):
        assert "attachments" in marked_prompts.identifiers(TOOL_DESCRIPTIONS[name])
    assert "attachments" not in TOOL_DESCRIPTIONS["introduce"]


def test_role_text_describes_pending_answers_and_never_sends_a_role_to_the_owner(
    marked_prompts,
):
    common = " ".join(common_standing().split()).lower()
    assert "tell your manager so the owner" not in common
    assert "ask the owner" not in common
    assert "`access_denied`" not in common
    assert {"pending", "request_id", "cause"} <= marked_prompts.identifiers(
        prompt("standing-physics.md")
    )
    tools = json.loads(prompt("tools.json"))
    for name in ("mac_acquire", "request_access", "configuration_error"):
        assert "ask the owner" not in tools[name].lower()
    assert {"pending", "request_id", "cause"} <= marked_prompts.identifiers(
        TOOL_DESCRIPTIONS["mac_acquire"]
    )


def test_a_configuration_error_renders_as_one_message_and_other_errors_pass_through():
    def misconfigured():
        raise ConfigurationError("execution_profile is not configured for this firm")

    def mentions_account():
        raise FirmError("only the owner may change the account")

    with pytest.raises(FirmError) as raised:
        _rendered(misconfigured, "hire")()
    assert str(raised.value) == render("tools", "configuration_error")
    assert type(raised.value) is FirmError
    with pytest.raises(FirmError, match="only the owner may change the account"):
        _rendered(mentions_account, "hire")()


def test_hiring_with_an_unconfigured_profile_is_a_configuration_error(tmp_path):
    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    runtime.lifecycle.initialize(
        "test", "Build",
        {"max_active": 2, "staffing": False, "founder_profile": "d", "profiles": {"d": {}}},
    )
    runtime.start()
    founder = runtime.admit()
    runtime.mark_started(founder.activation_id)
    with pytest.raises(ConfigurationError, match="not configured"):
        runtime.lifecycle.hire(founder.employee_id, "scout", "Work", "nowhere", request_id="h")


def test_template_values_are_substituted_once_and_user_text_stays_literal():
    marker = "${employee_id} and {mandate} cost $$"
    result = render("results", "hire_queued", address=marker, employee_id="e1")
    assert result.count(marker) == 1
    assert "e1" in result
    assert render("tools", "hire", mandate_guidance=marker).count(marker) == 1
    rendered = render_tool_result("read", {
        "status": "read", "subject": "Literal", "message_id": "m1", "reader_id": "e1",
        "participants": [], "marked_read": [], "remaining": 0, "reread": True,
        "messages": [{"message_id": "m1", "author": {"employee_id": "founder"},
                      "created_at": 1700000000,
                      "body": marker}],
    })
    assert marker in rendered


def test_mac_guidance_describes_the_account_and_shared_machine_boundaries():
    standing = common_standing()
    acquire = TOOL_DESCRIPTIONS["mac_acquire"]
    lowered = " ".join(acquire.lower().split())
    assert "your own account" in lowered
    assert "ports, cpu and homebrew are shared" in lowered
    assert "not private" in lowered
    assert "optional Mac capability" not in standing


def test_capture_description_reports_success_path_and_save_failure(marked_prompts):
    fields = marked_prompts.identifiers(TOOL_DESCRIPTIONS["desktop_capture"])
    assert {"drive_path", "mac_path", "save_message"} <= fields


def test_action_result_guidance_comes_from_results_resources():
    assert render_tool_result("handoff", {"status": "saved", "next": "wait"}) == render(
        "controls", "saved"
    )
    assert render_tool_result("peek", {}).endswith(render("results", "no_unread_mail"))


def test_saved_handoff_orders_distinct_controls_once_and_omits_checklist():
    rendered = render_tool_result(
        "handoff",
        {
            "status": "saved",
            "next": "wait",
            "context_pressure": {
                "level": "handoff_required",
                "instruction": "Working memory is full.",
            },
            "operations_control": {
                "instruction": "The owner is pausing the firm.",
                "handoff_checklist": "FULL HANDOFF CHECKLIST",
            },
        },
    )
    pressure = "Operations: Working memory is full."
    drain = "Operations: The owner is pausing the firm."
    saved = render("controls", "saved")
    assert rendered.index(pressure) < rendered.index(drain) < rendered.index(saved)
    assert rendered.count(saved) == 1
    assert "FULL HANDOFF CHECKLIST" not in rendered

    duplicate = render_tool_result(
        "peek",
        {
            "context_pressure": {"level": "advisory", "instruction": "Same instruction."},
            "operations_control": {"instruction": "Same instruction."},
        },
    )
    assert duplicate.count("Operations: Same instruction.") == 1



def test_handoff_cleanup_parameter_and_description_contract(tmp_path, marked_prompts):
    from firm_runtime.prompt_records import role_tool_catalog

    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    tool = next(tool for tool in role_tool_catalog(runtime) if tool["name"] == "handoff")
    parameter = tool["inputSchema"]["properties"]["clean_up"]
    assert parameter["type"] == "boolean" and parameter["default"] is False
    assert "clean_up" not in tool["inputSchema"].get("required", [])
    assert parameter["description"].strip()
    assert "clean_up" in marked_prompts.identifiers(TOOL_DESCRIPTIONS["handoff"])



def test_handoff_keeps_baseline_mcp_annotations(tmp_path):
    from firm_runtime.mcp_server import build_server, registered_tools

    runtime = Runtime(Store.scratch(tmp_path / "firm.sqlite3"))
    server = build_server(runtime, "")
    tool = next(t for t in registered_tools(server) if t.name == "handoff")
    assert tool.annotations.readOnlyHint is False
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.annotations.openWorldHint is False


def test_disk_owner_mails_are_resource_backed():
    resources = json.loads(prompt("notices.json"))
    assert resources["linux_disk_low_subject"] == "Linux disk low"
    assert resources["linux_disk_recovered_subject"] == "Linux disk recovered"


def test_physics_and_limits_do_not_duplicate_authority_rules(marked_prompts):
    # Authority rules live only in standing-limits.md, the layer standing() appends last.
    assert list(marked_prompts.sections(prompt("standing-limits.md"))) == ["Limits"]
    for layer in ("standing-physics.md", "standing-good-worker.md"):
        text = prompt(layer)
        assert "Limits" not in marked_prompts.sections(text)
        assert marked_prompts.restated("standing-limits.md", text) == set()
    assert "access_denied" not in common_standing()


def test_prompts_use_us_english_and_llm_instructions_are_resource_backed():
    import re

    from firm_runtime.llm_service import LlmService

    _, secrets, _ = LlmService.launch_settings("http://firm.local/llm")
    assert secrets["llm-instructions"].decode() == prompt("runtime_llm.md") + "\n"
    uk_pattern = re.compile(
        r"\b(?:"
        r"behaviours?|organis(?:e|ed|ing|ations?)|"
        r"(?:un)?authoris(?:e|ed|ing)|"
        r"recognis(?:e|ed|ing|able)|"
        r"labell(?:ed|ing)|"
        r"cancell(?:ed|ing)|"
        r"honour(?:s|ed|ing)?|"
        r"labour(?:s|ed|ing)?|"
        r"artefacts?|"
        r"defences?|"
        r"fulfil(?:ment)?|"
        r"licences?|"
        r"specialis(?:e|ed|ing)|"
        r"synthesising|"
        r"favoured|"
        r"neighbour(?:ing|s)?|"
        r"acknowledgements?"
        r")\b",
        re.IGNORECASE,
    )
    def walk(directory, prefix=""):
        for entry in directory.iterdir():
            name = prefix + entry.name
            if entry.is_dir():
                yield from walk(entry, name + "/")
            else:
                yield name, entry

    # The installed package's resources, so a wheel or sdist install checks what ships.
    resources = dict(walk(files("firm_runtime").joinpath("prompts")))
    assert "runtime_llm.md" in resources
    offenders = {}
    for name, entry in sorted(resources.items()):
        matches = uk_pattern.findall(entry.read_text(encoding="utf-8"))
        if matches:
            offenders[name] = matches
    assert offenders == {}


def test_notice_resources_are_packaged_and_render_once():
    source = prompt("notices.json")
    assert "shared_capacity_wait_body" in source

    body = render(
        "notices",
        "shared_capacity_wait_body",
        address="founder/analyst",
        instruction="The owner must restore the shared service.",
    )
    assert body.count("founder/analyst") == 1
    assert body.count("The owner must restore the shared service.") == 1
    assert "${" not in body


def test_notice_values_are_literal_after_substitution():
    body = render(
        "notices",
        "owner_mandate_revision_body",
        revision=2,
        explanation="Use ${literal} and $5 exactly.",
    )
    assert body.count("Use ${literal} and $5 exactly.") == 1
