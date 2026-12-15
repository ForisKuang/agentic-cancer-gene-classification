# Expression context (optional, removable module)

Status: design v2.1 — 2026-11-07. Statistics are produced in this repository
(`expression_stats/`) and delivered as GitHub release bundles. Supports bundle
`schema_version` "1", `method_version` "2" and "3" (m3 adds optional fields).
Literature gate `acgc_tumor_specific_v2`.

## Goal

Given a gene, surface only the (gene, cancer type) pairs where:

1. TCGA PanCancer Atlas RNA-seq expression is **statistically significantly
   elevated in that cancer type relative to the other TCGA tumor types**
   (tumor-only data: this is *tumor-type enrichment*, NOT tumor-vs-normal), and
2. the literature characterizes the gene in that tumor type.

Each surfaced pair shows the statistics and the supporting citations side by
side, in the API and on the "Expression stats" page.

Optional per-cohort `alterations` (contract 1.2+, including live contract 1.4)
are detail only: they never change surfacing, statistics passes, confidence tiers,
literature eligibility, exclusion reasons, history counts, exported cancer types,
or exported PMIDs. `gene_view` remains the single source for surfacing.
The `/stats` and `/genes` responses include this detail in each pair's `stats`;
`PairStatsView.alterations` is a computed accessor derived from `stats` and used
by both exports. The page uses one accessor for badges and Details, reading that
canonical API field with a stats-only fallback for older responses. Non-dict
category values are skipped, including in enriched-category output.

The page's Alterations column shows enriched Point Mutation, Structural Variant,
and Copy Number Alteration badges, including CNA amplification (`amp`) / deep
deletion (`del`) directions. Details lists each category's status, events/profiled,
frequency and reason, plus both CNA directions where available. This applies to
purity-demoted and excluded rows in All cancer types too. Missing older-release data
shows no detail; undefined counts stay undefined. Unknown category names are
ignored and logged when loading, so they cannot enter exports.

Per-pair CSV adds `alteration_types_enriched` immediately after `enrichment_label`,
with allowed enriched names joined by `, `. The golden-set CSV has one cell per
gene in `Relevant alteration type(s)`: the deduplicated union of Expression and
enriched categories over **surfaced pairs only**, ordered Point Mutation,
Structural Variant, Expression, Copy Number Alteration. Zero surfaced pairs gives
an empty cell. Neither export changes which pairs or citations are included.

## Literature eligibility and surfaced confidence labels

Every statistical pass (`passes_stats`: `stats_pass` and no lineage broad block)
is eligible for literature checking after the versioned purity guard and unless
the effective precheck is a fresh explicit false. Candidate tier alone never gates
eligibility. Explicit `purity_check == "demoted"` excludes any tier. In contract
1.4+ (also missing/malformed versions), explicit high-tier pairs additionally
require exactly `pass`, `not_applicable`, or `unassessed`; absent, null, and unknown
purity states fail closed. Only well-formed pre-1.4 contracts retain legacy
missing-purity behavior. Candidate-tier pairs with null purity remain eligible.
A supported, valid tumor-specific verdict for the active release
surfaces the pair. Pending pairs say “Not checked yet”; unsupported checked pairs
are excluded for no literature support. Job concurrency and cost limits are unchanged.

Surfaced pairs expose `confidence_label` on `/stats`, `/genes`, and polled job
results: **Strong** for effective tier `high`, **Moderate** otherwise (including
`candidate`, null or unknown tiers). A missing tier gets the legacy Strong fallback
only with a well-formed contract version below 1.3. Newer, missing or malformed
versions give Moderate and retain the existing once-per-bundle missing-tier warning.
The loader accepts missing tiers so this fallback can be used. For purity-era
high pairs, the loader rejects absent/null/unknown purity states
(the known `demoted` state loads but remains excluded). The service independently
applies the same model purity guard in `gene_view`, including seeded bundles and
stored supported evidence. Scheduling uses that view, so blocked pairs never
reach paid literature checks or surface through APIs, polling, history or exports.

The page adds Strong / Moderate badges to surfaced rows. Moderate means
“Statistically significant and literature-supported, but below the strong
effect-size bar; worth a closer look.” Strong meets strong effect-size criteria.
The former “Needs verification” badge is replaced by **Purity concern**, reserved
for purity-blocked pairs, to explain why they cannot be shown. Their API status
is `excluded` and exclusion reason is `purity` (also in per-pair CSV); these count
as excluded in summaries. The badge distinguishes explicit demotion from missing
or unknown required purity via its tooltip. They never reach literature checking
or surface, even with stored supported evidence. Legacy `candidate` status/reason
values remain accepted and render with the purity badge for compatibility.

Per-pair CSV adds `confidence_label` immediately after `confidence_tier`, filled
for surfaced rows only. Golden-set columns are unchanged and include both Strong
and Moderate surfaced pairs. All read paths and literature scheduling use the
same `gene_view` eligibility and surfaced decisions.

## Architecture

```
 ┌──────────── expression_stats/ (producer, this repo) ────────────┐
 │ GitHub Action (cron weekly + manual)                             │
 │  1. download the 32 *_tcga_pan_can_atlas_2018 RSEM files from    │
 │     cBioPortal datahub (pinned commit)                           │
 │  2. stats gate for every gene (one-vs-rest)                      │
 │  3. PubMed-count pre-check for stats-passing pairs               │
 │  4. publish a GitHub *release bundle* on this repo:              │
 │     tag expression-stats-<release_id>-pubmed-<YYYYMMDD>          │
 │     assets manifest.json, genes.jsonl.gz, aliases.json           │
 └──────────────────────────────┬───────────────────────────────────┘
                                │ GitHub Releases API (discovery) +
                                │ asset download, verified sha256/size
                                ▼
 ┌──────────── ACGC: src/expression_context/ (consumer) ────────────┐
 │ off unless EXPRESSION_CONTEXT_ENABLED                             │
 │  - bundle refresher: newest bundle → module MySQL tables,         │
 │    atomic switch of the active bundle                             │
 │  - API + "Expression stats" page read the active bundle           │
 │  - literature gate on demand via LiteratureGate adapter           │
 │    (v1: ACGC pipeline; later: LRAS /lras/v1/retrieve)             │
 │  - stores joined verdicts in its own MySQL table                  │
 └───────────────────────────────────────────────────────────────────┘
```

