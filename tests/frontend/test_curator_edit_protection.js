// A curator's version of a gene (ordinary or OncoTagger) is never replaced on
// screen by an automatic answer that is behind it, whichever path brings it (an
// enrichment response, a job or fusion-evidence poll, a refresh); retries are
// offered only where the server allows them; and a curation outage reads as
// "can't check right now", never as curated. Every case is its own test, so one
// failure can't hide another; cases about the new recheck_allowed field are kept
// apart from behaviour cases. Run via tests/test_frontend_curator_edit_protection.py.
"use strict";

const assert = require("assert");
const { loadCurationApp, runTests, byData, oneByData, waitFor, flush } = require("./curation_harness");

function geneAnnotation(overrides = {}) {
  return {
    gene: "ALK",
    fusions: ["EML4::ALK"],
    cancer_associated: true,
    cancer_association_rationale: "Pipeline rationale.",
    citations: ["111"],
    evidence_cards: [],
    supporting_quotes: [],
    clinical_actionability: null,
    quality_flags: [],
    retrieved_pmids: [],
    insufficient_evidence: false,
    curated: false, // the server always says (GeneAnnotation.curated)
    ...overrides,
  };
}

const PRECEDENT = {
  confidence_score: 1, confidence_level: "high", summary: "Curator precedent.", confidence_explanation: "Curator.",
  pmids: ["444"], score_components: [], evidence: [{ pmid: "444", title: "Precedent" }], curated: true,
};

// ALK as curated in another browser (v3): this page never saved it, it only
// received it (a run reload or a newer answer), so it has no local version for it.
// No recheck_allowed: behaviour cases don't depend on the new field.
const CURATED_ELSEWHERE = geneAnnotation({
  cancer_association_rationale: "Curator v3.",
  citations: ["333"],
  evidence_cards: [{ pmid: "333", title: "Curated card" }],
  clinical_actionability: PRECEDENT,
  curated: true,
  curated_by: "other@mskcc.org",
  curated_at: "2026-12-01T00:00:00Z",
  curation_version: 3,
  curated_fields: ["cancer_association_rationale", "citations", "evidence_cards", "therapeutic_precedent"],
});

const REUSED = {
  external_assessment: {
    producer: "oncotagger", bucket: "I", assessment_id: "a1", rationale_status: "ok", papers: [], fetched_pmids: [],
  },
};

function show(app, annotations, resultOverrides = {}) {
  app.state.currentResult = {
    run_id: "run-1",
    genes_annotated: annotations.length,
    fusions_processed: annotations.length,
    annotation_tumor_types: Object.fromEntries(annotations.map((a) => [a.gene, "LUAD"])),
    annotations,
    fusion_evidence: [],
    ...resultOverrides,
  };
}

const subjectOf = (app, gene) => app.geneCurationSubject({ gene });
const polledNow = (app, gene) =>
  app.shownCuratedVersion(subjectOf(app, gene), app.findCurationRecord(subjectOf(app, gene)));
const alkIn = (annotations) => annotations.find((a) => a.gene === "ALK");
const plain = (value) => JSON.parse(JSON.stringify(value));

function enrich(app, incoming, polled = polledNow(app, "ALK")) {
  return alkIn(app.mergeAnnotations(app.state.currentResult.annotations, [incoming], polled));
}

function assertCuratorsV3(merged) {
  assert.strictEqual(merged.curated, true);
  assert.strictEqual(merged.curation_version, 3);
  assert.strictEqual(merged.curated_by, "other@mskcc.org");
  assert.strictEqual(merged.cancer_association_rationale, "Curator v3.");
  assert.deepStrictEqual(plain(merged.citations), ["333"]);
  assert.deepStrictEqual(plain(merged.evidence_cards), [{ pmid: "333", title: "Curated card" }]);
  assert.deepStrictEqual(plain(merged.clinical_actionability), PRECEDENT);
  assert.strictEqual(merged.insufficient_evidence, false);
}

const tests = [];
const test = (name, fn) => {
  Object.defineProperty(fn, "name", { value: name });
  tests.push(fn);
};

// ---------------------------------------------------------------------------
// Late answers: an older or unversioned answer never displaces a newer version
// ---------------------------------------------------------------------------

test("enrichment_older_curated_version_keeps_newer_saved_elsewhere", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const merged = enrich(app, geneAnnotation({
    cancer_association_rationale: "Curator v2.", citations: ["222"], curated: true, curated_by: "cur@mskcc.org",
    curation_version: 2, curated_fields: ["cancer_association_rationale", "citations"], gene_class: "Kinase",
  }));
  assertCuratorsV3(merged);
  assert.strictEqual(merged.gene_class, "Kinase", "what was asked for is still added");
});

test("enrichment_uncurated_answer_from_before_the_save_keeps_the_curators_version", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  // Asked for while the page showed no curator's version (polled null).
  const merged = enrich(app, geneAnnotation({ gene_summary: "Generated summary." }), null);
  assertCuratorsV3(merged);
  assert.strictEqual(merged.gene_summary, "Generated summary.", "a field the curator doesn't own is added");
});

test("job_poll_uncurated_late_answer_keeps_a_version_saved_elsewhere", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const previous = app.state.currentResult;
  const poll = { ...previous, annotations: [geneAnnotation({ citations: [], insufficient_evidence: true })] };
  assertCuratorsV3(alkIn(app.reconcileAnnotationResult(previous, poll).annotations));
});

test("job_poll_older_curated_version_keeps_the_newer_one", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const previous = app.state.currentResult;
  const poll = { ...previous, annotations: [geneAnnotation({ curated: true, curation_version: 2, cancer_association_rationale: "Curator v2." })] };
  assertCuratorsV3(alkIn(app.reconcileAnnotationResult(previous, poll).annotations));
});

test("fusion_evidence_poll_uncurated_answer_keeps_a_curated_fusion", () => {
  const app = loadCurationApp();
  const curated = {
    fusion: "EML4::ALK", tumor_type: "LUAD", interpretation: "Curator's.", pmids: ["555"], retrieved_count: 1,
    evidence_cards: [], quality_flags: [], curated: true, curation_version: 2, curated_fields: ["interpretation", "pmids"],
  };
  const poll = { ...curated, interpretation: "Generated.", pmids: [], retrieved_count: 0, curated: false, curation_version: null, curated_fields: [] };
  const [kept] = app.reconcileFusionEvidence([curated], [poll]);
  assert.strictEqual(kept.interpretation, "Curator's.");
  assert.deepStrictEqual(plain(kept.pmids), ["555"]);
  assert.strictEqual(kept.curated, true);
});

