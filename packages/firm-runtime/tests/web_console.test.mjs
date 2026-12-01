import assert from "node:assert/strict";
import test from "node:test";
import {age, authCause, authLabel, authRecovery, bytes, clockTime, time, incidentTitle, vmState, runtimeState, decisionStatus, incidentStatus, inboxGroups, inboxWindow, machineName, needsYou, pageTitle, readinessPhrase, seconds, statusHeadline, statusSentence} from "../src/firm_runtime/web_console/format.js";
import {buildRoleForest} from "../src/firm_runtime/web_console/role_tree.js";
import {filePreviewable, fileFolder, fileDeliveries, resultHref, firmMenuLabel, fileReplyMatches} from "../src/firm_runtime/web_console/format.js";
import {mailTitle, mailText, ownerMailState, subscriptionQuotaDetail, parseJsonSafe, operationFor} from "../src/firm_runtime/web_console/format.js";
import {createSystem} from "../src/firm_runtime/web_console/system.js";

test("empty execution allowance explains unavailability with its source and observation time", () => {
  for (const provider of ["Claude", "Codex"]) {
    const detail = subscriptionQuotaDetail({
      state: "unavailable", windows: [], polled: false, observed_at: 0,
      source: `${provider} role stream`, capability: {stream: true, poll: "reading"},
    }, (value) => `time:${value}`);
    assert.match(detail, /latest execution stream contained no usable subscription allowance reading/);
    assert.ok(detail.includes(`${provider} role stream · observed time:0`));
  }
});

test("subscription allowance distinguishes auth capability, waiting and failed refresh", () => {
  assert.equal(subscriptionQuotaDetail({state: "unavailable", capability: {poll: "unsupported_auth"}}), "This login does not support subscription polling.");
  assert.match(subscriptionQuotaDetail({state: "awaiting_stream"}), /uses execution streams/);
  assert.match(subscriptionQuotaDetail({state: "unavailable", error: "reading_unavailable"}), /unavailable; will retry/);
  assert.match(subscriptionQuotaDetail({state: "stale", observed_at: 100, checked_at: 200, error: "rate_limited"}), /latest refresh unavailable/);
  assert.equal(subscriptionQuotaDetail({state: "current", observed_at: 100}), "");
});

test("last recorded allowance identifies original poll evidence and newer unavailable stream", () => {
  for (const provider of ["Claude", "Codex"]) {
    const quota = {
      state: "stale", polled: true, observed_at: 100, checked_at: 200,
      source: `${provider} subscription usage`,
      unavailable_stream: {source: `${provider} role stream`, observed_at: 150},
    };
    const detail = subscriptionQuotaDetail(quota, (value) => `time:${value}`, (value) => `age:${value}`);
    assert.match(detail, /^Last recorded allowance/);
    assert.ok(detail.includes(`${provider} subscription usage · observed time:100 · age:100 · checked time:200`));
    assert.ok(detail.includes(`latest execution stream contained no usable subscription allowance reading: ${provider} role stream · observed time:150`));
    assert.ok(!detail.includes("Latest refresh unavailable"));
    assert.match(subscriptionQuotaDetail({...quota, error: "rate_limited"}), /Latest refresh unavailable/);
  }
});

test("account freshness updates last recorded allowance age while retaining the account card", async () => {
  class Node {
    constructor(tagName, className = "", text = "") {
      this.tagName = tagName.toUpperCase(); this.className = className; this.textContent = text;
      this.children = []; this.dataset = {};
    }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    matches(selector) { return selector === "details.technical-details" && this.className === "technical-details"; }
    querySelector() { return null; }
    getAttribute() { return null; }
  }
  const element = (...args) => new Node(...args);
  const roots = new Map();
  const $ = (selector) => {
    if (!roots.has(selector)) roots.set(selector, element("div"));
    return roots.get(selector);
  };
  const originalNow = Date.now;
  let now = 1000000;
  Date.now = () => now;
  try {
    const system = createSystem({
      $, api: async () => ({}), element, number: String, time: (value) => `time:${value}`,
      sourceText: () => "", technicalDetails: (text) => element("details", "technical-details", text),
      syncChildren: (root, nodes) => root.replaceChildren(...nodes),
    });
    const quota = {
      state: "stale", windows: [{label: "Weekly allowance", used_percent: 5, resets_at: 2000}],
      source: "Codex subscription usage", observed_at: 880, checked_at: 880, polled: true,
      unavailable_stream: {source: "Codex role stream", observed_at: 900},
    };
    const snapshot = {
      firm: {state: "running"}, infrastructure_state: "running", active: [], held: [], waiting_roles: 0,
      accounts: {accounts: [{account_id: "a", provider: "codex", active: 0, max_active: 1, subscription_quota: quota}], incidents: []},
      drain_outcomes: [], failure_history: [], github: {repositories: [], grants: [], revocations: []},
      usage: {sessions: []},
    };
    await system.update(snapshot, {aborted: true});
    const card = $("#accounts").children[0];
    const detail = () => card.children.find((node) => node.className === "quota-detail").textContent;
    assert.match(detail(), /Last recorded allowance.*2 min ago/);
    now += 60000;
    system.freshness();
    assert.equal($("#accounts").children[0], card);
    assert.match(detail(), /Last recorded allowance.*3 min ago/);
    assert.equal(quota.observed_at, 880);
  } finally {
    Date.now = originalNow;
  }
});

