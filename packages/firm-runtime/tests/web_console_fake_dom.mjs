// A small, dependency-free stand-in for the browser APIs the owner console uses.
// It parses the real index.html so tests exercise the page's actual structure, and it
// replaces network, timers, location and history with recorded fakes.
import {readFileSync} from "node:fs";

// Importing app.js or analysis.js must never boot them against a test's globals.
globalThis.__FIRM_WEB_CONSOLE_MANUAL_BOOT__ = true;

export const INDEX_HTML = readFileSync(new URL("../src/firm_runtime/web_console/index.html", import.meta.url), "utf8");

const VOID = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"]);
const ENTITIES = {amp: "&", lt: "<", gt: ">", quot: "\"", apos: "'", nbsp: " "};
const decode = (text) => text.replace(/&(#x?[0-9a-f]+|\w+);/gi, (match, name) => name[0] === "#"
  ? String.fromCodePoint(Number.parseInt(name.slice(name[1] === "x" ? 2 : 1), name[1] === "x" ? 16 : 10))
  : ENTITIES[name] ?? match);
const escapeText = (text) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const escapeAttr = (text) => escapeText(text).replace(/"/g, "&quot;");
const dataAttr = (key) => `data-${key.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;
const dataKey = (name) => name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());

export class FakeEvent {
  constructor(type, {bubbles = false, cancelable = false, ...extra} = {}) {
    Object.assign(this, extra);
    this.type = type; this.bubbles = bubbles; this.cancelable = cancelable;
    this.defaultPrevented = false; this.target = null; this.currentTarget = null; this.stopped = false;
  }
  preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
  stopPropagation() { this.stopped = true; }
}

class FakeEventTarget {
  constructor() { this.listeners = new Map(); }
  addEventListener(type, listener, options = {}) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push({listener, once: Boolean(options?.once)});
  }
  removeEventListener(type, listener) {
    this.listeners.set(type, (this.listeners.get(type) || []).filter((entry) => entry.listener !== listener));
  }
  listenerCount(type) { return (this.listeners.get(type) || []).length; }
  eventPath() { return [this]; }
  dispatchEvent(event) {
    event.target ??= this;
    for (const node of event.bubbles ? this.eventPath() : [this]) {
      event.currentTarget = node;
      for (const entry of [...(node.listeners.get(event.type) || [])]) {
        if (entry.once) node.removeEventListener(event.type, entry.listener);
        entry.listener.call(node, event);
      }
      if (event.stopped) break;
    }
    return !event.defaultPrevented;
  }
}

export class FakeNode extends FakeEventTarget {
  constructor(ownerDocument) {
    super();
    this.ownerDocument = ownerDocument; this.parentNode = null; this.childNodes = [];
  }
  eventPath() {
    const path = [];
    for (let node = this; node; node = node.parentNode) path.push(node);
    return path;
  }
  get parentElement() { return this.parentNode instanceof FakeElement ? this.parentNode : null; }
  get isConnected() {
    let node = this;
    while (node.parentNode) node = node.parentNode;
    return node === this.ownerDocument;
  }
  get children() { return this.childNodes.filter((node) => node instanceof FakeElement); }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children.at(-1) || null; }
  get childElementCount() { return this.children.length; }
  get nextSibling() { return this.parentNode ? this.parentNode.childNodes[this.parentNode.childNodes.indexOf(this) + 1] || null : null; }
  contains(node) {
    for (let current = node; current; current = current.parentNode) if (current === this) return true;
    return false;
  }
  detach() {
    const parent = this.parentNode;
    if (!parent) return;
    const doc = this.ownerDocument;
    // Removing or moving the focused element, or its container, blurs it, as browsers do.
    if (doc && doc.focused && this.contains(doc.focused)) doc.focused = null;
    parent.childNodes.splice(parent.childNodes.indexOf(this), 1);
    this.parentNode = null;
    parent.childrenChanged?.();
  }
  toNode(value) { return value instanceof FakeNode ? value : new FakeText(this.ownerDocument, String(value)); }
  insertBefore(node, reference) {
    if (node === reference) return node;
    node.detach();
    const index = reference ? this.childNodes.indexOf(reference) : -1;
    if (index === -1) this.childNodes.push(node); else this.childNodes.splice(index, 0, node);
    node.parentNode = this;
    this.childrenChanged?.();
    return node;
  }
  appendChild(node) { return this.insertBefore(node, null); }
  removeChild(node) { node.detach(); return node; }
  append(...nodes) { for (const node of nodes) this.appendChild(this.toNode(node)); }
  prepend(...nodes) {
    const first = this.childNodes[0] || null;
    for (const node of nodes) this.insertBefore(this.toNode(node), first);
  }
  replaceChildren(...nodes) {
    const incoming = nodes.map((node) => this.toNode(node));
    for (const node of [...this.childNodes]) if (!incoming.includes(node)) node.detach();
    for (const node of incoming) this.appendChild(node);
  }
  replaceWith(...nodes) {
    const parent = this.parentNode;
    if (!parent) return;
    const next = this.nextSibling;
    this.detach();
    for (const node of nodes) parent.insertBefore(parent.toNode(node), next);
  }
  remove() { this.detach(); }
  querySelectorAll(selector) {
    const parsed = parseSelector(selector);
    const found = [];
    const walk = (node) => {
      for (const child of node.children) {
        if (parsed.some((complex) => matchesComplex(child, complex, this))) found.push(child);
        walk(child);
      }
    };
    walk(this);
    return found;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

export class FakeText extends FakeNode {
  constructor(ownerDocument, data) { super(ownerDocument); this.data = data; this.nodeType = 3; this.nodeName = "#text"; }
  get textContent() { return this.data; }
  set textContent(value) { this.data = String(value); }
  cloneNode() { return new FakeText(this.ownerDocument, this.data); }
  serialize() { return escapeText(this.data); }
}

class ClassList {
  constructor(element) { this.element = element; }
  values() { return (this.element.getAttribute("class") || "").split(/\s+/).filter(Boolean); }
  write(values) { this.element.setAttribute("class", [...new Set(values)].join(" ")); }
  contains(name) { return this.values().includes(name); }
  add(...names) { this.write([...this.values(), ...names]); }
  remove(...names) { this.write(this.values().filter((value) => !names.includes(value))); }
  toggle(name, force) {
    const on = force ?? !this.contains(name);
    if (on) this.add(name); else this.remove(name);
    return on;
  }
  get length() { return this.values().length; }
  [Symbol.iterator]() { return this.values()[Symbol.iterator](); }
}

const reflected = ["id", "title", "name", "placeholder", "scope", "src", "role", "step"];
const booleans = ["hidden", "disabled", "required", "multiple"];

export class FakeElement extends FakeNode {
  constructor(ownerDocument, tagName) {
    super(ownerDocument);
    this.nodeType = 1;
    this.localName = tagName.toLowerCase();
    this.tagName = this.nodeName = tagName.toUpperCase();
    this.attributes = new Map();
    this.classList = new ClassList(this);
    this.style = {};
    this.scrolledIntoView = 0;
    this.validationMessage = "";
    this.dataset = new Proxy({}, {
      get: (_, key) => typeof key === "string" ? this.getAttribute(dataAttr(key)) ?? undefined : undefined,
      set: (_, key, value) => { this.setAttribute(dataAttr(key), value); return true; },
      deleteProperty: (_, key) => { this.removeAttribute(dataAttr(key)); return true; },
      has: (_, key) => this.hasAttribute(dataAttr(key)),
      ownKeys: () => [...this.attributes.keys()].filter((name) => name.startsWith("data-")).map(dataKey),
      getOwnPropertyDescriptor: (_, key) => this.hasAttribute(dataAttr(key))
        ? {value: this.getAttribute(dataAttr(key)), enumerable: true, configurable: true, writable: true} : undefined,
    });
  }
  getAttribute(name) { return this.attributes.has(name.toLowerCase()) ? this.attributes.get(name.toLowerCase()) : null; }
  setAttribute(name, value) { this.attributes.set(name.toLowerCase(), String(value)); }
  removeAttribute(name) { this.attributes.delete(name.toLowerCase()); }
  hasAttribute(name) { return this.attributes.has(name.toLowerCase()); }
  toggleAttribute(name, force) {
    const on = force ?? !this.hasAttribute(name);
    if (on) this.setAttribute(name, ""); else this.removeAttribute(name);
    return on;
  }
  get className() { return this.getAttribute("class") || ""; }
  set className(value) { this.setAttribute("class", value); }
  get tabIndex() { return Number(this.getAttribute("tabindex") ?? (["a", "button", "input", "select", "textarea", "summary"].includes(this.localName) ? 0 : -1)); }
  set tabIndex(value) { this.setAttribute("tabindex", value); }
  get rows() { return Number(this.getAttribute("rows") ?? 2); }
  set rows(value) { this.setAttribute("rows", value); }
  get type() {
    const value = this.getAttribute("type");
    if (this.localName === "button") return value || "submit";
    return value ?? (this.localName === "input" ? "text" : "");
  }
  set type(value) { this.setAttribute("type", value); }
  get href() { return this.getAttribute("href") ?? ""; }
  set href(value) { this.setAttribute("href", value); }
  get hash() {
    const href = this.href;
    const index = href.indexOf("#");
    return index === -1 || index === href.length - 1 ? "" : href.slice(index);
  }

  get open() { return this.hasAttribute("open"); }
  set open(value) {
    if (Boolean(value) === this.open) return;
    this.toggleAttribute("open", Boolean(value));
    // Browsers queue the details toggle event; listeners added in the same turn still see it.
    if (this.localName === "details") queueMicrotask(() => this.dispatchEvent(new FakeEvent("toggle")));
  }
  showModal() { this.open = true; }
  close() {
    if (!this.open) return;
    this.open = false;
    this.dispatchEvent(new FakeEvent("close"));
  }

  get checked() { return this.checkedState ?? this.hasAttribute("checked"); }
  set checked(value) { this.checkedState = Boolean(value); }
  parentSelect() {
    for (let node = this.parentNode; node; node = node.parentNode) if (node.localName === "select") return node;
    return null;
  }
  get selected() { return this.parentSelect()?.selectedOptions.includes(this) ?? Boolean(this.selectedState); }
  set selected(value) {
    const select = this.parentSelect();
    if (select && value) { for (const option of select.options) option.selectedState = false; select.noneSelected = false; }
    this.selectedState = Boolean(value);
  }
  get options() { return this.querySelectorAll("option"); }
  get selectedOptions() {
    if (this.localName !== "select") return [];
    const options = this.options;
    const chosen = options.filter((option) => option.selectedState);
    if (chosen.length) return [chosen.at(-1)];
    if (this.noneSelected || !options.length) return [];
    const flagged = options.filter((option) => option.hasAttribute("selected"));
    return [flagged.at(-1) || options[0]];
  }
  get selectedIndex() { return this.options.indexOf(this.selectedOptions[0]); }
  childrenChanged() {
    // A size-one select re-runs its selectedness algorithm when its options change.
    if (this.localName === "select") this.noneSelected = false;
  }
  get value() {
    if (this.localName === "select") return this.selectedOptions[0]?.value ?? "";
    if (this.localName === "option") return this.getAttribute("value") ?? this.textContent;
    if (this.localName === "textarea") return this.valueState ?? this.textContent;
    if (this.localName === "input") return this.valueState ?? this.getAttribute("value") ?? (this.type === "checkbox" ? "on" : "");
    return this.getAttribute("value") ?? "";
  }
  set value(value) {
    value = String(value ?? "");
    if (this.localName === "select") {
      const match = this.options.find((option) => option.value === value);
      for (const option of this.options) option.selectedState = option === match;
      this.noneSelected = !match;
    } else if (this.localName === "option") this.setAttribute("value", value);
    else this.valueState = value;
  }
  get selectionStart() { return this.selection?.[0] ?? this.value.length; }
  get selectionEnd() { return this.selection?.[1] ?? this.value.length; }
  get selectionDirection() { return this.selection?.[2] ?? "none"; }
  setSelectionRange(start, end, direction = "none") { this.selection = [start, end, direction]; }

  get textContent() { return this.childNodes.map((node) => node.textContent).join(""); }
  set textContent(value) {
    value = value == null ? "" : String(value);
    this.replaceChildren(...(value ? [new FakeText(this.ownerDocument, value)] : []));
  }
  get innerText() { return this.textContent; }
  get innerHTML() { return this.childNodes.map((node) => node.serialize()).join(""); }
  set innerHTML(html) {
    this.replaceChildren();
    parseInto(this, String(html));
  }
  get outerHTML() { return this.serialize(); }
  serialize() {
    const attributes = [...this.attributes].map(([name, value]) => value === "" ? ` ${name}` : ` ${name}="${escapeAttr(value)}"`).join("");
    if (VOID.has(this.localName)) return `<${this.localName}${attributes}>`;
    return `<${this.localName}${attributes}>${this.innerHTML}</${this.localName}>`;
  }
  cloneNode(deep = false) {
    const clone = new FakeElement(this.ownerDocument, this.localName);
    for (const [name, value] of this.attributes) clone.attributes.set(name, value);
    if (deep) for (const child of this.childNodes) clone.appendChild(child.cloneNode(true));
    return clone;
  }
  matches(selector) { return parseSelector(selector).some((complex) => matchesComplex(this, complex, this)); }
  closest(selector) {
    for (let node = this; node instanceof FakeElement; node = node.parentNode) if (node.matches(selector)) return node;
    return null;
  }
  focus() { this.ownerDocument.focused = this; }
  blur() { if (this.ownerDocument.focused === this) this.ownerDocument.focused = null; }
  scrollIntoView() { this.scrolledIntoView += 1; }
  getBoundingClientRect() { return {top: 0, left: 0, bottom: 0, right: 0, width: 0, height: 0, x: 0, y: 0}; }
  setCustomValidity(message) { this.validationMessage = message; }
  checkValidity() { return !this.validationMessage && !(this.required && !this.value); }
  reportValidity() { return this.checkValidity(); }
  requestSubmit() {
    this.dispatchEvent(new FakeEvent("submit", {bubbles: true, cancelable: true}));
  }
  click() {
    if (this.disabled && ["button", "input", "select", "textarea"].includes(this.localName)) return;
    const input = this.localName === "input" && ["checkbox", "radio"].includes(this.type);
    if (input) this.checked = this.type === "radio" ? true : !this.checked;
    const proceed = this.dispatchEvent(new FakeEvent("click", {bubbles: true, cancelable: true}));
    if (input) {
      if (!proceed) { this.checked = !this.checked; return; }
      this.dispatchEvent(new FakeEvent("input", {bubbles: true}));
      this.dispatchEvent(new FakeEvent("change", {bubbles: true}));
      return;
    }
    if (!proceed) return;
    if (this.localName === "button" && this.type === "submit") this.closest("form")?.requestSubmit();
    else if (this.localName === "summary" && this.parentNode?.localName === "details") this.parentNode.open = !this.parentNode.open;
    else if (this.localName === "a" && this.href.startsWith("#")) this.ownerDocument.defaultView.location.hash = this.href;
  }
}
for (const name of reflected) {
  Object.defineProperty(FakeElement.prototype, name, {
    get() { return this.getAttribute(name) ?? ""; },
    set(value) { this.setAttribute(name, value); },
  });
}
for (const name of booleans) {
  Object.defineProperty(FakeElement.prototype, name, {
    get() { return this.hasAttribute(name); },
    set(value) { this.toggleAttribute(name, Boolean(value)); },
  });
}

export class FakeDocument extends FakeNode {
  constructor(html = "") {
    super(null);
    this.ownerDocument = this; this.nodeType = 9; this.nodeName = "#document";
    this.focused = null; this.defaultView = null;
    parseInto(this, html.replace(/^\s*<!doctype[^>]*>/i, ""));
    if (!this.documentElement) this.appendChild(this.createElement("html"));
    const html_ = this.documentElement;
    if (!html_.querySelector("head")) html_.prepend(this.createElement("head"));
    if (!html_.querySelector("body")) html_.append(this.createElement("body"));
    this.titleText = this.querySelector("title")?.textContent ?? "";
  }
  get documentElement() { return this.children[0] || null; }
  get head() { return this.documentElement.querySelector("head"); }
  get body() { return this.documentElement.querySelector("body"); }
  get title() { return this.titleText; }
  set title(value) { this.titleText = String(value); }
  get activeElement() { return this.focused?.isConnected ? this.focused : this.body; }
  get textContent() { return null; }
  createElement(tagName) { return new FakeElement(this, tagName); }
  createTextNode(text) { return new FakeText(this, String(text)); }
  getElementById(id) { return this.querySelector(`#${id}`); }
}

function parseInto(parent, html) {
  const doc = parent.ownerDocument;
  const stack = [parent];
  const tag = /<!--[\s\S]*?-->|<!doctype[^>]*>|<\/([a-zA-Z][\w-]*)\s*>|<([a-zA-Z][\w-]*)((?:\s+[^\s=>/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))?)*)\s*(\/?)>/gi;
  let last = 0;
  for (const match of html.matchAll(tag)) {
    if (match.index > last) stack.at(-1).append(doc.createTextNode(decode(html.slice(last, match.index))));
    last = match.index + match[0].length;
    const [, closing, opening, attributes, selfClosing] = match;
    if (closing) {
      const index = stack.findLastIndex((node) => node.localName === closing.toLowerCase());
      if (index > 0) stack.length = index;
    } else if (opening) {
      const element = doc.createElement(opening);
      for (const [, name, double, single, bare] of (attributes || "").matchAll(/([^\s=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g)) {
        element.attributes.set(name.toLowerCase(), decode(double ?? single ?? bare ?? ""));
      }
      stack.at(-1).appendChild(element);
      if (!VOID.has(element.localName) && !selfClosing) stack.push(element);
    }
  }
  if (last < html.length) stack.at(-1).append(doc.createTextNode(decode(html.slice(last))));
}

// Selectors: compound selectors of tag, #id, .class, [attr], [attr=value], :checked and
// :scope, joined by descendant or child combinators, in a comma-separated list.
const selectorCache = new Map();
function parseSelector(selector) {
  if (selectorCache.has(selector)) return selectorCache.get(selector);
  const list = selector.split(",").map((part) => {
    // Attribute brackets stay inside their compound, e.g. button[type=submit].
    const compounds = [];
    let combinator = " ";
    for (const [token] of part.trim().matchAll(/>|(?:\[[^\]]*\]|[^\s>[])+/g)) {
      if (token === ">") combinator = ">";
      else { compounds.push({combinator, compound: parseCompound(token, selector)}); combinator = " "; }
    }
    if (!compounds.length) throw new Error(`Unsupported selector: ${selector}`);
    return compounds;
  });
  selectorCache.set(selector, list);
  return list;
}
function parseCompound(text, selector) {
  const compound = {tag: null, id: null, classes: [], attributes: [], pseudo: []};
  for (const [token] of text.matchAll(/\[[^\]]*\]|[#.:]?[^#.:[]+/g)) {
    if (token[0] === "#") compound.id = token.slice(1);
    else if (token[0] === ".") compound.classes.push(token.slice(1));
    else if (token[0] === ":") {
      if (!["checked", "scope"].includes(token.slice(1))) throw new Error(`Unsupported selector: ${selector}`);
      compound.pseudo.push(token.slice(1));
    } else if (token[0] === "[") {
      const match = token.match(/^\[\s*([^\s=\]]+)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|([^\]\s]*))\s*)?\]$/);
      if (!match) throw new Error(`Unsupported selector: ${selector}`);
      compound.attributes.push({name: match[1].toLowerCase(), value: match[2] ?? match[3] ?? match[4]});
    } else if (token !== "*") compound.tag = token.toLowerCase();
  }
  return compound;
}
function matchesCompound(element, compound, scope) {
  if (compound.tag && element.localName !== compound.tag) return false;
  if (compound.id && element.getAttribute("id") !== compound.id) return false;
  if (compound.classes.some((name) => !element.classList.contains(name))) return false;
  for (const {name, value} of compound.attributes) {
    if (!element.hasAttribute(name)) return false;
    if (value !== undefined && element.getAttribute(name) !== value) return false;
  }
  for (const pseudo of compound.pseudo) {
    if (pseudo === "checked" && !(element.localName === "option" ? element.selected : element.checked)) return false;
    if (pseudo === "scope" && element !== scope) return false;
  }
  return true;
}
function matchesComplex(element, parts, scope) {
  const match = (node, index) => {
    if (!matchesCompound(node, parts[index].compound, scope)) return false;
    if (index === 0) return true;
    if (parts[index].combinator === ">") return node.parentElement ? match(node.parentElement, index - 1) : false;
    for (let parent = node.parentElement; parent; parent = parent.parentElement) if (match(parent, index - 1)) return true;
    return false;
  };
  return match(element, parts.length - 1);
}

