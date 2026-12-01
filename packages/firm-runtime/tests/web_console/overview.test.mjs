import assert from "node:assert/strict";
import test from "node:test";
import {FakeEvent, fakeApi, fakeWindow, panelContext, settle} from "../web_console_fake_dom.mjs";
import {createOverview, founderTemplate} from "../../src/firm_runtime/web_console/overview.js";

const founder = {employee_id: "e1", address: "founder", identity: "Founder", mandate_revision: 1};
const idle = {employee_id: "e1", identity: "Founder", address: "founder", activity: "idle", primary_reason: "idle_no_wake", reasons: ["idle_no_wake"], blockers: []};
const snapshot = (extra = {}) => ({
  firm: {state: "running", console_scope: "scope", firm_id: "demo"}, infrastructure_state: "running",
  readiness: {sampled_at: 1, rows: [idle]}, roles: [founder], active: [],
  needs_you: {requests: [], owner_mail: 0}, accounts: {accounts: [], incidents: []}, ...extra,
});
const request = {request_id: "q1", employee_id: "e1", address: "founder", kind: "network_host", resource: "pypi.org", purpose: "Install", created_at: 1};
const incident = {incident_id: "i1", scope: "account", dependency: "main", kind: "auth", created_at: 1, until_at: null, resolved_at: null, login_command: "firm login main"};
const message = (id, extra = {}) => ({message_id: id, conversation_id: id, created_at: 1, subject: `Subject ${id}`, body: "Body",
  author: {employee_id: "e1", address: "founder"}, recipients: [{employee_id: "owner"}], ...extra});
const notice = (id, incidentId) => message(id, {author: {employee_id: "runtime"}, regarding: {kind: "incident", id: incidentId, status: "open"}});

function overview(t, answers = {}, overrides = {}) {
  const window = fakeWindow(t);
  const api = fakeApi({
    "/api/results": {results: []}, "/api/requests": {pending: [], recent: []}, "/api/incidents": {open: [], recent: []},
    "/api/analysis/network": {live: true, enabled: true, allowed_hosts: []}, "/api/inbox": {messages: [], next_cursor: null},
    "/api/roles/e1": {documents: {mandate: {text: "Build the thing.", revision: 1, author_id: "owner"}}, continuation: null},
    ...answers,
  });
  const context = panelContext(window, {api, ...overrides});
  return {window, $: context.$, api, context, panel: createOverview(context)};
}
const live = () => new AbortController().signal;
const decisionCards = ($) => $("#decision-list").querySelectorAll(".decision-card");

test("decisions show one card per pending request and indefinite incident, keyed by id", (t) => {
  const {$, panel} = overview(t);
  panel.update(snapshot({
    needs_you: {requests: [request, {...request, request_id: "q2", status: "granted"}], owner_mail: 0},
    accounts: {accounts: [], incidents: [incident, {...incident, incident_id: "timed", until_at: 50}]},
  }));
  const cards = decisionCards($);
  assert.deepEqual(cards.map((card) => card.dataset.requestId || card.dataset.incidentId), ["q1", "i1"]);
  assert.equal($("#decision-list").querySelectorAll(".empty-state").length, 0);
  panel.update(snapshot());
  assert.equal(decisionCards($).length, 0);
  assert.equal($("#decision-list").querySelectorAll(".empty-state").length, 1);
});

test("a decision card names the asker by name in its heading and by path on its meta line, once when they match", (t) => {
  const {$, panel} = overview(t);
  panel.update(snapshot({needs_you: {requests: [request], owner_mail: 0}}));
  const meta = () => decisionCards($)[0].querySelector(".role-meta").textContent;
  assert.match(decisionCards($)[0].querySelector("h3").textContent, /^Founder asks for/);
  assert.match(meta(), /^founder · asked /);
  panel.update(snapshot({needs_you: {requests: [request], owner_mail: 0}, readiness: {sampled_at: 1, rows: [{...idle, identity: "founder"}]}}));
  assert.match(meta(), /^Asked /);
});

