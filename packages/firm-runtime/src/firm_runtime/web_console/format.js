// Display formatting shared by the console panels and the analysis views.
export function machineName(name) {
  return {host: "This Mac (host)", linux: "Linux VM", mac: "Mac VM"}[name] || name;
}
// A value that was not reported is Unavailable; a cell that does not apply is "—";
// an empty set is None; Unknown is kept for unknown identities and states.
export const seconds = (value) => value == null ? "Unavailable" : value < 60 ? `${Math.round(value)}s`
  : value < 3600 ? `${Math.floor(value / 60)}m ${Math.round(value % 60)}s` : `${Math.floor(value / 3600)}h ${Math.floor(value % 3600 / 60)}m`;
export const bytes = (value) => value == null ? "Unavailable" : value >= 1073741824
  ? `${(value / 1073741824).toFixed(1)} GiB` : value >= 1048576 ? `${Math.round(value / 1048576)} MiB`
    : value >= 1024 ? `${Math.round(value / 1024)} KiB` : `${value} B`;
export const number = (value) => value == null ? "Unavailable" : Number(value).toLocaleString();
// A line of [label, value] measurements: the reported ones, then the missing ones named once.
export function measurements(items) {
  const reported = items.filter(([, value]) => value != null).map(([label, value]) => `${label} ${number(value)}`);
  const missing = items.filter(([, value]) => value == null).map(([label]) => label);
  return [...reported, ...(missing.length ? [`${reported.length ? "unavailable" : "Unavailable"}: ${missing.join(", ")}`] : [])].join(" · ");
}
const validTime = (value) => typeof value === "number" && Number.isFinite(value);
export function age(timestamp, now = Date.now() / 1000) {
  if (!validTime(timestamp) || !validTime(now)) return "Unavailable";
  const elapsed = Math.max(0, Math.floor(now - timestamp));
  if (elapsed < 60) return `${elapsed} s ago`;
  if (elapsed < 3600) return `${Math.floor(elapsed / 60)} min ago`;
  if (elapsed < 86400) return `${Math.floor(elapsed / 3600)} h ago`;
  return `${Math.floor(elapsed / 86400)} d ago`;
}
export function clockTime(timestamp) {
  return validTime(timestamp) ? new Date(timestamp * 1000).toLocaleTimeString(undefined,
    {hour: "2-digit", minute: "2-digit", hourCycle: "h23"}) : "Unavailable";
}

export function time(timestamp, now = Date.now() / 1000) {
  if (!validTime(timestamp) || !validTime(now)) return "Unavailable";
  const date = new Date(timestamp * 1000);
  return date.toDateString() === new Date(now * 1000).toDateString()
    ? clockTime(timestamp) : `${date.toLocaleDateString()} ${clockTime(timestamp)}`;
}

// Why an authentication hold is open. Signing in again repairs only the last of these.
export function authCause(incident) {
  return {organization: "is blocked by its organization", account: "is on hold at the provider"}[incident?.repair] || "can't sign in";
}

export function authLabel(incident) {
  return {organization: "Blocked by its organization", account: "On hold at the provider"}[incident?.repair] || "Can't sign in";
}

// What an authentication hold's card tells the owner. Signing in again is the repair
// unless the recorded cause rules it out; the command is then only the way to switch accounts.
export function authRecovery(incident) {
  const signIn = (incident?.repair || "sign_in") === "sign_in";
  return {
    guidance: incident?.guidance || "Sign in again, then resume work.",
    command: incident?.login_command || null,
    commandNote: `${signIn ? "Sign in with this command, then resume work." : "This command signs in to the account."} Credentials stay on your computer and never pass through this page.`,
    button: signIn ? "I've signed in again · resume work" : "Resume work",
  };
}

export function incidentTitle(incident) {
  const subject = `${incident.scope === "profile" ? "Profile" : "Account"} ${incident.dependency}`;
  const cause = {auth: authCause(incident), config: "has a configuration problem", quota: "has an allowance hold", outage: "has an outage hold"}[incident.kind] || "has an execution hold";
  return `${subject} ${cause}`;
}

export function vmState(state) {
  return {running: "Running", stopped: "Stopped", starting: "Starting", stopping: "Stopping", failed: "Failed", unknown: "Unknown", not_configured: "Not configured"}[state] || (state ? codeLabel(state) : "Unknown");
}