No new instances and no Pages site: the producer is a GitHub Action whose
output is release assets on this (public) repository; the consumer is a module
on the existing ArgoCD-deployed ACGC, off by default.

## Removability requirements (hard)

ACGC must be able to drop this feature by deleting one package and two lines.

- All code lives in `src/expression_context/` (router, page + its static
  files, GitHub release client, bundle loader/refresher, stores, service,
  literature-gate adapter, settings, models). Nothing else in `src/` imports
  from it except ONE registration call in `src/main.py`; the core UI
  (`src/static/`) has no reference to it.
- Own settings class with env prefix `EXPRESSION_CONTEXT_` — do **not** add
  fields to `src/config.py`.
- `EXPRESSION_CONTEXT_ENABLED` defaults to `false`. When false: no routes, no
  page and no nav entry, no tables created, no outbound calls (GitHub
  included), no extra startup work.
- Own tables, created by the module only when enabled (see "Tables"). No
  foreign keys to, and no new columns on, existing tables (`runs`,
  `gene_annotations`, …). Reads ACGC's cache/pipeline only through public
  functions, never by editing their schema.
- No new heavy dependencies in ACGC (no numpy/scipy/pandas): all statistics are
  computed in `expression_stats/`.
- Dependency on the producer is release-asset-only against the versioned
  bundle contract (no shared Python imports in either direction).
- Literature access goes through a `LiteratureGate` protocol so the ACGC
  pipeline implementation can be swapped for LRAS without touching the router.
- Guard tests: (a) an import-boundary test fails if any module outside
  `src/expression_context/` (other than the single registration line in
  `src/main.py`) imports it, or if the module imports a private ACGC name;
  (b) with the flag off the app boots, the API and page 404, the main page has
  no nav entry, no table is created and nothing calls out.
- `src/expression_context/REMOVAL.md` lists the exact removal steps.

## Release bundle transport

The bundle format, including the method-m3 fields, is defined in **one
place**:
[`expression_stats/docs/contract.md`](../expression_stats/docs/contract.md)
(it lands with the producer PR #168). This document does not restate it; if
anything here disagrees with that file, that file wins and this module should
be updated.

Supported by this module:

| | Value |
|---|---|
| `schema_version` | `"1"` (any other value is rejected) |
| `method_version` | `"2"`, `"3"` (informational; m3 fields are optional, so m2 bundles still load) |

How ACGC consumes it:

1. **Discover.** List the releases of `EXPRESSION_CONTEXT_RELEASES_REPO`
   (default `oncokb/agentic-cancer-gene-classification`) and keep non-draft,
   non-prerelease releases whose tag starts with `expression-stats-`. GitHub
   orders the list by creation, so **every page** (100 releases each, at most
   `EXPRESSION_CONTEXT_MAX_RELEASE_PAGES`) is read and the newest by
   `published_at` wins. If the list continues past the page cap, discovery is
   *incomplete*: nothing is activated, the active bundle keeps serving, and the
   refresh reports `outcome:discovery_incomplete`.
   `EXPRESSION_CONTEXT_PINNED_BUNDLE_TAG` instead loads exactly that tag and
   never advances (rollback/pinning).
2. **Download and verify.** All three assets are required. `manifest.json`
   (schema_version, bundle fields, `bundle_tag` = release tag =
   `expression-stats-<release_id>-pubmed-<YYYYMMDD of pubmed_snapshot_date>`)
   and `aliases.json` (a JSON object of string alias → string symbol; any other
   shape rejects the bundle) are validated first. Then `genes.jsonl.gz` is
   streamed once: SHA-256 and byte count over the compressed bytes, inflated
   incrementally (bounded memory), every line validated as a gene document of
   the same `release_id`, inserted in batches. The bundle becomes `ready` only
   if `size_bytes`, `sha256` and `gene_count` all match and the aliases were
   imported; otherwise it is marked failed, its rows are deleted and the
   active bundle keeps serving.
3. **Switch.** One transaction swaps the single-row pointer, fenced on still
   holding the loader lease. The previous bundle is kept. A bundle that leaves
   {active, previous} gets `retired_at` from the **database clock at the
   swap** (a re-activated bundle has it cleared), and pruning deletes it only
   once it has been retired for `EXPRESSION_CONTEXT_BUNDLE_PRUNE_GRACE`
   (default 1 h, at least the pointer cache time + 5 minutes), again on the
   database clock. Pruning reads the *current* pointers inside its own fenced
   transaction, never a snapshot, so it can't delete a bundle that just became
   active again. Pods with a cached pointer and in-flight requests keep
   finding retired bundles during the grace period. A reader whose bundle has vanished anyway re-reads
   the active bundle and retries; it never answers 404 because of pruning.
4. **Serve.** Requests read the active bundle from MySQL (no outbound call on
   the request path). No bundle yet → HTTP 503 with `Retry-After`. A failed
   refresh logs a warning, emits `expression_context.bundle.refresh` with
   `outcome:<…>`, records the error, and keeps serving the last good bundle.

Coordination and rate limits:

- The refresh check is due every `EXPRESSION_CONTEXT_REFRESH_INTERVAL`
  (default 6 h; seconds or ISO 8601 such as `PT6H`; minimum 5 minutes). The
  "last checked" time is shared in MySQL, so the whole cluster makes about one
  discovery per interval however many pods run (each pod only wakes every
  `min(REFRESH_ERROR_RETRY, REFRESH_INTERVAL / 12)` to ask whether one is due).
- **One authoritative loader lock**: a lease row in
  `expression_context_state` (owner token + expiry), taken and renewed by
  compare-and-set on the *database* clock and held for the whole load. Every
  loader must hold it; Redis plays no part in loading, so a pod whose Redis is
  unreachable can't start a second import. **Every bundle write is fenced:**
  row inserts, the per-tag reset, failure cleanup, status updates, activation
  and pruning each carry the lease token and run in one transaction that
  first locks the state row (`SELECT … FOR UPDATE`) and checks the lease on
  the database clock. Acquiring or renewing the lease updates that same row,
  so ownership can't change between the check and the write; a stale loader's
  writes are refused (`LoaderLockNotHeld`) and touch nothing. A failed or
  erroring renewal also aborts the load early. A crashed holder's lease simply
  expires (`EXPRESSION_CONTEXT_BUNDLE_LOCK_TTL_SECONDS`, 120 s).
- Only discovery uses the GitHub API (60 requests/h per IP unauthenticated;
  `EXPRESSION_CONTEXT_GITHUB_TOKEN` is optional and only raises that limit).
  Asset downloads go to `github.com` release URLs, which are not API-metered,
  and never carry the token. A 403/429 is not retried: the cluster waits until
  GitHub's `Retry-After`/`X-RateLimit-Reset` (a relative `Retry-After` is
  applied on the refresher's clock; if the reset is not in the future, it
  waits at least `REFRESH_ERROR_RETRY`). Other GitHub errors retry after
  `EXPRESSION_CONTEXT_REFRESH_ERROR_RETRY` (30 minutes); a bundle that violates
  the contract is not downloaded again before a full interval.
