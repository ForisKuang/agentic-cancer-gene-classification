# RNA sample analysis

`src/expression_context/sample_analysis/` turns an uploaded sample run (gene-level TPM and a
declared cancer type) into one versioned JSON result: where the sample sits among the TCGA
cohorts, how unusual each gene is, what its lineage markers show, and at most 15 ranked
genes. It produces data only; nothing renders it yet. Uploading is described in
`expression-context.md`, the reference in `expression_stats/docs/sample-reference.md`, targets and
markers in `rna-adc-knowledge.md`.

**It is a research aid. The lineage results are marker-program evidence, not a diagnosis, and they and
the ranking weights are uncalibrated heuristics.**

## Reference bundle

| Env var | Default | |
| --- | --- | --- |
| `EXPRESSION_CONTEXT_SAMPLES_REFERENCE_DIR` | unset | Local directory of a `sample_reference` bundle. The app never downloads one. |
| `EXPRESSION_CONTEXT_SAMPLES_ANALYSIS_CONCURRENCY` | `1` | Analyses at once **per process** (1-8). With N replicas, up to N times as many run. |

The bundle is verified and loaded once per process, in a thread, when the app starts: `bundle_id`,
file sizes and SHA-256, array layouts, units, no pickles (the checks of the producer's
`bundle.verify`, applied to the same bytes that are loaded). Digests only show that the bytes are the
published ones, so the numbers are checked too: statistics finite for every cohort with samples (`sd` from
two samples on), quantiles ordered, projection finite, normalisation constants and coverage limits in range.
The outcome is kept until restart. A rejection is logged without quoting the files, names of unexpected arrays
included.
Unset or invalid: the app starts, uploads work, runs stay `uploaded`, and the API answers
`reference_unavailable`.

**Setting the directory for the first time backfills**: every existing `uploaded` run is analyzed, oldest
first, not only new uploads. Runs that are `done` are not redone when the bundle, knowledge base or config
changes; re-run them through the API.

`placement.py` is a port of the producer's NumPy code; a parity test in `tests/` compares the two.

## API

Same rules as the other sample routes (signed-in curator or admin, owner or admin, otherwise 404;
same-origin writes; `no-store`).

| | |
| --- | --- |
| `GET /v1/expression-context/samples/{run_id}/analysis` | `{run_id, status, reason, result}`. `result` is set only when `status` is `done`; otherwise `reason` is `{code, message}`. |
| `POST /v1/expression-context/samples/{run_id}/analysis` | Analyze again with the current bundle, knowledge base and config. `202`; `409` while running; `503` without a reference. |

`reason.code`: `reference_unavailable`, `queued`, `analyzing`, `result_missing`, or why it failed:
`unknown_cancer_type`, `unusable_expression`, `file_unreadable`, `file_changed`, `interrupted`,
`internal_error`.

## Running and storage

`uploaded -> analyzing -> done | failed`. Every step is a conditional update of the run's row, so
replicas sharing the table never analyze a run twice.

- **Attempts.** Each attempt has a unique id, stored in `analysis_attempt` while it owns the run. An attempt
  that lost the run can never change its row again.
- **Lease.** While it works, an attempt renews `analysis_lease_at` every 30 seconds, so a slow analysis keeps
  its run. A lease not renewed for more than 5 minutes has lapsed: the attempt can no longer renew or publish,
  and any live process (or the attempt itself, when it finishes) marks the run `failed` (`interrupted`). A
  curator can re-run it. It is not retried automatically, so an input that kills the process cannot do so
  repeatedly. Leases compare the clocks of different hosts, which must agree to well within those 5 minutes.
- **One-hour heartbeat cutoff.** An analysis still running after an hour gets no more heartbeats, so a stuck one
  ends as `failed` once its lease lapses. This is not a hard deadline: the analysis is not stopped, and if it
  finishes before its lease lapses, its result is published as usual.