test("refresh_after_a_save_here_keeps_it_over_an_older_answer", async () => {
  const older = geneAnnotation({ curated: true, curation_version: 3, cancer_association_rationale: "Curator v3." });
  const app = loadCurationApp({
    routes: async (method, url) => (method === "GET" && url === "/v1/annotate/run-1"
      ? [200, { run_id: "run-1", annotation_tumor_types: { ALK: "LUAD" }, annotations: [older], fusion_evidence: [] }]
      : undefined),
  });
  const saved = geneAnnotation({ curated: true, curation_version: 4, cancer_association_rationale: "Saved here v4." });
  show(app, [saved]);
  const subject = app.geneCurationSubject(saved);
  app.curationState.localVersions.set(app.curationSubjectId(subject), { version: 4, revertedFrom: 0 });
  await app.reloadCurationSubject(subject);
  const shown = app.state.currentResult.annotations[0];
  assert.strictEqual(shown.curation_version, 4);
  assert.strictEqual(shown.cancer_association_rationale, "Saved here v4.");
});

// ---------------------------------------------------------------------------
// The same curator version: a partial answer never clears what the curator set
// ---------------------------------------------------------------------------

const SAME_VERSION_PARTIALS = {
  "citations empty": { citations: [] },
  "citations null": { citations: null },
  "citations omitted": { citations: undefined },
  "rationale empty string": { cancer_association_rationale: "" },
  "rationale null": { cancer_association_rationale: null },
  "rationale omitted": { cancer_association_rationale: undefined },
  "evidence cards empty": { evidence_cards: [] },
  "evidence cards omitted": { evidence_cards: undefined },
  "precedent null": { clinical_actionability: null },
  "insufficient evidence flipped": { insufficient_evidence: true },
};

Object.entries(SAME_VERSION_PARTIALS).forEach(([label, change]) => {
  test(`same_version_answer_with_${label.replace(/ /g, "_")}_keeps_the_curators_field`, () => {
    const app = loadCurationApp();
    show(app, [CURATED_ELSEWHERE]);
    const partial = { ...CURATED_ELSEWHERE, gene_class: "Kinase", ...change };
    Object.keys(change).forEach((key) => { if (change[key] === undefined) delete partial[key]; });
    const merged = enrich(app, partial);
    assertCuratorsV3(merged);
    assert.strictEqual(merged.gene_class, "Kinase");
  });
});

// ---------------------------------------------------------------------------
// Uncurated partial answers (e.g. while overrides couldn't be looked up)
// ---------------------------------------------------------------------------

[["empty", []], ["null", null], ["omitted", undefined]].forEach(([label, citations]) => {
  test(`uncurated_partial_answer_with_citations_${label}_never_clears_them`, () => {
    const app = loadCurationApp();
    show(app, [CURATED_ELSEWHERE]);
    const partial = geneAnnotation({
      citations, insufficient_evidence: true, gene_class: "Kinase",
      quality_flags: [{ code: "curation_unavailable", label: "Curator edits unavailable", severity: "critical" }],
    });
    if (citations === undefined) delete partial.citations;
    const merged = enrich(app, partial);
    assertCuratorsV3(merged);
    assert.strictEqual(merged.gene_class, "Kinase");
  });
});

// ---------------------------------------------------------------------------
// Explicit and newer: still applied
// ---------------------------------------------------------------------------

test("newer_curated_version_from_the_server_wins", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const merged = enrich(app, { ...CURATED_ELSEWHERE, curation_version: 4, cancer_association_rationale: "Curator v4.", citations: [] });
  assert.strictEqual(merged.curation_version, 4);
  assert.strictEqual(merged.cancer_association_rationale, "Curator v4.");
  assert.deepStrictEqual(plain(merged.citations), []);
});

test("confirmed_revert_shows_the_pipeline_version", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const merged = enrich(app, geneAnnotation({ curated: false, curation_version: null }));
  assert.strictEqual(merged.curated, false);
  assert.strictEqual(merged.cancer_association_rationale, "Pipeline rationale.");
  assert.deepStrictEqual(plain(merged.citations), ["111"]);
});

// ---------------------------------------------------------------------------
// OncoTagger genes: the same ordering rule
// ---------------------------------------------------------------------------

const REUSED_CURATED = { ...CURATED_ELSEWHERE, ...REUSED };

test("oncotagger_same_version_partial_answer_keeps_the_curators_citations", () => {
  const app = loadCurationApp();
  show(app, [REUSED_CURATED]);
  assertCuratorsV3(enrich(app, { ...REUSED_CURATED, citations: [], insufficient_evidence: true }));
});

test("oncotagger_older_version_then_newer_saved_elsewhere_keeps_the_newer", () => {
  const app = loadCurationApp();
  show(app, [REUSED_CURATED]);
  assertCuratorsV3(enrich(app, { ...REUSED_CURATED, curation_version: 2, cancer_association_rationale: "Curator v2.", citations: ["222"] }));
});

test("oncotagger_confirmed_revert_still_restores_the_verdict", () => {
  const app = loadCurationApp();
  show(app, [REUSED_CURATED]);
  const original = geneAnnotation({ ...REUSED, curated: false, curation_version: null, curated_fields: [] });
  const merged = enrich(app, original);
  assert.strictEqual(merged.curated, false);
  assert.strictEqual(merged.cancer_association_rationale, "Pipeline rationale.");
});

// ---------------------------------------------------------------------------
// Retry offers (behaviour: records without the new field)
// ---------------------------------------------------------------------------

const walk = (root) => [root, ...root.children.flatMap(walk)];
const byClass = (app, name) => walk(app.root("results-window"))
  .find((node) => String(node.className || "").split(" ").includes(name));

function renderNoResult(app, annotations) {
  show(app, annotations);
  app.state.canModifyRun = true;
  app.state.resultsViewMode = "noresult";
  app.renderAnnotationResult(app.state.currentResult);
}

const CLEARED = geneAnnotation({
  citations: [], insufficient_evidence: true, curated: true, curated_by: "cur@mskcc.org",
  curated_at: "2026-12-01T00:00:00Z", curation_version: 2, curated_fields: ["citations"],
});
const FAILED_CURATED = geneAnnotation({
  error: "Synthesis error: timeout", insufficient_evidence: true, curated: true, curated_by: "cur@mskcc.org",
  curated_at: "2026-12-01T00:00:00Z", curation_version: 2, curated_fields: ["cancer_associated"],
});
const PLAIN_NO_RESULT = geneAnnotation({ gene: "BRAF", citations: [], insufficient_evidence: true });
const PLAIN_FAILED = geneAnnotation({ gene: "KRAS", error: "Synthesis error: timeout", insufficient_evidence: true });

test("curated_gene_with_no_citations_is_not_offered_a_recheck", () => {
  const app = loadCurationApp();
  renderNoResult(app, [CLEARED]);
  assert.strictEqual(app.state.resultsViewMode, "noresult");
  assert.strictEqual(byClass(app, "recheck-no-result-genes"), undefined);
});

test("curated_gene_with_no_citations_shows_as_curated", () => {
  const app = loadCurationApp();
  renderNoResult(app, [CLEARED]);
  assert.ok(app.root("results-window").allText.includes("Curated by cur@mskcc.org"));
});

