# Per-sample RNA-seq reference (`sample_reference`)

Status: bundle `schema_version` 1, `method_version` 1 — 2026-12-14. Producer only: no
application code consumes it yet.

Later features let a curator upload **one sample's gene-level TPM** and see where it sits
among the 32 TCGA PanCancer cohorts (t-SNE picture plus a kNN decision), per-gene
percentiles/z-scores against its cancer type, lineage-marker checks and ADC-target
ranking. This package builds the offline **reference** those features read. It lives
beside the Expression Context producer (`gene_expression_relevance`), shares its pinned
datahub commit and HGNC snapshot, and is equally isolated from `src/`: the app never
imports it (guarded by `tests/test_isolation.py`).

```sh
# from expression_stats/, in the venv described in README.md
pip install --no-build-isolation -c constraints.txt -e '.[dev]'   # includes openTSNE
python -m sample_reference build --out ~/.cache/acgc-sample-reference/bundle-v1 \
  --cache ~/.cache/acgc-sample-reference/cache --n-jobs 4
python -m sample_reference verify ~/.cache/acgc-sample-reference/bundle-v1
python -m sample_reference place ~/.cache/acgc-sample-reference/bundle-v1 sample.tsv
```

`--cache` defaults to `expression_stats/.cache/sample_reference` (git-ignored). Inputs
are content-addressed by SHA-256 and verified on every run; the parsed matrix is cached
by the hash of every input, the matrix code and the normalisation parameters, so a
rebuild with new projection parameters skips the download and parse. `--matrix FILE.npz`
builds from a prepared matrix (arrays `x`, `genes`, `sample_ids`, `labels`, `cohorts`).
The output directory must not exist; the bundle is staged in `<out>.partial`, verified,
then renamed. Nothing is published: no workflow or release uses this package yet.

## Source choice: real TPM from the UCSC Xena Toil recompute

| Option | Units | Verdict |
| --- | --- | --- |
| **UCSC Xena Toil `tcga_RSEM_gene_tpm`** (chosen) | RSEM **TPM**, uniformly realigned (STAR + RSEM, GENCODE v23), stored as `log2(TPM+0.001)` | Real, length-normalised TPM: directly comparable to a TPM upload. 740 MB, 10,535 samples x 60,498 genes. |
| cBioPortal DataHub PanCan Atlas `data_mrna_seq_v2_rsem.txt` rescaled to sum 1e6 | RSEM "scaled estimate" x 1e6 after batch correction (EB++) | Upper-quartile/batch-normalised expected counts are *not* length-normalised; rescaling to 1e6 gives TPM-like totals but different gene-to-gene ratios, so an uploaded TPM would be systematically biased for long and short genes. Rejected because real TPM was obtainable. |

Pins (`sample_reference/sources.json`): URL, SHA-256 and byte size of the Toil matrix and
its GENCODE v23 probe map. A changed upstream file fails the integrity check instead of
silently changing the reference; updating a pin is a reviewed change. Cite Vivian et al.
2017 (Toil) and Goldman et al. 2020 (UCSC Xena).

### Units and normalisation

1. Toil value `v = log2(TPM + 0.001)` -> `TPM = 2^v - 0.001`; values below
   `zero_tpm_threshold` (1e-4, the source's 4-decimal precision near zero) become exactly 0.
2. Rows are mapped to HGNC symbols (below); rows sharing a symbol are summed (TPM is additive).
3. Each sample is rescaled so its **protein-coding universe sums to 1e6**, then
   `x = log2(TPM + 1)`. Every stored expression value is in these units.

Placement applies the identical steps to an uploaded sample, so differences in
non-coding content between pipelines do not shift the scale. Remaining cross-pipeline
effects (aligner, annotation, library prep, FFPE) are **not** corrected; the placement
result reports `distance_percentile` so the app can flag samples unlike any TCGA sample.

### Gene identifiers

Universe = approved HGNC **protein-coding** genes from the pinned HGNC snapshot
(`gene_expression_relevance/hgnc-pin.json`). For each Toil row, strip the Ensembl version;
drop `_PAR_Y` copies; map through HGNC's `ensembl_gene_id`; otherwise accept the GENCODE
v23 gene name if it is itself an approved protein-coding symbol; otherwise drop the row.
Counts of each path are in `manifest.gene_mapping`.

### Samples and cohort labels

Cohort membership comes from each PanCan Atlas study's pinned datahub case list
`cases_RNA_Seq_v2_mRNA.txt` (commit `datahub-commit.txt`), so cohorts match Expression
Context: 32 cohorts named by study prefix, COAD and READ combined as `COADREAD`. Within a
cohort, Expression Context's rule keeps one primary tumour per patient (sample type
`01`, or `03` for LAML), lexicographically first, chosen once across cohorts in
alphabetical cohort order. Only samples present in Toil are used.