test("hidden System page keeps its ages current without rebuilding its records", async () => {
  class Node {
    constructor(tagName, className = "", text = "") {
      this.tagName = tagName.toUpperCase(); this.className = className; this.textContent = text;
      this.children = []; this.dataset = {};
    }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; this.replaced = (this.replaced || 0) + 1; }
    matches() { return false; }
    querySelector() { return null; }
    getAttribute() { return null; }
  }
  const element = (...args) => new Node(...args);
  const roots = new Map();
  const $ = (selector) => {
    if (!roots.has(selector)) roots.set(selector, element("div"));
    return roots.get(selector);
  };
  let label = "updated 1s ago";
  const system = createSystem({
    $, api: async () => ({}), element, number: String, time: String,
    sourceText: () => label, technicalDetails: (text) => element("details", "technical-details", text),
    syncChildren: (root, nodes) => root.replaceChildren(...nodes),
  });
  const snapshot = {
    firm: {state: "running"}, infrastructure_state: "running", active: [], held: [], waiting_roles: 0,
    accounts: {accounts: [], incidents: []},
    drain_outcomes: [], failure_history: [], github: {repositories: [], grants: [], revocations: []},
    usage: {sessions: []},
  };
  await system.update(snapshot, {aborted: true});
  $("#route-system").hidden = true;
  const health = $("#health-rows").replaced;
  label = "Stale · updated 40s ago";
  system.freshness();
  assert.equal($("#system-age").textContent, label);
  assert.equal($("#network-age").textContent, label);
  assert.equal($("#health-rows").replaced, health);
  $("#route-system").hidden = false;
  system.freshness();
  assert.equal($("#health-rows").replaced, health + 1);
});

test("an unreadable response body is null rather than an exception", async () => {
  assert.deepEqual(await parseJsonSafe({json: async () => ({ok: 1})}), {ok: 1});
  assert.equal(await parseJsonSafe({json: async () => { throw new SyntaxError("Unexpected token <"); }}), null);
});

test("only an unchanged resubmission reuses its operation key", () => {
  let issued = 0;
  const fresh = () => `op-${++issued}`;
  const body = {request_id: "q1", action: "deny", reason: "Not now"};
  assert.equal(operationFor(undefined, body, fresh), "op-1");
  const saved = {operation_id: "op-1", payloadJson: body};
  assert.equal(operationFor(saved, {...body}, fresh), "op-1");
  // An edited denial reason is a new decision, never a replay of the old one.
  assert.equal(operationFor(saved, {...body, reason: "Not this quarter"}, fresh), "op-2");
  assert.equal(operationFor(saved, {...body, action: "grant", reason: undefined}, fresh), "op-3");
});

test("experimental AGY reports context while its subscription quota is not reported", () => {
  const detail = subscriptionQuotaDetail({state: "unsupported"});
  assert.match(detail, /quota is not reported for experimental AGY/);
  assert.doesNotMatch(detail, /context/);
});

test("a follow-up draft belongs to its exact file and delivering message", () => {
  const file = {message_id: "m1", path: "shared", name: "report.md"};
  const attached = {path: "shared", name: "report.md"};
  assert.equal(fileReplyMatches(file, "m1", [attached]), true);
  assert.equal(fileReplyMatches(file, "m2", [attached]), false);
  assert.equal(fileReplyMatches({...file, name: "other.md"}, "m1", [attached]), false);
  assert.equal(fileReplyMatches({...file, path: "shared/other"}, "m1", [attached]), false);
  assert.equal(fileReplyMatches(file, "m1", []), false);
  assert.equal(fileReplyMatches(file, "m1", [attached, attached]), false);
});

test("result links preserve untrusted file names and the delivering message", () => {
  const file = {path: "shared/reports & notes", name: "<report>#1?.MD", message_id: "m3"};
  const href = resultHref(file);
  assert.ok(href.startsWith("#results?"));
  const params = new URLSearchParams(href.split("?")[1]);
  assert.equal(params.get("path"), file.path);
  assert.equal(params.get("name"), file.name);
  assert.equal(params.get("message"), "m3");
  assert.equal(new URLSearchParams(resultHref({path: "shared", name: "x"}).split("?")[1]).has("message"), false);
});

