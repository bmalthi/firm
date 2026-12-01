import assert from "node:assert/strict";
import test from "node:test";
import {FakeEvent, FakeWindow, fakeWindow, installGlobals, json, settle} from "../web_console_fake_dom.mjs";
import {createApp} from "../../src/firm_runtime/web_console/app.js";
import {founderTemplate} from "../../src/firm_runtime/web_console/overview.js";

const rows = [
  {employee_id: "e1", identity: "Founder", address: "founder", activity: "idle", primary_reason: "idle_no_wake", reasons: ["idle_no_wake"], blockers: []},
  {employee_id: "e2", identity: "Analyst", address: "founder/analyst", activity: "idle", primary_reason: "idle_no_wake", reasons: ["idle_no_wake"], blockers: []},
];
const roles = rows.map((row) => ({employee_id: row.employee_id, identity: row.identity, address: row.address, mandate_revision: 1, direct_report_count: 0, accepts_mail: true}));
const message = (id, extra = {}) => ({message_id: id, conversation_id: id, sequence: 1, created_at: 1, subject: `Subject ${id}`, body: "Body",
  author: {employee_id: "e2", address: "founder/analyst"}, recipients: [{employee_id: "owner"}], owner_delivery: {disposition: "pending"},
  reply_audience: [{employee_id: "owner"}, {employee_id: "e2", address: "founder/analyst", identity: "Analyst"}], ...extra});

// A firm console served by the fake window. `server` holds what each route answers, so a
// test changes the firm by editing it; POSTs are answered by `server.post` (status, body).
function firm(window) {
  const server = {
    scope: "scope-1", epoch: "h1", snapshotError: null, snapshotGate: null, extra: {},
    control: {firm_state: "running", can_resume: false, can_close: true, startup_error: null},
    inbox: [], requests: {pending: [], recent: []}, failing: new Set(),
    post: () => json({ok: true}),
  };
  const now = () => window.clock.now / 1000;
  const fail = (path) => server.failing.has(path) ? json({error: {message: `${path} unavailable`}}, 500) : null;
  window.route("/api/snapshot", async () => {
    if (server.snapshotGate) await server.snapshotGate;
    if (server.snapshotError) throw server.snapshotError;
    return {
      firm: {firm_id: "demo", state: "running", console_scope: server.scope}, host_epoch: server.epoch, sampled_at: now(),
      infrastructure_state: "running", readiness: {sampled_at: now(), rows}, roles, role_tree: {continuation: null},
      active: [], held: [], waiting_roles: 0, needs_you: {requests: [], owner_mail: server.inbox.length},
      accounts: {accounts: [], incidents: []}, drain_outcomes: [], failure_history: [],
      github: {repositories: [], grants: [], revocations: []}, usage: {sessions: []}, ...server.extra,
    };
  });
  window.route("/api/control/status", () => ({...server.control, sampled_at: now()}));
  window.route("/api/results", () => fail("/api/results") || {results: [], truncated: false, sampled_at: now()});
  window.route("/api/requests", () => fail("/api/requests") || {...server.requests, sampled_at: now()});
  window.route("/api/incidents", () => ({open: [], recent: [], sampled_at: now()}));
  window.route("/api/analysis/network", () => ({semantics: "", live: true, enabled: true, allowed_hosts: [], rows: [], pending_requests: [], coverage: {}, sampled_at: now()}));
  window.route("/api/analysis/resources", () => ({disk: {}, sampled_at: now()}));
  window.route("/api/inbox", () => ({messages: server.inbox, next_cursor: null, sampled_at: now()}));
  window.route("/api/files/roots", () => ({available: false, roots: [], reason: "stopped"}));
  window.route((request) => request.path.startsWith("/api/roles/e"), () => ({documents: {mandate: {text: "Mandate.", revision: 1}}, continuation: null}));
  window.route((request) => request.method === "POST", (request) => server.post(request));
  return server;
}