## Bundle contract (schema_version 1)

All arrays are in compressed `.npz` files with no object dtype: load with
`np.load(path, allow_pickle=False)`. Strings are fixed-width unicode. Cohort axes follow
the `cohorts` array (the 32 codes in alphabetical order); `float32` unless noted.

### `manifest.json`

| Key | Meaning |
| --- | --- |
| `schema_version`, `method_version` | contract and method versions (strings) |
| `bundle_id` | SHA-256 over schema, method, params, code SHA and every file SHA-256 (not `generated_at`) |
| `units` | `"log2(TPM+1)"` |
| `params` | every parameter (below) |
| `sources` | Toil + probe map pins, HGNC URL/SHA-256, datahub commit, case-list name and per-cohort SHA-256 |
| `gene_mapping` | row counts per mapping path, kept rows, universe size, Toil and selected sample counts |
| `code` | SHA-256 of this package's code and `sources.json`; numpy/openTSNE/scikit-learn versions |
| `counts` | genes, samples, cohorts, `samples_per_cohort`, panel genes present/missing, subsample size, PCA genes and components |
| `qc` | leave-one-out kNN accuracy (overall, per cohort with top confusions), kNN mean-distance quantiles, PCA explained variance |
| `files` | per file: `sha256`, `bytes`, and each array's `shape` and `dtype` |

`python -m sample_reference verify` (or `bundle.verify`) checks digests, sizes, array
presence and shapes, pickle-free loading and `bundle_id`.

### `genome_stats.npz` — every universe gene x cohort

| Array | Shape | Meaning |
| --- | --- | --- |
| `genes` | (G,) | sorted HGNC symbols (the universe) |
| `cohorts` | (C,) | cohort codes |
| `n` | (C,) int32 | samples per cohort (no missing values in the source) |
| `median`, `mean` | (G, C) | of x |
| `mad` | (G, C) | raw median absolute deviation (x 1.4826 for a normal-consistent scale) |
| `sd` | (G, C) | ddof=1; NaN if n < 2 |
| `frac_zero` | (G, C) | fraction of samples with TPM exactly 0 |
| `quantile_levels` | (21,) | 0, 0.05, ..., 1 |
| `quantiles` | (G, C, 21) | NumPy linear-interpolation quantiles of x |

### `panel.npz` — panel genes, fine grid and plot values

Panel genes come from `sample_reference/panel_genes.txt` (ADC targets and lineage markers;
one symbol per line, `#` comments; add a line to extend). Genes absent from the universe
are listed in `manifest.counts.panel_genes_missing`.

| Array | Shape | Meaning |
| --- | --- | --- |
| `genes`, `gene_index` | (P,) | panel symbols present, and their row in `genome_stats.genes` |
| `cohorts` | (C,) | |
| `quantile_levels` | (101,) | 0, 0.01, ..., 1 |
| `quantiles` | (P, C, 101) | |
| `sample_ids`, `sample_cohort_index` | (M,) | seeded subsample: at most 150 per cohort (`seed`), sorted within cohort |
| `values` | (P, M) | x of those samples, for violin/strip plots |

### `projection.npz` — placement model