test("preview types and size match the server's bounded preview contract", () => {
  for (const name of ["file.html", "file.MD", "file.markdown", "file.txt"]) {
    assert.equal(filePreviewable(name), true);
    assert.equal(filePreviewable(name, 2 * 1024 * 1024), true);
    assert.equal(filePreviewable(name, 2 * 1024 * 1024 + 1), false);
  }
  for (const name of ["file.pdf", "file.md.exe", "file", "file.xhtml"]) assert.equal(filePreviewable(name), false);
});

test("file delivery history matches both folder and name and preserves newest-first order", () => {
  const latest = {path: "shared/reports", name: "report.md", message_id: "m3"};
  const earlier = {...latest, message_id: "m1"};
  const values = [latest, {...latest, name: "other.md"}, {...latest, path: "shared/other"}, earlier];
  assert.deepEqual(fileDeliveries(values, latest), [latest, earlier]);
  assert.equal(values.length, 4);
  assert.equal(fileFolder("shared/reports"), "Shared deliverables › reports");
  assert.equal(fileFolder("org/founder/work"), "org › founder › work");
});

test("Firm menu uses the same sentence pattern in every lifecycle state", () => {
  for (const state of ["running", "stopped", "draining", "stopping", "future", undefined]) {
    assert.equal(firmMenuLabel(state), `Firm: ${runtimeState(state).toLowerCase()}`);
  }
  assert.equal(firmMenuLabel("stopped"), "Firm: not accepting work");
});

test("unmeasured counters stay distinct from measured zero", () => {
  for (const format of [bytes, seconds]) {
    assert.equal(format(null), format(undefined));
    assert.notEqual(format(null), format(0));
  }
  assert.equal(bytes(2 ** 30), "1.0 GiB");
  assert.equal(bytes(2 ** 20), "1 MiB");
  assert.equal(bytes(1024), "1 KiB");
  assert.equal(bytes(120), "120 B");
  assert.equal(bytes(0), "0 B");
  assert.equal(seconds(125), "2m 5s");
});

test("machine labels distinguish the host from its guest VMs", () => {
  const labels = ["host", "linux", "mac"].map(machineName);
  assert.equal(new Set(labels).size, 3);
  assert.equal(machineName("new-machine"), "new-machine");
});

test("decisions include every indefinite incident in both scopes and pending requests, never mail", () => {
  const snapshot = {needs_you: {owner_mail: 200, requests: [
    {request_id: "q1", address: "founder/dev", resource: "pypi.org", purpose: "Install", kind: "network_host"},
    {request_id: "q2", kind: "future_request", status: "pending"},
    {request_id: "q3", status: "denied"},
  ]}, accounts: {incidents: [
    ...["account", "profile"].flatMap((scope) => ["auth", "config", "quota", "outage"].map((kind) =>
      ({incident_id: `${scope}-${kind}`, scope, kind, dependency: "codex-main", until_at: null, resolved_at: null}))),
    {incident_id: "timed", until_at: 100},
    {incident_id: "resolved", resolved_at: 0},
  ]}};
  const before = JSON.stringify(snapshot);
  const {count, items} = needsYou(snapshot);
  assert.equal(count, 10);
  assert.equal(items.filter((item) => item.type === "request").length, 2);
  assert.equal(items.filter((item) => item.type === "incident").length, 8);
  assert.equal(JSON.stringify(snapshot), before);
  assert.equal(pageTitle("demo · Firm console", count), "(10) demo · Firm console");
  assert.equal(pageTitle("demo · Firm console", 0), "demo · Firm console");
  assert.deepEqual(needsYou(undefined), {count: 0, items: []});
});

const row = (reason, extra = {}) => ({employee_id: "e1", identity: "Founder", address: "founder",
  activity: "blocked", primary_reason: reason, reasons: [reason], next_check_at: null,
  actionable_by: "runtime_or_time", blockers: [], ...extra});
const sample = (rows = [row("idle_no_wake")], extra = {}) => ({firm: {state: "running"},
  infrastructure_state: "running", readiness: {sampled_at: 1000, rows}, active: [],
  needs_you: {requests: []}, accounts: {incidents: []}, ...extra});
const blocked = (kind = "auth", scope = "account", until_at = null) => sample([
  row("pinned_dependency", {next_check_at: until_at, actionable_by: "owner_or_manager",
    blockers: [{incident_id: "i1", alternative_account_usable: false}]}),
], {accounts: {incidents: [{incident_id: "i1", dependency: "codex-main", kind, scope, until_at, resolved_at: null}]}});

test("status ladder: disconnection overrides every firm and role state", () => {
  const value = sample([row("running")], {firm: {state: "stopped"}});
  assert.equal(statusHeadline(value, false), "Can't reach the firm");
  assert.match(statusSentence(value, false), /last successful sample/);
});