async function boot(t, {hash = "", setup} = {}) {
  const window = fakeWindow(t, {hash});
  const server = firm(window);
  setup?.(server);
  const app = createApp(window);
  t.after(() => app.stop());
  await app.start();
  await settle();
  const $ = (selector) => window.document.querySelector(selector);
  return {window, server, app, $};
}
async function go(window, hash) {
  window.location.hash = hash;
  await settle();
}
const posts = (window, path) => window.requests.filter((request) => request.method === "POST" && request.path === path);
const visibleRoutes = ($) => $("#main").querySelectorAll(".route").filter((panel) => !panel.hidden).map((panel) => panel.id);
async function send($, body) {
  if (body !== undefined) $("#send-body").value = body;
  $("#send-form").querySelector("button[type=submit]").click();
  await settle();
}

test("importing the module only defines the factory; a manual-boot page is never booted", async (t) => {
  assert.equal(typeof createApp, "function");
  const window = new FakeWindow();
  t.after(installGlobals(window));
  await import("../../src/firm_runtime/web_console/app.js?manual-boot");
  assert.equal(window.listenerCount("hashchange"), 0);
  assert.equal(window.requests.length, 0);
  assert.deepEqual(window.clock.intervals(), []);
});

test("start opens the Overview, fills the shell from the snapshot and begins polling", async (t) => {
  const {window, app, $} = await boot(t);
  assert.deepEqual(visibleRoutes($), ["route-overview"]);
  assert.deepEqual($("#destinations").querySelectorAll("a[aria-current=page]").map((a) => a.hash), ["#overview"]);
  assert.equal($("#firm-name").textContent, "demo");
  assert.match(window.document.title, /^demo\b/);
  assert.equal($("#decision-count").hidden, true);
  assert.equal($("#banner").hidden, true);
  assert.equal(app.state().connected, true);
  assert.deepEqual($("#send-recipients").options.map((option) => option.value), ["e1", "e2"]);
  assert.equal($("#send-form button[type=submit]").disabled, false);
  assert.deepEqual(window.clock.intervals(), [1000, 3000]);
  assert.equal(window.listenerCount("hashchange"), 1);
});

test("stop ends polling and hash navigation", async (t) => {
  const {window, app} = await boot(t);
  app.stop();
  assert.deepEqual(window.clock.intervals(), []);
  assert.equal(window.listenerCount("hashchange"), 0);
  const before = window.requests.length;
  await window.clock.advance(10_000);
  assert.equal(window.requests.length, before);
});

test("hash routes show one page, mark its link and fall back to Overview", async (t) => {
  const {window, app, $} = await boot(t);
  for (const route of ["inbox", "results", "team", "system"]) {
    await go(window, `#${route}`);
    assert.equal(app.state().route, route);
    assert.deepEqual(visibleRoutes($), [`route-${route}`]);
    assert.deepEqual($("#destinations").querySelectorAll("a[aria-current=page]").map((a) => a.hash), [`#${route}`]);
  }
  await go(window, "#not-a-page");
  assert.deepEqual(visibleRoutes($), ["route-overview"]);
  assert.ok(window.scrolls.length >= 6);
});

test("each poll refreshes the snapshot and only the visible page's sources", async (t) => {
  const {window, $} = await boot(t);
  const count = (path) => window.requested(path).length;
  const tick = async () => {
    const before = {snapshot: count("/api/snapshot"), resources: count("/api/analysis/resources"), inbox: count("/api/inbox"), results: count("/api/results")};
    await window.clock.advance(3000);
    return {snapshot: count("/api/snapshot") - before.snapshot, resources: count("/api/analysis/resources") - before.resources,
      inbox: count("/api/inbox") - before.inbox, results: count("/api/results") - before.results};
  };
  // Overview polls its own mail and latest results, never System's disk readings.
  assert.deepEqual(await tick(), {snapshot: 1, resources: 0, inbox: 1, results: 1});
  await go(window, "#team");
  assert.deepEqual(await tick(), {snapshot: 1, resources: 0, inbox: 0, results: 0});
  await go(window, "#system");
  window.clock.now += 60_000;
  assert.equal((await tick()).resources, 1);
  assert.equal($("#route-system").hidden, false);
});

test("a poll is skipped while the previous snapshot request is still in flight", async (t) => {
  const {window, server} = await boot(t);
  let release;
  server.snapshotGate = new Promise((resolve) => { release = resolve; });
  const before = window.requested("/api/snapshot").length;
  await window.clock.advance(3000);
  await window.clock.advance(3000);
  assert.equal(window.requested("/api/snapshot").length, before + 1);
  server.snapshotGate = null;
  release();
  await settle();
  await window.clock.advance(3000);
  assert.equal(window.requested("/api/snapshot").length, before + 2);
});