test("curated_failed_gene_is_not_offered_a_failed_annotation_retry", () => {
  const app = loadCurationApp();
  renderNoResult(app, [FAILED_CURATED]);
  assert.strictEqual(byClass(app, "retry-failed-annotations"), undefined);
  assert.deepStrictEqual(app.retryableErrorAnnotations([FAILED_CURATED]), []);
});

test("uncurated_genes_are_still_offered_both_retries", () => {
  const app = loadCurationApp();
  renderNoResult(app, [CLEARED, FAILED_CURATED, PLAIN_NO_RESULT, PLAIN_FAILED]);
  assert.ok(byClass(app, "recheck-no-result-genes"));
  assert.ok(byClass(app, "retry-failed-annotations"));
  assert.deepStrictEqual(app.recheckNoResultAnnotations([CLEARED, PLAIN_NO_RESULT]).map((a) => a.gene), ["BRAF"]);
  assert.deepStrictEqual(app.retryableErrorAnnotations([FAILED_CURATED, PLAIN_FAILED]).map((a) => a.gene), ["KRAS"]);
});

test("a_save_made_here_is_not_offered_a_recheck", () => {
  const app = loadCurationApp();
  const saved = app.curatedRecordFromOverride(
    { type: "gene", key: "ALK", tumorType: "LUAD", label: "ALK" }, geneAnnotation(),
    { version: 1, override: { curator_email: "cur@mskcc.org", updated_at: "2026-12-01T00:00:00Z", payload: { citations: [] } } },
  );
  assert.strictEqual(saved.insufficient_evidence, true);
  assert.deepStrictEqual(app.recheckNoResultAnnotations([saved]), []);
});

// ---------------------------------------------------------------------------
// The server's recheck_allowed field
// ---------------------------------------------------------------------------

const OUTAGE = [{ code: "curation_unavailable", label: "Curator edits unavailable", severity: "critical" }];

test("field_recheck_allowed_false_is_never_offered_either_retry", () => {
  const app = loadCurationApp();
  const noResult = { ...PLAIN_NO_RESULT, recheck_allowed: false };
  const failed = { ...PLAIN_FAILED, recheck_allowed: false };
  renderNoResult(app, [noResult, failed]);
  assert.strictEqual(byClass(app, "recheck-no-result-genes"), undefined);
  assert.strictEqual(byClass(app, "retry-failed-annotations"), undefined);
});

test("field_curation_outage_reads_as_try_again_not_as_curated", () => {
  const app = loadCurationApp();
  renderNoResult(app, [{ ...PLAIN_NO_RESULT, recheck_allowed: false, quality_flags: OUTAGE }]);
  const text = app.root("results-window").allText;
  const note = byClass(app, "annotation-retry-unavailable");
  assert.ok(note, "a note says why it can't be re-checked");
  assert.ok(note.textContent.includes("couldn't be checked right now") && note.textContent.includes("BRAF"));
  assert.ok(note.textContent.includes("Try again"));
  assert.ok(!text.includes("Curated by"), "not shown as a curator's");
  assert.strictEqual(byClass(app, "recheck-no-result-genes"), undefined);
});

test("field_a_curated_gene_gets_no_outage_note", () => {
  const app = loadCurationApp();
  renderNoResult(app, [{ ...CLEARED, recheck_allowed: false }]);
  assert.strictEqual(byClass(app, "annotation-retry-unavailable"), undefined);
});


// ---------------------------------------------------------------------------
// Unmarked partial answers (no `curated` property, no curation_unavailable):
// they say nothing about the curator's version, so they never clear it, even
// when the version on screen matches the one shown when they were asked for
// ---------------------------------------------------------------------------

const unmarked = (fields) => ({ gene: "ALK", ...fields });

[["empty", []], ["null", null], ["omitted", undefined]].forEach(([label, citations]) => {
  test(`unmarked_enrichment_answer_with_citations_${label}_keeps_the_curators_version`, () => {
    const app = loadCurationApp();
    show(app, [CURATED_ELSEWHERE]);
    const partial = unmarked({ citations, gene_class: "Kinase" });
    if (citations === undefined) delete partial.citations;
    const merged = enrich(app, partial); // polled matches what is on screen
    assertCuratorsV3(merged);
    assert.strictEqual(merged.gene_class, "Kinase", "a field the curator doesn't own is added");
  });
});

test("unmarked_job_poll_with_empty_citations_keeps_the_curators_version", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const previous = app.state.currentResult;
  const poll = { ...previous, annotations: [unmarked({ citations: [] })] };
  assertCuratorsV3(alkIn(app.reconcileAnnotationResult(previous, poll).annotations));
});

test("unmarked_answer_after_a_revert_made_here_keeps_the_pending_revert", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const id = app.curationSubjectId(subjectOf(app, "ALK"));
  app.curationState.localVersions.set(id, { version: 0, revertedFrom: 3 });
  app.curationState.pendingRefresh.add(id);
  const merged = enrich(app, unmarked({ citations: [] }));
  assertCuratorsV3(merged);
  assert.ok(app.curationState.pendingRefresh.has(id), "still waiting for the server's pipeline version");
});

test("oncotagger_unmarked_answer_keeps_the_curators_version", () => {
  const app = loadCurationApp();
  show(app, [{ ...CURATED_ELSEWHERE, ...REUSED }]);
  assertCuratorsV3(enrich(app, unmarked({ citations: [], ...REUSED })));
});

test("unmarked_fusion_evidence_poll_keeps_a_curated_fusion", () => {
  const app = loadCurationApp();
  const curated = {
    fusion: "EML4::ALK", tumor_type: "LUAD", interpretation: "Curator's.", pmids: ["555"], retrieved_count: 1,
    evidence_cards: [], quality_flags: [], curated: true, curation_version: 2, curated_fields: ["interpretation", "pmids"],
  };
  const [kept] = app.reconcileFusionEvidence([curated], [{ fusion: "EML4::ALK", tumor_type: "LUAD", pmids: [] }]);
  assert.deepStrictEqual(plain(kept.pmids), ["555"]);
  assert.strictEqual(kept.curated, true);
});

// ---------------------------------------------------------------------------
// A confirmed revert is rebuilt from the server's record
// ---------------------------------------------------------------------------

const PIPELINE_NO_RESULT = geneAnnotation({ citations: [], insufficient_evidence: true, cancer_association_rationale: "" });

test("revert_rebuilds_curator_metadata_from_the_server", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const merged = enrich(app, PIPELINE_NO_RESULT);
  assert.strictEqual(merged.curated, false);
  ["curated_by", "curated_at", "curation_version", "curated_fields"].forEach((key) => {
    assert.ok(!(key in merged), `${key} is the server's (omitted), not carried over`);
  });
  assert.deepStrictEqual(plain(merged.citations), []);
  assert.strictEqual(merged.cancer_association_rationale, "");
  assert.strictEqual(merged.clinical_actionability, null);
});

