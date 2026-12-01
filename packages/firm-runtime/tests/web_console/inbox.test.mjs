import assert from "node:assert/strict";
import test from "node:test";
import {fakeApi, fakeWindow, panelContext, settle} from "../web_console_fake_dom.mjs";
import {createInbox} from "../../src/firm_runtime/web_console/inbox.js";

const message = (id, at, extra = {}) => ({message_id: id, conversation_id: id, sequence: at, created_at: at, subject: `Subject ${id}`, body: "Body",
  author: {employee_id: "e1", address: "founder"}, recipients: [{employee_id: "owner"}], owner_delivery: {disposition: "pending"}, ...extra});
const notice = (id, at, incident) => message(id, at, {author: {employee_id: "runtime"}, regarding: {kind: "incident", id: incident, status: "open"}});
const page = (messages, next_cursor = null) => ({messages, next_cursor});

function inbox(t, answers = {}, overrides = {}) {
  const window = fakeWindow(t);
  const api = fakeApi({"/api/inbox": page([]), "/api/messages": page([]), "/api/requests": {pending: [], recent: []}, "/api/incidents": {open: [], recent: []}, ...answers});
  const context = panelContext(window, {api, ...overrides});
  return {window, $: context.$, api, context, panel: createInbox(context)};
}
const live = () => new AbortController().signal;
const snapshot = {readiness: {rows: [{employee_id: "e1", identity: "Founder", address: "founder"}]}};
const card = ($, id) => $(`#messages [data-message-id=${id}]`);

test("conversations run newest first, each reading oldest first, with the incident's current status", async (t) => {
  const {$, panel} = inbox(t, {
    "/api/inbox": page([message("m1", 1, {conversation_id: "c1"}), message("m2", 4, {conversation_id: "c1"}), notice("n1", 2, "i1"), notice("n2", 3, "i1")]),
    "/api/incidents": {open: [{incident_id: "i1", scope: "account", dependency: "main", kind: "auth"}], recent: []},
  });
  await panel.refresh(live(), snapshot);
  const groups = $("#messages").querySelectorAll(".conversation-card");
  assert.equal(groups.length, 2);
  const ids = (group) => group.querySelectorAll(".message-card").map((node) => node.dataset.messageId);
  assert.deepEqual(groups.map(ids), [["m1", "m2"], ["n1", "n2"]]);
  assert.equal(groups[0].querySelector(".incident-status").hidden, true);
  assert.ok(groups[1].classList.contains("incident-group"));
  assert.equal(groups[1].querySelector(".incident-status").hidden, false);
  assert.equal(card($, "m1").querySelector("strong .role-identity").textContent, "Founder");
  assert.equal(card($, "m1").querySelector("strong .role-path").textContent, "founder");
});

test("a conversation states its title once; a message repeats it only when its own differs", async (t) => {
  const {$, panel} = inbox(t, {"/api/inbox": page([
    message("m1", 1, {conversation_id: "c1", subject: "Plan"}), message("m2", 2, {conversation_id: "c1", subject: "Plan"}),
    message("m3", 3, {conversation_id: "c1", subject: "Revised plan"}),
  ])});
  await panel.refresh(live(), snapshot);
  assert.equal($("#messages .conversation-heading h2").textContent, "Revised plan");
  const heading = (id) => card($, id).querySelector("h3");
  assert.deepEqual(["m1", "m2", "m3"].map((id) => heading(id).hidden), [false, false, true]);
});

test("a subjectless message is not headed by the first line its body already shows", async (t) => {
  const {$, panel} = inbox(t, {"/api/inbox": page([
    message("n1", 1, {conversation_id: "c1", subject: null, body: "Access granted: a\n\nDetails."}),
    message("n2", 2, {conversation_id: "c1", subject: null, body: "Access declined: b\n\nReason."}),
  ])});
  await panel.refresh(live(), snapshot);
  assert.deepEqual(["n1", "n2"].map((id) => card($, id).querySelector("h3").hidden), [true, true]);
});

