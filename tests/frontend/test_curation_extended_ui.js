// Curator-set cancer-associated call and fusion-partner precedent editing
// (src/static/curation.js + app.js hooks) under the fake DOM in
// curation_harness.js. Run via tests/test_frontend_curation_extended_ui.py.
"use strict";

const assert = require("assert");
const { loadCurationApp, FakeElement, byData, oneByData, waitFor, runTests } = require("./curation_harness");

const OVERRIDE_META = { curator_email: "cur@x", updated_at: "2026-10-12T00:00:00Z" };

function geneAnnotation(overrides = {}) {
  return {
    gene: "ALK",
    fusions: ["EML4::ALK"],
    cancer_associated: true,
    cancer_association_rationale: "Pipeline rationale.",
    citations: ["111"],
    evidence_cards: [
      { pmid: "111", title: "Paper one", journal: "J1", abstract: "Alpha sentence.", selected_reason: "r1", quote: "Alpha sentence.", evidence_type: "clinical" },
    ],
    supporting_quotes: [],
    clinical_actionability: null,
    quality_flags: [],
    curated: false, // the server always says (GeneAnnotation.curated)
    ...overrides,
  };
}

function render(app, annotationOverrides = {}) {
  const result = {
    run_id: "run-1", genes_annotated: 1, fusions_processed: 1, annotation_tumor_types: { ALK: "LUAD" },
    annotations: [geneAnnotation(annotationOverrides)], fusion_evidence: [],
  };
  app.state.currentResult = result;
  app.renderAnnotationResult(result);
  return app.root("results-window");
}

const body = (app) => app.root("curation-body");
// A partner editor opens after loading the stored override.
const editorOpen = (app) => waitFor(() => !app.root("curation-modal").classList.contains("hidden"), "editor open");
const footerButton = (app, action) => oneByData(app.root("curation-footer"), "curation", action);

// Answers the curation GET, the re-evaluation job (one poll), and the PUT.
function routes({ draft, current = { version: 0, override: null }, onPut, extra }) {
  return async (method, url, reqBody) => {
    if (method === "GET" && /^\/v1\/curation\/[a-z_]+\/[^/?]+(\?|$)/.test(url)) return [200, current];
    if (method === "POST" && url === "/v1/curation/reevaluate/jobs") {
      return [200, { job_id: "job-1", status_url: "/v1/curation/reevaluate/jobs/job-1" }];
    }
    if (method === "GET" && url === "/v1/curation/reevaluate/jobs/job-1") {
      return [200, { status: "succeeded", error: null, invalid_pmids: null, draft }];
    }
    if (method === "PUT") {
      onPut({ url, body: reqBody });
      return [200, { version: (current.version || 0) + 1, override: { ...OVERRIDE_META, payload: reqBody.payload } }];
    }
    return extra ? extra(method, url, reqBody) : undefined;
  };
}

async function toGeneReview(app) {
  oneByData(app.root("results-window"), "curation", "edit-evidence").click();
  footerButton(app, "submit").click();
  await waitFor(() => app.curationState.sessions.get("gene|ALK|luad")?.draft, "draft");
  footerButton(app, "review").click();
}

const GENE_DRAFT = {
  gene: "ALK",
  cancer_associated: false,
  cancer_association_rationale: "Suggested rationale.",
  evidence_cards: [{ pmid: "111", title: "Paper one", abstract: "Alpha sentence.", selected_reason: "s", quote: "Alpha sentence.", evidence_type: "clinical" }],
  supporting_quotes: [],
  clinical_actionability: null,
};

// ---------------------------------------------------------------------------

async function test_suggested_call_offered_applied_flipped_and_sent_in_put() {
  let put;
  const app = loadCurationApp({ routes: routes({ draft: GENE_DRAFT, onPut: (p) => { put = p; } }) });
  render(app);
  await toGeneReview(app);

  let select = oneByData(body(app), "curation", "cancer-associated");
  assert.strictEqual(select.value, "", "starts at the current (pipeline) call");
  assert.match(oneByData(body(app), "curation", "suggested-call").textContent, /suggested: No/);
  oneByData(body(app), "curation", "use-suggested-call").click();
  select = oneByData(body(app), "curation", "cancer-associated");
  assert.strictEqual(select.value, "false", "one click applies the suggestion");
  assert.strictEqual(byData(body(app), "curation", "use-suggested-call").length, 0);
  select.value = "true";
  select.fire("change");
  footerButton(app, "save").click();
  await waitFor(() => put, "PUT");
  assert.strictEqual(put.body.payload.cancer_associated, true);
  assert.strictEqual(put.body.payload.cancer_association_rationale, "Suggested rationale.");

  // The run reload 404s here, so the saved override is applied locally.
  await waitFor(() => app.state.currentResult.annotations[0].curated, "rerender");
  const annotation = app.state.currentResult.annotations[0];
  assert.strictEqual(annotation.cancer_associated, true);
  assert.strictEqual(annotation.insufficient_evidence, false);
  assert.ok(annotation.curated_fields.includes("cancer_associated"));
  const tag = oneByData(app.root("results-window"), "curation", "curator-set");
  assert.strictEqual(tag.textContent, "Curator-set");
}

async function test_untouched_call_in_evidence_edit_is_not_written() {
  let put;
  const current = { version: 2, override: { ...OVERRIDE_META, payload: { cancer_associated: false } } };
  const app = loadCurationApp({ routes: routes({ draft: { ...GENE_DRAFT, cancer_associated: true }, current, onPut: (p) => { put = p; } }) });
  render(app, { cancer_associated: false, curated: true, curation_version: 2, curated_fields: ["cancer_associated"] });
  await toGeneReview(app);
  assert.strictEqual(oneByData(body(app), "curation", "cancer-associated").value, "false", "shows the current curated call");
  footerButton(app, "save").click();
  await waitFor(() => put, "PUT");
  assert.strictEqual(put.body.payload.cancer_associated, false, "kept verbatim, not replaced by the suggestion");

  // With no curated call, an untouched select adds none.
  let put2;
  const app2 = loadCurationApp({ routes: routes({ draft: GENE_DRAFT, onPut: (p) => { put2 = p; } }) });
  render(app2);
  await toGeneReview(app2);
  oneByData(app2.root("curation-footer"), "curation", "save").click();
  await waitFor(() => put2, "PUT");
  assert.ok(!("cancer_associated" in put2.body.payload));
}

async function test_keep_pipeline_call_drops_previous_curated_call() {
  let put;
  const current = { version: 3, override: { ...OVERRIDE_META, payload: { cancer_associated: false, citations: ["111"] } } };
  const app = loadCurationApp({
    routes: routes({ draft: { ...GENE_DRAFT, cancer_associated: null }, current, onPut: (p) => { put = p; } }),
  });
  render(app, { cancer_associated: false, curated: true, curation_version: 3, curated_fields: ["cancer_associated", "citations"] });
  await toGeneReview(app);

  const select = oneByData(body(app), "curation", "cancer-associated");
  assert.strictEqual(select.value, "false", "no model suggestion: prefilled with the current curated call");
  assert.strictEqual(byData(body(app), "curation", "suggested-call").length, 0);
  select.value = "";
  select.fire("change");
  footerButton(app, "save").click();
  await waitFor(() => put, "PUT");
  assert.strictEqual(put.body.expected_version, 3);
  assert.ok(!("cancer_associated" in put.body.payload), "keeping the pipeline call removes the curated one");
}