export function runtimeState(state) {
  return {running: "Accepting work", stopped: "Stopped", draining: "Stopping after current work", stopping: "Force stopping"}[state] || (state ? codeLabel(state) : "Unknown");
}

// An incident's kind as a short state label, the same on the Overview and in System.
export function incidentKindLabel(incident) {
  return {auth: authLabel(incident), config: "Configuration needs repair", quota: "Allowance hold", outage: "Outage hold"}[incident.kind] || codeLabel(incident.kind);
}

export function incidentStatus(incident) {
  if (!incident || incident.status === null) return "Status unavailable";
  if (validTime(incident.resolved_at)) {
    const duration = validTime(incident.created_at)
      ? ` · paused ${Math.floor(Math.max(0, incident.resolved_at - incident.created_at) / 60)} min` : "";
    return `Resolved ${time(incident.resolved_at)}${incident.resolved_by === "owner" ? " · cleared by you" : ""}${duration}`;
  }
  return validTime(incident.until_at) ? `Paused until ${time(incident.until_at)}` : "Paused · needs attention";
}

// The owner approves or declines; a request is Pending, Approved, Declined or Withdrawn.
export function decisionState(status) {
  return {pending: "Pending", granted: "Approved", denied: "Declined", withdrawn: "Withdrawn"}[status] || codeLabel(status);
}
export function decisionStatus(request) {
  const status = decisionState(request.status);
  const who = request.decided_by === "owner" ? " · by you" : request.decided_by === "runtime" ? " · by the runtime" : "";
  return `${status} ${time(request.decided_at)}${who}`;
}

// Only recorded conversation/regarding links associate mail. Never match prose or subjects.
export function inboxGroups(messages, decisions = []) {
  const groups = new Map();
  const requestGroups = new Map();
  const ensure = (key, type) => {
    if (!groups.has(key)) groups.set(key, {key, type, messages: [], decisions: [], activity: 0});
    return groups.get(key);
  };
  for (const message of messages) {
    const incident = message.author.employee_id === "runtime" && message.regarding?.kind === "incident";
    const key = incident ? `incident:${message.regarding.id}` : `conversation:${message.conversation_id || message.message_id}`;
    const group = ensure(key, incident ? "incident" : "conversation");
    group.messages.push(message);
    group.activity = Math.max(group.activity, message.created_at);
    if (message.regarding?.kind === "request") requestGroups.set(message.regarding.id, key);
  }
  for (const decision of decisions) {
    const key = requestGroups.get(decision.request_id) || `decision:${decision.request_id}`;
    const group = ensure(key, "decision");
    group.decisions.push(decision);
    group.activity = Math.max(group.activity, decision.decided_at ?? 0);
  }
  // A thread reads oldest first; groups themselves are ordered by newest activity.
  for (const group of groups.values()) group.messages.sort((a, b) => a.created_at - b.created_at || a.sequence - b.sequence);
  return [...groups.values()].sort((a, b) => b.activity - a.activity || a.key.localeCompare(b.key));
}

export function inboxWindow(ownerMessages, roleMessages = [], limit = 200) {
  const merged = new Map(ownerMessages.map((message) => [message.message_id, message]));
  for (const message of roleMessages) {
    if (!message.recipients.some((recipient) => recipient.employee_id === "owner") && !merged.has(message.message_id)) {
      merged.set(message.message_id, message);
    }
  }
  return [...merged.values()].sort((a, b) => b.sequence - a.sequence).slice(0, limit);
}

// Only decisions enter the Overview badge and tab title. Owner mail has its own badge.
export function needsYou(snapshot) {
  const requests = (snapshot?.needs_you?.requests || [])
    .filter((item) => item.status == null || item.status === "pending")
    .map((item) => ({...item, type: "request"}));
  const incidents = (snapshot?.accounts?.incidents || [])
    .filter((item) => item.resolved_at == null && item.until_at == null)
    .map((item) => ({...item, type: "incident"}));
  const items = [...requests, ...incidents];
  return {count: items.length, items};
}
export const pageTitle = (base, count) => count > 0 ? `(${count}) ${base}` : base;

