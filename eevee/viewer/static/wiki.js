import {t} from "./i18n.js";
// Read the same page IDs as tree_read. All text, including Markdown, is untrusted.
export function researchWiki({state, $, element, button, replace, openSelection, selectTrail, status,
                              section, fold, detailGroup, referenceGroup, recordHeading, effortLabel, apiPath}) {
  const index = () => state.model.wiki.index;
  const entry = id => index().find(item => item.id === id);
  const kindName = {observation: t("Observation"), review: t("Review"), plan: t("Experiment plan"), page: t("Page")};
  const rev = n => n == null ? t("Unknown revision") : t("Version ") + String(n).slice(0, 12);
  const label = row => row.replaced ? t("Previous category") : row.kind === "problem" ? t("Research wiki") : status(row.kind);

  function renderIndex() {
    const query = $("wiki-search").value.trim().toLocaleLowerCase();
    const rows = index();
    const selected = new Set(rows.filter(row =>
      [row.name, row.description, row.open_question].join(" ").toLocaleLowerCase().includes(query)).map(row => row.id));
    for (const row of rows) if (selected.has(row.id)) selected.add(row.parent_id);
    function item(row) {
      const link = button("", "wiki-item " + row.kind, () => openSelection(row.id), "wiki-" + row.id);
      if (state.nodeId === row.id && !state.attemptId) link.setAttribute("aria-current", "page");
      const head = element("span", "wiki-name", row.name);
      if (row.needs_review) head.append(element("span", "wiki-alert", t("Evidence changed · Review")));
      if (row.replaced) head.append(element("span", "secondary", t("Previous category")));
      const intro = element("span", "wiki-description", row.description);
      intro.title = row.description;
      link.append(head, intro);
      const meta = element("span", "wiki-meta", effortLabel(row.effort));
      if (row.effort.in_flight) meta.classList.add("in-flight");
      if (row.source_count) meta.append(t("  ·  Sources ") + row.source_count);
      link.append(meta);
      return link;
    }
    const content = [item(rows[0])];
    for (const field of rows.filter(row => row.kind === "field" && selected.has(row.id))) {
      const group = element("div", "wiki-field");
      group.append(item(field));
      for (const child of rows.filter(row => row.parent_id === field.id && selected.has(row.id))) group.append(item(child));
      content.push(group);
    }
    if (query && content.length === 1) content.push(element("p", "secondary", t("No matching fields or approaches.")));
    replace($("wiki-index"), ...content);
  }

  function markdown(value) {
    const block = element("div", "wiki-prose");
    for (const line of value.split("\n")) {
      if (!line.trim()) continue;
      const heading = /^#{1,6}\s+/.test(line);
      const row = element(heading ? "h4" : "p");
      const text = line.replace(/^#{1,6}\s+/, "").replace(/^[-*]\s+/, "・");
      for (const part of text.split(/(\*\*[^*]+\*\*|\x60[^\x60]+\x60)/g)) {
        if (part.startsWith("**")) row.append(element("strong", "", part.slice(2, -2)));
        else if (part.startsWith("\x60")) row.append(element("code", "", part.slice(1, -1)));
        else row.append(part);
      }
      block.append(row);
    }
    return block;
  }

  function links(title, ids) {
    if (!ids.length) return null;
    const group = element("div", "reference-list");
    for (const id of ids) {
      const row = entry(id);
      const hypothesis = state.model.hypotheses.find(h => h.id === id);
      const name = row?.name || hypothesis?.title || hypothesis?.hypothesis || id;
      group.append(button(name, "text-link", () => openSelection(id)));
    }
    return detailGroup(title, group);
  }

  async function get(path) {
    const response = await fetch(path, {cache: "no-store"});
    if (!response.ok) throw new Error(t("Could not load this record."));
    return response.json();
  }
  const readPage = id => get(apiPath() + "/wiki?id=" + encodeURIComponent(id));

  function citation(ref) {
    const attempt = state.model.attempts.find(a => a.id === ref.id);
    const name = entry(ref.id)?.name || attempt?.title || attempt?.goal || ref.id;
    const box = element("div", "wiki-citation");
    box.append(button(name, "text-link", () => openSelection(attempt?.hypothesis_id ?? ref.id, attempt?.id)));
    const body = element("div", "wiki-revision");
    const toggle = fold(kindName[ref.kind] + " · " + rev(ref.revision), body);
    toggle.addEventListener("toggle", async () => {
      if (!toggle.open || body.childElementCount) return;
      body.textContent = t("Loading");
      try {
        const records = ref.kind === "page" ? (await readPage(ref.id)).history :
          (await get(apiPath() + "/attempts/" + encodeURIComponent(ref.id) + "/revisions"))[ref.kind];
        const version = item => item.version ?? item.observation_revision ?? item.revision ?? 0;
        const match = records.find(item => (ref.kind === "review" ? item.revision ?? 0 : version(item)) === ref.revision);
        if (!match) { body.textContent = t("The cited revision is unknown."); return; }
        const show = (item, heading) => {
          const value = item.intent || (item.page ? {definition: item.definition, ...item.page} :
            ref.kind === "review" ? [item.finding, item.doubt, item.next_action].filter(Boolean).join("\n") :
            {report: item.report_sections || item.report, observation: item.observation, error: item.error});
          return section(heading, typeof value === "string" ? value : JSON.stringify(value, null, 2));
        };
        replace(body, show(match, t("As cited")), ...(match !== records.at(-1) ? [show(records.at(-1), t("Current"))] : []));
      } catch (error) { body.textContent = error.message; }
    });
    box.append(toggle);
    return box;
  }

  function pageBody(row, page) {
    const children = index().filter(r => r.parent_id === row.id && !r.replaced);
    const related = [...new Set([...row.related, ...page.backlinks])];
    const summary = [effortLabel(row.effort)];
    if (row.effort.work_seconds) summary.push(t("Total time ") + Math.round(row.effort.work_seconds) + t(" s"));
    const content = [
      recordHeading(row.name, label(row), null, button(t("View in tree"), "outline-button", () => selectTrail("tree"))),
      element("p", "secondary", summary.join("　")),
      page.changes.length && section(t("Evidence changed · Review"), page.changes.map(ref =>
        kindName[ref.kind] + "　" + rev(ref.revision) + " → " + rev(ref.current)).join("\n"), "wiki-warning"),
      page.takeaway && section(t("Current assessment"), page.takeaway, "detail-block reading-lead"),
      page.latest_addition && detailGroup(t("Latest update"), markdown(page.latest_addition)),
      page.markdown && page.markdown !== page.takeaway && (page.latest_addition
        ? fold(t("Read full text and updates"), markdown(page.markdown))
        : detailGroup(page.takeaway ? t("Rationale") : t("Current assessment"), markdown(page.markdown))),
      section(t("When it applies"), page.conditions),
      section(t("Why the assessment stands"), page.confirmation),
      section(t("Open questions"), row.open_question),
      detailGroup(row.kind === "approach" ? t("How it works") : t("Relevance"),
        element("p", "detail-block", page.principle),
        section(t("Assumptions"), page.assumption),
        section(t("Techniques used"), page.practices.map(s => "・" + s).join("\n"))),
      page.sources.length && fold(t("Sources (") + page.sources.length + ")", page.sources.join("\n")),
      links(row.kind === "problem" ? t("Field") : t("Solution"), children.map(c => c.id)),
      links(t("Related pages"), related),
      detailGroup(t("Evidence cited"), ...page.citations.map(citation)),
      page.doubts.length && fold(t("Caveats by trial (") + page.doubts.length + ")",
        detailGroup(t("Counterexamples and caveats"), ...page.doubts.map(d => referenceGroup(d.text, [d.id])))),
      referenceGroup(t("In progress"), page.in_flight),
      links(t("Hypothesis to test"), page.hypotheses.map(h => h.id)),
      referenceGroup(t("Related trials and research"), page.attempt_ids.filter(id => !page.in_flight.includes(id))),
    ];
    if (row.kind === "problem") {
      const strategy = state.model.strategy;
      content.push(detailGroup(t("What changes the next decision"),
        ...strategy.unconsidered.map(p => referenceGroup(p.proposal, [p.attempt_id])),
        ...strategy.decisions.filter(d => d.new_results.length || d.changed_sources.length || d.stale_pages.length)
          .map(d => section(d.choose, d.reconsider_when || d.reason))));
    }
    const history = element("div", "wiki-revision");
    for (const item of [...page.history].reverse()) {
      history.append(section(rev(item.version), [item.page.takeaway, item.page.markdown].filter(Boolean).join("\n\n") || item.definition.approach?.principle ||
        item.definition.relevance || item.definition.principle || t("No page content")));
      if (item.page.confirmation) history.append(element("p", "secondary", item.page.confirmation));
      history.append(...item.citations.map(citation));
    }
    for (const item of page.legacy_summaries) history.append(section(t("Previous summary"), item.summary));
    if (history.childElementCount) content.push(fold(t("Page history"), history));
    return content.filter(Boolean);
  }

  let generation = 0;
  async function renderPage(row) {
    const key = ++generation;
    const detail = $("detail");
    if (detail.dataset.page !== row.id) replace(detail, element("p", "secondary", t("Loading page")));
    detail.dataset.page = row.id;
    try {
      const page = await readPage(row.id);
      if (key === generation && detail.dataset.page === row.id) replace(detail, ...pageBody(row, page));
    } catch (error) {
      if (key === generation && detail.dataset.page === row.id) replace(detail, element("p", "error-text", error.message));
    }
  }
  $("wiki-search").addEventListener("input", renderIndex);
  return {renderIndex, renderPage, entry};
}