async function test_precedent_only_edit_keeps_curated_call() {
  let put;
  const current = { version: 1, override: { ...OVERRIDE_META, payload: { cancer_associated: false } } };
  const app = loadCurationApp({
    routes: routes({ draft: GENE_DRAFT, current, onPut: (p) => { put = p; } }),
  });
  render(app, { cancer_associated: false, curated: true, curation_version: 1, curated_fields: ["cancer_associated"] });
  app.openCurationDialog(app.geneCurationSubject(app.state.currentResult.annotations[0]), { focus: "precedent" });
  footerButton(app, "submit").click(); // empty precedent list: straight to review
  assert.strictEqual(byData(body(app), "curation", "cancer-associated").length, 0, "the call belongs to the evidence edit");
  footerButton(app, "save").click();
  await waitFor(() => put, "PUT");
  assert.strictEqual(put.body.payload.cancer_associated, false, "carried over verbatim");
}

async function test_curator_set_tag_replaces_flag_badge() {
  const app = loadCurationApp({ auth: { can_curate: false } });
  const flag = {
    code: "curator_set_cancer_association", label: "Curator-set cancer association", severity: "info",
    detail: "A curator set the cancer-associated call to No; the pipeline's call was Yes.",
  };
  const win = render(app, { cancer_associated: false, curated: true, curated_by: "cur@x", curated_fields: ["cancer_associated"], quality_flags: [flag] });
  const tag = oneByData(win, "curation", "curator-set");
  assert.strictEqual(tag.title, flag.detail);
  assert.ok(tag.closest(".status-line"), "tag sits on the status line");
  assert.ok(!win.allText.includes("Curator-set cancer association"), "no separate flag badge");
  assert.ok(win.allText.includes("Cancer associated: No"));

  const plain = render(app, { cancer_associated: true });
  assert.strictEqual(byData(plain, "curation", "curator-set").length, 0, "pipeline calls carry no tag");
}

// ---------------------------------------------------------------------------
// Call-only edits
// ---------------------------------------------------------------------------

const CURATED_SECTIONS = {
  cancer_association_rationale: "Curated rationale.",
  citations: ["111", "222"],
  evidence_cards: [{ pmid: "111", title: "Paper one", selected_reason: "Curated reason", quote: "Alpha sentence.", evidence_type: "clinical" }],
  supporting_quotes: [{ pmid: "111", quote: "Alpha sentence." }],
  therapeutic_precedent: { summary: "Curated precedent.", precedents: [{ pmid: "789", quote: "Q.", therapies: ["crizotinib"], evidence_type: "clinical", title: "P" }] },
};

function callRoutes({ current, onWrite, annotate }) {
  return async (method, url, reqBody) => {
    if (method === "GET" && url.startsWith("/v1/curation/gene/ALK")) return [200, current()];
    if (method === "PUT" || method === "DELETE") {
      const result = onWrite(method, url, reqBody);
      if (result) return result;
      return method === "PUT"
        ? [200, { version: current().version + 1, override: { ...OVERRIDE_META, payload: reqBody.payload } }]
        : [200, { reverted_version: current().version }];
    }
    if (method === "GET" && url.startsWith("/v1/annotate/") && annotate) return [200, annotate()];
    return undefined;
  };
}

async function test_call_only_edit_keeps_other_sections_byte_identical() {
  const writes = [];
  const current = { version: 4, override: { ...OVERRIDE_META, payload: JSON.parse(JSON.stringify(CURATED_SECTIONS)) } };
  const app = loadCurationApp({
    routes: callRoutes({ current: () => current, onWrite: (method, url, reqBody) => { writes.push({ method, url, body: reqBody }); } }),
  });
  const win = render(app, {
    curated: true, curation_version: 4, cancer_association_rationale: "Curated rationale.",
    curated_fields: Object.keys(CURATED_SECTIONS),
  });
  const editCall = oneByData(win, "curation", "edit-call");
  assert.ok(editCall.closest(".status-line"), "the call has its own control on the status line");
  editCall.click();
  const aux = app.root("curation-aux-body");
  assert.match(oneByData(aux, "curation", "call-current").textContent, /Yes \(pipeline\)/);
  const select = oneByData(aux, "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  const note = oneByData(aux, "curation", "call-note");
  note.value = "Germline only";
  note.fire("input");
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => writes.length, "PUT");

  assert.strictEqual(writes.length, 1);
  const { method, url, body: sent } = writes[0];
  assert.strictEqual(method, "PUT");
  assert.strictEqual(url, "/v1/curation/gene/ALK?tumor_type=LUAD");
  assert.strictEqual(sent.expected_version, 4);
  assert.strictEqual(sent.note, "Germline only");
  assert.deepStrictEqual(Object.keys(sent.payload).sort(), [...Object.keys(CURATED_SECTIONS), "cancer_associated"].sort());
  assert.strictEqual(sent.payload.cancer_associated, false);
  Object.keys(CURATED_SECTIONS).forEach((key) => {
    assert.strictEqual(JSON.stringify(sent.payload[key]), JSON.stringify(current.override.payload[key]), `${key} verbatim`);
  });
  assert.ok(!app.requests.some((r) => r.url.startsWith("/v1/curation/reevaluate")), "no re-evaluation job");
  assert.strictEqual(app.curationState.sessions.size, 0, "no edit session either");

  await waitFor(() => app.root("curation-aux-modal").classList.contains("hidden"), "editor closed");
  const annotation = app.state.currentResult.annotations[0];
  assert.strictEqual(annotation.cancer_associated, false);
  assert.strictEqual(annotation.cancer_association_rationale, "Curated rationale.");
  assert.ok(byData(app.root("results-window"), "curation", "curator-set").length);
}

async function test_call_only_keep_pipeline_reverts_call_only_override() {
  const writes = [];
  const current = { version: 2, override: { ...OVERRIDE_META, payload: { cancer_associated: false } } };
  const app = loadCurationApp({
    routes: callRoutes({
      current: () => current,
      onWrite: (method, url) => { writes.push({ method, url }); },
      annotate: () => ({ run_id: "run-1", annotation_tumor_types: { ALK: "LUAD" }, annotations: [geneAnnotation()], fusion_evidence: [] }),
    }),
  });
  app.state.currentResult = null;
  render(app, { cancer_associated: false, curated: true, curation_version: 2, curated_fields: ["cancer_associated"] });
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  assert.strictEqual(select.value, "false");
  select.value = "";
  select.fire("change");
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => writes.length, "DELETE");
  assert.deepStrictEqual(writes, [{ method: "DELETE", url: "/v1/curation/gene/ALK?tumor_type=LUAD&expected_version=2" }]);
  await waitFor(() => app.state.currentResult.annotations[0].cancer_associated === true, "pipeline call back");
  assert.strictEqual(byData(app.root("results-window"), "curation", "curator-set").length, 0);
}

