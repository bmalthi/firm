// Element builders shared by the console shell and the Diagnostics panel. Each takes the
// document it builds in, so a panel reaches the page only through the env it is given.
import {age, roleHandle, time} from "./format.js";

export function createDom(document, {onError, afterAction = () => {}}) {
  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  // A button that stays disabled and marked busy while its action runs.
  function button(label, action, className = "") {
    const node = element("button", className, label);
    node.type = "button";
    node.addEventListener("click", async () => {
      node.dataset.busy = "true"; node.disabled = true;
      try { await action(); } catch (error) { onError(error); }
      finally { delete node.dataset.busy; node.disabled = false; afterAction(); }
    });
    return node;
  }
  // The console's one reveal for secondary detail (identifiers, provenance, standing
  // caveats): a small button on an existing line whose overlay shows on hover or focus,
  // and stays when clicked or tapped so its text can be selected. Escape closes it.
  function info(content, label = "Details") {
    const root = element("span", "info");
    const control = element("button", "info-button", "i");
    const panel = element("span", "info-content", content);
    control.type = "button";
    panel.id = `info-${++infoCount}`;
    // Clicking into the text to select it keeps focus inside, so Escape still closes it.
    panel.tabIndex = -1;
    control.setAttribute("aria-label", label);
    control.setAttribute("aria-controls", panel.id);
    control.setAttribute("aria-describedby", panel.id);
    control.setAttribute("aria-expanded", "false");
    // An inline reveal led by a word joiner never wraps away from the word before it.
    root.append("\u2060", control, panel);
    const pinned = () => root.hasAttribute("data-pinned");
    const show = (open) => {
      root.toggleAttribute("data-open", open);
      control.setAttribute("aria-expanded", String(open));
      if (open) keepInView(panel);
    };
    root.addEventListener("mouseenter", () => show(true));
    root.addEventListener("mouseleave", () => show(pinned()));
    control.addEventListener("focus", () => show(true));
    control.addEventListener("blur", () => show(pinned()));
    control.addEventListener("click", () => { root.toggleAttribute("data-pinned", !pinned()); show(pinned()); });
    root.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !root.hasAttribute("data-open")) return;
      root.removeAttribute("data-pinned"); show(false); control.focus();
    });
    return root;
  }
  // The overlay opens below its button; shift it sideways so it never leaves the viewport.
  function keepInView(panel) {
    panel.style.left = "";
    const width = document.defaultView?.innerWidth;
    if (!width) return;
    const {left, right} = panel.getBoundingClientRect();
    const shift = right > width - 8 ? width - 8 - right : left < 8 ? 8 - left : 0;
    if (shift) panel.style.left = `${shift}px`;
  }
  // An age ("2 s ago") or a clock time ("22:14") as a time element whose title gives the
  // full local date and time. The shell's per-second refresh keeps its text current.
  function stamp(timestamp, kind = "clock") {
    const node = element("time", "", kind === "age" ? age(timestamp) : time(timestamp));
    node.dataset[kind === "age" ? "observedAt" : "timestamp"] = timestamp;
    exactTime(node, timestamp);
    return node;
  }
  // A role as the title of a row, card or cell: its friendly name with its address path
  // as a muted subtitle (stacked under the name where the block is already stacked), or
  // the path alone when the two are the same.
  function roleTitle(role, {stacked = false} = {}) {
    const node = element("span", stacked ? "role-name stacked" : "role-name");
    if (role?.identity && role.identity !== role.address) node.append(element("span", "role-identity", role.identity));
    node.append(element("span", "role-path", roleHandle(role)));
    return node;
  }
  return {element, button, info, stamp, roleTitle};
}

// Give a node the exact local date and time of a timestamp on hover, or none without one.
// A sentence that carries one time is titled whole rather than broken around the time.
export function exactTime(node, timestamp) {
  if (typeof timestamp !== "number" || !Number.isFinite(timestamp)) {
    node.removeAttribute("title");
    if (node.localName === "time") node.removeAttribute("datetime");
    return node;
  }
  const date = new Date(timestamp * 1000);
  if (node.localName === "time") node.setAttribute("datetime", date.toISOString());
  node.title = date.toLocaleString();
  return node;
}
let infoCount = 0;

// Live regions announce every write, so write only text that changed.
export function writeText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}