// Roles. A role known only by id or address is resolved from the snapshot's readiness
// rows, then its roles; what is given fills in only what the lookup does not find. Only the
// role's naming fields come back, so a change in its readiness never looks like a new role.
// An exact employee id wins; an address reused after a retirement names the active holder.
export function findRole(snapshot, role = {}) {
  const rows = snapshot?.readiness?.rows || [];
  const roles = snapshot?.roles || [];
  const byId = (r) => role.employee_id && r.employee_id === role.employee_id;
  const byAddress = (r) => role.address && r.address === role.address;
  const active = (match) => (r) => match(r) && !isRetiredRole(r);
  const found = rows.find(byId) || roles.find(byId)
    || rows.find(active(byAddress)) || roles.find(active(byAddress))
    || rows.find(byAddress) || roles.find(byAddress) || {};
  const pick = (key) => found[key] || role[key] || undefined;
  // Only the stable fact of retirement is carried, not live activity, so a role's readiness
  // changing never looks like a change to a record that names it.
  const retired = isRetiredRole(found) || isRetiredRole(role) ? {employment: "retired"} : {};
  return {...Object.fromEntries(["employee_id", "address", "identity"]
    .map((key) => [key, pick(key)]).filter(([, value]) => value)), ...retired};
}
// A retired role keeps its path, marked, so a reused address is not mistaken for its new holder.
// A name that was only its path is dropped, so the path is not shown twice.
export function retiredTitle(role) {
  if (!isRetiredRole(role) || !role.address) return role;
  const identity = role.identity && role.identity !== role.address ? role.identity : undefined;
  const {identity: _unused, ...rest} = role;
  return {...rest, ...(identity ? {identity} : {}), address: `${role.address} [retired]`};
}
// A role mentioned in text is named by its address path.
export const roleHandle = (role) => role?.address || "Unknown";
// A role's friendly name, or its path when it has none.
export const roleName = (role) => role?.identity || roleHandle(role);

const reasonsOf = (row) => row.reasons?.length ? row.reasons : [row.primary_reason || "unknown"];
const working = (row) => ["admitted", "running"].includes(row.activity)
  || reasonsOf(row).some((reason) => ["admitted", "running"].includes(reason));
const activeRows = (snapshot) => (snapshot?.readiness?.rows || [])
  .filter((row) => row.activity !== "retired" && !reasonsOf(row).includes("retired"));
const workIds = (snapshot) => new Set([
  ...(snapshot?.active || []).filter((item) => ["admitted", "running"].includes(item.state)).map((item) => item.employee_id),
  ...activeRows(snapshot).filter(working).map((row) => row.employee_id),
]);
function blockingDecisions(row, snapshot) {
  return needsYou(snapshot).items.filter((decision) => (row.blockers || []).some((blocker) =>
    decision.type === "request" ? blocker.request_ids?.includes(decision.request_id)
      : blocker.incident_id === decision.incident_id && !blocker.alternative_account_usable));
}
const ownerHolds = new Set(["refusal", "attempts_exhausted", "temporary_exhausted", "owner_paused"]);
function indefiniteHold(row, snapshot) {
  const reasons = reasonsOf(row);
  // A reminder does not lift an indefinite role hold. next_check_at is not its end.
  const ownerHold = reasons.find((reason) => ownerHolds.has(reason));
  if (ownerHold) return ownerHold;
  const selection = reasons.find((reason) => ["level_pending", "guidance_pending"].includes(reason));
  if (selection && !(row.blockers || []).some((blocker) => validTime(blocker.retry_at))) return selection;
  const incidents = (snapshot?.accounts?.incidents || []).filter((item) =>
    (row.blockers || []).some((blocker) => blocker.incident_id === item.incident_id && !blocker.alternative_account_usable));
  // A timed outage cannot explain away a separately reported configuration hold.
  return ["account_config_hold", "profile_config_hold"].find((reason) => reasons.includes(reason)
    && !incidents.some((incident) => reason === `${incident.scope}_config_hold` && incident.kind === "config"));
}

// The earliest check any active role is waiting for, which "Waiting until …" names.
export function waitingUntil(snapshot) {
  const deadlines = activeRows(snapshot).map((row) => row.next_check_at).filter(validTime);
  return deadlines.length ? Math.min(...deadlines) : null;
}

