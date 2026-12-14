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

`--cache` defaults to `expression_stats/.cache/sample_reference` (git-ignored).

- **Inputs** (Toil matrix, probe map, HGNC, the 32 case lists) are checked against
  their SHA-256 pins on every run, whether cached or freshly downloaded. A missing or
  corrupt cached file is re-downloaded in the same run (all four sources behave the
  same); only a fresh download that still mismatches its pin fails the build.
- **Parsed matrix cache**: one entry per key (every input digest, the
  matrix/normalisation code and the normalisation parameters), stored as a single
  directory `matrix/<key>/` holding `matrix.npz` and `meta.json` (its SHA-256 and size,
  the gene-mapping counts and the parse time). The pair is written to a private staging
  directory and published with one exclusive rename, so readers see a complete entry or
  none (the same exclusive rename; a stray non-directory at the entry path is removed
  before re-parsing). A per-key `flock` (`matrix/<key>.lock`) serialises validate/discard/parse/publish,
  so a concurrent build waits and then reuses the entry. Any defect (missing file,
  checksum mismatch, malformed or incomplete metadata, unreadable archive, or the older
  sidecar format) is a cache miss: the entry and any staging left by a killed writer are
  removed and the matrix is re-parsed. A rebuild with new projection parameters skips
  the download and parse.
- **`--matrix FILE.npz`** builds from a caller-prepared matrix (arrays `x`, `genes`,
  `sample_ids`, `labels`, `cohorts`). Its provenance cannot be verified, so the manifest
  records `sources.verified: false` with the file's name, SHA-256 and size instead of
  the TCGA pins (pinned builds record `sources.verified: true`).
- **Output**: the destination must not exist. Each build stages into its own unique
  `.<out>.<random>.partial` directory beside the destination, verifies it, then publishes
  with an **exclusive** rename (`sample_reference/atomic.py`): macOS
  `renamex_np(RENAME_EXCL)`, Linux `renameat2(RENAME_NOREPLACE)`. Unlike `os.rename`, it
  never replaces anything at the destination, not even an empty directory that appears
  after the existence checks; the build then fails and leaves it untouched. There is
  **no** directory fallback: where the platform or filesystem lacks an exclusive rename
  (ENOSYS/EINVAL/ENOTSUP/EOPNOTSUPP), the build fails with `ExclusiveRenameUnsupported`
  before anything is created at the destination, because a non-atomic fallback could
  leave a half-populated output that blocks later builds. A preflight probe beside the
  destination reports this in seconds, before the build starts. Use a local filesystem
  such as APFS, ext4, xfs or btrfs. Other rename errors propagate. A failed build
  removes only its own staging directory, so concurrent builds cannot clobber each other.
- **`place`** verifies the whole bundle (digests, layouts, `bundle_id`) before loading
  the model. Nothing is published: no workflow or release uses this package yet.

## Source choice: real TPM from the UCSC Xena Toil recompute

| Option | Units | Verdict |
| --- | --- | --- |
| **UCSC Xena Toil `tcga_RSEM_gene_tpm`** (chosen) | RSEM **TPM**, uniformly realigned (STAR + RSEM, GENCODE v23), stored as `log2(TPM+0.001)` | Real, length-normalised TPM: directly comparable to a TPM upload. 740 MB, 10,535 samples x 60,498 genes. |
| cBioPortal DataHub PanCan Atlas `data_mrna_seq_v2_rsem.txt` rescaled to sum 1e6 | RSEM "scaled estimate" x 1e6 after batch correction (EB++) | Upper-quartile/batch-normalised expected counts are *not* length-normalised; rescaling to 1e6 gives TPM-like totals but different gene-to-gene ratios, so an uploaded TPM would be systematically biased for long and short genes. Rejected because real TPM was obtainable. |

Pins (`sample_reference/sources.json`): URL, SHA-256 and byte size of the Toil matrix and
its GENCODE v23 probe map, and the SHA-256 of each study's case list at the pinned
datahub commit (cross-checked against GitHub's git blob SHAs when pinned; another commit
is refused until re-pinned). A changed upstream file fails the integrity check instead of
silently changing the reference; updating a pin is a reviewed change. Cite Vivian et al.
2017 (Toil) and Goldman et al. 2020 (UCSC Xena).

### Units and normalisation

