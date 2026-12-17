// Seeded random interleavings of everything that changes which run is on screen
// or what a run shows: opening a saved run, a job's polls (each answered whenever
// the sequence says), enrichment statuses (answered early, late, or read late),
// curator saves, a failed submission and a failed rerun. After every step it
// checks the run on screen against a model of what the fake server supplied:
// its card, its shown record and its CSV/JSON exports list no paper confirmed
// retracted for that run, list every other paper the server supplied for it, and
// keep the latest curator version. Half the seeds model assessment mode off for
// SYNPLAIN, an ordinary gene: the server then removes its retracted papers without
// reporting them, and what it removed must stay removed. SYNTHETIC genes and PMIDs only.
// Run via tests/test_frontend_retraction_interleaving.py.
"use strict";

const assert = require("assert");
const { loadCurationApp } = require("./curation_harness");
const { STATES } = require("./fixtures/oncotagger_states");

const REUSE = "SYNREUSE";
const PLAIN = "SYNPLAIN";
const GENES = [REUSE, PLAIN];
// Papers the fake server confirms as retracted when it reads them.
const RETRACTED = new Set(["90000001", "90000003"]);
const AUDIT_FIELDS = new Set(["supplied_pmids", "dropped_pmids", "tried_pmids", "removed_inline_pmids", "quality_flags"]);
const { external_assessment: _none, ...PLAIN_BASE } = STATES.reuse;
// What a GeneAnnotation without an override serializes as.
const UNCURATED = { curated: false, curated_by: null, curated_at: null, curation_version: null, curated_fields: [] };

// What the pipeline gave each logical run (A: a saved run, B: a new job).
function pipeline(run, gene) {
  if (gene === REUSE) {
    return { ...STATES.reuse, ...UNCURATED, citations: run === "A" ? ["90000001"] : ["90000001", "90000002"] };
  }
  const citations = run === "A" ? ["90000003", "90000004"] : ["90000003", "90000004", "90000005"];
  return { ...PLAIN_BASE, ...UNCURATED, gene: PLAIN, quality_flags: [], citations, retrieved_pmids: citations };
}

const curatorCitations = (version) => ["90000001", `9000010${version}`];

// A record as the server serves it with curator version `version` (0: none) of PLAIN.
function served(run, gene, version) {
  const record = pipeline(run, gene);
  if (gene !== PLAIN || !version) return record;
  return {
    ...record, citations: curatorCitations(version), curated: true, curated_by: "c@example.org",
    curated_at: `2026-01-0${version}T00:00:00Z`, curation_version: version, curated_fields: ["citations"],
  };
}

const listing = (run_id, run, version) => ({
  run_id, annotations: GENES.map((gene) => served(run, gene, version)),
  annotation_tumor_types: { [REUSE]: null, [PLAIN]: null }, fusion_evidence: [], genes_annotated: 2, fusions_processed: 2,
});

// An enrichment status as the server answers it: retracted papers left out, and
// reported unless `silent` (SYNPLAIN with assessment mode off, before the server
// reported a curator's retractions). `marker` tells the oracle the response was merged.
function enrichmentStatus(run, gene, version, silent, marker) {
  const record = served(run, gene, version);
  const listed = new Set([...record.citations, ...(record.retrieved_pmids || []),
    ...(record.external_assessment?.papers || []).map((paper) => paper.pmid)]);
  const gone = [...listed].filter((pmid) => RETRACTED.has(pmid));
  const keep = (pmids) => (pmids || []).filter((pmid) => !RETRACTED.has(pmid));
  const answer = {
    ...record, citations: keep(record.citations), retrieved_pmids: keep(record.retrieved_pmids), gene_class: "Kinase",
    gene_summary: marker,
  };
  if (record.external_assessment) {
    answer.external_assessment = {
      ...record.external_assessment,
      fetched_pmids: keep(record.external_assessment.fetched_pmids),
      papers: record.external_assessment.papers.filter((paper) => !RETRACTED.has(paper.pmid)),
      dropped_pmids: gone.map((pmid) => ({ pmid, reason: "retracted" })),
    };
  }
  const reported = gone.length && !(silent && gene === PLAIN);
  return { status: "complete", annotations: [answer], ...(reported ? { retracted_pmids: { [gene]: gone } } : {}) };
}

// What the page shows for the run on screen. (Before the view existed, state held it.)
const shownOf = (app) => (app.shownResult ? app.shownResult() : app.state.currentResult);

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

async function settle() {
  // Every fake response settles in microtasks. Yielding to the event loop instead
  // gives up the CPU each time, which took minutes in all on a loaded machine.
  for (let i = 0; i < 200; i += 1) await null;
}

