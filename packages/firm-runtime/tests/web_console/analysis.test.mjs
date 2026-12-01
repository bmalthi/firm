import assert from "node:assert/strict";
import test from "node:test";
import {FakeEvent, FakeWindow, installGlobals, json, settle} from "../web_console_fake_dom.mjs";
import {createAnalysis} from "../../src/firm_runtime/web_console/analysis.js";

const labels = {e1: {identity: "Founder", address: "founder"}, e2: {identity: "founder/a", address: "founder/a"}};
const overview = {firm_state: "running", coverage: {journal_recording_from: 0}, role_labels: labels};
const period = (id, extra = {}) => ({id, employee_id: "e1", created_at: 10, started_at: 11, finished_at: 20, duration_seconds: 9,
  state: "completed", wake_reasons: [{reason: "new_mail"}], tool_calls: {bash: 3}, ...extra});
const pageOf = (rows, extra = {}) => ({rows, next_cursor: null, sampled_at: 30, has_more: false, total_rows: rows.length, role_labels: labels, ...extra});

// The Diagnostics panel over a fake window, with no browser globals installed: it must
// reach the page, network and timers only through the env it is given.
function analysis({system = true, routes = {}} = {}) {
  const window = new FakeWindow();
  window.route("/api/analysis/overview", () => overview);
  window.route("/api/analysis/timeline", () => pageOf([period("a1")]));
  for (const [path, handler] of Object.entries(routes)) window.route(`/api/analysis/${path}`, handler);
  window.document.querySelector("#route-system").hidden = !system;
  const panel = createAnalysis(window);
  const $ = (selector) => window.document.querySelector(selector);
  const fetched = (section) => window.requests.filter((request) => request.path === `/api/analysis/${section}`);
  return {window, $, panel, fetched};
}
async function openPanel({$}) {
  $("#analysis").open = true;
  await settle();
}
const bodyRows = ($) => $("#analysis-content").querySelectorAll("tbody tr");
const cells = (row) => row.querySelectorAll("td").map((cell) => cell.textContent);

test("importing the module only defines the factory; a manual-boot page is never wired up", async (t) => {
  assert.equal(typeof createAnalysis, "function");
  assert.equal(globalThis.__FIRM_WEB_CONSOLE_MANUAL_BOOT__, true);
  const window = new FakeWindow();
  t.after(installGlobals(window));
  await import("../../src/firm_runtime/web_console/analysis.js?manual-boot");
  assert.equal(window.listenerCount("hashchange"), 0);
  assert.equal(window.document.querySelector("#analysis").listenerCount("toggle"), 0);
  assert.equal(window.requests.length, 0);
});

test("opening Diagnostics loads the overview and the activity timeline once", async () => {
  const context = analysis();
  const {$, fetched} = context;
  assert.equal(fetched("timeline").length, 0);
  await openPanel(context);
  assert.equal(fetched("overview").length, 1);
  assert.equal(fetched("timeline").length, 1);
  assert.equal(fetched("timeline")[0].params.get("row_type"), "activation");
  assert.equal(bodyRows($).length, 1);
  const role = bodyRows($)[0].querySelector("td .role-name");
  assert.deepEqual([role.querySelector(".role-identity").textContent, role.querySelector(".role-path").textContent], ["Founder", "founder"]);
  // Stacked on phones, each cell carries its column heading.
  const headings = $("#analysis-content").querySelectorAll("th").map((cell) => cell.textContent);
  assert.deepEqual(bodyRows($)[0].querySelectorAll("td").map((cell) => cell.dataset.label), headings);
  assert.equal($("#analysis-status").classList.contains("error"), false);
  assert.deepEqual($("#analysis-role").options.map((option) => option.value), ["", "e1", "e2"]);
  $("#analysis").open = false;
  await settle();
  $("#analysis").open = true;
  await settle();
  assert.equal(fetched("timeline").length, 1);
});

test("the overview polls every 3 seconds only while the System page is on screen", async () => {
  const context = analysis();
  const {window, $, panel, fetched} = context;
  panel.start();
  panel.start();
  assert.deepEqual(window.clock.intervals(), [3000]);
  await openPanel(context);
  await window.clock.advance(3000);
  assert.equal(fetched("overview").length, 2);
  $("#route-system").hidden = true;
  await window.clock.advance(6000);
  assert.equal(fetched("overview").length, 2);
  // Returning to System polls once the shell has shown the page on the same hashchange.
  $("#route-system").hidden = false;
  window.dispatchEvent(new FakeEvent("hashchange"));
  await window.clock.advance(0);
  assert.equal(fetched("overview").length, 3);
  panel.stop();
  assert.deepEqual(window.clock.intervals(), []);
  await window.clock.advance(9000);
  assert.equal(fetched("overview").length, 3);
});

