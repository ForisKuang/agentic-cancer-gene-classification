"""Reference projection: PCA on top-variable genes, seeded t-SNE, leave-one-out QC."""

import numpy as np

from .placement import vote


def top_variable(x, n):
    """Indices (ascending) of the ``n`` genes with the largest variance (ddof=0).

    Ties are broken by gene index so the selection is deterministic.
    """
    variance = np.asarray(x, dtype=np.float64).var(axis=1)
    order = np.lexsort((np.arange(len(variance)), -variance))
    return np.sort(order[: min(n, len(variance))])


def fit_pca(samples, n_components):
    """Centred (not scaled) PCA by SVD of samples x genes.

    Returns mean (genes,), components (N, genes), coordinates (samples, N) and the
    explained-variance ratio of each component. Each component's sign is fixed so
    that its largest-magnitude loading is positive.
    """
    samples = np.asarray(samples, dtype=np.float64)
    n_components = min(n_components, *samples.shape)
    mean = samples.mean(axis=0)
    centred = samples - mean
    _, singular, vt = np.linalg.svd(centred, full_matrices=False)
    components = vt[:n_components]
    signs = np.sign(components[np.arange(n_components), np.argmax(np.abs(components), axis=1)])
    components *= np.where(signs == 0, 1, signs)[:, None]
    total = np.sum(singular**2)
    ratio = singular[:n_components] ** 2 / total if total > 0 else np.zeros(n_components)
    return mean, components, centred @ components.T, ratio


def tsne(coords, perplexity, seed, n_jobs=1):
    """openTSNE embedding of the reference PCA coordinates (PCA-initialised, seeded)."""
    from openTSNE import TSNE

    perplexity = min(perplexity, (len(coords) - 1) / 3)
    model = TSNE(
        n_components=2,
        perplexity=perplexity,
        metric="euclidean",
        initialization="pca",
        random_state=seed,
        n_jobs=n_jobs,
        verbose=False,
    )
    return np.asarray(model.fit(np.asarray(coords, dtype=np.float64)), dtype=np.float64)


def leave_one_out(coords, labels, n_cohorts, k, chunk=32):
    """Predicted cohort and mean neighbour distance for every reference sample.

    Uses exactly the placement rule (distance then index order, documented vote
    tie-break) with the sample itself excluded from its own neighbours.
    """
    coords = np.asarray(coords, dtype=np.float64)
    labels = np.asarray(labels, dtype=np.int64)
    if not 1 <= k < len(coords):
        raise ValueError("k must be between 1 and the number of reference samples - 1")
    predicted = np.zeros(len(coords), np.int64)
    mean_distance = np.zeros(len(coords))
    index = np.arange(len(coords))
    for start in range(0, len(coords), chunk):
        block = coords[start : start + chunk]
        distances = np.sqrt(np.sum((block[:, None, :] - coords[None, :, :]) ** 2, axis=2))
        rows = np.arange(len(block))
        distances[rows, start + rows] = np.inf
        order = np.lexsort((np.broadcast_to(index, distances.shape), distances), axis=1)[:, :k]
        for row, neighbors in enumerate(order):
            d = distances[row, neighbors]
            _, predicted[start + row] = vote(labels[neighbors], d, n_cohorts)
            mean_distance[start + row] = d.mean()
    return predicted, mean_distance


def accuracy_by_cohort(labels, predicted, cohorts):
    labels, predicted = np.asarray(labels), np.asarray(predicted)
    per_cohort = {}
    for i, cohort in enumerate(cohorts):
        members = labels == i
        if members.any():
            wrong = np.bincount(predicted[members & (predicted != i)], minlength=len(cohorts))
            per_cohort[cohort] = dict(
                n=int(members.sum()),
                accuracy=round(float(np.mean(predicted[members] == i)), 4),
                confused_with={
                    cohorts[j]: int(wrong[j])
                    for j in np.argsort(-wrong, kind="stable")[:3]
                    if wrong[j]
                },
            )
    return dict(overall=round(float(np.mean(labels == predicted)), 4), per_cohort=per_cohort)
