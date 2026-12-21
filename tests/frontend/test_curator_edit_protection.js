// A curator's version of an ordinary (non-OncoTagger) gene is never replaced on
// screen by an automated response that is behind it, and re-check is offered
// only where the server allows it. Run via tests/test_frontend_curator_edit_protection.py.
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
    ...overrides,
  };
}

// ALK as curated in another browser (v3): this page never saved it, it only
// received it (a run reload or a newer poll), so it has no local version for it.
const CURATED_ELSEWHERE = geneAnnotation({
  cancer_association_rationale: "Curator v3.",
  citations: ["333"],
  curated: true,
  curated_by: "other@mskcc.org",
  curated_at: "2026-12-01T00:00:00Z",
  curation_version: 3,
  curated_fields: ["cancer_association_rationale", "citations"],
  recheck_allowed: false,
});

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

// Problem 1: a late response (section expansion) answered before another
// browser's newer save must not replace that newer version.
function test_late_older_curated_response_keeps_newer_version_saved_elsewhere() {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  assert.strictEqual(app.curationState.localVersions.size, 0, "saved in another browser");

  const late = geneAnnotation({
    cancer_association_rationale: "Curator v2.", citations: ["222"], curated: true,
    curated_by: "cur@mskcc.org", curation_version: 2, curated_fields: ["cancer_association_rationale", "citations"],
    gene_class: "Kinase",
  });
  const merged = alkIn(app.mergeAnnotations(app.state.currentResult.annotations, [late], polledNow(app, "ALK")));

  assert.strictEqual(merged.curation_version, 3);
  assert.strictEqual(merged.cancer_association_rationale, "Curator v3.");
  assert.deepStrictEqual([...merged.citations], ["333"]);
  assert.strictEqual(merged.curated_by, "other@mskcc.org");
  assert.strictEqual(merged.gene_class, "Kinase", "what was asked for is still added");

  // A newer version from the server still wins.
  const newer = alkIn(app.mergeAnnotations([CURATED_ELSEWHERE], [{ ...late, curation_version: 4, cancer_association_rationale: "Curator v4." }]));
  assert.strictEqual(newer.curation_version, 4);
  assert.strictEqual(newer.cancer_association_rationale, "Curator v4.");
}

// Problem 1, uncurated form: a response computed before the gene was curated
// at all, asked for while the page showed no curator's version.
function test_late_pipeline_response_does_not_replace_a_curators_version() {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const before = geneAnnotation({ gene_summary: "Generated summary.", cancer_association_rationale: "Generated rationale." });

  const merged = alkIn(app.mergeAnnotations(app.state.currentResult.annotations, [before], null));

  assert.strictEqual(merged.curated, true);
  assert.strictEqual(merged.curation_version, 3);
  assert.strictEqual(merged.cancer_association_rationale, "Curator v3.", "generated text is not shown as the curator's");
  assert.deepStrictEqual([...merged.citations], ["333"]);
  assert.strictEqual(merged.gene_summary, "Generated summary.", "a field the curator doesn't own is added");
}

// An older curator's version in a job poll (reconcileAnnotationResult) is kept out too.
function test_job_poll_with_older_curated_version_keeps_the_newer_one() {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const previous = app.state.currentResult;
  const poll = { ...previous, annotations: [geneAnnotation({ curated: true, curation_version: 2, cancer_association_rationale: "Curator v2." })] };

  const reconciled = alkIn(app.reconcileAnnotationResult(previous, poll).annotations);

  assert.strictEqual(reconciled.curation_version, 3);
  assert.strictEqual(reconciled.cancer_association_rationale, "Curator v3.");
}

// Explicit actions still work: a revert the server confirms (the same version was
// on screen when the poll was sent) shows the pipeline version.
function test_confirmed_revert_still_shows_the_pipeline_version() {
  const app = loadCurationApp();
  show(app, [CURATED_ELSEWHERE]);
  const reverted = geneAnnotation({ cancer_association_rationale: "Pipeline rationale.", curated: false, curation_version: null });

  const merged = alkIn(app.mergeAnnotations(app.state.currentResult.annotations, [reverted], polledNow(app, "ALK")));

  assert.strictEqual(merged.curated, false);
  assert.strictEqual(merged.cancer_association_rationale, "Pipeline rationale.");
  assert.deepStrictEqual([...merged.citations], ["111"]);
}