test("status ladder: stopped, draining and force stop take precedence over work", () => {
  for (const [state, expected] of [["stopped", "Stopped"], ["draining", "Stopping after current work"], ["stopping", "Force stopping"]]) {
    const value = sample([row("running")], {firm: {state}, infrastructure_state: "stopping"});
    assert.equal(statusHeadline(value), expected);
    assert.match(statusSentence(value), /Linux VM: Stopping/);
  }
});

test("status ladder: an admitted or running period is Working, even without readiness", () => {
  for (const state of ["admitted", "running"]) {
    assert.equal(statusHeadline(sample([row(state)])), "Working");
    assert.equal(statusHeadline(sample([], {readiness: null, active: [{employee_id: "e1", state}]})), "Working");
  }
  assert.equal(statusHeadline(sample([], {active: [{employee_id: "e1", state: "completed"}]})), "Not working");
});

test("status ladder: ready, capacity and due reminder precede decisions", () => {
  for (const reason of ["ready", "firm_capacity", "reminder_due"]) {
    const value = blocked();
    value.readiness.rows.push(row(reason, {employee_id: "e2"}));
    assert.equal(statusHeadline(value), "Starting work");
  }
});

test("status ladder: only a decision which blocks a role makes Waiting on you", () => {
  for (const kind of ["auth", "config", "quota", "outage"]) {
    for (const scope of ["account", "profile"]) assert.equal(statusHeadline(blocked(kind, scope)), "Waiting on you");
  }
  const request = sample([row("owner_request_pending", {blockers: [{request_ids: ["q1"]}]})],
    {needs_you: {requests: [{request_id: "q1", kind: "network_host"}]}});
  assert.equal(statusHeadline(request), "Waiting on you");
  const alternative = blocked();
  alternative.readiness.rows = [row("idle_no_wake", {blockers: [{incident_id: "i1", alternative_account_usable: true}]})];
  assert.equal(needsYou(alternative).count, 1);
  assert.equal(statusHeadline(alternative), "Idle, nothing scheduled");
  assert.equal(statusHeadline(sample([row("idle_no_wake")], {needs_you: request.needs_you})), "Idle, nothing scheduled");
});

test("status ladder: indefinite nondecision owner/manager holds precede timed waits", () => {
  for (const [reason, phrase] of Object.entries({refusal: "Held · work refused", attempts_exhausted: "Held · retry attempts exhausted", temporary_exhausted: "Held · temporary work periods exhausted", owner_paused: "Paused by you", level_pending: "Waiting for role routing", guidance_pending: "Waiting for role guidance", profile_config_hold: "Paused · profile configuration needs repair"})) {
    const value = sample([row(reason, {actionable_by: "owner_or_manager"}), row("scheduled_wake", {employee_id: "e2", next_check_at: 5000})]);
    assert.equal(statusHeadline(value), "Held");
    assert.ok(statusSentence(value).includes(`Founder: ${phrase}.`));
    assert.ok(!statusSentence(value).includes(reason));
  }
  assert.equal(statusHeadline(sample([row("refusal", {next_check_at: 5000, reasons: ["refusal", "scheduled_wake"]})])), "Held");
  assert.equal(statusHeadline(sample([row("level_pending", {next_check_at: 5000, reasons: ["level_pending", "scheduled_wake"]})])), "Held");
  assert.equal(statusHeadline(sample([row("level_pending", {next_check_at: 5000, blockers: [{retry_at: 5000}]})])), `Waiting until ${clockTime(5000)}`);
  // Level retry timestamps are retained in blockers but are not currently included
  // in analysis.py's next_check_at. Do not invent a deadline or call them indefinite.
  assert.equal(statusHeadline(sample([row("level_pending", {blockers: [{retry_at: 5000}]})])), "Not working");
});

test("status ladder: timed outage or quota is a wait, never a decision or Held", () => {
  for (const scope of ["account", "profile"]) {
    for (const kind of ["outage", "quota"]) {
      const value = blocked(kind, scope, 5000);
      value.readiness.rows.push(row("retry_wait", {employee_id: "e2", next_check_at: 4000}));
      assert.equal(statusHeadline(value), `Waiting until ${clockTime(4000)}`);
      assert.equal(needsYou(value).count, 0);
    }
  }
});

test("a timed incident does not hide a separately reported account or profile configuration hold", () => {
  for (const scope of ["account", "profile"]) {
    const value = blocked("outage", scope, 5000);
    value.readiness.rows[0].reasons.push(`${scope}_config_hold`);
    assert.equal(statusHeadline(value), "Held");
    assert.equal(statusSentence(value), `0 of 1 roles are working now. Founder: Paused · ${scope} configuration needs repair.`);
    value.accounts.incidents[0].kind = "config";
    assert.equal(statusHeadline(value), `Waiting until ${clockTime(5000)}`);
  }
});