test("an unchanged poll keeps a decision card and its draft reason mounted; a changed request rebuilds it", (t) => {
  const {$, panel} = overview(t);
  const data = snapshot({needs_you: {requests: [request], owner_mail: 0}});
  panel.update(data);
  const [card] = decisionCards($);
  card.querySelector("textarea").value = "half-written reason";
  panel.update(structuredClone(data));
  assert.equal(decisionCards($)[0], card);
  assert.equal(card.querySelector("textarea").value, "half-written reason");
  // The asker's readiness changing is not a change to the request.
  panel.update(snapshot({needs_you: {requests: [request], owner_mail: 0},
    readiness: {sampled_at: 2, rows: [{...idle, activity: "blocked", reasons: ["owner_request_pending"], blockers: [{request_ids: ["q1"]}]}]}}));
  assert.equal(decisionCards($)[0] === card, true);
  panel.update(snapshot({needs_you: {requests: [{...request, purpose: "Something else"}], owner_mail: 0}}));
  assert.notEqual(decisionCards($)[0], card);
});

test("approving a request sends a grant under its own action key, then refreshes", async (t) => {
  const {$, panel, context} = overview(t);
  panel.update(snapshot({needs_you: {requests: [request], owner_mail: 0}}));
  assert.deepEqual(decisionCards($)[0].querySelectorAll(".owner-controls button").map((node) => node.textContent), ["Approve pypi.org", "Decline…"]);
  decisionCards($)[0].querySelector(".owner-controls button").click();
  await settle();
  assert.deepEqual(context.posts, [{path: "/api/requests/decide", body: {request_id: "q1", action: "grant"}, key: "firm-request:q1:grant"}]);
  assert.deepEqual(context.refreshes, [true]);
});

test("declining needs a reason, and sends it trimmed under the decline key", async (t) => {
  const {$, panel, context} = overview(t);
  panel.update(snapshot({needs_you: {requests: [request], owner_mail: 0}}));
  const [card] = decisionCards($);
  const form = card.querySelector(".deny-form");
  assert.equal(form.hidden, true);
  card.querySelectorAll(".owner-controls button")[1].click();
  await settle();
  assert.equal(form.hidden, false);
  const reason = form.querySelector("textarea");
  assert.equal(card.ownerDocument.activeElement, reason);
  form.querySelector("button[type=submit]").click();
  await settle();
  assert.deepEqual(context.posts, []);
  assert.notEqual(reason.validationMessage, "");
  reason.dispatchEvent(new FakeEvent("input"));
  assert.equal(reason.validationMessage, "");
  reason.value = "  Not this quarter  ";
  form.querySelector("button[type=submit]").click();
  await settle();
  assert.deepEqual(context.posts, [{path: "/api/requests/decide", body: {request_id: "q1", action: "deny", reason: "Not this quarter"}, key: "firm-request:q1:deny"}]);
  assert.equal(form.querySelector("button[type=submit]").dataset.busy, undefined);
});

test("a failed decline is reported as an error and leaves the form usable", async (t) => {
  const {$, panel, context} = overview(t, {}, {post: async () => { throw new Error("refused"); }});
  panel.update(snapshot({needs_you: {requests: [request], owner_mail: 0}}));
  const form = decisionCards($)[0].querySelector(".deny-form");
  form.querySelector("textarea").value = "No";
  form.querySelector("button[type=submit]").click();
  await settle();
  assert.deepEqual(context.notices, [{text: "refused", error: true}]);
  assert.equal(form.querySelector("button[type=submit]").disabled, false);
});

