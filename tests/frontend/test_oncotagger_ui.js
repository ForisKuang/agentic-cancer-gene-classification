// Drives src/static/app.js's real Results and No result cards through every
// OncoTagger display state (assessment mode), with SYNTHETIC annotations.
// Run via tests/test_frontend_oncotagger_ui.py (invokes this with node).
"use strict";

const assert = require("assert");
const { loadCurationApp, oneByData, waitFor, runTests } = require("./curation_harness");
const { STATES, RULE, XSS, reused } = require("./fixtures/oncotagger_states");

// Plain copies: deepStrictEqual tells the app's own (vm) arrays and objects apart.
const plain = (value) => JSON.parse(JSON.stringify(value));
// What run `run` shows for `annotation`, a record as kept in state.
const shownIn = (app, run, annotation) => app.shownResult({ run_id: run, annotations: [annotation] }).annotations[0];
const DISAGREES = "ACGC's reading disagrees";
const NOT_CHECKED = "Not checked by ACGC";
const GENERIC_BADGES = [
  "External assessment verdict", "Disagrees with external assessment", "Rationale incomplete",
  "OncoTagger evidence context",
];

function card(annotation, { tab = annotation.insufficient_evidence ? "noresult" : "results" } = {}) {
  const app = loadCurationApp({ auth: { can_curate: false } });
  const shown = { ...annotation, insufficient_evidence: tab === "noresult" };
  app.state.currentResult = { run_id: "r", annotations: [shown], fusion_evidence: [], genes_annotated: 1 };
  app.state.resultsViewMode = tab;
  app.renderAnnotationResult(app.state.currentResult);
  const [root] = app.root("results-window").querySelectorAll(".annotation-card");
  assert.ok(root, `no ${tab} card rendered`);
  assert.strictEqual(app.state.resultsViewMode, tab);
  return {
    root,
    text: root.allText,
    tags: root.querySelectorAll(".review-badge").map((el) => el.textContent),
    status: root.querySelectorAll(".status-value").map((el) => el.textContent),
    papers: root.querySelectorAll(".external-paper-list")[0]?.children || [],
    warning: root.querySelectorAll(".external-disagreement")[0] || null,
  };
}

// Renders one state on both tabs: the two must say the same about OncoTagger.
function onBothTabs(annotation, check) {
  ["results", "noresult"].forEach((tab) => {
    const view = card(annotation, { tab });
    GENERIC_BADGES.forEach((label) => assert.ok(!view.tags.includes(label), `${tab}: duplicate badge ${label}`));
    assert.ok(!view.text.includes(RULE), `${tab}: the internal rule is visible`);
    check(view, tab);
  });
}

function test_reuse_shows_class_credits_and_papers_first() {
  onBothTabs(STATES.reuse, (view, tab) => {
    assert.strictEqual(view.status[0], "Cancer associated: Yes", tab);
    const status = view.root.querySelectorAll(".status-line")[0];
    assert.strictEqual(status.children[1].textContent, "OncoTagger Ib", `${tab}: label is beside the verdict`);
    assert.ok(view.text.includes("Verdict by OncoTagger · Summary by ACGC"), tab);
    assert.ok(!view.warning && !view.text.includes(NOT_CHECKED), tab);

    const section = view.root.querySelectorAll(".supporting-evidence")[0];
    assert.strictEqual(section.children[1].className, "external-papers", `${tab}: papers come first`);
    assert.ok(section.allText.includes("Papers from OncoTagger (2)"), tab);
    assert.deepStrictEqual(view.papers.map((li) => li.children.map((el) => el.textContent)), [
      ["90000001", "Synthetic trial of gene one"], ["90000002", "Synthetic cohort of gene one"],
    ]);
    assert.strictEqual(view.papers[0].children[0].href, "https://pubmed.ncbi.nlm.nih.gov/90000001/");
  });
}

function test_missing_class_is_plain_oncotagger_never_a_guess() {
  onBothTabs(STATES.reuseNoClass, (view, tab) => {
    assert.ok(view.tags.includes("OncoTagger"), tab);
    assert.ok(!/OncoTagger I|Likely Driver|Cancer Relevant/.test(view.text), tab);
  });
}

function test_disagreement_is_a_visible_warning_and_keeps_the_verdict() {
  onBothTabs(STATES.disagrees, (view, tab) => {
    assert.ok(view.warning, `${tab}: no warning`);
    assert.strictEqual(
      view.warning.textContent,
      `${DISAGREES}ACGC read the same papers and found no link to cancer. The verdict shown is still OncoTagger's.`,
    );
    assert.ok(!view.text.includes("acgc_reading_") && !view.text.includes("no_supplied_pmid"), tab);
    assert.strictEqual(view.status[0], "Cancer associated: Yes", tab);
    assert.ok(view.tags.includes("OncoTagger Ib"), tab);
  });
  onBothTabs(STATES.weakReading, (view) => assert.ok(view.warning.textContent.includes("too weak or too sparse")));
}

function test_unverified_citations_or_missing_papers_are_not_a_disagreement() {
  ["unverifiedCitations", "noPapers", "fetchFailed", "rationaleFailed"].forEach((name) => {
    onBothTabs(STATES[name], (view, tab) => {
      assert.ok(!view.warning && !view.text.includes(DISAGREES), `${name} on ${tab}`);
    });
  });
  // The citation problem itself is still reported on the Results card.
  assert.ok(card(STATES.unverifiedCitations, { tab: "results" }).tags.includes("No verified citations"));
}

function test_unchecked_verdicts_stay_visible() {
  const expected = {
    noPapers: ["None of OncoTagger's papers could be used, so ACGC has not", "Papers from OncoTagger (0)"],
    fetchFailed: ["could not be fetched from PubMed, so ACGC has not", "from PubMed failed"],
    rationaleFailed: ["ACGC could not finish reading the papers", "Papers from OncoTagger (2)"],
  };
  Object.entries(expected).forEach(([name, texts]) => {
    onBothTabs(STATES[name], (view, tab) => {
      assert.strictEqual(view.status[0], "Cancer associated: Yes", `${name} on ${tab}`);
      assert.ok(view.tags.includes("OncoTagger Ib") && view.tags.includes(NOT_CHECKED), `${name} on ${tab}`);
      assert.ok(view.text.includes("Verdict by OncoTagger") && !view.text.includes("Summary by ACGC"), name);
      texts.forEach((text) => assert.ok(view.text.includes(text), `${name} on ${tab}: ${text}`));
    });
  });
}

function test_curator_override_puts_oncotagger_in_the_past_tense() {
  const view = card(STATES.overridden);
  assert.strictEqual(view.status[0].replace("Curator-set", ""), "Cancer associated: No");
  assert.ok(view.tags.includes("OncoTagger verdict was Yes (Ib)"));
  assert.ok(!view.tags.includes("OncoTagger Ib") && !view.text.includes("Verdict by OncoTagger"));
  const noClass = card(reused("SYN", { headline_class: null }, { curated_fields: ["cancer_associated"] }));
  assert.ok(noClass.tags.includes("OncoTagger verdict was Yes"));
  // Curating another section leaves the verdict OncoTagger's.
  const other = card(reused("SYN", {}, { curated: true, curated_fields: ["citations"] }));
  assert.ok(other.tags.includes("OncoTagger Ib") && other.text.includes("Verdict by OncoTagger"));
  const evidence = card({ ...STATES.evidence, curated_fields: ["cancer_associated"] });
  assert.ok(!evidence.text.includes("Verdict by ACGC") && evidence.text.includes("Papers from OncoTagger (2)"));
}

function test_evidence_only_credits_acgc_and_marks_cited_papers() {
  onBothTabs(STATES.evidence, (view, tab) => {
    assert.ok(view.tags.includes("Verdict by ACGC"), tab);
    assert.ok(view.text.includes("Papers from OncoTagger (2)"), tab);
    assert.deepStrictEqual(
      view.papers.map((li) => li.children.slice(2).map((el) => el.textContent)), [["Cited"], []],
    );
    assert.ok(!/OncoTagger I|Verdict by OncoTagger/.test(view.text), `${tab}: class or verdict leaked`);
  });
  assert.ok(!card({ ...STATES.evidence, error: "Synthesis error: x" }, { tab: "noresult" })
    .text.includes("Verdict by ACGC"), "a failed gene has no verdict");
}