test("each message's identifiers sit behind a reveal on its header line; a spent notice has no actions row", async (t) => {
  const {$, panel} = inbox(t, {"/api/inbox": page([message("m1", 1), notice("n1", 2, "i1"), {...notice("n2", 3, "i1"), owner_delivery: {disposition: "dismissed"}}])});
  await panel.refresh(live(), snapshot);
  assert.match(card($, "m1").querySelector(".message-header .info .info-content").textContent, /Message: m1/);
  // The time and its reveal are one unit beside the wrapping author and recipients.
  const when = card($, "m1").querySelector(".message-header > .message-when");
  assert.deepEqual(when.children.map((node) => node.localName), ["time", "span"]);
  assert.ok(card($, "m1").querySelector(".message-header > .message-who strong"));
  assert.equal(card($, "n1").querySelector(".owner-controls").hidden, false);
  assert.equal(card($, "n2").querySelector(".owner-controls").hidden, true);
});

test("role mail can be replied to; runtime notices cannot; only new mail can be marked done", async (t) => {
  const {$, panel, context} = inbox(t, {"/api/inbox": page([
    message("m1", 1), message("m2", 2, {owner_delivery: {disposition: "dismissed"}}), notice("n1", 3, "i1"),
  ])});
  await panel.refresh(live(), snapshot);
  const buttons = (id) => card($, id).querySelectorAll(".owner-controls > button").filter((node) => !node.hidden).map((node) => node.textContent);
  assert.deepEqual(buttons("m1"), ["Reply", "Mark done"]);
  assert.deepEqual(buttons("m2"), ["Reply"]);
  assert.deepEqual(buttons("n1"), ["Mark done"]);
  card($, "m1").querySelector(".reply-button").click();
  card($, "m1").querySelectorAll(".owner-controls button")[1].click();
  await settle();
  assert.equal(context.replies[0][0].message_id, "m1");
  assert.deepEqual(context.posts, [{path: "/api/messages/dismiss", body: {message_ids: ["m1"]}, key: "firm-dismiss:m1"}]);
  assert.deepEqual(context.refreshes, [true]);
});

test("a reply uses the message as last polled, not as first rendered", async (t) => {
  const {$, panel, api, context} = inbox(t, {"/api/inbox": page([message("m1", 1)])});
  await panel.refresh(live(), snapshot);
  const node = card($, "m1");
  api.answers["/api/inbox"] = page([message("m1", 1, {reply_audience: [{employee_id: "e2"}]})]);
  await panel.refresh(live(), snapshot);
  assert.equal(card($, "m1"), node);
  node.querySelector(".reply-button").click();
  assert.deepEqual(context.replies[0][0].reply_audience, [{employee_id: "e2"}]);
});

test("a request notice shows the request's current state only on request mail", async (t) => {
  const regarding = (status) => message("m1", 1, {regarding: {kind: "request", id: "q1", status}});
  const {$, panel, api} = inbox(t, {"/api/inbox": page([regarding("pending"), message("m2", 2)])});
  await panel.refresh(live(), snapshot);
  const status = () => card($, "m1").querySelector(".request-status");
  assert.equal(status().hidden, false);
  assert.equal(card($, "m2").querySelector(".request-status").hidden, true);
  const pending = status().textContent;
  api.answers["/api/inbox"] = page([regarding("granted"), message("m2", 2)]);
  await panel.refresh(live(), snapshot);
  assert.notEqual(status().textContent, pending);
});

test("choosing a view marks it pressed, restarts the window and asks for a forced refresh", async (t) => {
  const {$, panel, api, context} = inbox(t);
  const everything = $("#inbox-views").querySelector("[data-view=all]");
  everything.click();
  assert.deepEqual($("#inbox-views").querySelectorAll("button").map((node) => node.getAttribute("aria-pressed")), ["false", "true", "false"]);
  assert.deepEqual(context.refreshes, [true]);
  await panel.refresh(live(), snapshot);
  const params = new URLSearchParams(api.called("/api/inbox").at(-1).split("?")[1]);
  assert.deepEqual([params.get("view"), params.get("limit")], ["all", "50"]);
});