- **Budget enforced at startup:** the worst case `3600 / min(REFRESH_INTERVAL,
  REFRESH_ERROR_RETRY) × MAX_RELEASE_PAGES × HTTP_RETRY_ATTEMPTS` must be at
  most 30 requests/hour without a token (1000/hour with one); otherwise the
  settings are rejected with an error naming the numbers. The defaults are
  exactly 30/hour (2 × 5 × 3). The refresher never checks earlier than those
  cadences (no early-check slack), so the bound is real.

`release_id` (`datahub-<12hex>-m<method>-<build_sha12>`) changes only when the
producer's inputs change; a PubMed-count refresh keeps it and publishes a new
`bundle_tag`. ACGC treats both as opaque strings.

## Consumer semantics

What ACGC relies on from the contract:

- **Manifest:** `schema_version`, `release_id`, the bundle fields above, and
  per cancer type `oncotree_code` (a TCGA PanCancer cohort code, e.g.
  `COADREAD`, `GBM`, `LGG`, `PCPG`, `SARC`), `study_id`, `name`,
  `tumor_type_query` (passed to the literature gate as the tumor type).
  `method_version`, `params` (e.g. `expression_floor_log2`, `detection_log2`)
  and `source` are informational and shown as provenance.
- **Gene documents** (lines of `genes.jsonl.gz`): `schema_version`,
  `release_id` (must equal the manifest's), `gene.hugo_symbol`, and per cancer
  type `oncotree_code`, `n`, `n_rest`, `stats_pass`, `literature_precheck_pass`,
  `flags`. The statistics (`median_log2`, `rest_median_log2`, `p90_log2`,
  `rest_p90_log2`, `log2fc`, `log2fc_vs_median_of_type_medians`,
  `cliffs_delta`, `auc`, `p_value`, `q_value`) and `pubmed_count` are displayed
  and stored, not re-gated.
- **Method m3 (optional, additive):** gene-level `broadly_expressed`; per
  cancer type `pass_mode` (`"lineage"` / `"subgroup"` / `null`),
  `lineage_blocked_by_broad`, and the subgroup statistics
  `subgroup_high_count`, `subgroup_high_fraction`,
  `subgroup_high_fraction_ratio`, `p95_log2_diff`, `subgroup_q` (all nullable).
  Absent in m2 bundles (treated as `null`/false). They are kept in the stored
  gene document and the stats snapshot of each result row, so no table changes.
- **Aliases:** `aliases.json` maps an alias to its canonical symbol; used only
  when the input is not itself a canonical symbol in the bundle.
- **Nulls are tolerated:** every statistic and `pubmed_count` may be `null`
  (undefined, e.g. `n == 0`); nulls are stored and returned as `null`, never as
  zero, and sort last.
- **Gating:** a pair goes to the literature gate iff it passes the statistics
  — `stats_pass` true, and not `lineage_blocked_by_broad` without a subgroup
  pass (`pass_mode != "subgroup"`): such broad-blocked pairs are shown with a
  "Broadly expressed" marker but never pass and are never sent on — AND
  `literature_precheck_pass` is not `false`. `null` (pre-check not run) is sent
  to the literature gate, which is authoritative; only an explicit `false`
  excludes, with reason `precheck`. `stats_pass` false excludes with reason
  `stats`. Pre-check values come from the active bundle, so a PubMed refresh
  that flips a pair to pass takes effect on the next job.
- **Expired pre-checks:** if the manifest's `source.precheck_expires_at` is in
  the past when a job runs or the page is viewed, every
  `literature_precheck_pass` in the bundle is treated as unavailable (like
  `null`): it never excludes a pair, the literature gate decides, and the page
  shows "Pre-check expired". The raw value is still stored and displayed.
- **Unknown fields are ignored; an unknown `schema_version` is rejected** (the
  bundle is not loaded; the previous one keeps serving).
- **Verdict reuse:** the freshest current-rule verdict per
  `(hugo_symbol, oncotree_code, literature_gate)` is reusable across statistics
  releases while `computed_at` is within `EXPRESSION_CONTEXT_VERDICT_TTL_DAYS`
  (default 90, minimum 1). Expired verdicts are pending and checked again by
  the next job. Bumping the gate version prevents reuse of old-rule verdicts.
  Statistics, tier, purity and pre-check always come from the active bundle.
  The row's `release_id` remains as provenance for where it was written.
  The API exposes `literature_checked_at` and `verdict_release_id` on a pair;
  per-pair CSV `literature_checked_at` uses the verdict row's `computed_at`.
  A gene counts as checked when it has any row under the current gate, including
  exclusion rows without evidence and rows from older releases. This remains true
  after a verdict expires, so exports still include the gene with pending pairs.
  History pair counts and last-checked times include current-gate exclusion rows
  and expired verdicts; rows carrying old-rule evidence are excluded. Surfaced
  counts are evaluated against the active bundle and current clock.

## ACGC API and page (when enabled)

- `POST /v1/expression-context/jobs` `{ "gene": "ERBB2" }` → 202
  `{job_id, status_url}`. Runs the literature gate for each pair with
  `stats_pass` true and `literature_precheck_pass` not `false` (`null` passes).
  Reuses fresh current-rule verdicts across releases. An admin can submit
  `{ "gene": "ERBB2", "refresh": true }` to force a literature check.
- `GET /v1/expression-context/jobs/{job_id}` → status + result when done.
- `GET /v1/expression-context/stats/{gene}` → the active bundle's statistics for
  every cancer type of the gene, each with its call (`surfaced`, `excluded`
  with a reason, or `literature_pending`) and any stored literature verdict,
  plus the bundle provenance.
- `GET /v1/expression-context/bundle` → active bundle provenance and the
  cluster's refresh state (last check, back-off, last error, pinned tag).
- `GET /v1/expression-context/genes/{gene}` → latest stored result.
  `surfaced` pairs by default; `?include_excluded=true` adds excluded pairs with
  a reason (`stats`, `precheck`, `literature`).
- `GET /v1/expression-context/genes?limit&cursor` → history of genes run.
- `GET /expression-context` → the "Expression stats" page (signed-out browsers
  go through `/login`): enter a gene, see per-cancer-type statistics with the
  pass/fail call, a "Lineage enriched" / "Subgroup enriched" label per
  passing pair and the subgroup statistics (m3), a "Broadly expressed"
  marker for the gene and for broad-blocked pairs, the PubMed pre-check
  (pass / fail / not run / expired), flags (incl. tissue-of-origin), the
  tumor-specific literature verdict with only the tumor-specific citations
  for passing pairs, the bundle/release provenance, and start the
  literature check. Its files live in `src/expression_context/static/`; a
  "Expression stats" tab is added to the main page only while enabled and
  `EXPRESSION_CONTEXT_NAV_TAB_ENABLED=true`.
- All API routes are behind `require_auth`.

### Literature verdict (`literature_gate = "acgc_tumor_specific_v2"`)

The literature check must confirm the **specific** tumor type. (v1,
`acgc_pipeline_v1`, ran the annotation pipeline and accepted "not
insufficient AND ≥1 citation", which is gene-general: KLK3 was "supported" in
kidney chromophobe purely on prostate-cancer papers.) v2 is a narrow judgement
modelled on ACGC's fusion-partner evidence check:

1. Retrieve with ACGC's public `retrieve_literature(gene,
   tumor_type=tumor_type_query)` (its first stage is the tumor-type query with
   ACGC's alias expansion).
2. Deterministic guard: only papers whose title/abstract mention the tumor
   type can count — ACGC's `requested_tumor_terms_in_record` alias matcher,
   the literal disease phrase or manifest name, the unambiguous cohort code as
   a whole word (codes and abbreviations that are also a gene symbol or an
   ordinary word, such as BRCA, ACC, CHOL, READ, UBC, STS and TET, are
   excluded here), the module's curated names for all 32 TCGA cohorts
   (`tumor_aliases.py`: OncoTree/TCGA codes such as COAD/READ, common
   abbreviations such as ccRCC, HCC, CRC, PDAC, and histology names; phrases
   case-insensitive, abbreviations case-sensitive whole words), or (weaker,
   ranked after those) every distinctive word of the phrase or name.
   If none do, the verdict is `insufficient` without an LLM call and is stored
   with `decided_by: "guard"` and a "[Guard only, no judgement]" rationale. At
   most `EXPRESSION_CONTEXT_JUDGE_MAX_PAPERS` (12) papers go to the judge.
3. One LLM call (ACGC's `complete_with_tool`, model
   `EXPRESSION_CONTEXT_JUDGE_MODEL`, default ACGC's selection model) judges
   each paper: does it describe the gene's expression or role **in this tumor
   type** (code + name + names)? Papers about a different tumor type never
   count. A paper whose evidence for the gene in this tumor type is solely a
   bioinformatic or pan-cancer re-analysis of TCGA, GTEx, GEO or comparable
   public datasets does not count either: our statistics already come from
   TCGA, so such a paper repeats our finding rather than confirming it. A
   paper that uses TCGA **and** also reports independent evidence (its own
   patient cohort, IHC, in vitro or in vivo work, clinical data) still counts,
   and merely mentioning TCGA in passing has no effect. It returns an overall
   `supported | not_supported | insufficient` and a short rationale. The
   papers are passed as one bounded JSON array
   (title ≤ 400 chars, abstract ≤ `JUDGE_ABSTRACT_CHARS`; `<`, `>`, `&`
   escaped) inside `<papers>` tags, and the instructions say paper text is
   untrusted data that must never be followed or speak for another paper.
4. The tool output is validated: a missing or malformed verdict, papers list,
   per-paper `pmid` or boolean `tumor_specific` raises an error, so the pair
   is retried later and nothing is stored (the LLM client returns `{}` when
   the model made no tool call). Judgements for PMIDs that were not sent are
   dropped (no hallucinated PMIDs). If the answer leaves some sent papers
   unjudged, one bounded recovery call re-judges only those papers; if any
   are still unjudged after it, the pair fails closed (error, nothing stored).
   There is never more than one recovery call per pair. Because each call saw
   only part of the papers, their overall verdicts are not comparable: when a
   recovery call was made, the final verdict is derived from the merged
   per-paper judgements (`supported` iff ≥1 paper is tumor-specific, else
   `not_supported`), never from either call's summary.

A pair is surfaced only if the verdict is `supported` AND ≥1 PMID is judged
tumor-specific; only those PMIDs are shown as citations. The rule is
re-applied to every stored verdict on every read path: a row is surfaced only
when both the row and its evidence are `acgc_tumor_specific_v2`, and for that
gate a verdict without a `verdict` field or without a tumor-specific
judgement for each cited PMID is never surfaced (a legacy v1 row is never
surfaced even when its evidence matches its own gate). Each verdict is stored
with the per-paper judgements, the tumor-specific PMIDs, the rationale and
`decided_by` (`guard` or `judge`).

## Tables

All created by the module, only when enabled; dropped on removal.

- `expression_context_results` — literature verdicts joined with the stats:
  `hugo_symbol, oncotree_code, release_id, literature_gate, surfaced (bool),
  exclusion_reason, stats_json, evidence_json, computed_at, requested_by`;
  unique `(hugo_symbol, oncotree_code, release_id, literature_gate)` for writes;
  reads choose the freshest verdict per gene, cancer type and rule version.
- `expression_context_bundles` — one row per bundle loaded or attempted:
  `bundle_tag` (PK), `release_id`, `schema_version`, `method_version`,
  `pubmed_snapshot_date`, `published_at`, `release_url`, `gene_count`,
  `sha256`, `size_bytes`, `manifest_json`, `status` (`loading|ready|failed`),
  `loaded_rows`, `error`, `load_started_at`, `finished_at`, `retired_at`
  (set when it left {active, previous}; deleted after the grace period).
- `expression_context_stats` — `(bundle_tag, hugo_symbol)` PK,
  `entrez_gene_id`, `doc_zlib` (the gene's JSON line, zlib-compressed: a
  32-cancer-type document is ~16 KB of JSON and ~4.5 KB compressed, so
  ~90 MB per ~20.5k-gene bundle; the active and previous bundles are kept,
  plus a loading one and recently retired ones for up to the grace period).
- `expression_context_aliases` — `(bundle_tag, alias)` PK, `hugo_symbol`.
- `expression_context_state` — one row (`id = 1`): `active_bundle_tag`,
  `previous_bundle_tag`, `activated_at`, `last_checked_at`,
  `next_check_after`, `last_error`, `last_error_at`, and the single-loader
  lease `loader_owner`, `loader_expires_at`.

- `expression_context_sample_runs` — only with sample uploads enabled (see
  "Sample uploads"): one row per uploaded sample: `id` (PK), `owner`,
  `sample_id`, `cancer_type_raw`, `cancer_type_resolved`, `assay`, `notes`,
  `gene_id_type`, `value_column`, `n_genes`, `n_unmapped`, `warnings_json`,
  `report_json`, `status` (`uploaded|analyzing|done|failed`; analysis only),
  `original_filename`, `original_path`, `normalized_path`, `sha256`,
  `normalized_sha256`, `size_bytes`, `created_at`, `updated_at`,
  `deletion_requested_at` (pending-deletion marker, separate from `status`).
  `MySQLSampleRunStore.ensure_schema` runs at startup and is idempotent: it
  creates the table, adds `deletion_requested_at` and the paging indexes to a
  table created by an earlier version, and turns legacy `status='deleting'`
  rows into pending deletions (marker set, status reset to `uploaded`).

## Settings

| Env var | Default | Meaning |
|---|---|---|
| `EXPRESSION_CONTEXT_ENABLED` | `false` | Turns the whole module on. |
| `EXPRESSION_CONTEXT_RELEASES_REPO` | `oncokb/agentic-cancer-gene-classification` | Where bundles are published. |
| `EXPRESSION_CONTEXT_PINNED_BUNDLE_TAG` | unset | Load exactly this tag; never advance. |
| `EXPRESSION_CONTEXT_GITHUB_TOKEN` | unset | Optional; raises the API rate limit only. |
| `EXPRESSION_CONTEXT_REFRESH_INTERVAL` | `PT6H` | How often the cluster checks for a newer bundle. |
| `EXPRESSION_CONTEXT_REFRESH_ERROR_RETRY` | `PT30M` | Back-off after a failed GitHub call; re-check cadence while nothing is loaded. |
| `EXPRESSION_CONTEXT_MAX_RELEASE_PAGES` | `5` | Release-list pages read per discovery (counts toward the API budget). |
| `EXPRESSION_CONTEXT_BUNDLE_PRUNE_GRACE` | `PT1H` | How long a retired bundle stays readable before deletion. |
| `EXPRESSION_CONTEXT_REDIS_URL` | ACGC's Redis | Redis for the module's leases. |
| `EXPRESSION_CONTEXT_JUDGE_MODEL` | ACGC's `SELECTION_MODEL` | Model for the tumor-specific literature judgement. |
| `EXPRESSION_CONTEXT_SAMPLES_ENABLED` | `false` | Turns on curator sample uploads (needs `EXPRESSION_CONTEXT_ENABLED`). |
| `EXPRESSION_SAMPLES_DIR` (or `EXPRESSION_CONTEXT_SAMPLES_DIR`) | unset | Private directory for uploaded files; required when samples are enabled. |
| `EXPRESSION_CONTEXT_SAMPLES_MAX_UPLOAD_BYTES` | `52428800` (50 MB) | Largest accepted upload, as uploaded. |
| `EXPRESSION_CONTEXT_SAMPLES_MAX_DECOMPRESSED_BYTES` | the upload limit (50 MB) | Largest expanded (gunzipped) size of an upload. |
| `EXPRESSION_CONTEXT_SAMPLES_MIN_MAPPED_GENES` | `5000` | Uploads normalizing to fewer distinct HGNC symbols are rejected. |
| `EXPRESSION_CONTEXT_SAMPLES_RETENTION_DAYS` | `0` (keep) | Runs older than this are purged (files, then rows), checked hourly. |

Further tuning knobs (timeouts, size limits, batch size, lease timings, pool
size) are documented in `src/expression_context/settings.py`.

## Sample uploads (curators)

Off unless `EXPRESSION_CONTEXT_SAMPLES_ENABLED=true` (and the module itself is
enabled); then `EXPRESSION_SAMPLES_DIR` must point at a private, persistent
directory (a volume in k8s). **Every replica that shares the
`expression_context_sample_runs` table must mount the same persistent
storage at that path** (e.g. one ReadWriteMany volume): a run's row and its
files must be visible to whichever pod serves a download or a delete, and a
pod that can't see a run's directory would treat it as already removed. Code: `src/expression_context/sample_runs/`.
Curators and admins upload one sample's gene-level RNA-seq expression; the
file is validated, normalized to `{HGNC symbol → TPM}` and stored. **Analysis
is a later change**: runs stay `uploaded`, and
`sample_runs.service.enqueue_analysis(run_id)` is a documented no-op hook the
analysis change will implement (moving runs to `analyzing` → `done|failed`).

API (all routes need application auth **on** and a signed-in, active curator or
admin — `require_sample_curator`; with `AUTH_ENABLED=false` ACGC hands every
request a synthetic admin, so every sample route answers 403 then. A run is
visible to its owner and to admins, anyone else gets 404; a run pending
deletion is hidden (left out of the list, 404 for detail and download).
Upload (including its 413/422 rejections), list, detail and DELETE responses
are `Cache-Control: no-store`):

| Method | Path | |
|---|---|---|
| `POST` | `/v1/expression-context/samples` | `multipart/form-data`: `file` (`.tsv`/`.csv`/`.txt`, optionally `.gz`), `sample_id` (e.g. `P-0095866-T05-TG1`), `cancer_type`, optional `assay`, `notes`, and the column overrides `gene_column` / `value_column` (a header name — exact, else case-insensitive — or a 1-based column number; they win over detection, are validated like detected columns, and are reported as `columns_from: "override"`). `201` with the run and its validation report; `422` with `{message, report}` if the file is rejected (nothing stored); `413` over the size limit. |
| `GET` | `/v1/expression-context/samples` | Own runs, newest first (`limit` ≤ 200); admins add `all=true` for everyone's. |
| `GET` | `/v1/expression-context/samples/cancer-types` | Cohort codes and names a cancer type can resolve to. |
| `GET` | `/v1/expression-context/samples/{run_id}` | Run detail with the stored validation report. |
| `DELETE` | `/v1/expression-context/samples/{run_id}` | Owner or admin; `204` once both files and the row are gone (files already missing count as removed). If the files can't be removed: `503`; the run stays hidden and pending deletion (its `status` unchanged) and is retried by the next DELETE or the hourly purge. |
| `GET` | `/v1/expression-context/samples/{run_id}/normalized.tsv.gz` | Owner or admin; `hugo_symbol<TAB>tpm`, gzipped, saved as `sample-run-<run_id>.normalized.tsv.gz` (never the sample id). The file is opened inside the authorized request and that handle is streamed; a vanished file or a run pending deletion answers 404. |

Browser (cookie) writes need same-origin evidence (`Sec-Fetch-Site` or a
matching `Origin`/`Referer`), as the batch endpoints do; API keys are exempt.
The module adds no dependency: the multipart body is read by a small
stdlib reader with a hard size cap (chunked bodies included); a part ends only
at a complete delimiter line (`--boundary`, optional padding, CRLF) and the
body closes only at `--boundary--` followed by optional padding and CRLF or
the end of the body, so boundary-like bytes inside a file
(`--boundaryX`, `--boundary--suffix`) are content, byte for byte.

**Cancer type.** Stored as typed (`cancer_type_raw`) and resolved to one of the
32 TCGA cohort codes (`cancer_type_resolved`) using the names the module
already ships (`sheet_cancer_names.json`, `tumor_aliases.COHORT_NAMES`):
codes (`BRCA`, `TCGA-BRCA`, `COAD`/`READ` → `COADREAD`), display names and
curated phrases/abbreviations, case-insensitive. Unknown or ambiguous names
(e.g. `NSCLC`) are rejected.

**Parsing and validation** (`sample_runs/parser.py`):

- Limits: the upload limit (50 MB) applies on the wire and, by default, to
  the expanded size; gzip is inflated in bounded chunks and refused past the
  cap. Records are read quote-aware (`csv` fed through a 1 MiB per-record
  budget, so quoted fields may hold the delimiter or newlines, and an
  unterminated quote can't swallow the file). The full parse is strict
  (`csv` `strict=True`): an unterminated quote (e.g. a trailing `EGFR,"12`)
  or text after a closing quote is a malformed record. Records are then validated and aggregated
  one at a time with caps checked on the *parsed* fields (64 columns, 16,384
  characters per field, 1,000,000 rows; `parser.ParseLimits`). Malformed or
  oversized records — including fields past `csv`'s own limit — are rejected
  with a validation report.