function test_evidence_only_without_papers_says_why() {
  const expected = {
    evidenceNone: "None of OncoTagger's papers could be used",
    evidenceUnlisted: "lists no supporting paper",
    evidenceFetchFailed: "Fetching OncoTagger's papers from PubMed failed",
  };
  Object.entries(expected).forEach(([name, text]) => {
    onBothTabs(STATES[name], (view, tab) => {
      Object.values(expected).forEach((other) => {
        assert.strictEqual(view.text.includes(other), other === text, `${name} on ${tab}: ${other}`);
      });
      assert.ok(view.text.includes("Papers from OncoTagger (0)") && view.tags.includes("Verdict by ACGC"));
      assert.ok(!view.text.includes("ConnectError"));
    });
  });
  onBothTabs(STATES.evidenceNotUsed, (view) => {
    assert.ok(view.text.includes("Papers from OncoTagger (2)") && view.text.includes("Fetched, but not used"));
  });
}

function test_genes_without_a_record_are_unchanged() {
  onBothTabs(STATES.plain, (view, tab) => {
    assert.ok(!/OncoTagger|Verdict by|external-/.test(view.text), tab);
    assert.strictEqual(view.root.querySelectorAll(".external-papers").length, 0);
    assert.strictEqual(view.status.length, tab === "results" ? 2 : 0, "the No result card has no status line");
  });
  // Saved before the record existed: the generic flag is all there is, so it stays.
  const legacy = card(STATES.legacyEvidence);
  assert.ok(legacy.tags.includes("OncoTagger evidence context"));
  assert.ok(!/Papers from|Verdict by/.test(legacy.text));
}

function test_reused_row_saved_before_the_new_fields() {
  const annotation = reused("SYNOLD", {}, {
    evidence_cards: [{ pmid: "90000002", title: "Title from the card", evidence_type: "other" }],
  });
  delete annotation.external_assessment.headline_class;
  delete annotation.external_assessment.papers;
  onBothTabs(annotation, (view, tab) => {
    assert.ok(view.tags.includes("OncoTagger"), tab);
    assert.deepStrictEqual(view.papers.map((li) => li.children[1].textContent),
      ["Title not available", "Title from the card"]);
    assert.ok(!view.text.includes(NOT_CHECKED), tab);
  });
}

function test_other_producers_are_not_called_oncotagger() {
  const view = card(reused("SYNOTHER", { producer: "synthetic-tool", headline_class: null }));
  assert.ok(view.tags.includes("synthetic-tool") && !view.text.includes("OncoTagger"));
}

function test_inserted_text_never_becomes_markup() {
  ["results", "noresult"].forEach((tab) => {
    const { root, text } = card(STATES.hostile, { tab });
    assert.ok(text.includes(XSS), "shown as literal text");
    const walk = (node) => {
      assert.ok(!node.innerHTML.includes("<img") && !node.innerHTML.includes("<b>"), node.innerHTML);
      node.children.forEach(walk);
    };
    walk(root);
    const [link] = root.querySelectorAll(".external-paper-list")[0].querySelectorAll("a");
    assert.strictEqual(link.href, "https://pubmed.ncbi.nlm.nih.gov/9%22%3E%3Cb%3E1%3C%2Fb%3E/");
  });
}

function test_enrichment_merge_keeps_a_reused_verdict() {
  const app = loadCurationApp({ auth: { can_curate: false } });
  const curated = { ...STATES.reuse, curated: true, curation_version: 3,
    curated_fields: ["citations"], citations: ["90000001"] };
  // The same curator version again: an automatic answer never replaces what the
  // curator set (reconcileAutomatedUpdate), whatever it lists. A paper it reports
  // retracted is left out of what is shown (shownResult), not of the stored edit.
  const incoming = { ...curated, citations: ["90000002"] };
  assert.deepStrictEqual([...app.mergeAnnotations([curated], [incoming])[0].citations], ["90000001"]);
  for (const record of [curated, (({ external_assessment, ...plain }) => plain)(curated)]) {
    for (const missing of [null, undefined]) {
      const partial = { ...record, citations: missing };
      assert.deepStrictEqual([...app.mergeAnnotations([record], [partial])[0].citations], ["90000001"]);
    }
  }
  const before = { ...STATES.reuse, gene_class: "Kinase" };
  // What a server that re-ran its own pipeline would return.
  const { external_assessment: _none, ...rerun } = reused("SYNREUSE", {}, {
    cancer_associated: false, cancer_association_rationale: "Other.", gene_summary: "Other.", citations: ["1"],
    quality_flags: [], insufficient_evidence: true, gene_class: "Other", signaling_pathways: "MAPK",
    evidence_cards: [{ pmid: "90000001" }],
  });
  const [merged] = app.mergeAnnotations([before], [rerun]);
  const { signaling_pathways, evidence_cards, ...kept } = merged;
  const { evidence_cards: _empty, ...expected } = before;
  assert.strictEqual(signaling_pathways, "MAPK");
  assert.strictEqual(evidence_cards.length, 1);
  assert.deepStrictEqual(
    Object.fromEntries(Object.entries(kept).filter(([, value]) => value !== undefined)), { ...expected });

  // The same when the response carries a record, even another one.
  const [again] = app.mergeAnnotations([before], [{ ...rerun, external_assessment: { bucket: "IV" } }]);
  assert.deepStrictEqual(again.external_assessment, before.external_assessment);
  assert.strictEqual(again.cancer_associated, true);
  assert.strictEqual(again.gene_class, "Kinase");
  assert.strictEqual(app.mergeAnnotations([before], [{ ...rerun, gene: "SYNOTHER" }]).length, 1);
}

function test_enrichment_merge_removes_a_paper_the_server_found_retracted() {
  const app = loadCurationApp({ auth: { can_curate: false } });
  const before = { ...STATES.reuse, evidence_cards: [{ pmid: "90000001" }, { pmid: "90000002" }] };
  const record = {
    ...before.external_assessment, papers: [before.external_assessment.papers[1]], fetched_pmids: ["90000002"],
    dropped_pmids: [{ pmid: "90000001", reason: "retracted" }],
  };
  app.rememberRetractions("r", { SYNREUSE: ["90000001"] });
  const merged = shownIn(app, "r", app.mergeAnnotations([before], [{
    ...before, external_assessment: record, cancer_association_rationale: "Other.", citations: [],
    insufficient_evidence: true, quality_flags: [{ code: "retracted_citations_removed", label: "Retracted" }],
  }])[0]);
  assert.deepStrictEqual(plain(merged.external_assessment), record);
  assert.strictEqual(merged.citations.length, 0);
  assert.deepStrictEqual(Array.from(merged.evidence_cards, (c) => c.pmid), ["90000002"]);
  assert.deepStrictEqual(Array.from(merged.quality_flags, (f) => f.code),
    ["external_assessment_used", "retracted_citations_removed", "no_verified_citations"]);
  assert.strictEqual(merged.cancer_association_rationale, before.cancer_association_rationale);
  assert.ok(merged.cancer_associated && merged.insufficient_evidence);
}

const actionability = (pmids, extra = {}) => ({
  confidence_score: 0.9, confidence_level: "high", summary: "Synthetic precedent.", confidence_explanation: "Synthetic.",
  pmids, score_components: pmids.map((pmid) => ({ code: pmid, label: `Synthetic ${pmid}`, delta: 0.1, pmids: [pmid] })),
  evidence: pmids.map((pmid) => ({ pmid, title: `Synthetic ${pmid}`, abstract: "Synthetic abstract." })), ...extra,
});

function test_a_retracted_paper_leaves_every_field_that_lists_it() {
  const app = loadCurationApp({ auth: { can_curate: false } });
  const gone = "90000001";
  const left = "90000002";
  const both = () => [{ pmid: gone, quote: "Q." }, { pmid: left, quote: "Q." }];
  const shared = { code: "both", label: "Synthetic both", delta: 0.1, pmids: [gone, left] };
  const precedent = actionability([gone, left]);
  precedent.score_components.push(shared);
  const before = {
    ...STATES.reuse, citations: [gone, left], evidence_cards: both(), supporting_quotes: both(),
    retrieval_ranking: both(), clinical_actionability: precedent,
    quality_flags: [{ code: "newer_pipeline_evidence", label: "Newer", detail: `Not seen: ${gone}, ${left}. Review.` }],
  };
  const dropped = [{ pmid: gone, reason: "retracted" }];
  const response = (extra = {}) => ({
    ...before, quality_flags: [],
    external_assessment: {
      ...before.external_assessment, papers: [before.external_assessment.papers[1]], fetched_pmids: [left],
      dropped_pmids: dropped,
    },
    ...extra,
  });
  app.rememberRetractions("r", { SYNREUSE: [gone] });
  const merged = shownIn(app, "r", app.mergeAnnotations([before], [response()])[0]);
  const {
    external_assessment: { supplied_pmids: _audit, dropped_pmids, ...record }, quality_flags: _why, ...fields
  } = merged;
  assert.deepStrictEqual(plain(dropped_pmids), dropped);
  assert.ok(!JSON.stringify([record, fields]).includes(gone), "still listed somewhere");
  assert.deepStrictEqual(plain(merged.clinical_actionability), actionability([left]));
  assert.ok(merged.quality_flags[0].detail.includes(`Not seen: ${left}. Review.`));
  app.state.currentResult = { run_id: "r", annotations: [merged], fusion_evidence: [], genes_annotated: 1 };
  app.renderAnnotationResult(app.state.currentResult);
  const links = app.root("results-window").querySelectorAll("a").map((a) => a.href || "");
  assert.ok(links.some((href) => href.includes(left)) && !links.some((href) => href.includes(gone)));

  // A curator's precedent without a paper left goes away, as on the server, and the card says why.
  const why = { code: "curated_retracted_pmids_removed", label: "Retracted curated papers removed" };
  const curated = {
    ...before, curated: true, curation_version: 1, curated_fields: ["therapeutic_precedent"],
    clinical_actionability: actionability([gone], { curated: true }),
    quality_flags: [{ code: "newer_pipeline_evidence", label: "Newer", detail: `Not seen: ${gone}. Review.` }],
  };
  const empty = shownIn(app, "r",
    app.mergeAnnotations([curated], [response({ curated: true, curation_version: 1,
      curated_fields: ["therapeutic_precedent"], clinical_actionability: null, quality_flags: [why] })],
      null, { SYNREUSE: [gone] })[0]);
  assert.strictEqual(empty.clinical_actionability, null);
  assert.deepStrictEqual(Array.from(empty.quality_flags, (f) => f.code), ["retracted_citations_removed", why.code]);
}