// The same for a cancer-call save: A saves its call (v5); B's v6 arrives by
// enrichment before A's refresh answers with v5, or fails.
async function callSavedHereWhileANewerVersionArrives(answer) {
  let app;
  const current = { version: 4, override: { ...OVERRIDE_META, payload: { citations: ["111"] } } };
  const v6 = geneAnnotation({
    cancer_associated: true, cancer_association_rationale: "B's v6.", curated: true, curation_version: 6,
    curated_by: "b@x", curated_fields: ["cancer_association_rationale", "citations"],
  });
  app = loadCurationApp({
    routes: async (method, url, reqBody) => {
      if (method === "GET" && url === "/v1/annotate/run-1") {
        const polled = app.shownCuratedVersion(app.geneCurationSubject({ gene: "ALK" }), app.state.currentResult.annotations[0]);
        app.state.currentResult = {
          ...app.state.currentResult,
          annotations: app.mergeAnnotations(app.state.currentResult.annotations, [v6], polled),
        };
        return answer();
      }
      return callRoutes({ current: () => current, onWrite: () => undefined })(method, url, reqBody);
    },
  });
  render(app, { curated: true, curation_version: 4, curated_fields: ["citations"] });
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => app.root("curation-aux-modal").classList.contains("hidden"), "call saved");
  const shown = app.state.currentResult.annotations[0];
  assert.strictEqual(shown.curation_version, 6);
  assert.strictEqual(shown.cancer_associated, true, "not A's older call");
  assert.strictEqual(shown.cancer_association_rationale, "B's v6.");
  assert.ok(!app.curationState.pendingRefresh.size, "nothing pending");
}

async function test_a_delayed_call_save_refresh_never_puts_an_older_version_back() {
  await callSavedHereWhileANewerVersionArrives(() => [200, {
    run_id: "run-1", annotation_tumor_types: { ALK: "LUAD" }, fusion_evidence: [],
    annotations: [geneAnnotation({ cancer_associated: false, curated: true, curation_version: 5, curated_fields: ["cancer_associated", "citations"] })],
  }]);
}

async function test_a_failed_call_save_refresh_never_falls_back_over_a_newer_version() {
  await callSavedHereWhileANewerVersionArrives(() => [500, { detail: "down" }]);
}

// The server left retracted 666 out of the precedent on screen; the stored section
// still lists it, and a call save keeps that section. The refresh then fails.
async function test_a_failed_call_save_refresh_never_shows_a_left_out_retracted_paper() {
  const precedents = ["666", "789"].map((pmid) => ({ pmid, therapies: [], evidence_type: "clinical", title: `Paper ${pmid}` }));
  const current = {
    version: 4, override: { ...OVERRIDE_META, payload: { therapeutic_precedent: { summary: "S.", precedents } } },
  };
  const app = loadCurationApp({ routes: callRoutes({ current: () => current, onWrite: () => undefined }) });
  render(app, {
    curated: true, curation_version: 4, curated_fields: ["therapeutic_precedent"],
    clinical_actionability: { summary: "S.", confidence_score: 1, pmids: ["789"], evidence: [precedents[1]], score_components: [], curated: true },
    quality_flags: [{ code: "curated_retracted_pmids_removed", label: "Retracted PMIDs removed", severity: "critical",
      detail: "Removed retracted PMID(s) from the curator's version: 666." }],
  });
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => app.root("curation-aux-modal").classList.contains("hidden"), "call saved");
  const shown = app.state.currentResult.annotations[0];
  assert.deepStrictEqual([...shown.clinical_actionability.pmids], ["789"], "666 stays hidden");
  assert.ok(shown.quality_flags.some((flag) => flag.code === "curated_retracted_pmids_removed"), "and explained");
  assert.match(oneByData(app.root("results-window"), "flag", "pending_refresh").allText, /Saved — refresh pending/);
}

// The page shows v3 (precedent 789, no retraction flag). v4, saved elsewhere, also
// lists 666, retracted since. The call save is confirmed over v4 and keeps its
// precedent; only the server's answer to the save says that 666 is retracted.
async function test_a_call_save_over_an_unseen_version_never_shows_its_retracted_paper() {
  const precedents = ["666", "789"].map((pmid) => ({ pmid, therapies: [], evidence_type: "clinical", title: `Paper ${pmid}` }));
  const current = {
    version: 4, override: { ...OVERRIDE_META, payload: { therapeutic_precedent: { summary: "S.", precedents } } },
  };
  const puts = [];
  const app = loadCurationApp({
    routes: callRoutes({
      current: () => current,
      onWrite: (method, url, reqBody) => {
        puts.push(reqBody);
        return [200, {
          version: 5, override: { ...OVERRIDE_META, payload: reqBody.payload }, kept_retracted_pmids: ["666"],
        }];
      },
    }),
  });
  render(app, {
    curated: true, curation_version: 3, curated_fields: ["therapeutic_precedent"],
    clinical_actionability: { summary: "S.", confidence_score: 1, pmids: ["789"], evidence: [precedents[1]], score_components: [], curated: true },
  });
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  const save = oneByData(app.root("curation-aux-footer"), "curation", "save-call");
  save.click();
  await waitFor(() => /now v4/.test(oneByData(app.root("curation-aux-body"), "curation", "call-error").textContent), "v4 found");
  await waitFor(() => !app.curationState.busy, "idle");
  assert.strictEqual(puts.length, 0);
  save.click();
  await waitFor(() => app.root("curation-aux-modal").classList.contains("hidden"), "call saved");
  assert.strictEqual(puts[0].expected_version, 4);
  assert.deepStrictEqual(puts[0].payload.therapeutic_precedent.precedents.map((item) => item.pmid), ["666", "789"], "kept as stored");
  const shown = app.state.currentResult.annotations[0];
  assert.deepStrictEqual([...shown.clinical_actionability.pmids], ["789"], "666 is never shown");
  assert.match(oneByData(app.root("results-window"), "flag", "pending_refresh").allText, /Saved — refresh pending/);
}

// The fallback every save path shares, per subject type, when the refresh fails:
// a save whose answer reports a kept retracted paper waits for the server; any
// other save, or an older server's answer without the field, is shown as saved.
async function test_the_save_fallback_waits_only_when_the_server_reports_a_retracted_paper() {
  const cards = ["666", "789"].map((pmid) => ({ pmid, title: `Paper ${pmid}`, selected_reason: "r", evidence_type: "clinical" }));
  const lists = { evidence_cards: [cards[1]], quality_flags: [], curated: false };
  const cases = {
    gene: {
      show: (app) => render(app, { ...lists, citations: ["789"] }),
      subject: (app) => app.geneCurationSubject(app.state.currentResult.annotations[0]),
      field: "citations",
    },
    fusion: {
      show: (app) => {
        app.state.currentResult = {
          run_id: "run-1", genes_annotated: 0, fusions_processed: 1, annotation_tumor_types: {}, annotations: [],
          fusion_evidence: [{ ...lists, fusion: "EML4::ALK", tumor_type: "LUAD", interpretation: "Old.", pmids: ["789"], retrieved_count: 1 }],
        };
      },
      subject: (app) => app.fusionCurationSubject(app.state.currentResult.fusion_evidence[0]),
      field: "pmids",
    },
    fusion_partner: {
      show: (app) => renderPartner(app, { ...PARTNER, ...lists, pmids: ["789"] }, { tumorType: "NSCLC", agnostic: false }),
      subject: (app) => app.partnerCurationSubject(PARTNER),
      field: "pmids",
    },
  };
  for (const [type, { show, subject: subjectOf, field }] of Object.entries(cases)) {
    for (const [label, extra, pending] of [
      ["reported", { kept_retracted_pmids: ["666"] }, true],
      ["none reported", { kept_retracted_pmids: [] }, false],
      ["older server", {}, false],
    ]) {
      const app = loadCurationApp();
      show(app);
      const subject = subjectOf(app);
      const saved = { version: 1, override: { ...OVERRIDE_META, payload: { [field]: ["666", "789"], evidence_cards: cards } }, ...extra };
      const refreshed = await app.showSavedCuration(subject, saved);
      assert.strictEqual(refreshed.status, "failed", `${type}: the refresh fails`);
      const record = app.findCurationRecord(subject);
      const expected = pending ? ["789"] : ["666", "789"];
      assert.deepStrictEqual([...record[field]], expected, `${type}, ${label}`);
      assert.deepStrictEqual(record.evidence_cards.map((item) => item.pmid), expected, `${type}, ${label}: cards`);
      assert.strictEqual(app.curationState.pendingRefresh.has(app.curationSubjectId(subject)), pending, `${type}, ${label}: pending`);
    }
  }
}

