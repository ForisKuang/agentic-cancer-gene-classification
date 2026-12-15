// SYNTHETIC annotations, one per OncoTagger display state. Invented genes,
// PMIDs and titles. Used by test_oncotagger_ui.js.
"use strict";

const RULE = "SYNTHETIC-RULE: two invented trials";
const PAPERS = [
  { pmid: "90000001", title: "Synthetic trial of gene one" },
  { pmid: "90000002", title: "Synthetic cohort of gene one" },
];

const flag = (code, label, severity = "info") => ({ code, label, severity, detail: `${label} (${RULE})` });

function annotation(gene, extra = {}) {
  return {
    gene, fusions: [], in_oncokb: false, cancer_associated: true,
    cancer_association_rationale: "Synthetic rationale.", gene_summary: "Synthetic summary.",
    citations: [], supporting_quotes: [], evidence_cards: [], retrieved_pmids: [], retrieval_count: 0,
    quality_flags: [], insufficient_evidence: false, curated_fields: [], date_annotated: "1/2/26",
    evidence_support_explanation: "Synthetic explanation.",
    ...extra,
  };
}

function reused(gene, external = {}, extra = {}) {
  return annotation(gene, {
    citations: ["90000001"], retrieved_pmids: ["90000001", "90000002"], retrieval_count: 2,
    quality_flags: [flag("external_assessment_used", "External assessment verdict")],
    external_assessment: {
      source: "external_assessment", producer: "oncotagger", bucket: "I", bucket_rule: RULE,
      headline_class: "Ib", cancer_relevant: true, rationale_status: "complete",
      supplied_pmids: PAPERS.map((p) => p.pmid), fetched_pmids: PAPERS.map((p) => p.pmid), papers: PAPERS,
      dropped_pmids: [], disagreement: false, disagreement_reasons: [], ...external,
    },
    ...extra,
  });
}

const disagreementFlag = flag("assessment_disagreement", "Disagrees with external assessment", "warning");
const unchecked = (message) => `External rule-based assessment: bucket I (${RULE}). ${message}`;

function noPapers(gene, status, supplied, extra = {}) {
  return reused(gene, {
    rationale_status: status, supplied_pmids: supplied, fetched_pmids: [], papers: [],
    disagreement: status === "no_fetchable_pmids",
    disagreement_reasons: status === "no_fetchable_pmids" ? ["no_supplied_pmid_could_be_fetched"] : [],
  }, {
    citations: [], retrieved_pmids: [], retrieval_count: 0, insufficient_evidence: true, gene_summary: null,
    cancer_association_rationale: unchecked("ACGC could not check it."),
    quality_flags: [
      flag("external_assessment_used", "External assessment verdict"),
      status === "no_fetchable_pmids"
        ? disagreementFlag
        : flag("assessment_rationale_incomplete", "Rationale incomplete", "critical"),
    ],
    error: status === "pmid_fetch_failed" ? "Assessment-mode rationale incomplete; please retry." : null,
    ...extra,
  });
}

function evidenceOnly(gene, evidence = {}, extra = {}) {
  return annotation(gene, {
    citations: ["90000012", "90000099"], retrieved_pmids: ["90000012", "90000013", "90000099"], retrieval_count: 3,
    quality_flags: [flag("oncotagger_evidence_context", "OncoTagger evidence context")],
    external_evidence: {
      producer: "oncotagger", tried_pmids: ["90000012", "90000013"],
      papers: [
        { pmid: "90000012", title: "Synthetic model of gene two" },
        { pmid: "90000013", title: "Synthetic screen of gene two" },
      ],
      dropped_pmids: [], error: null, papers_in_pool: true, ...evidence,
    },
    ...extra,
  });
}

const noEvidence = { papers: [], papers_in_pool: false };
const insufficient = { insufficient_evidence: true };
const disagrees = {
  disagreement: true,
  disagreement_reasons: ["no_supplied_pmid_passed_citation_check", "acgc_reading_finds_no_cancer_association"],
};

const XSS = '<img src=x onerror="globalThis.pwned=1">';

const STATES = {
  reuse: reused("SYNREUSE"),
  reuseNoClass: reused("SYNNOCLASS", { headline_class: null }),
  disagrees: reused("SYNDISAGREE", disagrees, {
    quality_flags: [flag("external_assessment_used", "External assessment verdict"), disagreementFlag],
  }),
  weakReading: reused("SYNWEAK", {
    disagreement: true, disagreement_reasons: ["acgc_reading_finds_evidence_insufficient"],
  }, insufficient),
  unverifiedCitations: reused("SYNUNVERIFIED", {
    disagreement: true, disagreement_reasons: ["no_supplied_pmid_passed_citation_check"],
  }, {
    citations: [],
    quality_flags: [disagreementFlag, flag("no_verified_citations", "No verified citations", "critical")],
  }),
  noPapers: noPapers("SYNNOPAPERS", "no_fetchable_pmids", ["90000001"]),
  fetchFailed: noPapers("SYNFETCHFAIL", "pmid_fetch_failed", []),
  rationaleFailed: reused("SYNRATIONALE", { rationale_status: "rationale_failed" }, {
    citations: [], error: "Assessment-mode rationale incomplete; please retry.", ...insufficient,
  }),
  overridden: reused("SYNOVERRIDE", {}, {
    cancer_associated: false, curated: true, curated_by: "curator@example.org", curation_version: 1,
    curated_fields: ["cancer_associated"],
  }),
  evidence: evidenceOnly("SYNEVIDENCE"),
  evidenceNoResult: evidenceOnly("SYNEVNORESULT", {}, { citations: [], ...insufficient }),
  evidenceNotUsed: evidenceOnly("SYNEVNOTUSED", { papers_in_pool: false }, {
    in_oncokb: true, citations: [], retrieved_pmids: [], retrieval_count: 0,
  }),
  evidenceNone: evidenceOnly("SYNEVNONE", noEvidence),
  evidenceUnlisted: evidenceOnly("SYNEVUNLISTED", { ...noEvidence, tried_pmids: [] }),
  evidenceFetchFailed: evidenceOnly("SYNEVFAILED", { ...noEvidence, error: "ConnectError" }),
  plain: annotation("SYNPLAIN", {
    quality_flags: [flag("low_evidence_score", "Low evidence score", "warning")],
  }),
  // A run saved before the records existed: only the generic flag.
  legacyEvidence: (() => {
    const { external_evidence: _dropped, ...legacy } = evidenceOnly("SYNLEGACY");
    return legacy;
  })(),
  hostile: reused("SYNXSS", {
    producer: XSS, headline_class: XSS, papers: [{ pmid: `9"><b>1</b>`, title: XSS }],
    disagreement: true, disagreement_reasons: [`acgc_reading_${XSS}`],
  }),
};

module.exports = { STATES, RULE, XSS, annotation, reused, evidenceOnly };