// Enrichment whose final poll waits for finish(); each request gets its own job.
function enrichmentApp() {
  const jobs = [];
  const app = loadCurationApp({
    auth: { can_curate: false },
    routes: async (method, url, body) => {
      if (method === "POST" && url === "/v1/annotate/enrichment/jobs") {
        const job = { body };
        job.done = new Promise((resolve) => { job.finish = resolve; });
        jobs.push(job);
        return [200, { job_id: "e", status_url: `/enrich/${jobs.length - 1}` }];
      }
      if (url.startsWith("/enrich/")) return [200, await jobs[Number(url.split("/")[2])].done];
      return undefined;
    },
  });
  app.show = (run_id, annotation) => {
    app.state.currentResult = {
      run_id, annotations: [annotation], annotation_tumor_types: { [annotation.gene]: null },
      fusion_evidence: [], genes_annotated: 1,
    };
    app.renderAnnotationResult(app.state.currentResult);
  };
  app.jobs = jobs;
  return app;
}

const complete = (annotation) => ({ status: "complete", annotations: [annotation] });

// A reused verdict as saved, and with a curator's version of it on top.
const ORIGINAL = reused("SYNCUR", {}, {
  curated: false, curated_by: null, curated_at: null, curation_version: null, clinical_actionability: null,
});
const curatedVersion = (version, extra = {}) => ({
  ...ORIGINAL, cancer_associated: false, cancer_association_rationale: `Curator's v${version}.`, citations: ["90000077"],
  quality_flags: [...ORIGINAL.quality_flags, { code: "curator_set_cancer_association", label: "Curator-set" }],
  curated: true, curated_by: "c@example.org", curated_at: "2026-01-02T00:00:00Z", curation_version: version,
  curated_fields: ["cancer_associated", "cancer_association_rationale", "citations"], ...extra,
});

// Shows `shown`, opens a section, runs `meanwhile`, then answers with `response`.
async function enrichWhile(shown, response, meanwhile = () => {}, retracted_pmids = undefined) {
  const app = enrichmentApp();
  app.show("run-a", shown);
  const request = app.enrichAnnotationOnDemand(shown);
  await waitFor(() => app.requests.some(({ url }) => url === "/enrich/0"), "poll sent");
  meanwhile(app);
  app.jobs[0].finish({ ...complete(response), retracted_pmids });
  await request;
  return { app, shown: app.shownResult().annotations[0] };
}

// A paper only the curator added: no external record ever lists it.
async function test_a_retracted_paper_the_curator_added_is_removed() {
  const why = { code: "curated_retracted_pmids_removed", label: "Retracted curated papers removed", severity: "critical" };
  const added = "90000022";
  const precedent = (pmids) => actionability(pmids, { curated: true, curated_by: "c@example.org" });
  const shownWith = (pmids) => curatedVersion(1, {
    citations: ["90000001"], clinical_actionability: precedent(pmids), curated_fields: ["therapeutic_precedent"],
  });
  for (const [pmids, left] of [[[added], null], [[added, "90000023"], precedent(["90000023"])]]) {
    const before = shownWith(pmids);
    const { app, shown } = await enrichWhile(before, {
      ...before, clinical_actionability: left, quality_flags: [...before.quality_flags, why], gene_class: "Kinase",
    }, undefined, { SYNCUR: [added] });
    assert.deepStrictEqual(plain(shown.clinical_actionability), left);
    assert.ok(shown.quality_flags.some((flag) => flag.code === why.code), "the card says why");
    assert.ok(shown.curated && shown.external_assessment.dropped_pmids.length === 0);
    const links = app.root("results-window").querySelectorAll("a").map((a) => a.href || "");
    assert.ok(!links.some((href) => href.includes(added)), "no link to it is left");
  }
  // Without a confirmation nothing goes, even if the server's copy lists fewer papers.
  const before = shownWith([added]);
  const { shown } = await enrichWhile(before, { ...before, clinical_actionability: null, quality_flags: [why] });
  assert.deepStrictEqual({ ...shown }, before);
}

// It also leaves a newer edit made here, which otherwise stays as it is.
async function test_a_retraction_is_the_only_change_to_a_newer_edit() {
  const edit = curatedVersion(2, { citations: ["90000022", "90000077"] });
  const { shown } = await enrichWhile(ORIGINAL, ORIGINAL, (app) => {
    const id = app.curationSubjectId(app.geneCurationSubject(ORIGINAL));
    app.curationState.localVersions.set(id, { version: 2, revertedFrom: 0 });
    app.replaceCurationRecord(app.geneCurationSubject(edit), edit);
  }, { SYNCUR: ["90000022"] });
  const { quality_flags: flags, citations, ...rest } = shown;
  const { quality_flags: _flags, citations: _citations, ...expected } = edit;
  assert.deepStrictEqual(plain(rest), plain(expected));
  assert.deepStrictEqual(Array.from(citations), ["90000077"]);
  assert.ok(flags.some((flag) => flag.code === "curated_retracted_pmids_removed"));
}

async function test_a_retracted_paper_never_comes_back() {
  const gone = "90000001";
  const stale = { ...STATES.reuse, evidence_cards: [{ pmid: gone }], supporting_quotes: [{ pmid: gone, quote: "Q." }] };
  const app = enrichmentApp();
  app.show("run-a", { ...STATES.reuse, citations: [gone, "90000002"] });
  const enrich = async (response) => {
    const count = app.jobs.length;
    const request = app.enrichAnnotationOnDemand(app.state.currentResult.annotations[0]);
    await waitFor(() => app.jobs.length === count + 1);
    app.jobs[count].finish(response);
    await request;
    return app.state.currentResult.annotations[0];
  };
  const listed = () => {
    const { external_assessment: { supplied_pmids: _audit, dropped_pmids: _dropped, ...record }, quality_flags: _f, ...rest } =
      app.shownResult().annotations[0];
    return JSON.stringify([record, rest]).includes(gone);
  };
  const record = {
    ...STATES.reuse.external_assessment, fetched_pmids: ["90000002"], papers: [STATES.reuse.external_assessment.papers[1]],
    dropped_pmids: [{ pmid: gone, reason: "retracted" }],
  };
  await enrich({
    ...complete({ ...STATES.reuse, citations: ["90000002"], retrieved_pmids: ["90000002"], external_assessment: record }),
    retracted_pmids: { SYNREUSE: [gone] },
  });
  assert.ok(!listed(), "removed");
  // A later response that has not seen the retraction still lists the paper.
  await enrich(complete(stale));
  assert.ok(!listed(), "back through a later response");
  // So may the saved run when it is loaded again, or a late status of its job.
  app.replaceCurationRecord(app.geneCurationSubject(stale), stale);
  assert.ok(!listed(), "back through a reload");
  app.state.currentResult = app.reconcileAnnotationResult(app.state.currentResult, {
    ...app.state.currentResult, annotations: [stale],
  });
  assert.ok(!listed(), "back through the run's own job");
  // Another run starts without this knowledge (see test_retractions_do_not_leak_into_the_next_run)...
  const runA = app.state.currentResult;
  app.state.currentResult = app.reconcileAnnotationResult(runA, { ...runA, run_id: "run-b", annotations: [stale] });
  assert.ok(listed(), "another run");
  // ...and run A still has it when it is shown again.
  app.state.currentResult = app.reconcileAnnotationResult(app.state.currentResult, { ...runA, annotations: [stale] });
  assert.ok(!listed(), "back to run A");
}

