// Samples tab of the Expression stats page (expression-context sample_runs).
// Plain Node fake-DOM harness like test_expression_context_page.js. Run by
// tests/test_expression_context_samples_web.py.
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const {
  createExpressionContextPage, createSamplesPanel, sampleDownloadURL, sampleUploadError,
} = require("../../src/expression_context/static/expression-context.js");

const HTML = fs.readFileSync(
  path.join(__dirname, "../../src/expression_context/static/expression-context.html"), "utf8",
);

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.textContent = "";
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.value = "";
    this.disabled = false;
    this.files = [];
    const classes = new Set();
    this.classList = {
      toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
      contains: (name) => classes.has(name),
    };
  }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren() { this.children = []; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  getAttribute(name) { return this.attrs[name]; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  fire(name, event = {}) { return this.listeners[name](event); }
  get hidden() { return this.classList.contains("hidden"); }
  get text() { return this.textContent + this.children.map((c) => c.text).join(""); }
  findAll(predicate) {
    const out = predicate(this) ? [this] : [];
    for (const child of this.children) out.push(...child.findAll(predicate));
    return out;
  }
}

const SAMPLE_IDS = [
  "ec-tab-samples", "ec-samples", "ec-samples-form", "ec-samples-file", "ec-samples-sample-id",
  "ec-samples-cancer", "ec-samples-cancer-list", "ec-samples-assay", "ec-samples-notes",
  "ec-samples-gene-column", "ec-samples-value-column", "ec-samples-submit", "ec-samples-status", "ec-samples-error", "ec-samples-report",
  "ec-samples-empty", "ec-samples-tbody",
];

class FakeFormData {
  constructor() { this.entries = []; }
  append(name, value, filename) { this.entries.push([name, value, filename]); }
  get(name) { const hit = this.entries.find((e) => e[0] === name); return hit ? hit[1] : null; }
}

const response = (body, status = 200) => ({ status, json: async () => body });
const RUN_ID = "0123456789abcdef0123456789abcdef";
const RUN = {
  run_id: RUN_ID, owner: "c@x.org", sample_id: "P-0000000-T01-TG1", cancer_type_raw: "breast cancer",
  cancer_type_resolved: "BRCA", cancer_type_name: "Breast cancer", gene_id_type: "symbol",
  n_genes: 20000, n_unmapped: 12, n_warnings: 1, status: "uploaded", original_filename: "x.tsv",
  created_at: "2026-12-14T10:11:12Z", updated_at: "2026-12-14T10:11:12Z",
};

function env(routes, { search = "", confirm } = {}) {
  const nodes = Object.fromEntries(SAMPLE_IDS.map((id) => [id, new Element("div")]));
  nodes["ec-tab-samples"].classList.toggle("hidden", true);
  nodes["ec-samples"].classList.toggle("hidden", true);
  nodes["ec-samples-error"].classList.toggle("hidden", true);
  nodes["ec-samples-report"].classList.toggle("hidden", true);
  const document = { getElementById: (id) => nodes[id], createElement: (tag) => new Element(tag) };
  const calls = [];
  const window = { location: { pathname: "/expression-context", search }, FormData: FakeFormData };
  if (confirm) window.confirm = confirm;
  const fetch = async (url, options = {}) => {
    const method = options.method || "GET";
    calls.push({ url, method, body: options.body, headers: options.headers });
    const handler = routes[`${method} ${url}`];
    if (!handler) throw new Error(`unexpected request ${method} ${url}`);
    return typeof handler === "function" ? handler(url, options) : handler;
  };
  const selected = [];
  const panel = createSamplesPanel({ document, window, fetch, onSelect: () => selected.push("samples") });
  return { nodes, panel, calls, selected };
}

const LIST = "/v1/expression-context/samples?limit=50";
const TYPES = "/v1/expression-context/samples/cancer-types";

async function testHiddenWhenFeatureOffOrNotCurator() {
  for (const status of [404, 403]) {
    const { nodes, panel, calls } = env({ [`GET ${LIST}`]: response({ detail: "x" }, status) });
    await panel.init();
    assert.strictEqual(nodes["ec-tab-samples"].hidden, true, `tab hidden on ${status}`);
    assert.deepStrictEqual(calls.map((c) => c.url), [LIST]);
  }
}

async function testInitShowsTabListsRunsAndCancerTypes() {
  const { nodes, panel, selected } = env({
    [`GET ${LIST}`]: response({ runs: [RUN] }),
    [`GET ${TYPES}`]: response([{ code: "BRCA", name: "Breast cancer" }, { code: "LUAD", name: "Lung adenocarcinoma" }]),
  }, { search: "?tab=samples" });
  await panel.init();
  assert.strictEqual(nodes["ec-tab-samples"].hidden, false);
  assert.deepStrictEqual(selected, ["samples"]);
  assert.strictEqual(nodes["ec-samples-empty"].hidden, true);
  const rows = nodes["ec-samples-tbody"].children;
  assert.strictEqual(rows.length, 1);
  assert.ok(rows[0].text.includes("P-0000000-T01-TG1"));
  assert.ok(rows[0].text.includes("BRCA — Breast cancer"));
  const link = rows[0].findAll((n) => n.tagName === "a")[0];
  assert.strictEqual(link.getAttribute("href"), `/v1/expression-context/samples/${RUN_ID}/normalized.tsv.gz`);
  const options = nodes["ec-samples-cancer-list"].children;
  assert.deepStrictEqual(options.map((o) => o.getAttribute("value")), ["BRCA", "LUAD"]);
  nodes["ec-tab-samples"].fire("click");
  assert.deepStrictEqual(selected, ["samples", "samples"]);
}

async function testEmptyList() {
  const { nodes, panel } = env({
    [`GET ${LIST}`]: response({ runs: [] }),
    [`GET ${TYPES}`]: response([]),
  });
  await panel.init();
  assert.strictEqual(nodes["ec-samples-empty"].hidden, false);
  assert.strictEqual(nodes["ec-samples-tbody"].children.length, 0);
}

async function testClientSideChecks() {
  const { nodes, panel, calls } = env({});
  await panel.upload();
  assert.ok(nodes["ec-samples-error"].textContent.includes("Choose an expression file"));
  nodes["ec-samples-file"].files = [{ name: "s.tsv" }];
  nodes["ec-samples-sample-id"].value = "bad id!";
  await panel.upload();
  assert.ok(nodes["ec-samples-error"].textContent.includes("sample id"));
  nodes["ec-samples-sample-id"].value = "P-1";
  await panel.upload();
  assert.ok(nodes["ec-samples-error"].textContent.includes("cancer type"));
  assert.strictEqual(calls.length, 0);
}

async function testUploadSuccessRendersReportAndRefreshes() {
  let listCalls = 0;
  const { nodes, panel, calls } = env({
    "POST /v1/expression-context/samples": response({
      ...RUN, report: {
        accepted: true, errors: [], n_genes: 20000, n_unmapped: 12, gene_id_type: "symbol",
        gene_column: "gene", value_column: "TPM", tpm_sum: 1000000,
        warnings: [{ code: "duplicate_genes", message: "3 duplicate gene row(s) were summed.", count: 3 }],
      },
    }, 201),
    [`GET ${LIST}`]: () => { listCalls += 1; return response({ runs: [RUN] }); },
  });
  const file = { name: "s.tsv" };
  nodes["ec-samples-file"].files = [file];
  nodes["ec-samples-sample-id"].value = " P-0000000-T01-TG1 ";
  nodes["ec-samples-cancer"].value = "breast cancer";
  nodes["ec-samples-assay"].value = "WTS";
  await nodes["ec-samples-form"].fire("submit", { preventDefault() {} });
  const post = calls.find((c) => c.method === "POST");
  assert.ok(post.body instanceof FakeFormData);
  assert.strictEqual(post.body.get("file"), file);
  assert.strictEqual(post.body.get("sample_id"), "P-0000000-T01-TG1");
  assert.strictEqual(post.body.get("cancer_type"), "breast cancer");
  assert.strictEqual(post.body.get("assay"), "WTS");
  assert.strictEqual(post.body.get("notes"), null);
  assert.strictEqual(post.body.get("gene_column"), null, "overrides are sent only when given");
  assert.strictEqual(post.body.get("value_column"), null);
  assert.ok(!post.headers || !post.headers["Content-Type"], "browser sets the multipart boundary");
  assert.strictEqual(nodes["ec-samples-error"].hidden, true);
  assert.strictEqual(nodes["ec-samples-report"].hidden, false);
  const report = nodes["ec-samples-report"].text;
  assert.ok(report.includes("Accepted: P-0000000-T01-TG1"));
  assert.ok(report.includes("Warning: 3 duplicate gene row(s) were summed."));
  assert.ok(report.includes("12 unmapped"));
  assert.ok(nodes["ec-samples-status"].textContent.includes("Uploaded P-0000000-T01-TG1 (BRCA)"));
  assert.strictEqual(listCalls, 1);
  assert.strictEqual(nodes["ec-samples-submit"].disabled, false);
}

async function testUploadRejectedShowsErrors() {
  const { nodes, panel } = env({
    "POST /v1/expression-context/samples": response({
      detail: { message: "Only 50 distinct genes", report: { accepted: false, errors: ["Only 50 distinct genes; at least 10000 are required."], warnings: [] } },
    }, 422),
  });
  nodes["ec-samples-file"].files = [{ name: "s.tsv" }];
  nodes["ec-samples-sample-id"].value = "P-1";
  nodes["ec-samples-cancer"].value = "BRCA";
  await panel.upload();
  assert.strictEqual(nodes["ec-samples-error"].textContent, "Only 50 distinct genes");
  assert.ok(nodes["ec-samples-report"].text.includes("Rejected"));
  assert.ok(nodes["ec-samples-report"].text.includes("Error: Only 50 distinct genes; at least 10000"));
}

async function testUploadErrorsByStatus() {
  assert.strictEqual(sampleUploadError(413, { detail: "The file is larger than the 52428800 byte limit." }),
    "The file is larger than the 52428800 byte limit.");
  assert.strictEqual(sampleUploadError(422, { detail: "Unknown cancer type 'x'" }), "Unknown cancer type 'x'");
  assert.ok(sampleUploadError(403, null).includes("curator"));
  assert.ok(sampleUploadError(0, null).includes("failed"));
}

async function testDeleteRefreshesAndRespectsConfirm() {
  let deleted = 0;
  const routes = {
    [`GET ${LIST}`]: response({ runs: [RUN] }),
    [`GET ${TYPES}`]: response([]),
    [`DELETE /v1/expression-context/samples/${RUN_ID}`]: () => { deleted += 1; return response(null, 204); },
  };
  const declined = env(routes, { confirm: () => false });
  await declined.panel.init();
  const button = declined.nodes["ec-samples-tbody"].children[0].findAll((n) => n.tagName === "button")[0];
  await button.fire("click");
  assert.strictEqual(deleted, 0);

  const accepted = env(routes, { confirm: () => true });
  await accepted.panel.init();
  await accepted.panel.deleteRun(RUN);
  assert.strictEqual(deleted, 1);
  await accepted.panel.deleteRun({ ...RUN, run_id: "../../etc" });
  assert.strictEqual(deleted, 1);
}

async function testApiValuesAreTextOnly() {
  const evil = { ...RUN, sample_id: "<img src=x onerror=alert(1)>" };
  const { nodes, panel } = env({ [`GET ${LIST}`]: response({ runs: [evil] }), [`GET ${TYPES}`]: response([]) });
  await panel.init();
  const cell = nodes["ec-samples-tbody"].children[0].children[0];
  assert.strictEqual(cell.textContent, evil.sample_id);
  assert.strictEqual(cell.children.length, 0);
  assert.strictEqual(sampleDownloadURL("not-an-id"), null);
}

async function testPageSetModeSamplesHidesOtherModes() {
  const ids = [
    "ec-form", "ec-gene", "ec-submit", "ec-error", "ec-loading", "ec-result", "ec-run", "ec-tbody",
    "ec-tab-single", "ec-tab-batch", "ec-tab-samples", "ec-single-mode", "ec-batch-mode", "ec-samples",
    "ec-batch-result",
  ];
  const nodes = Object.fromEntries(ids.map((id) => [id, new Element("div")]));
  const document = { getElementById: (id) => nodes[id], createElement: (tag) => new Element(tag) };
  const window = { location: { pathname: "/expression-context", search: "" }, setTimeout: (fn) => fn() };
  const page = createExpressionContextPage({ document, window, fetch: async () => response({}, 404) });
  page.setMode("samples");
  assert.strictEqual(nodes["ec-samples"].hidden, false);
  assert.strictEqual(nodes["ec-single-mode"].hidden, true);
  assert.strictEqual(nodes["ec-batch-mode"].hidden, true);
  assert.strictEqual(nodes["ec-result"].hidden, true);
  assert.strictEqual(nodes["ec-tab-samples"].getAttribute("aria-pressed"), "true");
  assert.strictEqual(nodes["ec-tab-single"].getAttribute("aria-pressed"), "false");
  page.setMode("single");
  assert.strictEqual(nodes["ec-samples"].hidden, true);
  assert.strictEqual(nodes["ec-single-mode"].hidden, false);
  assert.strictEqual(nodes["ec-tab-samples"].getAttribute("aria-pressed"), "false");
}

function testHtmlHasEveryId() {
  for (const id of SAMPLE_IDS) assert.ok(HTML.includes(`id="${id}"`), `missing #${id}`);
  assert.ok(/id="ec-tab-samples"[^>]*>/.test(HTML) && HTML.includes('class="mode-tab hidden" id="ec-tab-samples"'));
  const form = HTML.match(/<form[^>]*id="ec-samples-form"[^>]*>/)[0];
  assert.ok(form.includes('method="post"'), form);
  assert.ok(form.includes('enctype="multipart/form-data"'), form);
  assert.ok(form.includes('action="/v1/expression-context/samples"'), form);
}

async function testDeleteRetryMessage() {
  // A run whose files couldn't be removed is pending deletion: the API hides
  // it from the list (it is not a status), so the row disappears.
  let listed = [RUN];
  const { nodes, panel } = env({
    [`GET ${LIST}`]: () => response({ runs: listed }),
    [`GET ${TYPES}`]: response([]),
    [`DELETE /v1/expression-context/samples/${RUN_ID}`]: () => { listed = []; return response({ detail: "x" }, 503); },
  }, { confirm: () => true });
  await panel.init();
  assert.strictEqual(nodes["ec-samples-tbody"].children.length, 1);
  await panel.deleteRun(RUN);
  assert.ok(nodes["ec-samples-error"].textContent.includes("will be retried"));
  assert.strictEqual(nodes["ec-samples-tbody"].children.length, 0);
}

async function testColumnOverridesSent() {
  const { nodes, calls } = env({
    "POST /v1/expression-context/samples": response({
      ...RUN, report: { accepted: true, errors: [], warnings: [], gene_column: "id", value_column: "abundance",
        columns_from: "override", gene_id_type: "symbol", n_genes: 20000, n_unmapped: 0 },
    }, 201),
    [`GET ${LIST}`]: response({ runs: [RUN] }),
  });
  nodes["ec-samples-file"].files = [{ name: "s.tsv" }];
  nodes["ec-samples-sample-id"].value = "P-1";
  nodes["ec-samples-cancer"].value = "BRCA";
  nodes["ec-samples-gene-column"].value = " 1 ";
  nodes["ec-samples-value-column"].value = "abundance";
  await nodes["ec-samples-form"].fire("submit", { preventDefault() {} });
  const post = calls.find((c) => c.method === "POST");
  assert.strictEqual(post.body.get("gene_column"), "1");
  assert.strictEqual(post.body.get("value_column"), "abundance");
  assert.ok(nodes["ec-samples-report"].text.includes("columns as chosen on upload"));
}

async function testPrivateImpactForm() {
  const url = "/v1/expression-context/samples/" + RUN_ID + "/impact";
  const unsafe = "<img src=x onerror=alert(1)>";
  const { nodes, panel, calls } = env({
    [`GET ${LIST}`]: response({ runs: [RUN] }),
    [`GET ${TYPES}`]: response([]),
    [`GET ${url}`]: response({ impact_sample_id: "DNA-X", assay: unsafe, oncotree_code: "GBM", oncokb_tumor_type: "GB",
      confirmed_by: "curator@example.org", confirmed_at: "2026-01-02T03:04:05Z",
      mutations: {status: "assessed", excluded_count: 3, findings: [{oncokb:{status: "failed"}}, {oncokb:{status:"not_annotated", reason:"unknown_gene"}}]},
      cnas: {status: "assessed", findings: [
        {gene:"MET", change:"conflicting", sources:[{gene:"MET",value:2},{gene:"OLDMET",value:-2}]},
        {gene:"KMT2D", change:"deletion", sources:[{gene:"MLL2",value:0},{gene:"KMT2D",value:-2}]},
      ]}, svs: {status: "assessed",
        findings: [{gene1: "EML4", gene2: "ALK", oncokb:{caution: "out_of_frame"}},
          {gene1:"BRAF",oncokb:{caution:"frame_wording_unclear"}},
          {gene1:"EGFR",gene2:"EGFR",sv_type:"DUPLICATION",oncokb:{queried_as_deletion:true}}]},
      amplification: {ERBB2: "amplified", EGFR: "not_amplified", MET: "conflicting"} }),
    [`PUT ${url}`]: response({ detail: unsafe }, 422),
    [`DELETE ${url}`]: response(null, 204),
  }, { confirm: () => true });
  await panel.init();
  const details = nodes["ec-samples-tbody"].findAll(n => n.tagName === "details")[0];
  details.open = true;
  await details.fire("toggle");
  const form = details.findAll(n => n.tagName === "form")[0];
  assert.strictEqual(form.getAttribute("method"), "post");
  assert.strictEqual(form.getAttribute("action"), url);
  assert.ok(form.text.includes(unsafe));
  for (const text of ["curator@example.org", "2026-01-02T03:04:05Z", "Mutations: assessed",
    "CNAs: assessed", "MSI: not assessed", "ERBB2: amplified", "EGFR: not amplified",
    "MET: conflicting", "MET: conflicting (MET=2, OLDMET=-2)", "KMT2D: deletion (MLL2=0, KMT2D=-2)", "EGFR duplication queried as a deletion", "3 excluded", "1 failed", "GBM → GB", "unknown gene", "EML4–ALK: out of frame", "BRAF: frame wording unclear"]) {
    assert.ok(form.text.includes(text), text);
  }
  const unknown = env({
    [`GET ${LIST}`]: response({ runs: [RUN] }), [`GET ${TYPES}`]: response([]),
    [`GET ${url}`]: response({ oncotree_code: "ZZZZ", oncokb_tumor_type: null }),
  });
  await unknown.panel.init();
  const other = unknown.nodes["ec-samples-tbody"].findAll(n => n.tagName === "details")[0];
  other.open = true;
  await other.fire("toggle");
  assert.ok(other.text.includes("Unknown OncoTree code"));
  await form.fire("submit", { preventDefault() {} });
  assert.strictEqual(form.findAll(n => n.attrs.role === "alert")[0].textContent, unsafe);
  assert.ok(form.findAll(n => n.innerHTML || n.tagName === "img").length === 0);
  await form.findAll(n => n.textContent === "Remove DNA")[0].fire("click");
  assert.ok(form.text.includes("No DNA record attached"));
  assert.ok(calls.every(c => !c.url.includes("DNA-X")));
}

(async () => {
  const tests = [
    testHiddenWhenFeatureOffOrNotCurator, testInitShowsTabListsRunsAndCancerTypes, testEmptyList,
    testClientSideChecks, testUploadSuccessRendersReportAndRefreshes, testUploadRejectedShowsErrors,
    testUploadErrorsByStatus, testDeleteRefreshesAndRespectsConfirm, testApiValuesAreTextOnly,
    testPageSetModeSamplesHidesOtherModes, testHtmlHasEveryId, testDeleteRetryMessage,
    testColumnOverridesSent, testPrivateImpactForm,
  ];
  for (const test of tests) {
    await test();
    console.log(`ok - ${test.name}`);
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