// A manual clock for setTimeout and setInterval. advance() runs due callbacks in order
// and lets the promises they start settle between callbacks.
export class FakeClock {
  constructor(start = Date.UTC(2026, 10, 19, 12, 0, 0)) { this.now = start; this.timers = new Map(); this.nextId = 1; }
  setTimeout(callback, delay = 0, ...args) { return this.add(callback, delay, null, args); }
  setInterval(callback, delay = 0, ...args) { return this.add(callback, delay, Math.max(1, delay), args); }
  clearTimeout(id) { this.timers.delete(id); }
  clearInterval(id) { this.timers.delete(id); }
  add(callback, delay, interval, args) {
    const id = this.nextId++;
    this.timers.set(id, {callback, at: this.now + Math.max(0, delay), interval, args, order: id});
    return id;
  }
  intervals() { return [...this.timers.values()].filter((timer) => timer.interval).map((timer) => timer.interval).sort((a, b) => a - b); }
  async advance(ms) {
    const target = this.now + ms;
    for (;;) {
      const due = [...this.timers.entries()].filter(([, timer]) => timer.at <= target)
        .sort(([, a], [, b]) => a.at - b.at || a.order - b.order)[0];
      if (!due) break;
      const [id, timer] = due;
      this.now = timer.at;
      if (timer.interval) timer.at += timer.interval; else this.timers.delete(id);
      timer.callback(...timer.args);
      await settle();
    }
    this.now = target;
    await settle();
  }
}

