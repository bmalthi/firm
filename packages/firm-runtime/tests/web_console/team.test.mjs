import assert from "node:assert/strict";
import test from "node:test";
import {fakeApi, fakeWindow, panelContext, settle} from "../web_console_fake_dom.mjs";
import {createTeam} from "../../src/firm_runtime/web_console/team.js";

const role = (id, address, extra = {}) => ({employee_id: id, address, identity: address.split("/").at(-1), mandate_revision: 1,
  direct_report_count: 0, execution: {provider: "codex", model: "gpt", resolved_model: "gpt"}, tokens: {}, ...extra});
const roles = [
  role("e1", "founder", {direct_report_count: 2}), role("e2", "founder/a", {direct_report_count: 1}),
  role("e3", "founder/a/x"), role("e4", "founder/b"),
];
const snapshot = (extra = {}) => ({firm: {console_scope: "scope"}, roles, role_tree: {continuation: null},
  readiness: {rows: roles.map((r) => ({employee_id: r.employee_id, reasons: ["idle_no_wake"], blockers: []}))}, ...extra});

function team(t, answers = {}, overrides = {}) {
  const window = fakeWindow(t);
  const api = fakeApi(answers);
  const context = panelContext(window, {api, ...overrides});
  return {window, $: context.$, api, context, panel: createTeam(context)};
}
const live = () => new AbortController().signal;
const reports = ($, id) => $(`#reports-${id}`).children.map((item) => item.querySelector(".role-path").textContent);
const branch = ($, id) => $(`#reports-${id}`).parentElement;

test("roles render as a reporting tree from the snapshot without another request", async (t) => {
  const {$, panel, api} = team(t);
  await panel.update(snapshot(), live());
  assert.deepEqual(api.calls, []);
  assert.deepEqual($("#roles").querySelector(".role-tree").children.map((item) => item.querySelector(".role-path").textContent), ["founder"]);
  // A role whose name is its path shows it once; another shows its name over its path.
  const heading = (id) => branch($, id).querySelector(".role-card .role-heading");
  assert.equal(heading("e1").querySelectorAll(".role-identity").length, 0);
  assert.equal(heading("e2").querySelector(".role-identity").textContent, "a");
  assert.equal(heading("e2").querySelector(".role-name").classList.contains("stacked"), true);
  assert.deepEqual(reports($, "e1"), ["founder/a", "founder/b"]);
  assert.deepEqual(reports($, "e2"), ["founder/a/x"]);
  assert.equal($("#role-count").textContent, "4");
  assert.equal($("#all-roles").hidden, true);
});

test("role records survive polls and are rebuilt when the firm changes", async (t) => {
  const {$, panel} = team(t);
  await panel.update(snapshot(), live());
  const founder = branch($, "e1");
  await panel.update(snapshot(), live());
  assert.equal(branch($, "e1"), founder);
  await panel.update(snapshot({firm: {console_scope: "another firm"}}), live());
  assert.notEqual(branch($, "e1"), founder);
});

test("a branch collapses and expands its reports, and leaves have no toggle", async (t) => {
  const {$, panel} = team(t);
  await panel.update(snapshot(), live());
  const toggle = branch($, "e1").querySelector(".role-toggle");
  assert.equal(branch($, "e3").querySelector(".role-toggle").hidden, true);
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  const expandedLabel = toggle.getAttribute("aria-label");
  toggle.click();
  await settle();
  assert.equal($("#reports-e1").hidden, true);
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  assert.notEqual(toggle.getAttribute("aria-label"), expandedLabel);
  await panel.update(snapshot(), live());
  assert.equal($("#reports-e1").hidden, true);
});

test("a manager with unloaded reports can be browsed as its own root, and All roles returns", async (t) => {
  const partial = [role("e1", "founder", {direct_report_count: 3}), role("e2", "founder/a")];
  const {$, panel, api, context} = team(t, {"/api/roles/tree": {root: partial[0], nodes: [partial[1], role("e5", "founder/c"), role("e6", "founder/d")], continuation: null}});
  const data = snapshot({roles: partial});
  await panel.update(data, live());
  const browse = branch($, "e1").querySelectorAll("button").find((node) => node.textContent === "Browse reports");
  assert.equal(browse.hidden, false);
  assert.equal(branch($, "e2").querySelectorAll("button").find((node) => node.textContent === "Browse reports").hidden, true);
  browse.click();
  await settle();
  assert.deepEqual(context.refreshes, [true]);
  await panel.update(data, live());
  assert.equal(new URLSearchParams(api.calls[0].split("?")[1]).get("root"), "e1");
  assert.deepEqual(reports($, "e1"), ["founder/a", "founder/c", "founder/d"]);
  assert.equal($("#all-roles").hidden, false);
  $("#all-roles").click();
  await panel.update(data, live());
  assert.equal(api.calls.length, 1);
  assert.deepEqual(reports($, "e1"), ["founder/a"]);
});

test("search submits the trimmed query and says when nothing matches", async (t) => {
  const {$, panel, api, context} = team(t, {"/api/roles/search": {roles: [], continuation: null}});
  $("#role-query").value = "  analyst ";
  $("#role-search").querySelector("button[type=submit]").click();
  assert.deepEqual(context.refreshes, [true]);
  await panel.update(snapshot(), live());
  assert.equal(new URLSearchParams(api.calls[0].split("?")[1]).get("query"), "analyst");
  assert.equal($("#roles").querySelectorAll(".muted").length, 1);
  assert.equal($("#roles").querySelectorAll(".role-tree").length, 0);
  assert.equal($("#role-count").textContent, "0");
});

