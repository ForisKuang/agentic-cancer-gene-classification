# Request to the OncoTagger team: exporting gene assessments for ACGC

**From:** ACGC (agentic-cancer-gene-classification)
**About:** OncoTagger `triage_tagging_pipeline/`, reviewed at commit `159340c` on GitHub
(`tommyfuu/OncoTagger`; the `restructure-deprecated` branch is no longer listed on the remote, but
the commit can still be fetched)
**Target format:** [`gene-assessment/1`](gene-assessment-format.md)
([JSON Schema](schemas/gene-assessment.schema.json))

## Why

For any gene OncoTagger has already triaged, ACGC can reuse OncoTagger's **rule-based** verdict and
supporting PMIDs and only write the curator-facing rationale (assessment mode). That removes
duplicated retrieval and classification, which takes about 16 s per gene in ACGC. This is built and
switched off by default. To turn it on we need real OncoTagger exports in the format above. Data
flows one way only: nothing ACGC produces goes back into OncoTagger.

All references below are to `triage_tagging_pipeline/` at `159340c`.

## 1. Provenance fields (required)

Today `run.py::run_gene` writes `gene`, `hgnc_id`, `run_id`, `model_id` and `vocabulary`. Please
add these fields to every exported record:

| Field | What we need | Notes |
|---|---|---|
| `produced_at` | ISO 8601 timestamp with timezone, per gene | No timestamp is written today. |
| `code_version` | Git commit SHA (or release tag) of the code that ran | Write it from `git rev-parse HEAD` at run start. Refuse to run, or mark the run `-dirty`, if the working tree has uncommitted changes. |
| `prompt_versions` | `{prompt name: version or content hash}` for every prompt that ran (for example `s1_abstract_v3_system`, `s1_quality_v2_user`, `s1_trial_v1`) | The version is only in the file name today. A SHA-256 of the rendered template is ideal. |
| `config_version` | Hash of the **effective** config (`config/default.yaml` plus `--set` overrides) | Overrides through `--set a.b=value` currently leave no trace in the gene record. |
| `blinding_mode` | `run.blinded` (`yes` / `oncokb` / `no`), in **every** record | We map these to `all_curated_blinded` / `oncokb_blinded` / `unblinded`. By default ACGC only accepts `yes`. |
| `literature_cutoff_date` | Last date the PubMed / ClinicalTrials.gov / openFDA retrieval covered | No date bound is recorded. Without it we cannot tell which newer PMIDs a record could not have seen. |
| `pmids_considered` | Every PMID read for the gene, including the S2 second-pass abstracts (`retrieved_by: "s2:..."`) | This can be derived from `items.abstracts[].pmid`, but please export it directly so we do not have to ship `items`. |
| `aliases_searched` | `retrieval.aliases` | Already present. Only the export needs to change. |

## 2. Explicit `actionable` (required key)

No field says whether a gene is actionable. Bucket I comes close but is not the same thing (for
example, a bucket II predictive biomarker can be actionable). Please emit
`decisions.actionable = {value, rule, supporting_ids}` from a **fixed rule** that you define and
version, for example "highest sensitive level ≤ 2 or R1 in any cancer type". `value: null` is
allowed and means "not decided". Please do not derive it from the tag pipeline's
`precision_target` final call (see §5).

## 3. Levels per cancer type, each with its own evidence IDs

The format asks for the **highest level per category per cancer type, each with its IDs**. Today:

- `per_cancer_type_level1` gives `{OncoTree L1 code: [levels]}` with **no IDs**.
- `levels.basis` gives `{level: [ids]}` with **no cancer type**.
- `levels.basis_detail[level][]` keeps only the first 2 `cancer_types` per source, as free text
  (`c.cancer_types[:2]`), so we cannot rebuild the pairs reliably.

Please export, per `(OncoTree L1 code, category)`, the highest level and the source IDs that awarded
it in that cancer type, using the harmonized codes from `harmonize_per_cancer_type`. Categories are
sensitivity (`1/2/3A/3B/4`), resistance (`R1/R2`), diagnostic (`Dx1-3`), prognostic (`Px1-3`) and
functional (`F1-F3`). `F` is gene-level today (`basis["F1"]` and similar), so please either give it a
cancer type or use a pan-cancer code that you document.

Should the export use the inclusive levels or the `strict` (alteration-only) view? We would like
both, or a documented choice of one.

## 4. Stable, typed evidence IDs

