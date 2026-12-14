"""Per-cohort, per-gene summary statistics and quantile grids in log2(TPM+1)."""

import numpy as np


def quantile_levels(points):
    """Evenly spaced probabilities from 0 to 1 inclusive (e.g. 21 -> 0, 0.05, ..., 1)."""
    if points < 2:
        raise ValueError("A quantile grid needs at least two points")
    return np.linspace(0.0, 1.0, points)


def cohort_stats(x, labels, n_cohorts, levels):
    """Summaries of ``x`` (genes x samples, no NaN) for each cohort index in ``labels``.

    Returns float32 arrays shaped (genes, cohorts) for median, mad, mean, sd and
    frac_zero, a (genes, cohorts, len(levels)) quantile grid, and per-cohort ``n``.
    MAD is the raw median absolute deviation (multiply by 1.4826 for a normal-consistent
    scale); sd uses ddof=1 (NaN when n < 2); frac_zero counts exact zeros (TPM == 0).
    Quantiles use NumPy's default linear interpolation. Empty cohorts yield NaN.
    """
    x = np.asarray(x)
    labels = np.asarray(labels)
    if x.ndim != 2 or labels.shape != (x.shape[1],):
        raise ValueError("Expected genes x samples and one label per sample")
    if not np.all(np.isfinite(x)):
        raise ValueError("Reference expression must be finite")
    genes = x.shape[0]
    shape = (genes, n_cohorts)
    result = {key: np.full(shape, np.nan, np.float32) for key in
              ("median", "mad", "mean", "sd", "frac_zero")}  # fmt: skip
    result["quantiles"] = np.full((genes, n_cohorts, len(levels)), np.nan, np.float32)
    result["n"] = np.bincount(labels, minlength=n_cohorts).astype(np.int32)
    for cohort in range(n_cohorts):
        values = x[:, labels == cohort].astype(np.float64)
        if values.shape[1] == 0:
            continue
        median = np.median(values, axis=1)
        result["median"][:, cohort] = median
        result["mad"][:, cohort] = np.median(np.abs(values - median[:, None]), axis=1)
        result["mean"][:, cohort] = values.mean(axis=1)
        if values.shape[1] > 1:
            result["sd"][:, cohort] = values.std(axis=1, ddof=1)
        result["frac_zero"][:, cohort] = np.mean(values == 0, axis=1)
        result["quantiles"][:, cohort, :] = np.quantile(values, levels, axis=1).T
    return result


def subsample(labels, n_cohorts, per_cohort, seed):
    """Seeded, sorted sample indices: at most ``per_cohort`` from each cohort."""
    rng = np.random.default_rng(seed)
    chosen = []
    for cohort in range(n_cohorts):
        members = np.flatnonzero(np.asarray(labels) == cohort)
        if len(members) > per_cohort:
            members = np.sort(rng.choice(members, per_cohort, replace=False))
        chosen.append(members)
    return np.concatenate(chosen).astype(np.int64) if chosen else np.zeros(0, np.int64)
