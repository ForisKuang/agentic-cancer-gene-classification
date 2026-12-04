# Gene assessment record format (`gene-assessment/1`)

A **gene assessment** is one tool's rule-based verdict about one gene, published so other tools can
reuse it instead of repeating retrieval and classification. The format does not depend on any one
producer. OncoTagger is the first intended producer and ACGC is the first consumer (see
[Assessment mode](#how-acgc-consumes-it-assessment-mode)). A later LRAS `assessments` table is
meant to store these same records.

- Pydantic model: [`src/models/gene_assessment.py`](../src/models/gene_assessment.py)
- JSON Schema (generated from the model, draft 2020-12):
  [`docs/schemas/gene-assessment.schema.json`](schemas/gene-assessment.schema.json).
  `tests/test_gene_assessment_schema.py` fails if the two drift apart.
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
| `produced_at` | ISO 8601 datetime **with offset** | When this record was produced. |
| `code_version` | string | Git commit SHA or release tag of the producer code. |
| `model` | string | LLM used for fact extraction (for example the Bedrock model ID). |
| `prompt_versions` | object, at least 1 entry | Prompt name → version or content hash, for every prompt that ran. |
| `config_version` | string | Hash or tag of the effective rules and thresholds config. |
| `blinding_mode` | `all_curated_blinded` \| `oncokb_blinded` \| `unblinded` | Which curated cancer-gene resources were hidden from the producer. |
| `literature_cutoff_date` | `YYYY-MM-DD` | Latest date the retrieval covered. |
| `pmids_considered` | string[] | Every PMID the producer read for this gene, whether or not it supports a decision. |

### `decisions` (rule-based only)

| Field | Type | Notes |
|---|---|---|
| `bucket.value` | `I` \| `II` \| `III` \| `IV` | I: drug target with a phase ≥2 trial or FDA label/CDx. II: biomarker with ≥1 clinical trial or ≥5 large observational studies. III: functional/model evidence or ≥2 relevant cancer abstracts. IV: none of these. |
| `bucket.rule` | string | The rule that set the bucket, as text. |
| `bucket.rule_id` | string? | Stable rule identifier, if the producer has one. |
| `bucket.subtypes` | string[] | Producer subtypes. Informational only. |
| `bucket.supporting_ids` | EvidenceId[] | |
| `cancer_relevant` | bool | **Must equal `bucket.value != "IV"`.** The validator enforces this. |
| `actionable.value` | bool \| null | **Required key.** `null` means "not decided", never "false". |
| `actionable.rule`, `actionable.supporting_ids` | | |
| `cancer_type_vocabulary` | string | Default `oncotree_level1`. |
| `levels[]` | LevelDecision[] | The **highest** level per category per cancer type, so each `(cancer_type, category)` pair appears at most once. |

`LevelDecision` = `{cancer_type, category, level, rule?, supporting_ids (≥1)}`, where `level` must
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
| `decisions.bucket` | `bucket`, `four_class.{class, rule, class_i_ii_subtypes, class_iii_subtype, basis}` | ✅ (the `basis` IDs must be re-typed, see below) |
| `decisions.actionable` | — | ❌ missing (no explicit field) |
| `decisions.levels` | `per_cancer_type_level1` (levels per OncoTree L1 code, **without IDs**). `levels.basis` (IDs per level, **without cancer type**). `levels.basis_detail[level][].cancer_types` (only the first 2, free text) | ⚠️ the per-(cancer type, level) evidence IDs cannot be rebuilt reliably |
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
| `ASSESSMENT_MODE_ENABLED` | `false` | Master switch. When off, ACGC never reads the file and behaves exactly as before. |
| `ASSESSMENT_MODE_FILE` | `""` | Path to the versioned `.jsonl` / `.jsonl.gz` / `.parquet` file. |
| `ASSESSMENT_MODE_RATIONALE_MODEL` | Haiku | Model that writes the rationale and summary. |
| `ASSESSMENT_MODE_MAX_PAPERS` | `15` | Maximum number of supporting PMIDs fetched and shown to the model. |
| `ASSESSMENT_MODE_REQUIRE_FULL_BLINDING` | `true` | Ignore records whose `blinding_mode` is not `all_curated_blinded`. |
| `ASSESSMENT_MODE_ALLOW_SYNTHETIC` | `false` | Ignore `synthetic: true` records (test fixtures) unless this is set. |

For a gene that has a usable record:

1. ACGC skips Tier 1/Tier 2 retrieval, ranking, LLM paper selection, its own verdict and Opus
   escalation.
2. ACGC fetches the supporting PMIDs (decision order: bucket, actionability, then levels
   strongest first, capped at `ASSESSMENT_MODE_MAX_PAPERS`) with its normal NCBI batch efetch and
   Redis cache. PMIDs that cannot be fetched, are retracted, or have no abstract are **dropped and
   reported**. They are never trusted.
3. The fetched records become the "retrieved set" for ACGC's normal citation checker, with no
   bypass. The rationale model writes the rationale and summary over those records.
4. `cancer_associated` is set from `cancer_relevant`. The bucket, levels, `actionable` and
   provenance are exposed unchanged in a separate `external_assessment` field. They are not mapped
   onto ACGC's own categories, and ACGC's `clinical_actionability` stays ACGC's own assessment.
5. When ACGC's reading of the abstracts disagrees with the external verdict (the model judges they
   do not support it, or no supplied PMID survives the citation check), ACGC sets
   `external_assessment.disagreement = true`, lists the reasons and adds an
   `assessment_disagreement` quality flag. It never overrides the verdict silently.
6. Results are cached in a separate `assessment_gene_annotations` table keyed by gene and
   `assessment_id|rationale_model|prompt_version`, so they never collide with normal-mode cache
   rows.

Genes without a usable record go through the normal pipeline unchanged.