| OncoTagger ID today | Problem | Request |
|---|---|---|
| `PMID:<n>` | none | export as `{"type": "pmid", "id": "<n>"}` |
| `NCT:<id>` | none | `{"type": "nct", "id": "NCT…"}` |
| `FDA:<drug name>` (`claims.py`) | a drug name is not a stable label ID | use the openFDA label `set_id` (or application number) as `fda` |
| `FDAPGX:<drug>` | table row keyed by drug name | `fda` with `pgx:<drug>` is acceptable, but a stable table version would help |
| `CDX:<diagnostic>\|<approval>` (`fda_tables.py`) | built from display names | use the FDA CDx list's PMA/510(k)/HDE number as `cdx` |
| web items | | absolute URL as `url` |
| `GL:<source>:<id>` (guideline adapters, NCCN currently disabled) | no type in our format | tell us whether guideline items will ever be exported, so we can add a type |

## 5. Keep background-knowledge calls out of decisions

These use the model's background knowledge, which partly reflects OncoKB (ACGC's evaluation
reference). ACGC will **not** use them:

- `zero_shot_tags` (`src/ota/tags/zero_shot.py`, which says it is "not evidence")
- `arbitration` (`src/ota/tags/arbiter.py`, where "background knowledge is allowed")
- the tag final calls chosen by `final.py` whenever the source is `zero_shot` or `arbitrated`

If you export any of them, put them only under `flagged_calls` with
`reason: "uses_background_knowledge"`. Never let them feed `bucket`, `actionable` or `levels`.

Also confirm that `buckets.apply_curated_floor` (which raises buckets from curated databases) is
**never** applied to an exported run. At `159340c` nothing calls it. If it ever runs, the record
must not claim `blinding_mode: yes`.

## 6. Scores

The within-bucket and composite scores are percentiles **within one run** (README: "rank-normalised
within the bucket… rank-normalised a second time"), so they cannot be compared across runs or
releases. ACGC will not use them. Please leave them out of the assessment export.

If you want to share a score that means the same thing in every run, export the raw per-gene
features from `S.gene_features` (`quality_depth`, `breadth`, `corroboration`, `momentum`) with their
formula version, not their ranks. This is optional and the current format has no field for it. Tell
us if you want one.

## 7. Change tracking

For each re-run gene, please include:

- `previous_assessment_id`: the record it replaces
- `new_pmids_since_previous`
- `changes[]` as `{field, previous, current}` (at least bucket, cancer_relevant, actionable and
  levels)

`assessment_id` must be immutable and unique, for example `oncotagger:<run_id>:<HGNC ID>`.

## 8. A published, versioned export location

Run outputs currently live only on your cluster (`runs/<run_id>/genes/*.json`). Please publish each
release:

- as one file of `gene-assessment/1` records (JSONL, or Parquet with a `record_json` column), one
  record per gene, named with the run ID, and never overwritten;
- with a SHA-256 checksum and the run's `code_version` and `config_version`;
- somewhere ACGC can read with access control, for example a GitHub release asset on a private repo,
  an S3 prefix or an MSK share. Tell us which.

Coverage today is about 1,450 genes. Please also publish the gene list so we know which genes are
eligible for assessment mode.

## 9. Files referenced but missing from the repository

These are referenced at `159340c` but not in the repo:

| Referenced in | Missing |
|---|---|
| `RELEASE_MANIFEST.txt` ("Used by scripts/export_release.sh") | `scripts/export_release.sh` (the release export script) |
| `src/ota/blinding.py` ("enforced by tests/test_blinding.py") | `tests/test_blinding.py`. `tests/test_score.py` has two blinding tests, but no test enforces the import rule. |
| `src/ota/blinding.py` `ALLOWED_REFERENCE_READERS` | `src/ota/reference/`, `src/ota/eval/`, `scripts/build_gene_registry.py`, `scripts/fetch_references.py` |
| `src/ota/tags/final.py`, `zero_shot.py` | `scripts/validation/eval_arbitration.py`, `scripts/validation/eval_zero_shot.py` |
| `README.md` | `runs/gene_sets/qc_oncokb.tsv` (91-gene QC set). The README lists it as data, but the QC results we would compare against are also not published. |

The export script and the blinding test matter most to us. Together they would show that a
published file came from a blinded run of a known commit.

## What ACGC does in the meantime

- The format, the loader and assessment mode are built and tested only against **synthetic**
  fixtures (`tests/fixtures/assessment_mode/`, marked `synthetic: true`, invented genes and PMIDs).
- Records without a valid provenance block fail validation. Records that are not
  `all_curated_blinded` are ignored by default.
- When a real export exists, we will run
  `python -m benchmarks.run_benchmark --assessment-file <export> --no-judge` to compare normal mode,
  assessment mode with Haiku and assessment mode with Opus on ACGC's 22-gene curator holdout. Most of
  those genes are not in OncoKB. Any holdout gene OncoTagger has not assessed falls back to normal
  mode, so the overlap between your gene list and our holdout determines how informative that
  comparison is.