1. Toil value `v = log2(TPM + 0.001)` -> `TPM = 2^v - 0.001` (no thresholding yet).
2. Rows are mapped to HGNC symbols (below); rows sharing a symbol are **summed first**
   (TPM is additive).
3. `placement.normalize_tpm`, the single function shared with placement: summed TPM
   below `zero_tpm_threshold` (1e-4, the source's 4-decimal precision near zero) becomes
   exactly 0; each sample is rescaled so its **protein-coding universe sums to 1e6**; then
   `x = log2(TPM + 1)`. Every stored expression value is in these units.

Placement runs the identical code in the identical order on an uploaded sample (sum
duplicate symbols, then threshold, then rescale), so differences in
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
| `bundle_id` | SHA-256 of the canonical JSON manifest **without** `bundle_id`, `generated_at` and `timings`: covers every file digest and every provenance/interpretation field (`sources`, `units`, `params`, `gene_mapping`, `counts`, `qc`, `code`) |
| `units` | `"log2(TPM+1)"` |
| `params` | every parameter (below) |
| `sources` | `verified` (true for pinned builds), Toil + probe map pins, HGNC URL/SHA-256, datahub commit, case-list name and per-cohort SHA-256 |
| `gene_mapping` | row counts per mapping path, kept rows, universe size, Toil and selected sample counts (content only, no timings) |
| `timings` | wall-clock facts of this run, excluded from `bundle_id`: `build_seconds`, and for pinned builds `matrix_cache` (`hit`/`miss`) and `parse_seconds` (of the run that parsed the cached matrix) |
| `code` | SHA-256 of this package's code and `sources.json`; numpy/openTSNE/scikit-learn versions |
| `counts` | genes, samples, cohorts, `samples_per_cohort`, panel genes present/missing, subsample size, PCA genes and components |
| `qc` | leave-one-out kNN accuracy (overall, per cohort with top confusions) with its `protocol` (below), kNN mean-distance quantiles, PCA explained variance |
| `files` | per file: `sha256`, `bytes`, and each array's `shape` and `dtype` |

`python -m sample_reference verify` (or `bundle.verify`) recomputes `bundle_id` (so a
manifest-only edit fails), checks each file's size and SHA-256, requires each file's
layout to list every required array and exactly the arrays in the file, and checks each
array's shape and dtype, loading without pickles.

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
| `min_gene_coverage`, `min_pca_gene_coverage` | () float64 | placement coverage gate |

## Method (`params`)

| Param | Default | Meaning |
| --- | --- | --- |
| `zero_tpm_threshold` | 1e-4 | TPM below this is 0 |
| `renormalize_total` | 1e6 | protein-coding TPM total |
| `coarse_quantile_points` / `fine_quantile_points` | 21 / 101 | grids |
| `panel_subsample_per_cohort`, `seed` | 150, 20261214 | plot subsample |
| `pca_top_variable_genes` | 5000 | N_g |
| `pca_components` | 50 | N_pc, centred PCA by SVD |
| `knn_k` | 15 | neighbours (the k the distance percentile is calibrated for) |
| `min_gene_coverage` | 0.5 | minimum present fraction of `universe_genes` for a cohort call |
| `min_pca_gene_coverage` | 0.8 | minimum present fraction of `pca_genes` for a cohort call |
| `tsne_perplexity`, `tsne_seed` | 30, 20261214 | openTSNE (PCA init, Euclidean, default gradient method) |

t-SNE is seeded but its exact coordinates can differ across platforms and thread
counts; the stored `ref_tsne` is the artifact, and placement never re-runs t-SNE.

### Placing a new sample (reference implementation: `sample_reference/placement.py`)

The module imports only NumPy (enforced by a test) so the app can port it directly.

1. **Align**: keep genes in `universe_genes` (symbols upper-cased) and sum duplicate
   symbols. Universe genes absent from the upload are *missing* (not zero).
2. **Coverage gate**: `gene_coverage` = present fraction of `universe_genes`,
   `pca_gene_coverage` = present fraction of `pca_genes`. If either is below
   `min_gene_coverage` (0.5) or `min_pca_gene_coverage` (0.8) (thresholds inclusive),
   return `status: "insufficient_coverage"` with **no cohort call**: `cohort`,
   `vote_fractions`, `tsne`, `pca`, `mean_neighbor_distance` and `distance_percentile`
   are null and `neighbors` is empty. Without this gate a targeted panel would be
   mean-imputed towards the PCA origin and could still get a confident vote.
3. **Normalise** with `normalize_tpm` (the build's own function, same order): summed TPM
   < `zero_tpm_threshold` -> 0, rescale to `renormalize_total`, `x = log2(TPM + 1)`.
4. **Project**: `pc = (x[pca_gene_index] - pca_mean) @ pca_components.T`; missing PCA genes
   take `pca_mean`.
5. **kNN**: Euclidean distance to every `ref_pca` row; the `k` nearest ordered by
   (distance, reference index). `k` defaults to `knn_k` and may be overridden.
6. **Vote**: `fraction[c] = count[c] / k`. The decision is the most-voted cohort; ties
   go to the smaller mean neighbour distance, then the lower cohort index.
7. **t-SNE position**: `sum(w_i * ref_tsne[i]) / sum(w_i)` over neighbours with
   `w_i = 1 / max(d_i, 1e-9)` (an exact duplicate lands on its twin).
8. **Out-of-distribution signal**: `distance_percentile` = share of reference samples
   whose leave-one-out mean kNN distance is <= the upload's mean neighbour distance.
   `ref_knn_mean_distance_sorted` is computed with `knn_k` only, so for any other `k`
   the percentile is null with `distance_percentile_status: "uncalibrated_k"`
   (otherwise `"ok"`).

`place()` returns `status`, the decision, vote fractions, t-SNE position, PCA
coordinates, the neighbours (index, sample id, cohort, distance), `k`, coverage and the
thresholds, and the distance percentile with its status.

### Leave-one-out QC protocol

The build's leave-one-out accuracy uses exactly the placement kNN/vote rule with each
sample excluded **from its own neighbours only**. The top-variable gene selection and the
PCA are fitted once on the **full** reference, including the held-out sample, so the
held-out sample has influenced the feature space it is scored in. The estimate is
therefore somewhat optimistic relative to a fully nested cross-validation (refitting
selection and PCA without the sample), and it does not include cross-pipeline effects
of a real upload. The manifest records this as
`qc.leave_one_out_knn.protocol = {feature_selection: "full_reference",
pca_fit: "full_reference", held_out: "neighbour_vote_only", description}`.

## Reference build (2026-12-14, not published)

> **These numbers predate the review fixes** (shared normalisation order, coverage
> gate, k calibration, whole-manifest `bundle_id`). Re-parsing Toil with the fixed
> normalisation changes 42,807 of 173,231,168 matrix values (169 genes), by at most
> 9.5e-7 log2 units (float32 rounding), with no value changing between zero and
> non-zero; counts and sample selection are identical. Statistics are therefore
> unchanged to float32 precision, but the bundle bytes, `bundle_id` and (chaotic)
> t-SNE coordinates of a rebuild will differ and the LOO figures may move slightly.
> Its manifest also predates `timings` (it carried `parse_seconds` in `gene_mapping`).
> The bundle has not been rebuilt since.

Built locally with the command above (`--n-jobs 4`, Apple silicon, 16 GB RAM, under
memory pressure from other processes): **~17 min wall clock** (1,040 s, of which the
Toil parse was 257 s), **~5.1 GB peak memory**. `bundle_id`
`cddb2eac41212aede4c87a92502775d5189b6e7a02f5df268f5ef6a37e0c9437`; `verify` passes.

| Item | Value |
| --- | --- |
| Toil rows / mapped (HGNC Ensembl xref / GENCODE name) | 60,498 / 19,192 (19,080 / 112) |
| Universe genes (protein-coding symbols) | 19,112 |
| Toil samples / selected (one primary per patient) | 10,535 / 9,064 |
| Cohorts | 32 |
| Panel genes present / missing | 84 / 0 |
| Panel subsample | 4,087 samples |
| PCA | 5,000 genes, 50 components, 76.2% variance |
| Leave-one-out mean kNN distance P50 / P90 / P99 | 36.9 / 50.2 / 63.7 |
| `genome_stats.npz` / `panel.npz` / `projection.npz` | 49.4 MB / 2.0 MB / 2.9 MB |

Leave-one-out kNN (k=15, PCA space, the placement rule; protocol above: features and PCA fitted on the full reference, neighbour vote held out): **overall 0.9276**.

| Cohort | n | Accuracy | Top confusions |
| --- | --- | --- | --- |
| ACC | 76 | 0.974 | BLCA 1, SARC 1 |
| BLCA | 406 | 0.857 | CESC 16, HNSC 14, LUSC 10 |
| BRCA | 1078 | 0.992 | SARC 5, BLCA 2, CESC 1 |
| CESC | 294 | 0.844 | UCEC 14, HNSC 13, LUSC 6 |
| CHOL | 36 | 0.667 | LIHC 7, PAAD 2, STAD 2 |
| COADREAD | 366 | 0.970 | STAD 8, PAAD 2, LUSC 1 |
| DLBC | 47 | 1.000 | — |
| ESCA | 178 | 0.365 | STAD 61, HNSC 31, LUSC 13 |
| GBM | 151 | 0.854 | LGG 18, SARC 4 |
| HNSC | 513 | 0.879 | LUSC 31, CESC 21, BLCA 5 |
| KICH | 65 | 0.969 | SARC 2 |
| KIRC | 507 | 0.931 | KICH 15, KIRP 15, SARC 4 |
| KIRP | 281 | 0.940 | KIRC 8, BLCA 4, KICH 4 |
| LAML | 167 | 1.000 | — |
| LGG | 507 | 0.929 | GBM 35, THCA 1 |
| LIHC | 364 | 0.967 | CHOL 8, SARC 4 |
| LUAD | 507 | 0.955 | LUSC 11, BLCA 2, PAAD 2 |
| LUSC | 481 | 0.844 | LUAD 31, HNSC 21, BLCA 7 |
| MESO | 87 | 0.908 | SARC 7, LUAD 1 |
| OV | 298 | 0.970 | UCS 4, UCEC 3, ACC 1 |
| PAAD | 177 | 0.932 | COADREAD 3, STAD 3, BLCA 2 |
| PCPG | 176 | 0.989 | ACC 1, PAAD 1 |
| PRAD | 491 | 1.000 | — |
| SARC | 252 | 0.972 | UCS 4, GBM 1, SKCM 1 |
| SKCM | 75 | 0.893 | UVM 6, HNSC 1, SARC 1 |
| STAD | 410 | 0.917 | ESCA 14, COADREAD 10, BLCA 2 |
| TGCT | 147 | 0.966 | BLCA 1, COADREAD 1, HNSC 1 |
| THCA | 496 | 1.000 | — |
| THYM | 118 | 0.932 | CESC 3, LUSC 2, DLBC 1 |
| UCEC | 177 | 0.921 | OV 8, UCS 3, BLCA 1 |
| UCS | 57 | 0.754 | UCEC 11, SARC 2, OV 1 |
| UVM | 79 | 1.000 | — |

The weak cohorts are the expected biological overlaps: ESCA (0.365; mostly STAD and
HNSC, i.e. adenocarcinoma vs squamous histology), CHOL (0.667, LIHC), UCS (0.754, UCEC),
and the squamous group (LUSC/HNSC/CESC/BLCA, 0.84–0.88). Consumers should show the vote
fractions, not only the decision, for these.

## Limitations

- **Toil coverage.** Of 9,696 one-per-patient primary samples in the PanCan RNA-seq
  case lists, 9,064 have Toil TPM. Almost all of the gap is two cohorts: COADREAD
  keeps 366 of 592 and UCEC 177 of 527; every other cohort loses 0–7. Most of the
  missing patients are absent from Toil entirely (cause not confirmed here; likely the
  older Illumina GA-sequenced UCEC/COAD/READ libraries that Toil did not recompute).
  Filling the gap from DataHub RSEM would mix units, so it is not done; `counts.samples_per_cohort`
  records the real n.
- TCGA is tumour-only, bulk, mostly fresh-frozen, polyA RNA-seq; uploads from FFPE,
  total-RNA or targeted panels can sit far from every cohort (watch
  `distance_percentile` and coverage).
- Cohorts are TCGA projects, not histologies: biologically overlapping cohorts (e.g.
  COADREAD/STAD/ESCA adenocarcinomas, LUSC/HNSC/ESCA squamous, KIRC/KIRP) are expected
  confusions, reported per cohort in `qc`.
- Stromal/immune admixture moves samples in PCA space; no purity correction is applied.