| Array | Shape | Meaning |
| --- | --- | --- |
| `cohorts`, `universe_genes` | | as above |
| `pca_genes`, `pca_gene_index` | (N_g,) | the top-variable genes (by variance of x over all reference samples, ties by index), ascending universe index |
| `pca_mean` | (N_g,) | centring vector (no scaling) |
| `pca_components` | (N_pc, N_g) | orthonormal rows; sign fixed so the largest-magnitude loading is positive |
| `explained_variance_ratio` | (N_pc,) | |
| `ref_pca` | (S, N_pc) | reference coordinates |
| `ref_tsne` | (S, 2) | openTSNE embedding of `ref_pca` |
| `ref_cohort_index`, `ref_sample_ids` | (S,) | int16 cohort index; TCGA sample barcodes |
| `ref_knn_mean_distance_sorted` | (S,) | each reference sample's leave-one-out mean kNN distance, sorted |
| `knn_k` | () int32 | default k |
| `zero_tpm_threshold`, `renormalize_total` | () float64 | normalisation constants |

## Method (`params`)

| Param | Default | Meaning |
| --- | --- | --- |
| `zero_tpm_threshold` | 1e-4 | TPM below this is 0 |
| `renormalize_total` | 1e6 | protein-coding TPM total |
| `coarse_quantile_points` / `fine_quantile_points` | 21 / 101 | grids |
| `panel_subsample_per_cohort`, `seed` | 150, 20261214 | plot subsample |
| `pca_top_variable_genes` | 5000 | N_g |
| `pca_components` | 50 | N_pc, centred PCA by SVD |
| `knn_k` | 15 | neighbours |
| `tsne_perplexity`, `tsne_seed` | 30, 20261214 | openTSNE (PCA init, Euclidean, default gradient method) |

t-SNE is seeded but its exact coordinates can differ across platforms and thread
counts; the stored `ref_tsne` is the artifact, and placement never re-runs t-SNE.

### Placing a new sample (reference implementation: `sample_reference/placement.py`)

The module imports only NumPy (enforced by a test) so the app can port it directly.

1. **Normalise** the upload exactly as the reference: keep genes in `universe_genes`
   (symbols upper-cased; duplicates summed), TPM < `zero_tpm_threshold` -> 0, rescale the
   kept genes to `renormalize_total`, `x = log2(TPM + 1)`. Universe genes absent from the
   upload are *missing* (not zero); `gene_coverage` reports the present fraction.
2. **Project**: `pc = (x[pca_gene_index] - pca_mean) @ pca_components.T`; missing PCA genes
   take `pca_mean` (`pca_gene_coverage` reports coverage).
3. **kNN**: Euclidean distance to every `ref_pca` row; the `k` nearest ordered by
   (distance, reference index).
4. **Vote**: `fraction[c] = count[c] / k`. The decision is the most-voted cohort; ties
   go to the smaller mean neighbour distance, then the lower cohort index.
5. **t-SNE position**: `sum(w_i * ref_tsne[i]) / sum(w_i)` over neighbours with
   `w_i = 1 / max(d_i, 1e-9)` (an exact duplicate lands on its twin).
6. **Out-of-distribution signal**: `distance_percentile` = share of reference samples
   whose leave-one-out mean kNN distance is <= the upload's mean neighbour distance.

`place()` returns the decision, vote fractions, t-SNE position, PCA coordinates, the
neighbours (index, sample id, cohort, distance), coverage and the distance percentile.
The build's leave-one-out QC uses exactly this rule with each sample excluded from its
own neighbours.

## Limitations

- **Toil coverage.** Of 9,696 one-per-patient primary samples in the PanCan RNA-seq
  case lists, 9,064 have Toil TPM. Almost all of the gap is two cohorts: COADREAD
  keeps 366 of 592 and UCEC 177 of 527; every other cohort loses 0–7. Most of the
  missing patients are absent from Toil entirely (cause not confirmed here; likely the
  older Illumina GA-sequenced UCEC/COAD/READ libraries that Toil did not recompute). Filling the gap
  from DataHub RSEM would mix units, so it is not done; `counts.samples_per_cohort`
  records the real n.
- TCGA is tumour-only, bulk, mostly fresh-frozen, polyA RNA-seq; uploads from FFPE,
  total-RNA or targeted panels can sit far from every cohort (watch
  `distance_percentile` and coverage).
- Cohorts are TCGA projects, not histologies: biologically overlapping cohorts (e.g.
  COADREAD/STAD/ESCA adenocarcinomas, LUSC/HNSC/ESCA squamous, KIRC/KIRP) are expected
  confusions, reported per cohort in `qc`.
- Stromal/immune admixture moves samples in PCA space; no purity correction is applied.
