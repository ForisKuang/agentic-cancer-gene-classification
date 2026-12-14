"""Reference implementation: place ONE new sample against the bundle's projection.

This module imports only NumPy (enforced by a test) so the application can port it
line by line. Every step is deterministic. The method (``docs/sample-reference.md``):

1. Align: keep the sample's genes that are in the reference gene universe (HGNC
   protein-coding symbols) and **sum duplicate symbols first**. Universe genes the
   sample lacks are *missing*, not zero.
2. Coverage gate: if the present fraction of the universe is below
   ``min_gene_coverage`` or of the PCA genes below ``min_pca_gene_coverage``, stop with
   status ``insufficient_coverage`` and no cohort call.
3. Normalise with :func:`normalize_tpm`, the one function the reference build also
   uses: TPM below ``zero_tpm_threshold`` -> 0, rescale to ``renormalize_total`` (1e6),
   ``x = log2(TPM + 1)``.
4. Project: ``pc = (x[pca_genes] - pca_mean) @ pca_components.T``; a missing PCA gene
   takes the reference mean (contributes 0 after centring).
5. kNN: Euclidean distance in PCA space to every reference sample; the ``k`` nearest
   (default 15) ordered by (distance, reference index).
6. Vote: cohort fractions = neighbour counts / k. The decision is the cohort with most
   votes; ties go to the smaller mean neighbour distance, then the lower cohort index.
7. t-SNE position: inverse-distance-weighted mean of the neighbours' reference t-SNE
   coordinates, weights ``1 / max(d, eps)`` normalised to sum to 1.
8. Out-of-distribution percentile against the reference leave-one-out distances, which
   are calibrated only for the bundle's ``knn_k``; another ``k`` reports it unavailable.
"""

import numpy as np

EPS = 1e-9
OK = "ok"
INSUFFICIENT_COVERAGE = "insufficient_coverage"
UNCALIBRATED_K = "uncalibrated_k"

MODEL_KEYS = (
    "cohorts",
    "universe_genes",
    "pca_gene_index",
    "pca_mean",
    "pca_components",
    "ref_pca",
    "ref_tsne",
    "ref_cohort_index",
    "ref_sample_ids",
    "ref_knn_mean_distance_sorted",
    "knn_k",
    "zero_tpm_threshold",
    "renormalize_total",
    "min_gene_coverage",
    "min_pca_gene_coverage",
)


def load_model(path):
    """Load ``projection.npz`` without pickles into a plain dict of arrays.

    This does not check integrity: callers holding a bundle should run
    ``bundle.verify`` first (the CLI does).
    """
    with np.load(path, allow_pickle=False) as data:
        missing = [key for key in MODEL_KEYS if key not in data.files]
        if missing:
            raise ValueError(f"Projection model is missing arrays: {missing}")
        return {key: data[key] for key in data.files}


def normalize_tpm(tpm, *, zero_tpm_threshold, total):
    """THE shared normalisation (reference build and placement).

    ``tpm`` is linear TPM, genes (x samples), with duplicate symbols already summed.
    Values below ``zero_tpm_threshold`` (including tiny negatives) become 0, each sample
    (column) is rescaled to sum to ``total``, then ``log2(TPM + 1)``. Returns float64.
    """
    tpm = np.array(tpm, dtype=np.float64)
    tpm[tpm < zero_tpm_threshold] = 0.0
    sums = tpm.sum(axis=0)
    if np.any(sums <= 0):
        raise ValueError("Sample has no expression over the reference genes")
    tpm *= total / sums
    return np.log2(tpm + 1.0, out=tpm)


def align_sample(symbols, tpm, universe):
    """(summed linear TPM aligned to ``universe``, present mask); duplicates summed."""
    symbols = [str(symbol).strip().upper() for symbol in symbols]
    tpm = np.asarray(tpm, dtype=np.float64)
    if tpm.shape != (len(symbols),):
        raise ValueError("Expected one TPM value per gene symbol")
    if not np.all(np.isfinite(tpm)) or np.any(tpm < 0):
        raise ValueError("TPM values must be finite and non-negative")
    index = {str(gene): i for i, gene in enumerate(universe)}
    values = np.zeros(len(index))
    present = np.zeros(len(index), dtype=bool)
    for symbol, value in zip(symbols, tpm, strict=True):
        i = index.get(symbol)
        if i is not None:
            values[i] += value
            present[i] = True
    return values, present


def normalize_sample(symbols, tpm, universe, *, zero_tpm_threshold=1e-4, total=1e6):
    """Return (x, present): log2(TPM+1) aligned to ``universe``, NaN where missing."""
    values, present = align_sample(symbols, tpm, universe)
    x = normalize_tpm(values, zero_tpm_threshold=zero_tpm_threshold, total=total)
    x[~present] = np.nan
    return x, present