- **Shutdown.** A process that shuts down normally returns its run to `uploaded`. It does not wait for a result
  file that is still being written; that file is removed when the write completes.
  If the database does not answer within seconds, shutdown goes on without it: the run stays `analyzing` until
  its lease lapses, and a result file that may have been published is kept.
- **Generations.** An attempt writes its own file, `<EXPRESSION_SAMPLES_DIR>/<run_id>/analysis.<attempt>.json`
  (0600), which is never replaced. The update that ends the attempt also names the file in
  `analysis_result`, and readers open only that one. The attempt that wins removes the files of earlier
  attempts; one that lost removes only its own.
- **Queue.** At most 200 run ids wait in memory per process. The `uploaded` rows are the queue that counts:
  whatever does not fit stays there, and is picked up when the memory queue empties and by a sweep every
  minute. A restart loses nothing.

Deleting the run, or its retention expiring, removes its directory with every generation in it. The analysis
never creates that directory: if the run is deleted meanwhile the result is discarded. Logs carry the run id
and error types, never sample ids or values.

## Result (`schema_version` 1)

`models.AnalysisResult` is the contract. `versions` has the bundle id, config version, knowledge
base version and digests, and input digests; `config` repeats every constant used.

**Genes.** `x = log2(TPM+1)` after the bundle's normalisation. `status` is `measured`, `missing` (in
the reference but not in the upload; never treated as zero) or `not_in_reference`. Each measured gene
is compared with the `declared` cohort, with `all_cohorts`, and, only if the sample is discordant,
with the `neighbor_cohort`.

- `z = (x - median) / max(1.4826*MAD, 0.5)`. MAD is near 0 for genes silent in most of a cohort, so
  without the floor any trace of expression would be an extreme outlier. `z_floor_applied` says when
  it was used.
- `percentile` (0-100) is the mid-rank, the mean of P(X < x) and P(X <= x), linear between the stored
  quantiles: steps of 1% for the bundle's panel genes, 5% for the rest (`quantile_grid_points`). A gene
  at zero where every reference sample is zero is at 50, not 100.
- **Several cohorts together** (`pooled: true`; always for `all_cohorts`) are approximated, because the
  bundle stores statistics per cohort only. The percentile is the mean of the per-cohort percentiles
  weighted by cohort size. Median and MAD are those of 200 points drawn from each cohort's quantile
  function, weighted the same way. Large cohorts dominate: this describes the reference set, not
  cancer in general.
- The reference has no subtype labels, so percentiles within a subtype are not available.

**Discordance.** Uses the vote of the sample's nearest reference samples; the t-SNE position is for
display only. A cancer type can cover several cohorts (NSCLC: LUAD and LUSC) and a vote for any of
them agrees. `concordant`: more than half the votes agree. `discordant`: more than half go to one
other cohort. Otherwise `indeterminate`: `weak_vote`, `insufficient_coverage` (the bundle's coverage
gate), or `no_tcga_cohort`.

**Lineage (uncalibrated marker-program evidence, not a diagnosis).** Each group of `lineage_panel` scores the
mean of its measured markers' z, capped at +/-3 and negated for markers expected to be low. Two separate
parts of the result read these scores against different references:

| | `lineage` (deviation) | `expressed_program` |
| --- | --- | --- |
| Question | What sets the sample apart from its declared cohort? | Which program does it express most? |
| z against | the declared cohort (all cohorts if it has none) | all cohorts |
| Outcome (`status`) | `called`, `typical`, `ambiguous`, `insufficient_markers` | `leading`, `unclear` |
| Used for ranking | yes, the only source of `l` | no, descriptive only |

Together they can say "a typical bladder sample, mostly luminal program". Neither overrides the other. They
can differ: a deviation from the cohort can be modest next to the spread over all cohorts, so a called group
need not be the leading program.

- `called`: the top group scores at least 1.0 and leads the next by at least 0.25.
- `typical`: every assessable group scores strictly between -1 and 1. The subtype that makes up most of a
  cohort scores near zero, so its samples are typical, not unclear.