// Let pending promise chains, including real Response body reads, run to completion.
export async function settle(turns = 12) {
  for (let i = 0; i < turns; i++) await new Promise((resolve) => setImmediate(resolve));
}

export function json(body, status = 200) {
  return new Response(JSON.stringify(body), {status, headers: {"Content-Type": "application/json"}});
}

class FakeLocation {
  constructor(window, hash) { this.window = window; this.hashValue = hash; }
  get hash() { return this.hashValue.length > 1 ? this.hashValue : ""; }
  set hash(value) {
    value = String(value);
    const next = value === "" ? "" : value.startsWith("#") ? value : `#${value}`;
    if (next === this.hash) return;
    this.hashValue = next;
    this.window.history.entries.push(next);
    // Browsers queue hashchange as a task; anything awaiting settle() observes it.
    queueMicrotask(() => this.window.dispatchEvent(new FakeEvent("hashchange")));
  }
  get pathname() { return "/"; }
  get search() { return ""; }
  get origin() { return "http://console.test"; }
  get href() { return `${this.origin}/${this.hash}`; }
}

class FakeHistory {
  constructor(window) { this.window = window; this.entries = []; }
  pushState(state, title, url) { this.set(url); this.entries.push(this.window.location.hash); }
  replaceState(state, title, url) { this.set(url); }
  set(url) {
    if (url == null) return;
    const index = String(url).indexOf("#");
    this.window.location.hashValue = index === -1 ? "" : String(url).slice(index);
  }
}