// The retractions known for the run on screen stay while it is on screen.
async function test_a_failed_submission_keeps_the_retractions_of_the_run_on_screen() {
  const gone = "90000001";
  const app = enrichmentApp();
  let submitted = 0;
  const routes = app.fetch;
  app.fetch = (url, options) => {
    if (url !== "/v1/annotate/jobs") return routes(url, options);
    submitted += 1;
    return Promise.resolve({ ok: false, status: 503, statusText: "Unavailable", text: async () => "Down" });
  };
  const record = { ...STATES.reuse, citations: [gone, "90000002"] };
  app.show("run-a", record);
  app.rememberRetractions("run-a", { SYNREUSE: [gone] });
  app.state.inputMode = "single";
  app.state.queue = [{ fusion: "SYNREUSE" }];
  await app.runAnnotation();
  assert.strictEqual(submitted, 1);
  assert.strictEqual(app.state.currentResult.run_id, "run-a", "run A is still on screen");
  // A later refresh of the saved record must not bring the paper back.
  app.replaceCurationRecord(app.geneCurationSubject(record), record);
  assert.deepStrictEqual(Array.from(app.shownResult().annotations[0].citations), ["90000002"]);
}

// ...and none of them carries over to a run that replaces it.
async function test_retractions_do_not_leak_into_the_next_run() {
  const gone = "90000001";
  const record = { ...STATES.reuse, citations: [gone, "90000002"] };
  const runB = { run_id: "run-b", annotations: [record], fusion_evidence: [], genes_annotated: 1 };
  const app = enrichmentApp();
  const routes = app.fetch;
  app.fetch = (url, options) => {
    const reply = (body) => Promise.resolve({ ok: true, status: 200, json: async () => body });
    if (url === "/v1/annotate/jobs") return reply({ job_id: "j", status_url: "/v1/annotate/jobs/j" });
    if (url === "/v1/annotate/jobs/j") {
      return reply({ job_id: "j", status: "complete", fusions_processed: 1, genes_completed: 1, result: runB });
    }
    if (url === "/v1/annotate/run-b") return reply(runB);
    return routes(url, options);
  };
  app.startFusionEvidenceJob = async () => {};
  for (const open of [
    async () => { app.state.inputMode = "single"; app.state.queue = [{ fusion: "SYNREUSE" }]; await app.runAnnotation(); },
    async () => { app.location.search = "?run=run-b"; app.window.location.search = "?run=run-b"; await app.loadSharedRun(); },
  ]) {
    app.show("run-a", record);
    app.rememberRetractions("run-a", { SYNREUSE: [gone] });
    await open();
    assert.strictEqual(app.state.currentResult.run_id, "run-b");
    assert.deepStrictEqual(Array.from(app.shownResult().annotations[0].citations), [gone, "90000002"]);
    assert.strictEqual(app.knownRetractions("run-b", "SYNREUSE").size, 0);
    assert.ok(app.knownRetractions("run-a", "SYNREUSE").has(gone), "run A keeps them");
  }
}

// An app whose annotation jobs answer from `statuses[job]` one poll at a time, and
// whose saved runs come from `runs`. pollAnnotationJob's pause waits for app.resume().
function runningApp({ statuses = {}, runs = {}, rerun = null, slowEnrich = false, failSubmit = false } = {}) {
  const app = enrichmentApp();
  const routes = app.fetch;
  const reply = (status, body) => Promise.resolve({
    ok: status < 300, status, statusText: String(status), json: async () => body, text: async () => JSON.stringify(body),
  });
  app.polled = [];
  // With slowEnrich, an enrichment status arrives on app.enrichPolls[n].deliver(body)
  // and its body is decoded on .decode().
  app.enrichPolls = [];
  app.fetch = (url, options) => {
    const job = url.match(/^\/v1\/annotate\/jobs\/(.+)$/);
    if (slowEnrich && url.startsWith("/enrich/")) {
      const poll = {};
      app.enrichPolls.push(poll);
      return new Promise((resolve) => {
        poll.deliver = (body) => {
          const decoded = new Promise((done) => { poll.decode = () => done(body); });
          resolve({ ok: true, status: 200, json: () => decoded });
        };
      });
    }
    if (url === "/v1/annotate/jobs") {
      return failSubmit
        ? Promise.resolve({ ok: false, status: 503, statusText: "Unavailable", text: async () => "Down" })
        : reply(200, { job_id: "job-b", status_url: "/v1/annotate/jobs/job-b" });
    }
    if (job) {
      app.polled.push(job[1]);
      const next = statuses[job[1]].shift();
      return next.http ? reply(next.http, { detail: "Unavailable" }) : reply(200, next);
    }
    if (rerun && url === `/v1/runs/${rerun.run}/rerun`) return reply(200, rerun.job);
    const saved = url.match(/^\/v1\/annotate\/(.+)$/);
    if (saved && runs[saved[1]]) return reply(200, runs[saved[1]]);
    return routes(url, options);
  };
  app.startFusionEvidenceJob = async () => {};
  app.sleep = () => new Promise((resolve) => { app.resume = resolve; });
  app.open = async (run) => {
    app.location.search = `?run=${run}`;
    await app.loadSharedRun();
  };
  // Opens the gene's section on the run on screen; `answer` finishes its request.
  app.expand = async () => {
    const count = app.jobs.length;
    const request = app.enrichAnnotationOnDemand(app.state.currentResult.annotations[0]);
    await waitFor(() => app.jobs.length === count + 1, "enrichment request");
    return { request, answer: (body) => app.jobs[count].finish(body) };
  };
  return app;
}

const GONE = "90000001";

// The PMIDs each rendered card links, by gene: what the user sees.
function linkedByCard(app) {
  const linked = {};
  app.root("results-window").querySelectorAll(".annotation-card").forEach((card) => {
    const text = `${card.allText} ${card.querySelectorAll("a").map((a) => a.href || "").join(" ")}`;
    const gene = ["SYNREUSE", "SYNPLAIN"].find((name) => card.allText.includes(name));
    linked[gene] = new Set([...text.matchAll(/pubmed\.ncbi\.nlm\.nih\.gov\/(\d+)/g)].map((m) => m[1]));
  });
  return linked;
}

// A gene with no external record, as kept for run `run_id`.
const { external_assessment: _noRecord, ...PLAIN_BASE } = STATES.reuse;
const plainGene = (extra = {}) => ({
  ...PLAIN_BASE, gene: "SYNPLAIN", quality_flags: [], citations: ["90000003"], retrieved_pmids: ["90000003"], ...extra,
});
const curatedPlain = (version, citations) => plainGene({
  citations, curated: true, curated_by: "c@example.org", curated_at: `2026-01-0${version}T00:00:00Z`,
  curation_version: version, curated_fields: ["citations"],
});
const plainListing = (run_id, annotation) => ({
  run_id, annotations: [annotation], annotation_tumor_types: { SYNPLAIN: null }, fusion_evidence: [], genes_annotated: 1,
});
const listing = (run_id) => ({
  run_id, annotations: [{ ...STATES.reuse, citations: [GONE, "90000002"] }],
  annotation_tumor_types: { SYNREUSE: null }, fusion_evidence: [], genes_annotated: 1,
});
// The citations shown for the run on screen. (Before shownResult, state held them.)
const cites = (app) => Array.from((app.shownResult ? app.shownResult() : app.state.currentResult).annotations[0].citations);
const retracting = (extra = {}) => ({
  ...complete({ ...STATES.reuse, citations: ["90000002"], ...extra }), retracted_pmids: { SYNREUSE: [GONE] },
});