- `ambiguous`: anything else, with `reason` `narrow_margin` or `low_scores_only` (a group is at -1 or less and
  none reaches 1).
- `insufficient_markers`: no group could be assessed (`too_few_markers`), or the knowledge base has none for
  this cancer type (`no_groups`).
- `expressed_program` is a contrast between the declared type's own groups: the top one is `leading` if its
  score is positive and at least 0.25 ahead of the next. Otherwise it is `unclear`: `narrow_margin`,
  `not_elevated`, `single_group` (nothing to contrast), `too_few_markers` or `no_groups`.

A group is assessable with at least 3 measured markers and half of its markers. The others are in
`not_assessable` with their coverage and the markers that were not measured; read `typical` and `leading`
as statements about the assessable groups only. Genomic, non-gene and gene-family markers are in
`skipped_markers`.

Each group has `n_supporting` and `n_strongly_supporting`: markers with z of at least 1 and 2 in the expected
direction. `near_threshold` (per group, and on `lineage` if any group has it) marks a score within 0.1 of the
call threshold on either side. It changes no outcome: a score of 0.99 is not called even with several strong
markers, because there are no labelled cases to justify another cutoff, but the flag and the counts show it.

`runner_up` is the second assessable group whatever its score. `runner_up_credited` says whether its genes
earn ranking credit, which takes a call and a runner-up score at or above `lineage_min_score`.

`cautions` (in both parts) has `program_may_be_shared_with_other_tissue` when the sample is discordant, or when
more than half the votes go to cohorts outside the declared type without one of them having the majority.
Tissues share programs: brain tumours score neuroendocrine against bladder, which is no evidence of a
neuroendocrine bladder cancer.

## How genes are ranked, and how to change it

`S = e * (0.5*o + 0.3*a + 0.2*l)`

| Component | Default calculation |
| --- | --- |
| `o` | `clip(z, 0, 4) / 4`, against the declared cohort, with all cohorts as the fallback if it has none |
| `a` | ADC tier weight. Approved in this cancer 1.0, approved elsewhere 0.8, late stage 0.6, clinical activity 0.4, discontinued/preclinical 0.15, no ADC 0. |
| `l` | 1 for a high-direction marker or target linked to the called group, 0.5 for a gene linked only to the credited runner-up, and 0 otherwise. A runner-up earns credit only when there is a call and its own score reaches `lineage_min_score`. The near-threshold flag is display only. |
| `e` | `sigmoid(log2(TPM+1) - log2(11))`, using normalized TPM |

Sections fill in order. Each gene appears at most once. Within a section, higher scores come first,
then higher `a`, then symbol. Unmeasured fixed genes appear after scored fixed genes.

1. **Fixed** shows up to six cancer-specific genes, including low or unmeasured genes. Bladder
   shows NECTIN4, TACSTD2, ERBB2, ERBB3, EGFR and CD274. CD274 is shown for immunotherapy
   context and retains `a = 0` and the `no_adc` tier. Other cancers use workbook pan targets
   or fall back to their subtype targets. Genes beyond `max_fixed` can compete for the other
   sections if eligible.
2. **Lineage** takes up to four genes with `a > 0`, `l > 0` and declared-cohort `z > 0`.
   Samples without a declared cohort have no lineage section. Linked genes keep their `l`
   credit and can qualify for the outlier section using pooled z.
3. **Actionable outlier** fills the remaining slots up to 15 total with `a > 0` and `z >= 1`,
   in score order. The report can show fewer than 15 genes.

`low` marks TPM below 10 or z of -1 or less. `candidates` records every gene considered,
its score components and its selection or exclusion reason.