test("field_revert_from_a_not_recheckable_curated_gene_regains_the_recheck_offer", () => {
  const app = loadCurationApp();
  show(app, [{ ...CURATED_ELSEWHERE, recheck_allowed: false }]);
  const merged = enrich(app, PIPELINE_NO_RESULT);
  assert.ok(!("recheck_allowed" in merged), "the server's flag (omitted) replaces the stale false");
  assert.deepStrictEqual(app.recheckNoResultAnnotations([merged]).map((a) => a.gene), ["ALK"]);
  renderNoResult(app, [merged]);
  assert.ok(byClass(app, "recheck-no-result-genes"), "re-check offered again");
});

test("field_oncotagger_revert_from_a_not_recheckable_gene_regains_the_flag", () => {
  const app = loadCurationApp();
  show(app, [{ ...CURATED_ELSEWHERE, ...REUSED, recheck_allowed: false }]);
  const merged = enrich(app, { ...PIPELINE_NO_RESULT, ...REUSED });
  assert.strictEqual(merged.curated, false);
  assert.ok(!("recheck_allowed" in merged));
});

test("field_a_fresh_answer_clears_a_stale_outage_flag_on_an_uncurated_gene", () => {
  const app = loadCurationApp();
  show(app, [{ ...PIPELINE_NO_RESULT, recheck_allowed: false, quality_flags: OUTAGE }]);
  const merged = enrich(app, PIPELINE_NO_RESULT, null);
  assert.ok(!("recheck_allowed" in merged));
  assert.deepStrictEqual(app.recheckNoResultAnnotations([merged]).map((a) => a.gene), ["ALK"]);
});

// ---------------------------------------------------------------------------
// Retries: a row the server reports it didn't write is never merged
// ---------------------------------------------------------------------------

function retryApp(jobStatus) {
  return loadCurationApp({
    routes: async (method, url) => {
      if (method === "POST" && url === "/v1/runs/run-1/retry") {
        return [200, { job_id: "job-9", status_url: "/v1/annotate/jobs/job-9" }];
      }
      if (method === "GET" && url === "/v1/annotate/jobs/job-9") return [200, jobStatus];
      return undefined;
    },
  });
}

// The job result carries ALK as served under the NSCLC tumor type the retry asked
// for, where a curator owns it; the row is LUAD and was not written.
const NSCLC_CURATED = geneAnnotation({
  citations: ["999"], cancer_association_rationale: "NSCLC curator.", curated: true, curated_by: "nsclc@mskcc.org",
  curation_version: 1, curated_fields: ["citations"], recheck_allowed: false,
});

[["noresult", geneAnnotation({ citations: [], insufficient_evidence: true, cancer_association_rationale: "" })],
 ["errors", geneAnnotation({ citations: [], insufficient_evidence: true, error: "Synthesis error: timeout" })]]
  .forEach(([kind, row]) => {
    test(`retry_${kind}_never_merges_a_row_the_server_refused_to_write`, async () => {
      const message = "ALK was curated while this ran; the curator's version was kept";
      const app = retryApp({
        status: "complete", result: { annotations: [NSCLC_CURATED] },
        retry_outcomes: [{ input: "ALK", row_gene: "ALK", resolved_gene: "ALK", message }],
      });
      renderNoResult(app, [row]);
      await app.retryFailedAnnotations(kind);
      const alk = app.state.currentResult.annotations[0];
      assert.deepStrictEqual(plain(alk), plain(row), "the LUAD row is exactly as it was");
      assert.ok(app.root("results-window").allText.includes(message), "the server's reason is shown");
    });
  });

test("retry_targets_written_leaves_out_every_row_the_server_reports", () => {
  const app = loadCurationApp();
  const targets = app.retryTargetsWritten(
    [{ fusion: "ALK" }, { fusion: "braf" }, { fusion: "CD246" }],
    [{ input: "ALK", row_gene: "ALK" }, { input: "CD246", row_gene: "LTK" }],
  );
  assert.deepStrictEqual([...targets], ["BRAF"]);
});

// ---------------------------------------------------------------------------
// Subject identity: versions of different subjects are never compared
// ---------------------------------------------------------------------------

// The fusion was submitted as transcript accessions; its re-run resolves them to
// EML4::ALK (the server does: literature.py). The accession subject has its own
// curator's version (v3) and EML4::ALK another (v1): the card becomes EML4::ALK's.
const ACCESSIONS = "ENST00000318522::ENST00000389048";
const fusionItem = (overrides) => ({
  input: ACCESSIONS, tumor_type: "LUAD", retrieval_status: "ok", retrieved_count: 1, evidence_cards: [],
  quality_flags: [], well_supported: true, ...overrides,
});
const ACCESSION_V3 = fusionItem({
  fusion: ACCESSIONS, interpretation: "accession edit", pmids: ["333"], curated: true, curated_by: "acc@x",
  curated_at: "2026-12-01T00:00:00Z", curation_version: 3, curated_fields: ["interpretation", "pmids"],
});

test("fusion_rerun_resolving_an_accession_shows_the_canonical_fusions_own_version", () => {
  const app = loadCurationApp();
  const canonical = fusionItem({
    fusion: "EML4::ALK", interpretation: "canonical edit", pmids: ["111"], curated: true, curated_by: "can@x",
    curated_at: "2026-12-02T00:00:00Z", curation_version: 1, curated_fields: ["interpretation"],
  });
  const [shown] = app.mergeFusionEvidence([ACCESSION_V3], [canonical]);
  assert.strictEqual(shown.fusion, "EML4::ALK");
  assert.strictEqual(shown.curation_version, 1, "EML4::ALK's v1, not the accession's v3");
  assert.strictEqual(shown.interpretation, "canonical edit");
  assert.strictEqual(shown.curated_by, "can@x");
  assert.deepStrictEqual(plain(shown.pmids), ["111"]);
  assert.deepStrictEqual(plain(shown.curated_fields), ["interpretation"]);
});

test("fusion_rerun_resolving_an_accession_to_an_uncurated_fusion_carries_nothing_over", () => {
  const app = loadCurationApp();
  const pipeline = fusionItem({ fusion: "EML4::ALK", interpretation: "pipeline", pmids: ["111"], curated: false });
  const [shown] = app.mergeFusionEvidence([ACCESSION_V3], [pipeline]);
  assert.strictEqual(shown.curated, false);
  assert.strictEqual(shown.interpretation, "pipeline");
  assert.deepStrictEqual(plain(shown.pmids), ["111"]);
  ["curated_by", "curated_at", "curation_version", "curated_fields"].forEach((key) => {
    assert.ok(!(key in shown), `${key} isn't the accession's`);
  });
});

