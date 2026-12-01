import {authRecovery, incidentKindLabel, incidentTitle, vmState, runtimeState, needsYou, readinessPhrase, readinessTime, statusHeadline, statusSentence, waitingUntil, mailTitle, missionSentence, findRole, humanise, roleHandle, roleName} from "./format.js";
import {resultCard} from "./results.js";
import {exactTime} from "./dom.js";

export const founderTemplate = "Continue the work from your saved notes.";

export function createOverview({$, api, post, element, button, mutationButton, refresh, instruct, sourceText, connected, notice, syncChildren, info, stamp, roleTitle, rememberResult}) {
  let snapshot = null;
  let requestPage = {pending: [], recent: []};
  let incidents = {open: [], recent: []};
  const mailLimit = 10;
  let mail = null;
  let network = null;
  let resultsSignature = null;
  let mandateKey = null;
  const cards = new Map();
  const mailRows = new Map();
  const founder = () => snapshot?.roles.find((role) => role.address === "founder");
  const role = (person) => findRole(snapshot, {employee_id: person.employee_id, address: person.address});

  function requestCard(request) {
    // The heading and its prose use the friendly name; the meta line carries the path.
    const asker = role(request);
    const who = roleName(asker);
    const resource = request.resource || request.repository || request.station || request.kind;
    const kind = {network_host: "website access", github_repository: "GitHub repository", mac_station: "Mac station"}[request.kind] || "request";
    const card = element("article", "request-card decision-card");
    card.dataset.requestId = request.request_id;
    const eyebrow = element("p", "eyebrow", `Decision · ${kind}`);
    eyebrow.append(info(`Request: ${request.request_id} · Kind: ${request.kind}`, "Request details"));
    card.append(eyebrow, element("h3", "", `${who} asks for ${resource}`));
    // When the name is the path, the heading already shows it.
    const asked = element("p", "role-meta", who === roleHandle(asker) ? "Asked " : `${roleHandle(asker)} · asked `);
    asked.append(stamp(request.created_at, "age")); card.append(asked);
    card.append(element("p", "", `Their reason, in their words: “${request.purpose || "No purpose given."}”`));
    const causes = {
      network_host_not_allowed: "the site is not on this firm's approved list",
      github_owner_revoked: "you previously revoked this repository access",
      github_not_this_firm: "the repository is outside this firm's existing access",
      github_auto_create_off: "automatic repository creation is off",
      github_limit_reached: "the firm's automatic repository limit was reached",
      mac_needs_recovery: "the Mac station needs recovery",
      mac_not_enrolled: "the Mac station is not enrolled",
      mac_session_not_ready: "the Mac session is not ready",
    };
    card.append(element("p", "role-meta", `Waiting because ${causes[request.cause] || (request.cause ? humanise(request.cause) : "this request needs your approval")}.`));
    const consequences = element("div", "consequences");
    const allow = request.kind === "network_host" ? `Every role in this firm can reach ${resource} until you revoke it. ${who} is told and can try again.`
      : request.kind === "github_repository" ? request.create
        ? `Firm creates ${resource} in your configured organization and gives ${who} write access.`
        : `${who} gets access to ${resource}.`
      : request.kind === "mac_station" ? "The Mac station is marked ready and current requests for it are answered."
        : `The requested service for ${resource} is authorized.`;
    const decline = request.kind === "network_host" ? `${who} is told your reason and carries on without the site.`
      : request.kind === "github_repository" ? `${who} is told your reason and continues without this repository access.`
        : request.kind === "mac_station" ? `${who} is told your reason; this request will not make the station available.`
          : `${who} is told your reason and this request is declined.`;
    for (const [title, text] of [["If you approve", allow], ["If you decline", decline]]) {
      const box = element("div", "consequence"); box.append(element("strong", "", title), element("p", "", text)); consequences.append(box);
    }
    card.append(consequences);
    if (request.kind === "network_host") card.append(element("p", "role-meta", "Approving a site permits any traffic to it, uploads included. It does not authorize sign-ups, purchases, outreach or sharing private data; those still need your approval."));
    const controls = element("div", "owner-controls");
    const approve = request.kind === "network_host" ? `Approve ${resource}` : request.kind === "github_repository" && request.create ? "Approve and create" : "Approve";
    controls.append(mutationButton(approve, async () => {
      await post("/api/requests/decide", {request_id: request.request_id, action: "grant"}, `firm-request:${request.request_id}:grant`);
      notice(`Approved ${resource}.`); await refresh(true);
    }, "primary"));
    const form = element("form", "deny-form"); form.hidden = true;
    const label = element("label", "", `Your reason (${who} will see this)`);
    const reason = element("textarea"); reason.required = true; reason.rows = 3;
    label.append(reason);
    const submit = element("button", "", "Decline request"); submit.type = "submit"; submit.dataset.mutation = "";
    form.append(label, element("p", "role-meta", "A reason is required. Your decision and reason are kept in the decision history."), submit,
      button("Keep it pending", () => { form.hidden = true; }));
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!reason.value.trim()) { reason.setCustomValidity("Give a reason for declining."); reason.reportValidity(); return; }
      submit.dataset.busy = "true"; submit.disabled = true;
      try {
        await post("/api/requests/decide", {request_id: request.request_id, action: "deny", reason: reason.value.trim()}, `firm-request:${request.request_id}:deny`);
        notice(`Declined ${resource}.`); await refresh(true);
      } catch (error) { notice(error.message, true); }
      finally { delete submit.dataset.busy; submit.disabled = !connected(); }
    });
    reason.addEventListener("input", () => reason.setCustomValidity(""));
    controls.append(mutationButton("Decline…", () => { form.hidden = false; reason.focus(); }));
    card.append(controls, form);
    return card;
  }

  function incidentCard(incident) {
    const card = element("article", "incident-card decision-card");
    card.dataset.incidentId = incident.incident_id;
    const eyebrow = element("p", "eyebrow", "Needs your decision");
    eyebrow.append(info(`Incident: ${incident.incident_id} · Kind: ${incident.kind}${incident.code ? ` · Code: ${incident.code}` : ""}`, "Incident details"));
    card.append(eyebrow, element("h3", "", incidentTitle(incident)));
    const opened = element("p", "role-meta", "Opened ");
    opened.append(stamp(incident.created_at, "age")); card.append(opened);
    const blocked = (incidents.open.find((item) => item.incident_id === incident.incident_id)?.blocked_roles || []).map(roleHandle);
    card.append(element("p", "", blocked.length ? `Waiting on it: ${blocked.join(", ")}. Their conversations are kept.` : "Work that needs this dependency is paused."));
    const recovery = incident.kind === "auth" ? authRecovery(incident) : null;
    if (recovery) {
      card.append(element("p", "", recovery.guidance));
      if (recovery.command) {
        const command = recovery.command;
        card.append(element("p", "", recovery.commandNote));
        const line = element("div", "command-line"); line.append(element("code", "", command), button("Copy", async () => { await navigator.clipboard.writeText(command); notice("Command copied."); })); card.append(line);
      } else card.append(element("p", "", `Check the credentials configured for ${incident.scope} ${incident.dependency}.`));
    } else if (incident.kind === "config") {
      card.append(element("p", "", `Fix the entry for ${incident.scope} ${incident.dependency} in the firm's configuration, then resume work.`));
    } else if (["quota", "outage"].includes(incident.kind)) {
      card.append(element("p", "", "This hold has no end time. Resume work when you are ready to lift it."));
    } else card.append(element("p", "", `Resolve the ${incident.kind} hold on ${incident.dependency}, then resume work.`));
    card.append(mutationButton(recovery ? recovery.button : "Resume work", async () => {
      await post("/api/incidents/clear", {incident_id: incident.incident_id}, `firm-incident:${incident.incident_id}:clear`);
      await refresh(true);
    }, "primary"));
    card.append(element("p", "role-meta", incident.kind === "auth"
      ? "This clears the hold. The next work period on this account shows whether the provider accepts it; a new failure brings the card back."
      : "This clears the hold. A new failure brings the card back."));
    return card;
  }

  function renderDecisions() {
    const items = needsYou(snapshot).items;
    const nodes = items.map((item) => {
      const id = item.request_id || item.incident_id;
      const detail = item.type === "request" ? requestPage.pending.find((r) => r.request_id === id) || item : item;
      // Keep the denial form and its draft mounted across polls of the same request.
      const account = snapshot.accounts.accounts.find((a) => a.account_id === item.dependency);
      const blocked = incidents.open.find((i) => i.incident_id === id)?.blocked_roles;
      const signature = JSON.stringify({...detail, age_seconds: undefined,
        role: role(item),
        auth: account ? [account.auth_file, account.default_auth_file, account.provider] : null, blocked});
      if (cards.get(id)?.signature !== signature) cards.set(id, {signature, node: item.type === "request" ? requestCard(detail) : incidentCard(detail)});
      return cards.get(id).node;
    });
    for (const id of cards.keys()) if (!items.some((item) => (item.request_id || item.incident_id) === id)) cards.delete(id);
    if (!nodes.length) nodes.push(element("p", "empty-state", "Nothing needs your decision."));
    for (const incident of incidents.recent.filter((item) => item.resolved_by === "owner" && item.until_at == null).slice(0, 5)) {
      if (snapshot.accounts.incidents.some((item) => item.scope === incident.scope && item.dependency === incident.dependency)) continue;
      const card = element("article", "recovery-card");
      const cleared = element("strong", "", "Hold cleared at ");
      cleared.append(stamp(incident.resolved_at), ` · ${incident.dependency}`);
      card.append(cleared);
      const account = incident.scope === "account" && snapshot.accounts.accounts.find((item) => item.account_id === incident.dependency);
      if (account?.last_started_at != null && account.last_started_at >= incident.resolved_at) {
        const started = element("p", "", `Work started on ${incident.dependency} at `);
        started.append(stamp(account.last_started_at));
        card.append(started);
      } else if (account) card.append(element("p", "", `Waiting for the next work period on ${incident.dependency}.`));
      nodes.push(card);
    }
    // Reorder existing cards without replacing focused controls.
    syncChildren($("#decision-list"), nodes);
  }

  // One line per new message, newest first; Reply and Mark done live in the Inbox.
  function renderMail() {
    const nodes = (mail || []).map((message) => {
      if (!mailRows.has(message.message_id)) {
        const link = element("a", "mail-line");
        link.href = `#inbox?message=${encodeURIComponent(message.message_id)}`;
        const sent = stamp(message.created_at, "age"); sent.className = "role-meta";
        link.append(element("span", "role-meta", message.author.employee_id === "runtime" ? "Runtime notice" : roleHandle(role(message.author))),
          element("span", "mail-title", mailTitle(message)), sent);
        const row = element("li"); row.append(link);
        mailRows.set(message.message_id, row);
      }
      return mailRows.get(message.message_id);
    });
    for (const id of mailRows.keys()) if (!mail?.some((message) => message.message_id === id)) mailRows.delete(id);
    if (!mail) nodes.push(element("li", "empty-state", "Owner mail unavailable; waiting for a sample."));
    else if (!mail.length) nodes.push(element("li", "empty-state", "No new mail from the firm."));
    const more = (snapshot?.needs_you.owner_mail ?? 0) - (mail?.length ?? 0);
    if (mail && more > 0) {
      const link = element("a", "", `${more} more in the Inbox`); link.href = "#inbox";
      const row = element("li", "mail-more"); row.append(link); nodes.push(row);
    }
    syncChildren($("#owner-mail"), nodes);
  }

  function renderFacts() {
    const facts = [
      ["Firm runtime", runtimeState(snapshot.firm.state), "/api/snapshot"],
      ["Linux VM", vmState(snapshot.infrastructure_state), "/api/snapshot"],
    ];
    if (snapshot.mac?.configured) facts.push(["Mac VM", `${snapshot.mac.stations?.length || 0} stations configured`, "/api/snapshot"]);
    if (!snapshot.accounts.accounts.length) facts.push(["Accounts", "No named accounts configured", "/api/snapshot"]);
    for (const account of snapshot.accounts.accounts) {
      const hold = snapshot.accounts.incidents.find((i) => i.scope === "account" && i.dependency === account.account_id);
      facts.push([account.account_id, `${hold ? incidentKindLabel(hold) : "Available"} · ${account.active} of ${account.max_active} slots`, "/api/snapshot"]);
    }
    facts.push(["Web access", !network ? "Unavailable" : !network.live ? "Live status unavailable" : network.enabled ? `${network.allowed_hosts.length} hosts listed` : "Disabled", "/api/analysis/network"]);
    $("#facts").replaceChildren(...facts.map(([title, text, source]) => {
      const measured = element("dd", "source-age", sourceText(source)); measured.dataset.source = source;
      const item = element("div"); item.append(element("dt", "", title), element("dd", "", text), measured); return item;
    }));
  }
  function render() {
    const headline = statusHeadline(snapshot, connected());
    $("#status-title").textContent = headline;
    exactTime($("#status-title"), headline.startsWith("Waiting until") ? waitingUntil(snapshot) : null);
    $("#status-sentence").textContent = statusSentence(snapshot, connected());
    if (!snapshot) return;
    $("#instruct-founder").hidden = statusHeadline(snapshot, connected()) !== "Idle, nothing scheduled" || !founder();
    renderFacts(); renderDecisions();
    $("#team-now").replaceChildren(...(snapshot.readiness?.rows || []).filter((row) => row.activity !== "retired").map((row) => {
      const title = element("strong"); title.append(roleTitle(row));
      const phrase = exactTime(element("span", "role-meta", readinessPhrase(row, snapshot)), readinessTime(row, snapshot));
      const li = element("li"); li.append(title, phrase); return li;
    }));
    if (!snapshot.readiness?.rows) $("#team-now").append(element("li", "", "Readiness unavailable"));
    freshness();
  }

  function freshness() {
    const details = [["Decisions", "/api/snapshot"], ["Request details", "/api/requests"], ["Incidents", "/api/incidents"]]
      .map(([label, path]) => sourceText(path) ? `${label}: ${sourceText(path)}` : "").filter(Boolean).join(" · ");
    $("#decisions-age").textContent = details;
    if (founder()) $("#mandate-age").textContent = sourceText(`/api/roles/${founder().employee_id}`);
  }

  async function loadMandate(signal) {
    const role = founder();
    if (!role) { $("#mandate-text").textContent = "Founder’s mandate unavailable."; return; }
    const key = `${snapshot.firm.console_scope}:${role.employee_id}:${role.mandate_revision}`;
    if (mandateKey === key) return;
    // The first page holds the opening sentence; the whole mandate is on the Team page.
    const page = await api(`/api/roles/${encodeURIComponent(role.employee_id)}?section=mandate`, signal);
    if (signal?.aborted) return;
    const doc = page.documents.mandate;
    mandateKey = key;
    $("#mandate-title").textContent = `Mandate${doc.revision != null ? ` · revision ${doc.revision}` : ""}${doc.author_id === "owner" ? " · set by you" : ""}`;
    $("#mandate-text").textContent = missionSentence(doc.text) || "No mandate recorded.";
  }
  async function loadMail(signal) {
    const page = await api(`/api/inbox?view=new&limit=${mailLimit}`, signal);
    if (!signal?.aborted) mail = page.messages;
  }
  $("#instruct-founder").addEventListener("click", () => instruct(founder(), founderTemplate));
  return {
    update(data) { snapshot = data; render(); },
    render,
    freshness,
    async refresh(signal) {
      const jobs = [
        api("/api/results?limit=3", signal).then((page) => {
          if (signal?.aborted) return;
          const signature = JSON.stringify(page.results);
          if (resultsSignature === signature) return;
          resultsSignature = signature;
          $("#latest-results").replaceChildren(...(page.results.length
            ? page.results.map((result) => resultCard(result, {element, stamp, rememberResult}))
            : [element("p", "empty-state", "No files have been sent to you yet.")]));
        }).catch((error) => {
          if (!signal?.aborted && resultsSignature === null) $("#latest-results").textContent = `Results unavailable: ${error.message}`;
          throw error;
        }),
        api("/api/requests", signal).then((value) => { requestPage = value; }),
        api("/api/incidents?recent=50", signal).then((value) => { incidents = value; }),
        api("/api/analysis/network?limit=200", signal).then((value) => { network = value; }),
      ];
      if (snapshot) jobs.push(loadMail(signal), loadMandate(signal).catch((error) => {
        if (!signal?.aborted && !mandateKey) $("#mandate-text").textContent = `Mandate unavailable: ${error.message}`;
        throw error;
      }));
      await Promise.allSettled(jobs);
      if (signal?.aborted) return;
      render(); renderMail();
    },
  };
}