def project(x_pca, mean, components):
    """PCA coordinates of one sample; NaN (missing) genes are imputed with the mean."""
    x_pca = np.asarray(x_pca, dtype=np.float64)
    mean = np.asarray(mean, dtype=np.float64)
    filled = np.where(np.isnan(x_pca), mean, x_pca)
    return (filled - mean) @ np.asarray(components, dtype=np.float64).T


def nearest(query, reference, k):
    """Indices and distances of the ``k`` nearest rows, ordered by (distance, index)."""
    reference = np.asarray(reference, dtype=np.float64)
    if not 1 <= k <= len(reference):
        raise ValueError("k must be between 1 and the number of reference samples")
    distances = np.sqrt(np.sum((reference - np.asarray(query, dtype=np.float64)) ** 2, axis=1))
    order = np.lexsort((np.arange(len(distances)), distances))[:k]
    return order, distances[order]


def vote(neighbor_cohorts, distances, n_cohorts):
    """(fractions per cohort, decided cohort index) with the documented tie-break."""
    neighbor_cohorts = np.asarray(neighbor_cohorts, dtype=np.int64)
    distances = np.asarray(distances, dtype=np.float64)
    counts = np.bincount(neighbor_cohorts, minlength=n_cohorts)
    sums = np.bincount(neighbor_cohorts, weights=distances, minlength=n_cohorts)
    mean_distance = np.full(n_cohorts, np.inf)
    voted = counts > 0
    mean_distance[voted] = sums[voted] / counts[voted]
    order = np.lexsort((np.arange(n_cohorts), mean_distance, -counts))
    return counts / len(neighbor_cohorts), int(order[0])


def tsne_position(neighbor_xy, distances, eps=EPS):
    weights = 1.0 / np.maximum(np.asarray(distances, dtype=np.float64), eps)
    weights /= weights.sum()
    return weights @ np.asarray(neighbor_xy, dtype=np.float64)


def place(symbols, tpm, model, k=None):
    """Place one sample (gene symbols + linear TPM) against a loaded projection model.

    ``status`` is ``"ok"`` or ``"insufficient_coverage"``; in the latter case every
    placement output (cohort, votes, positions, neighbours) is None/empty.
    """
    calibrated_k = int(model["knn_k"])
    k = calibrated_k if k is None else int(k)
    cohorts = [str(cohort) for cohort in model["cohorts"]]
    pca_index = np.asarray(model["pca_gene_index"])
    values, present = align_sample(symbols, tpm, model["universe_genes"])
    coverage = dict(
        gene_coverage=float(present.mean()),
        pca_gene_coverage=float(present[pca_index].mean()),
        min_gene_coverage=float(model["min_gene_coverage"]),
        min_pca_gene_coverage=float(model["min_pca_gene_coverage"]),
    )
    if (
        coverage["gene_coverage"] < coverage["min_gene_coverage"]
        or coverage["pca_gene_coverage"] < coverage["min_pca_gene_coverage"]
    ):
        return dict(
            status=INSUFFICIENT_COVERAGE,
            cohort=None,
            vote_fractions=None,
            tsne=None,
            pca=None,
            neighbors=[],
            k=k,
            mean_neighbor_distance=None,
            distance_percentile=None,
            distance_percentile_status=INSUFFICIENT_COVERAGE,
            **coverage,
        )
    x = normalize_tpm(
        values,
        zero_tpm_threshold=float(model["zero_tpm_threshold"]),
        total=float(model["renormalize_total"]),
    )
    x[~present] = np.nan
    coords = project(x[pca_index], model["pca_mean"], model["pca_components"])
    neighbors, distances = nearest(coords, model["ref_pca"], k)
    labels = np.asarray(model["ref_cohort_index"])[neighbors]
    fractions, decided = vote(labels, distances, len(cohorts))
    mean_distance = float(distances.mean())
    if k == calibrated_k:
        # Share of reference samples whose leave-one-out mean kNN distance (same k) is
        # <= ours; near 1 means farther from TCGA than almost any TCGA sample.
        reference = np.asarray(model["ref_knn_mean_distance_sorted"], dtype=np.float64)
        percentile = float(np.searchsorted(reference, mean_distance, side="right")) / max(
            len(reference), 1
        )
        percentile_status = OK
    else:
        percentile, percentile_status = None, UNCALIBRATED_K
    return dict(
        status=OK,
        cohort=cohorts[decided],
        vote_fractions={c: float(f) for c, f in zip(cohorts, fractions, strict=True) if f > 0},
        tsne=tsne_position(np.asarray(model["ref_tsne"])[neighbors], distances).tolist(),
        pca=coords.tolist(),
        neighbors=[
            dict(
                index=int(i),
                sample_id=str(model["ref_sample_ids"][i]),
                cohort=cohorts[int(c)],
                distance=float(d),
            )
            for i, c, d in zip(neighbors, labels, distances, strict=True)
        ],
        k=k,
        mean_neighbor_distance=mean_distance,
        distance_percentile=percentile,
        distance_percentile_status=percentile_status,
        **coverage,
    )