// Run B is submitted, saved run A is opened while B polls, a retraction is learned
// in A, then B's next status takes the screen back: B -> A -> B.
async function test_a_retraction_learned_in_a_saved_run_never_filters_the_job_that_takes_the_screen_back() {
  const progress = { ...listing("job-b"), run_id: undefined };
  const app = runningApp({
    statuses: {
      "job-b": [
        { job_id: "job-b", status: "running", fusions_processed: 1, genes_completed: 1, annotations: progress.annotations },
        { job_id: "job-b", status: "complete", fusions_processed: 1, genes_completed: 1, result: listing("run-b") },
      ],
    },
    runs: { "run-a": listing("run-a") },
  });
  app.state.inputMode = "single";
  app.state.queue = [{ fusion: "SYNREUSE" }];
  const submitted = app.runAnnotation();
  await waitFor(() => app.state.currentResult?.run_id === "job-b" && app.resume, "B's first status");

  await app.open("run-a");
  assert.strictEqual(app.state.currentResult.run_id, "run-a");
  const learned = await app.expand();
  learned.answer(retracting());
  await learned.request;
  assert.deepStrictEqual(cites(app), ["90000002"], "removed from A");
  // A second section of A is still loading when B takes the screen back.
  const late = await app.expand();

  app.resume();
  await submitted;
  assert.strictEqual(app.state.currentResult.run_id, "run-b");
  assert.deepStrictEqual(cites(app), [GONE, "90000002"], "B is not filtered with A's retraction");
  late.answer(retracting({ gene_class: "From run A" }));
  assert.strictEqual(await late.request, null, "A's late response is dropped");
  assert.ok(!app.state.currentResult.annotations[0].gene_class, "and does not land on B");
  assert.deepStrictEqual(cites(app), [GONE, "90000002"]);

  await app.open("run-a");
  assert.deepStrictEqual(cites(app), ["90000002"], "A still knows its retraction");
}

// The rerun started, but its first status could not be read: run A, still on
// screen, keeps its result and its retractions.
async function test_a_rerun_whose_first_status_fails_keeps_the_run_on_screen() {
  const app = runningApp({
    statuses: { "job-r": [{ http: 503 }] },
    runs: { "run-a": listing("run-a") },
    rerun: { run: "run-a", job: { job_id: "job-r", status_url: "/v1/annotate/jobs/job-r", fusions: [] } },
  });
  await app.open("run-a");
  const learned = await app.expand();
  learned.answer(retracting());
  await learned.request;
  const shown = app.state.currentResult;

  await app.rerunSavedRun("run-a");
  assert.deepStrictEqual(app.polled, ["job-r"]);
  assert.strictEqual(app.state.currentResult, shown, "run A's result is kept");
  assert.strictEqual(app.state.isRunning, false);
  // A later refresh of its saved record must not bring the paper back.
  const stale = { ...STATES.reuse, citations: [GONE, "90000002"] };
  app.replaceCurationRecord(app.geneCurationSubject(stale), stale);
  assert.deepStrictEqual(cites(app), ["90000002"]);
}

// Finding: run B's result has curator version 1 and its last status is on its way.
// Saved run A is opened, the curator saves version 2 there, and A learns that one
// of its papers is retracted. B's status then takes the screen back and keeps the
// newer edit, which must come with all its papers: B never learned of a retraction.
async function test_a_newer_edit_carried_into_another_run_keeps_the_papers_only_its_own_run_lost() {
  const v1 = curatedPlain(1, [GONE, "90000076"]);
  const app = runningApp({
    statuses: {
      "job-b": [
        { job_id: "job-b", status: "running", fusions_processed: 1, genes_completed: 1, annotations: [v1] },
        { job_id: "job-b", status: "complete", fusions_processed: 1, genes_completed: 1, result: plainListing("run-b", v1) },
      ],
    },
    runs: { "run-a": plainListing("run-a", v1) },
  });
  app.state.inputMode = "single";
  app.state.queue = [{ fusion: "SYNPLAIN" }];
  const submitted = app.runAnnotation();
  await waitFor(() => app.state.currentResult?.run_id === "job-b" && app.resume, "B's first status");
  await app.open("run-a");

  const v2 = curatedPlain(2, [GONE, "90000078"]);
  const subject = app.geneCurationSubject(v2);
  app.curationState.localVersions.set(app.curationSubjectId(subject), { version: 2, revertedFrom: 0 });
  app.replaceCurationRecord(subject, v2);
  app.renderAnnotationResult(app.state.currentResult);
  const learned = await app.expand();
  learned.answer({ ...complete(curatedPlain(2, ["90000078"])), retracted_pmids: { SYNPLAIN: [GONE] } });
  await learned.request;
  assert.ok(!linkedByCard(app).SYNPLAIN.has(GONE), "A no longer links it");

  app.resume();
  await submitted;
  assert.strictEqual(app.state.currentResult.run_id, "run-b");
  const linked = linkedByCard(app).SYNPLAIN;
  assert.ok(linked.has(GONE) && linked.has("90000078"), `B links the edit's papers: ${[...linked]}`);
  assert.strictEqual(app.state.currentResult.annotations[0].curation_version, 2, "the newer edit is kept");
}

// Finding: A -> B -> A while A's enrichment status is on its way. Whenever its body
// is read, the retraction counts for A, and A's card drops the paper.
async function test_a_retraction_read_after_leaving_and_reopening_its_run_still_reaches_its_card() {
  const failures = [];
  for (const timing of ["arrives before leaving, read after coming back", "arrives and is read while away"]) {
    try {
      await aBARetraction(timing);
    } catch (error) {
      failures.push(error.message);
    }
  }
  assert.deepStrictEqual(failures, []);
}

async function aBARetraction(timing) {
  {
    const app = runningApp({ runs: { "run-a": listing("run-a"), "run-b": listing("run-b") }, slowEnrich: true });
    await app.open("run-a");
    assert.ok(linkedByCard(app).SYNREUSE.has(GONE));
    app.enrichAnnotationOnDemand(app.state.currentResult.annotations[0]);
    await waitFor(() => app.enrichPolls.length === 1, `${timing}: status requested`);
    const [poll] = app.enrichPolls;
    const answer = retracting();
    if (timing.startsWith("arrives before")) {
      poll.deliver(answer);
      await new Promise((resolve) => setTimeout(resolve, 5));
      await app.open("run-b");
      await app.open("run-a");
      poll.decode();
    } else {
      await app.open("run-b");
      poll.deliver(answer);
      poll.decode();
      await new Promise((resolve) => setTimeout(resolve, 5));
      assert.ok(linkedByCard(app).SYNREUSE.has(GONE), `${timing}: B keeps it`);
      await app.open("run-a");
    }
    await new Promise((resolve) => setTimeout(resolve, 5));
    assert.strictEqual(app.state.currentResult.run_id, "run-a");
    assert.ok(!linkedByCard(app).SYNREUSE.has(GONE), `${timing}: A's card drops it`);
  }
}

// Finding: a new submission that fails leaves the opened saved run on screen, and
// that run can still be rerun.
async function test_a_failed_submission_keeps_the_opened_run_rerunnable() {
  const app = runningApp({ runs: { "run-a": listing("run-a") }, failSubmit: true });
  await app.open("run-a");
  assert.strictEqual(app.elements.rerunRun.disabled, false);
  app.state.inputMode = "single";
  app.state.queue = [{ fusion: "SYNREUSE" }];
  await app.runAnnotation();
  assert.strictEqual(app.state.currentResult.run_id, "run-a");
  assert.strictEqual(app.elements.rerunRun.disabled, false, "Rerun is still offered");
  assert.strictEqual(app.state.openedRunId, "run-a");
}

// A curated ordinary gene (assessment mode off, no external record) coming back in
// the same curator version: the card and the CSV export keep the curator's lists as
// they are on screen; only a newer version, a confirmed revert, or a retraction the
// server reports changes them (reconcileAutomatedUpdate).
async function curatedEdit(before, after, retracted_pmids, afterVersion = 1) {
  const { app } = await enrichWhile(
    curatedPlain(1, before), curatedPlain(afterVersion, after), () => {}, retracted_pmids,
  );
  const csv = app.annotationResultToCsv(app.shownResult());
  return { linked: linkedByCard(app).SYNPLAIN, csv };
}

// An answer for the same curator version that lacks one of the curator's papers,
// without reporting it retracted (a partial answer): the paper stays, on the card
// and in the export.
async function test_a_same_version_answer_missing_a_curated_paper_keeps_it() {
  const { linked, csv } = await curatedEdit(["90000071", "90000072"], ["90000072"]);
  assert.ok(linked.has("90000071") && linked.has("90000072"), `the card links ${[...linked]}`);
  assert.ok(csv.includes("90000071") && csv.includes("90000072"), "the CSV export");
}

// An answer for the same curator version listing a paper the curator's version on
// screen lacks: it is not added to the curator's list.
async function test_a_same_version_answer_listing_another_paper_does_not_add_it() {
  const { linked, csv } = await curatedEdit(["90000072"], ["90000071", "90000072"]);
  assert.ok(!linked.has("90000071") && linked.has("90000072"), `the card links ${[...linked]}`);
  assert.ok(!csv.includes("90000071"), "the CSV export");
}

// A strictly newer curator version from the server replaces the lists: a paper it
// removed leaves the card and the export, and one it added appears on both.
async function test_a_newer_curator_version_removing_a_paper_removes_it() {
  const { linked, csv } = await curatedEdit(["90000071", "90000072"], ["90000072"], undefined, 2);
  assert.ok(!linked.has("90000071") && linked.has("90000072"), `the card links ${[...linked]}`);
  assert.ok(!csv.includes("90000071") && csv.includes("90000072"), "the CSV export");
}