| Setting | File | Effect |
| --- | --- | --- |
| Cancer-specific fixed list and rationale | `adc_knowledge/data/fixed_targets.v2.json` | Controls which genes are always shown for an overridden cancer. Symbols must be HGNC approved. |
| `max_fixed`, `max_lineage`, `max_ranked` | `sample_analysis/config.py` | Caps the first two sections and the total display. |
| `lineage_gene_min_z`, `outlier_min_z` | `sample_analysis/config.py` | Sets the strict lineage z cutoff and the inclusive actionable-outlier z cutoff. |
| `lineage_min_markers`, `lineage_min_marker_fraction`, `marker_z_cap`, `lineage_min_score`, `lineage_min_margin` | `sample_analysis/config.py` | Controls which groups can be assessed, how marker scores are capped, and which groups can earn lineage credit. |
| `lineage_called`, `lineage_runner_up`, `lineage_near_threshold` | `sample_analysis/config.py` | Sets each group's ranking credit and the display-only near-threshold window. |
| `weights`, `tier_weights`, `outlier_z_cap`, `expression_midpoint_tpm`, `mad_scale`, `z_scale_floor`, `low_z` | `sample_analysis/config.py` | Sets component weights, z scaling, the expression midpoint, and the low-expression flags. |

Paths in the table are relative to `src/expression_context/`. The fixed-list JSON uses knowledge-base
cancer IDs such as `bladder` as keys. Each value maps HGNC gene symbols to nonempty display
rationales, with at most `max_fixed` genes per cancer ID. Use the ranking version in the filename,
as in `fixed_targets.v2.json` for version 2.

Bump `AnalysisConfig.version` whenever
a setting, fixed list, or ranking rule changes. Stored analyses keep the config, sections, and
reasons recorded at analysis time. Rerun a sample to apply the current ranking.

A cohort the knowledge base does not cover (ACC, MESO, PCPG, THCA, THYM, UCS, UVM) has no fixed or
lineage section, and only tumour-agnostic approvals count as approved in it.

### Evaluating the weights with `rank_eval`

```sh
python -m src.expression_context.sample_analysis.rank_eval grades.json [--penalty 0.1]
```

Compares the default weights with every combination on a 0.05 grid (231), using curator grades:
2 must show, 1 useful, 0 not relevant. Each case is ranked as the report would show it. Leave-one-case-out:
the weights that maximise mean NDCG@15 - penalty * ||w - defaults||^2 on the other cases are scored on the
one left out. It prints NDCG@15 and recall@15 of grade-2 genes, held out and with the defaults. It refuses
fewer than 3 cases and never changes the shipped weights; those are edited in `config.py`, with a new version.

A case takes its candidates from a stored result (`analysis`: the API response or the bare result, relative
to the grades file) or lists them inline. For evaluation, rerun stored results generated with an older
ranking version so they contain the current fixed flags and lineage credits. For an inline case without
a declared cohort, set `has_declared_cohort` to `false`. Use neutral case ids: the report repeats them. Error messages give
positions and field names only, never ids, genes or values. Genes shown but not graded count as 0. Synthetic example:

```json
{
  "schema_version": "1",
  "cases": [
    {"case_id": "case-1", "analysis": "case-1.json", "grades": {"OUTLIER": 2, "TIER": 1}},
    {"case_id": "case-2", "grades": {"DLL3": 2, "MET": 0}, "candidates": [
      {"symbol": "DLL3", "fixed_target": false, "o": 1.0, "a": 0.4, "l": 1.0, "e": 0.95, "z": 6.2},
      {"symbol": "MET", "fixed_target": false, "o": 0.3, "a": 0.8, "l": 0.0, "e": 0.7, "z": 1.2}]},
    {"case_id": "case-3", "grades": {"NECTIN4": 1, "CDH6": 2}, "candidates": [
      {"symbol": "NECTIN4", "fixed_target": true, "o": null, "a": 1.0, "l": 0.0, "e": null, "z": null},
      {"symbol": "CDH6", "fixed_target": false, "o": 0.6, "a": 0.6, "l": 0.0, "e": 0.8, "z": 2.4}]}
  ]
}
```