test("a closed panel never polls, even on the System page", async () => {
  const {window, panel, fetched} = analysis();
  panel.start();
  await window.clock.advance(9000);
  assert.equal(fetched("overview").length, 0);
});

test("tabs switch the view, mark the pressed tab and request their own row type", async () => {
  const context = analysis({routes: {
    usage: () => pageOf([], {totals: {input_tokens: {value: 5, complete: true}, output_tokens: {value: 1, complete: true}}, sessions_used: 1}),
    readiness: () => pageOf([{id: "r1", employee_id: "e1", activity: "idle", reasons: ["idle_no_wake"]}]),
  }});
  const {$, fetched} = context;
  await openPanel(context);
  $("#analysis-tabs [data-section=usage]").click();
  await settle();
  assert.deepEqual($("#analysis-tabs").querySelectorAll("button").filter((node) => node.getAttribute("aria-pressed") === "true").map((node) => node.dataset.section), ["usage"]);
  assert.equal(fetched("usage")[0].params.get("row_type"), "role");
  assert.equal($("#analysis-view-options").hidden, false);
  assert.equal($("#analysis-timeline-options").hidden, true);
  $("#analysis-tabs [data-section=readiness]").click();
  await settle();
  assert.equal(fetched("readiness")[0].params.has("row_type"), false);
  assert.equal($("#analysis-view-options").hidden, true);
});

test("load more appends the next page by cursor, then disappears", async () => {
  const context = analysis({routes: {timeline: (request) => request.params.get("cursor")
    ? pageOf([period("a2", {created_at: 5})])
    : pageOf([period("a1")], {next_cursor: "c2", has_more: true, total_rows: 2})}});
  const {$, fetched} = context;
  await openPanel(context);
  assert.equal($("#analysis-more").hidden, false);
  $("#analysis-more").click();
  await settle();
  assert.equal(fetched("timeline").at(-1).params.get("cursor"), "c2");
  assert.equal(bodyRows($).length, 2);
  assert.equal($("#analysis-more").hidden, true);
});

test("a response for a view the owner has left is discarded", async () => {
  let release;
  const context = analysis({routes: {
    timeline: () => new Promise((resolve) => { release = resolve; }),
    readiness: () => pageOf([{id: "r1", employee_id: "e1", activity: "idle", reasons: ["idle_no_wake"]}]),
  }});
  const {$} = context;
  await openPanel(context);
  $("#analysis-tabs [data-section=readiness]").click();
  await settle();
  const readiness = $("#analysis-content").firstElementChild;
  release(json(pageOf([period("late")])));
  await settle();
  assert.equal($("#analysis-content").firstElementChild, readiness);
});

test("a failed load shows an error and keeps the last loaded observations", async () => {
  let fail = false;
  const context = analysis({routes: {timeline: () => fail ? json({error: {message: "journal locked"}}, 503) : pageOf([period("a1")])}});
  const {window, $, panel} = context;
  panel.start();
  await openPanel(context);
  fail = true;
  $("#analysis-filters").querySelector("button[type=submit]").click();
  await settle();
  assert.equal($("#analysis-status").classList.contains("error"), true);
  assert.match($("#analysis-status").textContent, /journal locked/);
  assert.equal(bodyRows($).length, 1);
  // A successful load clears the error; the status line shows it by the next poll.
  fail = false;
  $("#analysis-filters").querySelector("button[type=submit]").click();
  await settle();
  await window.clock.advance(3000);
  assert.equal($("#analysis-status").classList.contains("error"), false);
  assert.doesNotMatch($("#analysis-status").textContent, /journal locked/);
});

test("filters send the window and role, and an invalid custom window is refused before any request", async () => {
  const context = analysis();
  const {window, $, fetched} = context;
  await openPanel(context);
  $("#analysis-role").value = "e1";
  $("#analysis-window").value = "all";
  $("#analysis-filters").requestSubmit();
  await settle();
  const params = fetched("timeline").at(-1).params;
  assert.deepEqual([params.get("employee_id"), params.get("from"), params.has("until")], ["e1", "0", false]);
  assert.equal($("#analysis-role").value, "e1");
  $("#analysis-window").value = "custom";
  $("#analysis-window").dispatchEvent(new FakeEvent("change"));
  assert.ok(window.document.querySelectorAll(".analysis-custom").every((node) => !node.hidden));
  $("#analysis-from").value = "2026-11-19T12:00:00";
  $("#analysis-until").value = "2026-11-19T11:00:00";
  const before = window.requests.length;
  $("#analysis-filters").requestSubmit();
  await settle();
  assert.equal(window.requests.length, before);
  assert.equal($("#analysis-status").classList.contains("error"), true);
  $("#analysis-until").value = "2026-11-19T13:00:00";
  $("#analysis-filters").requestSubmit();
  await settle();
  const custom = fetched("timeline").at(-1).params;
  assert.ok(Number(custom.get("from")) < Number(custom.get("until")));
});

