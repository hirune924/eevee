import {t, locale} from "./i18n.js";
import {researchWiki} from "./wiki.js";

const $ = (id) => document.getElementById(id);
const byStatus = {
  field: t("Field"), approach: t("Approach"), shared: t("Shared"),
  root: t("Root"), running: t("Running"), queued: t("Queued"), pending: t("Pending"), tested: t("Tested"),
  needs_retry: t("Retry needed"), unconfirmed: t("Check submission type"), completed: t("Completed"), failed: t("Failed"),
  paused: t("Paused"), pausing: t("Pausing"), cancelling: t("Cancelling"), cancelled: t("Cancelled"),
  interrupted: t("Interrupted"), incomplete: t("Incomplete"), unknown: t("Unknown outcome"), adopted: t("Adopted"),
  baseline_retained: t("Baseline retained"), undetermined: t("Inconclusive"), frozen: t("Candidate frozen"), evaluating: t("Evaluating"),
  measured: t("Scored"), unscored: t("Unscored"), execution_error: t("Execution error"), invalid: t("Evaluation mismatch"),
  unchanged: t("Unchanged"), evaluation_error: t("Evaluation failed"), implementation_failed: t("Implementation check failed"),
  observed: t("Evaluated"), reported: t("Reported"), passed: t("Passed"), check_failed: t("Check failed"), not_assessed: t("Not assessed"),
};
const checkLabels = {passed: t("Passed"), failed: t("Check failed"), not_assessed: t("Not assessed")};
const actionName = {
  "workspace.retained": t("Workspace retained"), "history.unavailable": t("Could not save Git history"),
  "experiment.plan_published": t("Experiment plan shared"), "strategy.updated": t("Strategy updated"),
  "run.created": t("Study created"), "run.running": t("Study started"), "run.resuming": t("Study resumed"),
  "run.incomplete": t("Study incomplete"), "run.paused": t("Study paused"), "run.interrupted": t("Study interrupted"),
  "run.failed": t("Study failed"), "run.cancelled": t("Study cancelled"), "run.completed": t("Study completed"),
  "hypothesis.proposed": t("Hypothesis proposed"), "hypothesis.summarized": t("Findings updated"),
  "hypothesis.pruned": t("Past branch decision recorded"), "hypothesis.deferred": t("Reason for lowering priority recorded"),
  "hypothesis.reopened": t("Branch priority reconsidered"),
  "attempt.queued": t("Trial assigned"), "attempt.running": t("Trial started"), "attempt.artifact_saved": t("Artifact saved"),
  "attempt.completed": t("Trial completed"), "attempt.failed": t("Trial failed"), "attempt.interrupted": t("Trial interrupted"),
  "attempt.unknown": t("Trial outcome unknown"), "attempt.reviewed": t("Trial reviewed"), "evaluation.baseline": t("Baseline measured"),
  "evaluation.duplicate": t("Equivalent evaluation found"), "research.observations_delivered": t("Observations sent to Coordinator"),
  "research.conclusion_proposed": t("Coordinator proposed completion"), "research.concluded": t("Conclusion recorded"),
  "research.checkpoint": t("Checkpoint saved"), "research.continued": t("Study continued"),
  "research.mode_changed": t("Research mode changed"), "research.consultation": t("Coordinator consultation"),
  "approval.requested": t("Approval or input requested"),
  "approval.answered": t("Request answered"), "approval.expired": t("Request expired"),
  "approval.reused": t("Approval reused"), "user.direction_recorded": t("User instructions saved"),
  "user.request_recovered": t("Request restored from conversation"), "research.stagnation": t("Progress stalled"),
  "session.connected": t("Agent connected"), "session.restored_from_study": t("Session restored from study records"),
  "session.model_resolved": t("Model recorded"),
  "session.progress": t("Tool call"), "final.frozen": t("Candidate frozen"), "final.evaluating": t("Holdout evaluation started"),
  "final.baseline_measured": t("Holdout baseline measured"), "final.completed": t("Holdout evaluation finished"),
};
const providers = {codex: "Codex", claude: "Claude Code"};
const routingReasons = {
  primary: t("Primary provider"), independent: t("Independent investigation"), new_direction: t("New approach"),
  share: t("Target allocation"), continuation: t("Continuation"), strategy_review: t("Strategy review"),
};
function executorLabel(item) {
  return [providers[item.provider], item.model ?? item.requested_model, routingReasons[item.routing_reason]]
    .filter(Boolean).join(" · ");
}
const activeStatuses = new Set(["queued", "running", "pausing", "cancelling"]);
const formatter = new Intl.NumberFormat(locale, {maximumSignificantDigits: 7});
const state = {
  runs: [], runId: null, model: null, nodeId: null, attemptId: null, tab: "detail", trail: "tree",
  etag: null, snapshotRequest: 0, collapsed: new Map(), diffCache: new Map(),
  events: [], before: null, older: false, historyRequest: 0, historyLoading: false,
};
const TREE_BOX = {width: 184, height: 96, columnGap: 48, rowGap: 17, padding: 20};
const treeView = {scale: 1, layout: null};
let activityView;
const score = (number) => Number.isFinite(number) ? formatter.format(number) : "—";
const status = (code) => byStatus[code] ?? code ?? "—";