// This is the plan's ordered ladder. Firm state never stands in for role activity.
export function statusHeadline(snapshot, connected = true) {
  if (!connected) return "Can't reach the firm";
  const state = snapshot?.firm?.state;
  if (["stopped", "draining", "stopping"].includes(state)) return runtimeState(state);
  if (workIds(snapshot).size) return "Working";
  if (!Array.isArray(snapshot?.readiness?.rows)) return "Status unknown";
  const rows = activeRows(snapshot);
  if (rows.some((row) => reasonsOf(row).some((reason) => ["ready", "firm_capacity", "reminder_due"].includes(reason)))) return "Starting work";
  if (rows.some((row) => blockingDecisions(row, snapshot).length)) return "Waiting on you";
  if (rows.some((row) => indefiniteHold(row, snapshot))) return "Held";
  if (rows.some((row) => reasonsOf(row).includes("idle_inbox_review_available")
    && reasonsOf(row).every((reason) => ["idle_inbox_review_available", "scheduled_wake", "pending_mail_no_wake"].includes(reason)))) return "Mail awaiting idle review";
  const until = waitingUntil(snapshot);
  if (until != null) return `Waiting until ${clockTime(until)}`;
  if (rows.length && rows.every((row) => reasonsOf(row).every((reason) => ["idle_no_wake", "pending_mail_no_wake"].includes(reason)))) return "Idle, nothing scheduled";
  return "Not working";
}

export function filePreviewable(name, size = 0) {
  return /\.(html|md|markdown|txt)$/i.test(name) && size <= 2 * 1024 * 1024;
}

export function resultHref(result) {
  const params = new URLSearchParams({path: result.path, name: result.name});
  if (result.message_id) params.set("message", result.message_id);
  return `#results?${params}`;
}

export function fileFolder(path) {
  return path.split("/").map((part, index) => index === 0 && part === "shared" ? "Shared deliverables" : part).join(" › ");
}

export function fileDeliveries(results, file) {
  return results.filter((item) => item.path === file.path && item.name === file.name);
}

export function fileReplyMatches(file, messageId, attachments) {
  return file.message_id === messageId && attachments.length === 1
    && file.path === attachments[0].path && file.name === attachments[0].name;
}

// A proxy error page or a cut-off body is not JSON; callers report the HTTP status instead.
export async function parseJsonSafe(response) {
  try { return await response.json(); } catch { return null; }
}

// Resubmitting the exact same request reuses its operation key, so the server replays its
// recorded receipt instead of acting twice. Any change to the request is a new operation.
export function operationFor(saved, body, fresh) {
  return saved && JSON.stringify(saved.payloadJson) === JSON.stringify(body) ? saved.operation_id : fresh();
}

export function firmMenuLabel(state) {
  return `Firm: ${runtimeState(state).toLowerCase()}`;
}

