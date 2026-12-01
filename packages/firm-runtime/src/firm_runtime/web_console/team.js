import {buildRoleForest} from "./role_tree.js";
import {measurements, number, readinessPhrase, readinessTime, codeLabel, roleHandle} from "./format.js";
import {exactTime} from "./dom.js";

export function createTeam({$, api, element, button, info, stamp, roleTitle, total, time, syncChildren, refresh, sourceText}) {
  const records = new Map();
  const tree = element("ul", "role-tree");
  tree.setAttribute("aria-label", "Role reporting hierarchy");
  let view = {query: "", root: null, pages: 1};
  let snapshot;
  let scope;

  // Each fact's value: "None" for an empty set, null when it was not reported.
  function facts(role, readiness) {
    const execution = role.execution || {};
    const context = role.context || {};
    const tokens = role.tokens || {};
    return [
      ["Settings", {retained_session: "Retained session", configured_profile: "Configured profile"}[execution.source] || null],
      ["Profile", execution.profile || role.execution_profile || null],
      ["Provider", execution.provider || null],
      ["Model", execution.resolved_model || execution.model || null],
      ...(execution.resolved_model && execution.resolved_model !== execution.model
        ? [["Configured model", execution.model || null]] : []),
      ["Effort", execution.effort || null],
      ["Level", role.level ? [`${role.level.model_class || "unclassified"} class`, role.level.effort ? `${role.level.effort} effort` : "effort unavailable", role.level.state].join(" · ") : null],
      ["Level reason", role.level ? role.level.reason || "None" : null],
      ["Guidance", role.guidance ? [role.guidance.scope, ...role.guidance.functions].filter(Boolean).join(", ") || "None" : null],
      ["Guidance source", role.guidance ? role.guidance.source ? codeLabel(role.guidance.source) : "None" : null],
      ["Guidance reason", role.guidance ? role.guidance.reason || "None" : null],
      ["Tokens", total(tokens) == null && tokens.cached_input_tokens == null ? null : measurements([["total", total(tokens)], ["input", tokens.input_tokens], ["cached input", tokens.cached_input_tokens], ["output", tokens.output_tokens]])],
      ["Context", context.current_context_tokens == null ? null : [`${number(context.current_context_tokens)} tokens · reported `, stamp(context.observed_at)]],
      ["Soft window", execution.context_window == null ? null : `${number(execution.context_window)} tokens`],
      ["Advisory", execution.context_advisory_fraction == null ? null : `${Math.round(execution.context_advisory_fraction * 100)}%`],
      ["Handoff reserve", execution.handoff_reserve == null ? null : `${number(execution.handoff_reserve)} tokens`],
      ["Hold", role.hold_reason ? codeLabel(role.hold_reason) : "None"],
      ["Retry", role.retry_at ? stamp(role.retry_at) : "None"],
      ["Readiness reasons", (readiness?.reasons?.length ? readiness.reasons : [readiness?.primary_reason].filter(Boolean)).map(codeLabel).join(", ") || null],
      ["Blockers", readiness?.blockers?.length ? readiness.blockers.map((blocker) => [
        blocker.incident_id && `incident ${blocker.incident_id}`,
        blocker.request_ids?.length && `requests ${blocker.request_ids.join(", ")}`,
        blocker.hold_reason && codeLabel(blocker.hold_reason),
        blocker.retry_at && `retry ${time(blocker.retry_at)}`,
        blocker.alternative_account_usable != null && `alternative account ${blocker.alternative_account_usable ? "usable" : "unavailable"}`,
      ].filter(Boolean).join(" · ")).join("; ") : "None", readiness?.blockers?.find((blocker) => blocker.retry_at)?.retry_at],
      ["Mail waiting", role.pending_messages == null ? null : number(role.pending_messages)],
      ["Joined", role.created_at == null ? null : stamp(role.created_at)],
      ["Role ID", role.employee_id],
    ];
  }

  async function loadMandate(record) {
    const role = record.role;
    const key = `${scope}:${role.mandate_revision}`;
    if (record.mandateKey === key || record.loadingKey === key) return;
    record.loadingKey = key;
    record.mandate.textContent = "Loading mandate…";
    try {
      let cursor = null;
      let text = "";
      do {
        const page = await api(`/api/roles/${encodeURIComponent(role.employee_id)}?section=mandate${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`);
        text += page.documents.mandate.text;
        cursor = page.continuation;
      } while (cursor);
      if (record.loadingKey !== key) return;
      record.mandateKey = key;
      record.mandate.textContent = text || "No mandate recorded.";
    } catch (error) {
      if (record.loadingKey === key) record.mandate.textContent = `Mandate unavailable: ${error.message}. Close and reopen to retry.`;
    } finally {
      if (record.loadingKey === key) record.loadingKey = null;
    }
  }

  function createRecord(role) {
    const item = element("li", "role-branch");
    const card = element("article", "role-card");
    const children = element("ul", "role-children");
    children.id = `reports-${role.employee_id}`;
    const record = {role, item, card, children};
    const heading = element("div", "role-heading");
    record.title = element("strong", "role-title");
    record.toggle = button("", () => {
      children.hidden = !children.hidden;
      updateToggle(record);
    }, "role-toggle");
    record.toggle.setAttribute("aria-controls", children.id);
    heading.append(record.toggle, record.title);
    record.readiness = element("p", "role-readiness");
    record.reports = element("p", "role-meta");
    record.browse = button("Browse reports", () => changeView({query: "", root: record.role.employee_id, pages: 1}));
    // Two sibling disclosures: the mandate loads only when its own opens.
    record.details = element("details", "role-details mandate-details");
    record.mandate = element("p", "role-mandate message-body");
    const freshness = element("p", "source-age");
    freshness.dataset.source = `/api/roles/${encodeURIComponent(role.employee_id)}`;
    record.details.append(element("summary", "", "Mandate"), record.mandate, freshness);
    record.details.addEventListener("toggle", () => { if (record.details.open) void loadMandate(record); });
    const execution = element("details", "role-details execution-details");
    record.facts = element("dl", "role-facts");
    execution.append(element("summary", "", "Execution details"), record.facts);
    const disclosures = element("div", "role-disclosures");
    disclosures.append(record.details, execution);
    // Fact rows are kept across polls so a reveal stays open and focused.
    record.rows = new Map();
    record.notes = {Tokens: info("Token usage is reported usage, not a quota reading; cached input is included in input. During a Claude turn, context can omit the latest response’s output until the turn completes.", "About token usage")};
    record.missing = info("", "Unavailable facts");
    card.append(heading, record.readiness, record.reports, record.browse, disclosures);
    item.append(card, children);
    return record;
  }

  function updateToggle(record) {
    record.toggle.setAttribute("aria-expanded", String(!record.children.hidden));
    record.toggle.setAttribute("aria-label", `${record.children.hidden ? "Expand" : "Collapse"} reports for ${roleHandle(record.role)}`);
    record.toggle.textContent = record.children.hidden ? "▶" : "▼";
  }

  function renderRoles(roles, continuation) {
    const readiness = new Map((snapshot.readiness?.rows || []).map((row) => [row.employee_id, row]));
    const roleSnapshot = {...snapshot, roles};
    function branch(node) {
      const role = node.role;
      let record = records.get(role.employee_id);
      if (!record) { record = createRecord(role); records.set(role.employee_id, record); }
      record.role = role;
      record.title.replaceChildren(roleTitle(role, {stacked: true}));
      record.readiness.textContent = readinessPhrase(readiness.get(role.employee_id), roleSnapshot);
      exactTime(record.readiness, readinessTime(readiness.get(role.employee_id), roleSnapshot));
      record.toggle.hidden = !node.children.length;
      updateToggle(record);
      record.reports.hidden = !role.direct_report_count;
      record.reports.textContent = `${role.direct_report_count} direct report${role.direct_report_count === 1 ? "" : "s"}`;
      record.browse.hidden = !(role.direct_report_count > node.children.length);
      const all = facts(role, readiness.get(role.employee_id));
      const missing = all.filter(([, value]) => value == null).map(([label]) => label);
      const empty = all.filter(([, value]) => value === "None").map(([label]) => label);
      const row = (label, value, note, at) => {
        if (!record.rows.has(label)) {
          const term = element("dt", "", label);
          const detail = element("dd");
          detail.append(element("span"));
          if (note) (label === "Unavailable" ? detail : term).append(note);
          record.rows.set(label, [term, detail]);
        }
        const [term, detail] = record.rows.get(label);
        detail.firstElementChild.replaceChildren(...[value].flat());
        exactTime(detail.firstElementChild, at);
        return [term, detail];
      };
      // Facts with a value get rows; empty ones share a None row naming them; unreported ones
      // are counted once, named behind the reveal.
      syncChildren(record.facts, [
        ...all.filter(([, value]) => value != null && value !== "None").flatMap(([label, value, at]) => row(label, value, record.notes[label], at)),
        ...(empty.length ? row("None", empty.join(", ")) : []),
        ...(missing.length ? row("Unavailable", `${missing.length} ${missing.length === 1 ? "fact" : "facts"}`, record.missing) : []),
      ]);
      record.missing.querySelector(".info-content").textContent = missing.join(", ");
      if (record.details.open) void loadMandate(record);
      syncChildren(record.children, node.children.map(branch));
      return record.item;
    }
    syncChildren(tree, buildRoleForest(roles).map(branch));
    const content = roles.length ? [tree] : [element("p", "muted", "No matching roles.")];
    if (continuation) content.push(button("Load more organization roles", () => changeView({...view, pages: view.pages + 1})));
    syncChildren($("#roles"), content);
    $("#role-count").textContent = roles.length;
    $("#all-roles").hidden = !view.query && !view.root;
  }

  async function rolePage(data, signal) {
    let cursor = null;
    const roles = new Map();
    const currentView = view;
    for (let pageIndex = 0; pageIndex < currentView.pages; pageIndex++) {
      const base = currentView.query
        ? `/api/roles/search?query=${encodeURIComponent(currentView.query)}&limit=50`
        : `/api/roles/tree?depth=2&limit=50${currentView.root ? `&root=${encodeURIComponent(currentView.root)}` : ""}`;
      const page = pageIndex === 0 && !currentView.query && !currentView.root
        ? {roles: data.roles, continuation: data.role_tree.continuation}
        : await api(`${base}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`, signal);
      for (const role of page.roles || [page.root, ...page.nodes]) roles.set(role.employee_id, role);
      cursor = page.continuation;
      if (!cursor) break;
    }
    return {roles: [...roles.values()], cursor};
  }

  function changeView(next) { view = next; return refresh(true); }
  $("#role-search").addEventListener("submit", (event) => { event.preventDefault(); void changeView({query: $("#role-query").value.trim(), root: null, pages: 1}); });
  $("#all-roles").addEventListener("click", () => { $("#role-query").value = ""; void changeView({query: "", root: null, pages: 1}); });
  return {freshness() {
    const paths = ["/api/snapshot"];
    if (view.query) paths.push("/api/roles/search");
    else if (view.root || view.pages > 1) paths.push("/api/roles/tree");
    $("#team-view-age").textContent = [...new Set(paths.map((path) => sourceText(path)).filter(Boolean))].join(" · ");
  }, async update(data, signal) {
    const page = await rolePage(data, signal);
    if (signal?.aborted) return;
    snapshot = data;
    if (scope !== data.firm.console_scope) { records.clear(); scope = data.firm.console_scope; }
    renderRoles(page.roles, page.cursor);
  }};
}
