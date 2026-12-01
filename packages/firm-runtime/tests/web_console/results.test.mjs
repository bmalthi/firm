import assert from "node:assert/strict";
import test from "node:test";
import {fakeApi, fakeWindow, panelContext, settle} from "../web_console_fake_dom.mjs";
import {createResults, resultCard} from "../../src/firm_runtime/web_console/results.js";
import {resultHref} from "../../src/firm_runtime/web_console/format.js";

const delivery = (extra = {}) => ({message_id: "m1", conversation_id: "c1", path: "shared", name: "report.md", created_at: 1,
  subject: "Report", author: {employee_id: "e1", identity: "Founder", address: "founder"}, owner_delivery: {disposition: "pending"}, ...extra});

function results(t, answers = {}, {status = 200} = {}) {
  const window = fakeWindow(t);
  window.route("/api/files/preview", () => new Response(null, {status}));
  const api = fakeApi({"/api/results": {results: [delivery()], truncated: false}, ...answers});
  const context = panelContext(window, {api});
  return {window, $: context.$, api, context, panel: createResults(context)};
}
const live = () => new AbortController().signal;
const open = (window, file) => window.history.replaceState(null, "", resultHref(file));
const previews = (window) => window.requests.filter((request) => request.path === "/api/files/preview");

test("a result card links to its reader, remembers the result when followed and offers a download", (t) => {
  const window = fakeWindow(t);
  const context = panelContext(window);
  const result = delivery({path: "shared/a b", name: "r&d.md"});
  const card = resultCard(result, context);
  const [read, download] = card.querySelectorAll("a");
  assert.equal(read.href, resultHref(result));
  read.click();
  assert.deepEqual(context.remembered, [result]);
  const params = new URLSearchParams(download.href.split("?")[1]);
  assert.deepEqual([download.href.split("?")[0], params.get("path"), params.get("name")], ["/api/files/read", "shared/a b", "r&d.md"]);
  assert.equal(download.getAttribute("download"), "r&d.md");
});

test("deliveries keep their cards across polls, including a file delivered twice in one message", async (t) => {
  const {$, panel, api} = results(t, {"/api/results": {results: [delivery(), delivery(), delivery({message_id: "m2"})], truncated: false}});
  await panel.refresh(live());
  const cards = $("#result-list").querySelectorAll(".result-card");
  assert.equal(cards.length, 3);
  assert.equal(new Set(cards).size, 3);
  await panel.refresh(live());
  assert.ok($("#result-list").querySelectorAll(".result-card").every((card, index) => card === cards[index]));
  assert.equal($("#results-limit").textContent, "");
  api.answers["/api/results"] = {results: [], truncated: true};
  await panel.refresh(live());
  assert.equal($("#result-list").querySelectorAll(".result-card").length, 0);
  assert.equal($("#result-list").querySelectorAll(".empty-state").length, 1);
  assert.notEqual($("#results-limit").textContent, "");
});

test("an aborted refresh changes nothing", async (t) => {
  const {$, panel} = results(t);
  const controller = new AbortController();
  controller.abort();
  await panel.refresh(controller.signal);
  assert.equal($("#result-list").children.length, 0);
});

test("the reader previews a fitting file in an isolated frame after the server confirms it", async (t) => {
  const {window, $, panel, context} = results(t);
  open(window, delivery());
  await panel.refresh(live());
  assert.equal($("#result-reader").hidden, false);
  assert.equal($("#reader-title").textContent, "report.md");
  assert.deepEqual(previews(window).map((request) => request.method), ["HEAD"]);
  await settle();
  const frame = $("#reader-frame");
  assert.equal(frame.hidden, false);
  assert.equal(frame.getAttribute("sandbox"), "");
  assert.equal(frame.src.split("?")[0], "/api/files/preview");
  assert.equal($("#reader-unavailable").hidden, true);
  $("#reader-follow-up").querySelector("button").click();
  await settle();
  assert.deepEqual(context.replies.map(([message, file]) => [message.message_id, file]), [["m1", {path: "shared", name: "report.md"}]]);
});