async function test_a_newer_curator_version_adding_a_paper_adds_it() {
  const { linked, csv } = await curatedEdit(["90000072"], ["90000071", "90000072"], undefined, 2);
  assert.ok(linked.has("90000071") && linked.has("90000072"), `the card links ${[...linked]}`);
  assert.ok(csv.includes("90000071") && csv.includes("90000072"), "the CSV export");
}

// The same with a genuine reused OncoTagger verdict (curatedVersion: an
// external_assessment under the curator's version). A strictly newer curator's
// version wins: its curator-owned fields are adopted, while the verdict keeps its
// external_assessment (label, papers block); the same or an older version changes
// nothing the curator owns.
async function reusedEdit(before, after) {
  const { app, shown } = await enrichWhile(before, after);
  const card = app.root("results-window").querySelectorAll(".annotation-card")
    .find((node) => node.allText.includes("SYNCUR"));
  const text = `${card.allText} ${card.querySelectorAll("a").map((a) => a.href || "").join(" ")}`;
  const linked = new Set([...text.matchAll(/pubmed\.ncbi\.nlm\.nih\.gov\/(\d+)/g)].map((m) => m[1]));
  return { app, linked, csv: app.annotationResultToCsv(app.shownResult()), shown };
}

function assertKeepsTheVerdict(shown) {
  assert.deepStrictEqual(plain(shown.external_assessment), plain(ORIGINAL.external_assessment), "the reused verdict");
}

async function test_a_newer_curator_version_of_a_reused_verdict_replaces_its_paper() {
  const { linked, csv, shown } = await reusedEdit(
    curatedVersion(1, { citations: ["90000077"] }), curatedVersion(2, { citations: ["90000078"] }),
  );
  assert.deepStrictEqual(plain(shown.citations), ["90000078"]);
  assert.strictEqual(shown.curation_version, 2);
  assert.strictEqual(shown.cancer_association_rationale, "Curator's v2.");
  assert.ok(linked.has("90000078") && !linked.has("90000077"), `the card links ${[...linked]}`);
  assert.ok(csv.includes("90000078") && !csv.includes("90000077"), "the CSV export");
  assertKeepsTheVerdict(shown);
}

async function test_a_newer_curator_version_of_a_reused_verdict_adds_a_paper() {
  const { linked, csv, shown } = await reusedEdit(
    curatedVersion(1, { citations: ["90000077"] }), curatedVersion(2, { citations: ["90000077", "90000079"] }),
  );
  assert.ok(linked.has("90000077") && linked.has("90000079"), `the card links ${[...linked]}`);
  assert.ok(csv.includes("90000077") && csv.includes("90000079"), "the CSV export");
  assertKeepsTheVerdict(shown);
}

async function test_a_newer_curator_version_of_a_reused_verdict_removes_a_paper() {
  const { linked, csv, shown } = await reusedEdit(
    curatedVersion(1, { citations: ["90000077", "90000079"] }), curatedVersion(2, { citations: ["90000077"] }),
  );
  assert.ok(linked.has("90000077") && !linked.has("90000079"), `the card links ${[...linked]}`);
  assert.ok(csv.includes("90000077") && !csv.includes("90000079"), "the CSV export");
  assertKeepsTheVerdict(shown);
}

async function test_the_same_curator_version_of_a_reused_verdict_changes_nothing_it_owns() {
  const { linked, csv, shown } = await reusedEdit(
    curatedVersion(1, { citations: ["90000077"] }), curatedVersion(1, { citations: ["90000078"] }),
  );
  assert.deepStrictEqual(plain(shown.citations), ["90000077"]);
  assert.ok(linked.has("90000077") && !linked.has("90000078"), `the card links ${[...linked]}`);
  assert.ok(csv.includes("90000077") && !csv.includes("90000078"), "the CSV export");
  assertKeepsTheVerdict(shown);
}

async function test_an_older_curator_version_of_a_reused_verdict_changes_nothing_it_owns() {
  const { linked, csv, shown } = await reusedEdit(
    curatedVersion(2, { citations: ["90000077"] }), curatedVersion(1, { citations: ["90000078"] }),
  );
  assert.deepStrictEqual(plain(shown.citations), ["90000077"]);
  assert.strictEqual(shown.curation_version, 2);
  assert.strictEqual(shown.cancer_association_rationale, "Curator's v2.");
  assert.ok(linked.has("90000077") && !linked.has("90000078"), `the card links ${[...linked]}`);
  assert.ok(!csv.includes("90000078"), "the CSV export");
  assertKeepsTheVerdict(shown);
}

// A newer curator version that RELEASES a section of a reused verdict: v2
// overrides the call (No) and curates the rationale and citations; v3 drops the
// call override. The server then sends the verdict's own call (Yes) with
// cancer_associated no longer in curated_fields: the card and the CSV show it.
function csvCell(csv, column) {
  const [header, row] = csv.split("\n");
  const cells = row.match(/"(?:[^"]|"")*"|[^,]+|(?<=,)(?=,|$)/g);
  return cells[header.split(",").indexOf(column)].replace(/^"|"$/g, "");
}

async function test_a_newer_curator_version_releasing_the_call_of_a_reused_verdict_restores_it() {
  const v2 = curatedVersion(2, { citations: ["90000077"] });
  const v3 = curatedVersion(3, {
    cancer_associated: true, citations: ["90000077"],
    curated_fields: ["cancer_association_rationale", "citations"],
    quality_flags: ORIGINAL.quality_flags,
  });
  const { app, csv, shown } = await reusedEdit(v2, v3);
  assert.strictEqual(shown.cancer_associated, true);
  assert.deepStrictEqual(plain(shown.curated_fields), ["cancer_association_rationale", "citations"]);
  const card = app.root("results-window").querySelectorAll(".annotation-card").find((n) => n.allText.includes("SYNCUR"));
  assert.match(card.allText, /Cancer associated: Yes/);
  assert.ok(!card.allText.includes("Curator-set"), "the curator-set call flag is gone");
  assert.strictEqual(csvCell(csv, "cancer_associated"), "TRUE");
  assert.ok(!csvCell(csv, "quality_flags").includes("curator_set_cancer_association"));
  assert.strictEqual(shown.cancer_association_rationale, "Curator's v3.", "what v3 still owns is v3's");
  assertKeepsTheVerdict(shown);
}

async function test_a_newer_curator_version_releasing_the_citations_of_a_reused_verdict_restores_them() {
  const v2 = curatedVersion(2, { citations: ["90000077"] });
  const v3 = curatedVersion(3, {
    citations: [...ORIGINAL.citations], curated_fields: ["cancer_associated", "cancer_association_rationale"],
  });
  const { linked, csv, shown } = await reusedEdit(v2, v3);
  assert.deepStrictEqual(plain(shown.citations), plain(ORIGINAL.citations));
  assert.ok(!linked.has("90000077"), `the card links ${[...linked]}`);
  assert.ok(ORIGINAL.citations.length, "the verdict has papers of its own");
  ORIGINAL.citations.forEach((pmid) => assert.ok(csvCell(csv, "citations").includes(pmid), `the CSV lists ${pmid}`));
  assert.ok(!csv.includes("90000077"), "the CSV export");
  assert.strictEqual(shown.cancer_associated, false, "the call v3 still owns stays");
}

// Reported retracted: left out on this run's card, but kept in the stored edit
// (see test_a_newer_edit_carried_into_another_run_keeps_the_papers_only_its_own_run_lost).
async function test_a_paper_reported_retracted_leaves_the_card_but_not_the_stored_edit() {
  const { linked } = await curatedEdit(["90000071", "90000072"], ["90000072"], { SYNPLAIN: ["90000071"] });
  assert.ok(!linked.has("90000071") && linked.has("90000072"));
}

