"""Reference implementation: place ONE new sample against the bundle's projection.

This module imports only NumPy (enforced by a test) so the application can port it
line by line. Every step is deterministic. The method (``docs/sample-reference.md``):

1. Normalise: keep the sample's genes that are in the reference gene universe (HGNC
   protein-coding symbols), sum duplicate symbols, set TPM below ``zero_tpm_threshold``
   to 0, rescale the kept genes to sum to ``renormalize_total`` (1e6) and transform to
   ``x = log2(TPM + 1)``. Universe genes the sample lacks are *missing*, not zero.
2. Project: ``pc = (x[pca_genes] - pca_mean) @ pca_components.T``; a missing PCA gene
   takes the reference mean (contributes 0 after centring).
3. kNN: Euclidean distance in PCA space to every reference sample; the ``k`` nearest
   (default 15) ordered by (distance, reference index).
4. Vote: cohort fractions = neighbour counts / k. The decision is the cohort with most
   votes; ties go to the smaller mean neighbour distance, then the lower cohort index.
5. t-SNE position: inverse-distance-weighted mean of the neighbours' reference t-SNE
   coordinates, weights ``1 / max(d, eps)`` normalised to sum to 1.
"""

import numpy as np

EPS = 1e-9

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
)


def load_model(path):
    """Load ``projection.npz`` without pickles into a plain dict of arrays."""
    with np.load(path, allow_pickle=False) as data:
        missing = [key for key in MODEL_KEYS if key not in data.files]
        if missing:
            raise ValueError(f"Projection model is missing arrays: {missing}")
        return {key: data[key] for key in data.files}


def normalize_sample(symbols, tpm, universe, *, zero_tpm_threshold=1e-4, total=1e6):
    """Return (x, present): log2(TPM+1) aligned to ``universe``, NaN where missing."""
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
    values[values < zero_tpm_threshold] = 0.0
    kept = values.sum()
    if kept <= 0:
        raise ValueError("Sample has no expression over the reference genes")
    x = np.log2(values * (total / kept) + 1.0)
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
    """Place one sample (gene symbols + linear TPM) against a loaded projection model."""
    k = int(model["knn_k"]) if k is None else int(k)
    cohorts = [str(cohort) for cohort in model["cohorts"]]
    x, present = normalize_sample(
        symbols,
        tpm,
        model["universe_genes"],
        zero_tpm_threshold=float(model["zero_tpm_threshold"]),
        total=float(model["renormalize_total"]),
    )
    pca_index = np.asarray(model["pca_gene_index"])
    coords = project(x[pca_index], model["pca_mean"], model["pca_components"])
    neighbors, distances = nearest(coords, model["ref_pca"], k)
    labels = np.asarray(model["ref_cohort_index"])[neighbors]
    fractions, decided = vote(labels, distances, len(cohorts))
    mean_distance = float(distances.mean())
    reference = np.asarray(model["ref_knn_mean_distance_sorted"], dtype=np.float64)
    return dict(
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
        mean_neighbor_distance=mean_distance,
        # Share of reference samples whose leave-one-out mean kNN distance is <= ours;
        # near 1 means the sample is farther from TCGA than almost any TCGA sample.
        distance_percentile=float(np.searchsorted(reference, mean_distance, side="right"))
        / max(len(reference), 1),
        gene_coverage=float(present.mean()),
        pca_gene_coverage=float(present[pca_index].mean()),
    )