test("more organization roles load page by page from the snapshot's continuation", async (t) => {
  const {$, panel, api} = team(t, {"/api/roles/tree": {root: roles[0], nodes: [role("e7", "founder/z")], continuation: null}});
  await panel.update(snapshot({role_tree: {continuation: "page-2"}}), live());
  const more = $("#roles").querySelectorAll("button").find((node) => node.textContent === "Load more organization roles");
  more.click();
  await settle();
  await panel.update(snapshot({role_tree: {continuation: "page-2"}}), live());
  assert.equal(new URLSearchParams(api.calls[0].split("?")[1]).get("cursor"), "page-2");
  assert.ok(reports($, "e1").includes("founder/z"));
  assert.equal($("#roles").querySelectorAll("button").filter((node) => node.textContent === "Load more organization roles").length, 0);
});

test("a role's mandate loads when its details open, once per revision, and can be retried after a failure", async (t) => {
  let fail = true;
  const {$, panel, api} = team(t, {"/api/roles/e3": (params) => {
    if (fail) throw new Error("mandate down");
    return params.get("cursor")
      ? {documents: {mandate: {text: " second"}}, continuation: null}
      : {documents: {mandate: {text: "first"}}, continuation: "more"};
  }});
  await panel.update(snapshot(), live());
  const details = branch($, "e3").querySelector(".role-details");
  const mandate = details.querySelector(".role-mandate");
  details.open = true;
  await settle();
  assert.match(mandate.textContent, /mandate down/);
  fail = false;
  details.open = false;
  details.open = true;
  await settle();
  assert.equal(mandate.textContent, "first second");
  const calls = api.calls.length;
  await panel.update(snapshot(), live());
  await settle();
  assert.equal(api.calls.length, calls);
  await panel.update(snapshot({roles: roles.map((r) => r.employee_id === "e3" ? {...r, mandate_revision: 2} : r)}), live());
  await settle();
  assert.equal(api.calls.length, calls + 2);
});

test("execution facts show the configured model only when the reported model differs", async (t) => {
  const {$, panel} = team(t);
  const labels = (id) => branch($, id).querySelector(".role-facts").querySelectorAll("dt").map((node) => node.textContent);
  await panel.update(snapshot({roles: [role("e1", "founder", {execution: {model: "gpt", resolved_model: "gpt-2026"}}), role("e2", "founder/a")]}), live());
  assert.ok(labels("e1").includes("Configured model"));
  assert.ok(!labels("e2").includes("Configured model"));
});

test("the mandate and the execution details are sibling disclosures; the mandate loads only when its own opens", async (t) => {
  const {$, panel, api} = team(t, {"/api/roles/e3": {documents: {mandate: {text: "Do it"}}, continuation: null}});
  await panel.update(snapshot(), live());
  const disclosures = branch($, "e3").querySelector(".role-disclosures").children;
  assert.deepEqual(disclosures.map((node) => node.querySelector("summary").textContent), ["Mandate", "Execution details"]);
  disclosures[1].open = true;
  await settle();
  assert.equal(api.calls.length, 0);
  disclosures[0].open = true;
  await settle();
  assert.equal(branch($, "e3").querySelector(".role-mandate").textContent, "Do it");
});

test("execution details list facts with values, then one None row and one Unavailable row", async (t) => {
  const {$, panel} = team(t);
  await panel.update(snapshot(), live());
  const facts = branch($, "e3").querySelector(".role-facts");
  const labels = facts.querySelectorAll("dt").map((node) => node.childNodes[0].textContent);
  assert.ok(labels.includes("Provider") && !labels.includes("Effort") && !labels.includes("Tokens") && !labels.includes("Hold"));
  assert.deepEqual(labels.slice(-2), ["None", "Unavailable"]);
  assert.equal(facts.querySelectorAll("dd").at(-2).textContent, "Hold, Retry, Blockers");
  const last = facts.querySelectorAll("dd").at(-1);
  assert.match(last.textContent, /^\d+ facts/);
  // A fact about an unreported level or guidance is itself unreported, not an empty None.
  assert.match(last.querySelector(".info-content").textContent, /Effort, Level, Level reason, Guidance, Guidance source, Guidance reason, Tokens/);
  assert.ok(facts.querySelectorAll("dd").every((node) => !/^Unavailable/.test(node.firstElementChild.textContent)));
  const row = facts.querySelectorAll("dd").at(-1);
  await panel.update(snapshot(), live());
  assert.equal(facts.querySelectorAll("dd").at(-1), row);
});

test("freshness reports only the sources the current view used", async (t) => {
  const {$, panel} = team(t, {"/api/roles/search": {roles: [], continuation: null}}, {sourceText: (path) => path});
  panel.freshness();
  assert.equal($("#team-view-age").textContent, "/api/snapshot");
  $("#role-query").value = "analyst";
  $("#role-search").querySelector("button[type=submit]").click();
  panel.freshness();
  assert.equal($("#team-view-age").textContent, "/api/snapshot · /api/roles/search");
});

test("an aborted update renders nothing", async (t) => {
  const {$, panel} = team(t);
  const controller = new AbortController();
  controller.abort();
  await panel.update(snapshot(), controller.signal);
  assert.equal($("#roles").children.length, 0);
});