// A job's progress renders carry its job_id, its result the run_id: one run.
async function test_a_retraction_learned_while_a_job_runs_stays_with_its_result() {
  const progress = listing(undefined).annotations;
  const app = runningApp({
    statuses: {
      "job-b": [
        { job_id: "job-b", status: "running", fusions_processed: 1, genes_completed: 1, annotations: progress },
        { job_id: "job-b", status: "running", fusions_processed: 1, genes_completed: 1, annotations: progress },
        { job_id: "job-b", status: "complete", fusions_processed: 1, genes_completed: 1, result: listing("run-b") },
      ],
    },
  });
  app.state.inputMode = "single";
  app.state.queue = [{ fusion: "SYNREUSE" }];
  const submitted = app.runAnnotation();
  await waitFor(() => app.state.currentResult?.run_id === "job-b" && app.resume, "first status");
  const learned = await app.expand();
  learned.answer(retracting());
  await learned.request;
  assert.deepStrictEqual(cites(app), ["90000002"]);
  // Asked for while the job ran, answered after its result arrived.
  const pending = await app.expand();
  const resume = app.resume;
  app.resume = null;
  resume();
  await waitFor(() => app.resume, "second status");
  assert.deepStrictEqual(cites(app), ["90000002"], "a later progress render");
  app.resume();
  await submitted;
  assert.strictEqual(app.state.currentResult.run_id, "run-b");
  assert.deepStrictEqual(cites(app), ["90000002"], "the completed result");
  pending.answer({ ...complete({ ...STATES.reuse, gene_class: "Kinase" }), retracted_pmids: { SYNREUSE: ["90000002"] } });
  await pending.request;
  assert.strictEqual(app.state.currentResult.annotations[0].gene_class, "Kinase", "still this run's response");
  assert.deepStrictEqual(cites(app), []);
}

async function test_a_confirmed_revert_shows_the_saved_original() {
  const original = { ...ORIGINAL, gene_class: "Kinase" };
  const { app, shown } = await enrichWhile(curatedVersion(1), original);
  assert.deepStrictEqual({ ...shown }, original);
  const text = app.root("results-window").allText;
  assert.ok(text.includes("Synthetic rationale.") && !text.includes("Curator's v1") && !text.includes("Curated by"));

  // An answer from before the revert can't bring the curated version back.
  const [late] = app.reconcileAnnotationResult(app.state.currentResult, {
    ...app.state.currentResult, annotations: [curatedVersion(1)],
  }).annotations;
  assert.strictEqual(late.cancer_association_rationale, "Synthetic rationale.");
  assert.strictEqual(late.curated, false);
  // A later edit is still accepted.
  const [edited] = app.reconcileAnnotationResult(app.state.currentResult, {
    ...app.state.currentResult, annotations: [curatedVersion(3)],
  }).annotations;
  assert.strictEqual(edited.curation_version, 3);
}

async function test_a_confirmed_revert_of_an_edit_saved_here() {
  const app = enrichmentApp();
  app.show("run-a", curatedVersion(2));
  const id = app.curationSubjectId(app.geneCurationSubject(ORIGINAL));
  app.curationState.localVersions.set(id, { version: 2, revertedFrom: 0 });
  const request = app.enrichAnnotationOnDemand(app.state.currentResult.annotations[0]);
  await waitFor(() => app.jobs.length === 1);
  app.jobs[0].finish(complete(ORIGINAL));
  await request;
  assert.deepStrictEqual({ ...app.state.currentResult.annotations[0] }, ORIGINAL);
}

async function test_a_revert_made_here_whose_reload_failed_is_completed() {
  const { app, shown } = await enrichWhile(curatedVersion(1), ORIGINAL, (here) => {
    const id = here.curationSubjectId(here.geneCurationSubject(ORIGINAL));
    here.curationState.localVersions.set(id, { version: 0, revertedFrom: 1 });
    here.markCurationRevertPending(id);
  });
  assert.deepStrictEqual({ ...shown }, ORIGINAL);
  assert.strictEqual(app.curationState.pendingRefresh.size, 0);
}

async function test_an_edit_newer_than_the_response_is_kept() {
  const show = (app, record) => app.replaceCurationRecord(app.geneCurationSubject(record), record);
  const filled = { ...ORIGINAL, gene_class: "Kinase" };
  for (const before of [ORIGINAL, curatedVersion(1)]) {
    // Saved here while the request was pending.
    const saved = await enrichWhile(before, filled, (app) => {
      const id = app.curationSubjectId(app.geneCurationSubject(ORIGINAL));
      app.curationState.localVersions.set(id, { version: 2, revertedFrom: 0 });
      show(app, curatedVersion(2));
    });
    // Saved by someone else and loaded here meanwhile.
    const loaded = await enrichWhile(before, filled, (app) => show(app, curatedVersion(2)));
    [saved.shown, loaded.shown].forEach((shown) => {
      assert.deepStrictEqual({ ...shown }, { ...curatedVersion(2), gene_class: "Kinase" });
    });
  }
}

async function test_an_unconfirmed_revert_keeps_the_curated_version() {
  const curated = curatedVersion(1);
  const unavailable = { code: "curation_unavailable", label: "Curator edits unavailable", severity: "critical" };
  const responses = {
    "override lookup failed": { ...ORIGINAL, quality_flags: [...ORIGINAL.quality_flags, unavailable] },
    "saved original unavailable": curated,
  };
  for (const [why, response] of Object.entries(responses)) {
    const { app, shown } = await enrichWhile(curated, { ...response, gene_class: "Kinase" });
    assert.deepStrictEqual({ ...shown }, { ...curated, gene_class: "Kinase" }, why);
    assert.ok(app.root("results-window").allText.includes("Curated by c@example.org"), why);
  }
  // The override was looked up without the tumor type it may be saved under.
  const { shown } = await enrichWhile(curated, ORIGINAL, (app) => { app.state.currentResult.annotation_tumor_types = {}; });
  assert.deepStrictEqual({ ...shown }, curated);
}

async function test_a_response_for_another_run_is_dropped() {
  const app = enrichmentApp();
  const shared = { ...STATES.evidence, gene: "SYNSHARED" };
  app.location.search = "?run=run-b";
  const realFetch = app.fetch;
  app.fetch = (url, options) => (url === "/v1/annotate/run-b"
    ? Promise.resolve({
      ok: true, status: 200,
      json: async () => ({ run_id: "run-b", annotations: [shared], fusion_evidence: [], genes_annotated: 1 }),
    })
    : realFetch(url, options));

  app.show("run-a", { ...STATES.reuse, gene: "SYNSHARED" });
  const late = app.enrichAnnotationOnDemand(app.state.currentResult.annotations[0]);
  await waitFor(() => app.jobs.length === 1, "first request");
  assert.strictEqual(app.jobs[0].body.run_id, "run-a");
  await app.loadSharedRun();
  assert.strictEqual(app.state.currentResult.run_id, "run-b");

  // The new run's gene gets its own request, not the old run's.
  const own = app.enrichAnnotationOnDemand(app.state.currentResult.annotations[0]);
  await waitFor(() => app.jobs.length === 2, "second request");
  assert.ok(!("run_id" in app.jobs[1].body), "only a reused verdict needs its run");
  app.jobs[0].finish(complete({ ...STATES.reuse, gene: "SYNSHARED", gene_class: "Late" }));
  assert.strictEqual(await late, null);
  assert.deepStrictEqual({ ...app.state.currentResult.annotations[0] }, { ...shared });

  app.jobs[1].finish(complete({ ...shared, gene_class: "Kinase" }));
  await own;
  const [shown] = app.state.currentResult.annotations;
  assert.strictEqual(shown.gene_class, "Kinase");
  assert.ok(shown.external_evidence && !shown.external_assessment);
}

async function test_a_failure_of_another_run_is_silent_and_one_of_this_run_can_be_retried() {
  const app = enrichmentApp();
  app.show("run-a", STATES.reuse);
  const late = app.enrichAnnotationOnDemand(STATES.reuse);
  await waitFor(() => app.jobs.length === 1);
  app.clearResults();
  app.jobs[0].finish({ status: "failed", error: "Late failure" });
  assert.strictEqual(await late, null);
  assert.strictEqual(app.state.currentResult, null);

  app.show("run-b", STATES.reuse);
  const first = app.enrichAnnotationOnDemand(STATES.reuse);
  await waitFor(() => app.jobs.length === 2);
  app.jobs[1].finish({ status: "failed", error: "PubMed returned 1 of 2 papers." });
  await assert.rejects(() => first, /1 of 2 papers/);
  assert.strictEqual(app.state.currentResult.annotations[0], STATES.reuse, "nothing changed");
  const second = app.enrichAnnotationOnDemand(STATES.reuse);
  await waitFor(() => app.jobs.length === 3);
  app.jobs[2].finish(complete({ ...STATES.reuse, gene_class: "Kinase" }));
  await second;
  assert.strictEqual(app.state.currentResult.annotations[0].gene_class, "Kinase");
}

async function test_a_request_made_while_the_next_run_starts_is_dropped() {
  const app = enrichmentApp();
  app.show("run-a", STATES.reuse);
  const late = app.enrichAnnotationOnDemand(STATES.reuse);
  await waitFor(() => app.jobs.length === 1);
  const realFetch = app.fetch;
  const result = { run_id: "run-b", annotations: [{ ...STATES.evidence, gene: "SYNREUSE" }], fusion_evidence: [] };
  app.fetch = (url, options) => (url === "/job-b"
    ? Promise.resolve({ ok: true, status: 200, json: async () => ({ status: "complete", job_id: "j", result }) })
    : realFetch(url, options));
  await app.pollAnnotationJob("/job-b");
  app.jobs[0].finish(complete(STATES.reuse));
  assert.strictEqual(await late, null);
  assert.ok(!app.state.currentResult.annotations[0].external_assessment);
}