function mulberry32(seed) {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const ok = (body) => ({ ok: true, status: 200, statusText: "200", json: async () => body, text: async () => JSON.stringify(body) });
const unavailable = () => ({ ok: false, status: 503, statusText: "Unavailable", json: async () => ({}), text: async () => "Down" });

function world(silent) {
  const app = loadCurationApp({ auth: { can_curate: false } });
  const model = {
    silent,
    // Papers a merged response removed without reporting: { run, gene, version, pmids }.
    // They stay removed until the run's records are replaced or the curator saves.
    removedSilently: [],
    version: 0, // the server's curator version of PLAIN
    learned: { A: {}, B: {} }, // logical run -> gene -> PMIDs reported retracted for it
    bStarted: false, bPolls: 0, failNextSubmit: false,
    bPending: [], enrich: [], exported: {},
  };
  const logical = (id) => ({ "run-a": "A", "job-b": "B", "run-b": "B" })[id] || null;
  app.fetch = async (url, options = {}) => {
    const method = (options.method || "GET").toUpperCase();
    if (url === "/v1/annotate/jobs" && method === "POST") {
      return model.failNextSubmit ? unavailable() : ok({ job_id: "job-b", status_url: "/v1/annotate/jobs/job-b" });
    }
    if (url === "/v1/annotate/jobs/job-b") {
      // Answered as of now, delivered whenever the sequence says.
      const index = model.bPolls;
      model.bPolls += 1;
      const progress = listing("job-b", "B", model.version);
      const body = index < 2
        ? { job_id: "job-b", status: "running", fusions_processed: 2, genes_completed: 2, genes_total: 2, annotations: progress.annotations, annotation_tumor_types: progress.annotation_tumor_types }
        : { job_id: "job-b", status: "complete", fusions_processed: 2, genes_completed: 2, result: listing("run-b", "B", model.version) };
      const pending = deferred();
      model.bPending.push({ body, version: model.version, ...pending });
      return pending.promise;
    }
    if (url === "/v1/annotate/jobs/job-r") return unavailable();
    if (url === "/v1/runs/run-a/rerun") return ok({ job_id: "job-r", status_url: "/v1/annotate/jobs/job-r", fusions: [] });
    if (url === "/v1/annotate/run-a") return ok(listing("run-a", "A", model.version));
    if (url === "/v1/annotate/enrichment/jobs") {
      const gene = JSON.parse(options.body).annotations[0].gene;
      const request = { gene, run: logical(app.state.currentResult?.run_id), state: "posted" };
      model.enrich.push(request);
      return ok({ job_id: "e", status_url: `/enrich/${model.enrich.length - 1}` });
    }
    if (url.startsWith("/enrich/")) {
      const request = model.enrich[Number(url.split("/")[2])];
      request.marker = `Response ${url}.`;
      request.version = model.version;
      request.body = enrichmentStatus(request.run, request.gene, model.version, model.silent, request.marker);
      request.state = "requested";
      const arrived = deferred();
      const decoded = deferred();
      request.deliver = () => { request.state = "delivered"; arrived.resolve({ ok: true, status: 200, json: () => decoded.promise }); };
      request.decode = () => {
        request.state = "decoded";
        Object.entries(request.body.retracted_pmids || {}).forEach(([gene, pmids]) => {
          model.learned[request.run][gene] = [...new Set([...(model.learned[request.run][gene] || []), ...pmids])];
        });
        decoded.resolve(request.body);
      };
      return arrived.promise;
    }
    return { ok: false, status: 404, statusText: "404", json: async () => ({}), text: async () => "" };
  };
  app.startFusionEvidenceJob = async () => {};
  app.sleep = () => new Promise((resolve) => { model.wake = resolve; });
  app.Blob = class {
    constructor(parts) { this.text = parts.join(""); }
  };
  app.downloadBlob = (blob, name) => { model.exported[name] = blob.text; };
  return { app, model, logical };
}

// Each action: [name, applicable(world), run(world)].
const ACTIONS = [
  ["open saved run A", () => true, async ({ app, model }) => {
    model.removedSilently = [];
    app.location.search = "?run=run-a";
    await app.loadSharedRun();
  }],
  ["submit job B", ({ app, model }) => !model.bStarted && !app.state.isRunning, async ({ app, model }) => {
    model.bStarted = true;
    app.state.inputMode = "single";
    app.state.queue = [{ fusion: REUSE }, { fusion: PLAIN }];
    app.runAnnotation();
  }],
  ["job B polls again", ({ model }) => Boolean(model.wake), async ({ model }) => {
    const wake = model.wake;
    model.wake = null;
    wake();
  }],
  ["job B's status arrives", ({ model }) => model.bPending.length > 0, async ({ app, model, logical }) => {
    // Job B's records are replaced by this status's. Only a curator edit older than
    // the latest save is kept from the record on screen (reconcileCuratedRecord),
    // with whatever the server removed from it there.
    const next = model.bPending.shift();
    const onScreen = logical(app.state.currentResult?.run_id);
    const carried = next.version < model.version
      ? model.removedSilently.filter((removed) => removed.run === onScreen && removed.gene === PLAIN)
      : [];
    model.removedSilently = [
      ...model.removedSilently.filter((removed) => removed.run !== "B"),
      ...carried.map((removed) => ({ ...removed, run: "B" })),
    ];
    next.resolve(ok(next.body));
  }],
  ...GENES.map((gene) => [`open ${gene}'s section`, ({ app }) => {
    const shown = shownOf(app)?.annotations?.find((annotation) => annotation.gene === gene);
    return Boolean(shown) && app.canEnrichAnnotation(shown);
  }, async ({ app }) => {
    app.enrichAnnotationOnDemand(shownOf(app).annotations.find((annotation) => annotation.gene === gene))
      .catch(() => {});
  }]),
  ["an enrichment status arrives and is read", ({ model }) => model.enrich.some((r) => r.state === "requested"), async ({ model, pick }) => {
    const request = pick(model.enrich.filter((r) => r.state === "requested"));
    request.deliver();
    request.decode();
  }],
  ["an enrichment status arrives, unread", ({ model }) => model.enrich.some((r) => r.state === "requested"), async ({ model, pick }) => {
    pick(model.enrich.filter((r) => r.state === "requested")).deliver();
  }],
  ["an arrived enrichment status is read", ({ model }) => model.enrich.some((r) => r.state === "delivered"), async ({ model, pick }) => {
    pick(model.enrich.filter((r) => r.state === "delivered")).decode();
  }],
  ["the curator saves a new version of SYNPLAIN", ({ app }) => Boolean(app.state.currentResult), async ({ app, model }) => {
    model.version += 1;
    model.removedSilently = [];
    const version = model.version;
    const record = app.state.currentResult.annotations.find((annotation) => annotation.gene === PLAIN);
    const subject = app.geneCurationSubject(record);
    app.curationState.localVersions.set(app.curationSubjectId(subject), { version, revertedFrom: 0 });
    app.replaceCurationRecord(subject, { ...record, ...served("B", PLAIN, version), citations: curatorCitations(version) });
    app.renderAnnotationResult(app.state.currentResult);
  }],
  ["a new submission fails", ({ app }) => !app.state.isRunning, async ({ app, model }) => {
    model.failNextSubmit = true;
    app.state.inputMode = "single";
    app.state.queue = [{ fusion: REUSE }];
    await app.runAnnotation();
    model.failNextSubmit = false;
  }],
  ["a rerun's first status fails", ({ app }) => !app.state.isRunning && Boolean(app.state.openedRunId), async ({ app }) => {
    await app.rerunSavedRun(app.state.openedRunId);
  }],
];

// The PMIDs each gene's card links, from the Results and No result tabs both.
function linkedByCard(app) {
  const linked = {};
  const mode = app.state.resultsViewMode;
  ["results", "noresult"].forEach((tab) => {
    app.state.resultsViewMode = tab;
    app.renderAnnotationResult(app.state.currentResult);
    if (app.state.resultsViewMode !== tab) return; // the tab is empty, so not offered
    app.root("results-window").querySelectorAll(".annotation-card").forEach((card) => {
      const gene = GENES.find((name) => card.allText.includes(name));
      const text = `${card.allText} ${card.querySelectorAll("a").map((a) => a.href || "").join(" ")}`;
      assert.ok(!linked[gene], `${gene} has a card on both tabs`);
      linked[gene] = new Set([...text.matchAll(/pubmed\.ncbi\.nlm\.nih\.gov\/(\d+)/g)].map((m) => m[1]));
    });
  });
  app.state.resultsViewMode = mode;
  app.renderAnnotationResult(app.state.currentResult);
  return linked;
}

function pmidsIn(value, found = new Set()) {
  if (Array.isArray(value)) value.forEach((item) => pmidsIn(item, found));
  else if (value && typeof value === "object") {
    Object.entries(value).forEach(([key, item]) => { if (!AUDIT_FIELDS.has(key)) pmidsIn(item, found); });
  } else if (typeof value === "string" && /^9\d{7}$/.test(value)) found.add(value);
  return found;
}

const coverage = { checks: 0, withRetraction: 0, withSilentRemoval: 0, curated: 0, actions: {} };

function check({ app, model, logical }) {
  const run = logical(app.state.currentResult?.run_id);
  if (!run) return;
  const view = shownOf(app);
  app.exportJson();
  app.exportCsv("gene-csv");
  const exported = JSON.parse(model.exported["results.json"]);
  const csvRows = model.exported["annotation_results.csv"].split("\n");
  const cards = linkedByCard(app);
  coverage.checks += 1;
  coverage.withRetraction += GENES.some((gene) => (model.learned[run][gene] || []).length) ? 1 : 0;
  coverage.withSilentRemoval += model.removedSilently.some((item) => item.run === run) ? 1 : 0;
  coverage.curated += model.version ? 1 : 0;
  GENES.forEach((gene) => {
    const learned = model.learned[run][gene] || [];
    const removed = model.removedSilently.filter((item) => item.run === run && item.gene === gene && item.version === model.version)
      .flatMap((item) => item.pmids);
    const gone = new Set([...learned, ...removed]);
    const base = expectedBase(run, gene, model.version);
    const expected = base.filter((pmid) => !gone.has(pmid)).sort();
    const shown = view.annotations.find((annotation) => annotation.gene === gene);
    assert.deepStrictEqual([...shown.citations].sort(), expected, `${run} ${gene}: shown citations`);
    const listed = pmidsIn(shown);
    gone.forEach((pmid) => assert.ok(!listed.has(pmid), `${run} ${gene}: shown record lists ${pmid}`));
    const json = exported.annotations.find((annotation) => annotation.gene === gene);
    assert.deepStrictEqual([...json.citations].sort(), expected, `${run} ${gene}: JSON export`);
    const row = csvRows.find((line) => line.includes(gene)) || "";
    gone.forEach((pmid) => assert.ok(!row.includes(pmid), `${run} ${gene}: CSV row lists ${pmid}`));
    expected.forEach((pmid) => assert.ok(row.includes(pmid), `${run} ${gene}: CSV row lacks ${pmid}`));
    assert.ok(cards[gene], `${run} ${gene}: no card on either tab`);
    gone.forEach((pmid) => assert.ok(!cards[gene].has(pmid), `${run} ${gene}: card links ${pmid}`));
    expected.forEach((pmid) => assert.ok(cards[gene].has(pmid), `${run} ${gene}: card lacks ${pmid}`));
    if (gene === PLAIN && model.version) {
      assert.strictEqual(shown.curation_version, model.version, `${run}: latest curator version`);
    }
  });
}

// After a step: a status read in it and merged (its marker is on the run's record)
// removed, without reporting them, whatever papers it lacks.
function noteSilentRemovals({ app, model, logical }) {
  const run = logical(app.state.currentResult?.run_id);
  model.enrich.filter((request) => request.state === "decoded" && !request.noted).forEach((request) => {
    request.noted = true;
    const raw = app.state.currentResult?.annotations?.find((annotation) => annotation.gene === request.gene);
    if (!run || request.run !== run || raw?.gene_summary !== request.marker || request.version !== model.version) return;
    if (request.body.retracted_pmids) return;
    const supplied = new Set(request.body.annotations[0].citations);
    const before = expectedBase(run, request.gene, model.version);
    const pmids = before.filter((pmid) => !supplied.has(pmid));
    if (pmids.length) model.removedSilently.push({ run, gene: request.gene, version: model.version, pmids });
  });
}

function expectedBase(run, gene, version) {
  return gene === PLAIN && version ? curatorCitations(version) : pipeline(run, gene).citations;
}

async function runSequence(seed, steps) {
  const random = mulberry32(seed);
  const pick = (items) => items[Math.floor(random() * items.length)];
  const w = { ...world(seed % 2 === 0), pick };
  const log = [];
  for (let step = 0; step < steps; step += 1) {
    const choices = ACTIONS.filter(([, applicable]) => applicable(w));
    const [name, , act] = pick(choices);
    log.push(name);
    coverage.actions[name] = (coverage.actions[name] || 0) + 1;
    await act(w);
    await settle();
    noteSilentRemovals(w);
    try {
      check(w);
    } catch (error) {
      error.message = `seed ${seed}, after: ${log.join(" -> ")}\n${error.message}`;
      throw error;
    }
  }
}

async function main() {
  const seeds = Number(process.env.INTERLEAVING_SEEDS || 300);
  const first = Number(process.env.INTERLEAVING_FIRST || 1);
  let failed = 0;
  for (let seed = first; seed < first + seeds; seed += 1) {
    try {
      await runSequence(seed, 16);
    } catch (error) {
      failed += 1;
      if (failed <= 3) console.error(`FAIL ${error.message}`);
    }
  }
  if (failed) {
    console.error(`${failed}/${seeds} interleavings failed`);
    process.exit(1);
  }
  console.log(`${seeds}/${seeds} interleavings passed`);
  if (process.env.INTERLEAVING_COVERAGE) console.log(JSON.stringify(coverage, null, 1));
}

main();