test("HTML previews may run scripts but nothing else in their frame", async (t) => {
  const file = delivery({name: "page.html"});
  const {window, $, panel} = results(t, {"/api/results": {results: [file], truncated: false}});
  open(window, file);
  await panel.refresh(live());
  assert.equal($("#reader-frame").getAttribute("sandbox"), "allow-scripts");
});

test("a preview the server refuses explains itself by status instead of loading the error", async (t) => {
  const explanations = new Map();
  for (const status of [413, 404, 415, 500]) {
    await t.test(`status ${status}`, async (t) => {
      const {window, $, panel} = results(t, {}, {status});
      open(window, delivery());
      await panel.refresh(live());
      await settle();
      assert.equal($("#reader-frame").hidden, true);
      assert.equal($("#reader-frame").hasAttribute("src"), false);
      assert.equal($("#reader-unavailable").hidden, false);
      explanations.set(status, $("#reader-unavailable").textContent);
    });
  }
  assert.equal(new Set(explanations.values()).size, 4);
});

test("a file type without a preview is never requested and offers the download", async (t) => {
  const file = delivery({name: "data.pdf"});
  const {window, $, panel} = results(t, {"/api/results": {results: [file], truncated: false}});
  open(window, file);
  await panel.refresh(live());
  assert.equal(previews(window).length, 0);
  assert.equal($("#reader-frame").src, "about:blank");
  assert.equal($("#reader-unavailable").hidden, false);
  assert.ok($("#reader-actions").querySelector("a[download]"));
});

test("only a delivered, role-authored file can be followed up from the reader", async (t) => {
  const file = delivery({author: {employee_id: "runtime"}});
  const {window, $, panel} = results(t, {"/api/results": {results: [file], truncated: false}});
  open(window, file);
  await panel.refresh(live());
  assert.equal($("#reader-follow-up").querySelectorAll("button").length, 0);
  assert.equal($("#reader-follow-up").children.length, 1);
});

test("polling unchanged delivery metadata keeps the reader's disclosures and frame", async (t) => {
  const {window, $, panel, api} = results(t);
  open(window, delivery());
  await panel.refresh(live());
  await settle();
  const details = $("#reader-about").querySelector(".info");
  const frame = $("#reader-frame");
  details.querySelector("button").click();
  await panel.refresh(live());
  assert.equal($("#reader-about").querySelector(".info"), details);
  assert.equal(details.hasAttribute("data-open"), true);
  assert.equal($("#reader-frame"), frame);
  assert.equal(previews(window).length, 1);
  api.answers["/api/results"] = {results: [delivery({subject: "Report v2", message_id: "m2"}), delivery()], truncated: false};
  await panel.refresh(live());
  assert.notEqual($("#reader-about").querySelector(".info"), details);
  assert.equal($("#reader-frame"), frame);
});

test("leaving the reader replaces its frame so no stale document stays loaded", async (t) => {
  const {window, $, panel} = results(t);
  open(window, delivery());
  await panel.refresh(live());
  await settle();
  const frame = $("#reader-frame");
  window.history.replaceState(null, "", "#results");
  await panel.refresh(live());
  assert.equal($("#result-reader").hidden, true);
  assert.notEqual($("#reader-frame"), frame);
  assert.equal($("#reader-frame").hasAttribute("src"), false);
  open(window, delivery());
  await panel.refresh(live());
  const reopened = $("#reader-frame");
  panel.close();
  assert.notEqual($("#reader-frame"), reopened);
});

test("the selection is read from the hash, including the delivering message", (t) => {
  const {window, panel} = results(t);
  open(window, delivery({path: "shared/x", name: "a?b.md", message_id: "m9"}));
  assert.deepEqual(panel.selection(), {message_id: "m9", path: "shared/x", name: "a?b.md"});
  window.history.replaceState(null, "", "#results");
  assert.deepEqual(panel.selection(), {message_id: null, path: null, name: null});
});