async function test_a_response_for_a_gene_retried_meanwhile_is_dropped() {
  const app = enrichmentApp();
  app.show("run-a", { ...STATES.reuse, error: "Literature retrieval failed: synthetic timeout" });
  app.state.canModifyRun = true;
  app.state.currentRunInputs = [{ fusion: "SYNREUSE" }];
  const late = app.enrichAnnotationOnDemand(app.state.currentResult.annotations[0]);
  await waitFor(() => app.jobs.length === 1);
  const retried = { ...STATES.evidence, gene: "SYNREUSE" };
  const realFetch = app.fetch;
  const reply = (body) => Promise.resolve({ ok: true, status: 200, json: async () => body, text: async () => "" });
  app.fetch = (url, options) => {
    if (url === "/v1/runs/run-a/retry") return reply({ status_url: "/retry" });
    if (url === "/retry") return reply({ status: "complete", result: { annotations: [retried] } });
    return realFetch(url, options);
  };
  await app.retryFailedAnnotations("errors");
  assert.ok(app.state.currentResult.annotations[0].external_evidence, "the retry was applied");
  app.jobs[0].finish(complete(STATES.reuse));
  assert.strictEqual(await late, null);
  assert.ok(!app.state.currentResult.annotations[0].external_assessment);
}

async function test_editor_hides_the_internal_rule_and_saves_untouched_text_as_stored() {
  const stored = `  Bucket I (${RULE}). ACGC could not check it.\n`;
  for (const edit of [null, "  Curator's text. "]) {
    const app = loadCurationApp({
      auth: { can_curate: true },
      routes: async (method, url) => {
        if (method === "GET" && url.startsWith("/v1/curation/gene/")) return [200, { version: 0, override: null }];
        if (method === "PUT") return [200, { version: 1, override: {} }];
        return undefined;
      },
    });
    const annotation = reused("SYNEDIT", {}, { cancer_association_rationale: stored });
    app.state.currentResult = { run_id: "r", annotations: [annotation], fusion_evidence: [], genes_annotated: 1 };
    app.renderAnnotationResult(app.state.currentResult);
    const session = app.createCurationSession(app.geneCurationSubject(annotation), annotation, "evidence");
    session.submitted = { include: { evidence: true }, lists: { evidence: ["90000001"], precedent: [] } };
    session.draft = app.curationDraftFromRecord(session);
    const box = oneByData(app.renderCurationReview(session), "curation", "rationale");
    assert.strictEqual(box.value, "  Bucket I. ACGC could not check it.\n");
    if (edit) {
      box.value = edit;
      box.fire("input");
    }
    assert.strictEqual(app.buildCurationPayload(session).cancer_association_rationale, edit ? edit.trim() : stored);
    const preview = app.renderCurationOverridePreview(
      { curator_email: "c@example.org", payload: { cancer_association_rationale: stored } }, 2, annotation);
    assert.ok(!preview.allText.includes(RULE));
  }
}

// A preview shows every curator-ownable section (CURATED_SECTION_FIELDS), so a
// call-only override lists its Rationale too, as not curator-set: the reused
// verdict's own rationale is never presented as the curator's.
function test_conflict_preview_shows_a_rationale_only_if_the_override_has_one() {
  const app = loadCurationApp({ auth: { can_curate: true } });
  const rationale = (payload) => {
    const preview = app.renderCurationOverridePreview({ curator_email: "c@example.org", payload }, 2, STATES.reuse);
    const terms = preview.querySelectorAll("dt").map((el) => el.textContent);
    return preview.querySelectorAll("dd").map((el) => el.textContent)[terms.indexOf("Rationale")];
  };
  const verdictOnly = app.renderCurationOverridePreview(
    { curator_email: "c@example.org", payload: { cancer_associated: false } }, 2, STATES.reuse);
  assert.ok(!verdictOnly.allText.includes("Synthetic rationale."));
  assert.strictEqual(rationale({ cancer_associated: false }), "Not curator-set (the pipeline's)");
  assert.strictEqual(rationale({ cancer_association_rationale: "Curator's." }), "Curator's.");
}

function test_enrichment_merge_keeps_the_evidence_only_record_and_flag() {
  const app = loadCurationApp({ auth: { can_curate: false } });
  const { external_evidence: record, ...rerun } = STATES.evidence;
  const [merged] = app.mergeAnnotations([STATES.evidence], [{ ...rerun, cancer_associated: false, quality_flags: [] }]);
  assert.strictEqual(merged.cancer_associated, false, "ACGC's own verdict may change");
  assert.deepStrictEqual(merged.external_evidence, record);
  assert.deepStrictEqual(Array.from(merged.quality_flags, (f) => f.code), ["oncotagger_evidence_context"]);
}

runTests("OncoTagger UI", [
  test_reuse_shows_class_credits_and_papers_first,
  test_missing_class_is_plain_oncotagger_never_a_guess,
  test_disagreement_is_a_visible_warning_and_keeps_the_verdict,
  test_unverified_citations_or_missing_papers_are_not_a_disagreement,
  test_unchecked_verdicts_stay_visible,
  test_curator_override_puts_oncotagger_in_the_past_tense,
  test_evidence_only_credits_acgc_and_marks_cited_papers,
  test_evidence_only_without_papers_says_why,
  test_genes_without_a_record_are_unchanged,
  test_reused_row_saved_before_the_new_fields,
  test_other_producers_are_not_called_oncotagger,
  test_inserted_text_never_becomes_markup,
  test_enrichment_merge_keeps_a_reused_verdict,
  test_enrichment_merge_keeps_the_evidence_only_record_and_flag,
  test_enrichment_merge_removes_a_paper_the_server_found_retracted,
  test_a_retracted_paper_leaves_every_field_that_lists_it,
  test_a_retracted_paper_the_curator_added_is_removed,
  test_a_retraction_is_the_only_change_to_a_newer_edit,
  test_a_retracted_paper_never_comes_back,
  test_a_failed_submission_keeps_the_retractions_of_the_run_on_screen,
  test_retractions_do_not_leak_into_the_next_run,
  test_a_retraction_learned_in_a_saved_run_never_filters_the_job_that_takes_the_screen_back,
  test_a_rerun_whose_first_status_fails_keeps_the_run_on_screen,
  test_a_retraction_learned_while_a_job_runs_stays_with_its_result,
  test_a_newer_edit_carried_into_another_run_keeps_the_papers_only_its_own_run_lost,
  test_a_retraction_read_after_leaving_and_reopening_its_run_still_reaches_its_card,
  test_a_failed_submission_keeps_the_opened_run_rerunnable,
  test_a_same_version_answer_missing_a_curated_paper_keeps_it,
  test_a_same_version_answer_listing_another_paper_does_not_add_it,
  test_a_newer_curator_version_removing_a_paper_removes_it,
  test_a_newer_curator_version_adding_a_paper_adds_it,
  test_a_newer_curator_version_of_a_reused_verdict_replaces_its_paper,
  test_a_newer_curator_version_of_a_reused_verdict_adds_a_paper,
  test_a_newer_curator_version_of_a_reused_verdict_removes_a_paper,
  test_the_same_curator_version_of_a_reused_verdict_changes_nothing_it_owns,
  test_an_older_curator_version_of_a_reused_verdict_changes_nothing_it_owns,
  test_a_newer_curator_version_releasing_the_call_of_a_reused_verdict_restores_it,
  test_a_newer_curator_version_releasing_the_citations_of_a_reused_verdict_restores_them,
  test_a_paper_reported_retracted_leaves_the_card_but_not_the_stored_edit,
  test_a_confirmed_revert_shows_the_saved_original,
  test_a_confirmed_revert_of_an_edit_saved_here,
  test_a_revert_made_here_whose_reload_failed_is_completed,
  test_an_edit_newer_than_the_response_is_kept,
  test_an_unconfirmed_revert_keeps_the_curated_version,
  test_a_response_for_another_run_is_dropped,
  test_a_failure_of_another_run_is_silent_and_one_of_this_run_can_be_retried,
  test_a_request_made_while_the_next_run_starts_is_dropped,
  test_a_response_for_a_gene_retried_meanwhile_is_dropped,
  test_editor_hides_the_internal_rule_and_saves_untouched_text_as_stored,
  test_conflict_preview_shows_a_rationale_only_if_the_override_has_one,
]);