test("Held names the indefinite role blocker before a timed incident, without raw codes", () => {
  const value = blocked("outage", "account", 5000);
  value.readiness.rows[0].reasons.push("refusal", "account_hold");
  assert.equal(statusHeadline(value), "Held");
  assert.equal(statusSentence(value), "0 of 1 roles are working now. Founder: Held · work refused.");
  assert.equal(readinessPhrase(value.readiness.rows[0], value), "Held · work refused");
  assert.equal(statusHeadline(sample([row("future_reason", {actionable_by: "owner_or_manager"})])), "Not working");
});

test("status ladder: post-restart running firm with all idle roles is idle, not Working", () => {
  const value = sample([row("idle_no_wake"), row("pending_mail_no_wake", {employee_id: "e2"}), row("retired", {employee_id: "e3", activity: "retired"})]);
  assert.equal(statusHeadline(value), "Idle, nothing scheduled");
  assert.match(statusSentence(value), /does not mean the mandate is finished/);
  value.readiness.rows[0].reasons.push("future_reason");
  assert.equal(statusHeadline(value), "Not working");
  assert.match(statusSentence(value), /Founder: idle_no_wake, future_reason/);
});

test("status ladder: unknown reasons stay raw and unavailable readiness is never healthy", () => {
  assert.equal(statusHeadline(sample([row("new_reason")])), "Not working");
  assert.equal(statusSentence(sample([row("new_reason")])), "Founder: new_reason.");
  for (const readiness of [null, undefined, {}]) {
    const value = sample([], {readiness});
    assert.equal(statusHeadline(value), "Status unknown");
    assert.match(statusSentence(value), /Readiness is unavailable/);
  }
  assert.equal(statusHeadline(sample([])), "Not working");
});

test("status sentence counts roles once and lists at most two exceptions with identities", () => {
  const value = sample([
    row("running"), row("running", {employee_id: "e2", identity: "Investigator"}),
    row("owner_request_pending", {employee_id: "e3", identity: "Reviewer", blockers: [{request_ids: ["q1"]}]}),
    row("scheduled_wake", {employee_id: "e4", identity: "Researcher", next_check_at: 5000}),
    row("idle_no_wake", {employee_id: "e5", identity: "Archivist"}),
  ], {active: [{employee_id: "e1", state: "running"}], needs_you: {requests: [{request_id: "q1", kind: "network_host"}]}});
  assert.equal(statusSentence(value), `2 of 5 roles are working now. Reviewer is waiting on your decision. Researcher: Idle · next check ${clockTime(5000)}.`);
});

test("readiness phrases cover running age, scheduled wakes, retries and owner requests", () => {
  const value = sample([row("running")], {roles: [{employee_id: "e1", activation: {started_at: 100}}]});
  assert.equal(readinessPhrase(value.readiness.rows[0], value, 1180), "Working · 18 min");
  assert.equal(readinessPhrase(row("admitted"), sample()), "Working");
  assert.equal(readinessPhrase(row("scheduled_wake", {next_check_at: 4000})), `Idle · next check ${clockTime(4000)}`);
  assert.equal(readinessPhrase(row("retry_wait", {next_check_at: 3000, blockers: [{retry_at: 4000}]})), `Retrying at ${clockTime(4000)}`);
  for (const [kind, phrase] of [["network_host", "website access"], ["github_repository", "repository request"], ["mac_station", "Mac station"], ["new_kind", "new_kind"]]) {
    const current = row("owner_request_pending", {blockers: [{request_ids: ["q1"]}]});
    assert.equal(readinessPhrase(current, sample([current], {needs_you: {requests: [{request_id: "q1", kind}]}})), `Waiting on you · ${phrase}`);
  }
  assert.equal(readinessPhrase(row("owner_request_pending")), "Waiting on you · request pending");
  assert.equal(readinessPhrase(null), "Readiness unavailable");
  assert.equal(readinessPhrase(row("new_reason")), "new_reason");
});

test("readiness dependency phrases name the incident and respect timing and alternatives", () => {
  for (const [kind, suffix] of [["auth", "can't sign in"], ["config", "configuration needs repair"], ["quota", "allowance exhausted"], ["outage", "outage hold"]]) {
    const value = blocked(kind);
    assert.equal(readinessPhrase(value.readiness.rows[0], value), `Paused · codex-main ${suffix}`);
  }
  const value = blocked("outage", "profile", 5000);
  assert.equal(readinessPhrase(value.readiness.rows[0], value), `Paused · codex-main until ${clockTime(5000)}`);
  value.readiness.rows[0].reasons = ["idle_no_wake", "profile_hold"];
  assert.equal(readinessPhrase(value.readiness.rows[0], value), `Paused · codex-main until ${clockTime(5000)}`);
  value.readiness.rows[0] = row("idle_no_wake", {blockers: [{incident_id: "i1", alternative_account_usable: true}]});
  assert.equal(readinessPhrase(value.readiness.rows[0], value), "Idle · nothing scheduled");
});

