# RNA sample analysis

`src/expression_context/sample_analysis/` turns an uploaded sample run (gene-level TPM and a
declared cancer type) into one versioned JSON result: where the sample sits among the TCGA
cohorts, how unusual each gene is, which lineage its markers suggest, and at most 15 ranked
genes. It produces data only; nothing renders it yet. Uploading is described in
`expression-context.md`, the reference in `expression_stats/docs/sample-reference.md`, targets and
markers in `rna-adc-knowledge.md`.

**It is a research aid. The lineage call and the ranking weights are uncalibrated heuristics.**

## Reference bundle

| Env var | Default | |
| --- | --- | --- |
| `EXPRESSION_CONTEXT_SAMPLES_REFERENCE_DIR` | unset | Local directory of a `sample_reference` bundle. The app never downloads one. |
| `EXPRESSION_CONTEXT_SAMPLES_ANALYSIS_CONCURRENCY` | `1` | Analyses at once per process (1-8). |

The bundle is verified and loaded once per process, in a thread, when the app starts: `bundle_id`,
file sizes and SHA-256, array layouts, units, no pickles (the checks of the producer's
`bundle.verify`, applied to the same bytes that are loaded). The outcome is kept until restart.
Unset or invalid: the app starts, uploads work, runs stay `uploaded`, and the API answers
`reference_unavailable`. Runs uploaded meanwhile are analyzed once a process starts with a valid
bundle. `placement.py` is a port of the producer's NumPy code; a parity test in `tests/` compares the two.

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
replicas sharing the table never analyze a run twice. A process that shuts down returns its run to
`uploaded`. A process that dies leaves it `analyzing`; after 10 minutes any live process marks it
`failed` (`interrupted`), and a curator can re-run it. It is not retried automatically, so an input
that kills the process cannot do so repeatedly.

The result is `<EXPRESSION_SAMPLES_DIR>/<run_id>/analysis.json` (0600), so deleting the run deletes
it. The analysis never creates that directory: if the run is deleted meanwhile the result is
discarded. Logs carry the run id and error types, never sample ids or values.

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

**Lineage (uncalibrated).** Each group of `lineage_panel` scores the mean of its measured markers' z,
capped at +/-3 and negated for markers expected to be low. A group can be called only with at least 3
measured markers and half of its markers. The top group is called if its score is at least 1.0 and leads
the next by at least 0.25; otherwise the call is `indeterminate`, with the reason. Genomic, non-gene and
gene-family markers are listed in `skipped_markers`. z is relative to the declared cohort, so the subtype
that makes up most of it scores near zero and is usually *not* called: the call finds what sets a sample
apart.

**Ranking.** `S = e * (0.5*o + 0.3*a + 0.2*l)`:

| | |
| --- | --- |
| `o` | `clip(z, 0, 4) / 4`, against the declared cohort (all cohorts if it has none) |
| `a` | approved in this cancer 1.0, approved elsewhere 0.8, late stage 0.6, clinical activity 0.4, discontinued 0.15, no ADC 0 |
| `l` | 1 for a marker or target of the called group or its shared class, 0.5 for the runner-up, else 0. Markers expected to be *low* do not count. Both are 0 without a call; a group with a score of 0 or less is no runner-up. |
| `e` | `sigmoid(log2(TPM+1) - log2(11))` |

Sections fill in order and never share a gene: `fixed` (at most 6 standard targets, always shown, even
when low or missing), `lineage` (at most 4, `l > 0` and `a > 0`), `actionable_outlier` (at most 5, `a > 0`
and `z >= 1`). Order is by S, then `a`, then symbol. Sections are not padded. `low` marks TPM below 10
or z of -1 or less. `candidates` lists every target considered, with its components and the reason it was
or wasn't selected. There is no redundancy filter: the agreed one exempts genes with their own ADC, and
only those can enter the last two sections.

A cohort the knowledge base does not cover (ACC, MESO, PCPG, THCA, THYM, UCS, UVM) has no fixed or
lineage section, and only tumour-agnostic approvals count as approved in it.

## Evaluating the weights: `rank_eval`

```sh
python -m src.expression_context.sample_analysis.rank_eval grades.json [--penalty 0.1]
```

Compares the default weights with every combination on a 0.05 grid (231), using curator grades:
2 must show, 1 useful, 0 not relevant. Each case is ranked as the report would show it. Leave-one-case-out:
the weights that maximise mean NDCG@15 - penalty * ||w - defaults||^2 on the other cases are scored on the
one left out. It prints NDCG@15 and recall@15 of grade-2 genes, held out and with the defaults. It refuses
fewer than 3 cases and never changes the shipped weights; those are edited in `config.py`, with a new version.

A case takes its candidates from a stored result (`analysis`: the API response or the bare result, relative
to the grades file) or lists them inline. Genes shown but not graded count as 0. Synthetic example:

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
