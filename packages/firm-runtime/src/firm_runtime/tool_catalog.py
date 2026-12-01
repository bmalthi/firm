"""The role tool catalog: each Firm tool's name and the description roles are shown."""

from .prompt_resources import render

MANDATE_GUIDANCE = render("tools", "mandate_guidance")

TOOL_DESCRIPTIONS = {
    "send": render("tools", "send"),
    "reply": render("tools", "reply"),
    "peek": render("tools", "peek"),
    "introduce": render("tools", "introduce"),
    "read": render("tools", "read"),
    "dismiss": render("tools", "dismiss"),
    "clear": render("tools", "clear"),
    "set_reminder": render("tools", "set_reminder"),
    "list_reminders": render("tools", "list_reminders"),
    "cancel_reminder": render("tools", "cancel_reminder"),
    "hire": render("tools", "hire", mandate_guidance=MANDATE_GUIDANCE),
    "renew_temporary": render("tools", "renew_temporary"),
    "promote": render("tools", "promote"),
    "get_role": render("tools", "get_role"),
    "find_roles": render("tools", "find_roles"),
    "org_tree": render("tools", "org_tree"),
    "revise_mandate": render("tools", "revise_mandate", mandate_guidance=MANDATE_GUIDANCE),
    "fire": render("tools", "fire"),
    "retry": render("tools", "retry"),
    "handoff": render("tools", "handoff"),
    "create_repository": render("tools", "create_repository"),
    "request_access": render("tools", "request_access"),
    **{
        name: render("tools", name)
        for name in (
            "mac_acquire",
            "mac_release",
            "mac_status",
            "desktop_status",
            "desktop_apps",
            "desktop_windows",
            "desktop_inspect",
            "desktop_launch",
            "desktop_action",
            "desktop_focus",
            "desktop_type",
            "desktop_press_key",
            "desktop_capture",
            "desktop_click",
            "desktop_drag",
            "desktop_scroll",
            "desktop_tap_sequence",
            "desktop_close_apps",
        )
    },
}
