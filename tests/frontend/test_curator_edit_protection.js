// A curator's version of a gene (ordinary or OncoTagger) is never replaced on
// screen by an automatic answer that is behind it, whichever path brings it (an
// enrichment response, a job or fusion-evidence poll, a refresh); retries are
// offered only where the server allows them; and a curation outage reads as
// "can't check right now", never as curated. Every case is its own test, so one
// failure can't hide another; cases about the new recheck_allowed field are kept
// apart from behaviour cases. Run via tests/test_frontend_curator_edit_protection.py.
"use strict";

const assert = require("assert");
const { loadCurationApp, runTests } = require("./curation_harness");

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

runTests("curator edit protection", tests);
