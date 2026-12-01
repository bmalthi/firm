import assert from "node:assert/strict";
import test from "node:test";
import {fakeApi, fakeWindow, panelContext} from "../web_console_fake_dom.mjs";
import {createSystem} from "../../src/firm_runtime/web_console/system.js";

const snapshot = (extra = {}) => ({
  firm: {state: "running", console_scope: "scope"}, infrastructure_state: "running", active: [], held: [], waiting_roles: 0,
  accounts: {accounts: [], incidents: []}, drain_outcomes: [], failure_history: [],
  github: {repositories: [], grants: [], revocations: []}, usage: {sessions: []}, readiness: {rows: []}, roles: [], ...extra,
});
const network = (extra = {}) => ({semantics: "Observed traffic.", live: true, enabled: true, allowed_hosts: [], rows: [], pending_requests: [], coverage: {limits: []}, ...extra});

// A System panel over the real page, answering its four routes from `pages`.
function system(t, pages = {}, overrides = {}) {
  const window = fakeWindow(t);
  const api = fakeApi({
    "/api/analysis/network": network(), "/api/requests": {pending: [], recent: []},
    "/api/incidents": {open: [], recent: []}, "/api/analysis/resources": {disk: {}}, ...pages,
  });
  const context = panelContext(window, {api, ...overrides});
  return {window, $: context.$, api, answers: api.answers, panel: createSystem(context)};
}
const live = () => new AbortController().signal;

test("account freshness updates last recorded allowance age while retaining the account card", async (t) => {
  const {window, $, panel} = system(t);
  $("#route-system").hidden = false;
  window.clock.now = 1_000_000;
  const quota = {
    state: "stale", windows: [{label: "Weekly allowance", used_percent: 5, resets_at: 2000}],
    source: "Codex subscription usage", observed_at: 880, checked_at: 880, polled: true,
    unavailable_stream: {source: "Codex role stream", observed_at: 900},
  };
  await panel.update(snapshot({accounts: {accounts: [{account_id: "a", provider: "codex", active: 0, max_active: 1, subscription_quota: quota}], incidents: []}}), live());
  const card = $("#accounts").querySelector(".account-card");
  const detail = () => card.querySelector(".quota-detail").textContent;
  assert.match(detail(), /2 min ago/);
  window.clock.now += 60_000;
  panel.freshness();
  assert.equal($("#accounts").querySelector(".account-card"), card);
  assert.match(detail(), /3 min ago/);
  assert.equal(quota.observed_at, 880);
});

test("hidden System page leaves its source labels to the shell and does not rebuild its records", async (t) => {
  const {$, panel} = system(t);
  await panel.update(snapshot(), live());
  assert.deepEqual(["#system-age", "#network-age"].map((id) => $(id).dataset.source), ["/api/snapshot", "/api/analysis/network"]);
  $("#route-system").hidden = true;
  const health = $("#health-rows").firstElementChild;
  panel.freshness();
  assert.equal($("#health-rows").firstElementChild, health);
  $("#route-system").hidden = false;
  panel.freshness();
  assert.notEqual($("#health-rows").firstElementChild, health);
});

test("a decision link opens its history disclosures and focuses the record", async (t) => {
  const {window, $, panel} = system(t, {"/api/requests": {pending: [], recent: [
    {request_id: "q1", employee_id: "e1", address: "founder", kind: "network_host", resource: "pypi.org", status: "granted", decided_at: 10},
  ]}});
  await panel.update(snapshot(), live());
  const record = $("#decision-history").querySelector("[data-record-id=q1]");
  assert.equal($("#history").open, false);
  assert.equal(panel.revealDecision("q1"), true);
  assert.equal($("#history").open, true);
  assert.equal(record.closest(".history-section").open, true);
  assert.equal(window.document.activeElement, record);
  assert.equal(record.scrolledIntoView, 1);
  assert.equal(panel.revealDecision("missing"), false);
});