async function test_call_only_conflict_and_no_op() {
  const writes = [];
  let current = { version: 3, override: { ...OVERRIDE_META, payload: { citations: ["111"], cancer_associated: true } } };
  const app = loadCurationApp({
    routes: callRoutes({ current: () => current, onWrite: (method, url, reqBody) => { writes.push(reqBody); } }),
  });
  render(app, { curated: true, curation_version: 2, curated_fields: ["citations"] });
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  const save = oneByData(app.root("curation-aux-footer"), "curation", "save-call");
  save.click();
  await waitFor(() => oneByData(app.root("curation-aux-body"), "curation", "call-error").textContent, "conflict");
  assert.match(oneByData(app.root("curation-aux-body"), "curation", "call-error").textContent, /now v3, call: Yes/);
  assert.strictEqual(writes.length, 0, "a stale version is never written");
  save.click();
  await waitFor(() => writes.length, "PUT after review");
  assert.deepStrictEqual(writes[0], { expected_version: 3, payload: { citations: ["111"], cancer_associated: false } });

  // Saving the call it already has writes nothing.
  current = { version: 4, override: { ...OVERRIDE_META, payload: { cancer_associated: false } } };
  render(app, { cancer_associated: false, curated: true, curation_version: 4, curated_fields: ["cancer_associated"] });
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => app.root("curation-aux-modal").classList.contains("hidden"), "closed");
  assert.strictEqual(writes.length, 1);
}

async function test_sole_call_removal_delete_race_retry_keeps_new_section() {
  const writes = [];
  let current = { version: 2, override: { ...OVERRIDE_META, payload: { cancer_associated: false } } };
  const app = loadCurationApp({
    routes: callRoutes({
      current: () => current,
      onWrite: (method, url, reqBody) => {
        writes.push({ method, url, body: reqBody });
        if (method === "DELETE") {
          // Another curator added a section after our GET: the revert is stale.
          current = { version: 3, override: { ...OVERRIDE_META, payload: { cancer_associated: false, citations: ["222"] } } };
          return [409, { detail: { message: "changed", current_version: 3 } }];
        }
        return undefined;
      },
    }),
  });
  render(app, { cancer_associated: false, curated: true, curation_version: 2, curated_fields: ["cancer_associated"] });
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  select.value = "";
  select.fire("change");
  const save = oneByData(app.root("curation-aux-footer"), "curation", "save-call");
  save.click();
  await waitFor(() => oneByData(app.root("curation-aux-body"), "curation", "call-error").textContent, "409");
  assert.match(oneByData(app.root("curation-aux-body"), "curation", "call-error").textContent, /now v3, call: No/);
  assert.deepStrictEqual(writes.map((w) => w.method), ["DELETE"]);
  assert.match(writes[0].url, /expected_version=2/);

  save.click();
  await waitFor(() => writes.length === 2, "retry");
  assert.deepStrictEqual(writes[1], {
    method: "PUT", url: "/v1/curation/gene/ALK?tumor_type=LUAD",
    body: { expected_version: 3, payload: { citations: ["222"] } },
  });
}

function test_call_follows_result_labels() {
  const win = render(loadCurationApp(), { quality_flags: [{ code: "extra", label: "Extra flag" }] });
  const row = win.querySelector(".status-line");
  assert.strictEqual(row.children.at(-2).textContent, "Extra flag");
  assert.strictEqual(row.children.at(-1), oneByData(win, "curation", "edit-call"));
}

function test_call_follows_no_result_labels() {
  const app = loadCurationApp();
  app.state.resultsViewMode = "noresult";
  const { STATES } = require("./fixtures/oncotagger_states");
  const win = render(app, { ...STATES.reuse, insufficient_evidence: true });
  const row = win.querySelector(".status-line");
  assert.strictEqual(row.children[1].textContent, "OncoTagger Ib");
  assert.ok(row.children.at(-1) === oneByData(win, "curation", "edit-call"));
}

async function test_call_control_on_no_result_cards_and_hidden_from_viewers() {
  const app = loadCurationApp();
  app.state.resultsViewMode = "noresult";
  const win = render(app, { insufficient_evidence: true, cancer_associated: null });
  assert.strictEqual(byData(win, "curation", "edit-call").length, 1, "curators can decide undecided genes");
  const viewer = loadCurationApp({ auth: { can_curate: false } });
  assert.strictEqual(byData(render(viewer), "curation", "edit-call").length, 0);
}

// A curated gene: pipeline call Yes; the override has No + a rationale.
function curatedNoCall(extra = {}) {
  return {
    cancer_associated: false, cancer_association_rationale: "Curated rationale.", curated: true,
    curated_by: "cur@x", curated_at: "2026-10-12", curation_version: 5,
    curated_fields: ["cancer_associated", "cancer_association_rationale"], ...extra,
  };
}

async function assertPendingThenRetry(app, reload) {
  const win = app.root("results-window");
  const banner = oneByData(win, "flag", "pending_refresh");
  assert.match(banner.allText, /Saved — refresh pending/);
  const annotation = app.state.currentResult.annotations[0];
  assert.strictEqual(annotation.cancer_associated, false);
  assert.ok(annotation.curated_fields.includes("cancer_associated"), "the old call is not relabelled as pipeline output");
  assert.ok(byData(win, "curation", "curator-set").length, "the old call keeps its Curator-set tag while pending");
  assert.strictEqual(byData(win, "curation", "curated-badge").length, 0, "not presented as the current curated version");

  reload.ok = true;
  oneByData(win, "curation", "retry-refresh").click();
  await waitFor(() => !app.curationState.pendingRefresh.size, "refreshed");
  const fresh = app.state.currentResult.annotations[0];
  assert.strictEqual(fresh.cancer_associated, true, "the pipeline's call once it has loaded");
  assert.deepStrictEqual(fresh.curated_fields, ["cancer_association_rationale"]);
  assert.strictEqual(byData(app.root("results-window"), "curation", "curator-set").length, 0);
  assert.strictEqual(byData(app.root("results-window"), "flag", "pending_refresh").length, 0);
}

function servedAfterRemoval(version) {
  return {
    run_id: "run-1", annotation_tumor_types: { ALK: "LUAD" }, fusion_evidence: [],
    annotations: [geneAnnotation({
      cancer_associated: true, cancer_association_rationale: "Curated rationale.", curated: true,
      curated_by: "cur@x", curated_at: "2026-10-12", curation_version: version,
      curated_fields: ["cancer_association_rationale"],
    })],
  };
}

