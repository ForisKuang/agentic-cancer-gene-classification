"""Tiny synthetic TPM cohorts with distinct expression programs (no network, no files)."""

import numpy as np

from sample_reference import matrix

COHORTS = ("AAA", "BBB", "CCC", "DDD")
GENES = 240
MARKERS = 25  # genes per cohort with a cohort-specific programme


def gene_names(n=GENES):
    return np.asarray([f"G{i:04d}" for i in range(n)])


def draw_tpm(rng, cohort, n):
    """Linear TPM, genes x n, for one cohort: shared baseline plus its marker block."""
    base = np.exp(np.linspace(0, 6, GENES))
    tpm = base[:, None] * rng.lognormal(0.0, 0.35, size=(GENES, n))
    block = slice(cohort * MARKERS, (cohort + 1) * MARKERS)
    tpm[block] *= 30.0
    tpm[GENES - 5 :, :] = 0.0  # never expressed: exact zeros
    return tpm


def synthetic(per_cohort=(30, 24, 18, 12), seed=7):
    rng = np.random.default_rng(seed)
    blocks, labels = [], []
    for cohort, n in enumerate(per_cohort):
        blocks.append(draw_tpm(rng, cohort, n))
        labels.extend([cohort] * n)
    tpm = np.concatenate(blocks, axis=1)
    return dict(
        x=matrix.normalize(tpm, 1e6, 1e-4),
        genes=gene_names(),
        sample_ids=np.asarray([f"TCGA-ZZ-{i:04d}-01" for i in range(tpm.shape[1])]),
        labels=np.asarray(labels, np.int16),
        cohorts=np.asarray(COHORTS),
    )


def first_two(coords):
    """Cheap deterministic stand-in for t-SNE in fast tests."""
    return np.asarray(coords)[:, :2]


SMALL_PARAMS = dict(
    pca_top_variable_genes=150,
    pca_components=10,
    knn_k=5,
    panel_subsample_per_cohort=10,
    coarse_quantile_points=21,
    fine_quantile_points=101,
)
