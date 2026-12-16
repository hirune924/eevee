import {researchWiki} from "./wiki.js";

const $ = (id) => document.getElementById(id);
const byStatus = {
  field: "研究分野", approach: "アプローチ", shared: "共通・未分類",
  root: "起点", running: "実行中", queued: "待機中", pending: "未着手", tested: "検証済み",
  needs_retry: "要再試行", unconfirmed: "提出種別の確認が必要", completed: "完了", failed: "失敗",
  paused: "一時停止", pausing: "停止処理中", cancelling: "取消処理中", cancelled: "取消済み",
  interrupted: "中断", incomplete: "未完了", unknown: "結果不明", adopted: "採用",
  baseline_retained: "基準を維持", undetermined: "判定不能", frozen: "候補を固定", evaluating: "採点中",
  measured: "採点済み", unscored: "採点なし", execution_error: "実行エラー", invalid: "評価条件が不一致",
  unchanged: "変更なし", evaluation_error: "評価失敗", implementation_failed: "実装確認に失敗",
  observed: "評価結果あり", reported: "報告あり", passed: "合格", check_failed: "不合格", not_assessed: "未確認",
};
const checkLabels = {passed: "合格", failed: "不合格", not_assessed: "未確認"};
const actionName = {
  "workspace.retained": "作業コピーを保留", "history.unavailable": "Git履歴の記録に失敗",
  "experiment.plan_published": "実験計画を共有", "strategy.updated": "探索方針を更新",
  "run.created": "研究を登録", "run.running": "研究を開始", "run.resuming": "研究を再開",
  "run.incomplete": "研究は未完了", "run.paused": "研究を一時停止", "run.interrupted": "研究が中断",
  "run.failed": "研究でエラー", "run.cancelled": "研究を取り消し", "run.completed": "研究が完了",
  "hypothesis.proposed": "仮説を登録", "hypothesis.summarized": "仮説の知見を更新",
  "hypothesis.pruned": "枝の過去の判断を記録", "hypothesis.deferred": "枝の優先度を下げた理由を記録",
  "hypothesis.reopened": "枝の優先度を再検討",
  "attempt.queued": "試行を委譲", "attempt.running": "試行を開始", "attempt.artifact_saved": "成果物を保存",
  "attempt.completed": "試行が終了", "attempt.failed": "試行が失敗", "attempt.interrupted": "試行が中断",
  "attempt.unknown": "試行の結果が不明", "attempt.reviewed": "試行の結果を見直し", "evaluation.baseline": "基準を計測",
  "evaluation.duplicate": "同じ条件の評価を検出", "research.observations_delivered": "観測をCoordinatorへ共有",
  "research.conclusion_proposed": "Coordinatorが終了を提案", "research.concluded": "研究の結論を記録",
  "research.checkpoint": "研究の途中経過を記録", "research.continued": "研究を継続",
  "approval.requested": "承認・確認を要求",
  "approval.answered": "承認・確認への回答", "approval.expired": "承認・確認が失効",
  "approval.reused": "以前の承認を再利用", "user.direction_recorded": "ユーザーの指示を記録",
  "user.request_recovered": "会話から依頼を復元", "research.stagnation": "探索の停滞を検知",
  "session.connected": "エージェントが接続", "session.restored_from_study": "研究の記録から会話を再構成",
  "session.model_resolved": "研究で使うモデルを記録",
  "session.progress": "ツール操作", "final.frozen": "候補を固定", "final.evaluating": "保持セットの採点を開始",
  "final.baseline_measured": "保持セットで基準を計測", "final.completed": "保持セットの採点が終了",
};
const providers = {codex: "Codex", claude: "Claude Code"};
const routingReasons = {
  primary: "メイン担当", independent: "独立した調査", new_direction: "新しい解法の検証",
  share: "設定した割合に応じて担当", continuation: "前の試行を継続", strategy_review: "戦略相談",
};
function executorLabel(item) {
  return [providers[item.provider], item.model ?? item.requested_model, routingReasons[item.routing_reason]]
    .filter(Boolean).join(" · ");
}
const activeStatuses = new Set(["queued", "running", "pausing", "cancelling"]);
const formatter = new Intl.NumberFormat("ja-JP", {maximumSignificantDigits: 7});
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
  if (!first) return "名称未設定の研究";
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
  empty("研究ランを読み込み中", "");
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
  if (!rows.length) rows.push(element("p", "secondary", term ? "一致する研究ランはありません。" : "保存済みの研究ランはありません。"));
  replace($("run-list"), ...rows);
}
function summary() {
  const {run, attempts, approvals} = state.model;
  if ($("usage-dialog").open) renderUsage();
  $("study-title").textContent = title(run.goal);
  $("current-run-label").textContent = title(run.goal, 64);
  const primary = providers[run.provider] || run.provider;
  const model = run.model ?? run.resolved_models?.[run.provider];
  $("study-meta").replaceChildren(badge(run.status), element("span", "", run.secondary ? "メイン " + primary : primary),
    ...(model ? [element("span", "study-id", model)] : []));
  if (run.secondary) {
    const {provider, ratio} = run.secondary;
    const count = attempts.filter(t => t.provider === provider).length;
    const all = attempts.filter(t => t.provider).length;
    const target = ratio ? "目安 " + Number((100 * ratio).toFixed(2)) + "%" : "戦略相談のみ";
    const label = ["サブ " + providers[provider], run.secondary.model ?? run.resolved_models?.[provider],
      all ? `担当 ${count}/${all}件` : null, target].filter(Boolean).join(" · ");
    $("study-meta").append(element("span", "", label));
  }
  const live = attempts.filter((item) => activeStatuses.has(item.status));
  const stats = [["試行", attempts.length]];
  const waiting = live.filter((attempt) => attempt.status === "queued").length;
  if (live.length > waiting) stats.push(["実行中", live.length - waiting]);
  if (waiting) stats.push(["待機中", waiting]);
  const observed = attempts.filter((item) => observationOutcome(item.observation)).length;
  const reports = attempts.filter((item) => attemptStatus(item) === "reported").length;
  if (observed) stats.push(["評価結果あり", observed]);
  if (reports) stats.push(["Executor報告", reports]);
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
    `承認・確認待ち · ${approval.role === "executor" ? "Executor" : "Coordinator"} · ${approval.operation}`));
  if (!active.childNodes.length) active.append(element("span", "", "Coordinatorが作業中"));
  replace(now, active);
}