const phrases = {
  ready: "Starting soon",
  firm_capacity: "Queued for a slot",
  account_capacity: "Queued for an account slot",
  reminder_due: "Reminder due · starting soon",
  owner_paused: "Paused by you",
  idle_no_wake: "Idle · nothing scheduled",
  pending_mail_no_wake: "Mail waiting, already offered",
  idle_inbox_review_available: "Mail waiting for idle review",
  refusal: "Held · work refused",
  attempts_exhausted: "Held · retry attempts exhausted",
  temporary_exhausted: "Held · temporary work periods exhausted",
  level_pending: "Waiting for role routing",
  guidance_pending: "Waiting for role guidance",
  exit_pending: "Finishing current work",
  retired: "Retired",
  firm_stopped: "Firm stopped",
  firm_draining: "Stopping after current work",
  firm_stopping: "Force stopping",
  infrastructure_not_ready: "Waiting for the VM",
  account_config_hold: "Paused · account configuration needs repair",
  profile_config_hold: "Paused · profile configuration needs repair",
  account_quota_hold: "Paused · account allowance exhausted",
  profile_quota_hold: "Paused · model allowance exhausted",
  account_hold: "Paused · account hold",
  profile_hold: "Paused · profile hold",
  pinned_dependency: "Paused · execution dependency held",
};
const requestKinds = {network_host: "website access", github_repository: "repository request", mac_station: "Mac station"};
// A role's readiness as [phrase, the one time the phrase names or null].
function readiness(row, snapshot, now) {
  if (!row) return ["Readiness unavailable", null];
  if (working(row)) {
    const activation = (snapshot?.roles || []).find((role) => role.employee_id === row.employee_id)?.activation;
    const started = validTime(activation?.started_at) ? activation.started_at : null;
    return [`Working${started != null ? ` · ${age(started, now).replace(/ ago$/, "")}` : ""}`, started];
  }
  const reasons = reasonsOf(row);
  const decisions = blockingDecisions(row, snapshot);
  const request = decisions.find((item) => item.type === "request");
  if (request && reasons.includes("owner_request_pending")) return [`Waiting on you · ${requestKinds[request.kind] || humanise(request.kind)}`, null];
  const hold = indefiniteHold(row, snapshot);
  if (hold) return [phrases[hold], null];
  const incident = (snapshot?.accounts?.incidents || []).find((item) =>
    (row.blockers || []).some((blocker) => blocker.incident_id === item.incident_id && !blocker.alternative_account_usable));
  if (incident && reasons.some((reason) => reason.includes("hold") || reason === "pinned_dependency")) {
    if (validTime(incident.until_at)) return [`Paused · ${incident.dependency} until ${clockTime(incident.until_at)}`, incident.until_at];
    const cause = {auth: authCause(incident), config: "configuration needs repair", quota: "allowance exhausted", outage: "outage hold"}[incident.kind] || humanise(incident.kind);
    return [`Paused · ${incident.dependency} ${cause}`, null];
  }
  // Readiness can list idle mail before the account hold that prevents its next work.
  const reason = reasons.find((code) => !["idle_no_wake", "pending_mail_no_wake", "scheduled_wake", "idle_inbox_review_available"].includes(code)) || reasons[0];
  if (reason === "scheduled_wake") return [`Idle · next check ${clockTime(row.next_check_at)}`, row.next_check_at];
  if (reason === "retry_wait") {
    const at = (row.blockers || []).find((blocker) => validTime(blocker.retry_at))?.retry_at ?? row.next_check_at;
    return [`Retrying at ${clockTime(at)}`, at];
  }
  if (reason === "owner_request_pending") return ["Waiting on you · request pending", null];
  return [codeLabel(reason), null];
}
export const readinessPhrase = (row, snapshot, now = Date.now() / 1000) => readiness(row, snapshot, now)[0];
// The time a readiness phrase names (a next check, a retry, a hold's end, a start), if any.
export const readinessTime = (row, snapshot) => readiness(row, snapshot, Date.now() / 1000)[1];

