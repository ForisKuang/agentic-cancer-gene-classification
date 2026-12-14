"""Bundle files: compressed .npz arrays (no object dtype) and a JSON manifest."""

import hashlib
import json
from pathlib import Path

import numpy as np

from . import SCHEMA_VERSION
from .placement import MODEL_KEYS

MANIFEST = "manifest.json"
REQUIRED = {
    "genome_stats.npz": (
        "genes", "cohorts", "n", "median", "mad", "mean", "sd", "frac_zero",
        "quantile_levels", "quantiles",
    ),
    "panel.npz": (
        "genes", "gene_index", "cohorts", "quantile_levels", "quantiles", "sample_ids",
        "sample_cohort_index", "values",
    ),
    "projection.npz": MODEL_KEYS + ("pca_genes", "explained_variance_ratio"),
}  # fmt: skip


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_npz(path, arrays):
    """Write arrays; strings become fixed-width unicode so loading needs no pickle."""
    clean = {}
    for name, value in arrays.items():
        value = np.asarray(value)
        if value.dtype == object:
            value = value.astype(str)
        clean[name] = value
    with Path(path).open("wb") as stream:
        np.savez_compressed(stream, **clean)
    return {name: dict(shape=list(v.shape), dtype=v.dtype.str) for name, v in clean.items()}


def describe(directory, layouts):
    directory = Path(directory)
    return {
        name: dict(sha256=sha256(directory / name), bytes=(directory / name).stat().st_size,
                   arrays=layouts[name])
        for name in sorted(layouts)
    }  # fmt: skip


# Fields that legitimately differ between byte-identical rebuilds; everything else in
# the manifest (sources, units, params, mapping, counts, qc, code, files) is identity.
# ``timings`` holds every wall-clock measurement (parse, build) and nothing else.
VOLATILE = ("bundle_id", "generated_at", "timings")


def bundle_id(manifest):
    """Content identity: SHA-256 of the canonical manifest minus volatile fields.

    It covers every file digest and every provenance/interpretation field, so editing
    e.g. ``sources`` or ``units`` in the manifest alone fails verification.
    """
    payload = {key: value for key, value in manifest.items() if key not in VOLATILE}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def verify(directory):
    """Check identity, digests, sizes and every array's presence, dtype and shape.

    Each file's manifest layout must list exactly the arrays in the file, including all
    required ones; arrays load without pickles. Returns the manifest.
    """
    directory = Path(directory)
    manifest = json.loads((directory / MANIFEST).read_text())
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported schema_version {manifest.get('schema_version')!r}")
    if bundle_id(manifest) != manifest.get("bundle_id"):
        raise ValueError("bundle_id does not match the manifest contents")
    files = manifest.get("files") or {}
    if set(files) != set(REQUIRED):
        raise ValueError(f"Bundle files {sorted(files)} != {sorted(REQUIRED)}")
    for name, entry in files.items():
        path = directory / name
        if path.stat().st_size != entry["bytes"] or sha256(path) != entry["sha256"]:
            raise ValueError(f"Integrity failure: {name}")
        layout = entry.get("arrays") or {}
        missing = set(REQUIRED[name]) - set(layout)
        if missing:
            raise ValueError(f"{name} manifest layout lacks required arrays {sorted(missing)}")
        with np.load(path, allow_pickle=False) as data:
            if set(data.files) != set(layout):
                raise ValueError(f"{name} arrays differ from the manifest layout")
            for array, spec in layout.items():
                value = data[array]
                if list(value.shape) != spec["shape"] or value.dtype.str != spec["dtype"]:
                    raise ValueError(f"{name}:{array} shape/dtype differs from the manifest")
    return manifest