async function test_call_removal_with_failed_reload_shows_pending_not_pipeline() {
  const reload = { ok: false };
  const current = { version: 5, override: { ...OVERRIDE_META, payload: { cancer_associated: false, cancer_association_rationale: "Curated rationale." } } };
  const writes = [];
  const app = loadCurationApp({
    routes: callRoutes({
      current: () => current,
      onWrite: (method, url, reqBody) => { writes.push({ method, body: reqBody }); },
      annotate: () => (reload.ok ? servedAfterRemoval(6) : null),
    }),
  });
  render(app, curatedNoCall());
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  select.value = "";
  select.fire("change");
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => app.root("curation-aux-modal").classList.contains("hidden"), "saved");
  assert.deepStrictEqual(writes, [{ method: "PUT", body: { expected_version: 5, payload: { cancer_association_rationale: "Curated rationale." } } }]);
  await assertPendingThenRetry(app, reload);
}

async function test_call_removal_in_evidence_edit_with_failed_reload_shows_pending() {
  const reload = { ok: false };
  let put;
  const current = { version: 5, override: { ...OVERRIDE_META, payload: { cancer_associated: false, cancer_association_rationale: "Curated rationale." } } };
  const app = loadCurationApp({
    routes: routes({
      draft: { ...GENE_DRAFT, cancer_association_rationale: "Curated rationale." },
      current,
      onPut: (p) => { put = p; },
      extra: async (method, url) => (method === "GET" && url.startsWith("/v1/annotate/") && reload.ok ? [200, servedAfterRemoval(6)] : undefined),
    }),
  });
  render(app, curatedNoCall());
  await toGeneReview(app);
  const select = oneByData(body(app), "curation", "cancer-associated");
  select.value = "";
  select.fire("change");
  footerButton(app, "save").click();
  await waitFor(() => put && app.root("curation-modal").classList.contains("hidden"), "saved");
  assert.ok(!("cancer_associated" in put.body.payload));
  await assertPendingThenRetry(app, reload);
}

// ---------------------------------------------------------------------------
// Fusion-partner precedent
// ---------------------------------------------------------------------------

const PARTNER = {
  gene: "ALK", tumor_type: "NSCLC", scope: "tumor_type_scoped", has_precedent: true, retrieved_count: 1,
  pmids: ["111"], interpretation: "Pipeline partner interpretation.",
  evidence_cards: [{ pmid: "111", title: "Partner paper", abstract: "Partner sentence.", selected_reason: "p", quote: "Partner sentence.", evidence_type: "other" }],
  curated: false, curated_fields: [], quality_flags: [],
};

const PARTNER_DRAFT = {
  gene: "ALK", tumor_type: "NSCLC", scope: "tumor_type_scoped", has_precedent: true, pmids: ["111", "555"],
  interpretation: "Suggested partner interpretation.",
  evidence_cards: [
    { pmid: "111", title: "Partner paper", abstract: "Partner sentence.", selected_reason: "s1", quote: "Partner sentence.", evidence_type: "review" },
    { pmid: "555", title: "New partner paper", abstract: "New verbatim sentence.", selected_reason: "s5", quote: "New verbatim sentence.", evidence_type: "case_report" },
  ],
};

function renderPartner(app, data, request) {
  const outer = new FakeElement("div");
  app.root("results-window").replaceChildren(outer);
  app.renderFusionPartnerResultBody(outer, data, request);
  const followUp = new FakeElement("div");
  followUp.className = "fusion-partner-followup";
  outer.appendChild(followUp);
  return outer;
}

async function test_partner_precedent_edit_flow() {
  let put;
  const served = {
    ...PARTNER, curated: true, curated_by: "cur@x", curated_at: "2026-10-12T00:00:00Z", curation_version: 1,
    interpretation: "Curated partner interpretation.", pmids: ["111", "555"], retrieved_count: 2,
    curated_fields: ["interpretation", "has_precedent", "pmids", "evidence_cards"],
  };
  const lookups = [];
  const app = loadCurationApp({
    routes: routes({
      draft: PARTNER_DRAFT,
      onPut: (p) => { put = p; },
      extra: async (method, url, reqBody) => {
        if (method === "POST" && url === "/v1/fusion-partner-evidence") {
          lookups.push(reqBody);
          return [200, served];
        }
        return undefined;
      },
    }),
  });
  const outer = renderPartner(app, PARTNER, { tumorType: "NSCLC", agnostic: false });
  const edit = oneByData(outer, "curation", "edit-evidence");
  assert.strictEqual(edit.textContent, "Edit partner precedent");
  edit.click();
  await editorOpen(app);

  assert.strictEqual(byData(body(app), "list", "precedent").length, 0, "no therapeutic precedent list");
  assert.ok(body(app).allText.includes("Partner-precedent PMIDs"));
  const input = oneByData(body(app), "curation", "evidence-input");
  input.value = "555";
  oneByData(body(app), "curation", "evidence-add").click();
  footerButton(app, "submit").click();
  await waitFor(() => app.curationState.sessions.get("fusion_partner|ALK|nsclc")?.draft, "draft");
  assert.deepStrictEqual(app.requests.find((r) => r.method === "POST" && r.url === "/v1/curation/reevaluate/jobs").body, {
    subject_type: "fusion_partner", subject_key: "ALK", tumor_type: "NSCLC", evidence_pmids: ["111", "555"], precedent_pmids: [],
  });
  footerButton(app, "review").click();
  assert.strictEqual(oneByData(body(app), "curation", "rationale").value, "Suggested partner interpretation.");
  assert.strictEqual(oneByData(body(app), "curation", "well-supported").checked, true);
  assert.ok(body(app).allText.includes("Has fusion-partner precedent"));
  assert.strictEqual(byData(body(app), "curation", "cancer-associated").length, 0);
  const quote = byData(body(app), "curation", "card-quote")[1];
  quote.value = "New verbatim sentence.";
  quote.fire("input");

  footerButton(app, "save").click();
  await waitFor(() => put, "PUT");
  assert.strictEqual(put.url, "/v1/curation/fusion_partner/ALK?tumor_type=NSCLC");
  assert.deepStrictEqual(put.body, {
    expected_version: 0,
    payload: {
      interpretation: "Suggested partner interpretation.",
      has_precedent: true,
      pmids: ["111", "555"],
      evidence_cards: [
        { pmid: "111", evidence_type: "review", selected_reason: "s1", quote: "Partner sentence." },
        { pmid: "555", evidence_type: "case_report", selected_reason: "s5", quote: "New verbatim sentence." },
      ],
    },
  });

  // The lookup is re-fetched with its own request and re-rendered in place.
  await waitFor(() => outer.allText.includes("Curated by cur@x"), "partner re-render");
  assert.deepStrictEqual(lookups, [{ gene: "ALK", tumor_type: "NSCLC" }]);
  assert.ok(outer.allText.includes("2 papers found"));
  assert.strictEqual(outer.querySelectorAll(".fusion-partner-followup").length, 1, "follow-up control kept");
  assert.strictEqual(app.state.currentResult, null, "the run result is untouched");
}