// The window: an event target with document, location, history, fetch and the timers.
// Routes are [matcher, handler]; the latest route that matches wins, so a test can
// override a default. A handler returns a body (sent as 200 JSON), a Response, or throws
// to simulate a network failure.
export class FakeWindow extends FakeEventTarget {
  constructor({html = INDEX_HTML, hash = "", clock = new FakeClock()} = {}) {
    super();
    this.clock = clock;
    this.document = new FakeDocument(html);
    this.document.defaultView = this;
    this.location = new FakeLocation(this, hash);
    this.history = new FakeHistory(this);
    this.routes = [];
    this.requests = [];
    this.scrolls = [];
    this.clipboard = [];
    this.navigator = {clipboard: {writeText: async (text) => { this.clipboard.push(text); }}};
    this.AbortSignal = AbortSignal;
    this.AbortController = AbortController;
    this.crypto = globalThis.crypto;
    this.Node = FakeNode;
    this.fetch = this.fetch.bind(this);
    for (const name of ["setTimeout", "setInterval", "clearTimeout", "clearInterval"]) this[name] = clock[name].bind(clock);
  }
  route(matcher, handler) { this.routes.push([matcher, handler]); return this; }
  requested(path) { return this.requests.filter((request) => request.path === path); }
  scrollTo(x, y) { this.scrolls.push(["to", x, y]); }
  scrollBy(x, y) { this.scrolls.push(["by", x, y]); }
  async fetch(url, init = {}) {
    url = String(url);
    const request = {
      url, path: url.split("?")[0], params: new URLSearchParams(url.split("?")[1] || ""),
      method: init.method || "GET", headers: init.headers || {}, signal: init.signal,
      body: typeof init.body === "string" ? JSON.parse(init.body) : init.body,
    };
    this.requests.push(request);
    const abort = () => Object.assign(new Error("The operation was aborted."), {name: "AbortError"});
    if (init.signal?.aborted) throw abort();
    const route = [...this.routes].reverse().find(([matcher]) => typeof matcher === "function" ? matcher(request)
      : matcher instanceof RegExp ? matcher.test(url) : matcher === request.path);
    const answer = (async () => {
      if (!route) return json({error: {message: `No fake route for ${url}`}}, 404);
      const value = await route[1](request);
      return value instanceof Response ? value : json(value);
    })();
    if (!init.signal) return answer;
    return new Promise((resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(abort()), {once: true});
      answer.then(resolve, reject);
    });
  }
}

