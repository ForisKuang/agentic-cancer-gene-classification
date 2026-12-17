"""A small synthetic reference bundle and synthetic samples (no real data).

Genes are every symbol the knowledge base mentions plus fillers; each cohort
over-expresses its own block of fillers, which is what places a sample.
"""

from __future__ import annotations

import functools
import hashlib
import json
from pathlib import Path
from typing import Dict

import numpy as np

from src.expression_context.adc_knowledge import adc_targets, lineage_panel, load_knowledge
from src.expression_context.sample_analysis import placement
from src.expression_context.sample_analysis.reference import bundle_id

COHORT_SIZES = {"BLCA": 40, "KIRC": 30, "LUAD": 30, "LUSC": 20, "THCA": 24}
COHORTS = tuple(COHORT_SIZES)
FILLERS = 400
BLOCK = 60
# Zero in every reference sample, so MAD and median are 0.
SILENT = ("SEZ6", "DLL3", "CHGA", "ASCL1", "NEUROD1", "INSM1")
FINE_PANEL = ("DLL3", "NECTIN4", "SEZ6", "TACSTD2")


@functools.cache
def gene_names() -> tuple[str, ...]:
    symbols = {"ROBO1", "ITGB1"}
    for cancer in load_knowledge().cancer_types:
        symbols |= {m.marker.symbol for g in lineage_panel(cancer.id) for m in g.markers}
        panel = adc_targets(cancer.id)
        symbols |= {t.symbol for t in panel.any_cancer_targets}
    symbols |= {f"ZFILL{i:04d}" for i in range(FILLERS)}
    return tuple(sorted(symbols))


def _tpm(cohort: str, n: int, seed: int) -> np.ndarray:
    genes = gene_names()
    rng = np.random.default_rng(seed)
    tpm = 50.0 * rng.lognormal(0.0, 0.3, size=(len(genes), n))
    start = COHORTS.index(cohort) * BLOCK
    block = [genes.index(f"ZFILL{i:04d}") for i in range(start, start + BLOCK)]
    tpm[block] *= 20.0
    tpm[[genes.index(s) for s in SILENT]] = 0.0
    return tpm


def sample(cohort: str = "BLCA", seed: int = 99, **tpm: float) -> Dict[str, float]:
    """One synthetic sample of a cohort; keyword genes are set explicitly."""
    values = dict(zip(gene_names(), _tpm(cohort, 1, seed)[:, 0].tolist(), strict=True))
    for symbol, value in tpm.items():
        assert symbol in values, symbol
        values[symbol] = value
    return values


def ne_like_bladder() -> Dict[str, float]:
    """Neuroendocrine markers on, the standard bladder targets off, and two
    strongly expressed genes that have no ADC."""
    high = ("CHGA", "SYP", "ENO2", "TUBB2B", "ASCL1", "NEUROD1", "INSM1", "DLL3", "SEZ6", "NCAM1")
    return sample(**{s: 900.0 for s in high}, NECTIN4=0.4, TACSTD2=0.6, ROBO1=2500.0, ITGB1=2500.0)


@functools.cache
def _arrays() -> Dict[str, Dict[str, np.ndarray]]:
    genes = np.asarray(gene_names())
    cohorts = np.asarray(COHORTS)
    labels = np.repeat(np.arange(len(COHORTS)), list(COHORT_SIZES.values()))
    tpm = np.concatenate(
        [_tpm(c, n, seed) for seed, (c, n) in enumerate(COHORT_SIZES.items())], axis=1)
    x = placement.normalize_tpm(tpm, zero_tpm_threshold=1e-4, total=1e6)

    def per_cohort(function):
        return np.stack([function(x[:, labels == c]) for c in range(len(COHORTS))], axis=1
                        ).astype(np.float32)

    coarse = np.linspace(0, 1, 21)
    fine = np.linspace(0, 1, 101)
    panel_rows = np.asarray([gene_names().index(g) for g in FINE_PANEL], np.int32)
    median = per_cohort(lambda v: np.median(v, axis=1))
    stats = dict(
        genes=genes, cohorts=cohorts, n=np.bincount(labels).astype(np.int32), median=median,
        mad=per_cohort(lambda v: np.median(np.abs(v - np.median(v, axis=1, keepdims=True)), axis=1)),
        mean=per_cohort(lambda v: v.mean(axis=1)), sd=per_cohort(lambda v: v.std(axis=1, ddof=1)),
        frac_zero=per_cohort(lambda v: np.mean(v == 0, axis=1)),
        quantile_levels=coarse.astype(np.float32),
        quantiles=per_cohort(lambda v: np.quantile(v, coarse, axis=1).T),
    )
    panel = dict(
        genes=genes[panel_rows], gene_index=panel_rows, cohorts=cohorts,
        quantile_levels=fine.astype(np.float32),
        quantiles=per_cohort(lambda v: np.quantile(v, fine, axis=1).T)[panel_rows],
        sample_ids=np.asarray([f"SYN-{i:04d}" for i in range(len(labels))]),
        sample_cohort_index=labels.astype(np.int16), values=x[panel_rows].astype(np.float32),
    )
    pca_rows = np.sort(np.argsort(-x.var(axis=1), kind="stable")[:300]).astype(np.int32)
    centred = x[pca_rows].T
    mean = centred.mean(axis=0)
    _, singular, rows = np.linalg.svd(centred - mean, full_matrices=False)
    components = rows[:8]
    coords = (centred - mean) @ components.T
    k = 5
    distance = np.linalg.norm(coords[:, None] - coords[None], axis=2)
    np.fill_diagonal(distance, np.inf)
    projection = dict(
        cohorts=cohorts, universe_genes=genes, pca_genes=genes[pca_rows], pca_gene_index=pca_rows,
        pca_mean=mean.astype(np.float32), pca_components=components.astype(np.float32),
        explained_variance_ratio=(singular[:8] ** 2 / (singular ** 2).sum()).astype(np.float32),
        ref_pca=coords.astype(np.float32), ref_tsne=coords[:, :2].astype(np.float32),
        ref_cohort_index=labels.astype(np.int16), ref_sample_ids=panel["sample_ids"],
        ref_knn_mean_distance_sorted=np.sort(np.sort(distance, axis=1)[:, :k].mean(axis=1)
                                             ).astype(np.float32),
        knn_k=np.int32(k), zero_tpm_threshold=np.float64(1e-4), renormalize_total=np.float64(1e6),
        min_gene_coverage=np.float64(0.5), min_pca_gene_coverage=np.float64(0.8),
    )
    return {"genome_stats.npz": stats, "panel.npz": panel, "projection.npz": projection}


def write_manifest(directory: Path, **overrides) -> dict:
    """(Re)describe the files in ``directory`` with a consistent bundle_id."""
    files = {}
    for path in sorted(directory.glob("*.npz")):
        with np.load(path, allow_pickle=True) as data:
            layout = {a: dict(shape=list(data[a].shape), dtype=data[a].dtype.str) for a in data.files}
        files[path.name] = dict(sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                                bytes=path.stat().st_size, arrays=layout)
    manifest = dict(schema_version="1", method_version="1", units="log2(TPM+1)", files=files)
    manifest.update(overrides)
    manifest["bundle_id"] = bundle_id(manifest)
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return manifest


def write_bundle(directory: Path) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    for name, arrays in _arrays().items():
        np.savez_compressed(directory / name, **arrays)
    return write_manifest(directory)
