"""Build the per-sample reference bundle from Toil TPM or from a prepared matrix."""

import hashlib
import json
import os
import shutil
import tempfile
import time
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import numpy as np

from . import COHORTS, METHOD_VERSION, PARAMS, SCHEMA_VERSION, projection, sources
from . import bundle as bundles
from . import matrix as matrices
from .panel import load_panel
from .stats import cohort_stats, quantile_levels, subsample

PACKAGE = Path(__file__).parent
MATRIX_KEYS = ("x", "genes", "sample_ids", "labels", "cohorts")


def code_sha256():
    digest = hashlib.sha256()
    for path in sorted(PACKAGE.glob("*.py")) + [PACKAGE / "sources.json"]:
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def versions():
    result = {}
    for name in ("numpy", "openTSNE", "scikit-learn"):
        try:
            result[name] = version(name)
        except PackageNotFoundError:
            result[name] = None
    return result


def load_matrix(path):
    with np.load(path, allow_pickle=False) as data:
        missing = set(MATRIX_KEYS) - set(data.files)
        if missing:
            raise ValueError(f"Matrix file is missing arrays {sorted(missing)}")
        return {key: data[key] for key in MATRIX_KEYS}


def load_cached_matrix(target, sidecar):
    """(matrix, mapping) if the cache entry matches its recorded checksum, else None.

    A missing, corrupt or unrecorded entry is deleted so the caller rebuilds it.
    """
    try:
        record = json.loads(sidecar.read_text())
        valid = (
            target.stat().st_size == record["matrix_bytes"]
            and bundles.sha256(target) == record["matrix_sha256"]
        )
    except (OSError, ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        if target.exists() or sidecar.exists():
            print(f"Discarding unverifiable cached matrix {target}", flush=True)
        target.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)
        return None
    return load_matrix(target), record["mapping"]