test("every other readiness reason has a phrase; unrecognized reasons remain visible", () => {
  const expected = {
    ready: "Starting soon", firm_capacity: "Queued for a slot", account_capacity: "Queued for an account slot",
    reminder_due: "Reminder due · starting soon", owner_paused: "Paused by you", idle_no_wake: "Idle · nothing scheduled",
    pending_mail_no_wake: "Mail waiting, already offered", idle_inbox_review_available: "Mail waiting for idle review", refusal: "Held · work refused",
    attempts_exhausted: "Held · retry attempts exhausted", temporary_exhausted: "Held · temporary work periods exhausted",
    level_pending: "Waiting for role routing", guidance_pending: "Waiting for role guidance", exit_pending: "Finishing current work", retired: "Retired",
    firm_stopped: "Firm stopped", firm_draining: "Stopping after current work", firm_stopping: "Force stopping",
    infrastructure_not_ready: "Waiting for the VM", account_config_hold: "Paused · account configuration needs repair",
    profile_config_hold: "Paused · profile configuration needs repair", account_quota_hold: "Paused · account allowance exhausted",
    profile_quota_hold: "Paused · model allowance exhausted",
    account_hold: "Paused · account hold", profile_hold: "Paused · profile hold", pinned_dependency: "Paused · execution dependency held", unknown: "unknown",
  };
  for (const [reason, phrase] of Object.entries(expected)) assert.equal(readinessPhrase(row(reason)), phrase);
  assert.equal(readinessPhrase(row("idle_no_wake", {reasons: ["idle_no_wake", "profile_config_hold"]})), "Paused · profile configuration needs repair");
});

test("ages distinguish missing, future, zero and elapsed samples without rounded overclaims", () => {
  assert.equal(age(null, 100), "Age unavailable");
  assert.equal(age(undefined, 100), "Age unavailable");
  assert.equal(age(NaN, 100), "Age unavailable");
  assert.equal(age(200, 100), "0 s ago");
  assert.equal(age(0, 59), "59 s ago");
  assert.equal(age(0, 60), "1 min ago");
  assert.equal(age(0, 3599), "59 min ago");
  assert.equal(age(0, 3600), "1 h ago");
  assert.equal(age(0, 86400), "1 d ago");
  assert.equal(clockTime(null), "time unavailable");
  assert.match(clockTime(0), /^\d{2}:\d{2}$/);
});

test("role hierarchy is ordered independently of arrival order without changing input", () => {
  const roles = ["founder/z", "founder/a/child", "founder", "founder/a"]
    .map((address) => Object.freeze({address}));
  Object.freeze(roles);
  const forest = buildRoleForest(roles);
  assert.equal(forest.length, 1);
  assert.equal(forest[0].role.address, "founder");
  assert.deepEqual(forest[0].children.map((node) => node.role.address), ["founder/a", "founder/z"]);
  assert.equal(forest[0].children[0].children[0].role.address, "founder/a/child");
  assert.deepEqual(buildRoleForest([...roles].reverse()), forest);
});

test("partially loaded branches stay visible when their parent is absent", () => {
  const role = {address: "founder/team/worker"};
  assert.deepEqual(buildRoleForest([role]), [{role, children: []}]);
  assert.deepEqual(buildRoleForest([]), []);
});

test("incident chips use recorded resolution, duration and explicit owner attribution", () => {
  const incident = {created_at: 0, resolved_at: 2340, resolved_by: "owner"};
  assert.equal(incidentStatus(incident), `Resolved ${time(2340)} · cleared by you · paused 39 min`);
  for (const resolved_by of [null, "runtime", "expired", "superseded"]) {
    assert.equal(incidentStatus({...incident, resolved_by}), `Resolved ${time(2340)} · paused 39 min`);
  }
  assert.equal(incidentStatus({resolved_at: 0}), `Resolved ${time(0)}`);
  assert.equal(incidentStatus({until_at: 3000}), `Paused until ${time(3000)}`);
  assert.equal(incidentStatus({}), "Paused · needs attention");
  assert.equal(incidentStatus({status: null}), "Status unavailable");
  assert.equal(incidentStatus(null), "Status unavailable");
});

test("decision rows name only known decision makers", () => {
  for (const [status, label] of [["granted", "Allowed"], ["denied", "Declined"], ["withdrawn", "Withdrawn"], ["new_status", "new_status"]]) {
    const request = {status, decided_at: 100};
    assert.equal(decisionStatus(request), `${label} ${time(100)}`);
    assert.equal(decisionStatus({...request, decided_by: "owner"}), `${label} ${time(100)} · by you`);
    assert.equal(decisionStatus({...request, decided_by: "runtime"}), `${label} ${time(100)} · by the runtime`);
  }
});

