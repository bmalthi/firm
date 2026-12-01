// Owner console application shell and polling loop.
import {age, time, findRole, isRetiredRole, roleHandle, roleName, firmMenuLabel, needsYou, pageTitle, resultHref, fileReplyMatches, replyActionSelection, parseJsonSafe, operationFor} from "./format.js";
import {createDom, exactTime, writeText} from "./dom.js";
import {createOverview} from "./overview.js";
import {createInbox} from "./inbox.js";
import {createTeam} from "./team.js";
import {createResults} from "./results.js";
import {createSystem} from "./system.js";

// Build the console over a window-like env (document, location, history, fetch, timers).
// Construction binds the page's controls; start() begins navigation and polling.
export function createApp(env = globalThis) {
  const {document, location, history} = env;
  const $ = (selector) => document.querySelector(selector);
  let snapshot = null;
  let controller = null;
  let secondaryController = null;
  let connected = false;
  let disconnectedAt = null;
  let firmStorageScope = null;
  let hostStorageScope = null;
  let replyTarget = null;
  let replyAttachments = [];
  let replyAudience = [];
  let replyMarksDone = false;
  let sending = false;
  let control = null;
  let pendingControl = null;
  let route = "overview";
  const sources = new Map();
  const sourceKey = (path) => path.split("?")[0];
  const {element, button, info, stamp, roleTitle} = createDom(document, {onError: (error) => notice(error.message, true), afterAction: () => updateActions()});
  const total = (tokens = {}) => tokens.input_tokens == null && tokens.output_tokens == null ? null : (tokens.input_tokens || 0) + (tokens.output_tokens || 0);

  // A notice stays until the owner leaves the page or another replaces it; one raised
  // by a failed refresh also clears when a later refresh succeeds.
  let refreshNotice = false;
  function notice(text = "", error = false) {
    refreshNotice = false;
    $("#notice").hidden = !text;
    writeText($("#notice"), text);
    $("#notice").classList.toggle("error", error);
  }

  async function api(path, signal) {
    const key = sourceKey(path);
    const timeout = env.AbortSignal.timeout(8000);
    const bounded = signal ? env.AbortSignal.any([signal, timeout]) : timeout;
    try {
      const response = await env.fetch(path, {signal: bounded, headers: {Accept: "application/json"}});
      const value = await parseJsonSafe(response);
      if (!response.ok || value === null) throw new Error(value?.error?.message || `HTTP ${response.status}`);
      sources.set(key, {sampledAt: value.sampled_at ?? value.readiness?.sampled_at ?? Date.now() / 1000, failed: false});
      return value;
    } catch (error) {
      if (!signal?.aborted) sources.set(key, {...sources.get(key), failed: true});
      throw error;
    }
  }
  function sourceText(path, always = false) {
    const source = sources.get(sourceKey(path));
    const maxAge = path.startsWith("/api/roles/") ? Infinity : path.includes("resources") ? 120 : 10;
    const stale = source?.sampledAt != null && Date.now() / 1000 - source.sampledAt > maxAge;
    if (!always && connected && !source?.failed && !stale) return "";
    return source?.sampledAt != null ? `${source.failed ? "Refresh unavailable · " : stale ? "Stale · " : ""}updated ${age(source.sampledAt)}` : source?.failed ? "Unavailable · no sample received" : "Not sampled";
  }
  function operationKey() {
    return `op-${env.crypto.randomUUID()}`;
  }
  // Lifecycle keys belong to one host process; every other key to the firm's identity.
  function scopedKey(key) {
    const scope = key.startsWith("firm-control:") ? hostStorageScope : firmStorageScope;
    if (!scope) throw new Error("Firm identity is not ready yet.");
    return `${scope}:${key}`;
  }
  // Unanswered mutations by action key, for this page's lifetime. The server's operation
  // receipts make an identical resubmission safe; nothing here survives a reload.
  const operations = new Map();
  async function post(path, body, key) {
    if (!connected) throw new Error("Can’t reach the firm. Actions are off until the connection returns.");
    key = scopedKey(key);
    const operation_id = operationFor(operations.get(key), body, operationKey);
    operations.set(key, {operation_id, payloadJson: body});
    let response;
    try {
      response = await env.fetch(path, {
        method: "POST",
        signal: env.AbortSignal.timeout(60000),
        headers: {
          "Accept": "application/json",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({...body, operation_id}),
      });
    } catch (error) {
      throw new Error(error.name === "TimeoutError"
        ? "The firm did not answer within a minute, so the outcome is unknown."
        : `The request did not complete (${error.message}), so the outcome is unknown.`);
    }
    const value = await parseJsonSafe(response);
    if (!response.ok) {
      // A refusal is final; a server failure may have acted, so its key stays for a retry.
      if (response.status < 500) operations.delete(key);
      const failure = new Error(value?.error?.message || `HTTP ${response.status}`);
      failure.status = response.status;
      throw failure;
    }
    if (value === null) throw new Error("The firm's answer could not be read, so the outcome is unknown.");
    operations.delete(key);
    return value;
  }
  function forgetOperation(key) {
    if (firmStorageScope) operations.delete(scopedKey(key));
  }

  function mutationButton(label, action, className = "") {
    const node = button(label, action, className); node.dataset.mutation = ""; node.disabled = !connected; return node;
  }
  function syncChildren(root, nodes) {
    const focused = root.contains(document.activeElement) ? document.activeElement : null;
    nodes.forEach((node, index) => { if (root.children[index] !== node) root.insertBefore(node, root.children[index] || null); });
    while (root.children.length > nodes.length) root.lastElementChild.remove();
    if (focused?.isConnected && document.activeElement !== focused) focused.focus({preventScroll: true});
  }

  function updateActions() {
    for (const node of document.querySelectorAll("[data-mutation]")) {
      const controlAction = node.dataset.control;
      const allowed = !controlAction || controlAllowed(controlAction);
      const sendDisabled = node.closest("#send-form") && (sending || (node.type === "submit" && Boolean(replyTarget) && !replyAudience.length));
      node.disabled = !connected || !allowed || node.dataset.busy === "true" || Boolean(sendDisabled);
      node.title = !connected ? "Can't reach the firm. Actions are off until the connection returns." : !allowed ? "Unavailable in the current firm state." : "";
      if (!connected) node.setAttribute("aria-describedby", "banner"); else node.removeAttribute("aria-describedby");
    }
  }
  function controlAllowed(action) {
    if (!control || sources.get("/api/control/status")?.failed) return false;
    return action === "stop" ? control.firm_state === "running"
      : action === "force-stop" ? ["running", "draining"].includes(control.firm_state)
        : action === "resume" ? control.can_resume : control.can_close;
  }
  function renderFreshness() {
    $("#freshness").textContent = `${connected ? "Live" : "Disconnected"} · ${sourceText("/api/snapshot", true)}`;
    $("#banner").hidden = connected;
    // The header line carries the ticking age; the alert's text changes only with the outage.
    writeText($("#banner"), connected ? "" : `Can't reach the firm${disconnectedAt ? ` since ${time(disconnectedAt)}` : ""}. Showing what was true then; it may have changed. Retrying every 3 seconds. Buttons that change the firm are off until the connection returns.`);
    $("#sampled-at").textContent = sourceText("/api/snapshot");
    exactTime($("#freshness"), sources.get("/api/snapshot")?.sampledAt);
    exactTime($("#sampled-at"), sources.get("/api/snapshot")?.sampledAt);
    for (const node of document.querySelectorAll("[data-source]")) {
      node.textContent = sourceText(node.dataset.source);
      exactTime(node, sources.get(sourceKey(node.dataset.source))?.sampledAt);
    }
    for (const node of document.querySelectorAll("[data-observed-at]")) node.textContent = age(Number(node.dataset.observedAt));
    for (const node of document.querySelectorAll("[data-timestamp]")) node.textContent = time(Number(node.dataset.timestamp));
    overview.freshness(); inbox.freshness(); team.freshness(); system.freshness();
    for (const node of document.querySelectorAll(".source-age")) node.hidden = !node.textContent;
  }
  async function refreshControl(signal) {
    try {
      control = await api("/api/control/status", signal);
      $("#lifecycle-state").textContent = firmMenuLabel(control.firm_state);
      $("#startup-error").hidden = !control.startup_error;
      writeText($("#startup-error"), control.startup_error || "");
    } catch (error) {
      if (!signal?.aborted) $("#lifecycle-state").textContent = "Firm: status unavailable";
    }
    updateActions();
  }
  const controls = {
    stop: ["Stop after current work", "The firm stops accepting new work. Current work can finish, then the VMs shut down."],
    "force-stop": ["Force stop now", "Active work may be interrupted and the VMs will be powered off."],
    resume: ["Resume Firm", "Start the VMs and let the firm accept work again. Previously unoffered mail may receive an idle review."],
    close: ["Close Firm", "Close this firm's local host. You can reopen it later with firm start."],
  };
  function confirmControl(action) {
    if (!connected || !controlAllowed(action)) return;
    pendingControl = action;
    $("#control-title").textContent = controls[action][0];
    $("#control-description").textContent = controls[action][1];
    $("#confirm-control").textContent = controls[action][0];
    $("#confirm-control").dataset.control = action;
    $("#firm-menu").open = false;
    $("#control-dialog").showModal();
    updateActions();
  }
  async function runControl(action) {
    if (!connected || !controlAllowed(action)) return;
    const result = await post(`/api/control/${action}`, {action, ...(action === "force-stop" ? {confirmed: true} : {})}, `firm-control:${action}`);
    notice(action === "close" ? "Host closing." : `${controls[action][0]} requested.`);
    $("#control-dialog").close();
    await refresh(true);
    return result;
  }
  // The "To" options name roles by path; the line below names the selected role.
  function recipientOption(role) {
    const option = element("option", "", roleHandle(role));
    option.value = role.employee_id; option.dataset.name = roleName(role) === roleHandle(role) ? "" : roleName(role);
    return option;
  }
  function selectRecipient(id) {
    const select = $("#send-recipients");
    // Accepts an employee id or an address. Once a snapshot is loaded, only a role it lists can be
    // chosen, and a retired role never is; before then the id is kept as given.
    const role = findRole(snapshot, {employee_id: id, address: id});
    const listed = (rows) => (rows || []).some((row) => row.employee_id === role.employee_id);
    const known = !snapshot || listed(snapshot.readiness?.rows) || listed(snapshot.roles);
    if (!known || isRetiredRole(role)) {
      select.value = select.options[0]?.value || "";
      recipientLabel();
      return;
    }
    if (![...select.options].some((option) => option.value === role.employee_id)) select.append(recipientOption(role));
    select.value = role.employee_id;
    recipientLabel();
  }
  function recipientLabel() {
    $("#send-role-name").textContent = $("#send-recipients").selectedOptions[0]?.dataset.name || "";
  }
  function populateRecipients(data) {
    const select = $("#send-recipients");
    const previous = select.value;
    const roles = data.readiness?.rows?.filter((r) => r.activity !== "retired") || data.roles.filter((r) => r.accepts_mail);
    const signature = JSON.stringify(roles.map((r) => [r.employee_id, r.identity, r.address]));
    if (select.dataset.roles !== signature) {
      select.dataset.roles = signature;
      select.replaceChildren(...roles.map(recipientOption));
      if (previous) selectRecipient(previous);
    }
    recipientLabel();
  }
  function setReplyActions(audience, selected = null) {
    const selection = replyActionSelection(audience, selected);
    replyAudience = selection.recipients;
    const defaults = selection.selected;
    $("#reply-action-options").replaceChildren(...(replyAudience.length
      ? replyAudience.map((person) => {
        const label = element("label", "switch-label");
        const input = document.createElement("input"); input.type = "checkbox";
        input.value = person.employee_id || person.reference; input.checked = defaults.includes(input.value);
        label.append(input, document.createTextNode(person.address || person.reference || person.employee_id));
        return label;
      })
      : [element("p", "role-meta", "All other participants have retired; reply cannot be delivered.")]));
    $("#reply-actions").hidden = false;
  }
  function selectedReplyActions() {
    return [...$("#reply-action-options").querySelectorAll("input:checked")].map((input) => input.value);
  }
  // A draft whose send has an unknown outcome stays until it is retried or abandoned.
  function uncertainDraft() {
    if ($("#new-message-draft").hidden) return false;
    notice("Retry the unsent message unchanged, or start a new draft, first.");
    return true;
  }
  async function reply(message, attachment = null) {
    if (sending || uncertainDraft()) return;
    replyTarget = message.message_id;
    replyAttachments = attachment ? [attachment] : [];
    setReplyActions(message.reply_audience);
    $("#send-form").classList.add("reply-mode");
    $("#send-recipients").disabled = true;
    $("#send-subject").disabled = true;
    $("#send-subject").value = message.subject || "";
    // Replying to the owner's own message adds to its conversation; there is nothing to mark done.
    replyMarksDone = Boolean(message.owner_delivery);
    $("#ask-title").textContent = message.author.employee_id === "owner" ? "Reply in this conversation" : `Reply to ${roleHandle(findRole(snapshot, message.author))}`;
    $("#send-status").textContent = replyMarksDone ? "Sending marks this message done." : "";
    if (!attachment) inbox.prepareReply(message);
    // pushState avoids a second, queued hash navigation scrolling away the editor.
    const destination = attachment ? resultHref({...message, ...attachment}) : "#inbox";
    if (location.hash !== destination) history.pushState(null, "", destination);
    await navigate();
    if (route !== (attachment ? "results" : "inbox") || replyTarget !== message.message_id) return;
    $("#send-body").focus({preventScroll: true});
    $("#send-body").scrollIntoView({block: "center"});
  }
  function placeComposer() {
    const form = $("#send-form");
    const replyCard = route === "inbox" && replyTarget
      ? [...document.querySelectorAll("#messages .message-card")].find((card) => card.dataset.messageId === replyTarget) : null;
    const inReader = route === "results" && fileReplyMatches(results.selection(), replyTarget, replyAttachments);
    const host = inReader ? $("#results-composer") : route === "inbox" ? replyCard || $("#inbox-composer") : $("#overview-composer");
    if (form.parentElement !== host) host.append(form);
    $("#inbox-composer").hidden = form.parentElement !== $("#inbox-composer");
    $("#cancel-reply").hidden = !replyTarget;
    // An uncertain reply is abandoned with "Start new draft", which says what that risks.
    $("#cancel-reply").disabled = sending || !$("#new-message-draft").hidden;
    form.querySelector("button[type=submit]").textContent = replyTarget ? "Send reply" : "Send message";
    if (!replyTarget) $("#ask-title").textContent = "Ask or instruct";
    $("#reply-actions").hidden = !replyTarget;
    $("#reader-follow-up").hidden = Boolean(inReader);
    $("#send-attachment").hidden = !replyAttachments.length;
    $("#send-attachment").textContent = replyAttachments.length ? `Attached: ${replyAttachments.map((item) => item.name).join(", ")}` : "";
    updateActions();
  }
  function cancelReply() {
    if (sending || uncertainDraft()) return;
    resetComposer();
    $("#send-status").textContent = "";
  }
  // The Inbox's composer sits below every conversation; bring the owner to it.
  function newMessage() {
    if (replyTarget) cancelReply();
    $("#send-form").scrollIntoView({block: "center"});
    (replyTarget ? $("#send-body") : $("#send-recipients")).focus({preventScroll: true});
  }
  function instruct(role, text) {
    if (sending || uncertainDraft()) return;
    resetComposer();
    selectRecipient(role.employee_id);
    $("#send-subject").value = "Continue from your saved notes";
    $("#send-body").value = text;
    $("#send-status").textContent = "Suggested wording; edit it before you send. It goes to the founder as a normal message from you.";
    $("#send-body").focus();
  }
  const composerKey = () => replyTarget ? `firm-message:reply:${replyTarget}` : "firm-message:send";
  // Return the composer to a blank new message: no reply target, attachment or action choice.
  function resetComposer() {
    replyTarget = null;
    replyAttachments = [];
    replyAudience = [];
    $("#reply-action-options").replaceChildren();
    $("#send-form").classList.remove("reply-mode");
    $("#send-recipients").disabled = false;
    $("#send-subject").disabled = false;
    $("#send-subject").value = "";
    $("#send-body").value = "";
    $("#new-message-draft").hidden = true;
    placeComposer();
  }
  function beginNewDraft() {
    if (sending) return;
    forgetOperation(composerKey());
    resetComposer();
    $("#send-status").textContent = "The previous message may already have been sent; check the Inbox before repeating it.";
  }
  async function sendComposer() {
    if (!connected || sending) return;
    sending = true;
    const status = $("#send-status");
    try {
      updateActions(); placeComposer();
      const isReply = Boolean(replyTarget);
      const marksDone = replyMarksDone;
      const attached = replyAttachments.length > 0;
      const payload = isReply
        ? {message_id: replyTarget, body: $("#send-body").value, attachments: replyAttachments, action_recipients: selectedReplyActions()}
        : {
          recipients: [$("#send-recipients").value],
          subject: $("#send-subject").value.trim() || null,
          body: $("#send-body").value,
        };
      let result;
      try {
        result = await post(isReply ? "/api/messages/reply" : "/api/messages/send", payload, composerKey());
      } catch (error) {
        // The draft, its reply target and its attachment stay, so an unchanged
        // resubmission is the same operation and cannot send twice.
        const uncertain = !(error.status < 500);
        status.textContent = uncertain
          ? `${error.message} Your message is retained; submit it unchanged to retry safely.`
          : `${error.message} Your message is retained; correct it and submit again.`;
        $("#new-message-draft").hidden = !uncertain;
        notice(status.textContent, true);
        return;
      }
      resetComposer();
      if (result?.failed?.length) {
        status.textContent = result.queued?.length
          ? "Sent; unavailable recipients were skipped."
          : "Not delivered: recipient retired.";
        notice(status.textContent, !result.queued?.length);
      } else {
        status.textContent = isReply && marksDone ? "Sent. This message is marked done." : "Sent.";
        if (attached && route === "results") notice("Follow-up sent with the file attached. The delivering message is marked done.");
      }
    } finally {
      sending = false; placeComposer(); updateActions();
      await refresh(true);
    }
  }

  const context = {$, api, post, element, button, mutationButton, total, time, syncChildren, info, stamp, roleTitle, refresh, reply, instruct, placeComposer, sourceText, connected: () => connected, notice, rememberResult: (result) => results.remember(result)};
  const overview = createOverview(context);
  const inbox = createInbox(context);
  const team = createTeam(context);
  const results = createResults(context);
  const system = createSystem(context);
  async function navigate() {
    const hash = location.hash;
    const [requested, query] = hash.slice(1).split("?");
    const message = new URLSearchParams(query).get("message");
    const previous = route;
    route = ["overview", "inbox", "results", "team", "system"].includes(requested) ? requested : "overview";
    if (route !== previous) {
      notice();
      // A finished send's status stays behind; a reply or an unsent draft keeps its own.
      if (!replyTarget && $("#new-message-draft").hidden) $("#send-status").textContent = "";
    }
    if (route !== "results") results.close();
    for (const panel of document.querySelectorAll(".route")) panel.hidden = panel.id !== `route-${route}`;
    for (const a of document.querySelectorAll("#destinations a")) {
      if (a.hash === `#${route}`) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    }
    placeComposer();
    if (route === "results") results.open();
    if (route === "inbox" && message) inbox.openMessage();
    env.scrollTo(0, 0);
    await refresh(true);
    const decision = new URLSearchParams(query).get("decision");
    if (location.hash === hash && route === "inbox" && message && !inbox.revealMessage(message)) {
      notice("This message is outside the latest 200 messages in this Inbox view.");
    }
    if (location.hash === hash && route === "system" && decision && !system.revealDecision(decision)) {
      notice("This decision is no longer in the recent history.");
    }
  }
  async function refresh(force = false) {
    if (controller && !force) return;
    controller?.abort();
    const current = new env.AbortController(); controller = current;
    if (force) secondaryController?.abort();
    try {
      try {
        const data = await api("/api/snapshot", current.signal);
        if (current.signal.aborted) return;
        snapshot = data; connected = true; disconnectedAt = null;
        populateRecipients(data);
        const changed = firmStorageScope !== data.firm.console_scope;
        if (changed && firmStorageScope !== null && !sending) resetComposer();
        firmStorageScope = data.firm.console_scope;
        hostStorageScope = `${data.firm.console_scope}:${data.host_epoch}`;
        $("#firm-name").textContent = data.firm.firm_id;
        const count = needsYou(data).count;
        $("#decision-count").textContent = count; $("#decision-count").hidden = !count;
        $("#decision-count").setAttribute("aria-label", `${count} decisions waiting`);
        const unread = data.needs_you.owner_mail;
        $("#mail-count").textContent = `${unread} new`; $("#mail-count").hidden = !unread;
        document.title = pageTitle(`${data.firm.firm_id} · Firm console`, count);
        overview.update(data);
      } catch (error) {
        if (current.signal.aborted) return;
        connected = false; disconnectedAt ??= Date.now() / 1000; overview.render();
      }
      renderFreshness(); updateActions();
    } finally { if (controller === current) controller = null; }
    await refreshSecondary(force);
  }
  async function refreshSecondary(force) {
    if (secondaryController && !force) return;
    secondaryController?.abort();
    const current = new env.AbortController(); secondaryController = current;
    try {
      const jobs = [refreshControl(current.signal)];
      if (route === "overview") jobs.push(overview.refresh(current.signal));
      if (route === "inbox") jobs.push(inbox.refresh(current.signal, snapshot));
      if (route === "results") jobs.push(results.refresh(current.signal));
      if (snapshot && route === "team") jobs.push(team.update(snapshot, current.signal));
      if (snapshot && route === "system") jobs.push(system.update(snapshot, current.signal));
      const outcomes = await Promise.allSettled(jobs);
      if (current.signal.aborted) return;
      const failed = outcomes.find((outcome) => outcome.status === "rejected");
      if (failed) { notice(failed.reason.message, true); refreshNotice = true; } else if (refreshNotice) notice();
      renderFreshness(); updateActions();
    } finally { if (secondaryController === current) secondaryController = null; }
  }
  $("#refresh").addEventListener("click", () => void refresh(true));
  $("#new-message").addEventListener("click", newMessage);
  $("#send-form").addEventListener("submit", (event) => { event.preventDefault(); void sendComposer(); });
  $("#send-recipients").addEventListener("change", recipientLabel);
  $("#new-message-draft").addEventListener("click", beginNewDraft);
  $("#cancel-reply").addEventListener("click", cancelReply);
  for (const action of Object.keys(controls)) {
    const id = {stop: "stop-firm", "force-stop": "force-stop-firm", resume: "resume-firm", close: "close-firm"}[action];
    $(`#${id}`).dataset.control = action;
    $(`#${id}`).title = controls[action][1];
    $(`#${id}`).append(element("span", "control-explanation", controls[action][1]));
    $(`#${id}`).addEventListener("click", () => confirmControl(action));
  }
  $("#control-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const node = $("#confirm-control"); node.dataset.busy = "true"; updateActions();
    try { await runControl(pendingControl); } catch (error) { notice(error.message, true); }
    finally { delete node.dataset.busy; updateActions(); }
  });
  $("#cancel-control").addEventListener("click", () => $("#control-dialog").close());
  $("#control-dialog").addEventListener("close", () => $("#firm-menu summary").focus());

  // The Firm menu is a disclosure; close it like a menu, on a click outside or on Escape.
  const onMenuClick = (event) => { if ($("#firm-menu").open && !$("#firm-menu").contains(event.target)) $("#firm-menu").open = false; };
  const onMenuKey = (event) => {
    if (event.key !== "Escape" || !$("#firm-menu").open) return;
    $("#firm-menu").open = false;
    $("#firm-menu summary").focus();
  };
  const onHashChange = () => navigate();
  const timers = [];
  return {
    // Follow hash navigation, poll the snapshot every 3 seconds and re-render ages every second.
    start() {
      env.addEventListener("hashchange", onHashChange);
      document.addEventListener("click", onMenuClick);
      document.addEventListener("keydown", onMenuKey);
      timers.push(env.setInterval(() => { void refresh(); }, 3000), env.setInterval(renderFreshness, 1000));
      return navigate();
    },
    stop() {
      env.removeEventListener("hashchange", onHashChange);
      document.removeEventListener("click", onMenuClick);
      document.removeEventListener("keydown", onMenuKey);
      for (const timer of timers.splice(0)) env.clearInterval(timer);
      controller?.abort(); secondaryController?.abort();
    },
    navigate,
    refresh,
    state: () => ({route, connected, replyTarget, sending}),
  };
}

// The page boots itself. A test or embedding host sets __FIRM_WEB_CONSOLE_MANUAL_BOOT__
// and calls createApp with its own env instead.
if (typeof window !== "undefined" && typeof document !== "undefined"
  && !globalThis.__FIRM_WEB_CONSOLE_MANUAL_BOOT__ && document.querySelector("#send-form")) {
  await createApp(globalThis).start();
}