test("every measured age is a stamp and every history line carries its record's exact time", async (t) => {
  const failure = {activation_id: "a1", employee_id: "e1", address: "founder", finished_at: 5, failure_category: "provider_error"};
  const {$, panel} = system(t, {"/api/analysis/resources": {disk: {}, sampled_at: 9}});
  await panel.update(snapshot({sampled_at: 7, failure_history: [failure]}), live());
  const measured = $("#health-rows").querySelectorAll("tr").map((row) => row.children[2].querySelector("time"));
  assert.ok(measured.length >= 3 && measured.every(Boolean));
  assert.equal(measured[0].title, new Date(7000).toLocaleString());
  const line = $("#failure-history").querySelector("[data-record-id=a1] .role-meta span");
  assert.equal(line.title, new Date(5000).toLocaleString());
});

test("history records keep their nodes while unchanged and empty lists say so", async (t) => {
  const failure = {activation_id: "a1", employee_id: "e1", address: "founder", finished_at: 5, failure_category: "provider_error"};
  const {$, panel} = system(t);
  await panel.update(snapshot({failure_history: [failure]}), live());
  const row = $("#failure-history").querySelector("[data-record-id=a1]");
  await panel.update(snapshot({failure_history: [failure]}), live());
  assert.equal($("#failure-history").querySelector("[data-record-id=a1]"), row);
  // The role's readiness changing is not a change to its history record.
  const readiness = (activity) => ({rows: [{employee_id: "e1", address: "founder", identity: "Founder", activity, reasons: [activity]}]});
  await panel.update(snapshot({failure_history: [failure], readiness: readiness("running")}), live());
  const named = $("#failure-history").querySelector("[data-record-id=a1]");
  await panel.update(snapshot({failure_history: [failure], readiness: readiness("idle")}), live());
  assert.equal($("#failure-history").querySelector("[data-record-id=a1]") === named, true);
  await panel.update(snapshot({failure_history: [{...failure, failure_category: "host_restart"}]}), live());
  assert.notEqual($("#failure-history").querySelector("[data-record-id=a1]"), row);
  for (const id of ["drain-history", "github-history"]) {
    assert.equal($(`#${id}`).querySelectorAll("article").length, 0);
    assert.equal($(`#${id}`).querySelectorAll("p.muted").length, 1);
  }
});

test("the Mac diagnostics tab follows the Mac configuration and never stays selected while hidden", async (t) => {
  const {$, panel} = system(t);
  const mac = $("#analysis-tabs [data-section=mac]");
  const timelineClicks = [];
  $("#analysis-tabs [data-section=timeline]").addEventListener("click", () => timelineClicks.push(true));
  await panel.update(snapshot({mac: {configured: true, stations: []}}), live());
  assert.equal(mac.hidden, false);
  mac.setAttribute("aria-pressed", "true");
  await panel.update(snapshot(), live());
  assert.equal(mac.hidden, true);
  assert.equal(timelineClicks.length, 1);
});

test("network disclosures survive a refresh that changes their contents", async (t) => {
  const {$, panel, answers} = system(t);
  answers["/api/analysis/network"] = network({allowed_hosts: [{host: "a.test"}]});
  await panel.update(snapshot(), live());
  const hosts = $("#network-details [data-system-key=hosts]");
  hosts.open = true;
  answers["/api/analysis/network"] = network({allowed_hosts: [{host: "a.test"}, {host: "b.test"}]});
  await panel.update(snapshot(), live());
  assert.equal($("#network-details [data-system-key=hosts]"), hosts);
  assert.equal(hosts.open, true);
  assert.equal(hosts.querySelectorAll("li").length, 2);
});

test("an update reports its first failed source after rendering the others", async (t) => {
  const failure = new Error("requests unavailable");
  const {$, panel} = system(t, {"/api/requests": failure, "/api/analysis/network": network({allowed_hosts: [{host: "a.test"}]})});
  await assert.rejects(panel.update(snapshot(), live()), failure);
  assert.equal($("#network-details [data-system-key=hosts]").querySelectorAll("li").length, 1);
});