// Expose a fake window through the browser globals the console's modules read directly
// (document, location, window, fetch, navigator) and drive Date.now from its clock.
export function installGlobals(window) {
  const names = ["window", "document", "location", "history", "fetch", "navigator"];
  const saved = names.map((name) => [name, Object.getOwnPropertyDescriptor(globalThis, name)]);
  const values = {window, document: window.document, location: window.location, history: window.history, fetch: window.fetch, navigator: window.navigator};
  for (const name of names) Object.defineProperty(globalThis, name, {value: values[name], configurable: true, writable: true});
  const now = Date.now;
  Date.now = () => window.clock.now;
  return () => {
    Date.now = now;
    for (const [name, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor); else delete globalThis[name];
    }
  };
}

// A browser-like window for one test, installed as the globals and removed afterwards.
export function fakeWindow(t, options) {
  const window = new FakeWindow(options);
  t.after(installGlobals(window));
  return window;
}

// The panel context app.js gives each module, built over a fake window. Tests override
// the parts they observe (api, post, refresh, reply…).
export function panelContext(window, overrides = {}) {
  const {document} = window;
  const $ = (selector) => document.querySelector(selector);
  const element = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const button = (label, action, className = "") => {
    const node = element("button", className, label);
    node.type = "button";
    node.addEventListener("click", async () => {
      try { await action(); } catch (error) { context.notices.push({text: error.message, error: true}); }
    });
    return node;
  };
  const context = {
    $, element, button,
    mutationButton: (label, action, className) => { const node = button(label, action, className); node.dataset.mutation = ""; return node; },
    api: async (path) => { throw new Error(`Unexpected api call ${path}`); },
    posts: [],
    post: async (path, body, key) => { context.posts.push({path, body, key}); return {}; },
    refreshes: [],
    refresh: async (force) => { context.refreshes.push(force); },
    replies: [], reply: (message, file) => { context.replies.push([message, file]); },
    instructions: [], instruct: (role, text) => { context.instructions.push([role, text]); },
    notices: [], notice: (text, error = false) => { context.notices.push({text, error}); },
    remembered: [], rememberResult: (result) => { context.remembered.push(result); },
    placeComposer: () => {},
    sourceText: () => "",
    connected: () => true,
    number: (value) => value == null ? "unavailable" : Number(value).toLocaleString(),
    total: (tokens = {}) => tokens.input_tokens == null && tokens.output_tokens == null ? null : (tokens.input_tokens || 0) + (tokens.output_tokens || 0),
    time: (value) => `time:${value}`,
    technicalDetails: (text) => {
      const details = element("details", "technical-details");
      details.append(element("summary", "", "Technical details"), element("p", "role-meta", text));
      return details;
    },
    syncChildren: (root, nodes) => {
      nodes.forEach((node, index) => { if (root.children[index] !== node) root.insertBefore(node, root.children[index] || null); });
      while (root.children.length > nodes.length) root.lastElementChild.remove();
    },
    ...overrides,
  };
  return context;
}

// A panel's api(path, signal) answered by path (without the query). An answer is a value,
// a function of the query parameters, or an Error to reject with. Calls are recorded.
export function fakeApi(answers = {}) {
  const api = async (path, signal) => {
    api.calls.push(path);
    const [base, query] = path.split("?");
    if (!(base in api.answers)) throw new Error(`Unexpected api call ${path}`);
    const answer = api.answers[base];
    if (answer instanceof Error) throw answer;
    return typeof answer === "function" ? answer(new URLSearchParams(query), signal) : structuredClone(answer);
  };
  api.answers = answers;
  api.calls = [];
  api.called = (base) => api.calls.filter((path) => path.split("?")[0] === base);
  return api;
}
