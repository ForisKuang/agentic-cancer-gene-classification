"""The reference bundle: verification, loading and per-gene reference statistics.

``load_bundle`` applies the checks of the producer's ``bundle.verify``
(bundle_id over the manifest, each file's size and SHA-256, array layouts, no
pickles) to the very bytes it then loads, so nothing is read unverified.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from src.expression_context.sample_analysis.config import AnalysisConfig
from src.expression_context.sample_analysis.models import Comparison
from src.expression_context.sample_analysis.placement import MODEL_KEYS

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1"
UNITS = "log2(TPM+1)"
MANIFEST = "manifest.json"
REQUIRED: Dict[str, Tuple[str, ...]] = {
    "genome_stats.npz": (
        "genes", "cohorts", "n", "median", "mad", "mean", "sd", "frac_zero",
        "quantile_levels", "quantiles",
    ),
    "panel.npz": (
        "genes", "gene_index", "cohorts", "quantile_levels", "quantiles", "sample_ids",
        "sample_cohort_index", "values",
    ),
    "projection.npz": MODEL_KEYS + ("pca_genes", "explained_variance_ratio"),
}
# What stays in memory; everything else is checked and dropped.
_KEEP: Dict[str, Tuple[str, ...]] = {
    "genome_stats.npz": ("genes", "cohorts", "n", "median", "mad", "quantile_levels", "quantiles"),
    "panel.npz": ("genes", "gene_index", "cohorts", "quantile_levels", "quantiles"),
    "projection.npz": MODEL_KEYS,
}
_VOLATILE = ("bundle_id", "generated_at", "timings")
# Points drawn from each cohort's quantile function to pool several cohorts.
POOL_POINTS = 200


class BundleInvalid(ValueError):
    pass


def bundle_id(manifest: Dict[str, Any]) -> str:
    payload = {key: value for key, value in manifest.items() if key not in _VOLATILE}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _load_file(path: Path, name: str, entry: Dict[str, Any]) -> Dict[str, np.ndarray]:
    if path.stat().st_size != entry["bytes"]:
        raise BundleInvalid(f"Integrity failure: {name}")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise BundleInvalid(f"Integrity failure: {name}")
    layout = entry.get("arrays") or {}
    missing = set(REQUIRED[name]) - set(layout)
    if missing:
        raise BundleInvalid(f"{name} manifest layout lacks required arrays {sorted(missing)}")
    kept = {}
    with np.load(io.BytesIO(data), allow_pickle=False) as arrays:
        if set(arrays.files) != set(layout):
            raise BundleInvalid(f"{name} arrays differ from the manifest layout")
        for array, spec in layout.items():
            value = arrays[array]
            if list(value.shape) != spec["shape"] or value.dtype.str != spec["dtype"]:
                raise BundleInvalid(f"{name}:{array} shape/dtype differs from the manifest")
            if array in _KEEP[name]:
                kept[array] = value
    return kept


def load_bundle(directory: str | Path) -> "Reference":
    """Verify and load; raises ``BundleInvalid``, or whatever a malformed file raises."""
    directory = Path(directory).expanduser()
    manifest = json.loads((directory / MANIFEST).read_text())
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise BundleInvalid(f"Unsupported schema_version {manifest.get('schema_version')!r}")
    if bundle_id(manifest) != manifest.get("bundle_id"):
        raise BundleInvalid("bundle_id does not match the manifest contents")
    if manifest.get("units") != UNITS:
        raise BundleInvalid(f"Unsupported units {manifest.get('units')!r}")
    files = manifest.get("files") or {}
    if set(files) != set(REQUIRED):
        raise BundleInvalid(f"Bundle files {sorted(files)} != {sorted(REQUIRED)}")
    loaded = {name: _load_file(directory / name, name, files[name]) for name in sorted(files)}
    return Reference(
        bundle_id=manifest["bundle_id"],
        stats=loaded["genome_stats.npz"],
        panel=loaded["panel.npz"],
        model=loaded["projection.npz"],
    )


def percentile_rank(x: float, values: np.ndarray, levels: np.ndarray) -> float:
    """Mid-rank CDF (0-1) of ``x`` under a quantile grid: the mean of P(X < x)
    and P(X <= x), linear between grid points. Ties matter: a gene that is zero
    in every sample gives 0.5 at zero, not 1."""
    left = int(np.searchsorted(values, x, side="left"))
    right = int(np.searchsorted(values, x, side="right"))
    if left < right:  # x equals grid points left..right-1
        return float(levels[left] + levels[right - 1]) / 2
    if left == 0:
        return 0.0
    if left == len(values):
        return 1.0
    low, high = float(values[left - 1]), float(values[left])
    fraction = (x - low) / (high - low)
    return float(levels[left - 1] + fraction * (levels[left] - levels[left - 1]))


def _weighted_median(values: np.ndarray, weights: np.ndarray) -> float:
    order = np.argsort(values, kind="stable")
    cumulative = np.cumsum(weights[order])
    index = int(np.searchsorted(cumulative, cumulative[-1] / 2))
    return float(values[order][min(index, len(values) - 1)])


class Reference:
    """A verified bundle in memory. Read-only, so safe to share between threads."""

    def __init__(self, *, bundle_id: str, stats: Dict[str, np.ndarray],
                 panel: Dict[str, np.ndarray], model: Dict[str, np.ndarray]) -> None:
        self.bundle_id = bundle_id
        self.model = model
        self.cohorts: List[str] = [str(c) for c in stats["cohorts"]]
        for name, other in (("panel.npz", panel), ("projection.npz", model)):
            if [str(c) for c in other["cohorts"]] != self.cohorts:
                raise BundleInvalid(f"{name} cohorts differ from genome_stats.npz")
        if not np.array_equal(stats["genes"], model["universe_genes"]):
            raise BundleInvalid("projection.npz genes differ from genome_stats.npz")
        if not np.array_equal(stats["genes"][panel["gene_index"]], panel["genes"]):
            raise BundleInvalid("panel.npz gene_index does not match its genes")
        self.gene_index = {str(gene): i for i, gene in enumerate(stats["genes"])}
        self._cohort_index = {cohort: i for i, cohort in enumerate(self.cohorts)}
        self._n = stats["n"]
        self._median = stats["median"]
        self._mad = stats["mad"]
        self._coarse = (stats["quantiles"], stats["quantile_levels"])
        self._fine = (panel["quantiles"], panel["quantile_levels"])
        self._fine_row = {int(row): i for i, row in enumerate(panel["gene_index"])}

    def has_cohort(self, cohort: str) -> bool:
        index = self._cohort_index.get(cohort)
        return index is not None and self._n[index] > 0

    def compare(self, gene: str, x: float, cohorts: Sequence[str],
                config: AnalysisConfig) -> Comparison:
        """``x`` against the given cohorts. One cohort: its stored median, MAD
        and quantiles. Several: a pool weighted by cohort size, approximated
        from their quantile grids (see ``_pool``)."""
        row = self.gene_index[gene]
        columns = [self._cohort_index[c] for c in cohorts if self.has_cohort(c)]
        fine = self._fine_row.get(row)
        if fine is None:
            grid, levels = self._coarse[0][row, columns], self._coarse[1]
        else:
            grid, levels = self._fine[0][fine, columns], self._fine[1]
        sizes = self._n[columns].astype(np.float64)
        if len(columns) == 1:
            median = float(self._median[row, columns[0]])
            mad = float(self._mad[row, columns[0]])
        else:
            median, mad = _pool(grid, levels, sizes)
        # The grids are float32: compare in float32 so that ties stay ties.
        x32 = float(np.float32(x))
        ranks = [percentile_rank(x32, values, levels) for values in grid]
        scale = config.mad_scale * mad
        return Comparison(
            cohorts=[self.cohorts[c] for c in columns],
            n_samples=int(sizes.sum()),
            median=median,
            mad=mad,
            z=(x - median) / max(scale, config.z_scale_floor),
            z_floor_applied=scale < config.z_scale_floor,
            percentile=100.0 * float(np.average(ranks, weights=sizes)),
            quantile_grid_points=len(levels),
            pooled=len(columns) > 1,
        )


def _pool(grid: np.ndarray, levels: np.ndarray, sizes: np.ndarray) -> Tuple[float, float]:
    """Approximate (median, MAD) of several cohorts taken together.

    The bundle keeps no pooled statistics, so each cohort is represented by
    ``POOL_POINTS`` evenly spaced points of its quantile function, each worth
    n/POOL_POINTS samples, and the weighted median and MAD of those are used."""
    targets = (np.arange(POOL_POINTS) + 0.5) / POOL_POINTS
    points = np.stack([np.interp(targets, levels, values) for values in grid])
    weights = np.repeat(sizes / POOL_POINTS, POOL_POINTS)
    flat = points.ravel()
    median = _weighted_median(flat, weights)
    return median, _weighted_median(np.abs(flat - median), weights)


NOT_CONFIGURED = "The sample reference is unavailable: no reference bundle is configured."
INVALID = "The sample reference is unavailable: the configured bundle could not be verified."


class ReferenceProvider:
    """Loads the configured bundle once per process, off the event loop.

    The outcome, good or bad, is kept until restart. ``unavailable_reason`` is
    safe to show to curators; details go to the log (they hold no sample data)."""

    def __init__(self, directory: Optional[str]) -> None:
        self._directory = directory
        self._lock = asyncio.Lock()
        self._done = directory is None
        self._reference: Optional[Reference] = None
        self.unavailable_reason: Optional[str] = NOT_CONFIGURED if directory is None else None

    @property
    def current(self) -> Optional[Reference]:
        """The loaded bundle, or None while loading or when unavailable."""
        return self._reference

    async def get(self) -> Optional[Reference]:
        async with self._lock:
            if not self._done:
                try:
                    self._reference = await asyncio.to_thread(load_bundle, self._directory)
                    logger.info("Sample reference bundle %s loaded", self._reference.bundle_id)
                except Exception as exc:  # missing, malformed or tampered: never fatal
                    self.unavailable_reason = INVALID
                    logger.error("Sample reference bundle rejected (%s: %s)",
                                 type(exc).__name__, exc)
                self._done = True
            return self._reference
