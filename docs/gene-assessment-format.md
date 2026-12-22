# Gene assessment record format (`gene-assessment/1`)

A **gene assessment** is one tool's rule-based verdict about one gene, published so other tools can
reuse it instead of repeating retrieval and classification. The format does not depend on any one
producer. OncoTagger is the first intended producer and ACGC is the first consumer (see
[Assessment mode](#how-acgc-consumes-it-assessment-mode)). A later LRAS `assessments` table is
meant to store these same records.

- Pydantic model: [`src/models/gene_assessment.py`](../src/models/gene_assessment.py)
- JSON Schema (generated from the model, draft 2020-12):
  [`docs/schemas/gene-assessment.schema.json`](schemas/gene-assessment.schema.json).
  `tests/test_gene_assessment_schema.py` fails if the two drift apart. It also validates the
  fixtures against the schema, and checks that the schema rejects what the model rejects wherever
  JSON Schema can express the rule. See [Runtime-only rules](#runtime-only-rules) for the rest.
- Synthetic example records: [`tests/fixtures/assessment_mode/synthetic_assessments.jsonl`](../tests/fixtures/assessment_mode/synthetic_assessments.jsonl)
  (invented genes, IDs and PMIDs, **not** OncoTagger output).

## Principles

1. **Only rule-based decisions can be used.** The bucket, `cancer_relevant`, `actionable` and
   evidence levels must come from fixed, versioned rules applied to extracted facts. Anything an LLM
   decided from its own background knowledge (for example OncoTagger's oncogene/TSG tag calls and
   arbiter decisions, which partly reflect OncoKB) goes in `flagged_calls`, which consumers must
   never read.
2. **Every decision lists its evidence.** Each decision lists the typed IDs it rests on.
3. **Provenance is required.** If a record cannot say which run, code, model, prompts, config,
   blinding mode and literature cutoff produced it, it is invalid.
4. **Records are immutable.** An `assessment_id` names exactly one record. Re-running a gene, or
   changing any field, produces a new ID, and `change.previous_assessment_id` links it to the
   record it replaces.
5. **Information flows one way.** Producers publish and consumers read. Nothing a consumer writes is
   fed back to the producer.

## File layout

| Form | Layout |
|---|---|
| JSONL (canonical) | UTF-8, one `GeneAssessment` JSON object per line. Extension `.jsonl` (or `.jsonl.gz`). |
| Parquet | One row per gene. A string column `record_json` holds the same JSON object as the JSONL line. Other columns (such as `hgnc_id` or `bucket`) may be added for querying, but `record_json` is authoritative. |

- A file holds **at most one record per gene** (per HGNC ID, or per symbol when `hgnc_id` is null).
- Version the file name, for example `oncotagger-assessments-<run_id>-gene-assessment-1.jsonl`, and
  never overwrite a published file.
- Every record in a file has the same `schema_version`.

## Record

```jsonc
{
  "schema_version": "gene-assessment/1",
  "assessment_id": "oncotagger:<run_id>:HGNC:1097",   // ^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$
  "synthetic": false,                                  // true only in test fixtures
  "gene":       { ... },
  "provenance": { ... },
  "decisions":  { ... },
  "flagged_calls": [ ... ],
  "change":     { ... }
}
```

### `gene`

| Field | Type | Notes |
|---|---|---|
| `hgnc_id` | `HGNC:<digits>` or null | Consumers match on this first. Null only for loci without an HGNC ID. |
| `symbol` | string | Approved symbol at assessment time. |
| `aliases_searched` | string[] | Aliases and previous symbols actually used in the retrieval queries. |

### `provenance` (all required except `pmids_considered`)

| Field | Type | Notes |
|---|---|---|
| `producer` | string | For example `oncotagger`. |
| `run_id` | string | Producer run identifier. |
| `produced_at` | ISO 8601 datetime **with offset**, or `"unknown"` | When this record was produced. |
| `code_version` | string | Git commit SHA or release tag of the producer code, or `"unknown"`. |
| `model` | string | LLM used for fact extraction (for example the Bedrock model ID). |
| `prompt_versions` | object, at least 1 entry, or `"unknown"` | Prompt name → version or content hash, for every prompt that ran. |
| `config_version` | string | Hash or tag of the effective rules and thresholds config, or `"unknown"`. |
| `blinding_mode` | `all_curated_blinded` \| `oncokb_blinded` \| `unblinded` \| `unknown` | Which curated cancer-gene resources were hidden from the producer. |
| `literature_cutoff_date` | `YYYY-MM-DD`, or `"unknown"` | Latest date the retrieval covered. |
| `pmids_considered` | string[] | Every PMID the producer read for this gene, whether or not it supports a decision. |

#### Unknown provenance

A producer whose export does not record one of `produced_at`, `code_version`, `prompt_versions`,
`config_version`, `blinding_mode` or `literature_cutoff_date` writes the exact string `"unknown"`
for it. It must never guess a value. The key stays required, so a record still says explicitly what
it does not know. `"unknown"` is not a value any consumer may rely on: ACGC's assessment mode ignores
records whose `blinding_mode` is not `all_curated_blinded` by default
(`ASSESSMENT_MODE_REQUIRE_FULL_BLINDING`), which includes `unknown`, unless the operator lists
the record's producer in `ASSESSMENT_MODE_ALLOW_UNKNOWN_BLINDING_PRODUCERS` (a deliberate trust
decision; see README "Using OncoTagger records in assessment mode"). The OncoTagger export importer
([`src/pipeline/oncotagger_import.py`](../src/pipeline/oncotagger_import.py)) currently writes
`"unknown"` for all six fields because the export has none of them.

### `decisions` (rule-based only)

| Field | Type | Notes |
|---|---|---|
| `bucket.value` | `I` \| `II` \| `III` \| `IV` | I: drug target with a phase ≥2 trial or FDA label/CDx. II: biomarker with ≥1 clinical trial or ≥5 large observational studies. III: functional/model evidence or ≥2 relevant cancer abstracts. IV: none of these. |
| `bucket.rule` | string | The rule that set the bucket, as text. |
| `bucket.rule_id` | string? | Stable rule identifier, if the producer has one. |
| `bucket.subtypes` | string[] | Producer subtypes. Informational, except that ACGC routes OncoTagger records by their exact class, `[headline]` (README "Using OncoTagger records in assessment mode"). |
| `bucket.supporting_ids` | EvidenceId[] | |
| `cancer_relevant` | bool | **Must equal `bucket.value != "IV"`.** The validator enforces this. |
| `actionable.value` | bool \| null | **Required key.** `null` means "not decided", never "false". |
| `actionable.rule`, `actionable.supporting_ids` | | |
| `cancer_type_vocabulary` | string | Default `oncotree_level1`. |
| `levels[]` | LevelDecision[] | The **highest** level per category per cancer type, so each `(cancer_type, category)` pair appears at most once. A gene-wide level (`cancer_type: null`) counts as its own pair. |

`LevelDecision` = `{cancer_type, category, level, rule?, supporting_ids (≥1)}`. `cancer_type` is a
code in `cancer_type_vocabulary`, or `null` for a **gene-wide** level the producer does not tie to
a cancer type (the key is still required). `level` must
belong to its category's ladder (highest first):

| `category` | Ladder |
|---|---|
| `sensitivity` | `1`, `2`, `3A`, `3B`, `4` |
| `resistance` | `R1`, `R2` |
| `diagnostic` | `Dx1`, `Dx2`, `Dx3` |
| `prognostic` | `Px1`, `Px2`, `Px3` |
| `functional` | `F1`, `F2`, `F3` |

### `EvidenceId`

`{"type": <type>, "id": <string>}`

| `type` | `id` |
|---|---|
| `pmid` | Digits only (`"25079552"`). No `PMID:` prefix. |
| `nct` | `NCT` followed by 8 digits. |
| `fda` | Producer-stable ID for an FDA drug label or FDA table entry (label set ID or application number; PGx table rows as `pgx:<drug>`). |
| `cdx` | FDA companion-diagnostic listing ID. |
| `url` | Absolute `http(s)` URL for any other source. |

### `flagged_calls`

`{name, value, reason: "uses_background_knowledge", consumed: false}`. Producers may include these
for transparency. `consumed` can only be `false`, and consumers must ignore `value`.

### Runtime-only rules

The JSON Schema encodes the typed-ID patterns, the level ladders, `cancer_relevant == (bucket != IV)`,
numeric PMID lists, and "no change entries without a `previous_assessment_id`". These rules cannot
be expressed in JSON Schema, so only the Pydantic model and the ACGC loader enforce them:

- `decisions.levels` must not list the same `(cancer_type, category)` pair twice. Give only the
  highest level for each pair.
- `change.previous_assessment_id` must not be the record's own ID.
- `produced_at` must carry a timezone offset. The schema declares `format: date-time`, but most
  validators treat `format` as an annotation only.
- File-level rules: one record per gene (per HGNC ID, or per symbol when `hgnc_id` is null), unique
  `assessment_id`s, and one `schema_version` per file. A file that breaks any rule is rejected
  whole.

### `change`

| Field | Notes |
|---|---|
| `previous_assessment_id` | The record this one supersedes. Null for a gene's first assessment. |
| `new_pmids_since_previous` | PMIDs considered now that were not considered before. |
| `changes[]` | `{field, previous, current}` with dotted paths, for example `decisions.bucket.value`. |

## Mapping from OncoTagger (`triage_tagging_pipeline`, commit `159340c`)

Per-gene JSON written by `src/ota/triage/run.py::run_gene`:

| This format | OncoTagger field today | Status |
|---|---|---|
| `gene.symbol`, `gene.hgnc_id` | `gene`, `hgnc_id` | ✅ |
| `gene.aliases_searched` | `retrieval.aliases` | ✅ |
| `provenance.run_id` | `run_id` | ✅ |
| `provenance.model` | `model_id` | ✅ |
| `provenance.produced_at` | — | ❌ missing |
| `provenance.code_version` | — | ❌ missing |
| `provenance.prompt_versions` | — (only the prompt file names in `RELEASE_MANIFEST.txt`) | ❌ missing |
| `provenance.config_version` | — (`config/default.yaml` plus `--set` overrides, not hashed) | ❌ missing |
| `provenance.blinding_mode` | run config `run.blinded` (`yes`/`oncokb`/`no` → `all_curated_blinded`/`oncokb_blinded`/`unblinded`), not in the gene record | ❌ missing from the record |
| `provenance.literature_cutoff_date` | — | ❌ missing |
| `provenance.pmids_considered` | `items.abstracts[].pmid` | derivable |
| `decisions.bucket` | `classes/triage.tsv` `headline` (authoritative) → `value`; `bucket.subtypes` is exactly `[headline]`; `four_class.{class, rule, basis}` | ✅ (the `basis` IDs must be re-typed, see below) |
| `decisions.actionable` | — | ❌ missing (no explicit field) |
| `decisions.levels` | `per_cancer_type_level1` (levels per OncoTree L1 code, **without IDs**). `levels.basis` (IDs per level, **without cancer type**). `levels.basis_detail[level][].cancer_types` (only the first 2, free text). The `levels` block's `highest_*_level` / `functional_level` → gene-wide levels (`cancer_type: null`) | ⚠️ the per-(cancer type, level) evidence IDs cannot be rebuilt reliably |
| `flagged_calls` | tag pipeline `final` / arbiter outputs (`src/ota/tags/`) | include only as flagged |
| `change` | — | ❌ missing |
| (do not export) | `features`, `source_scores`, within-bucket and composite scores | These are within-run percentiles, so they are not comparable across runs. |

How OncoTagger IDs map to evidence types (`src/ota/triage/claims.py`, `levels.py`, `buckets.py`):
`PMID:<n>` → `pmid`; `NCT:<id>` → `nct`; `FDA:<drug>` → `fda` (needs a stable label ID instead of a
drug name); `FDAPGX:<drug>` → `fda` as `pgx:<drug>`; FDA CDx table rows → `cdx`; web items → `url`;
`GL:<source>:<id>` (guideline adapters, currently disabled) → not representable yet (open question).

Note: `buckets.apply_curated_floor` can raise a bucket from curated databases in unblinded runs, and
records `class_before_curated_floor` when it does. At `159340c` nothing calls it, but any export
from a run that is not `all_curated_blinded` must state this.

What OncoTagger needs to add is listed in [oncotagger-export-request.md](oncotagger-export-request.md).

## How ACGC consumes it (assessment mode)

Assessment mode is off by default. It is controlled by these settings (environment variables):

| Setting | Default | Meaning |
|---|---|---|
| `ASSESSMENT_MODE_ENABLED` | `false` | Master switch. When off, ACGC imports no assessment code, reads no file, creates no table, and its API schema and output are identical to before. |
| `ASSESSMENT_MODE_FILE` | `""` | Path to the versioned `.jsonl` / `.jsonl.gz` / `.parquet` file. |
| `ASSESSMENT_MODE_SOURCE` | `file` | `file` reads `ASSESSMENT_MODE_FILE`. `mysql` reads the `gene_assessments` table filled by the OncoTagger importer (README "OncoTagger import"); if the table is unreachable, empty or invalid, it falls back to `ASSESSMENT_MODE_FILE` when set, with a run warning. A run reads and validates only its own genes' records. |
| `ASSESSMENT_MODE_DB_PRODUCER` | `oncotagger` | With `mysql`: whose rows are read (one producer per run, so file-level rules still hold). |
| `ASSESSMENT_MODE_RATIONALE_MODEL` | Haiku | Model that writes the rationale and summary. |
| `ASSESSMENT_MODE_MAX_PAPERS` | `15` | Maximum number of supporting PMIDs fetched and shown to the model. |
| `ASSESSMENT_MODE_REQUIRE_FULL_BLINDING` | `true` | Ignore records whose `blinding_mode` is not `all_curated_blinded`. |
| `ASSESSMENT_MODE_ALLOW_SYNTHETIC` | `false` | Ignore `synthetic: true` records (test fixtures) unless this is set. |

A file that cannot be read or validated is rejected whole (for example a truncated gzip, a Parquet
file without `record_json`, or an invalid record). Every gene then goes through the normal pipeline,
and the run carries a warning.

OncoTagger records, from a file or MySQL, are first routed by their exact class: strong classes
follow the steps below, middle classes only contribute papers to the normal pipeline, and weak or
unknown classes are ignored (README, "Using OncoTagger records in assessment mode"). Other
producers' usable records always follow the steps below.

For a gene that has a usable record, in either annotation mode:

1. ACGC skips Tier 1/Tier 2 retrieval, ranking, LLM paper selection, its own verdict and Opus
   escalation.
2. ACGC fetches the supporting PMIDs in decision order: bucket, actionability, then levels strongest
   first, then any other PMID the producer considered. At most `ASSESSMENT_MODE_MAX_PAPERS` are kept
   (core mode: at most `min(ASSESSMENT_MODE_MAX_PAPERS, CORE_SYNTHESIS_MAX_PAPERS)`).
   The fetch uses ACGC's NCBI batch efetch in **strict** mode:
   - Well-formed responses are shared with normal mode's Redis cache.
   - A malformed response, or a well-formed document that is not a `PubmedArticleSet` of
     `PubmedArticle` / `PubmedBookArticle` / `DeleteCitation` elements (for example an HTML error
     page served with HTTP 200), is a fetch failure, not "no articles", and is never cached.
   - An empty cache **hit** is re-checked against PubMed (it may be a lenient caller's malformed
     response); a fresh empty response from a cache miss is already validated.
   - PMIDs that PubMed does not return, or that are retracted, are **dropped and reported**. They
     are never trusted.
3. One rationale call writes the rationale and summary over the fetched records. Full mode uses the
   full prompt and tool; core mode uses a compact prompt and tool (one-sentence rationale, 1-2
   sentence summary, no quotes/pathways/class), core token budget and abstract truncation, and
   produces the core output shape (no evidence cards). Both prompts, and the tool's `gene_summary`
   description, require inline citations **only** as `[PMID:n]` or `[PMID:n, PMID:m]`. Its output is
   validated first, against the
   fields the selected mode's tool offers: anything else (for example `supporting_quotes`,
   `signaling_pathways` or `gene_class` in core mode) is dropped, never used, and listed in
   `external_assessment.dropped_output_fields`. Dropping rather than failing keeps a usable core
   rationale; the required fields are still validated in full.
   - **Citations:** structured citations go through ACGC's normal citation checker, with the fetched
     records as the retrieved set. There is no bypass, so identity and ambiguity filtering still
     apply.
   - **Prose:** PMID *citations* written in the rationale, summary or other text fields that did
     not survive the checker are removed, and listed in `removed_inline_pmids` with an
     `unverified_inline_pmids_removed` flag. This is a safety net behind the prompt's format. Only
     explicit citation syntax is touched, by fixed rules. Separators are `,` `;` `and` `, and` `or`
     `, or` `&` `/`, with optional whitespace.
     - A **citation group** is a parenthesised or bracketed span that starts with a PMID label and
       holds only PMIDs and separators (`[PMID:1, PMID:2]`, `(PMID 1; 2, 3)`,
       `(PMIDs 1, 2, and 3)`). Every number in it is a PMID, whatever its length; unverified ones
       are removed. A rebuilt `[PMID:n]` group keeps that style.
     - A **singular** label in free prose (`PMID 1`, `PMID:1`, `PMID #1`, `PMID=1`, `PMID-1`,
       `PMID no. 1`) covers only the next number, which is removed if unverified. A further number
       counts only with its own label.
     - The ID in a PubMed link (`pubmed.ncbi.nlm.nih.gov/<id>`, `www.ncbi.nlm.nih.gov/pubmed/<id>`)
       is removed if unverified.
     - A **plural** list in free prose (`PMIDs` followed by every number joined by separators) is
       **never edited**, because where it ends is ambiguous ("Across PMIDs 1234567 and 2222222, 30
       patients responded."). If any number in it is a *known-unverified* PMID (a supplied PMID that
       was dropped, or one the model cited, in this or the earlier attempt, that the checker
       rejected, unless the current attempt's checker verifies it), the output is a
       citation-format violation: the model is retried **once** with a short correction asking for
       `[PMID:n]`. If the retry still violates, the result is incomplete with `rationale_status`
       `citation_format_violation` (see 6). A list of only verified or unknown numbers is left as
       written. `rationale_attempts` records the number of model calls.

     Any other number is prose and is never removed, even when it equals a rejected PMID ("a cohort
     of 90000019 patients", "PMID 1234567 and 1000000 records", "in 2019" keep their numbers).
   - If removing citations leaves the rationale or summary empty or without prose, the result is
     `rationale_invalid` (see 6). An optional field that was only citations is dropped.
4. `cancer_associated` is set from `cancer_relevant`. The bucket, levels, `actionable` and
   provenance are carried unchanged in `GeneAnnotation.external_assessment`. They are not mapped onto
   ACGC's own categories, and ACGC's `clinical_actionability` stays ACGC's own assessment.
5. When ACGC's own reading of the abstracts disagrees with the external verdict (for a
   cancer-relevant verdict: the model judges the abstracts do not support it, or no supplied PMID
   survives the citation check; for bucket IV: the model reads them as supporting a cancer
   association), ACGC sets `external_assessment.disagreement = true`, lists the reasons and adds an
   `assessment_disagreement` quality flag. It never overrides the verdict silently. Disagreement
   follows ACGC's reading alone; when that reading finds a cancer association but none of its
   citations was verified, `acgc_association_unverified` is set (with a quality flag of the same
   name) in addition, never instead.
6. If the PMID fetch fails, the model call fails, the model returns empty or malformed output, or
   it keeps listing unverified PMIDs as free text after a retry, the result still carries the
   external verdict and provenance, but it is explicitly incomplete:
   - `external_assessment.rationale_status` is `pmid_fetch_failed`, `rationale_failed`,
     `rationale_invalid` or `citation_format_violation`;
   - it has an `assessment_rationale_incomplete` critical flag and an `error` asking for a retry;
   - it is **never cached**.
7. Complete results are cached in a separate `assessment_gene_annotations` table. The key is
   everything that changes the result:
   - gene;
   - `assessment_id`, compared exactly, so IDs that differ only in case are different;
   - the **effective** rationale model, meaning the model that actually serves the call after any
     Bedrock mapping;
   - the prompt identity `<version>+<fingerprint>`: the per-mode prompt version
     (`assessment-rationale-v5`, `assessment-rationale-core-v5`) plus a 12-hex hash of the system
     prompt, tool definition, token budget and abstract truncation. Core and full results never
     share a row, and changing `CORE_SYNTHESIS_MAX_TOKENS` or `CORE_SYNTHESIS_ABSTRACT_CHARS` never
     reuses an old one. Both parts are also in each result's provenance
     (`external_assessment.rationale_prompt_version`, `rationale_prompt_fingerprint`);
   - the normalized tumor type;
   - the effective paper cap.

   Rows never collide with normal-mode cache rows.

### Cache of evidence-tier genes

A gene that only got papers from OncoTagger is cached too, in the same table and never in the
normal cache. Its `assessment_id` column holds `evidence/<content>/<fusions>`, which no assessment ID can be. The
key is:

- gene, normalized tumor type, annotation mode and `ASSESSMENT_MODE_MAX_PAPERS`;
- the gene's fusions in the run, exactly as submitted and in order, or `gene-only`: they reach the
  searches, the ranking and the prompts. The list itself is not stored; a hit shows its own run's;
- the HGNC identity text given to the models;
- the record's **content**: producer, HGNC ID, exact class and supporting PMIDs in order. The export
  ID and date, `assessment_id` and `central_score` are left out: they change with every export, so a
  new export recomputes only the genes whose record changed;
- a hash of ACGC's own pipeline: the effective synthesis, selection and retrieval models, their system
  prompts and tools, and the paper limits, escalation and ranking settings, plus the abstract-distillation
  model, prompt and tool when that is enabled. A code change that alters
  results without changing any of these must bump `EVIDENCE_CACHE_VERSION`
  (`src/pipeline/oncotagger_evidence_cache.py`).

Age windows, the check for new PubMed papers and the retraction check are the normal cache's; the
retraction check includes OncoTagger's papers. A request with `skip_literature_for_oncokb` never gets
a stored result for a gene in OncoKB: it gets the shortcut, which is not stored. If OncoKB cannot be
checked, a stored result is still served; if the gene is no longer in OncoKB but its stored result says
it is, the result is recomputed and replaced (`oncokb_membership_changed`). A result is not stored (`cache_status` `bypassed`) when
the normal cache would refuse it, when the synthesis is empty (`synthesis_empty`), or when a paper of
OncoTagger's could not be obtained for any reason but a retraction (`oncotagger_papers_incomplete`).

`external_assessment` also carries `headline_class` (the exact OncoTagger class, or `null`; never
derived from the bucket) and `papers` (the fetched PMIDs with their titles). Its presence means the
verdict was reused. A gene that only got papers (the evidence tier) has `external_evidence` instead:
`producer`, `tried_pmids`, `papers`, `dropped_pmids`, `error` and `papers_in_pool`, which is `false`
when ACGC finished the gene without them (for example the OncoKB shortcut). It carries no class.

A paper found retracted later is removed from `papers` and `fetched_pmids` and listed in
`dropped_pmids` as `retracted`; `supplied_pmids` / `tried_pmids` still list what was requested.

Both fields appear only on assessment-mode results. To keep the API contract identical whether
assessment mode is on or off, they are left out of the OpenAPI schema. Their shapes are published in
[`docs/schemas/external-assessment.schema.json`](schemas/external-assessment.schema.json) and
[`docs/schemas/external-evidence.schema.json`](schemas/external-evidence.schema.json).

Lazy enrichment (`POST /v1/annotate/enrichment/jobs`) only fills the missing fields of a reused
verdict, from the same papers; nothing already there is replaced. For both kinds of gene it fetches
OncoTagger's papers again: one that is now retracted is removed as above, and if any other is missing
the job fails, the annotation stays as it was and it can be retried. The job status also carries
`retracted_pmids` (`{gene: [pmid]}`): every paper confirmed as retracted for that gene, whether it was
OncoTagger's, ACGC's own or a curator's. It is left out when there is none. A failed lookup confirms
nothing, so it removes nothing. A client that keeps an annotation across responses should remove these
papers from everything it shows. If the annotation sent carries
curated content, send the optional `run_id` of its saved run too, so the job can go back to the
original. Without it the curated sections stay as sent, still marked as curated.

Genes without a usable record go through the normal pipeline unchanged.

### Benchmark

```
# Free: holdout coverage, each gene's route and the planned paid calls, then exit
python -m benchmarks.run_benchmark --assessment-file <file> --assessment-preflight
# Paid: the three arms
python -m benchmarks.run_benchmark --assessment-file <file> --no-judge --output assessment_arms.json
```

The preflight resolves genes over the network (HGNC/Ensembl/NCBI) but makes no LLM call. It exits 1
if the arms would not run. Without `--no-judge` its plan includes the judge calls, as the run would.

This runs ACGC's holdout in three arms: normal, routed assessment mode with the Haiku rationale
model, and routed assessment mode with the Opus rationale model. "Routed" means OncoTagger records go
through the same class policy as in production. Each holdout gene's OncoTagger class and route are in
`gene_routes` and, with the `route_taken` read from each arm's own output, in `per_gene_report`:

| Route | Meaning in the assessment arms |
|---|---|
| `verdict_reuse` | The verdict is adopted; the arm's model writes the rationale |
| `evidence_only` | The normal pipeline decides, with OncoTagger's papers as extra candidates |
| `ignored` | Weak or unknown class, score filter or blinding (see `reason`): normal pipeline |
| `not_in_export` | No record for the gene: normal pipeline |

Every arm, the normal one included, is scored overall and per route on the same genes (`by_route`), so
genes that simply ran the normal pipeline do not blur the comparison. A route can be very small, so
each `by_route` result gives `cancer_associated.comparable_pairs` (genes with both a prediction and a
gold label), and a metric those pairs cannot measure is `null` (printed `n/a`), not 0: accuracy without
a pair, kappa when their gold labels are all one class. The overall metrics keep their 0.0 convention. Only `verdict_reuse` genes can
differ between Haiku and Opus by design. `route_mismatches` lists genes that did not follow their
planned route.

An `evidence_only` gene is only influenced by OncoTagger if at least one of its papers joined the
candidate papers and ACGC's own search had not already found it. `per_gene_report` gives its
`route_taken` (`evidence_only` with such new papers, `evidence_no_papers` without, `annotation_failed`
if the annotation is an error), `candidate_papers`,
`oncotagger_papers_added` (new ones only), `oncotagger_papers_already_retrieved` (found by ACGC's own
search too), `oncotagger_papers_cited` (of the new ones) and `evidence_outcome`: `papers_added`,
`papers_already_retrieved` (no new one), `papers_not_used` (fetched, but the gene was finished before
they were added, e.g. by `skip_literature_for_oncokb`), `no_papers_listed`, `no_usable_papers` or
`fetch_failed`. These always repeat the gene's flag; whether the annotation failed is the separate
`annotation_failed` field. `evidence_without_papers` maps each gene that got none to the reason,
`evidence_annotation_failed` lists the failed genes (in neither the "with" nor the "without" list),
and `evidence_fetch_failed` every gene with that outcome. `by_route.evidence_only` lists the genes
with papers, without papers and failed. Timings
the run did not record are `null` (printed `n/a`), not 0.

The preflight's `planned_llm_calls` counts, per arm, the first call of each step (rationale, synthesis,
judge) for every gene that can reach it. Calls known to be skipped are left out and listed under
`skipped`: the rationale of a reused verdict whose record names no paper, and the judge for a holdout
gene without a reference summary. The counts are upper bounds on first calls (`upper_bounds` says why
each can be lower, e.g. PubMed returning none of the papers), not a spending cap: escalations and
retries can add calls.

Results are labelled **exploratory**: OncoTagger's export does not record its blinding mode. The
assessment arms set `ASSESSMENT_MODE_ALLOW_UNKNOWN_BLINDING_PRODUCERS` to include `oncotagger` for
their own run only (a context-local override, so a pipeline run overlapping it in the same process
does not see it), and say so in the report (`blinding`) and the printed output. The service default
stays empty. The arms always read the given file, whatever `ASSESSMENT_MODE_SOURCE` is.

It reports latency next to ACGC's metrics and records
each arm's effective model and the export's holdout coverage. `--mode core` is honoured: every arm
runs core mode. Every arm is scored with the holdout-symbol → resolved-symbol map from the same
resolution, so a renamed gene, annotated under its current symbol, is matched instead of scored as
missing.

It refuses these before running anything:

- an export that does not load and validate, has no usable record (with the arms' blinding and
  synthetic settings), or has a malformed scores sidecar or no score for any
  evidence-class record while `ONCOTAGGER_EVIDENCE_MIN_SCORE` is set
- an export with no `verdict_reuse` holdout gene: neither model would write anything, so the Haiku and
  Opus arms would be the same run. Coverage is computed the way
  the run matches genes: the holdout fusions go through the pipeline's own resolver, and each
  resolved gene through the runtime lookup (HGNC ID first, then canonical symbol, refusing an HGNC
  conflict). So a searched alias alone does not count, and a renamed gene with a matching HGNC ID
  does. Resolution needs HGNC/Ensembl/NCBI; if it fails, the run stops and says so
- an `assessment-haiku` arm not served by a Haiku model, or an `assessment-opus` arm not served by
  an Opus model, judged on the effective (post-Bedrock) model ID; an ID whose family cannot be
  told is refused too
- `--local` (local CLI backends ignore the requested model)
- `--results`, `--results-csv` or `--route local`

Each arm reports `assessed_genes` (an external verdict was attached) and `completed_rationales`
(the model wrote a rationale that was used) separately, with the incomplete ones counted by status.
They are counted on the **scored holdout predictions**, the same aligned predictions the metrics
use, so an unscored fusion partner (PFKL in PFKL::AIRE) never counts. Counts over every annotation
the run produced are reported separately as `pipeline_wide`, for information only.
After the run, each assessment arm must have `assessed_genes > 0` and `completed_rationales > 0`,
because an arm whose every fetch or model call failed never measured its model. If either check
fails, the report is marked invalid (`valid: false`, `invalid_reasons`) and the remaining
arms are not run. The command writes `--output` but prints no comparison, and exits 1.

The standalone benchmark (without `--assessment-file`) always forces assessment mode off, so it
stays the independent baseline.