test("job_poll_under_another_tumor_type_shows_that_subjects_version", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]); // ALK under LUAD, v3
  const previous = app.state.currentResult;
  const nsclc = geneAnnotation({
    cancer_association_rationale: "NSCLC edit.", citations: ["555"], curated: true, curated_by: "n@x",
    curation_version: 1, curated_fields: ["cancer_association_rationale", "citations"],
  });
  const next = { ...previous, annotations: [nsclc], annotation_tumor_types: { ALK: "NSCLC" } };
  const shown = alkIn(app.reconcileAnnotationResult(previous, next).annotations);
  assert.strictEqual(shown.curation_version, 1);
  assert.strictEqual(shown.cancer_association_rationale, "NSCLC edit.");
  assert.deepStrictEqual(plain(shown.citations), ["555"]);
  assert.strictEqual(shown.clinical_actionability, null, "LUAD's v3 precedent isn't carried over");
});

test("retry_under_another_tumor_type_serves_the_row_under_it", async () => {
  const row = geneAnnotation({ citations: [], insufficient_evidence: true, error: "Synthesis error: timeout" });
  const app = retryApp({
    status: "complete", retry_outcomes: [],
    result: { annotations: [geneAnnotation({ gene_summary: "Retried." })], annotation_tumor_types: { ALK: "NSCLC" } },
  });
  renderNoResult(app, [row]);
  await app.retryFailedAnnotations("errors");
  assert.strictEqual(app.state.currentResult.annotations[0].gene_summary, "Retried.");
  assert.strictEqual(app.state.currentResult.annotation_tumor_types.ALK, "NSCLC", "as the server stores it");
});

test("enrichment_asked_under_one_tumor_type_never_lands_on_a_row_now_under_another", () => {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE], { annotation_tumor_types: { ALK: "NSCLC" } }); // the row moved to NSCLC
  const luadAnswer = geneAnnotation({
    cancer_association_rationale: "LUAD v9.", curated: true, curation_version: 9, curated_fields: ["cancer_association_rationale"],
  });
  const [kept] = app.mergeAnnotations(app.state.currentResult.annotations, [luadAnswer], null, { ALK: "LUAD" });
  assertCuratorsV3(kept);
});

// ---------------------------------------------------------------------------
// Interleavings: 450 seeded sequences on an ordinary gene, a reused OncoTagger
// verdict and a fusion. The sequences mix:
//   - local saves and reverts, with fresh, delayed and failed refreshes;
//   - remote saves (some releasing sections) and remote reverts;
//   - enrichment, re-run and job-poll answers delivered in any order;
//   - refreshes and conflict reloads;
//   - confirmations from the conflict preview, and call-editor saves that
//     conflict before the PUT or on it.
// The subject itself changes too: the gene moves to another tumor type, and
// the fusion's transcript accessions resolve to EML4::ALK. Each subject has its
// own server-side overrides.
// After every step, and after every event that happens while a request is in
// flight:
// (1) the curator version on screen never goes down, except to the pipeline
//     version after the server really reverted a version at least as new.
//     Versions of different subjects aren't comparable, so this applies while
//     the subject on screen stays the same;
// (2) every field of every curator-ownable section (CURATED_SECTION_FIELDS),
//     plus the curation metadata, equals the server's record for the subject
//     and version on screen (the subject's pipeline record when none);
// (3) the draft's expected version moves to a version V only once V was shown
//     in full, by one of the three writers:
//     - a conflict reload: V is on screen for the draft's subject;
//     - a confirmed preview: the preview showed every section, as V has it;
//     - a call-editor conflict: the error showed V's call, the only section a
//       call save replaces.
// ---------------------------------------------------------------------------