// Problem 2: a partial response that isn't marked curated, with empty or no
// citations, must not clear the curator's citations.
function test_partial_uncurated_response_never_clears_curated_citations() {
  const app = loadCurationApp();
  for (const citations of [[], null, undefined]) {
    show(app, [CURATED_ELSEWHERE]);
    const partial = geneAnnotation({
      citations, insufficient_evidence: true, gene_class: "Kinase",
      quality_flags: [{ code: "curation_unavailable", label: "Curator edits unavailable", severity: "critical" }],
    });
    if (citations === undefined) delete partial.citations;

    const merged = alkIn(app.mergeAnnotations(app.state.currentResult.annotations, [partial], polledNow(app, "ALK")));

    assert.deepStrictEqual([...merged.citations], ["333"], `citations ${JSON.stringify(citations)}`);
    assert.strictEqual(merged.curated, true);
    assert.strictEqual(merged.insufficient_evidence, false);
    assert.strictEqual(merged.recheck_allowed, false);
    assert.strictEqual(merged.gene_class, "Kinase");
  }
}

const walk = (root) => [root, ...root.children.flatMap(walk)];
const recheckButton = (app) => walk(app.root("results-window"))
  .find((node) => String(node.className || "").split(" ").includes("recheck-no-result-genes"));

function renderNoResult(app, annotations) {
  show(app, annotations);
  app.state.canModifyRun = true;
  app.state.resultsViewMode = "noresult";
  app.renderAnnotationResult(app.state.currentResult);
}

// Problem 3: a curated gene whose curator cleared its citations is a no-result
// as served, but the server says it is not re-checkable: no offer.
function test_curated_gene_without_citations_is_not_offered_a_recheck() {
  const app = loadCurationApp();
  const cleared = geneAnnotation({
    citations: [], insufficient_evidence: true, curated: true, curated_by: "cur@mskcc.org",
    curated_at: "2026-12-01T00:00:00Z", curation_version: 2, curated_fields: ["citations"], recheck_allowed: false,
  });
  renderNoResult(app, [cleared]);
  assert.strictEqual(app.state.resultsViewMode, "noresult");
  assert.strictEqual(recheckButton(app), undefined);
  assert.ok(app.root("results-window").allText.includes("Curated by cur@mskcc.org"), "shown as curated");
  assert.deepStrictEqual(app.recheckNoResultAnnotations([cleared]), []);

  // Same as saved here (the page's own copy of a save's result).
  const { recheck_allowed: _omitted, ...legacy } = cleared;
  assert.deepStrictEqual(app.recheckNoResultAnnotations([legacy]), [], "a curator's version, whoever sent it");

  // The server's word decides, not the citations: a gene it can't vouch for isn't offered either.
  const unknown = geneAnnotation({ citations: [], insufficient_evidence: true, recheck_allowed: false });
  assert.deepStrictEqual(app.recheckNoResultAnnotations([unknown]), []);

  // An uncurated no-result gene still is.
  const plain = geneAnnotation({ gene: "BRAF", citations: [], insufficient_evidence: true });
  renderNoResult(app, [cleared, plain]);
  assert.ok(recheckButton(app), "offered for BRAF");
  assert.deepStrictEqual(app.recheckNoResultAnnotations([cleared, plain]).map((a) => a.gene), ["BRAF"]);
}

// A save made here (its fallback record) is not re-checkable either.
function test_saved_curated_record_is_not_recheckable() {
  const app = loadCurationApp();
  const record = geneAnnotation({ citations: ["111"] });
  const saved = app.curatedRecordFromOverride(
    { type: "gene", key: "ALK", tumorType: "LUAD", label: "ALK" }, record,
    { version: 1, override: { curator_email: "cur@mskcc.org", updated_at: "2026-12-01T00:00:00Z", payload: { citations: [] } } },
  );
  assert.strictEqual(saved.insufficient_evidence, true);
  assert.strictEqual(saved.recheck_allowed, false);
  assert.deepStrictEqual(app.recheckNoResultAnnotations([saved]), []);
}

runTests("curator edit protection", [
  test_late_older_curated_response_keeps_newer_version_saved_elsewhere,
  test_late_pipeline_response_does_not_replace_a_curators_version,
  test_job_poll_with_older_curated_version_keeps_the_newer_one,
  test_confirmed_revert_still_shows_the_pipeline_version,
  test_partial_uncurated_response_never_clears_curated_citations,
  test_curated_gene_without_citations_is_not_offered_a_recheck,
  test_saved_curated_record_is_not_recheckable,
]);