const tokenCount = n => n.toLocaleString("ja-JP");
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
    replace($("usage-body"), element("p", "secondary", "この研究にはまだトークンの記録がありません。"));
    return;
  }
  const scroll = element("div", "usage-scroll");
  const table = element("table");
  scroll.append(table);
  const header = table.createTHead().insertRow();
  for (const label of ["集計対象", "入力合計", "未キャッシュ", "再利用", "再利用率", "出力"]) {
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
  row(roles, "全体", usage.total);
  row(roles, "Coordinator", usage.coordinator);
  row(roles, "Executor 合計", usage.executor);
  if (state.model.run.secondary) {
    const byProvider = table.createTBody();
    for (const key of [state.model.run.provider, state.model.run.secondary.provider]) {
      row(byProvider, providers[key] + " 合計", usage.providers?.[key]);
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
  const note = element("p", "secondary", "研究用のセッションが報告した分を集計しています。入力合計は未キャッシュ分と再利用分の合計です。記録がない項目は「—」で表示します。");
  const written = usage.total.cache_creation_tokens;
  if (written) note.append(" 未キャッシュ分にはキャッシュ作成 " + tokenCount(written) + " を含みます。");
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
  return branch.parent_id ? hypothesisTitle(branch) : branch.problem ? "課題の捉え方" : "研究目標";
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
      facts.append(element("span", "", branch.evidence.observation ? "評価結果あり" : "報告あり"));
    }
  }
  const observation = root ? state.model.run.baseline_observation : branch.evidence?.observation;
  const extra = evidenceLine(observation, branch.evidence?.report_sections?.outcome ?? branch.evidence?.report, root);
  const summary = element("span", "tree-card-summary");
  const counts = branch.descendants;
  if (branch.kind) {
    const effort = branch.mapRow?.effort;
    if (branch.replaced) facts.append(element("span", "", "旧方針"));
    else if (counts.running) facts.append(badge("running"));
    else if (counts.queued) facts.append(badge("queued"));
    extra.textContent = branch.hypothesis;
    if (effort?.attempts) summary.textContent = effortLabel(effort);
    else if (branch.kind === "field") summary.textContent = branch.children.length
      ? "アプローチ " + branch.children.length + "件 · 未着手" : "アプローチ未整理";
    else if (branch.kind === "approach" && !branch.replaced) summary.textContent = branch.children.length
      ? "仮説 " + branch.children.length + "件 · 未着手" : "仮説未登録";
    else summary.textContent = "配下 " + counts.size + "件";
    summary.title = summary.textContent;
  } else if (collapsed) {
    const details = [[counts.running, "実行中"], [counts.queued, "待機中"], [counts.evidence, "観測・報告"], [counts.pending, "未着手"]];
    summary.textContent = details.filter(([count]) => count).map(([count, word]) => word + " " + count).join(" · ") ||
      ("配下 " + counts.size + "件");
    summary.title = summary.textContent;
  } else if (branch.trials.length) {
    summary.textContent = branch.trials.length + " 試行";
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
    toggle.setAttribute("aria-label", (collapsed ? "展開 " : "折りたたむ ") + label + " · " + counts.size + "件");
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
  $("live-label").textContent = "実行中へ · " + live.length;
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
  if (/^(?:```(?:json)?\s*)?\{/.test(report.trimStart())) return [fold(label + "を見る", report)];
  const prose = report.replace(/^\s*#{1,6}[^\S\n]+.*$/gm, "").trim();
  if (!prose) return [fold(label + "を見る", report)];
  if (prose.length <= 300) return [section(label, prose)];
  const first = prose.split(/\n\s*\n/)[0].replace(/\*\*([^*]+)\*\*/g, "$1");
  const preview = first.length > 260 ? first.slice(0, 260) + "…" : first;
  return [section(label, preview), fold(label + "の全文", report)];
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
    : improvement === 0 ? "同点" : `${improvement > 0 ? "+" : "−"}${score(Math.abs(improvement))}`;
  const el = element("span", "comparison", value);
  el.dataset.tone = improvement > 0 ? "good" : improvement < 0 ? "error" : "neutral";
  return el;
}

function evidenceLine(observation, report, baseline = false) {
  const line = element("span", "evidence-line");
  const outcome = observationOutcome(observation);
  const prefix = baseline ? "基準 " : "";
  const labels = Object.entries(checkLabels).flatMap(([key, label]) => {
    const count = Object.values(observation?.checks ?? {}).filter((item) => item.status === key).length;
    return count ? [label + " " + count] : [];
  });
  const metrics = Object.keys(observation?.metrics ?? {}).length;
  if (metrics) labels.push(metrics + " 指標");
  if (labels.length) line.textContent = prefix + labels.join(" · ");
  else if (outcome === "measured") {
    const metric = observation.metric || state.model.run.evaluation?.metric;
    line.append(element("span", "", prefix + (metric ? metric + " " : "") + score(observation.score)));
    const improvement = observation.comparisons?.baseline?.improvement;
    if (Number.isFinite(improvement)) {
      const delta = changeValue(improvement);
      delta.title = "基準からの改善";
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
  box.append(element("h3", "", "試行結果"));
  if (!items.length) {
    box.append(element("p", "secondary", "まだ実行された試行はありません。"));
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
    if (phase === "unchanged") result.title = "保存した成果物は試行の開始時点と同じです";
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

function observationDetails(label, observation, reference = null, referenceLabel = "基準") {
  const outcome = observationOutcome(observation);
  if (!outcome) return null;
  const box = element("section", "detail-section");
  box.append(element("h3", "", label));
  if (outcome === "passed" || outcome === "check_failed") box.append(badge(outcome));
  if (observation.summary) box.append(element("p", "detail-block", observation.summary));

  const metrics = Object.entries(observation.metrics ?? {});
  if (outcome === "measured") {
    const name = observation.metric || state.model.run.evaluation?.metric || "スコア";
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
      const name = {baseline: "基準からの改善", starting_attempt: "開始候補からの改善",
                    best_at_dispatch: "試行開始時の最良候補からの改善"}[key] ?? key;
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
  return detailGroup("なぜ試すのか",
    lead && element("p", "detail-block", lead),
    fold("仮説と選んだ理由", background.join("\n\n")),
    referenceGroup("根拠になった試行", attempt?.based_on ?? node?.based_on),
    referenceGroup("出発点", attempt?.parent ? [attempt.parent] : []));
}

function testPlan(node, attempt) {
  const {run} = state.model;
  const plan = attempt?.plan;
  const intent = plan?.intent;
  const condition = attempt?.verification?.evaluation ?? run.evaluation;
  const method = node?.test || node?.implementation_check || intent?.test || attempt?.goal;
  const actual = attempt?.report_sections?.method;
  const conditions = [
    node?.test && node.implementation_check ? "実装の確認方法\n" + node.implementation_check : null,
    node?.prediction ? "期待する観測\n" + node.prediction : null,
    condition?.command ? "評価コマンド\n" + condition.command : null].filter(Boolean).join("\n\n");
  const specifics = detailGroup("実験計画",
    actual && method !== actual ? section("当初の検証内容", method) : null,
    intent ? section("共有した実験計画 · 第" + plan.revision + "版",
      [intent.question, intent.mechanism, intent.test].filter(Boolean).join("\n")) : null,
    section("新たに確かめたいこと", intent?.learning),
    fold("計画の前提・入力・条件", [intent?.assumptions, intent?.inputs, intent?.conditions].filter(Boolean).join("\n")),
    referenceGroup("計画共有時の類似候補", plan?.compared?.map((other) => other.attempt_id)),
    section("続行・変更の理由", intent?.rationale),
    fold("調査した資料と判断への影響", attempt?.report_sections?.sources?.join("\n")),
    section("予備比較と選び方", attempt?.screening_plan),
    referenceGroup("比較した仮説", attempt?.compared_with),
    fold("検証条件の詳細", conditions));
  return detailGroup(actual ? "何を試したか" : "検証内容",
    (actual || method) && element("p", "detail-block", actual || method),
    fold("実験計画と比較条件", specifics));
}

function attemptResult(attempt) {
  const {run} = state.model;
  const observation = attempt.observation;
  const baseline = run.baseline_observation;
  const control = observation?.control_observation;
  const sameContract = !observation?.contract_id || observation.contract_id === baseline?.contract_id;
  const outcome = attempt.status === "completed"
    ? attempt.report_sections?.outcome ?? (!observationOutcome(observation) ? attempt.report : null) : null;
  const independent = observationDetails("独立評価の結果", observation, control ?? (sameContract ? baseline : null), control ? "対照" : "基準");
  const comparator = observationDetails("対照の結果", control);
  let details;
  if (independent || comparator) {
    details = element("details", "detail-fold");
    details.append(element("summary", "", "評価の内訳を見る"), ...[independent, comparator].filter(Boolean));
  }
  const interpretation = attempt.review?.finding || observation?.summary || outcome;
  const finding = interpretation?.split(/\n\s*\n/)[0];
  const advice = (attempt.advice ?? []).map(({proposal, decision}) => {
    const status = decision ? {pursue: "採用", combine: "他の案と統合", defer: "保留"}[decision.disposition] : "判断待ち";
    return section("提案 · " + status, decision
      ? [proposal, "判断　" + decision.choose, "理由　" + decision.reason].join("\n") : proposal);
  });
  return [
    finding && element("p", "detail-block reading-lead", finding),
    details ? evidenceLine(observation) : null,
    section("エラー", observation?.error ?? attempt.failure?.error ?? attempt.error, "detail-block error-text"),
    section("保存できず残した作業コピー", attempt.retained_workspace),
    section("どこまで言えるか", attempt.review?.doubt ?? attempt.report_sections?.limitations),
    section("次に確かめたいこと", attempt.review?.next_action ?? attempt.report_sections?.next_check),
    ...advice,
    details,
    interpretation !== finding && interpretation !== outcome && fold("詳しい解釈", interpretation),
    outcome !== finding && fold("Executorが報告した結果", outcome),
    fold("予備比較の結果", attempt.report_sections?.screening_results),
  ];
}

function workDetails(node, attempt) {
  const actions = element("div", "work-actions");
  if (attempt.session_id || attempt.report || ["running", "interrupted", "failed", "completed"].includes(attempt.status)) {
    actions.append(button("作業ログを見る", "outline-button", () => openSelection(node.id, attempt.id, {tab: "activity"}), "open-activity"));
  }
  if (attempt.artifact) {
    actions.append(button("コード差分を見る", "outline-button", () => openSelection(node.id, attempt.id, {tab: "diff"}), "open-diff"));
  }
  const work = attempt.report_sections?.work;
  const legacyReport = !attempt.report_sections &&
    (attempt.status !== "completed" || observationOutcome(attempt.observation)) ? attempt.report : null;
  const reportLabel = attempt.status === "completed" ? "Executorの報告" : "Executorの途中経過";
  return [
    attempt.provider ? element("div", "secondary", executorLabel(attempt)) : null,
    actions.childElementCount ? actions : null,
    fold("変更内容と実行したコマンド", work),
    ...compactReport(reportLabel, legacyReport),
    fold("Executorへの指示", attempt.goal),
    fold("Executorの最終出力", attempt.report),
    fold("コードのGit履歴", attempt.git_commit
      ? [attempt.git_base && "出発点  " + attempt.git_base, "成果物  " + attempt.git_commit].filter(Boolean).join("\n")
      : null),
  ];
}

function effortLabel(effort) {
  if (!effort?.attempts) return "未着手";
  return [["試行", effort.attempts], ["評価", effort.evaluated], ["報告", effort.reports],
          ["進行中", effort.in_flight], ["再利用", effort.reused], ["未確定", effort.unresolved]]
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
  if (!approaches.length) box.append(element("p", "secondary", field.open_question || "アプローチ未整理"));
  return box;
}

function decisionText(strategy, row) {
  return strategy.decisions.filter((d) => d.direction === row.id).map((d) =>
    (d.disposition === "defer" ? "保留　" : "方針　") + d.choose + "\n理由　" + d.reason +
    (d.alternative ? "\n対案　" + d.alternative : "") + (d.reconsider_when ? "\n見直す条件　" + d.reconsider_when : "")).join("\n\n");
}

function strategyDetails(strategy) {
  if (!strategy) return null;
  return detailGroup("解法の地図",
    section("課題の捉え方", strategy.problem),
    ...(strategy.fields ?? []).map((field) => mapField(field, strategy)),
    ...strategy.directions.filter((row) => !row.approach).map((row) => fold(row.question,
      [row.assumption, effortLabel(row.effort), decisionText(strategy, row)].filter(Boolean).join("\n\n"))),
    ...strategy.unconsidered.map((p) => referenceGroup("未検討の提案 · " + p.proposal, [p.attempt_id])),
    referenceGroup("再検討に使える新しい結果", strategy.decisions.flatMap((d) => d.new_results)));
}

function nodeDetails(node) {
  const {run, attempts, stagnation, final} = state.model;
  const synthesis = node.knowledge?.synthesis;
  const notes = [
    section("優先度を下げた理由", node.deferred?.reason),
    referenceGroup("優先度の根拠", node.deferred?.evidence),
    ...stagnation.filter((row) => row.branch_id === node.id).flatMap((notice) => [
      section("停滞を検知", notice.family), referenceGroup("通知の根拠", notice.evidence?.map((item) => item.attempt_id)),
    ]),
  ];
  if (!node.parent_id) {
    const conclusion = run.conclusion ?? run.conclusion_proposal ?? run.checkpoint;
    const summaryLabel = run.conclusion ? "結論" : run.conclusion_proposal ? "完了提案" : "途中経過";
    const progress = state.model.exploration?.progress;
    return [
      recordHeading("研究概要"),
      strategyDetails(state.model.strategy),
      detailGroup("前提", fold("研究の依頼", run.user_request || run.goal),
        observationDetails("基準の結果", run.baseline_observation),
        section("基準の評価エラー", run.baseline_observation?.error, "detail-block error-text")),
      testPlan(null, null),
      detailGroup("結果", ...compactReport(summaryLabel, conclusion?.report),
        progress?.best.attempt_id ? referenceGroup(
          "開発評価の最良候補 · " + score(progress.best.score), [progress.best.attempt_id]) : null,
        progress?.improved_at.length ? section("最良値を更新したタイミング（完了順）",
          progress.improved_at.map((value) => value + "試行目").join("、")) : null,
        referenceGroup("根拠になった試行", conclusion?.evidence),
        ...synthesisDetails(synthesis),
        referenceGroup("要約の根拠", synthesis?.evidence),
        ...compactReport("Coordinatorの報告", !conclusion && run.report),
        section("研究エラー", run.error, "detail-block error-text"),
        final.status ? section("保持セットの評価", [status(final.status),
          final.candidate_result ? `基準 ${score(final.baseline_result?.score)}  /  候補 ${score(final.candidate_result.score)}` : null,
        ].filter(Boolean).join("\n")) : null,
        referenceGroup("保持評価の候補", final.attempt_id ? [final.attempt_id] : []), ...notes),
      detailGroup("実際の作業", attemptList(attempts)),
    ].filter(Boolean);
  }
  if (node.kind) {
    const strategy = state.model.strategy;
    const field = strategy.fields.find((f) => f.branch_id === node.id);
    const row = strategy.directions.find((d) => d.branch_id === node.id);
    const data = field ?? row;
    return [
      recordHeading(node.title, status(node.kind) + (node.replaced ? " · 旧方針" : "")),
      ...synthesisDetails(synthesis),
      detailGroup(field ? "課題との関係" : row ? "解法の原理" : "概要",
        element("p", "detail-block", node.hypothesis),
        section("取り組み方・工夫", row?.approach?.practices.map((p) => "・" + p).join("\n")),
        section("今回の問い", row?.question), section("成立条件", row?.assumption),
        section("未解決の問い", field?.open_question), fold("参照した資料", data?.sources?.join("\n"))),
      detailGroup("探索状況", data && element("p", "secondary", effortLabel(data.effort)),
        referenceGroup(field ? "アプローチ" : "配下の仮説・調査", node.children),
        row && fold("選択理由と見直す条件", decisionText(strategy, row)),
        referenceGroup("まとめの根拠", synthesis?.evidence),
        referenceGroup("関連する試行", row?.related_attempts), ...notes),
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
    recordHeading(hypothesisTitle(node), "仮説", phase),
    node.origin_id && node.origin_id !== node.parent_id ? referenceGroup("発想の起点", [node.origin_id]) : null,
    hypothesisContext(node, work),
    testPlan(node, work),
    detailGroup("結果", ...compactReport("枝のまとめ", synthesis?.summary),
      referenceGroup("まとめの根拠", synthesis?.evidence),
      latest ? (trials.length > 1 ? element("p", "secondary", "直近の結果 · " + attemptTitle(latest)) : null) :
        element("p", "secondary", active ? "結果の記録待ち" : "まだ試行結果はありません"),
      ...(latest && !results.length ? [element("p", "secondary", "記録された結果はありません")] : results),
      section("次に確かめる点", synthesis?.open_question), ...notes),
    detailGroup("実際の作業", ...(work ? workDetails(node, work) : []), attemptList(trials),
      node.branch_history?.length > 1 ? fold("枝の変更履歴", node.branch_history.map((entry) =>
        (entry.action === "reopen" ? "優先度を再検討" : "優先度を下げた記録") + " · " + entry.reason).join("\n")) : null),
  ].filter(Boolean);
}

function synthesisDetails(synthesis) {
  if (!synthesis) return [];
  const lead = synthesis.takeaway || synthesis.latest_addition;
  return [
    synthesis.has_new_observations && element("p", "wiki-warning", "このまとめの後に根拠が更新されています。"),
    section(synthesis.latest_addition ? "直近の追記" : "現在の見立て", lead || synthesis.summary, "detail-block reading-lead"),
    section("次に確かめる点", synthesis.open_question),
    lead && lead !== synthesis.summary && fold("まとめの全文", synthesis.summary),
  ].filter(Boolean);
}

function attemptDetails(node, attempt) {
  const result = attemptResult(attempt).filter(Boolean);
  const pending = activeStatuses.has(attempt.status);
  return [
    recordHeading(attemptTitle(attempt), attempt.routing_reason === "strategy_review" ? "戦略相談" : "試行", attemptStatus(attempt)),
    hypothesisContext(node, attempt),
    testPlan(node, attempt),
    detailGroup("結果", ...(result.length ? result :
      [element("p", "secondary", pending ? "結果の記録待ち" : "記録された結果はありません")])),
    detailGroup("実際の作業", ...workDetails(node, attempt)),
  ].filter(Boolean);
}

function renderBreadcrumbs(node, attempt) {
  const bar = $("breadcrumbs");
  const crumbs = [];
  if (node?.parent_id || attempt) {
    crumbs.push(button("研究概要", "text-link", () => openSelection(state.runId), "crumb-overview"));
    if (node?.parent_id && attempt) {
      const name = hypothesisTitle(node);
      crumbs.push(element("span", "trail-separator", "/"));
      crumbs.push(button(name, "text-link", () => openSelection(node.id), "crumb-hypothesis"));
    }
    crumbs.push(element("span", "trail-separator", "/"),
      element("span", "", attempt ? "試行の詳細" : node?.kind ? status(node.kind) : "仮説の詳細"));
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
  const toolLabels = {commandExecution: "シェル", Bash: "シェル", fileChange: "ファイル変更",
                      mcpToolCall: "MCPツール", webSearch: "ウェブ検索", dynamicToolCall: "ツール"};
  const rows = entries.map((entry) => {
    const row = element("li", "activity-row");
    const tool = toolLabels[entry.name] ?? entry.name ?? "ツール";
    const heading = {message: "Executorのメッセージ", saved_report: "保存済みのExecutor出力", tool_start: tool + "を開始",
                     tool_result: tool + "の結果", progress: tool}[entry.kind] ?? tool;
    const suffix = typeof entry.exit_code === "number" ? " · 終了コード " + entry.exit_code
      : entry.status === "failed" ? " · 失敗" : "";
    const output = [entry.command ? "$ " + entry.command : null, entry.text].filter(Boolean).join("\n\n");
    if (!output) {
      row.textContent = heading + suffix;
    } else {
      const disclosure = element("details", "activity-fold");
      const label = element("summary", "", heading + suffix);
      label.dataset.foldKey = String(entry.seq);
      label.dataset.focusKey = "activity-" + entry.seq;
      disclosure.append(label, element("pre", "activity-output", output));
      if (entry.truncated) disclosure.append(element("p", "secondary", "長い出力は先頭部分を表示しています。"));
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
    $("activity-status").textContent = "作業ログを読み込み中…";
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
    if (!response.ok) throw new Error("作業ログを読み込めませんでした。");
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
      ? "この試行にはツール操作の履歴が残っています。"
      : entries.length ? "" : report ? "保存されているExecutorの出力を表示しています。" :
        currentAttempt()?.status === "running" ? "作業ログを待っています。" : "この試行には保存済みの作業ログがありません。";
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
  patch.textContent = "差分を読み込み中…";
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
      patch.textContent = error.message || "差分を読み込めませんでした。";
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
    else if (data.attempt_ids?.length) info.append(element("span", "secondary", `${data.attempt_ids.length} 件の試行`));
    if (info.hasChildNodes()) content.append(info);
    row.append(content);
    return row;
  });
  if (!rows.length || error) rows.push(element("li", "secondary", error || (state.historyLoading ? "履歴を読み込み中…" : "イベントはまだありません。")));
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
    errorMessage = error.message || "履歴を読み込めませんでした。";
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
    if (!state.model) empty("研究ランを表示できません", error.message);
    reportConnection("読み込みエラー", true);
  }
}
async function refresh() {
  try {
    const response = await fetch("/api/studies", {cache: "no-store"});
    if (!response.ok) throw new Error("研究ランを読み込めませんでした。");
    const data = await response.json();
    $("project-name").textContent = data.project;
    const changed = JSON.stringify(state.runs) !== JSON.stringify(data.studies);
    state.runs = data.studies;
    if (changed || !$("run-list").childNodes.length) renderRuns();
    reportConnection("自動更新");
    if (!state.runId) {
      const first = state.runs.find((item) => activeStatuses.has(item.status)) ?? state.runs[0];
      if (first) selectRun(first.id, {fromURL: true});
      else empty("研究ランがまだありません", "Eeveeの会話から研究を始めると、ここに表示されます。");
    } else {
      await loadStudy();
    }
  } catch (error) {
    reportConnection("接続を再試行中", true);
    if (!state.model) empty("研究ランを表示できません", error.message);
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