test("timestamps use local calendar days and change from time to date at midnight", () => {
  const date = new Date(2026, 9, 29, 23, 59);
  const at = date.getTime() / 1000;
  assert.equal(time(at, at), "23:59");
  assert.equal(time(at, new Date(2026, 9, 30, 0, 0).getTime() / 1000), `${date.toLocaleDateString()} 23:59`);
  assert.equal(time(at, new Date(2025, 9, 29, 23, 59).getTime() / 1000), `${date.toLocaleDateString()} 23:59`);
  for (const invalid of [null, undefined, NaN, Infinity]) assert.equal(time(invalid, at), "time unavailable");
  assert.equal(time(at, null), "time unavailable");
});

test("incident titles describe both scopes and each cause in plain words", () => {
  for (const [scope, subject] of [["account", "Account"], ["profile", "Profile"]]) {
    for (const [kind, cause] of [["auth", "can't sign in"], ["config", "has a configuration problem"], ["quota", "has an allowance hold"], ["outage", "has an outage hold"], ["future", "has an execution hold"]]) {
      assert.equal(incidentTitle({scope, dependency: "main", kind}), `${subject} main ${cause}`);
    }
  }
});

test("an authentication hold says whether signing in can help", () => {
  const cases = [
    [undefined, "can't sign in", "Can't sign in"],
    [null, "can't sign in", "Can't sign in"],
    ["sign_in", "can't sign in", "Can't sign in"],
    ["organization", "is blocked by its organization", "Blocked by its organization"],
    ["account", "is on hold at the provider", "On hold at the provider"],
  ];
  for (const [repair, cause, label] of cases) {
    const incident = {scope: "account", dependency: "main", kind: "auth", repair};
    assert.equal(authCause(incident), cause);
    assert.equal(authLabel(incident), label);
    assert.equal(incidentTitle(incident), `Account main ${cause}`);
    const value = blocked();
    value.accounts.incidents[0].repair = repair;
    assert.equal(readinessPhrase(value.readiness.rows[0], value), `Paused · codex-main ${cause}`);
    assert.equal(statusSentence(value), "0 of 1 roles are working now. Founder is waiting on your decision.");
  }
  assert.equal(authCause(undefined), "can't sign in");
  assert.equal(incidentTitle({scope: "account", dependency: "main", kind: "quota", repair: "organization"}), "Account main has an allowance hold");
});

test("an authentication card asks for sign-in only when that can repair the hold", () => {
  const command = "firm login main --provider claude";
  const guidance = "The provider's own sentence.";
  for (const repair of [undefined, null, "sign_in"]) {
    const card = authRecovery({kind: "auth", repair, guidance, login_command: command});
    assert.deepEqual([card.guidance, card.command, card.button], [guidance, command, "I've signed in again · resume work"]);
    assert.match(card.commandNote, /^Sign in with this command, then resume work\. /);
  }
  for (const repair of ["organization", "account"]) {
    const card = authRecovery({kind: "auth", repair, guidance, login_command: command});
    // The command stays available for switching accounts, but the card does not ask for it.
    assert.deepEqual([card.guidance, card.command, card.button], [guidance, command, "Resume work"]);
    assert.match(card.commandNote, /^This command signs in to the account\. /);
    assert.doesNotMatch(card.commandNote, /then resume work/);
  }
  // A removed account has no command, and an older row may carry no guidance.
  assert.deepEqual(authRecovery({kind: "auth"}), {
    guidance: "Sign in again, then resume work.", command: null,
    commandNote: "Sign in with this command, then resume work. Credentials stay on your computer and never pass through this page.",
    button: "I've signed in again · resume work",
  });
});

test("VM and runtime labels share state wording without hiding unknown states", () => {
  for (const [state, label] of Object.entries({running: "Running", stopped: "Stopped", starting: "Starting", stopping: "Stopping", failed: "Failed", unknown: "Unknown", not_configured: "Not configured"})) assert.equal(vmState(state), label);
  for (const [state, label] of Object.entries({running: "Accepting work", stopped: "Not accepting work", draining: "Stopping after current work", stopping: "Force stopping"})) assert.equal(runtimeState(state), label);
  for (const format of [vmState, runtimeState]) {
    assert.equal(format(undefined), "Unknown");
    assert.equal(format("future_state"), "future_state");
  }
});

const mail = (id, at, extra = {}) => ({message_id: id, sequence: at, created_at: at,
  conversation_id: id, author: {employee_id: "role"}, recipients: [{employee_id: "owner"}], ...extra});