test("an authentication incident offers its login command and clears under the incident key", async (t) => {
  const {window, $, panel, context} = overview(t);
  panel.update(snapshot({accounts: {accounts: [], incidents: [incident]}}));
  const [card] = decisionCards($);
  assert.equal(card.querySelector(".command-line code").textContent, "firm login main");
  card.querySelector(".command-line button").click();
  await settle();
  assert.deepEqual(window.clipboard, ["firm login main"]);
  card.querySelector("button.primary").click();
  await settle();
  assert.deepEqual(context.posts, [{path: "/api/incidents/clear", body: {incident_id: "i1"}, key: "firm-incident:i1:clear"}]);
});

test("a hold the owner cleared reports whether work has started on that account since", async (t) => {
  const cleared = {...incident, resolved_by: "owner", resolved_at: 100};
  const {$, panel} = overview(t, {"/api/incidents": {open: [], recent: [cleared]}});
  const account = {account_id: "main", provider: "codex", active: 0, max_active: 1};
  const recovery = () => $("#decision-list").querySelectorAll(".recovery-card");
  panel.update(snapshot({accounts: {accounts: [{...account, last_started_at: 50}], incidents: []}}));
  // Recent incidents arrive with the secondary refresh; the card follows its render.
  assert.equal(recovery().length, 0);
  await panel.refresh(live());
  const waiting = recovery().map((card) => card.textContent);
  panel.update(snapshot({accounts: {accounts: [{...account, last_started_at: 150}], incidents: []}}));
  const started = recovery().map((card) => card.textContent);
  assert.equal(waiting.length, 1);
  assert.equal(started.length, 1);
  assert.notEqual(waiting[0], started[0]);
  // A new hold on the same dependency replaces the recovery note with its decision card.
  panel.update(snapshot({accounts: {accounts: [account], incidents: [{...incident, incident_id: "i2"}]}}));
  assert.equal(recovery().length, 0);
});

const mailLines = ($) => $("#owner-mail").querySelectorAll("a.mail-line");

test("new owner mail is one linked line per message; replying and marking done live in the Inbox", async (t) => {
  const {$, panel, api} = overview(t, {"/api/inbox": {messages: [message("m1"), notice("n1", "i9")], next_cursor: null}});
  panel.update(snapshot({needs_you: {requests: [], owner_mail: 2}}));
  await panel.refresh(live());
  assert.equal(new URLSearchParams(api.called("/api/inbox")[0].split("?")[1]).get("limit"), "10");
  assert.deepEqual(mailLines($).map((link) => link.href), ["#inbox?message=m1", "#inbox?message=n1"]);
  assert.equal(mailLines($)[0].children[0].textContent, "founder");
  assert.equal(mailLines($)[0].children[1].textContent, "Subject m1");
  assert.match(mailLines($)[1].textContent, /^Runtime notice/);
  assert.equal($("#owner-mail").querySelectorAll("button").length, 0);
  assert.equal($("#owner-mail").querySelectorAll(".mail-more").length, 0);
});

test("the mail list says how many more new messages wait in the Inbox", async (t) => {
  const {$, panel} = overview(t, {"/api/inbox": {messages: Array.from({length: 10}, (_, i) => message(`m${i}`)), next_cursor: "c10"}});
  panel.update(snapshot({needs_you: {requests: [], owner_mail: 14}}));
  await panel.refresh(live());
  assert.equal(mailLines($).length, 10);
  const more = $("#owner-mail .mail-more a");
  assert.equal(more.textContent, "4 more in the Inbox");
  assert.equal(more.href, "#inbox");
});

test("mail lines are reused across polls and dropped when the message leaves the view", async (t) => {
  const {$, panel, api} = overview(t, {"/api/inbox": {messages: [message("m1"), message("m2")], next_cursor: null}});
  panel.update(snapshot());
  await panel.refresh(live());
  const [line] = mailLines($);
  await panel.refresh(live());
  assert.equal(mailLines($)[0], line);
  api.answers["/api/inbox"] = {messages: [message("m2")], next_cursor: null};
  await panel.refresh(live());
  assert.deepEqual(mailLines($).map((link) => link.href), ["#inbox?message=m2"]);
});