function element(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined && text !== null) el.textContent = text;
  return el;
}
function button(text, className, click, focusKey) {
  const el = element("button", className, text);
  el.type = "button";
  el.addEventListener("click", click);
  if (focusKey) el.dataset.focusKey = focusKey;
  return el;
}
function tone(code) {
  if (activeStatuses.has(code)) return "live";
  if (["completed", "tested", "measured", "adopted", "passed"].includes(code)) return "good";
  if (["needs_retry", "unconfirmed", "paused", "interrupted", "incomplete", "unknown"].includes(code)) return "alert";
  if (["failed", "execution_error", "invalid", "undetermined", "evaluation_error", "implementation_failed",
       "check_failed"].includes(code)) return "error";
  return "neutral";
}
function badge(code) {
  const el = element("span", "badge", status(code));
  el.dataset.tone = tone(code);
  return el;
}
function title(text, limit = 115) {
  const first = (text || "").trim().split("\n")[0].replace(/^#+\s*/, "");
  if (!first) return t("Untitled study");
  const sentence = first.match(/^.{12,114}?(?:[。！？]|[.!?](?=\s|$))/u)?.[0];
  const headline = sentence ?? first;
  if (headline.length <= limit) return headline;
  const shortened = headline.slice(0, limit);
  const wordBreak = shortened.lastIndexOf(" ");
  return (wordBreak >= limit * 0.8 ? shortened.slice(0, wordBreak) : shortened) + "…";
}
function shortTitle(record, text) {
  if (record.title || record.mechanism) return title(record.title || record.mechanism, 42);
  const first = (text || "").trim().split("\n")[0].replace(/^hypothesis:\s*/i, "");
  const sentence = first.split(/(?<=[.!?。！？])\s+/u, 1)[0]
    .replace(/^(?:implement and save|implement|evaluate|test)\s+(?:(?:one|a single|an?)\s+)?(?:independently motivated\s+)?/i, "")
    .replace(/^(?:candidate|variant|approach)(?:\s+from [^:]+)?:\s*/i, "")
    .replace(/\s+from the starting model[.!?]?$/i, "")
    .replace(/^(?:an?|the)\s+/i, "").replace(/[.。]$/, "");
  return title(sentence || first, 42);
}
const hypothesisTitle = (node) => shortTitle(node, node.hypothesis);
const attemptTitle = (attempt) => shortTitle(attempt, attempt.goal);
function replace(container, ...content) {
  const focusKey = container.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
  const scroll = container.scrollTop;
  const expanded = new Set([...container.querySelectorAll("details[open] summary")].map((el) => el.dataset.foldKey ?? el.textContent));
  container.replaceChildren(...content);
  for (const summary of container.querySelectorAll("details summary")) {
    if (expanded.has(summary.dataset.foldKey ?? summary.textContent)) summary.parentElement.open = true;
  }
  container.scrollTop = scroll;
  if (focusKey) container.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`)?.focus({preventScroll: true});
}
function reportConnection(text, error = false) {
  const el = $("connection");
  el.dataset.error = String(error);
  if (el.textContent !== text) el.textContent = text;
}
function empty(message, description) {
  $("study").hidden = true;
  $("empty").hidden = false;
  $("empty").replaceChildren(element("h1", "", message), element("p", "secondary", description));
}
function currentAttempt() { return state.model?.attempts.find((item) => item.id === state.attemptId); }
function currentNode() { return state.model?.hypotheses.find((item) => item.id === state.nodeId); }
function apiPath() { return "/api/studies/" + encodeURIComponent(state.runId); }

const wiki = researchWiki({state, $, element, button, replace, openSelection, selectTrail, status,
                           section, fold, detailGroup, referenceGroup, recordHeading, effortLabel, apiPath});

function readRoute() {
  const route = new URLSearchParams(location.hash.slice(1));
  const tab = route.get("tab");
  return {runId: route.get("run"), nodeId: route.get("node"), attemptId: route.get("attempt"),
          tab: ["diff", "activity"].includes(tab) ? tab : "detail",
          trail: route.get("trail") === "wiki" ? "wiki" :
            route.get("trail") === "history" || tab === "history" ? "history" : "tree"};
}
function saveRoute(push = true) {
  const route = new URLSearchParams({run: state.runId});
  if (state.nodeId && state.nodeId !== state.runId) route.set("node", state.nodeId);
  if (state.attemptId) route.set("attempt", state.attemptId);
  if (state.tab !== "detail") route.set("tab", state.tab);
  if (state.trail !== "tree") route.set("trail", state.trail);
  const hash = "#" + route.toString();
  if (location.hash !== hash) history[push ? "pushState" : "replaceState"](null, "", hash);
}
function selectRun(runId, {fromURL = false, ...route} = {}) {
  $("usage-dialog").close();
  Object.assign(state, {runId, nodeId: null, attemptId: null, tab: "detail", trail: "tree", model: null, etag: null,
                        events: [], before: null, older: false, historyLoading: false}, route);
  state.historyRequest++;
  Object.assign(treeView, {scale: 1, layout: null});
  $("tree").scrollTo(0, 0);
  $("live-picker").open = false;
  $("wiki-search").value = "";
  $("tree-search").value = "";
  $("tree-filter").value = "all";
  renderRuns();
  empty(t("Loading studies"), "");
  if (runId) {
    saveRoute(!fromURL);
    void loadStudy();
  }
}
function openSelection(nodeId, attemptId = null, {fromTree = false, tab = "detail"} = {}) {
  state.nodeId = nodeId ?? state.runId;
  state.attemptId = attemptId;
  state.tab = tab;
  revealSelected();
  saveRoute();
  if (state.trail === "tree") renderTree();
  if (state.trail === "wiki") wiki.renderIndex();
  renderInspector();
  if (!fromTree) {
    if (state.trail === "tree") showTreeNode(state.nodeId);
    focusRecord();
  }
}
function focusRecord() {
  const inspector = $("inspector");
  const position = inspector.getBoundingClientRect().top;
  if (position < 72 || position >= window.innerHeight - 40) inspector.scrollIntoView({block: "start"});
  inspector.focus({preventScroll: true});
}
function revealSelected() {
  const nodes = new Map(state.model.hypotheses.map((item) => [item.id, item]));
  const collapsed = state.collapsed.get(state.runId);
  const seen = new Set();
  for (let node = nodes.get(state.nodeId); node?.parent_id && !seen.has(node.id); node = nodes.get(node.parent_id)) {
    seen.add(node.id);
    collapsed?.delete(node.parent_id);
  }
}
function applyRoute() {
  const route = readRoute();
  if (!route.runId) {
    const first = state.runs.find((item) => activeStatuses.has(item.status)) ?? state.runs[0];
    if (first) selectRun(first.id, {fromURL: true});
    return;
  }
  if (route.runId !== state.runId) {
    selectRun(route.runId, {...route, fromURL: true});
    return;
  }
  Object.assign(state, route);
  if (state.model) updateStudy(true);
}

function renderRuns() {
  const term = $("run-search").value.trim().toLowerCase();
  const visible = state.runs.filter((row) => [row.goal, row.id, providers[row.provider], providers[row.secondary]].some(
    (value) => (value || "").toLowerCase().includes(term)));
  const rows = visible.map((run) => {
    const item = button(null, "run-button", () => {
      $("run-picker").open = false;
      $("run-picker-toggle").focus();
      if (run.id !== state.runId) selectRun(run.id);
    }, "run-" + run.id);
    item.setAttribute("aria-current", run.id === state.runId ? "true" : "false");
    item.title = run.goal || run.id;
    const meta = element("div", "run-meta");
    meta.append(badge(run.status), element("span", "", [providers[run.provider] || run.provider,
      providers[run.secondary]].filter(Boolean).join(" + ")));
    item.append(element("span", "run-goal", title(run.goal)), meta);
    return item;
  });
  if (!rows.length) rows.push(element("p", "secondary", term ? t("No matching studies.") : t("No saved studies.")));
  replace($("run-list"), ...rows);
}
function summary() {
  const {run, attempts, approvals} = state.model;
  if ($("usage-dialog").open) renderUsage();
  $("study-title").textContent = title(run.goal);
  $("current-run-label").textContent = title(run.goal, 64);
  const primary = providers[run.provider] || run.provider;
  const model = run.model ?? run.resolved_models?.[run.provider];
  $("study-meta").replaceChildren(badge(run.status), element("span", "", run.secondary ? t("Primary · ") + primary : primary),
    ...(model ? [element("span", "study-id", model)] : []));
  if (run.secondary) {
    const {provider, ratio} = run.secondary;
    const count = attempts.filter(t => t.provider === provider).length;
    const all = attempts.filter(t => t.provider).length;
    const target = ratio ? t("Target ") + Number((100 * ratio).toFixed(2)) + "%" : t("Strategy reviews only");
    const label = [t("Secondary · ") + providers[provider], run.secondary.model ?? run.resolved_models?.[provider],
      all ? t("Assigned {0}/{1}", count, all) : null, target].filter(Boolean).join(" · ");
    $("study-meta").append(element("span", "", label));
  }
  const live = attempts.filter((item) => activeStatuses.has(item.status));
  const stats = [[t("Trials"), attempts.length]];
  const waiting = live.filter((attempt) => attempt.status === "queued").length;
  if (live.length > waiting) stats.push([t("Running"), live.length - waiting]);
  if (waiting) stats.push([t("Queued"), waiting]);
  const observed = attempts.filter((item) => observationOutcome(item.observation)).length;
  const reports = attempts.filter((item) => attemptStatus(item) === "reported").length;
  if (observed) stats.push([t("Evaluated"), observed]);
  if (reports) stats.push([t("Executor reports"), reports]);
  $("summary").replaceChildren(...stats.map(([label, value]) => {
    const box = element("div", "stat");
    box.append(element("dt", "", label), element("dd", "", value));
    return box;
  }));
  const now = $("now");
  now.hidden = !approvals.length && (live.length > 0 || !activeStatuses.has(run.status));
  if (now.hidden) return;
  const active = element("div", "now-items");
  for (const approval of approvals) active.append(element("span", "meta-inline",
    t("Awaiting approval · {0} · {1}", approval.role === "executor" ? "Executor" : "Coordinator", approval.operation)));
  if (!active.childNodes.length) active.append(element("span", "", t("Coordinator working")));
  replace(now, active);
}

const tokenCount = n => n.toLocaleString(locale);
function tokenBreakdown(counts) {
  if (!counts || counts.input_tokens == null) return null;
  const {input_tokens, cache_read_tokens: read, cache_creation_tokens: write, output_tokens: output} = counts;
  const input = input_tokens + write + read;
  return [tokenCount(input), tokenCount(input_tokens + write), tokenCount(read),
    input ? (100 * read / input).toFixed(1) + "%" : "—", tokenCount(output)];
}

function renderUsage() {
  const {usage, attempts} = state.model;
  if (!usage) {
    replace($("usage-body"), element("p", "secondary", t("No token usage recorded for this study.")));
    return;
  }
  const scroll = element("div", "usage-scroll");
  const table = element("table");
  scroll.append(table);
  const header = table.createTHead().insertRow();
  for (const label of [t("Session"), t("Total input"), t("Uncached"), t("Cached"), t("Cache hit rate"), t("Output")]) {
    const th = element("th", "", label);
    th.scope = "col";
    header.append(th);
  }
  function row(group, name, counts) {
    const tr = group.insertRow();
    const heading = element("th");
    heading.scope = "row";
    heading.append(name);
    tr.append(heading);
    for (const value of tokenBreakdown(counts) ?? Array(5).fill("—")) tr.insertCell().textContent = value;
  }
  const roles = table.createTBody();
  row(roles, t("Total"), usage.total);
  row(roles, "Coordinator", usage.coordinator);
  row(roles, t("All Executors"), usage.executor);
  if (state.model.run.secondary) {
    const byProvider = table.createTBody();
    for (const key of [state.model.run.provider, state.model.run.secondary.provider]) {
      row(byProvider, providers[key] + t(" total"), usage.providers?.[key]);
    }
  }
  const trials = table.createTBody();
  attempts.forEach((trial, i) => {
    const label = trial.provider ? providers[trial.provider] + " · " : "";
    const link = button((i + 1) + ". " + label + attemptTitle(trial), "text-link", () => {
      $("usage-dialog").close();
      openSelection(trial.hypothesis_id ?? trial.id, trial.id);
    }, "usage-" + trial.id);
    row(trials, link, usage.attempts[trial.id]);
  });
  const note = element("p", "secondary", t("Totals cover research sessions only. Input includes both cached and uncached tokens. A dash indicates missing data."));
  const written = usage.total.cache_creation_tokens;
  if (written) note.append(t(" Uncached input includes {0} tokens written to the cache.", tokenCount(written)));
  const old = $("usage-body").querySelector(".usage-scroll");
  const left = old?.scrollLeft ?? 0, top = old?.scrollTop ?? 0;
  replace($("usage-body"), scroll, note);
  scroll.scrollTo(left, top);
}
$("usage-toggle").addEventListener("click", () => {
  renderUsage();
  $("usage-dialog").showModal();
});

function treeBranches() {
  const {hypotheses, attempts, run} = state.model;
  const branches = new Map(hypotheses.map((node) => [node.id, {...node, trials: [], descendants: {
    size: 0, running: 0, queued: 0, pending: 0, evidence: 0,
  }}]));
  for (const trial of attempts) branches.get(trial.hypothesis_id ?? trial.id)?.trials.push(trial);
  const strategy = state.model.strategy;
  for (const row of [...(strategy?.fields ?? []), ...(strategy?.directions ?? [])]) {
    if (branches.has(row.branch_id)) branches.get(row.branch_id).mapRow = row;
  }
  for (const branch of branches.values()) {
    let latest;
    for (const trial of branch.trials) {
      if ((trial.observation_revision ?? 0) >= (latest?.observation_revision ?? 0)) latest = trial;
      const outcome = observationOutcome(trial.observation);
      const valid = trial.validated ?? (outcome === "observed" ||
        (outcome && trial.candidate_changed === true && !trial.verification?.evaluation &&
         attemptStatus(trial) !== "implementation_failed"));
      const hasEvidence = outcome && (valid || ["passed", "check_failed"].includes(outcome));
      if ((hasEvidence || attemptStatus(trial) === "reported") &&
          (trial.observation_revision ?? 0) >= (branch.evidence?.observation_revision ?? 0)) branch.evidence = trial;
    }
    branch.running = branch.trials.some((trial) => activeStatuses.has(trial.status) && trial.status !== "queued");
    branch.queued = branch.trials.some((trial) => trial.status === "queued");
    branch.phase = branch.running ? "running" : branch.queued ? "queued" : branch.status;
    if (branch.phase === "tested" || branch.phase === "needs_retry") {
      const source = branch.evidence ?? latest;
      if (source) {
        const outcome = attemptStatus(source);
        branch.phase = outcome === "measured" ? branch.phase : outcome;
      }
    }
  }
  for (const branch of [...branches.values()].reverse()) {
    const tally = branches.get(branch.parent_id)?.descendants;
    if (!tally) continue;
    for (const key of Object.keys(tally)) tally[key] += branch.descendants[key];
    tally.size++;
    tally.running += Number(branch.running);
    tally.queued += Number(branch.queued && !branch.running);
    tally.pending += Number(branch.status === "pending");
    tally.evidence += Number(Boolean(branch.evidence));
  }
  return branches;
}

function treeLayout(branches, visible, collapsed) {
  const {width, height, columnGap, rowGap, padding} = TREE_BOX;
  const positions = new Map();
  let leaves = 0;
  let right = padding;
  // The ledger lists parents before children. Keep sibling order as the tree grows.
  for (const branch of branches.values()) {
    if (!visible.has(branch.id)) continue;
    const parent = positions.get(branch.parent_id);
    if (branch.parent_id && (!parent || collapsed.has(branch.parent_id))) continue;
    const children = collapsed.has(branch.id) ? [] : branch.children.filter((id) => visible.has(id));
    const x = parent ? parent.x + width + columnGap : padding;
    positions.set(branch.id, {x, y: children.length ? 0 : padding + leaves++ * (height + rowGap), children});
    right = Math.max(right, x + width);
  }
  for (const position of [...positions.values()].reverse()) {
    const children = position.children;
    if (children.length) position.y = (positions.get(children[0]).y + positions.get(children.at(-1)).y) / 2;
  }
  return {positions, width: right + padding, height: 2 * padding + leaves * (height + rowGap) - rowGap};
}

function branchLabel(branch) {
  return branch.parent_id ? hypothesisTitle(branch) : branch.problem ? t("Problem formulation") : t("Research objective");
}

function treeCard(branch, position, collapsed, filtering) {
  const root = !branch.parent_id;
  const label = branchLabel(branch);
  const tile = element("div", "tree-node");
  tile.dataset.node = branch.id;
  tile.style.left = position.x + "px";
  tile.style.top = position.y + "px";
  const pick = button(null, "tree-card", () => openSelection(branch.id, null, {fromTree: true}), "node-" + branch.id);
  pick.dataset.phase = branch.phase;
  pick.setAttribute("aria-current", String(branch.id === state.nodeId));
  pick.title = root ? branch.problem || state.model.run.goal : branch.hypothesis;
  const heading = element("span", "tree-card-title", root ? title(pick.title, 46) : label);
  const facts = element("span", "tree-card-facts");
  if (root) facts.textContent = label;
  else {
    facts.append(badge(branch.phase));
    if (branch.evidence && activeStatuses.has(branch.phase)) {
      facts.append(element("span", "", branch.evidence.observation ? t("Evaluated") : t("Reported")));
    }
  }
  const observation = root ? state.model.run.baseline_observation : branch.evidence?.observation;
  const extra = evidenceLine(observation, branch.evidence?.report_sections?.outcome ?? branch.evidence?.report, root);
  const summary = element("span", "tree-card-summary");
  const counts = branch.descendants;
  if (branch.kind) {
    const effort = branch.mapRow?.effort;
    if (branch.replaced) facts.append(element("span", "", t("Superseded")));
    else if (counts.running) facts.append(badge("running"));
    else if (counts.queued) facts.append(badge("queued"));
    extra.textContent = branch.hypothesis;
    if (effort?.attempts) summary.textContent = effortLabel(effort);
    else if (branch.kind === "field") summary.textContent = branch.children.length
      ? t("Approaches · {0} pending", branch.children.length) : t("No approaches yet");
    else if (branch.kind === "approach" && !branch.replaced) summary.textContent = branch.children.length
      ? t("Hypotheses · {0} pending", branch.children.length) : t("No hypotheses yet");
    else summary.textContent = t("Descendants · {0}", counts.size);
    summary.title = summary.textContent;
  } else if (collapsed) {
    const details = [[counts.running, t("Running")], [counts.queued, t("Queued")], [counts.evidence, t("Results and reports")], [counts.pending, t("Pending")]];
    summary.textContent = details.filter(([count]) => count).map(([count, word]) => word + " " + count).join(" · ") ||
      (t("Descendants · {0}", counts.size));
    summary.title = summary.textContent;
  } else if (branch.trials.length) {
    summary.textContent = t("Trials · {0}", branch.trials.length);
    const active = branch.trials.filter(t => activeStatuses.has(t.status));
    const labels = new Set((active.length ? active : branch.trials).map(t => providers[t.provider]).filter(Boolean));
    if (labels.size) summary.textContent += " · " + [...labels].join(" / ");
  }
  pick.append(heading, facts, extra, summary);
  tile.append(pick);
  if (!filtering && branch.children.length) {
    tile.classList.add("has-toggle");
    const toggle = button(collapsed ? "+" + counts.size : "−", "tree-collapse", () => {
      const folded = state.collapsed.get(state.runId);
      if (folded.has(branch.id)) folded.delete(branch.id);
      else folded.add(branch.id);
      renderTree();
    }, "toggle-" + branch.id);
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.setAttribute("aria-label", (collapsed ? t("Expand ") : t("Collapse ")) + label + " · " + counts.size + t(" items"));
    tile.append(toggle);
  }
  return tile;
}

const svgElement = (tag) => document.createElementNS("http://www.w3.org/2000/svg", tag);

function treeEdge(position, parent, path) {
  const {width, height} = TREE_BOX;
  const x = parent.x + width;
  const y = parent.y + height / 2;
  const endY = position.y + height / 2;
  const bend = (x + position.x) / 2;
  const edge = svgElement("path");
  edge.setAttribute("d", "M " + x + " " + y + " C " + bend + " " + y + " " + bend + " " + endY + " " + position.x + " " + endY);
  edge.dataset.path = path;
  return edge;
}

function scrollAnchor() {
  if (!treeView.layout) return null;
  const {scrollLeft, scrollTop, clientWidth, clientHeight} = $("tree");
  const centerX = scrollLeft + clientWidth / 2;
  const centerY = scrollTop + clientHeight / 2;
  let anchor = null;
  for (const [id, position] of treeView.layout.positions) {
    const x = (position.x + TREE_BOX.width / 2) * treeView.scale;
    const y = (position.y + TREE_BOX.height / 2) * treeView.scale;
    if (x < scrollLeft || y < scrollTop || x > scrollLeft + clientWidth || y > scrollTop + clientHeight) continue;
    const distance = Math.abs(x - centerX) + Math.abs(y - centerY);
    if (id === state.nodeId) return {id, x, y};
    if (!anchor || distance < anchor.distance) anchor = {id, x, y, distance};
  }
  return anchor;
}

function renderTree({resetView = false} = {}) {
  if (!state.model) return;
  const query = $("tree-search").value.trim().toLowerCase();
  const filter = $("tree-filter").value;
  const filtering = Boolean(query) || filter !== "all";
  const branches = treeBranches();
  const visible = new Set([state.runId]);
  const activePath = new Set();
  for (const branch of branches.values()) {
    const haystack = [branch.title, branch.hypothesis, branch.mechanism, branch.rationale, branch.problem,
      branch.mapRow?.question, branch.mapRow?.approach?.practices?.join(" ")].join(" ").toLowerCase();
    const matches = {all: true, running: branch.running, pending: ["pending", "needs_retry"].includes(branch.status),
                     evidence: Boolean(branch.evidence)};
    if (matches[filter] && haystack.includes(query)) {
      for (let node = branch; node && !visible.has(node.id); node = branches.get(node.parent_id)) visible.add(node.id);
    }
    if (branch.running) {
      for (let node = branch; node && !activePath.has(node.id); node = branches.get(node.parent_id)) activePath.add(node.id);
    }
  }
  if (!state.collapsed.has(state.runId)) state.collapsed.set(state.runId, new Set());
  const collapsed = filtering ? new Set() : state.collapsed.get(state.runId);
  const anchor = resetView ? null : scrollAnchor();
  const viewport = $("tree");
  const scroll = {left: viewport.scrollLeft, top: viewport.scrollTop};
  const first = treeView.layout === null;
  const layout = treeLayout(branches, visible, collapsed);
  treeView.layout = layout;

  const surface = element("div", "tree-surface");
  const stage = element("div", "tree-stage");
  stage.style.width = layout.width + "px";
  stage.style.height = layout.height + "px";
  stage.style.setProperty("--node-width", TREE_BOX.width + "px");
  stage.style.setProperty("--node-height", TREE_BOX.height + "px");
  const lines = svgElement("svg");
  lines.classList.add("tree-edges");
  lines.setAttribute("aria-hidden", "true");
  const activeLines = svgElement("g");
  stage.append(lines);
  for (const [id, position] of layout.positions) {
    const branch = branches.get(id);
    const path = activePath.has(id) ? "active" : "branch";
    const parent = layout.positions.get(branch.parent_id);
    if (parent) (path === "active" ? activeLines : lines).append(treeEdge(position, parent, path));
    const tile = treeCard(branch, position, collapsed.has(id), filtering);
    tile.dataset.path = path;
    stage.append(tile);
  }
  lines.append(activeLines);
  surface.append(stage);
  replace(viewport, surface);
  setTreeScale(first ? Math.max(0.82, Math.min(1, fitScale())) : treeView.scale);
  const next = layout.positions.get(anchor?.id);
  if (resetView) viewport.scrollTo(0, 0);
  else if (next) viewport.scrollTo(scroll.left + (next.x + TREE_BOX.width / 2) * treeView.scale - anchor.x,
                                   scroll.top + (next.y + TREE_BOX.height / 2) * treeView.scale - anchor.y);
  else viewport.scrollTo(scroll.left, scroll.top);
  if (first) showTreeNode(state.nodeId);
  $("tree-empty").hidden = !filtering || visible.size > 1;
  renderLiveBranches(branches);
}

function renderLiveBranches(branches) {
  const live = [...branches.values()].filter((branch) => branch.running);
  $("live-picker").hidden = live.length === 0;
  $("live-label").textContent = t("Active trials · ") + live.length;
  replace($("live-menu"), ...live.map((branch) =>
    button(branchLabel(branch), "run-button", () => jumpToLive(branch.id), "jump-" + branch.id)));
}

function jumpToLive(nodeId) {
  $("live-picker").open = false;
  $("tree-search").value = "";
  $("tree-filter").value = "all";
  if (state.trail !== "tree") selectTrail("tree");
  openSelection(nodeId, null, {fromTree: true});
  showTreeNode(nodeId, true);
  $("tree").querySelector('[data-focus-key="node-' + CSS.escape(nodeId) + '"]')?.focus({preventScroll: true});
  $("tree-panel").scrollIntoView({block: "nearest"});
}

function showTreeNode(id, center = false) {
  const position = treeView.layout?.positions.get(id);
  if (!position) return;
  const viewport = $("tree");
  const x = position.x * treeView.scale;
  const y = position.y * treeView.scale;
  const width = TREE_BOX.width * treeView.scale;
  const height = TREE_BOX.height * treeView.scale;
  const outside = x < viewport.scrollLeft || x + width > viewport.scrollLeft + viewport.clientWidth ||
    y < viewport.scrollTop || y + height > viewport.scrollTop + viewport.clientHeight;
  if (center || outside) viewport.scrollTo(x + (width - viewport.clientWidth) / 2, y + (height - viewport.clientHeight) / 2);
}

function setTreeScale(scale) {
  const {layout} = treeView;
  if (!layout) return;
  const surface = $("tree").firstElementChild;
  treeView.scale = Math.min(1.6, Math.max(0.12, scale));
  surface.style.width = layout.width * treeView.scale + "px";
  surface.style.height = layout.height * treeView.scale + "px";
  surface.firstElementChild.style.transform = "scale(" + treeView.scale + ")";
  $("zoom-in").disabled = treeView.scale >= 1.6;
  $("zoom-out").disabled = treeView.scale <= 0.12;
}

function zoomTree(factor) {
  if (!treeView.layout) return;
  const viewport = $("tree");
  const halfX = viewport.clientWidth / 2;
  const halfY = viewport.clientHeight / 2;
  const x = (viewport.scrollLeft + halfX) / treeView.scale;
  const y = (viewport.scrollTop + halfY) / treeView.scale;
  setTreeScale(treeView.scale * factor);
  viewport.scrollTo(x * treeView.scale - halfX, y * treeView.scale - halfY);
}

function fitScale() {
  const viewport = $("tree");
  return Math.min(viewport.clientWidth / treeView.layout.width, viewport.clientHeight / treeView.layout.height);
}

function fitTree() {
  const {layout} = treeView;
  if (!layout) return;
  setTreeScale(Math.min(1, fitScale()));
  $("tree").scrollTo(0, 0);
}

function section(label, text, className = "detail-block") {
  if (!text) return null;
  const el = element("section", "detail-section");
  el.append(element("h3", "", label), element("p", className, text));
  return el;
}
function fold(label, body) {
  if (!body) return null;
  const el = element("details", "detail-fold");
  el.append(element("summary", "", label), typeof body === "string" ? element("p", "detail-block", body) : body);
  return el;
}
function compactReport(label, report) {
  if (!report) return [];
  if (/^(?:```(?:json)?\s*)?\{/.test(report.trimStart())) return [fold(t("View {0}", label), report)];
  const prose = report.replace(/^\s*#{1,6}[^\S\n]+.*$/gm, "").trim();
  if (!prose) return [fold(t("View {0}", label), report)];
  if (prose.length <= 300) return [section(label, prose)];
  const first = prose.split(/\n\s*\n/)[0].replace(/\*\*([^*]+)\*\*/g, "$1");
  const preview = first.length > 260 ? first.slice(0, 260) + "…" : first;
  return [section(label, preview), fold(t("Full text · {0}", label), report)];
}
function referenceGroup(label, ids) {
  if (!ids?.length) return null;
  const box = element("section", "detail-section");
  box.append(element("h3", "", label));
  const links = element("div", "reference-list");
  for (const id of ids) {
    const attempt = state.model.attempts.find((row) => row.id === id || row.observation?.id === id);
    const hyp = state.model.hypotheses.find((row) => row.id === id);
    if (attempt) links.append(button(attemptTitle(attempt), "text-link", () => openSelection(attempt.hypothesis_id ?? attempt.id, attempt.id)));
    else if (hyp) links.append(button(hypothesisTitle(hyp), "text-link", () => openSelection(hyp.id)));
    else links.append(element("span", "secondary break", id));
  }
  box.append(links);
  return box;
}
function observationOutcome(observation) {
  if (!observation || observation.failure_kind) return null;
  if (observation.outcome === "observed") return "observed";
  if (observation.outcome === "passed") return "passed";
  if (observation.outcome === "failed") return "check_failed";
  return Number.isFinite(observation.score) ? "measured" : null;
}

function attemptStatus(attempt) {
  const observation = attempt.observation;
  if (attempt.status !== "completed") return attempt.status;
  if (attempt.delivered === "unconfirmed") return "unconfirmed";
  if (observation?.failure_kind) return "evaluation_error";
  const outcome = observationOutcome(observation);
  if (outcome && outcome !== "measured") return outcome;
  if (Object.values(observation?.checks ?? {}).some((check) => check.status === "failed")) return "implementation_failed";
  if (!outcome && attempt.report?.trim()) return "reported";
  if (attempt.candidate_changed === false) return "unchanged";
  return outcome ?? attempt.status;
}

function changeValue(improvement) {
  const value = !Number.isFinite(improvement) ? "—"
    : improvement === 0 ? t("No change") : `${improvement > 0 ? "+" : "−"}${score(Math.abs(improvement))}`;
  const el = element("span", "comparison", value);
  el.dataset.tone = improvement > 0 ? "good" : improvement < 0 ? "error" : "neutral";
  return el;
}

function evidenceLine(observation, report, baseline = false) {
  const line = element("span", "evidence-line");
  const outcome = observationOutcome(observation);
  const prefix = baseline ? t("Baseline ") : "";
  const labels = Object.entries(checkLabels).flatMap(([key, label]) => {
    const count = Object.values(observation?.checks ?? {}).filter((item) => item.status === key).length;
    return count ? [label + " " + count] : [];
  });
  const metrics = Object.keys(observation?.metrics ?? {}).length;
  if (metrics) labels.push(t("Metrics · {0}", metrics));
  if (labels.length) line.textContent = prefix + labels.join(" · ");
  else if (outcome === "measured") {
    const metric = observation.metric || state.model.run.evaluation?.metric;
    line.append(element("span", "", prefix + (metric ? metric + " " : "") + score(observation.score)));
    const improvement = observation.comparisons?.baseline?.improvement;
    if (Number.isFinite(improvement)) {
      const delta = changeValue(improvement);
      delta.title = t("Gain over baseline");
      delta.setAttribute("aria-label", delta.title + " " + delta.textContent);
      line.append(delta);
    }
  } else if (baseline && outcome && outcome !== "observed") {
    line.textContent = prefix + status(outcome);
  } else if (observation?.summary || report?.trim()) {
    line.textContent = title(observation?.summary || report, 86);
  }
  return line;
}

function attemptList(items) {
  const box = element("section", "detail-section attempt-section");
  box.append(element("h3", "", t("Trial results")));
  if (!items.length) {
    box.append(element("p", "secondary", t("No trials have run yet.")));
    return box;
  }
  const list = element("ul", "attempt-list");
  const ordered = [...items].reverse().sort((a, b) =>
    Number(activeStatuses.has(b.status)) - Number(activeStatuses.has(a.status)) ||
    (b.observation_revision ?? 0) - (a.observation_revision ?? 0));
  for (const item of ordered) {
    const row = element("li", "attempt-row");
    const content = element("div", "attempt-summary");
    const link = button(attemptTitle(item), "text-link",
      () => openSelection(item.hypothesis_id ?? item.id, item.id), "attempt-" + item.id);
    const phase = attemptStatus(item);
    const result = badge(phase);
    if (phase === "unchanged") result.title = t("The artifact is unchanged from the start of the trial.");
    link.title = item.goal;
    const report = item.status === "completed" ? item.report_sections?.outcome ?? item.report : null;
    content.append(link);
    if (item.provider) content.append(element("div", "secondary", executorLabel(item)));
    content.append(evidenceLine(item.observation, report));
    row.append(content, result);
    list.append(row);
  }
  box.append(list);
  return box;
}

function recordHeading(text, label, stateCode, action) {
  const header = element("header", "record-head");
  const titleBlock = element("div");
  if (label || stateCode) {
    const meta = element("div", "record-label", label);
    if (stateCode) meta.append(badge(stateCode));
    titleBlock.append(meta);
  }
  titleBlock.append(element("h2", "", text));
  header.append(titleBlock);
  if (action) header.append(action);
  return header;
}

function observationDetails(label, observation, reference = null, referenceLabel = t("Baseline")) {
  const outcome = observationOutcome(observation);
  if (!outcome) return null;
  const box = element("section", "detail-section");
  box.append(element("h3", "", label));
  if (outcome === "passed" || outcome === "check_failed") box.append(badge(outcome));
  if (observation.summary) box.append(element("p", "detail-block", observation.summary));

  const metrics = Object.entries(observation.metrics ?? {});
  if (outcome === "measured") {
    const name = observation.metric || state.model.run.evaluation?.metric || t("Score");
    if (!metrics.some(([metric, value]) => metric === name && value === observation.score)) {
      metrics.unshift([name, observation.score]);
    }
  }
  if (metrics.length) {
    const values = element("dl", "observation-values");
    for (const [name, value] of metrics) {
      const key = element("dt", "", name);
      const result = element("dd", "", score(value));
      const baseline = reference?.metrics?.[name];
      if (Number.isFinite(baseline)) result.append(element("span", "secondary", referenceLabel + " " + score(baseline)));
      values.append(key, result);
    }
    for (const [key, difference] of Object.entries(observation.comparisons ?? {})) {
      if (!Number.isFinite(difference.improvement) || outcome !== "measured") continue;
      if (key === "best_at_dispatch" && difference.observation_id &&
          ["baseline", "starting_attempt"].some((ref) =>
            observation.comparisons[ref]?.observation_id === difference.observation_id)) continue;
      const name = {baseline: t("Gain over baseline"), starting_attempt: t("Gain over starting candidate"),
                    best_at_dispatch: t("Gain over the best candidate at trial start")}[key] ?? key;
      const result = element("dd");
      result.append(changeValue(difference.improvement));
      values.append(element("dt", "", name), result);
    }
    box.append(values);
  }
  const checks = Object.entries(observation.checks ?? {});
  if (checks.length) {
    const list = element("ul", "observation-checks");
    for (const [name, check] of checks) {
      const row = element("li");
      const heading = element("div", "check-name");
      heading.append(element("strong", "", name), badge({passed: "passed", failed: "check_failed",
                                                        not_assessed: "not_assessed"}[check.status]));
      row.append(heading);
      if (check.evidence) row.append(element("p", "secondary check-evidence", check.evidence));
      list.append(row);
    }
    box.append(list);
  }
  return box;
}

function detailGroup(label, ...content) {
  const nodes = content.filter(Boolean);
  if (!nodes.length) return null;
  const group = element("section", "review-group");
  group.append(element("h3", "review-heading", label));
  for (const node of nodes) {
    const heading = node.querySelector(":scope > h3");
    if (heading) heading.replaceWith(element("h4", "", heading.textContent));
    group.append(node);
  }
  return group;
}

function hypothesisContext(node, attempt) {
  const original = node?.parent_id && node.hypothesis;
  const amended = attempt?.reason && attempt.reason !== node?.rationale ? attempt.reason : "";
  const premise = node?.assumptions || node?.rationale || node?.failure_pattern;
  const lead = premise || original || amended;
  const background = [...new Set([original, node?.rationale, amended].filter(t => t && t !== lead))];
  return detailGroup(t("Motivation"),
    lead && element("p", "detail-block", lead),
    fold(t("Hypothesis and rationale"), background.join("\n\n")),
    referenceGroup(t("Supporting trials"), attempt?.based_on ?? node?.based_on),
    referenceGroup(t("Starting point"), attempt?.parent ? [attempt.parent] : []));
}

function testPlan(node, attempt) {
  const {run} = state.model;
  const plan = attempt?.plan;
  const intent = plan?.intent;
  const condition = attempt?.verification?.evaluation ?? run.evaluation;
  const method = node?.test || node?.implementation_check || intent?.test || attempt?.goal;
  const actual = attempt?.report_sections?.method;
  const conditions = [
    node?.test && node.implementation_check ? t("Implementation check\n") + node.implementation_check : null,
    node?.prediction ? t("Expected result\n") + node.prediction : null,
    condition?.command ? t("Evaluation command\n") + condition.command : null].filter(Boolean).join("\n\n");
  const specifics = detailGroup(t("Experiment plan"),
    actual && method !== actual ? section(t("Original test"), method) : null,
    intent ? section(t("Shared plan · v{0}", plan.revision),
      [intent.question, intent.mechanism, intent.test].filter(Boolean).join("\n")) : null,
    section(t("What this test can tell us"), intent?.learning),
    fold(t("Assumptions, inputs and conditions"), [intent?.assumptions, intent?.inputs, intent?.conditions].filter(Boolean).join("\n")),
    referenceGroup(t("Similar plans at submission"), plan?.compared?.map((other) => other.attempt_id)),
    section(t("Why proceed or revise"), intent?.rationale),
    fold(t("Sources and their influence"), attempt?.report_sections?.sources?.join("\n")),
    section(t("Screening and selection"), attempt?.screening_plan),
    referenceGroup(t("Alternative hypotheses"), attempt?.compared_with),
    fold(t("Test conditions"), conditions));
  return detailGroup(actual ? t("What changed") : t("Test procedure"),
    (actual || method) && element("p", "detail-block", actual || method),
    fold(t("Plan and comparison criteria"), specifics));
}

function attemptResult(attempt) {
  const {run} = state.model;
  const observation = attempt.observation;
  const baseline = run.baseline_observation;
  const control = observation?.control_observation;
  const sameContract = !observation?.contract_id || observation.contract_id === baseline?.contract_id;
  const outcome = attempt.status === "completed"
    ? attempt.report_sections?.outcome ?? (!observationOutcome(observation) ? attempt.report : null) : null;
  const independent = observationDetails(t("Independent evaluation"), observation, control ?? (sameContract ? baseline : null), control ? t("Control") : t("Baseline"));
  const comparator = observationDetails(t("Control result"), control);
  let details;
  if (independent || comparator) {
    details = element("details", "detail-fold");
    details.append(element("summary", "", t("Evaluation details")), ...[independent, comparator].filter(Boolean));
  }
  const interpretation = attempt.review?.finding || observation?.summary || outcome;
  const finding = interpretation?.split(/\n\s*\n/)[0];
  const advice = (attempt.advice ?? []).map(({proposal, decision}) => {
    const status = decision ? {pursue: t("Adopted"), combine: t("Combined with another proposal"), defer: t("Deferred")}[decision.disposition] : t("Awaiting decision");
    return section(t("Proposal · ") + status, decision
      ? [proposal, t("Decision — ") + decision.choose, t("Rationale — ") + decision.reason].join("\n") : proposal);
  });
  return [
    finding && element("p", "detail-block reading-lead", finding),
    details ? evidenceLine(observation) : null,
    section(t("Error"), observation?.error ?? attempt.failure?.error ?? attempt.error, "detail-block error-text"),
    section(t("Workspace retained after save failure"), attempt.retained_workspace),
    section(t("Limitations"), attempt.review?.doubt ?? attempt.report_sections?.limitations),
    section(t("Next question"), attempt.review?.next_action ?? attempt.report_sections?.next_check),
    ...advice,
    details,
    interpretation !== finding && interpretation !== outcome && fold(t("Interpretation"), interpretation),
    outcome !== finding && fold(t("Executor findings"), outcome),
    fold(t("Screening results"), attempt.report_sections?.screening_results),
  ];
}

function workDetails(node, attempt) {
  const actions = element("div", "work-actions");
  if (attempt.session_id || attempt.report || ["running", "interrupted", "failed", "completed"].includes(attempt.status)) {
    actions.append(button(t("View log"), "outline-button", () => openSelection(node.id, attempt.id, {tab: "activity"}), "open-activity"));
  }
  if (attempt.artifact) {
    actions.append(button(t("View diff"), "outline-button", () => openSelection(node.id, attempt.id, {tab: "diff"}), "open-diff"));
  }
  const work = attempt.report_sections?.work;
  const legacyReport = !attempt.report_sections &&
    (attempt.status !== "completed" || observationOutcome(attempt.observation)) ? attempt.report : null;
  const reportLabel = attempt.status === "completed" ? t("Executor report") : t("Executor progress");
  return [
    attempt.provider ? element("div", "secondary", executorLabel(attempt)) : null,
    actions.childElementCount ? actions : null,
    fold(t("Changes and commands"), work),
    ...compactReport(reportLabel, legacyReport),
    fold(t("Executor instructions"), attempt.goal),
    fold(t("Final Executor output"), attempt.report),
    fold(t("Git history"), attempt.git_commit
      ? [attempt.git_base && t("Base  ") + attempt.git_base, t("Artifact  ") + attempt.git_commit].filter(Boolean).join("\n")
      : null),
  ];
}

function effortLabel(effort) {
  if (!effort?.attempts) return t("Pending");
  return [[t("Trials"), effort.attempts], [t("Evaluated trials"), effort.evaluated], [t("Reports"), effort.reports],
          [t("In progress"), effort.in_flight], [t("Cached"), effort.reused], [t("Unresolved"), effort.unresolved]]
    .filter(([, n]) => n).map(([label, n]) => label + " " + n).join(" · ");
}

function mapField(field, strategy) {
  const box = element("section", "map-field");
  const link = button(field.name, "text-link", () => openSelection(field.branch_id));
  box.append(link, element("span", "secondary", effortLabel(field.effort)));
  box.append(element("p", "detail-block", field.relevance));
  const approaches = strategy.directions.filter((row) => row.approach?.field_id === field.id);
  for (const row of approaches) {
    const line = element("div", "map-approach");
    line.append(button(row.approach.name, "text-link", () => openSelection(row.branch_id)),
      element("span", "secondary", effortLabel(row.effort)));
    box.append(line);
  }
  if (!approaches.length) box.append(element("p", "secondary", field.open_question || t("No approaches yet")));
  return box;
}

function decisionText(strategy, row) {
  return strategy.decisions.filter((d) => d.direction === row.id).map((d) =>
    (d.disposition === "defer" ? t("Deferred — ") : t("Strategy — ")) + d.choose + t("\nRationale — ") + d.reason +
    (d.alternative ? t("\nAlternative — ") + d.alternative : "") + (d.reconsider_when ? t("\nRevisit when — ") + d.reconsider_when : "")).join("\n\n");
}

function strategyDetails(strategy) {
  if (!strategy) return null;
  return detailGroup(t("Solution map"),
    section(t("Problem formulation"), strategy.problem),
    ...(strategy.fields ?? []).map((field) => mapField(field, strategy)),
    ...strategy.directions.filter((row) => !row.approach).map((row) => fold(row.question,
      [row.assumption, effortLabel(row.effort), decisionText(strategy, row)].filter(Boolean).join("\n\n"))),
    ...strategy.unconsidered.map((p) => referenceGroup(t("Open proposal · ") + p.proposal, [p.attempt_id])),
    referenceGroup(t("New evidence to consider"), strategy.decisions.flatMap((d) => d.new_results)));
}

function nodeDetails(node) {
  const {run, attempts, stagnation, final} = state.model;
  const synthesis = node.knowledge?.synthesis;
  const notes = [
    section(t("Why priority decreased"), node.deferred?.reason),
    referenceGroup(t("Basis for priority"), node.deferred?.evidence),
    ...stagnation.filter((row) => row.branch_id === node.id).flatMap((notice) => [
      section(t("Stagnation detected"), notice.family), referenceGroup(t("Supporting evidence"), notice.evidence?.map((item) => item.attempt_id)),
    ]),
  ];
  if (!node.parent_id) {
    const conclusion = run.conclusion ?? run.conclusion_proposal ?? run.checkpoint;
    const summaryLabel = run.conclusion ? t("Conclusion") : run.conclusion_proposal ? t("Proposed conclusion") : t("Checkpoint");
    const progress = state.model.exploration?.progress;
    return [
      recordHeading(t("Study summary")),
      strategyDetails(state.model.strategy),
      detailGroup(t("Assumptions"), fold(t("Research request"), run.user_request || run.goal),
        observationDetails(t("Baseline result"), run.baseline_observation),
        section(t("Baseline evaluation error"), run.baseline_observation?.error, "detail-block error-text")),
      testPlan(null, null),
      detailGroup(t("Results"), ...compactReport(summaryLabel, conclusion?.report),
        progress?.best.attempt_id ? referenceGroup(
          t("Best development candidate · ") + score(progress.best.score), [progress.best.attempt_id]) : null,
        progress?.improved_at.length ? section(t("New best results by completion order"),
          progress.improved_at.map((value) => t("Trial {0}", value)).join(t(", "))) : null,
        referenceGroup(t("Supporting trials"), conclusion?.evidence),
        ...synthesisDetails(synthesis),
        referenceGroup(t("Summary evidence"), synthesis?.evidence),
        ...compactReport(t("Coordinator report"), !conclusion && run.report),
        section(t("Study error"), run.error, "detail-block error-text"),
        final.status ? section(t("Holdout evaluation"), [status(final.status),
          final.candidate_result ? t("Baseline {0}  /  Candidate {1}", score(final.baseline_result?.score), score(final.candidate_result.score)) : null,
        ].filter(Boolean).join("\n")) : null,
        referenceGroup(t("Holdout candidate"), final.attempt_id ? [final.attempt_id] : []), ...notes),
      detailGroup(t("Execution"), attemptList(attempts)),
    ].filter(Boolean);
  }
  if (node.kind) {
    const strategy = state.model.strategy;
    const field = strategy.fields.find((f) => f.branch_id === node.id);
    const row = strategy.directions.find((d) => d.branch_id === node.id);
    const data = field ?? row;
    return [
      recordHeading(node.title, status(node.kind) + (node.replaced ? t(" · Superseded") : "")),
      ...synthesisDetails(synthesis),
      detailGroup(field ? t("Relevance") : row ? t("Method") : t("Overview"),
        element("p", "detail-block", node.hypothesis),
        section(t("Techniques"), row?.approach?.practices.map((p) => "・" + p).join("\n")),
        section(t("Research question"), row?.question), section(t("Conditions"), row?.assumption),
        section(t("Open question"), field?.open_question), fold(t("Sources"), data?.sources?.join("\n"))),
      detailGroup(t("Progress"), data && element("p", "secondary", effortLabel(data.effort)),
        referenceGroup(field ? t("Approach") : t("Hypotheses and investigations"), node.children),
        row && fold(t("Rationale and conditions for review"), decisionText(strategy, row)),
        referenceGroup(t("Basis for findings"), synthesis?.evidence),
        referenceGroup(t("Related trials"), row?.related_attempts), ...notes),
    ].filter(Boolean);
  }
  const trials = attempts.filter((item) => node.attempt_ids.includes(item.id));
  const active = trials.find((trial) => activeStatuses.has(trial.status));
  const settled = trials.filter((trial) => !activeStatuses.has(trial.status));
  const latest = settled.reduce((last, trial) =>
    (trial.observation_revision ?? 0) >= (last?.observation_revision ?? 0) ? trial : last, null);
  const results = latest ? attemptResult(latest).filter(Boolean) : [];
  const work = active ?? latest;
  const phase = work ? attemptStatus(work) : node.status;
  return [
    recordHeading(hypothesisTitle(node), t("Hypothesis"), phase),
    node.origin_id && node.origin_id !== node.parent_id ? referenceGroup(t("Origin"), [node.origin_id]) : null,
    hypothesisContext(node, work),
    testPlan(node, work),
    detailGroup(t("Results"), ...compactReport(t("Branch summary"), synthesis?.summary),
      referenceGroup(t("Basis for findings"), synthesis?.evidence),
      latest ? (trials.length > 1 ? element("p", "secondary", t("Latest result · ") + attemptTitle(latest)) : null) :
        element("p", "secondary", active ? t("Waiting for results") : t("No trial results yet")),
      ...(latest && !results.length ? [element("p", "secondary", t("No results recorded"))] : results),
      section(t("Next check"), synthesis?.open_question), ...notes),
    detailGroup(t("Execution"), ...(work ? workDetails(node, work) : []), attemptList(trials),
      node.branch_history?.length > 1 ? fold(t("Branch history"), node.branch_history.map((entry) =>
        (entry.action === "reopen" ? t("Priority reconsidered") : t("Priority lowered")) + " · " + entry.reason).join("\n")) : null),
  ].filter(Boolean);
}

function synthesisDetails(synthesis) {
  if (!synthesis) return [];
  const lead = synthesis.takeaway || synthesis.latest_addition;
  return [
    synthesis.has_new_observations && element("p", "wiki-warning", t("The supporting evidence has changed since this summary.")),
    section(synthesis.latest_addition ? t("Latest update") : t("Current assessment"), lead || synthesis.summary, "detail-block reading-lead"),
    section(t("Next check"), synthesis.open_question),
    lead && lead !== synthesis.summary && fold(t("Full summary"), synthesis.summary),
  ].filter(Boolean);
}

function attemptDetails(node, attempt) {
  const result = attemptResult(attempt).filter(Boolean);
  const pending = activeStatuses.has(attempt.status);
  return [
    recordHeading(attemptTitle(attempt), attempt.routing_reason === "strategy_review" ? t("Strategy review") : t("Trials"), attemptStatus(attempt)),
    hypothesisContext(node, attempt),
    testPlan(node, attempt),
    detailGroup(t("Results"), ...(result.length ? result :
      [element("p", "secondary", pending ? t("Waiting for results") : t("No results recorded"))])),
    detailGroup(t("Execution"), ...workDetails(node, attempt)),
  ].filter(Boolean);
}

function renderBreadcrumbs(node, attempt) {
  const bar = $("breadcrumbs");
  const crumbs = [];
  if (node?.parent_id || attempt) {
    crumbs.push(button(t("Study summary"), "text-link", () => openSelection(state.runId), "crumb-overview"));
    if (node?.parent_id && attempt) {
      const name = hypothesisTitle(node);
      crumbs.push(element("span", "trail-separator", "/"));
      crumbs.push(button(name, "text-link", () => openSelection(node.id), "crumb-hypothesis"));
    }
    crumbs.push(element("span", "trail-separator", "/"),
      element("span", "", attempt ? t("Trial details") : node?.kind ? status(node.kind) : t("Hypothesis details")));
  }
  replace(bar, ...crumbs);
  bar.hidden = crumbs.length === 0;
}
function renderInspector() {
  const attempt = currentAttempt();
  const node = currentNode() ?? state.model.hypotheses[0];
  const page = state.trail === "wiki" && !attempt && wiki.entry(node.id);
  if (!page) delete $("detail").dataset.page;
  if (state.tab === "diff" && !attempt?.artifact) state.tab = "detail";
  if (state.tab === "activity" && !attempt) state.tab = "detail";
  renderBreadcrumbs(node, attempt);
  $("detail").hidden = state.tab !== "detail";
  $("diff").hidden = state.tab !== "diff";
  $("activity").hidden = state.tab !== "activity";
  if (state.tab === "diff") {
    $("diff-title").textContent = attemptTitle(attempt);
    void loadDiff(attempt);
  } else if (state.tab === "activity") {
    $("activity-title").textContent = attemptTitle(attempt);
    void loadActivity();
  } else {
    if (page) void wiki.renderPage(page);
    else replace($("detail"), ...(attempt ? attemptDetails(node, attempt) : nodeDetails(node)));
  }
}
function selectTab(tab) {
  state.tab = tab;
  saveRoute();
  renderInspector();
  focusRecord();
}
function renderTrail() {
  for (const button of document.querySelectorAll(".trail-tabs button")) {
    button.setAttribute("aria-pressed", String(button.dataset.trail === state.trail));
  }
  document.querySelector(".panes").classList.toggle("reading", state.trail === "wiki");
  $("wiki").hidden = state.trail !== "wiki";
  $("tree-panel").hidden = state.trail !== "tree";
  $("history").hidden = state.trail !== "history";
  if (state.trail === "wiki") {
    wiki.renderIndex();
  } else if (state.trail === "history") {
    renderHistory();
    void loadHistory();
  } else {
    renderTree();
  }
}
function selectTrail(trail) {
  state.trail = trail;
  if (trail === "wiki") {
    let node = currentNode();
    while (node && !wiki.entry(node.id)) node = state.model.hypotheses.find(h => h.id === node.parent_id);
    state.nodeId = node?.id ?? state.runId;
    state.tab = "detail";
    state.attemptId = null;
  }
  saveRoute();
  renderTrail();
  renderInspector();
  if (trail === "tree") showTreeNode(state.nodeId, true);
}

function renderActivity(entries) {
  const toolLabels = {commandExecution: t("Shell"), Bash: t("Shell"), fileChange: t("File change"),
                      mcpToolCall: t("MCP tool"), webSearch: t("Web search"), dynamicToolCall: t("Tool")};
  const rows = entries.map((entry) => {
    const row = element("li", "activity-row");
    const tool = toolLabels[entry.name] ?? entry.name ?? t("Tool");
    const heading = {message: t("Executor message"), saved_report: t("Saved Executor output"), tool_start: tool + t(" started"),
                     tool_result: tool + t(" result"), progress: tool}[entry.kind] ?? tool;
    const suffix = typeof entry.exit_code === "number" ? t(" · Exit code ") + entry.exit_code
      : entry.status === "failed" ? t(" · Failed") : "";
    const output = [entry.command ? "$ " + entry.command : null, entry.text].filter(Boolean).join("\n\n");
    if (!output) {
      row.textContent = heading + suffix;
    } else {
      const disclosure = element("details", "activity-fold");
      const label = element("summary", "", heading + suffix);
      label.dataset.foldKey = String(entry.seq);
      label.dataset.focusKey = "activity-" + entry.seq;
      disclosure.append(label, element("pre", "activity-output", output));
      if (entry.truncated) disclosure.append(element("p", "secondary", t("Long output truncated.")));
      row.append(disclosure);
    }
    return row;
  });
  replace($("activity-entries"), ...rows);
}

async function loadActivity(older = false) {
  const attemptId = state.attemptId;
  const key = state.runId + "/" + attemptId;
  if (state.tab !== "activity" || !attemptId) return;
  if (activityView?.key !== key) {
    activityView = {key, entries: [], before: null, source: null, older: false, loading: false};
    $("activity-status").textContent = t("Loading log…");
    $("older-activity").hidden = true;
    replace($("activity-entries"));
  }
  const view = activityView;
  if (view.loading || (older && view.before === null)) return;
  view.loading = true;
  $("older-activity").disabled = true;
  const isCurrent = () => view === activityView && state.tab === "activity" &&
    key === state.runId + "/" + state.attemptId;
  try {
    const query = older ? "?before=" + view.before : "";
    const response = await fetch(apiPath() + "/attempts/" + encodeURIComponent(attemptId) + "/activity" + query);
    if (!response.ok) throw new Error(t("Could not load the activity log."));
    const data = await response.json();
    if (!isCurrent()) return;
    const sameSource = view.source === data.source;
    const history = sameSource && (view.older || older) ? view.entries : [];
    const merged = new Map([...history, ...data.entries].map((entry) => [entry.seq, entry]));
    const entries = [...merged.values()].sort((a, b) => a.seq - b.seq);
    const report = data.source === "progress" ? currentAttempt()?.report : null;
    const display = report ? [...entries, {seq: "saved-report", kind: "saved_report", text: report}] : entries;
    const revision = JSON.stringify(display);
    if (view.revision !== revision) renderActivity(display);
    if (older || !view.older || !sameSource) view.before = data.before;
    Object.assign(view, {entries, revision, source: data.source, older: sameSource && (older || view.older)});
    $("older-activity").hidden = view.before === null;
    $("activity-status").textContent = data.source === "progress" && entries.length
      ? t("Tool calls are available for this trial.")
      : entries.length ? "" : report ? t("Showing saved Executor output.") :
        currentAttempt()?.status === "running" ? t("Waiting for activity.") : t("No activity recorded for this trial.");
  } catch (error) {
    if (isCurrent()) $("activity-status").textContent = error.message;
  } finally {
    view.loading = false;
    if (isCurrent()) $("older-activity").disabled = false;
  }
}

async function loadDiff(attempt) {
  const runId = state.runId;
  const basis = $("against").value;
  const key = `${runId}/${attempt.id}/${attempt.artifact}/${basis}`;
  const patch = $("patch");
  const isCurrent = () => state.runId === runId && state.tab === "diff" &&
    currentAttempt()?.id === attempt.id && $("against").value === basis;
  if (patch.dataset.key === key || patch.dataset.pending === key) return;
  patch.dataset.pending = key;
  delete patch.dataset.key;
  patch.textContent = t("Loading diff…");
  try {
    let data = state.diffCache.get(key);
    if (!data) {
      const response = await fetch(`${apiPath()}/attempts/${encodeURIComponent(attempt.id)}/diff?against=${basis}`);
      data = await response.json();
      if (!response.ok) throw new Error(data.error);
      state.diffCache.set(key, data);
    }
    if (!isCurrent()) return;
    const lines = data.diff.trimEnd().split("\n").map((line) => {
      const type = /^(---|\+\+\+|@@)/.test(line) ? " meta" : line.startsWith("+") ? " add" : line.startsWith("-") ? " remove" : "";
      return element("span", "patch-line" + type, line || " ");
    });
    const fragment = document.createDocumentFragment();
    for (const line of lines) fragment.append(line);
    patch.replaceChildren(fragment);
    patch.dataset.key = key;
    patch.scrollTop = 0;
  } catch (error) {
    if (isCurrent()) {
      patch.textContent = error.message || t("Could not load the diff.");
    }
  } finally {
    if (patch.dataset.pending === key) delete patch.dataset.pending;
  }
}
function renderHistory(error = "") {
  const attempts = new Map(state.model.attempts.map((item) => [item.id, item]));
  const nodes = new Map(state.model.hypotheses.map((item) => [item.id, item]));
  const rows = state.events.map((event) => {
    const row = element("li", "event");
    row.dataset.tone = tone(event.data.status);
    const content = element("div");
    content.append(element("strong", "", actionName[event.type] || event.type),
                   element("span", "event-seq", "#" + event.seq));
    const {data} = event;
    const attempt = attempts.get(data.attempt_id || data.id);
    const node = nodes.get(data.id);
    if (data.item) content.append(element("span", "event-description secondary",
      `${data.role === "executor" ? "Executor" : "Coordinator"} · ${data.item}`));
    const info = element("span", "event-description");
    if (attempt) info.append(button(attemptTitle(attempt), "text-link",
      () => openSelection(attempt.hypothesis_id ?? attempt.id, attempt.id), "event-" + event.seq));
    else if (node && node.id !== state.runId) info.append(button(hypothesisTitle(node), "text-link",
      () => openSelection(node.id), "event-" + event.seq));
    else if (data.attempt_ids?.length) info.append(element("span", "secondary", t("Trials · {0}", data.attempt_ids.length)));
    if (info.hasChildNodes()) content.append(info);
    row.append(content);
    return row;
  });
  if (!rows.length || error) rows.push(element("li", "secondary", error || (state.historyLoading ? t("Loading history…") : t("No events yet."))));
  replace($("event-list"), ...rows);
  $("older").hidden = state.before === null;
  $("older").disabled = state.historyLoading;
}
async function loadHistory(older = false) {
  if (state.historyLoading || !state.model || (older && state.before === null)) return;
  const id = ++state.historyRequest;
  const tools = $("show-tools").checked;
  const query = new URLSearchParams({tools: tools ? "1" : "0"});
  if (older) query.set("before", state.before);
  state.historyLoading = true;
  if (state.trail === "history") renderHistory();
  let errorMessage = "";
  try {
    const response = await fetch(apiPath() + "/events?" + query);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    if (id !== state.historyRequest) return;
    const merged = new Map([...state.events, ...data.events].map((event) => [event.seq, event]));
    state.events = [...merged.values()].sort((left, right) => right.seq - left.seq);
    if (older || !state.older) state.before = data.before;
    state.older ||= older;
  } catch (error) {
    errorMessage = error.message || t("Could not load history.");
  } finally {
    if (id === state.historyRequest) {
      state.historyLoading = false;
      if (state.trail === "history") renderHistory(errorMessage);
    }
  }
}

function updateStudy(reveal = false) {
  const attempt = currentAttempt();
  state.attemptId = attempt?.id ?? null;
  state.nodeId = attempt ? (attempt.hypothesis_id ?? attempt.id) : (currentNode()?.id ?? state.runId);
  if (reveal) revealSelected();
  $("empty").hidden = true;
  $("study").hidden = false;
  summary();
  renderTrail();
  renderInspector();
}
async function loadStudy() {
  if (!state.runId) return;
  const request = ++state.snapshotRequest;
  const headers = state.etag ? {"If-None-Match": state.etag} : {};
  try {
    const response = await fetch(apiPath(), {headers, cache: "no-store"});
    if (request !== state.snapshotRequest) return;
    if (response.status === 304) return;
    const data = await response.json();
    if (request !== state.snapshotRequest) return;
    if (!response.ok) throw new Error(data.error);
    const firstView = !state.model;
    state.model = data;
    state.etag = response.headers.get("ETag");
    updateStudy(firstView);
  } catch (error) {
    if (request !== state.snapshotRequest) return;
    if (!state.model) empty(t("Cannot display this study"), error.message);
    reportConnection(t("Loading error"), true);
  }
}
async function refresh() {
  try {
    const response = await fetch("/api/studies", {cache: "no-store"});
    if (!response.ok) throw new Error(t("Could not load studies."));
    const data = await response.json();
    $("project-name").textContent = data.project;
    const changed = JSON.stringify(state.runs) !== JSON.stringify(data.studies);
    state.runs = data.studies;
    if (changed || !$("run-list").childNodes.length) renderRuns();
    reportConnection(t("Live"));
    if (!state.runId) {
      const first = state.runs.find((item) => activeStatuses.has(item.status)) ?? state.runs[0];
      if (first) selectRun(first.id, {fromURL: true});
      else empty(t("No studies yet"), t("Start a study in your Eevee session to see it here."));
    } else {
      await loadStudy();
    }
  } catch (error) {
    reportConnection(t("Reconnecting"), true);
    if (!state.model) empty(t("Cannot display this study"), error.message);
  }
}
let timer;
async function poll() {
  window.clearTimeout(timer);
  $("refresh").disabled = true;
  try {
    await refresh();
    if (state.tab === "activity") await loadActivity();
  }
  finally {
    $("refresh").disabled = false;
    timer = window.setTimeout(poll, 2500);
  }
}

Object.assign(state, readRoute());
$("refresh").addEventListener("click", poll);
$("run-search").addEventListener("input", renderRuns);
$("tree-search").addEventListener("input", () => renderTree({resetView: true}));
$("tree-filter").addEventListener("change", () => renderTree({resetView: true}));
$("zoom-in").addEventListener("click", () => zoomTree(1.25));
$("zoom-out").addEventListener("click", () => zoomTree(0.8));
$("fit-tree").addEventListener("click", fitTree);
$("older").addEventListener("click", () => loadHistory(true));
$("show-tools").addEventListener("change", () => {
  state.historyRequest++;
  Object.assign(state, {historyLoading: false, events: [], before: null, older: false});
  renderHistory();
  void loadHistory();
});
$("against").addEventListener("change", () => {
  void loadDiff(currentAttempt());
});
$("back-detail").addEventListener("click", () => selectTab("detail"));
$("back-from-activity").addEventListener("click", () => selectTab("detail"));
$("older-activity").addEventListener("click", () => loadActivity(true));
for (const tab of document.querySelectorAll(".trail-tabs button")) tab.addEventListener("click", () => selectTrail(tab.dataset.trail));
const picker = $("run-picker");
picker.addEventListener("toggle", () => {
  if (picker.open) $("run-search").focus();
});
document.addEventListener("click", (event) => {
  if (picker.open && !picker.contains(event.target)) picker.open = false;
  const live = $("live-picker");
  if (live.open && !live.contains(event.target)) live.open = false;
});
picker.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && picker.open) {
    picker.open = false;
    $("run-picker-toggle").focus();
  }
});
document.querySelector(".skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  $("workspace").focus();
});
window.addEventListener("popstate", applyRoute);

const viewport = $("tree");
let drag;
viewport.addEventListener("pointerdown", (event) => {
  if (event.pointerType !== "mouse" || event.button !== 0 || event.target.closest("button")) return;
  drag = {x: event.clientX + viewport.scrollLeft, y: event.clientY + viewport.scrollTop};
  viewport.dataset.dragging = "";
  viewport.setPointerCapture(event.pointerId);
});
viewport.addEventListener("pointermove", (event) => {
  if (drag) viewport.scrollTo(drag.x - event.clientX, drag.y - event.clientY);
});
viewport.addEventListener("lostpointercapture", () => {
  drag = null;
  delete viewport.dataset.dragging;
});
void poll();