test("a page that arrives after the view changed is discarded", async (t) => {
  let release;
  const {$, panel, api} = inbox(t, {"/api/inbox": () => new Promise((resolve) => { release = resolve; })});
  const pending = panel.refresh(live(), snapshot);
  await settle();
  $("#inbox-views").querySelector("[data-view=done]").click();
  release(page([message("m1", 1)]));
  await pending;
  assert.equal(card($, "m1"), null);
  api.answers["/api/inbox"] = page([message("m2", 2)]);
  await panel.refresh(live(), snapshot);
  assert.ok(card($, "m2"));
});

test("long mail shows an excerpt that expands and collapses in place", async (t) => {
  const body = Array.from({length: 12}, (_, i) => `line ${i}`).join("\n");
  const {$, panel} = inbox(t, {"/api/inbox": page([message("m1", 1, {body})])});
  await panel.refresh(live(), snapshot);
  const text = card($, "m1").querySelector(".message-body");
  const toggle = card($, "m1").querySelector(".text-button");
  assert.notEqual(text.textContent, body);
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  toggle.click();
  await settle();
  assert.equal(text.textContent, body);
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  toggle.click();
  await settle();
  assert.notEqual(text.textContent, body);
  assert.equal(card($, "m1").querySelector(".text-button"), toggle);
});

test("older mail loads 50 more at a time up to 200, then the control goes away", async (t) => {
  const all = Array.from({length: 250}, (_, i) => message(`m${i}`, 250 - i));
  const {$, panel, api, context} = inbox(t, {"/api/inbox": (params) => {
    const start = Number(params.get("before") || 0);
    const end = start + Number(params.get("limit"));
    return page(all.slice(start, end), end < all.length ? String(end) : null);
  }});
  await panel.refresh(live(), snapshot);
  assert.equal($("#messages").querySelectorAll(".message-card").length, 50);
  assert.equal($("#inbox-more").hidden, false);
  for (let i = 0; i < 3; i++) {
    $("#inbox-more").click();
    await panel.refresh(live(), snapshot);
  }
  assert.equal(context.refreshes.length, 3);
  assert.equal($("#messages").querySelectorAll(".message-card").length, 200);
  assert.equal($("#inbox-more").hidden, true);
  assert.ok(api.called("/api/inbox").every((path) => Number(new URLSearchParams(path.split("?")[1]).get("limit")) <= 100));
});

test("including mail between roles adds that source to the window and its freshness", async (t) => {
  const between = message("r1", 5, {recipients: [{employee_id: "e2"}], owner_delivery: undefined});
  const {$, panel, api} = inbox(t, {"/api/inbox": page([message("m1", 1)]), "/api/messages": page([between])}, {sourceText: (path) => `stale:${path}`});
  await panel.refresh(live(), snapshot);
  assert.equal(api.called("/api/messages").length, 0);
  panel.freshness();
  const without = $("#inbox-age").textContent.split(" · ").length;
  $("#include-role-mail").click();
  await panel.refresh(live(), snapshot);
  assert.equal(api.called("/api/messages").length, 1);
  assert.ok(card($, "r1"));
  assert.equal(card($, "r1").querySelectorAll(".owner-controls > button").filter((node) => !node.hidden).length, 1);
  panel.freshness();
  assert.equal($("#inbox-age").textContent.split(" · ").length, without + 1);
});

test("a failed mail page fails the refresh; failed decisions or incidents do not", async (t) => {
  const failure = new Error("inbox down");
  const {$, panel, api} = inbox(t, {"/api/inbox": failure});
  await assert.rejects(panel.refresh(live(), snapshot), failure);
  api.answers["/api/inbox"] = page([message("m1", 1)]);
  api.answers["/api/requests"] = new Error("requests down");
  api.answers["/api/incidents"] = new Error("incidents down");
  await panel.refresh(live(), snapshot);
  assert.ok(card($, "m1"));
});