test("losing the firm shows the banner and turns mutations off until the connection returns", async (t) => {
  const {window, server, app, $} = await boot(t);
  server.snapshotError = new TypeError("Failed to fetch");
  await window.clock.advance(3000);
  assert.equal(app.state().connected, false);
  assert.equal($("#banner").hidden, false);
  assert.match($("#freshness").textContent, /^Disconnected/);
  const mutations = window.document.querySelectorAll("[data-mutation]");
  assert.ok(mutations.length > 0);
  assert.ok(mutations.every((node) => node.disabled && node.getAttribute("aria-describedby") === "banner"));
  $("#send-body").value = "while offline";
  $("#send-form").requestSubmit();
  await settle();
  assert.equal(posts(window, "/api/messages/send").length, 0);
  server.snapshotError = null;
  await window.clock.advance(3000);
  assert.equal($("#banner").hidden, true);
  assert.equal($("#send-form button[type=submit]").disabled, false);
  assert.equal($("#send-form button[type=submit]").hasAttribute("aria-describedby"), false);
});

test("an unanswered send keeps the draft and retries under the same operation id; an edit is a new operation", async (t) => {
  const {window, server, $} = await boot(t);
  const statuses = [500, 500, 500, 200];
  server.post = () => json({error: {message: "server failed"}}, statuses.shift());
  const ids = () => posts(window, "/api/messages/send").map((request) => request.body.operation_id);
  await send($, "Please review");
  assert.equal($("#send-body").value, "Please review");
  assert.equal($("#new-message-draft").hidden, false);
  assert.equal($("#notice").hidden, false);
  assert.ok($("#notice").classList.contains("error"));
  await send($);
  assert.equal(ids()[1], ids()[0]);
  await send($, "Please review today");
  assert.notEqual(ids()[2], ids()[0]);
  await send($);
  assert.equal(ids()[3], ids()[2]);
  assert.equal($("#send-body").value, "");
  assert.equal($("#new-message-draft").hidden, true);
  assert.deepEqual(posts(window, "/api/messages/send")[3].body, {recipients: ["e1"], subject: null, body: "Please review today", operation_id: ids()[2]});
  server.post = () => json({ok: true});
  $("#send-recipients").value = "e1";
  await send($, "Please review today");
  assert.notEqual(ids()[4], ids()[2]);
});

test("a network failure is also an unknown outcome that retries under the same operation id", async (t) => {
  const {window, server, $} = await boot(t);
  let offline = true;
  server.post = () => { if (offline) throw new TypeError("connection reset"); return json({ok: true}); };
  await send($, "Hello");
  assert.equal($("#new-message-draft").hidden, false);
  offline = false;
  await send($);
  const [first, second] = posts(window, "/api/messages/send");
  assert.equal(second.body.operation_id, first.body.operation_id);
});

test("a refused send is final, so correcting and resubmitting is a new operation", async (t) => {
  const {window, server, $} = await boot(t);
  server.post = () => json({error: {message: "Recipient retired"}}, 409);
  await send($, "Hello");
  assert.equal($("#new-message-draft").hidden, true);
  assert.equal($("#send-body").value, "Hello");
  await send($);
  const [first, second] = posts(window, "/api/messages/send");
  assert.notEqual(second.body.operation_id, first.body.operation_id);
});

test("starting a new draft abandons the uncertain send, so the same text is a new operation", async (t) => {
  const {window, server, $} = await boot(t);
  server.post = () => json({}, 502);
  await send($, "Hello");
  $("#cancel-reply").click();
  assert.equal($("#send-body").value, "Hello");
  $("#new-message-draft").click();
  assert.equal($("#send-body").value, "");
  assert.equal($("#new-message-draft").hidden, true);
  await send($, "Hello");
  const [first, second] = posts(window, "/api/messages/send");
  assert.notEqual(second.body.operation_id, first.body.operation_id);
});