test("mail that has never loaded is unavailable; an empty New view says nothing is new", async (t) => {
  const {$, panel, api} = overview(t, {"/api/inbox": new Error("inbox down")});
  panel.update(snapshot());
  await panel.refresh(live());
  assert.match($("#owner-mail").textContent, /unavailable/);
  api.answers["/api/inbox"] = {messages: [], next_cursor: null};
  await panel.refresh(live());
  assert.equal($("#owner-mail").textContent, "No new mail from the firm.");
});

test("the Overview states the mandate's first sentence from its first page, cached by revision", async (t) => {
  const text = "Build the thing. Then sell it.\n\nMore detail follows.";
  const {$, panel, api} = overview(t, {"/api/roles/e1": {documents: {mandate: {text, revision: 1, author_id: "owner"}}, continuation: "next"}});
  panel.update(snapshot());
  await panel.refresh(live());
  assert.equal(api.called("/api/roles/e1").length, 1);
  assert.equal($("#mandate-text").textContent, "Build the thing.");
  assert.equal($("#mandate a").href, "#team");
  await panel.refresh(live());
  assert.equal(api.called("/api/roles/e1").length, 1);
  panel.update(snapshot({roles: [{...founder, mandate_revision: 2}]}));
  await panel.refresh(live());
  assert.equal(api.called("/api/roles/e1").length, 2);
});

test("results that fail before any loaded say so; a later failure keeps the loaded cards", async (t) => {
  const result = {message_id: "m1", path: "shared", name: "report.md", created_at: 1, subject: "Report", author: {identity: "Founder"}};
  const {$, panel, api} = overview(t, {"/api/results": new Error("results down")});
  panel.update(snapshot());
  await panel.refresh(live());
  assert.match($("#latest-results").textContent, /results down/);
  api.answers["/api/results"] = {results: [result]};
  await panel.refresh(live());
  assert.equal($("#latest-results").querySelectorAll(".result-card").length, 1);
  api.answers["/api/results"] = new Error("results down again");
  await panel.refresh(live());
  assert.equal($("#latest-results").querySelectorAll(".result-card").length, 1);
});

test("Instruct the founder is offered only while the firm is idle with nothing scheduled", async (t) => {
  const {$, panel, context} = overview(t);
  panel.update(snapshot());
  assert.equal($("#instruct-founder").hidden, false);
  $("#instruct-founder").click();
  assert.deepEqual(context.instructions, [[founder, founderTemplate]]);
  panel.update(snapshot({readiness: {sampled_at: 1, rows: [{...idle, activity: "running", reasons: ["running"]}]}}));
  assert.equal($("#instruct-founder").hidden, true);
  panel.update(snapshot({roles: []}));
  assert.equal($("#instruct-founder").hidden, true);
});

test("an aborted refresh leaves the mail view untouched", async (t) => {
  const {$, panel} = overview(t, {"/api/inbox": {messages: [message("m1")], next_cursor: null}});
  panel.update(snapshot());
  const controller = new AbortController();
  controller.abort();
  await panel.refresh(controller.signal);
  assert.equal($("#owner-mail").children.length, 0);
});

test("facts list each account with its hold and the web access state", async (t) => {
  const {$, panel} = overview(t, {"/api/analysis/network": {live: true, enabled: false, allowed_hosts: []}});
  const account = {account_id: "main", provider: "codex", active: 1, max_active: 2};
  panel.update(snapshot({accounts: {accounts: [account, {...account, account_id: "spare"}], incidents: [incident]}}));
  await panel.refresh(live());
  const facts = new Map($("#facts").children.map((item) => [item.querySelector("dt").textContent, item.querySelectorAll("dd")[0].textContent]));
  assert.ok(facts.has("main") && facts.has("spare") && facts.has("Web access"));
  assert.notEqual(facts.get("main"), facts.get("spare"));
  assert.ok(![...$("#facts").querySelectorAll("dd.source-age")].some((node) => node.dataset.source == null));
});
