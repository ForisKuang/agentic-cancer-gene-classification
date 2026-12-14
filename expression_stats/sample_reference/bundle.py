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


def bundle_id(manifest):
    """Content identity: schema, method, params, code and every file digest."""
    payload = dict(
        schema_version=manifest["schema_version"],
        method_version=manifest["method_version"],
        params=manifest["params"],
        code_sha256=manifest["code"]["sha256"],
        files={name: entry["sha256"] for name, entry in manifest["files"].items()},
    )
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def verify(directory):
    """Check digests, sizes, required arrays and pickle-free loading; return manifest."""
    directory = Path(directory)
    manifest = json.loads((directory / MANIFEST).read_text())
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported schema_version {manifest.get('schema_version')!r}")
    if set(manifest["files"]) != set(REQUIRED):
        raise ValueError(f"Bundle files {sorted(manifest['files'])} != {sorted(REQUIRED)}")
    for name, entry in manifest["files"].items():
        path = directory / name
        if path.stat().st_size != entry["bytes"] or sha256(path) != entry["sha256"]:
            raise ValueError(f"Integrity failure: {name}")
        with np.load(path, allow_pickle=False) as data:
            missing = set(REQUIRED[name]) - set(data.files)
            if missing:
                raise ValueError(f"{name} is missing arrays {sorted(missing)}")
            for array, layout in entry["arrays"].items():
                if list(data[array].shape) != layout["shape"]:
                    raise ValueError(f"{name}:{array} shape differs from the manifest")
    if bundle_id(manifest) != manifest["bundle_id"]:
        raise ValueError("bundle_id does not match the bundle contents")
    return manifest