test("readiness lists only the blockers that matter for the role's current activity", async () => {
  const context = analysis({routes: {readiness: () => pageOf([
    {id: "r1", employee_id: "e1", activity: "running", reasons: ["running", "idle_no_wake", "firm_capacity", "owner_paused"]},
    {id: "r2", employee_id: "e2", activity: "blocked", reasons: ["idle_no_wake", "future_reason"]},
  ])}});
  const {$} = context;
  await openPanel(context);
  $("#analysis-tabs [data-section=readiness]").click();
  await settle();
  const [working, blocked] = bodyRows($).map(cells);
  assert.equal(working[2].split("; ").length, 1);
  assert.equal(blocked[2].split("; ").length, 2);
  // Unknown codes stay visible but never as raw identifiers.
  assert.ok(bodyRows($).every((row) => !row.textContent.includes("_")));
});

test("the Mac view explains an absent Mac differently from an empty window", async () => {
  const context = analysis({routes: {mac: () => pageOf([])}});
  const {$} = context;
  await openPanel(context);
  $("#analysis-tabs [data-section=mac]").click();
  await settle();
  const absent = $("#analysis-content").textContent;
  $("#analysis-tabs [data-section=mac]").hidden = false;
  $("#analysis-tabs [data-section=mac]").click();
  await settle();
  assert.notEqual($("#analysis-content").textContent, absent);
  assert.equal($("#analysis-content").querySelectorAll("p.muted").length, 1);
});

test("conversation details load stored messages on request and stay open across re-renders", async () => {
  const conversation = {id: "conv:c1", type: "conversation", conversation_id: "c1", participants: ["e1", "e2"], subject: "Plan", messages: 2, dispositions: {pending: 1}};
  const context = analysis({routes: {
    conversations: () => pageOf([conversation], {message_count: 2, read_delay: {median_seconds: 5}}),
    "conversations/c1": () => ({rows: [{author_id: "e1", created_at: 1, subject: "Plan", body: "Do it", deliveries: [{employee_id: "e2", disposition: "read"}]}], next_cursor: null}),
  }});
  const {$, window} = context;
  await openPanel(context);
  $("#analysis-tabs [data-section=conversations]").click();
  await settle();
  const details = $("#analysis-content .analysis-detail");
  details.open = true;
  await settle();
  details.querySelector("button").click();
  await settle();
  assert.equal(window.requests.at(-1).path, "/api/analysis/conversations/c1");
  assert.equal(details.querySelectorAll(".message-card").length, 1);
  assert.equal(details.querySelector(".message-card strong .role-identity").textContent, "Founder");
  $("#analysis-tabs [data-section=conversations]").click();
  await settle();
  assert.equal($("#analysis-content .analysis-detail").open, true);
});

test("retired entries in role_labels are tagged with [retired]", async () => {
  const retiredLabels = {
    e1: {identity: "Founder", address: "founder", employment: "active"},
    e2: {identity: "Former Lead", address: "founder/lead", employment: "retired"},
  };
  const context = analysis({routes: {
    overview: () => ({firm_state: "running", coverage: {journal_recording_from: 0}, role_labels: retiredLabels}),
    timeline: () => pageOf([period("a1", {employee_id: "e2"})], {role_labels: retiredLabels}),
  }});
  const {$} = context;
  await openPanel(context);
  const options = $("#analysis-role").options.map((option) => option.textContent);
  assert.deepEqual(options, ["All roles", "founder", "founder/lead [retired]"]);
  assert.match(cells(bodyRows($)[0])[0], /Former Lead.*founder\/lead \[retired\]/);
});

test("a retired role whose name is its path shows the marked path once", async () => {
  const labels = {e2: {identity: "founder/a", address: "founder/a", employment: "retired"}};
  const context = analysis({routes: {
    overview: () => ({firm_state: "running", coverage: {journal_recording_from: 0}, role_labels: labels}),
    timeline: () => pageOf([period("a1", {employee_id: "e2"})], {role_labels: labels}),
  }});
  const {$} = context;
  await openPanel(context);
  assert.equal(cells(bodyRows($)[0])[0], "founder/a [retired]");
});