def save_cached_matrix(target, sidecar, result, mapping):
    """Write matrix then checksum sidecar via unique temporary files and renames."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".npz", dir=target.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            np.savez(stream, **result)
        record = dict(
            matrix_sha256=bundles.sha256(partial),
            matrix_bytes=os.path.getsize(partial),
            mapping=mapping,
        )
        os.replace(partial, target)
        handle, partial = tempfile.mkstemp(prefix=f".{sidecar.stem}.", suffix=".json",
                                           dir=target.parent)  # fmt: skip
        with os.fdopen(handle, "w") as stream:
            json.dump(record, stream, indent=2)
        os.replace(partial, sidecar)
    finally:
        Path(partial).unlink(missing_ok=True)


def prepare_matrix(cache, commit, params=PARAMS):
    """Download (cached) and parse the Toil matrix; cache the parsed result by inputs."""
    cache = Path(cache)
    toil = sources.fetch_pinned("expression", cache)
    probemap = sources.fetch_pinned("probemap", cache)
    hgnc, hgnc_pin = sources.fetch_hgnc(cache)
    case_lists = sources.fetch_case_lists(commit, cache)
    inputs = dict(
        verified=True,
        expression=dict(sources.SOURCES["expression"]),
        probemap=dict(sources.SOURCES["probemap"]),
        hgnc=dict(url=hgnc_pin["url"], sha256=hgnc_pin["sha256"]),
        datahub=dict(
            commit=commit,
            case_list=sources.SOURCES["case_list"],
            case_lists_sha256={c: sha for c, (sha, _) in case_lists.items()},
        ),
    )
    key = hashlib.sha256(
        json.dumps(
            dict(
                inputs=inputs,
                method=METHOD_VERSION,
                code=[
                    hashlib.sha256((PACKAGE / name).read_bytes()).hexdigest()
                    for name in ("matrix.py", "placement.py", "sources.py")
                ],
                zero=params["zero_tpm_threshold"],
                total=params["renormalize_total"],
            ),
            sort_keys=True,
        ).encode()
    ).hexdigest()
    target = cache / "matrix" / f"{key}.npz"
    sidecar = target.with_suffix(".json")
    cached = load_cached_matrix(target, sidecar)
    if cached is not None:
        print(f"Using verified cached matrix {target}", flush=True)
        return cached[0], inputs, cached[1]

    started = time.monotonic()
    columns = matrices.toil_header(toil)[1:]
    indices, labels, samples = matrices.select_samples(
        columns, {cohort: text for cohort, (_, text) in case_lists.items()}
    )
    probe = np.loadtxt(probemap, dtype=str, delimiter="\t", skiprows=1, usecols=(0, 1))
    by_ensembl, approved = matrices.hgnc_tables(hgnc)
    symbols, mapping = matrices.map_genes(probe[:, 0], probe[:, 1], by_ensembl, approved)
    symbol_of = {row: symbol for row, symbol in zip(probe[:, 0], symbols, strict=True) if symbol}
    print(f"Parsing Toil matrix: {len(samples)} samples, {len(symbol_of)} rows", flush=True)
    raw, ids = matrices.read_toil(toil, set(symbol_of), indices)
    genes, tpm = matrices.aggregate(matrices.toil_to_tpm(raw), [symbol_of[i] for i in ids])
    del raw
    x = matrices.normalize(tpm, params["renormalize_total"], params["zero_tpm_threshold"])
    del tpm
    mapping.update(
        toil_rows_kept=len(ids),
        universe_genes=len(genes),
        toil_samples=len(columns),
        selected_samples=len(samples),
        parse_seconds=round(time.monotonic() - started, 1),
    )
    result = dict(
        x=x, genes=genes.astype(str), sample_ids=np.asarray(samples, dtype=str),
        labels=labels, cohorts=np.asarray(COHORTS, dtype=str),
    )  # fmt: skip
    save_cached_matrix(target, sidecar, result, mapping)
    return result, inputs, mapping


def build_from_matrix(
    data, out, *, params=PARAMS, panel=None, inputs=None, mapping=None, embed=None, n_jobs=1
):
    """Write a verified bundle to ``out`` from genes x samples log2(TPM+1) ``data``."""
    started = time.monotonic()
    params = {**PARAMS, **params}
    x = np.asarray(data["x"], dtype=np.float32)
    genes = [str(g) for g in data["genes"]]
    cohorts = [str(c) for c in data["cohorts"]]
    labels = np.asarray(data["labels"], dtype=np.int64)
    sample_ids = np.asarray(data["sample_ids"], dtype=str)
    if x.shape != (len(genes), len(sample_ids)) or labels.shape != (len(sample_ids),):
        raise ValueError("Matrix, genes, samples and labels disagree in shape")
    if len(set(genes)) != len(genes) or len(set(sample_ids)) != len(sample_ids):
        raise ValueError("Gene symbols and sample ids must be unique")
    panel = load_panel() if panel is None else list(panel)
    out = Path(out).absolute()
    if out.exists():
        raise FileExistsError(f"{out} exists; choose a new output directory")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Unique per build, beside the destination (same filesystem, so the final rename is
    # atomic); only this build's own staging directory is ever removed.
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.", suffix=".partial", dir=out.parent))
    try:
        manifest = _write_bundle(
            staging, x, genes, cohorts, labels, sample_ids, panel, params, inputs, mapping,
            embed, n_jobs, started,
        )  # fmt: skip
        publish(staging, out)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return manifest


def publish(staging, out):
    """Atomically rename ``staging`` to ``out``; never replace an existing output."""
    if out.exists():
        raise FileExistsError(f"{out} exists; choose a new output directory")
    try:
        # os.rename refuses a non-empty destination directory; the guard above covers
        # files and the race leaves at worst an empty directory created by someone else.
        os.rename(staging, out)
    except OSError as error:
        raise FileExistsError(f"{out} appeared during the build; not replacing it") from error


def _write_bundle(
    staging, x, genes, cohorts, labels, sample_ids, panel, params, inputs, mapping, embed,
    n_jobs, started,
):  # fmt: skip
    layouts = {}

    print("Genome-wide cohort statistics", flush=True)
    coarse = quantile_levels(params["coarse_quantile_points"])
    stats = cohort_stats(x, labels, len(cohorts), coarse)
    layouts["genome_stats.npz"] = bundles.write_npz(
        staging / "genome_stats.npz",
        dict(genes=np.asarray(genes), cohorts=np.asarray(cohorts),
             quantile_levels=coarse.astype(np.float32), **stats),
    )  # fmt: skip

    print("Panel genes", flush=True)
    position = {gene: i for i, gene in enumerate(genes)}
    present = [g for g in panel if g in position]
    missing = [g for g in panel if g not in position]
    gene_index = np.asarray([position[g] for g in present], dtype=np.int32)
    fine = quantile_levels(params["fine_quantile_points"])
    panel_x = x[gene_index]
    chosen = subsample(labels, len(cohorts), params["panel_subsample_per_cohort"], params["seed"])
    layouts["panel.npz"] = bundles.write_npz(
        staging / "panel.npz",
        dict(
            genes=np.asarray(present, dtype=str),
            gene_index=gene_index,
            cohorts=np.asarray(cohorts),
            quantile_levels=fine.astype(np.float32),
            quantiles=cohort_stats(panel_x, labels, len(cohorts), fine)["quantiles"],
            sample_ids=sample_ids[chosen],
            sample_cohort_index=labels[chosen].astype(np.int16),
            values=panel_x[:, chosen],
        ),
    )

    print("PCA", flush=True)
    pca_index = projection.top_variable(x, params["pca_top_variable_genes"]).astype(np.int32)
    mean, components, coords, ratio = projection.fit_pca(
        x[pca_index].T, params["pca_components"]
    )
    mean, components = mean.astype(np.float32), components.astype(np.float32)
    coords = coords.astype(np.float32)
    print("t-SNE", flush=True)
    embed = embed or (
        lambda c: projection.tsne(c, params["tsne_perplexity"], params["tsne_seed"], n_jobs)
    )
    embedding = np.asarray(embed(coords), dtype=np.float32)
    print("Leave-one-out kNN", flush=True)
    k = params["knn_k"]
    predicted, knn_distance = projection.leave_one_out(coords, labels, len(cohorts), k)
    qc = dict(
        leave_one_out_knn=dict(
            k=k,
            space="pca",
            protocol=dict(
                feature_selection="full_reference",
                pca_fit="full_reference",
                held_out="neighbour_vote_only",
                description=(
                    "Top-variable genes and the PCA are fitted on all reference samples, "
                    "including the held-out one; only the held-out sample's own vote is "
                    "removed from its neighbours. Optimistic relative to a fully nested "
                    "cross-validation."
                ),
            ),
            **projection.accuracy_by_cohort(labels, predicted, cohorts),
        ),
        knn_mean_distance_quantiles={
            str(q): round(float(np.quantile(knn_distance, q)), 4)
            for q in (0.5, 0.9, 0.95, 0.99)
        },
        pca_explained_variance=round(float(ratio.sum()), 4),
    )
    layouts["projection.npz"] = bundles.write_npz(
        staging / "projection.npz",
        dict(
            cohorts=np.asarray(cohorts),
            universe_genes=np.asarray(genes),
            pca_genes=np.asarray(genes)[pca_index],
            pca_gene_index=pca_index,
            pca_mean=mean,
            pca_components=components,
            explained_variance_ratio=ratio.astype(np.float32),
            ref_pca=coords,
            ref_tsne=embedding,
            ref_cohort_index=labels.astype(np.int16),
            ref_sample_ids=sample_ids,
            ref_knn_mean_distance_sorted=np.sort(knn_distance).astype(np.float32),
            knn_k=np.int32(k),
            zero_tpm_threshold=np.float64(params["zero_tpm_threshold"]),
            renormalize_total=np.float64(params["renormalize_total"]),
            min_gene_coverage=np.float64(params["min_gene_coverage"]),
            min_pca_gene_coverage=np.float64(params["min_pca_gene_coverage"]),
        ),
    )

    manifest = dict(
        schema_version=SCHEMA_VERSION,
        method_version=METHOD_VERSION,
        bundle_id=None,
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        units=params["units"],
        params=params,
        sources=inputs or dict(verified=False, note="matrix supplied by the caller"),
        gene_mapping=mapping or {},
        code=dict(sha256=code_sha256(), versions=versions()),
        counts=dict(
            genes=len(genes),
            samples=len(sample_ids),
            cohorts=len(cohorts),
            samples_per_cohort={c: int(n) for c, n in zip(cohorts, stats["n"], strict=True)},
            panel_genes=len(present),
            panel_genes_missing=missing,
            panel_subsample=len(chosen),
            pca_genes=len(pca_index),
            pca_components=int(components.shape[0]),
        ),
        qc=qc,
        files=bundles.describe(staging, layouts),
        build_seconds=None,
    )
    manifest["bundle_id"] = bundles.bundle_id(manifest)
    manifest["build_seconds"] = round(time.monotonic() - started, 1)
    (staging / bundles.MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    bundles.verify(staging)
    return manifest