const roots = {available: true, roots: [{path: "shared", label: "Shared"}, {path: "org/founder", label: "Founder"}]};
const listing = (path) => ({
  shared: {entries: [{name: "reports", type: "directory"}, {name: "a.md", type: "file", size: 10}, {name: "big.md", type: "file", size: 3 * 1024 * 1024}, {name: "b.pdf", type: "file", size: 5}], truncated: false},
  "shared/reports": {entries: [], truncated: false},
}[path]);

test("folders browse from the chosen root, with breadcrumbs and previews only for fitting files", async (t) => {
  const {$, panel, api} = results(t, {"/api/files/roots": roots, "/api/files/list": (params) => listing(params.get("path"))});
  await panel.open();
  assert.equal(api.called("/api/files/roots").length, 1);
  assert.equal($("#file-root").options.length, 2);
  const rows = $("#file-list").querySelectorAll(".file-entry");
  const entry = (name) => rows.find((row) => row.querySelector(".file-name").textContent === name);
  const actions = (name) => entry(name).querySelectorAll(".file-actions > *").map((node) => node.textContent);
  assert.deepEqual(actions("a.md"), ["Read", "Download"]);
  assert.deepEqual(actions("big.md"), ["Download"]);
  assert.deepEqual(actions("b.pdf"), ["Download"]);
  assert.equal(entry("b.pdf").querySelectorAll("a[download]").length, 1);
  entry("reports").querySelector("button").click();
  await settle();
  assert.equal(new URLSearchParams(api.calls.at(-1).split("?")[1]).get("path"), "shared/reports");
  const crumbs = $("#file-breadcrumbs");
  assert.equal(crumbs.querySelector("[aria-current=location]").textContent, "reports");
  assert.equal($("#file-list").querySelectorAll(".parent-folder").length, 1);
  assert.equal($("#file-list").querySelectorAll(".muted").length, 1);
});

test("a listed size rules out an oversized preview without asking the server", async (t) => {
  const file = delivery({name: "big.md"});
  const {window, $, panel} = results(t, {
    "/api/files/roots": roots, "/api/files/list": (params) => listing(params.get("path")),
    "/api/results": {results: [file], truncated: false},
  });
  await panel.open();
  open(window, file);
  await panel.refresh(live());
  await settle();
  assert.equal(previews(window).length, 0);
  assert.equal($("#reader-unavailable").hidden, false);
});

test("unavailable file roots disable browsing and clear the old listing", async (t) => {
  const {$, panel, api} = results(t, {"/api/files/roots": roots, "/api/files/list": (params) => listing(params.get("path"))});
  await panel.open();
  assert.ok($("#file-list").children.length > 0);
  api.answers["/api/files/roots"] = {available: false, roots: roots.roots, reason: "Linux VM is stopped."};
  assert.equal($("#refresh-files").textContent, "Refresh");
  $("#refresh-files").click();
  await settle();
  assert.equal($("#file-root").disabled, true);
  assert.equal($("#file-status").textContent, "Linux VM is stopped.");
  assert.equal($("#file-list").children.length, 0);
});

test("a folder file opens in the same isolated reader as a delivered file, with no delivering message", async (t) => {
  const {window, $, panel, context} = results(t, {"/api/files/roots": roots, "/api/files/list": (params) => listing(params.get("path")), "/api/results": {results: [], truncated: false}});
  await panel.open();
  const read = $("#file-list").querySelectorAll("a").find((node) => node.textContent === "Read");
  assert.equal(read.href, resultHref({path: "shared", name: "a.md"}));
  read.click();
  assert.deepEqual(context.remembered, [{path: "shared", name: "a.md"}]);
  open(window, {path: "shared", name: "a.md"});
  await panel.refresh(live());
  await settle();
  assert.equal($("#reader-title").textContent, "a.md");
  assert.equal($("#reader-frame").getAttribute("sandbox"), "");
  assert.equal($("#reader-frame").src.split("?")[0], "/api/files/preview");
  assert.equal($("#reader-follow-up").querySelectorAll("button").length, 0);
  assert.equal(window.document.querySelectorAll("dialog").length, 1);
});
