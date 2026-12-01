import assert from "node:assert/strict";
import test from "node:test";
import {FakeEvent, fakeWindow, settle} from "../web_console_fake_dom.mjs";
import {createDom, exactTime, writeText} from "../../src/firm_runtime/web_console/dom.js";

function dom(t) {
  const window = fakeWindow(t);
  const errors = [];
  return {window, errors, ...createDom(window.document, {onError: (error) => errors.push(error.message)})};
}

test("a button is busy and disabled while its action runs, and reports a failure", async (t) => {
  const {button, errors} = dom(t);
  let release;
  const node = button("Go", () => new Promise((resolve, reject) => { release = reject; }));
  node.click();
  assert.equal(node.disabled, true);
  assert.equal(node.dataset.busy, "true");
  release(new Error("refused"));
  await settle();
  assert.equal(node.disabled, false);
  assert.equal(node.dataset.busy, undefined);
  assert.deepEqual(errors, ["refused"]);
});

test("writeText leaves unchanged text alone, so a live region is not re-announced", (t) => {
  const {element} = dom(t);
  const node = element("p", "", "Same");
  const [text] = node.childNodes;
  writeText(node, "Same");
  assert.equal(node.childNodes[0], text);
  writeText(node, "Changed");
  assert.equal(node.textContent, "Changed");
});

test("a stamp is a time element with its exact date and time on hover", (t) => {
  const {stamp} = dom(t);
  const at = Date.UTC(2026, 10, 19, 11, 59) / 1000;
  const clock = stamp(at);
  assert.equal(clock.localName, "time");
  assert.equal(clock.getAttribute("datetime"), new Date(at * 1000).toISOString());
  assert.equal(clock.title, new Date(at * 1000).toLocaleString());
  assert.equal(clock.dataset.timestamp, String(at));
  assert.match(stamp(at, "age").textContent, /ago$/);
  assert.equal(stamp(at, "age").dataset.observedAt, String(at));
  assert.equal(stamp(null).hasAttribute("datetime"), false);
});

test("exactTime titles a sentence with its one time, and clears the title when the time goes", (t) => {
  const {element} = dom(t);
  const line = exactTime(element("span", "", "Retrying at 12:00"), 600);
  assert.equal(line.title, new Date(600000).toLocaleString());
  exactTime(line, null);
  assert.equal(line.hasAttribute("title"), false);
});

test("a role title shows its name over its path, or its path once when they are the same", (t) => {
  const {roleTitle} = dom(t);
  const named = roleTitle({identity: "Maya Chen", address: "founder/analyst"});
  assert.deepEqual(named.children.map((node) => [node.className, node.textContent]), [["role-identity", "Maya Chen"], ["role-path", "founder/analyst"]]);
  const same = roleTitle({identity: "founder", address: "founder"}, {stacked: true});
  assert.deepEqual(same.children.map((node) => node.textContent), ["founder"]);
  assert.ok(same.classList.contains("stacked"));
});

test("an info reveal opens on hover and focus, pins on click, and closes on Escape", (t) => {
  const {window, info} = dom(t);
  const node = info("Message: m1", "Message details");
  window.document.body.append(node);
  const control = node.querySelector("button");
  const panel = node.querySelector(".info-content");
  assert.equal(control.getAttribute("aria-label"), "Message details");
  // A word joiner keeps the reveal on the line of the word before it.
  assert.equal(node.childNodes[0].textContent, "\u2060");
  assert.equal(control.getAttribute("aria-controls"), panel.id);
  assert.equal(control.getAttribute("aria-expanded"), "false");
  node.dispatchEvent(new FakeEvent("mouseenter"));
  assert.equal(control.getAttribute("aria-expanded"), "true");
  node.dispatchEvent(new FakeEvent("mouseleave"));
  assert.equal(node.hasAttribute("data-open"), false);
  control.dispatchEvent(new FakeEvent("focus"));
  assert.equal(node.hasAttribute("data-open"), true);
  control.click();
  control.dispatchEvent(new FakeEvent("blur"));
  node.dispatchEvent(new FakeEvent("mouseleave"));
  assert.equal(node.hasAttribute("data-open"), true);
  control.dispatchEvent(new FakeEvent("keydown", {key: "Escape", bubbles: true}));
  assert.equal(node.hasAttribute("data-open"), false);
  assert.equal(node.hasAttribute("data-pinned"), false);
  assert.notEqual(info("other").querySelector(".info-content").id, panel.id);
  // After a click into the pinned text, Escape from there still closes it.
  control.click();
  assert.equal(panel.tabIndex, -1);
  panel.focus();
  panel.dispatchEvent(new FakeEvent("keydown", {key: "Escape", bubbles: true}));
  assert.equal(node.hasAttribute("data-pinned"), false);
  assert.equal(window.document.activeElement, control);
});