test("an aborted update renders the snapshot but none of the slower sources", async (t) => {
  const {$, panel} = system(t, {"/api/analysis/network": network({allowed_hosts: [{host: "a.test"}]})});
  const controller = new AbortController();
  controller.abort();
  await panel.update(snapshot(), controller.signal);
  assert.ok($("#health-rows").children.length > 0);
  assert.equal($("#network-details").children.length, 0);
});

test("disk readings are fetched at most once a minute and mark low or stale disks", async (t) => {
  const {window, $, panel, api, answers} = system(t);
  answers["/api/analysis/resources"] = {disk: {linux: {free_bytes: 1, total_bytes: 10, low_disk: true, observed_at: 0}}};
  const resources = () => api.called("/api/analysis/resources").length;
  await panel.update(snapshot(), live());
  await panel.update(snapshot(), live());
  assert.equal(resources(), 1);
  const disk = () => [...$("#health-rows").children].find((row) => row.textContent.startsWith("Linux VM disk"));
  assert.match(disk().textContent, /low disk/);
  answers["/api/analysis/resources"] = {disk: {linux: {free_bytes: 1, total_bytes: 10, stale: true, observed_at: 0}}};
  window.clock.now += 60_000;
  await panel.update(snapshot(), live());
  assert.equal(resources(), 2);
  assert.match(disk().textContent, /stale reading/);
});

test("role names prefer exact employee_id and non-retired entries when an address was reused", async (t) => {
  const {$, panel} = system(t);
  await panel.update(snapshot({
    roles: [{employee_id: "e2", address: "founder/eng", identity: "Active Eng"}],
    readiness: {
      rows: [
        {employee_id: "e1", address: "founder/eng", identity: "Retired Eng", activity: "retired", reasons: ["retired"]},
        {employee_id: "e2", address: "founder/eng", identity: "Active Eng", activity: "idle", reasons: []},
      ],
    },
    github: {
      repositories: [
        {repository: "acme/old", employee_id: "e1", address: "founder/eng", created_at: 10, purpose: "Legacy"},
        {repository: "acme/new", employee_id: "e2", address: "founder/eng", created_at: 20, purpose: "Current"},
      ],
      grants: [
        {repository: "acme/new", address: "founder/eng", access: "write", source: "created", created_at: 20},
      ],
      revocations: [],
    },
  }), live());
  const rows = [...$("#github-history").querySelectorAll("article")].map((node) => node.textContent);
  assert.ok(rows.some((text) => text.includes("acme/old") && text.includes("Created by founder/eng [retired]")));
  assert.ok(rows.some((text) => text.includes("acme/new") && /Created by founder\/eng(?! \[retired\])/.test(text)));
  assert.ok(rows.some((text) => text.includes("founder/eng · write · created")));
});

test("a retired role's history record is titled by its marked path, distinct from its address's new holder", async (t) => {
  const {$, panel} = system(t);
  await panel.update(snapshot({
    readiness: {rows: [
      {employee_id: "e1", address: "founder/eng", identity: "founder/eng", activity: "retired", reasons: ["retired"]},
      {employee_id: "e2", address: "founder/eng", identity: "founder/eng", activity: "idle", reasons: []},
    ]},
    failure_history: [
      {activation_id: "a1", employee_id: "e1", address: "founder/eng", finished_at: 10, failure_category: "provider_error"},
      {activation_id: "a2", employee_id: "e2", address: "founder/eng", finished_at: 20, failure_category: "provider_error"},
    ],
  }), live());
  const title = (id) => $("#failure-history").querySelector(`[data-record-id=${id}] .role-name`).textContent;
  assert.equal(title("a1"), "founder/eng [retired]");
  assert.equal(title("a2"), "founder/eng");
});