- Delimiter (tab, comma, whitespace) is detected on those records; blank
  records and records starting with `#` are skipped.
- Header: row 1 is a header **only on affirmative evidence**:
  (a) it contains a recognized gene-column or TPM label (`gene`, `gene_id`,
  `Hugo_Symbol`, `ensembl_gene_id`, `entrez_id`, `TPM`, `tpm_value`, …); or
  (b) every field in it is a non-numeric label (starting with a letter) and
  the field over the gene column inferred from the other rows is not a known
  gene — not a symbol, Ensembl or Entrez id of the bundle or of the shipped
  HGNC table (approved and previous symbols). (b) makes `probe<TAB>sample_1`
  a generic header (with a single unlabelled numeric column as the value).
  Otherwise row 1 is data and must validate: `?,oops`, `TP53,oops`,
  `TP53,NaN` and a lone `TP53` are rejected, never discarded; a first row
  `TPM1<TAB>5` is the gene TPM1. A row 1 one field shorter than the rest is an
  R-style header (row names) only if it also satisfies (a) or (b) — for (b),
  every field must be unknown as a gene; otherwise it is a short data row.
  With a header-name override (below) row 1 is the header.
- Gene column: HGNC symbol, Ensembl gene id (version stripped; `_PAR_Y` rows
  skipped) or Entrez id, recorded as `gene_id_type`. Candidates are ranked by
  a recognized identifier header (type-specific over generic over none), then
  by how many values map, then symbol > Ensembl > Entrez; a tie left after
  that is rejected as ambiguous (so `row_label,entrez_id,TPM` picks
  `entrez_id`).