test("decisions join the conversation that asked for them, outside the New view", async (t) => {
  const asked = message("m1", 1, {regarding: {kind: "request", id: "q1", status: "granted"}});
  const decisions = {pending: [], recent: [{request_id: "q1", status: "granted", decided_at: 2}, {request_id: "q2", status: "denied", decided_at: 3}]};
  const {$, panel} = inbox(t, {"/api/inbox": page([asked]), "/api/requests": decisions});
  await panel.refresh(live(), snapshot);
  assert.equal($("#messages").querySelectorAll(".decision-row").length, 0);
  $("#inbox-views").querySelector("[data-view=all]").click();
  await panel.refresh(live(), snapshot);
  const rows = $("#messages").querySelectorAll(".decision-row");
  assert.equal(rows.length, 2);
  assert.ok(card($, "m1").closest(".conversation-card").contains(rows.find((row) => row.querySelector("a").href.endsWith("q1"))));
  assert.deepEqual(rows.map((row) => new URLSearchParams(row.querySelector("a").href.split("?")[1]).get("decision")).sort(), ["q1", "q2"]);
});

test("revealing a message focuses its card only when it is on the page", async (t) => {
  const {window, $, panel} = inbox(t, {"/api/inbox": page([message("m1", 1)])});
  await panel.refresh(live(), snapshot);
  assert.equal(panel.revealMessage("m1"), true);
  assert.equal(window.document.activeElement, card($, "m1"));
  assert.equal(card($, "m1").scrolledIntoView, 1);
  assert.equal(panel.revealMessage("missing"), false);
});

test("opening a message link switches to everything and the full 200-message window", async (t) => {
  const {$, panel, api} = inbox(t);
  panel.openMessage();
  assert.equal($("#inbox-views [data-view=all]").getAttribute("aria-pressed"), "true");
  await panel.refresh(live(), snapshot);
  assert.equal(new URLSearchParams(api.calls[0].split("?")[1]).get("view"), "all");
});

test("preparing a reply to an unlisted message shows it under Everything", async (t) => {
  const {$, panel} = inbox(t, {"/api/inbox": page([message("m1", 1)])});
  await panel.refresh(live(), snapshot);
  panel.prepareReply(message("old", 0));
  assert.ok(card($, "old"));
  assert.equal($("#inbox-views [data-view=all]").getAttribute("aria-pressed"), "true");
  const listed = card($, "m1");
  panel.prepareReply(message("m1", 1));
  assert.equal(card($, "m1"), listed);
});

test("the composer leaves a reply card that disappears, and keeps focus and selection when its card moves", async (t) => {
  const {window, $, panel, api} = inbox(t, {"/api/inbox": page([message("m1", 1, {conversation_id: "c1"}), message("m2", 2, {conversation_id: "c2"})])});
  await panel.refresh(live(), snapshot);
  card($, "m1").append($("#send-form"));
  const editor = $("#send-body");
  editor.value = "draft reply";
  editor.focus();
  editor.setSelectionRange(2, 5, "forward");
  // A newer message in c1 moves its group, and the composer with it, to the top.
  api.answers["/api/inbox"] = page([message("m1", 1, {conversation_id: "c1"}), message("m2", 2, {conversation_id: "c2"}), message("m3", 3, {conversation_id: "c1"})]);
  await panel.refresh(live(), snapshot);
  assert.equal($("#messages").firstElementChild, card($, "m1").closest(".conversation-card"));
  assert.equal(window.document.activeElement, editor);
  assert.deepEqual([editor.selectionStart, editor.selectionEnd, editor.selectionDirection], [2, 5, "forward"]);
  api.answers["/api/inbox"] = page([message("m2", 2, {conversation_id: "c2"})]);
  await panel.refresh(live(), snapshot);
  assert.equal($("#send-form").parentElement, $("#inbox-composer"));
});

test("an empty view says so, distinguishing a cleared New view from an empty archive", async (t) => {
  const {$, panel} = inbox(t);
  await panel.refresh(live(), snapshot);
  const empty = () => $("#messages").querySelectorAll(".empty-state");
  assert.equal(empty().length, 1);
  const cleared = empty()[0].textContent;
  $("#inbox-views").querySelector("[data-view=done]").click();
  await panel.refresh(live(), snapshot);
  assert.equal(empty().length, 1);
  assert.notEqual(empty()[0].textContent, cleared);
  assert.match($("#inbox-count").textContent, /\b0\b/);
});