// A code made readable for text: "owner_review" reads "owner review".
export const humanise = (code) => String(code ?? "").replaceAll("_", " ");
// Any code that reaches the screen as a label: its readiness phrase if it has one, or the
// code made readable and capitalised, never the raw code.
export function codeLabel(code) {
  const text = phrases[code] || humanise(code);
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function statusSentence(snapshot, connected = true) {
  const headline = statusHeadline(snapshot, connected);
  if (!connected) return "Showing what was true at the last successful sample; it may have changed. Buttons that change the firm are off until the connection returns.";
  if (headline === "Status unknown") return "Readiness is unavailable. The firm's current work status is unknown.";
  const rows = activeRows(snapshot);
  const ids = workIds(snapshot);
  const count = `${ids.size} of ${Math.max(rows.length, ids.size)} roles are working now.`;
  // The Linux VM fact sits directly below this sentence, so the sentence explains instead.
  if (headline === "Stopped") return "The firm is not accepting work. Resume it from the Firm menu.";
  if (headline === "Stopping after current work") return `${count} The VMs shut down when current work exits.`;
  if (headline === "Force stopping") return `${count} Active work is being interrupted.`;
  if (headline === "Mail awaiting idle review") return "Previously unoffered mail can receive a review when no ordinary work is runnable and no role is working.";
  if (headline === "Idle, nothing scheduled") return "No role is working and none has a wake scheduled. Nothing happens until someone sends work. This does not mean the mandate is finished.";
  if (headline === "Not working") return rows.length
    ? rows.map((row) => `${roleHandle(row)}: ${reasonsOf(row).map(codeLabel).join(", ")}`).join(". ") + "."
    : "No active roles have readiness observations.";
  const exceptions = rows.filter((row) => !ids.has(row.employee_id));
  // Put the hold or decision responsible for the headline before incidental idle roles.
  exceptions.sort((a, b) => Number(Boolean(blockingDecisions(b, snapshot).length || indefiniteHold(b, snapshot)))
    - Number(Boolean(blockingDecisions(a, snapshot).length || indefiniteHold(a, snapshot))));
  return [count, ...exceptions.slice(0, 2).map((row) => {
    if (blockingDecisions(row, snapshot).length) return `${roleHandle(row)} is waiting on your decision.`;
    return `${roleHandle(row)}: ${readinessPhrase(row, snapshot)}.`;
  })].join(" ");
}
export function subscriptionQuotaDetail(quota, formatTime = time, formatAge = age) {
  if (quota.state === "unsupported") return "Subscription quota is not reported for experimental AGY.";
  if (quota.unavailable_stream) {
    const stream = quota.unavailable_stream;
    return `Last recorded allowance · ${quota.source} · observed ${formatTime(quota.observed_at)} · ${formatAge(quota.observed_at)}${quota.checked_at != null ? ` · checked ${formatTime(quota.checked_at)}` : ""}. The latest execution stream contained no usable subscription allowance reading: ${stream.source} · observed ${formatTime(stream.observed_at)}.${quota.error ? " Latest refresh unavailable." : ""}`;
  }
  if (quota.state === "unavailable" && quota.observed_at != null && !quota.polled) {
    return `The latest execution stream contained no usable subscription allowance reading. ${quota.source} · observed ${formatTime(quota.observed_at)}.`;
  }
  if (quota.capability?.poll === "unsupported_auth" && quota.observed_at == null) {
    return "This login does not support subscription polling.";
  }
  if (quota.state === "awaiting_stream") return "This login uses execution streams for subscription allowance. Allowance appears after a role runs.";
  if (quota.observed_at == null) return quota.state === "loading" ? "Checking subscription allowance…" : "Subscription allowance unavailable; will retry.";
  if (quota.state === "stale" || quota.error) {
    return `Stale quota reading · observed ${formatTime(quota.observed_at)}${quota.checked_at != null ? ` · checked ${formatTime(quota.checked_at)}` : ""}${quota.error ? " · latest refresh unavailable" : ""}`;
  }
  return "";
}

export function isRetiredRole(role) {
  return Boolean(role && (role.activity === "retired" || role.employment === "retired"));
}

// Derive each reply's complete audience and independent action defaults.
export function replyActionSelection(audience, selected = null) {
  const recipients = [...new Map(
    audience
      .filter((person) => person.employee_id !== "owner" && person.employment !== "retired")
      .map((person) => [person.employee_id || person.reference, person])
  ).values()];
  return {recipients, selected: selected ?? (recipients.length === 1
    ? [recipients[0].employee_id || recipients[0].reference] : [])};
}
export function recipientDesignation(person) {
  return person.action_required === true ? "Action" : person.action_required === false ? "FYI" : "";
}

// Mail without a subject is titled by its first line, which for an Operations notice is its title.
export function mailTitle(message) {
  const firstLine = (message.body || "").split("\n").map((line) => line.trim()).find(Boolean) || "";
  return message.subject || message.preview || firstLine.slice(0, 80) || "No subject";
}
// The mandate's first sentence, as a one-line statement of the firm's mission. Headings
// are skipped; a sentence longer than the limit is cut with an ellipsis.
export function missionSentence(text, limit = 160) {
  const lines = text.split("\n").map((line) => line.trim()).filter(Boolean);
  const line = lines.find((item) => !item.startsWith("#")) || lines[0]?.replace(/^#+\s*/, "") || "";
  const end = line.search(/[.!?](\s|$)/);
  const sentence = end === -1 ? line : line.slice(0, end + 1);
  return sentence.length > limit ? `${sentence.slice(0, limit - 1).trimEnd()}…` : sentence;
}
export function mailText(message) {
  const label = "Context summary generated by Operations at the sender’s request; not an Operations instruction or the sender’s words:";
  return (message.summary ? label + "\n" + message.summary + "\nEnd of generated context. The sender's introduction follows.\n\n" : "") + message.body;
}

export function ownerMailState(message) {
  if (message.owner_delivery) {
    return {pending: "New", read: "Read", dismissed: "Done"}[message.owner_delivery.disposition] || message.owner_delivery.disposition;
  }
  return message.author.employee_id === "owner" ? "Sent" : "Between roles";
}