test("operation keys are scoped to the firm: a different firm identity resets the composer", async (t) => {
  const {window, server, $} = await boot(t);
  server.post = () => json({}, 503);
  await send($, "Hello");
  assert.equal($("#send-body").value, "Hello");
  assert.equal($("#new-message-draft").hidden, false);
  server.scope = "scope-2";
  await window.clock.advance(3000);
  assert.equal($("#send-body").value, "");
  assert.equal($("#new-message-draft").hidden, true);
  server.post = () => json({ok: true});
  await send($, "Hello");
  const [first, second] = posts(window, "/api/messages/send");
  assert.notEqual(second.body.operation_id, first.body.operation_id);
});

test("replying from the Inbox puts the composer in the message and sends a reply that marks it done", async (t) => {
  const {window, server, app, $} = await boot(t, {hash: "#inbox", setup: (server) => { server.inbox = [message("m1")]; }});
  const card = () => $("#messages [data-message-id=m1]");
  card().querySelector(".reply-button").click();
  await settle();
  assert.equal(app.state().replyTarget, "m1");
  assert.equal($("#send-form").parentElement, card());
  assert.ok($("#send-form").classList.contains("reply-mode"));
  assert.equal($("#send-recipients").disabled, true);
  assert.equal($("#reply-actions").hidden, false);
  assert.deepEqual($("#reply-action-options").querySelectorAll("input:checked").map((input) => input.value), ["e2"]);
  assert.equal(window.document.activeElement, $("#send-body"));
  server.inbox = [];
  await send($, "On it");
  assert.deepEqual(posts(window, "/api/messages/reply").map((request) => [request.body.message_id, request.body.body, request.body.action_recipients]), [["m1", "On it", ["e2"]]]);
  assert.equal(app.state().replyTarget, null);
  assert.equal($("#send-form").parentElement, $("#inbox-composer"));
  assert.ok(!$("#send-form").classList.contains("reply-mode"));
});

test("New message brings the owner to the Inbox's one composer, leaving a reply first", async (t) => {
  const {window, app, $} = await boot(t, {hash: "#inbox", setup: (server) => { server.inbox = [message("m1")]; }});
  $("#messages [data-message-id=m1] .reply-button").click();
  await settle();
  $("#new-message").click();
  assert.equal(app.state().replyTarget, null);
  assert.equal($("#send-form").parentElement, $("#inbox-composer"));
  assert.equal(window.document.querySelectorAll("form.message-composer").length, 1);
  assert.equal(window.document.activeElement, $("#send-recipients"));
  assert.ok($("#send-form").scrolledIntoView > 0);
});

test("after a send the last recipient stays selected for the next message", async (t) => {
  const {$} = await boot(t);
  $("#send-recipients").value = "e2";
  await send($, "Hello");
  assert.equal($("#send-status").textContent, "Sent.");
  assert.equal($("#send-recipients").value, "e2");
});

test("replying to the owner's own message joins its conversation without claiming to mark it done", async (t) => {
  const sent = message("s1", {author: {employee_id: "owner"}, recipients: [{employee_id: "e2"}], owner_delivery: undefined});
  const {$} = await boot(t, {hash: "#inbox", setup: (server) => { server.inbox = [sent]; }});
  $("#inbox-views [data-view=all]").click();
  await settle();
  $("#messages [data-message-id=s1] .reply-button").click();
  await settle();
  assert.equal($("#ask-title").textContent, "Reply in this conversation");
  assert.equal($("#send-status").textContent, "");
  await send($, "One more thing");
  assert.equal($("#send-status").textContent, "Sent.");
});

test("cancelling a reply returns to a blank new message", async (t) => {
  const {app, $} = await boot(t, {hash: "#inbox", setup: (server) => { server.inbox = [message("m1")]; }});
  $("#messages [data-message-id=m1] .reply-button").click();
  await settle();
  $("#send-body").value = "not now";
  $("#cancel-reply").click();
  assert.equal(app.state().replyTarget, null);
  assert.equal($("#send-body").value, "");
  assert.equal($("#reply-actions").hidden, true);
  assert.equal($("#cancel-reply").hidden, true);
});