async function test_partner_revert_with_failed_reload_shows_pending() {
  const lookup = { ok: false };
  const curated = {
    ...PARTNER, curated: true, curated_by: "cur@x", curated_at: "2026-10-12", curation_version: 2,
    interpretation: "Curated partner interpretation.", curated_fields: ["interpretation", "pmids"],
  };
  const app = loadCurationApp({
    routes: async (method, url) => {
      if (method === "DELETE") return [200, { reverted_version: 2 }];
      if (method === "POST" && url === "/v1/fusion-partner-evidence") return lookup.ok ? [200, PARTNER] : [503, { detail: "down" }];
      return undefined;
    },
  });
  const outer = renderPartner(app, curated, { tumorType: "NSCLC", agnostic: false });
  oneByData(outer, "curation", "revert").click();
  oneByData(app.root("curation-aux-footer"), "curation", "confirm-revert").click();
  await waitFor(() => app.root("curation-aux-modal").classList.contains("hidden"), "reverted");
  assert.match(oneByData(outer, "flag", "pending_refresh").allText, /Reverted to pipeline output — refresh pending/);
  assert.strictEqual(byData(outer, "curation", "curated-badge").length, 0);
  lookup.ok = true;
  oneByData(outer, "curation", "retry-refresh").click();
  await waitFor(() => !app.curationState.pendingRefresh.size, "refreshed");
  assert.ok(outer.allText.includes("Pipeline partner interpretation.") || outer.allText.includes("1 paper found"));
  assert.strictEqual(byData(outer, "flag", "pending_refresh").length, 0);
}

async function test_partner_subject_keyed_by_searched_tumor_type() {
  const app = loadCurationApp();
  const scoped = app.partnerCurationSubject(PARTNER);
  assert.strictEqual(app.curationSubjectId(scoped), "fusion_partner|ALK|nsclc");
  const agnostic = app.partnerCurationSubject({ ...PARTNER, scope: "all_tumor_types" });
  assert.strictEqual(app.curationSubjectId(agnostic), "fusion_partner|ALK|", "all-tumor-types searches use the untyped override");
  assert.strictEqual(app.curationUrl(agnostic), "/v1/curation/fusion_partner/ALK");
}

async function test_partner_flags_and_viewer_controls() {
  const viewer = loadCurationApp({ auth: { can_curate: false } });
  const data = {
    ...PARTNER, curated: true, curated_by: "cur@x", curated_at: "2026-10-12", curation_version: 2,
    quality_flags: [
      { code: "newer_pipeline_evidence", label: "Newer pipeline evidence since curation", severity: "warning", detail: "PMID(s): 999." },
      { code: "curated_retracted_pmids_removed", label: "Retracted PMIDs removed", severity: "critical", detail: "Removed 666." },
    ],
  };
  const outer = renderPartner(viewer, data, { tumorType: "NSCLC" });
  assert.strictEqual(byData(outer, "curation", "edit-evidence").length, 0, "viewers can't edit");
  assert.ok(outer.allText.includes("Curated by cur@x · 2026-10-12 (v2)"));
  assert.strictEqual(byData(outer, "flag", "newer_pipeline_evidence").length, 1);
  assert.strictEqual(byData(outer, "flag", "curated_retracted_pmids_removed").length, 1);

  const unavailable = renderPartner(viewer, { ...PARTNER, quality_flags: [{ code: "curation_unavailable", label: "Curator edits unavailable", severity: "critical" }] }, {});
  assert.strictEqual(byData(unavailable, "flag", "curation_unavailable").length, 1);
}

// ---------------------------------------------------------------------------
// Permissions: controls only for curators, every write rechecks, 403 -> read-only
// ---------------------------------------------------------------------------

// A gene card (results-window) and a partner lookup (its own host) side by side.
function renderGeneAndPartner(app, annotationOverrides = {}, partner = PARTNER) {
  const win = render(app, annotationOverrides);
  const host = app.root("partner-host");
  const outer = new FakeElement("div");
  host.replaceChildren(outer);
  app.renderFusionPartnerResultBody(outer, partner, { tumorType: "NSCLC", agnostic: false });
  return { win, outer };
}

const EXTENDED_CONTROLS = ["edit-call", "edit-evidence", "revert", "save-call"];
const extendedControls = (node) => EXTENDED_CONTROLS.flatMap((action) => byData(node, "curation", action));

async function test_viewer_sees_no_extended_controls() {
  const viewer = loadCurationApp({ auth: { can_curate: false } });
  const curatedPartner = { ...PARTNER, curated: true, curated_by: "cur@x", curated_at: "2026-10-12", curation_version: 1, curated_fields: ["pmids"] };
  const { win, outer } = renderGeneAndPartner(viewer, curatedNoCall(), curatedPartner);
  assert.deepStrictEqual(extendedControls(win), [], "no call or evidence controls on the gene");
  assert.deepStrictEqual(extendedControls(outer), [], "no partner edit/revert controls");
  assert.ok(byData(win, "curation", "curator-set").length, "viewers still see the curator-set tag");
  viewer.openCurationCallEditor(viewer.geneCurationSubject(viewer.state.currentResult.annotations[0]));
  assert.ok(viewer.root("curation-aux-modal").classList.contains("hidden"), "the call editor never opens for a viewer");
  assert.strictEqual(viewer.requests.length, 0);
}

async function test_demotion_removes_call_and_partner_controls() {
  const app = loadCurationApp();
  const { win, outer } = renderGeneAndPartner(app);
  assert.strictEqual(byData(win, "curation", "edit-call").length, 1);
  assert.strictEqual(byData(outer, "curation", "edit-evidence").length, 1);
  // /auth/me now reports the stored role without can_curate.
  app.state.auth.can_curate = false;
  app.applyCurationPermissionChange(true);
  assert.deepStrictEqual(extendedControls(app.root("results-window")), [], "call control gone");
  assert.deepStrictEqual(extendedControls(app.root("partner-host")), [], "partner control gone without re-expanding");
  // Promotion brings them back.
  app.state.auth.can_curate = true;
  app.applyCurationPermissionChange(false);
  assert.strictEqual(byData(app.root("results-window"), "curation", "edit-call").length, 1);
  assert.strictEqual(byData(app.root("partner-host"), "curation", "edit-evidence").length, 1);
}

async function test_call_save_rechecks_permission_before_sending() {
  let release;
  const writes = [];
  const app = loadCurationApp({
    routes: async (method, url, reqBody) => {
      if (method === "GET" && url.startsWith("/v1/curation/gene/ALK")) {
        await new Promise((resolve) => { release = resolve; });
        return [200, { version: 0, override: null }];
      }
      if (method === "PUT" || method === "DELETE") writes.push({ method, url, body: reqBody });
      return method === "PUT" ? [200, { version: 1, override: { ...OVERRIDE_META, payload: reqBody.payload } }] : undefined;
    },
  });
  render(app);
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => release, "preflight GET held");
  app.state.auth.can_curate = false; // demoted while the preflight was in flight
  release();
  await waitFor(() => !app.curationState.busy, "save finished");
  assert.deepStrictEqual(writes, [], "no PUT once permission is gone");
  assert.ok(app.root("curation-aux-modal").classList.contains("hidden"), "the editor closed");
  assert.deepStrictEqual(extendedControls(app.root("results-window")), []);

  // Already demoted: clicking a stale control sends nothing at all.
  const stale = loadCurationApp({ routes: async (method, url, reqBody) => { writes.push({ method, url, body: reqBody }); } });
  render(stale);
  const button = oneByData(stale.root("results-window"), "curation", "edit-call");
  stale.state.auth.can_curate = false;
  button.click();
  assert.deepStrictEqual(stale.requests, []);
  assert.ok(stale.root("curation-aux-modal").classList.contains("hidden"));
}