function seeded(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// The server, modelled independently of the page. For each section of an
// override payload this gives a sample value and how the server overlays that
// section on the pipeline record, in the server's order (src/pipeline/
// curation.py: apply_override, apply_fusion_override).
// test_the_model_covers_every_curator_ownable_section checks these sections
// are exactly the page's (CURATED_SECTION_FIELDS).
// Evidence types and how the preview must name them, written out here rather than
// taken from the page. A version's papers have different types.
const EVIDENCE_TYPE_NAMES = {
  clinical: "clinical", preclinical: "preclinical", case_report: "case report", review: "review", other: "other",
};
const typeOf = (n) => Object.keys(EVIDENCE_TYPE_NAMES)[n % 5];
const card = (pmid, version, nth = 0) => ({
  pmid, evidence_type: typeOf(version + nth), selected_reason: `Card v${version}.`, quote: null,
});
const MODEL_SECTIONS = {
  gene: {
    cancer_association_rationale: {
      sample: (rand, v) => `Rationale v${v}.`,
      overlay: (rec, value) => { rec.cancer_association_rationale = value; },
    },
    citations: {
      sample: (rand, v) => (rand() < 0.3 ? [] : [String(800000 + v)]),
      overlay: (rec, value) => { rec.citations = value; rec.insufficient_evidence = !value.length; },
    },
    evidence_cards: {
      sample: (rand, v) => (rand() < 0.3 ? [] : [card(String(810000 + v), v), card(String(815000 + v), v, 1)]),
      overlay: (rec, value) => { rec.evidence_cards = value; },
    },
    supporting_quotes: {
      sample: (rand, v) => (rand() < 0.3 ? [] : [{ pmid: String(820000 + v), quote: `Quote v${v}.` }]),
      overlay: (rec, value) => { rec.supporting_quotes = value; },
    },
    therapeutic_precedent: {
      sample: (rand, v) => ({
        summary: `Precedent v${v}.`,
        precedents: rand() < 0.3 ? [] : [830000 + v, 835000 + v].map((pmid, nth) => (
          { pmid: String(pmid), quote: null, therapies: ["alectinib"], evidence_type: typeOf(v + nth) })),
      }),
      overlay: (rec, value, ov) => {
        rec.clinical_actionability = value.precedents.length
          ? { summary: value.summary, pmids: value.precedents.map((item) => item.pmid), evidence: value.precedents, curated: true, curated_by: ov.by }
          : null;
      },
    },
    cancer_associated: {
      sample: (rand) => rand() < 0.5,
      overlay: (rec, value) => { rec.cancer_associated = value; rec.insufficient_evidence = false; },
    },
  },
  fusion: {
    interpretation: {
      sample: (rand, v) => `Interpretation v${v}.`,
      overlay: (rec, value) => { rec.interpretation = value; },
    },
    well_supported: {
      sample: (rand) => rand() < 0.5,
      overlay: (rec, value) => { rec.well_supported = value; },
    },
    pmids: {
      sample: (rand, v) => (rand() < 0.3 ? [] : [String(840000 + v)]),
      overlay: (rec, value) => { rec.pmids = value; rec.retrieved_count = value.length; },
    },
    evidence_cards: {
      sample: (rand, v) => (rand() < 0.3 ? [] : [card(String(850000 + v), v), card(String(855000 + v), v, 1)]),
      overlay: (rec, value) => { rec.evidence_cards = value.map((item) => ({ ...item, fusion: rec.fusion })); },
    },
  },
};

// How a field is compared: what matters of it on screen.
const PROJECTIONS = {
  clinical_actionability: (value) => (value
    ? {
      summary: value.summary, pmids: [...(value.pmids || [])], curated: value.curated === true, curated_by: value.curated_by || null,
      evidence: (value.evidence || []).map((item) => ({ pmid: item.pmid, evidence_type: item.evidence_type })),
    }
    : null),
  evidence_cards: (value) => (value || []).map((item) => ({
    pmid: item.pmid, evidence_type: item.evidence_type, selected_reason: item.selected_reason || null,
  })),
  supporting_quotes: (value) => (value || []).map((item) => ({ pmid: item.pmid, quote: item.quote })),
  insufficient_evidence: (value) => Boolean(value),
};

// Every field of every curator-ownable section of `type`, from the page's one
// list, and the curation metadata.
function ownable(app, type, record) {
  const fields = new Set(Object.values(app.curationSectionTables().fields[type]).flat());
  const out = {};
  [...fields].sort().forEach((field) => {
    const project = PROJECTIONS[field];
    const value = record[field];
    out[field] = project ? project(value) : Array.isArray(value) ? [...value] : value ?? null;
  });
  const curated = record.curated === true;
  return {
    ...out,
    curated,
    curation_version: curated ? record.curation_version || 0 : 0,
    curated_by: curated ? record.curated_by : null,
    curated_fields: curated ? [...(record.curated_fields || [])].sort() : [],
  };
}

function serverRecord(type, pipeline, ov) {
  if (!ov) return { ...pipeline };
  const record = { ...pipeline };
  Object.entries(MODEL_SECTIONS[type]).forEach(([section, { overlay }]) => {
    if (section in ov.payload) overlay(record, ov.payload[section], ov);
  });
  return {
    ...record, curated: true, curated_by: ov.by, curated_at: ov.at, curation_version: ov.version,
    curated_fields: Object.keys(ov.payload), recheck_allowed: false,
  };
}

function randomPayload(type, rand, version) {
  const sections = Object.entries(MODEL_SECTIONS[type]);
  const payload = {};
  sections.forEach(([section, { sample }]) => {
    if (rand() < 0.45) payload[section] = sample(rand, version);
  });
  if (!Object.keys(payload).length) payload[sections[0][0]] = sections[0][1].sample(rand, version);
  return payload;
}

// The papers a section's value lists with an evidence type.
const classifiedPapers = (value) => (Array.isArray(value) ? value : value?.precedents || []).filter((item) => item?.evidence_type);

// The evidence types named in a preview entry ("preclinical" doesn't name "clinical").
const typesNamed = (text) => Object.values(EVIDENCE_TYPE_NAMES).filter((name) => new RegExp(`\\b${name}\\b`).test(text));

// Every string a preview must show for a section set to `value`; evidence types
// are checked in their own paper's entry (classifiedPapers).
function previewStrings(value) {
  if (typeof value === "string") return [value];
  if (Array.isArray(value)) return value.flatMap(previewStrings);
  if (value && typeof value === "object") {
    return Object.entries(value).filter(([key]) => key !== "evidence_type").flatMap(([, item]) => previewStrings(item));
  }
  return [];
}

// A subject family: the subjects one row can be, how the page shows the row,
// and how answers reach it.
const PIPELINE_GENE = geneAnnotation({
  cancer_association_rationale: "Pipeline.", citations: ["111"],
  evidence_cards: [card("111", 0)], supporting_quotes: [{ pmid: "111", quote: "Pipeline quote." }],
});

function geneDomain(reused) {
  const extra = reused ? REUSED : {};
  const pipelines = {
    LUAD: { ...PIPELINE_GENE, ...extra },
    NSCLC: { ...PIPELINE_GENE, cancer_association_rationale: "Pipeline NSCLC.", citations: ["112"], cancer_associated: false, ...extra },
  };
  const runOf = (record, key) => ({
    run_id: "run-1", annotation_tumor_types: { ALK: key }, annotations: [record], fusion_evidence: [],
  });
  return {
    name: reused ? "reused verdict" : "ordinary gene",
    type: "gene",
    keys: ["LUAD", "NSCLC"],
    pipeline: (key) => pipelines[key],
    shownRecord: (app) => app.state.currentResult.annotations[0],
    shownKey: (app) => app.state.currentResult.annotation_tumor_types.ALK,
    subjectKey: (subject) => subject.tumorType,
    pageSubject: (app) => app.geneCurationSubject(app.state.currentResult.annotations[0]),
    keyOfUrl: (url) => {
      if (!url.startsWith("/v1/curation/gene/ALK")) return null;
      return new URLSearchParams(url.split("?")[1] || "").get("tumor_type");
    },
    show: (app, key) => show(app, [{ ...pipelines[key] }], { annotation_tumor_types: { ALK: key } }),
    runOf,
    // An enrichment is asked under the row's tumor type, and answered for it.
    requestKey: (app) => app.state.currentResult.annotation_tumor_types.ALK,
    rerun: (app, record, key, polled) => {
      const result = app.state.currentResult;
      app.state.currentResult = { ...result, annotations: app.mergeAnnotations(result.annotations, [record], polled, { ALK: key }) };
    },
    // The gene's tumor context changes; the job's next answer shows it.
    transition: (server) => { server.key = server.key === "LUAD" ? "NSCLC" : "LUAD"; return "poll"; },
  };
}

const FUSION_DOMAIN = (() => {
  const pipelines = Object.fromEntries([ACCESSIONS, "EML4::ALK"].map((key, index) => [key, fusionItem({
    fusion: key, interpretation: `Pipeline ${key}.`, pmids: [String(111 + index)], curated: false,
    evidence_cards: [card(String(111 + index), 0)],
  })]));
  const runOf = (record) => ({
    run_id: "run-1", annotation_tumor_types: {}, annotations: [], fusion_evidence: [record],
  });
  return {
    name: "fusion",
    type: "fusion",
    keys: [ACCESSIONS, "EML4::ALK"],
    pipeline: (key) => pipelines[key],
    shownRecord: (app) => app.state.currentResult.fusion_evidence[0],
    shownKey: (app) => app.state.currentResult.fusion_evidence[0].fusion,
    subjectKey: (subject) => subject.key,
    pageSubject: (app) => app.fusionCurationSubject(app.state.currentResult.fusion_evidence[0]),
    keyOfUrl: (url) => {
      const match = /^\/v1\/curation\/fusion\/([^?]+)/.exec(url);
      return match ? decodeURIComponent(match[1]) : null;
    },
    show: (app, key) => {
      app.state.currentResult = { ...runOf({ ...pipelines[key] }), genes_annotated: 0, fusions_processed: 1 };
    },
    runOf,
    // A re-run is asked with the submitted input; the server answers for
    // whatever that input resolves to by then.
    requestKey: (app, server) => server.key,
    rerun: (app, record) => {
      const result = app.state.currentResult;
      app.state.currentResult = { ...result, fusion_evidence: app.mergeFusionEvidence(result.fusion_evidence, [record]) };
    },
    // The accessions resolve to EML4::ALK (once); a re-run shows it.
    transition: (server) => { server.key = "EML4::ALK"; return "rerun"; },
  };
})();

async function runInterleaving(seed, domain, counts, steps = 30) {
  const rand = seeded(seed);
  const pick = (list) => list[Math.floor(rand() * list.length)];
  const server = {
    key: domain.keys[0],
    subjects: new Map(domain.keys.map((key) => [key, { ov: null, max: 0, versions: new Map(), payloads: new Map(), reverts: [] }])),
  };
  const S = (key) => server.subjects.get(key);
  const recordOf = (key) => serverRecord(domain.type, domain.pipeline(key), S(key).ov);
  const overrideAnswer = (ov) => ({
    version: ov.version, override: { curator_email: ov.by, updated_at: ov.at, payload: ov.payload },
  });
  const serverSave = (key, by, payload = randomPayload(domain.type, rand, S(key).max + 1)) => {
    const subject = S(key);
    const version = ++subject.max;
    subject.ov = { version, by, at: `2026-12-${String((version % 28) + 1).padStart(2, "0")}T00:00:00Z`, payload };
    subject.versions.set(version, recordOf(key));
    subject.payloads.set(version, payload);
    return subject.ov;
  };
  const serverRevert = (key) => {
    S(key).reverts.push(S(key).ov.version);
    S(key).ov = null;
  };
  let runAnswer = null;
  let afterCurationGet = null;
  const app = loadCurationApp({
    routes: async (method, url, body) => {
      const key = domain.keyOfUrl(url);
      if (key !== null) {
        const subject = S(key);
        if (!subject) return undefined;
        const expected = Number(new URLSearchParams(url.split("?")[1] || "").get("expected_version") ?? body?.expected_version);
        if (method === "GET") {
          const answer = subject.ov ? overrideAnswer(subject.ov) : { version: 0, override: null };
          const hook = afterCurationGet;
          afterCurationGet = null;
          if (hook) await hook(); // a save lands between this GET and the PUT
          return [200, answer];
        }
        if ((subject.ov?.version || 0) !== expected) return [409, { detail: { current_version: subject.ov?.version || 0 } }];
        if (method === "PUT") return [200, overrideAnswer(serverSave(key, "a@x", body.payload))];
        if (method === "DELETE") {
          serverRevert(key);
          return [200, { version: 0, override: null }];
        }
      }
      if (method === "GET" && url === "/v1/annotate/run-1") return runAnswer ? runAnswer() : [500, { detail: "down" }];
      return undefined;
    },
  });
  domain.show(app, server.key);
  const shown = () => domain.shownRecord(app);
  const shownVersion = () => (shown().curated === true ? shown().curation_version || 0 : 0);
  const log = [];
  let peak = 0;
  let peakKey = server.key;
  // Invariants (1) and (2), wherever the page may have changed what it shows.
  const check = (where) => {
    const key = domain.shownKey(app);
    const now = shownVersion();
    if (key !== peakKey) {
      peakKey = key;
      peak = now;
    }
    if (now < peak) {
      assert.ok(shown().curated !== true && S(key).reverts.some((from) => from >= peak),
        `(1) ${where}: the version of ${key} on screen went down from v${peak} to v${now} without a revert of it`);
    }
    const expected = now ? S(key).versions.get(now) : domain.pipeline(key);
    assert.ok(expected, `(2) ${where}: ${key} never had v${now}`);
    assert.deepStrictEqual(ownable(app, domain.type, shown()), ownable(app, domain.type, expected),
      `(2) ${where}: what is on screen isn't ${key}'s v${now}`);
    peak = now;
  };
  // A refresh's answer. The server computes it after the request arrives (so
  // after the page noted the version on screen), but other things happen while
  // it is in flight; each is checked as it lands. It then answers with the
  // state as it was on arrival (a delayed answer), the state now, or a failure.
  const someRunAnswer = () => async () => {
    const arrivalKey = server.key;
    const arrival = recordOf(arrivalKey);
    const meanwhile = Math.floor(rand() * 4);
    for (let i = 0; i < meanwhile; i += 1) {
      const name = pick(["remoteSave", "remoteRevert", "deliver", "requestEnrichment", "remoteSaveSeenByEnrichment", "transition"]);
      log.push(`    meanwhile: ${name}`);
      // A failure here would reach the page as a failed fetch, which it handles;
      // it is kept and rethrown once the step returns.
      try {
        await ops[name]();
        log.push(`      (shown ${domain.shownKey(app)} v${shownVersion()})`);
        check(`after the in-flight ${name}`);
      } catch (error) {
        nestedFailure = nestedFailure || error;
      }
    }
    const r = rand();
    if (r < 0.4) return [200, domain.runOf(recordOf(server.key), server.key)];
    if (r < 0.8) return [200, domain.runOf(arrival, arrivalKey)];
    return [500, { detail: "down" }];
  };
  const pending = [];
  let session = null;
  let nestedFailure = null;
  const remoteKey = () => (rand() < 0.7 ? domain.shownKey(app) : pick(domain.keys));
  const deliverNow = (answer) => {
    log.push(`  (delivers ${answer.kind} ${answer.key} v${answer.record.curated ? answer.record.curation_version : 0})`);
    if (answer.kind === "rerun") domain.rerun(app, answer.record, answer.key, answer.polled);
    else app.state.currentResult = app.reconcileAnnotationResult(app.state.currentResult, domain.runOf(answer.record, answer.key));
  };
  const rerunAnswer = () => {
    const key = domain.requestKey(app, server);
    return { kind: "rerun", key, record: recordOf(key), polled: app.shownCuratedVersion(domain.pageSubject(app), shown()) };
  };
  const callText = (payload) => (typeof payload?.cancer_associated === "boolean"
    ? (payload.cancer_associated ? "Yes" : "No") : "the pipeline's call");
  const ops = {
    async remoteSave() { serverSave(remoteKey(), "b@x"); },
    async remoteRevert() {
      const key = remoteKey();
      if (S(key).ov) serverRevert(key);
    },
    async localSave() {
      const key = domain.shownKey(app);
      if (shownVersion() !== (S(key).ov?.version || 0)) return; // the PUT's expected_version
      const ov = serverSave(key, "a@x");
      runAnswer = someRunAnswer();
      await app.showSavedCuration(domain.pageSubject(app), overrideAnswer(ov));
    },
    async localRevert() {
      const key = domain.shownKey(app);
      if (!S(key).ov || shownVersion() !== S(key).ov.version) return;
      const version = S(key).ov.version;
      serverRevert(key);
      runAnswer = someRunAnswer();
      await app.showRevertedCuration(domain.pageSubject(app), version);
    },
    async requestEnrichment() { pending.push(rerunAnswer()); },
    async requestJobPoll() { pending.push({ kind: "poll", key: server.key, record: recordOf(server.key) }); },
    // Another browser saves, and a re-run or enrichment answer shows that version here.
    async remoteSaveSeenByEnrichment() {
      serverSave(domain.requestKey(app, server), "b@x");
      deliverNow(rerunAnswer());
    },
    async deliver() {
      if (!pending.length) return;
      deliverNow(pending.splice(Math.floor(rand() * pending.length), 1)[0]);
    },
    // The row's subject changes on the server; the next answer shows it.
    async transition() {
      const before = server.key;
      const kind = domain.transition(server);
      if (server.key === before) return;
      counts.transitions += 1;
      deliverNow(kind === "poll" ? { kind, key: server.key, record: recordOf(server.key) } : rerunAnswer());
    },
    async refresh() {
      runAnswer = someRunAnswer();
      await app.retryCurationRefresh(domain.pageSubject(app), { disabled: false });
    },
    async conflictReload() {
      if (!session) {
        app.openCurationDialog(domain.pageSubject(app));
        session = app.curationState.sessions.get(app.curationSubjectId(domain.pageSubject(app)));
        if (!session) return;
      }
      runAnswer = someRunAnswer();
      const before = session.baseVersion;
      await app.reloadAfterCurationConflict(session);
      if (session.baseVersion !== before) {
        counts.reloads += 1;
        assert.strictEqual(app.curationSubjectId(session.subject), app.curationSubjectId(domain.pageSubject(app)),
          "(3) a reload moved the expected version while another subject is on screen");
        assert.strictEqual(session.baseVersion, shownVersion(),
          `(3) the expected version moved to v${session.baseVersion}, but v${shownVersion()} is on screen`);
      }
    },
    // The curator confirms the conflict preview, if one is open.
    async previewConfirm() {
      const preview = session?.message?.preview;
      const node = byData(app.root("curation-status"), "curation", "conflict-preview")[0];
      if (!preview || !node) return;
      const version = preview.version;
      const payload = S(domain.subjectKey(session.subject)).payloads.get(version);
      const entries = node.querySelectorAll("dd").map((dd) => [dd.dataset.section, dd.textContent]);
      const textOf = (section) => entries.filter(([name]) => name === section).map(([, text]) => text).join("\n");
      Object.keys(MODEL_SECTIONS[domain.type]).forEach((section) => {
        const text = textOf(section);
        assert.ok(text, `(3) the preview of v${version} doesn't show ${section}`);
        const value = payload[section];
        if (value === undefined) {
          assert.match(text, /Not curator-set|No curator-set call/, `(3) the preview shows ${section}, unset in v${version}, as set`);
        } else if (typeof value === "boolean") {
          assert.ok(text.includes(value ? "Yes" : "No"), `(3) the preview shows v${version}'s ${section} as ${text}`);
        } else {
          previewStrings(value).forEach((item) => {
            assert.ok(text.includes(item), `(3) the preview of v${version} leaves out ${section}'s "${item}"`);
          });
          classifiedPapers(value).forEach(({ pmid, evidence_type: type }) => {
            const own = entries.filter(([name, line]) => name === section && line.includes(`PMID ${pmid}`)).map(([, line]) => line);
            assert.strictEqual(own.length, 1, `(3) the preview of v${version} has one ${section} entry for PMID ${pmid}`);
            assert.deepStrictEqual(typesNamed(own[0]), [EVIDENCE_TYPE_NAMES[type]],
              `(3) the preview of v${version} shows PMID ${pmid}, classified ${type}, as: ${own[0]}`);
            counts.classified += 1;
          });
        }
      });
      const accept = byData(app.root("curation-status"), "curation", "accept-conflict")[0];
      assert.ok(accept, "a preview showing every section can be confirmed");
      accept.click();
      counts.previews += 1;
      assert.strictEqual(session.baseVersion, version);
    },
    // A call-editor save; another curator may save before its preflight GET
    // or between that GET and the PUT.
    async callSave() {
      if (domain.type !== "gene") return;
      const subject = domain.pageSubject(app);
      const key = domain.shownKey(app);
      app.openCurationCallEditor(subject);
      const edit = app.curationState.callDrafts.get(app.curationSubjectId(subject));
      if (!edit) return;
      edit.call = pick([true, false, null]);
      if (rand() < 0.3) serverSave(key, "b@x");
      if (rand() < 0.3) afterCurationGet = async () => { serverSave(key, "b@x"); };
      runAnswer = someRunAnswer();
      const before = edit.baseVersion;
      oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
      await waitFor(() => !app.curationState.busy, "the call save");
      await flush(2);
      afterCurationGet = null;
      if (edit.baseVersion !== before) {
        counts.callConflicts += 1;
        const error = oneByData(app.root("curation-aux-body"), "curation", "call-error").textContent;
        const expected = `now v${edit.baseVersion}, call: ${callText(S(key).payloads.get(edit.baseVersion))}`;
        assert.ok(error.includes(expected), `(3) the expected version moved to v${edit.baseVersion}, but the error says: ${error}`);
      }
    },
  };
  const names = Object.keys(ops);
  for (let step = 0; step < steps; step += 1) {
    const name = pick(names);
    log.push(`${step}: ${name} (server ${server.key}, shown ${domain.shownKey(app)} v${shownVersion()})`);
    try {
      await ops[name]();
      if (nestedFailure) throw nestedFailure;
      check(`after ${name}`);
    } catch (error) {
      throw new Error(`seed ${seed}, ${domain.name}:\n${log.join("\n")}\n${error.message}`);
    }
  }
}

// The model's sections are the page's: a section added to the list without a
// server model here fails.
test("the_model_covers_every_curator_ownable_section", () => {
  const app = loadCurationApp();
  const { fields } = app.curationSectionTables();
  ["gene", "fusion"].forEach((type) => {
    assert.deepStrictEqual(Object.keys(MODEL_SECTIONS[type]).sort(), Object.keys(fields[type]).sort(), type);
  });
});

async function interleavings(domain, first, last) {
  const counts = { transitions: 0, reloads: 0, previews: 0, callConflicts: 0, classified: 0 };
  for (let seed = first; seed <= last; seed += 1) await runInterleaving(seed, domain, counts);
  // Every writer and transition the model claims to cover happened.
  assert.ok(counts.transitions && counts.reloads && counts.previews && counts.classified, JSON.stringify(counts));
  if (domain.type === "gene") assert.ok(counts.callConflicts, JSON.stringify(counts));
  return counts;
}

test("interleavings_keep_the_three_invariants_for_an_ordinary_gene", async () => {
  await interleavings(geneDomain(false), 1, 150);
});

test("interleavings_keep_the_three_invariants_for_a_reused_verdict", async () => {
  await interleavings(geneDomain(true), 1001, 1150);
});

test("interleavings_keep_the_three_invariants_for_a_fusion_whose_accessions_resolve", async () => {
  await interleavings(FUSION_DOMAIN, 2001, 2150);
});

runTests("curator edit protection", tests);