test("Inbox groups only by conversation or incident references and orders decisions by decision time", () => {
  const messages = [mail("m1", 10, {conversation_id: "c1"}), mail("m2", 40, {conversation_id: "c1"}),
    mail("m3", 30, {author: {employee_id: "runtime"}, regarding: {kind: "incident", id: "i1"}}),
    mail("m4", 20, {author: {employee_id: "runtime"}, regarding: {kind: "incident", id: "i1"}}),
    mail("m5", 25, {conversation_id: "c1", regarding: {kind: "request", id: "q1"}}),
  ];
  const decisions = [{request_id: "q2", created_at: 1, decided_at: 50}, {request_id: "q1", decided_at: 60}];
  const before = JSON.stringify(messages);
  const groups = inboxGroups(messages, decisions);
  assert.deepEqual(groups.map((group) => group.key), ["conversation:c1", "decision:q2", "incident:i1"]);
  assert.deepEqual(groups[0].messages.map((item) => item.message_id), ["m2", "m5", "m1"]);
  assert.equal(groups[0].decisions[0].request_id, "q1");
  assert.deepEqual(groups[2].messages.map((item) => item.message_id), ["m3", "m4"]);
  assert.equal(JSON.stringify(messages), before);
  assert.deepEqual(inboxGroups([]), []);
});

test("including role mail preserves the selected owner view and its fresh disposition", () => {
  const pending = mail("new", 4, {owner_delivery: {disposition: "pending"}});
  const done = mail("done", 6);
  const between = mail("roles", 5, {recipients: [{employee_id: "another-role"}]});
  assert.deepEqual(inboxWindow([pending], [done, between, mail("new", 4)]), [between, pending]);
  assert.deepEqual(inboxWindow([pending], [between], 1), [between]);
  assert.deepEqual(inboxWindow([]), []);
});


test("reply action selection is per-message and survives saved retry payloads", async () => {
  const {replyActionSelection, recipientDesignation} = await import("../src/firm_runtime/web_console/format.js");
  const owner = {employee_id: "owner"};
  const alice = {employee_id: "e1", address: "founder/alice"};
  const bob = {employee_id: "e2", address: "founder/bob"};
  assert.deepEqual(replyActionSelection([owner, alice, alice]).selected, ["e1"]);
  assert.deepEqual(replyActionSelection([owner, alice, bob]).selected, []);
  const saved = JSON.parse(JSON.stringify({payload: {action_recipients: ["e2"]}, replyAudience: [alice, bob]}));
  assert.deepEqual(replyActionSelection(saved.replyAudience, saved.payload.action_recipients),
    {recipients: [alice, bob], selected: ["e2"]});
  assert.deepEqual(replyActionSelection([owner, alice, bob]).selected, []);
  assert.equal(recipientDesignation({action_required: true}), "Action");
  assert.equal(recipientDesignation({action_required: false}), "FYI");
});

test("conditional idle mail review has a truthful readiness explanation", () => {
  const value = sample([row("idle_inbox_review_available")]);
  assert.equal(statusHeadline(value), "Mail awaiting idle review");
  assert.match(statusSentence(value), /no ordinary work is runnable/);
  value.readiness.rows[0].reasons.push("scheduled_wake");
  value.readiness.rows[0].next_check_at = 9000;
  assert.equal(statusHeadline(value), "Mail awaiting idle review");
});

test("mail titles use nullable thread subjects and separate one-line previews", () => {
  assert.equal(mailTitle({subject: "Fixed", body: "Another title"}), "Fixed");
  assert.equal(mailTitle({subject: null, body: "Access granted: example.com\n\nThe owner granted it."}), "Access granted: example.com");
  assert.equal(mailTitle({subject: null, body: "\n  First\n  second"}), "First");
  assert.equal(mailTitle({subject: null, preview: "Saved preview"}), "Saved preview");
  assert.equal(mailTitle({subject: null, body: "x".repeat(100)}).length, 80);
});
test("generated context precedes the author's body with explicit attribution", () => {
  const text = mailText({summary: "Earlier discussion.", body: "Please join."});
  assert.ok(text.includes("generated by Operations at the sender’s request"));
  assert.ok(text.includes("not an Operations instruction or the sender’s words"));
  const closing = "End of generated context. The sender's introduction follows.";
  assert.ok(text.indexOf("Earlier discussion.") < text.indexOf(closing));
  assert.ok(text.indexOf(closing) < text.indexOf("Please join."));
  assert.equal(mailText({body: "Exact body."}), "Exact body.");
});

test("owner mail labels distinguish read receipt from a dismissed message", () => {
  assert.equal(ownerMailState({owner_delivery: {disposition: "read"}}), "Read");
  assert.equal(ownerMailState({owner_delivery: {disposition: "pending"}}), "New");
  assert.equal(ownerMailState({owner_delivery: {disposition: "dismissed"}}), "Done");
});