async function test_call_save_403_turns_read_only_and_keeps_drafts() {
  const app = loadCurationApp({
    routes: async (method, url) => {
      if (method === "GET" && url.startsWith("/v1/curation/")) return [200, { version: 0, override: null }];
      if (method === "PUT") return [403, { detail: "Curator privileges required for this action." }];
      return undefined;
    },
  });
  const { outer } = renderGeneAndPartner(app);
  // A partner draft in progress elsewhere.
  oneByData(outer, "curation", "edit-evidence").click();
  await editorOpen(app);
  const partnerId = "fusion_partner|ALK|nsclc";
  app.curationState.sessions.get(partnerId).note = "Partner note kept.";
  app.closeCurationDialog();

  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const select = oneByData(app.root("curation-aux-body"), "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => app.state.auth.can_curate === false, "access lost on 403");
  await waitFor(() => !app.curationState.busy, "save finished");
  assert.ok(app.root("curation-aux-modal").classList.contains("hidden"));
  assert.deepStrictEqual(extendedControls(app.root("results-window")), []);
  assert.deepStrictEqual(extendedControls(app.root("partner-host")), []);
  assert.strictEqual(app.curationState.sessions.get(partnerId).note, "Partner note kept.", "drafts are kept");
}

async function test_partner_save_403_turns_read_only_and_keeps_draft() {
  let puts = 0;
  const app = loadCurationApp({
    routes: routes({ draft: PARTNER_DRAFT, onPut: () => { puts += 1; } }),
  });
  const forbidden = app.fetch;
  app.fetch = async (url, options = {}) => (String(options.method || "GET").toUpperCase() === "PUT"
    ? { ok: false, status: 403, headers: { get: () => null }, json: async () => ({ detail: "Curator privileges required for this action." }), text: async () => "" }
    : forbidden(url, options));
  const outer = renderPartner(app, PARTNER, { tumorType: "NSCLC", agnostic: false });
  oneByData(outer, "curation", "edit-evidence").click();
  await editorOpen(app);
  footerButton(app, "submit").click();
  await waitFor(() => app.curationState.sessions.get("fusion_partner|ALK|nsclc")?.draft, "draft");
  footerButton(app, "review").click();
  const rationale = oneByData(body(app), "curation", "rationale");
  rationale.value = "Typed partner interpretation.";
  rationale.fire("input");
  footerButton(app, "save").click();
  await waitFor(() => app.state.auth.can_curate === false, "access lost on 403");
  await waitFor(() => !app.curationState.busy, "save finished");
  assert.strictEqual(puts, 0, "the route never accepted a write");
  assert.ok(app.root("curation-modal").classList.contains("hidden"));
  assert.strictEqual(app.curationState.sessions.get("fusion_partner|ALK|nsclc").draft.rationale, "Typed partner interpretation.");
  assert.deepStrictEqual(extendedControls(outer), []);
}

async function test_call_editor_read_only_while_write_pending() {
  let release;
  const app = loadCurationApp({
    routes: async (method, url, reqBody) => {
      if (method === "GET" && url.startsWith("/v1/curation/gene/ALK")) return [200, { version: 0, override: null }];
      if (method === "PUT") {
        await new Promise((resolve) => { release = resolve; });
        return [200, { version: 1, override: { ...OVERRIDE_META, payload: reqBody.payload } }];
      }
      return undefined;
    },
  });
  render(app);
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const aux = app.root("curation-aux-body");
  const footer = app.root("curation-aux-footer");
  const select = oneByData(aux, "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  oneByData(footer, "curation", "save-call").click();
  await waitFor(() => release, "PUT in flight");
  const controls = [select, oneByData(aux, "curation", "call-note"), oneByData(footer, "curation", "save-call"), oneByData(footer, "curation", "cancel-call")];
  assert.deepStrictEqual(controls.map((c) => c.disabled), [true, true, true, true], "read-only while the write is pending");
  app.pressKey("Escape");
  app.closeCurationAuxModal();
  assert.ok(!app.root("curation-aux-modal").classList.contains("hidden"), "can't close mid-write");
  release();
  await waitFor(() => app.root("curation-aux-modal").classList.contains("hidden"), "closed after the write");
}

// ---------------------------------------------------------------------------
// #120 review: follow-up views and call drafts
// ---------------------------------------------------------------------------

// The all-tumor-types follow-up hides PMIDs shown earlier (here 111).
const FOLLOW_UP = {
  ...PARTNER, scope: "all_tumor_types", pmids: ["222"], retrieved_count: 1,
  evidence_cards: [{ pmid: "222", title: "Second paper", abstract: "Second sentence.", selected_reason: "s2", quote: "Second sentence.", evidence_type: "other" }],
  curated: true, curated_by: "cur@x", curated_at: "2026-10-12", curation_version: 1, curated_fields: ["interpretation", "pmids"],
};
const STORED_PARTNER = { version: 1, override: { ...OVERRIDE_META, payload: { pmids: ["111", "222"], interpretation: "Both." } } };

function partnerDraft(pmids) {
  return {
    gene: "ALK", tumor_type: null, scope: "all_tumor_types", has_precedent: true, pmids, interpretation: "Suggested.",
    evidence_cards: pmids.map((pmid) => ({ pmid, title: `T${pmid}`, abstract: `A${pmid}.`, selected_reason: "s", quote: `A${pmid}.`, evidence_type: "other" })),
  };
}

async function savePartnerFromFollowUp({ remove } = {}) {
  let put;
  let submittedPmids;
  const app = loadCurationApp({
    routes: async (method, url, reqBody) => {
      if (method === "GET" && url === "/v1/curation/fusion_partner/ALK") return [200, STORED_PARTNER];
      if (method === "POST" && url === "/v1/curation/reevaluate/jobs") {
        submittedPmids = reqBody.evidence_pmids;
        return [200, { job_id: "job-1", status_url: "/v1/curation/reevaluate/jobs/job-1" }];
      }
      if (method === "GET" && url === "/v1/curation/reevaluate/jobs/job-1") {
        return [200, { status: "succeeded", error: null, invalid_pmids: null, draft: partnerDraft(submittedPmids) }];
      }
      if (method === "PUT") {
        put = { url, body: reqBody };
        return [200, { version: 2, override: { ...OVERRIDE_META, payload: reqBody.payload } }];
      }
      if (method === "POST" && url === "/v1/fusion-partner-evidence") return [200, FOLLOW_UP];
      return undefined;
    },
  });
  const outer = renderPartner(app, FOLLOW_UP, { tumorType: "NSCLC", agnostic: true, excludePmids: ["111"] });
  oneByData(outer, "curation", "edit-evidence").click();
  await editorOpen(app);
  const session = app.curationState.sessions.get("fusion_partner|ALK|");
  assert.deepStrictEqual([...session.lists.evidence], ["111", "222"], "the editor lists the complete stored override");
  assert.strictEqual(session.baseVersion, 1);
  if (remove) {
    const button = byData(body(app), "curation", "remove-pmid").find((b) => b.getAttribute("aria-label") === `Remove PMID ${remove}`);
    button.click();
  }
  footerButton(app, "submit").click();
  await waitFor(() => session.draft, "draft");
  footerButton(app, "review").click();
  footerButton(app, "save").click();
  await waitFor(() => put, "PUT");
  return put;
}

async function test_partner_edit_from_follow_up_keeps_saved_pmids() {
  const put = await savePartnerFromFollowUp();
  assert.strictEqual(put.url, "/v1/curation/fusion_partner/ALK");
  assert.strictEqual(put.body.expected_version, 1);
  assert.deepStrictEqual(put.body.payload.pmids, ["111", "222"], "111, hidden by the follow-up, is still saved");
  assert.ok(!("removed_pmids" in put.body), "nothing was removed");
}

async function test_partner_explicit_removal_is_sent_as_removed_pmids() {
  const put = await savePartnerFromFollowUp({ remove: "111" });
  assert.deepStrictEqual(put.body.payload.pmids, ["222"]);
  assert.deepStrictEqual(put.body.removed_pmids, ["111"], "the curator's removal is acknowledged explicitly");
}

async function test_partner_unacknowledged_removal_422_explains_and_keeps_draft() {
  const base = routes({ draft: PARTNER_DRAFT, onPut: () => {} });
  const app = loadCurationApp({
    routes: async (method, url, reqBody) => (method === "PUT"
      ? [422, { detail: { message: "x", unacknowledged_removed_pmids: ["999"] } }]
      : base(method, url, reqBody)),
  });
  const outer = renderPartner(app, PARTNER, { tumorType: "NSCLC", agnostic: false });
  oneByData(outer, "curation", "edit-evidence").click();
  await editorOpen(app);
  footerButton(app, "submit").click();
  await waitFor(() => app.curationState.sessions.get("fusion_partner|ALK|nsclc")?.draft, "draft");
  footerButton(app, "review").click();
  footerButton(app, "save").click();
  await waitFor(() => !app.curationState.busy && app.curationState.sessions.get("fusion_partner|ALK|nsclc").message?.type === "error", "error");
  assert.match(app.curationState.sessions.get("fusion_partner|ALK|nsclc").message.text, /999.*draft is kept/);
  assert.ok(app.curationState.sessions.get("fusion_partner|ALK|nsclc").draft, "the draft is kept");
  assert.ok(!app.root("curation-modal").classList.contains("hidden"), "the editor stays open");
  assert.strictEqual(app.state.auth.can_curate, true);
}

async function test_call_draft_survives_403_and_repromotion() {
  let forbid = true;
  const app = loadCurationApp({
    routes: async (method, url) => {
      if (method === "GET" && url.startsWith("/v1/curation/gene/ALK")) return [200, { version: 0, override: null }];
      if (method === "PUT") return forbid ? [403, { detail: "Curator privileges required for this action." }] : undefined;
      return undefined;
    },
  });
  render(app);
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const aux = app.root("curation-aux-body");
  const select = oneByData(aux, "curation", "cancer-associated");
  select.value = "false";
  select.fire("change");
  const note = oneByData(aux, "curation", "call-note");
  note.value = "Germline only";
  note.fire("input");
  oneByData(app.root("curation-aux-footer"), "curation", "save-call").click();
  await waitFor(() => app.state.auth.can_curate === false, "access lost on 403");
  await waitFor(() => !app.curationState.busy, "save finished");
  assert.ok(app.root("curation-aux-modal").classList.contains("hidden"));

  forbid = false;
  app.state.auth.can_curate = true;
  app.applyCurationPermissionChange(false);
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  const reopened = app.root("curation-aux-body");
  assert.strictEqual(oneByData(reopened, "curation", "cancer-associated").value, "false", "selection restored");
  assert.strictEqual(oneByData(reopened, "curation", "call-note").value, "Germline only", "note restored");

  // Cancel discards the draft; the next open starts from the current call.
  oneByData(app.root("curation-aux-footer"), "curation", "cancel-call").click();
  oneByData(app.root("results-window"), "curation", "edit-call").click();
  assert.strictEqual(oneByData(app.root("curation-aux-body"), "curation", "cancer-associated").value, "");
  assert.strictEqual(oneByData(app.root("curation-aux-body"), "curation", "call-note").value, "");
}

async function test_partner_save_409_is_a_conflict_and_keeps_draft() {
  const base = routes({ draft: PARTNER_DRAFT, onPut: () => {} });
  const app = loadCurationApp({
    routes: async (method, url, reqBody) => (method === "PUT"
      ? [409, { detail: { message: "changed", current_version: 3 } }]
      : base(method, url, reqBody)),
  });
  const outer = renderPartner(app, PARTNER, { tumorType: "NSCLC", agnostic: false });
  oneByData(outer, "curation", "edit-evidence").click();
  await editorOpen(app);
  const id = "fusion_partner|ALK|nsclc";
  footerButton(app, "submit").click();
  await waitFor(() => app.curationState.sessions.get(id)?.draft, "draft");
  footerButton(app, "review").click();
  const rationale = oneByData(body(app), "curation", "rationale");
  rationale.value = "Kept through the conflict.";
  rationale.fire("input");
  footerButton(app, "save").click();
  await waitFor(() => !app.curationState.busy && app.curationState.sessions.get(id).message?.conflict, "conflict");
  const session = app.curationState.sessions.get(id);
  assert.match(session.message.text, /Another curator saved changes \(now v3\)/);
  assert.strictEqual(session.draft.rationale, "Kept through the conflict.");
  assert.ok(!app.root("curation-modal").classList.contains("hidden"), "the editor stays open on the conflict");
  assert.ok(body(app).allText.includes("Another curator saved changes") || app.root("curation-status").allText.includes("Another curator saved changes"),
    "the conflict is shown in the editor");
}

runTests("curation extended UI", [
  test_suggested_call_offered_applied_flipped_and_sent_in_put,
  test_untouched_call_in_evidence_edit_is_not_written,
  test_keep_pipeline_call_drops_previous_curated_call,
  test_call_only_edit_keeps_other_sections_byte_identical,
  test_call_only_keep_pipeline_reverts_call_only_override,
  test_call_only_conflict_and_no_op,
  test_a_delayed_call_save_refresh_never_puts_an_older_version_back,
  test_a_failed_call_save_refresh_never_falls_back_over_a_newer_version,
  test_a_failed_call_save_refresh_never_shows_a_left_out_retracted_paper,
  test_a_call_save_over_an_unseen_version_never_shows_its_retracted_paper,
  test_the_save_fallback_waits_only_when_the_server_reports_a_retracted_paper,
  test_sole_call_removal_delete_race_retry_keeps_new_section,
  test_call_follows_result_labels,
  test_call_follows_no_result_labels,
  test_call_control_on_no_result_cards_and_hidden_from_viewers,
  test_call_removal_with_failed_reload_shows_pending_not_pipeline,
  test_call_removal_in_evidence_edit_with_failed_reload_shows_pending,
  test_precedent_only_edit_keeps_curated_call,
  test_curator_set_tag_replaces_flag_badge,
  test_partner_precedent_edit_flow,
  test_partner_revert_with_failed_reload_shows_pending,
  test_partner_subject_keyed_by_searched_tumor_type,
  test_partner_flags_and_viewer_controls,
  test_viewer_sees_no_extended_controls,
  test_demotion_removes_call_and_partner_controls,
  test_call_save_rechecks_permission_before_sending,
  test_call_save_403_turns_read_only_and_keeps_drafts,
  test_partner_save_403_turns_read_only_and_keeps_draft,
  test_call_editor_read_only_while_write_pending,
  test_partner_edit_from_follow_up_keeps_saved_pmids,
  test_partner_explicit_removal_is_sent_as_removed_pmids,
  test_partner_unacknowledged_removal_422_explains_and_keeps_draft,
  test_call_draft_survives_403_and_repromotion,
  test_partner_save_409_is_a_conflict_and_keeps_draft,
]);