test("an Inbox link to a message outside the loaded window says so; a known decision link does not", async (t) => {
  const missing = await boot(t, {hash: "#inbox?message=zzz", setup: (server) => { server.inbox = [message("m1")]; }});
  assert.equal(missing.$("#notice").hidden, false);
  assert.equal(missing.$("#notice").classList.contains("error"), false);
  missing.app.stop();
  const decision = {request_id: "q1", employee_id: "e2", address: "founder/analyst", kind: "network_host", resource: "a.test", status: "granted", decided_at: 1};
  const known = await boot(t, {hash: "#system?decision=q1", setup: (server) => { server.requests = {pending: [], recent: [decision]}; }});
  assert.equal(known.$("#notice").hidden, true);
  assert.equal(known.$("#history").open, true);
});

test("a page source that fails is reported without dropping the connection", async (t) => {
  const {server, window, app, $} = await boot(t);
  server.failing.add("/api/requests");
  // Overview keeps its other panels and marks the failed source's age instead.
  await window.clock.advance(3000);
  assert.equal(app.state().connected, true);
  assert.equal($("#notice").hidden, true);
  assert.equal($("#decisions-age").hidden, false);
  // System needs the source for its decision history, so it reports the failure.
  await go(window, "#system");
  assert.equal($("#banner").hidden, true);
  assert.equal($("#notice").hidden, false);
  assert.ok($("#notice").classList.contains("error"));
});

test("a notice is cleared by leaving its page, and a failed refresh's notice by the next good one", async (t) => {
  const {window, server, $} = await boot(t, {hash: "#system"});
  server.failing.add("/api/requests");
  await window.clock.advance(3000);
  assert.equal($("#notice").hidden, false);
  server.failing.delete("/api/requests");
  await window.clock.advance(3000);
  assert.equal($("#notice").hidden, true);
  // An action's own notice outlives an ordinary poll on the same page.
  $("#stop-firm").click();
  $("#confirm-control").click();
  await settle();
  assert.equal($("#notice").hidden, false);
  await window.clock.advance(3000);
  assert.equal($("#notice").hidden, false);
  await go(window, "#team");
  assert.equal($("#notice").hidden, true);
});

test("a sent message's status clears on leaving the page; a reply in progress keeps its own", async (t) => {
  const {window, $} = await boot(t, {setup: (server) => { server.inbox = [message("m1")]; }});
  await send($, "Hello");
  assert.equal($("#send-status").textContent, "Sent.");
  await go(window, "#team");
  assert.equal($("#send-status").textContent, "");
  await go(window, "#inbox");
  $("#messages [data-message-id=m1] .reply-button").click();
  await settle();
  const replying = $("#send-status").textContent;
  await go(window, "#team");
  assert.equal($("#send-status").textContent, replying);
});