- Value column: an explicit TPM label is resolved **first, before looking at
  any values**: a header with the whole token `TPM` (`TPM`, `tpm_value`,
  `sample.TPM`; not `TPM1`). If exactly one column has it, it is the value
  column and every value in it is validated — invalid values reject the file;
  it never falls through to another column such as counts. More than one
  TPM-labelled column (valid or not) → rejected. Without a TPM label: the
  single numeric, non-identifier column (warning that it is not labelled
  TPM); several → rejected as ambiguous.
- Overrides: `gene_column` / `value_column` form fields (Samples tab: "Gene
  column" / "TPM column") pick the columns of an ambiguous file. They win
  over detection and are validated: an unknown name, an out-of-range number,
  a gene column without identifiers, or the same column twice is rejected. Selected labels longer than 255 characters (the
  `value_column` size) are rejected; the service also checks every stored
  field against the table's column sizes before writing any file.
- Rejected (before any file or row is written): non-numeric, missing,
  infinite or negative values — checked before the row's identifier, so a bad
  value is an error even on a skipped row; a duplicate sum or the total that
  overflows; fewer than 10,000 distinct genes; fewer than
  `EXPRESSION_CONTEXT_SAMPLES_MIN_MAPPED_GENES` distinct HGNC symbols after
  normalization (so never zero); unsupported file types; broken gzip; files over the
  limits above.
- Warnings: duplicate genes (summed, with a count); TPM sum outside
  0.5e6–1.5e6 (FPKM or counts?); maximum below 30 (log scale?); invalid gene
  ids skipped; unmapped genes.
- Normalization uses the active bundle's gene map (symbols, aliases, Entrez
  ids) plus the shipped **Ensembl → HGNC table**
  `sample_runs/ensembl_hgnc.tsv.gz` (approved HGNC genes with an Ensembl id,
  with previous symbols; ~350 KB), built reproducibly from an immutable HGNC
  monthly snapshot pinned by URL and SHA-256 in `build_ensembl_map.py`
  (currently `hgnc_complete_set_2026-12-01.txt`); the digest is verified
  before building, and the output embeds nothing build-specific (sorted rows,
  gzip `mtime=0`, and the gzip header's OS byte pinned to 255 "unknown"), so a
  rebuild is byte-identical on any platform. Its `#` header records the
  snapshot URL, date and SHA-256, row count and format version
  (`gene_map.ensembl_map_provenance()`). Rebuild by hand with
  `python -m src.expression_context.sample_runs.build_ensembl_map
  hgnc_complete_set_2026-12-01.txt`. An Ensembl id maps to the
  first of its HGNC symbols the bundle knows (so a renamed gene still lands on
  the bundle's symbol); with no bundle loaded, to the approved symbol. Ids HGNC
  gives to several genes stay unmapped. Unmapped genes are counted
  (`n_unmapped`) and left out of the normalized table; with no bundle loaded,
  symbols are kept unvalidated.

**Storage.** `<EXPRESSION_SAMPLES_DIR>/<run_id>/original.<ext>[.gz]` (as
uploaded) and `normalized.tsv.gz`, directories 0700 and files 0600, with the
upload's SHA-256 recorded. Nothing there is served statically; the
normalized file is only returned by the owner/admin download route.
Deleting (DELETE or retention) sets `deletion_requested_at` (the analysis
`status` is untouched), removes the files — idempotently: entries already
removed, e.g. by a concurrent remover, count as removed — and deletes the row
only once the run directory is confirmed absent. Removers of one run are
serialized within a process; across processes that confirmation is what keeps
the retry record. A failure is logged (run id and error type, never the
sample id) and retried hourly by `SampleRunService.purge_expired`, which
always runs and pages through *every* pending deletion by
`(created_at, id)`, so runs that keep failing never starve the rest.
`EXPRESSION_CONTEXT_SAMPLES_RETENTION_DAYS > 0` also purges older runs on
that pass, paged the same way.

**Page.** The Expression stats page gets a "Samples" tab (upload form with
optional "Gene column" / "TPM column" overrides — a header name or 1-based
number, for files whose columns can't be detected — validation report, list of the caller's runs with download and delete). The
tab only appears when `GET /samples` answers 200, i.e. the feature is on and
the user is a curator or admin. `?tab=samples` opens it directly.

## Later

- Swap `LiteratureGate` to LRAS when `/lras/v1/retrieve` ships.
- Normal-tissue comparison (TCGA adjacent / GTEx) as a separate track.

## Paired IMPACT DNA (Samples tab)

Open **IMPACT DNA** on an RNA run. Enter the exact DNA sample ID, OncoTree
code and an explicit pairing decision. Choose one JSON record or one or more
cBioPortal tables. Saving replaces the whole attachment. Removing DNA leaves
the RNA run intact. No report is rendered here.

Under `/v1/expression-context/samples/{run_id}/impact`, use GET to read the
record, DELETE to remove it (204), and PUT with multipart fields
`impact_sample_id`, `oncotree_code`, `pairing`, optional `assay` and
`panel_version`, and file parts `json` or any of `maf`, `cna`, `sv`.
Pairing must be `same_specimen_confirmed` or
`same_patient_specimen_unconfirmed`. Different recognizable numeric P or
TCGA patient prefixes reject a pair. Matching names never confirm one.
The server records the authenticated curator's email and UTC time on every
save. The sample routes' role, ownership, same-origin and cache rules apply.
Absent attachments and inaccessible runs answer 404. Never put IDs in URLs
or feedback. Raw uploads and filenames are discarded.

### JSON schema version 1

Minimal example with explicit negative mutations, covered CNA targets and
an unassessed SV section (omission has the same meaning as unassessed).

```json
{
  "schema_version": 1,
  "impact_sample_id": "SYNTHETIC-DNA",
  "mutations": {"status": "assessed", "findings": []},
  "cnas": {
    "status": "assessed",
    "covered_genes": ["ERBB2", "EGFR"],
    "findings": [{"gene": "ERBB2", "change": "amplification", "value": 2}]
  },
  "svs": {"status": "not_assessed"},
  "tmb": {"status": "assessed", "value": 4.5}
}
```

The canonical type is `sample_impact.ImpactRecord`. JSON requires the version
and matching sample ID. The server fills in `run_id` and form metadata
(duplicates must match), replaces `confirmed_by`, `confirmed_at` and
annotations, and derives `amplification`. A GET response can be re-uploaded.
Unknown fields are rejected. Every section has `status` of `assessed` or
`not_assessed`. Only assessed sections may contain results. An assessed
empty list is negative. Missing metrics are never zero.

- `mutations.findings` entries contain `gene`, `consequence`, optional
  `protein_change`, `vaf` (0–1), `chromosome`, `start` and `end` (positive integers).
- `cnas.findings` entries contain `gene`, `change` and optional numeric `value`.
  Discrete 2, 1, −1 and −2 map to `amplification`, `gain`, `shallow_deletion`
  and `deletion`. Zero establishes coverage only. For ERBB2, EGFR and MET,
  the derived state is `amplified` on amplification, `not_amplified` for
  another call or explicit coverage in an assessed section, otherwise
  `not_assessed`. No coverage is inferred from panel name or missing rows.
- `svs.findings` entries contain `gene1`, `gene2`, `description`, optional
  `origin` (SOMATIC by default or GERMLINE), `fusion` (boolean, default false)
  and `sv_type` (DELETION, DUPLICATION, INSERTION, INVERSION, TRANSLOCATION
  or UNKNOWN).
- `msi` and `coverage_qc` have text values, `tmb` nonnegative mutations/Mb,
  and `tumour_purity` a fraction from 0 to 1. Each uses `status` and `value`.

### Table conversion and lifecycle

Use UTF-8 tab-separated [cBioPortal data files](https://docs.cbioportal.org/file-formats/)
with gene symbols. For MAF use Tumor_Sample_Barcode, Hugo_Symbol,
Variant_Classification, HGVSp_Short where available, optional Chromosome,
Start_Position and End_Position. VAF comes from VAF/vaf or t_alt_count
divided by t_depth or the sum of t_alt_count and t_ref_count. Discrete CNA
uses Hugo_Symbol and a sample column, or Hugo_Symbol, Sample_Id and Value
for DISCRETE_LONG. NA leaves coverage unknown. SV uses Sample_Id, SV_Status,
Site1_Hugo_Symbol, Site2_Hugo_Symbol and Event_Info (fallback Annotation or
Class). Only exact sample matches are imported. Each file must match, so use
JSON for a negative with no rows. Entrez-only files and single-ended SVs
need conversion to the two-gene or symbol-based schema before upload.

The sample wire and expanded limits each apply across files, including gzip.
Tables use the sample reader's record, field and row budgets with up to 8192
columns for wide matrices and 10,000 findings per section. Only the normalized
record is written, mode 0600, by atomic rename inside the existing private
run directory as `impact.json`. There is no extra database row. Run deletion
and retention remove it with the directory before dropping the run row.

### Optional OncoKB

`EXPRESSION_CONTEXT_IMPACT_ONCOKB_ENABLED` defaults to false. Enabling it
also requires `ONCOKB_API_TOKEN`. The [official API](https://www.oncokb.org/swagger-ui/index.html)
receives POST requests under `/api/v1/annotate/` for
`mutations/byProteinChange`, `copyNumberAlterations` and `structuralVariants`.
Only the structured alteration and tumour type are submitted. See the
[endpoint definitions](https://github.com/oncokb/oncokb/blob/master/web/src/main/java/org/mskcc/cbio/oncokb/api/pub/v1/AnnotationsApiController.java)
and [official request models](https://github.com/oncokb/oncokb/tree/master/core/src/main/java/org/mskcc/cbio/oncokb/apiModels/annotation).
At most four workers per upload, five-second HTTP timeouts, one retry on
transport errors, 429 or server errors, and a 30-second overall deadline.
Each finding has an `oncokb` object with `status`, nullable `data_version`,
`oncogenic`, `highest_sensitive_level` and `highest_resistance_level`.
An `annotated` record may have no level. Disabled, tokenless, germline SV
and missing-protein queries remain `not_annotated`. Errors leave `failed`
findings in the saved record. Replacing the upload runs annotation again.