test("live regions carry no ticking age, so they announce only real changes", async (t) => {
  const {window, server, $} = await boot(t);
  assert.equal($("#freshness").hasAttribute("role"), false);
  server.snapshotError = new TypeError("Failed to fetch");
  await window.clock.advance(3000);
  const banner = $("#banner").textContent;
  assert.match(banner, /^Can't reach the firm/);
  await window.clock.advance(5000);
  assert.equal($("#banner").textContent, banner);
});

test("the Firm menu closes on a click outside it and on Escape, which returns focus to it", async (t) => {
  const {window, $} = await boot(t);
  $("#firm-menu").open = true;
  $("#firm-menu .firm-menu-items").click();
  assert.equal($("#firm-menu").open, true);
  $("#main").click();
  assert.equal($("#firm-menu").open, false);
  $("#firm-menu").open = true;
  $("#stop-firm").focus();
  $("#stop-firm").dispatchEvent(new FakeEvent("keydown", {key: "Escape", bubbles: true}));
  assert.equal($("#firm-menu").open, false);
  assert.equal(window.document.activeElement, $("#firm-menu summary"));
});

test("firm controls ask for confirmation only when the firm's state allows them", async (t) => {
  const {window, $} = await boot(t);
  $("#resume-firm").click();
  assert.equal($("#control-dialog").open, false);
  assert.equal($("#resume-firm").disabled, true);
  $("#firm-menu").open = true;
  $("#stop-firm").click();
  assert.equal($("#control-dialog").open, true);
  assert.equal($("#firm-menu").open, false);
  assert.equal($("#confirm-control").dataset.control, "stop");
  $("#confirm-control").click();
  await settle();
  assert.deepEqual(posts(window, "/api/control/stop").map((request) => request.body.action), ["stop"]);
  assert.equal($("#control-dialog").open, false);
  assert.equal(window.document.activeElement, $("#firm-menu summary"));
  $("#force-stop-firm").click();
  $("#confirm-control").click();
  await settle();
  const [force] = posts(window, "/api/control/force-stop");
  assert.equal(force.body.confirmed, true);
});

test("lifecycle operations are keyed to the host process, so a new host epoch is a new operation", async (t) => {
  const {window, server, $} = await boot(t);
  server.post = () => json({}, 503);
  const stop = async () => { $("#stop-firm").click(); $("#confirm-control").click(); await settle(); };
  await stop();
  await stop();
  server.epoch = "h2";
  await window.clock.advance(3000);
  await stop();
  const ids = posts(window, "/api/control/stop").map((request) => request.body.operation_id);
  assert.equal(ids[1], ids[0]);
  assert.notEqual(ids[2], ids[0]);
});

test("suggesting an instruction for the founder pre-fills a message to them", async (t) => {
  const {$} = await boot(t);
  assert.equal($("#instruct-founder").hidden, false);
  $("#send-recipients").value = "e2";
  $("#instruct-founder").click();
  assert.equal($("#send-recipients").value, "e1");
  assert.equal($("#send-body").value, founderTemplate);
  assert.equal($("#send-subject").value, "Continue from your saved notes");
});

test("source ages tick every second and go stale when the snapshot stops updating", async (t) => {
  const {window, server, $} = await boot(t);
  const fresh = $("#freshness").textContent;
  server.snapshotGate = new Promise(() => {});
  await window.clock.advance(15_000);
  assert.notEqual($("#freshness").textContent, fresh);
  assert.match($("#sampled-at").textContent, /^Stale/);
  assert.equal($("#status-age").hidden, false);
});

test("selectRecipient rejects retired snapshot roles lacking activity and preserves pre-snapshot fallback", async (t) => {
  const {window, server, $} = await boot(t, {
    setup: (srv) => {
      srv.extra = {
        readiness: {sampled_at: 0, rows: [rows[1]]},
        roles: [{...roles[0], employment: "retired"}, roles[1]],
      };
    },
  });
  $("#instruct-founder").click();
  assert.equal($("#send-recipients").value, "e2");

  server.extra = {
    readiness: {sampled_at: 0, rows},
    roles: [{...roles[0], employment: "active"}, roles[1]],
  };
  await window.clock.advance(3000);
  $("#instruct-founder").click();
  assert.equal($("#send-recipients").value, "e1");
});

test("a selected recipient the next snapshot no longer lists is dropped, not re-added by id", async (t) => {
  const {window, server, $} = await boot(t);
  $("#send-recipients").value = "e2";
  server.extra = {readiness: {sampled_at: 0, rows: [rows[0]]}, roles: [roles[0]]};
  await window.clock.advance(3000);
  assert.deepEqual([...$("#send-recipients").options].map((option) => option.value), ["e1"]);
  assert.equal($("#send-recipients").value, "e1");
});

test("reply UI reports retired-recipient failures accurately without claiming marked done", async (t) => {
  const {server, $} = await boot(t, {
    hash: "#inbox",
    setup: (srv) => { srv.inbox = [message("m1")]; },
  });
  $("#messages [data-message-id=m1] .reply-button").click();
  await settle();
  server.post = () => json({ok: true, queued: [], failed: [{employee_id: "e2", reason: "retired"}]});
  await send($, "Still here?");
  assert.equal($("#send-status").textContent, "Not delivered: recipient retired.");
  assert.equal($("#notice").hidden, false);
  assert.ok($("#notice").classList.contains("error"));
  assert.ok(!$("#send-status").textContent.includes("marked done"));

  $("#messages [data-message-id=m1] .reply-button").click();
  await settle();
  server.post = () => json({
    ok: true,
    queued: [{employee_id: "e3"}],
    failed: [{employee_id: "e2", reason: "retired"}],
  });
  await send($, "Forwarding");
  assert.equal($("#send-status").textContent, "Sent; unavailable recipients were skipped.");
  assert.equal($("#notice").hidden, false);
  assert.ok(!$("#notice").classList.contains("error"));
});
