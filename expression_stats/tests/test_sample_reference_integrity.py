"""Regression tests for the PR #204 review: normalisation parity, coverage gating, k
calibration, source/cache integrity, bundle identity and concurrent staging."""

import hashlib
import json

import numpy as np
import pytest
from sample_reference_fixtures import SMALL_PARAMS, draw_tpm, first_two, synthetic

from sample_reference import COHORTS, bundle, matrix, placement, sources
from sample_reference import build as builds
from sample_reference.__main__ import main
from sample_reference.build import build_from_matrix

PANEL = ["G0001", "G0030"]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("bundle") / "v1"
    build_from_matrix(synthetic(), out, params=SMALL_PARAMS, panel=PANEL, embed=first_two)
    return out


@pytest.fixture
def model(built):
    return placement.load_model(built / "projection.npz")


def copy_bundle(src, dst):
    dst.mkdir()
    for path in src.iterdir():
        (dst / path.name).write_bytes(path.read_bytes())
    return dst


def genes(n=240):
    return [f"G{i:04d}" for i in range(n)]


# 1. One normalisation, same order of operations, for build and placement.


def test_duplicate_rows_below_threshold_count_once_summed_in_both_paths():
    # Two rows of one symbol, each below the 1e-4 zero threshold, above it once summed.
    linear = np.asarray([[6e-5], [6e-5], [10.0], [5.0]])
    symbols = ["DUP", "DUP", "B", "C"]
    universe, summed = matrix.aggregate(linear, symbols)
    reference = matrix.normalize(summed, 1e6, 1e-4)[:, 0].astype(np.float64)
    upload, present = placement.normalize_sample(symbols, linear[:, 0], universe)
    assert universe.tolist() == ["B", "C", "DUP"] and present.all()
    assert reference[2] > 0  # summed 1.2e-4 survives the threshold in the build...
    assert np.allclose(upload, reference, rtol=1e-6)  # ...and identically for an upload


def test_build_path_does_not_threshold_rows_before_summing(tmp_path):
    raw = np.log2(np.asarray([[6e-5], [6e-5]]) + 0.001).round(4).astype(np.float32)
    linear = matrix.toil_to_tpm(raw)
    assert np.all(linear > 0)  # no per-row zeroing
    _, summed = matrix.aggregate(np.vstack([linear, [[1.0]]]), ["DUP", "DUP", "B"])
    assert matrix.normalize(summed, 1e6, 1e-4)[1, 0] > 0


# 2. Coverage gate.


def test_zero_pca_coverage_withholds_the_cohort_call(model):
    pca_genes = set(np.asarray(model["universe_genes"])[model["pca_gene_index"]])
    keep = [g for g in genes() if g not in pca_genes]
    tpm = np.full(len(keep), 50.0)
    result = placement.place(keep, tpm, model)
    assert result["status"] == "insufficient_coverage"
    assert result["pca_gene_coverage"] == 0.0
    assert result["cohort"] is None and result["vote_fractions"] is None
    assert result["tsne"] is None and result["neighbors"] == []
    assert result["distance_percentile"] is None


def test_no_universe_genes_is_insufficient_coverage_not_an_error(model):
    result = placement.place(["NOT_A_GENE"], [5.0], model)
    assert result["status"] == "insufficient_coverage" and result["gene_coverage"] == 0.0


def test_coverage_thresholds_are_inclusive_and_stored_in_the_model(model):
    assert float(model["min_gene_coverage"]) == 0.5
    assert float(model["min_pca_gene_coverage"]) == 0.8
    tpm = draw_tpm(np.random.default_rng(3), 0, 1)[:, 0]
    pca_index = sorted(model["pca_gene_index"].tolist())
    assert len(pca_index) == 150

    def place_without(dropped):
        keep = [i for i in range(len(tpm)) if i not in set(dropped)]
        return placement.place([genes()[i] for i in keep], tpm[keep], model)

    boundary = place_without(pca_index[:30])  # 120 / 150 = 0.8 exactly
    assert boundary["pca_gene_coverage"] == pytest.approx(0.8)
    assert boundary["status"] == "ok" and boundary["cohort"] is not None
    below = place_without(pca_index[:31])
    assert below["status"] == "insufficient_coverage" and below["cohort"] is None


# 3. Distance percentile is calibrated only for the bundle's k.


def test_overridden_k_reports_percentile_unavailable(model):
    tpm = draw_tpm(np.random.default_rng(11), 1, 1)[:, 0]
    default = placement.place(genes(), tpm, model)
    assert default["distance_percentile_status"] == "ok"
    assert default["distance_percentile"] is not None
    other = placement.place(genes(), tpm, model, k=int(model["knn_k"]) + 2)
    assert other["k"] == int(model["knn_k"]) + 2 and other["status"] == "ok"
    assert other["cohort"] == "BBB" and len(other["neighbors"]) == other["k"]
    assert other["distance_percentile"] is None
    assert other["distance_percentile_status"] == "uncalibrated_k"
    same = placement.place(genes(), tpm, model, k=int(model["knn_k"]))
    assert same["distance_percentile"] == default["distance_percentile"]


# 4. Source and cache integrity.


@pytest.fixture
def pinned_case_lists(monkeypatch):
    texts = {c: f"case_list_ids: TCGA-AA-{i:04d}-01\n".encode() for i, c in enumerate(COHORTS)}
    commit = "b" * 40
    pins = dict(
        datahub_commit=commit,
        sha256={c: hashlib.sha256(t).hexdigest() for c, t in texts.items()},
    )
    monkeypatch.setitem(sources.SOURCES, "case_lists", pins)
    calls = []

    def pinned_bytes(commit, relative):
        calls.append(relative)
        cohort = relative.split("/")[1].split("_")[0].upper()
        return texts[cohort]

    monkeypatch.setattr(sources.fetch, "pinned_bytes", pinned_bytes)
    return commit, texts, calls


def test_case_lists_are_verified_against_pins(tmp_path, pinned_case_lists):
    commit, texts, calls = pinned_case_lists
    first = sources.fetch_case_lists(commit, tmp_path)
    assert len(calls) == 32 and first["BRCA"][1] == texts["BRCA"].decode()
    # A tampered cached file is detected and re-downloaded; untouched ones are reused.
    name = "cases_RNA_Seq_v2_mRNA.txt"
    cached = tmp_path / "case_lists" / commit / sources.study_id("BRCA") / name
    cached.write_text("case_list_ids: TCGA-EVIL-0001-01\n")
    again = sources.fetch_case_lists(commit, tmp_path)
    assert calls[32:] == [f"public/{sources.study_id('BRCA')}/case_lists/{name}"]
    assert again == first and cached.read_bytes() == texts["BRCA"]


def test_case_list_download_mismatch_and_unpinned_commit_fail(
    tmp_path, pinned_case_lists, monkeypatch
):
    commit, _, _ = pinned_case_lists
    with pytest.raises(ValueError, match="pinned for datahub commit"):
        sources.fetch_case_lists("c" * 40, tmp_path)
    monkeypatch.setattr(sources.fetch, "pinned_bytes", lambda commit, relative: b"changed\n")
    with pytest.raises(ValueError, match="integrity failure"):
        sources.fetch_case_lists(commit, tmp_path)


def test_real_case_list_pins_cover_every_cohort_at_the_pinned_commit():
    pins = sources.SOURCES["case_lists"]
    assert set(pins["sha256"]) == set(COHORTS)
    assert all(len(v) == 64 for v in pins["sha256"].values())
    root = builds.PACKAGE.parent
    assert pins["datahub_commit"] == (root / "datahub-commit.txt").read_text().strip()


def test_matrix_cache_is_checksum_verified_and_rebuilt_on_mismatch(tmp_path):
    target, sidecar = tmp_path / "m.npz", tmp_path / "m.json"
    data = {key: synthetic()[key] for key in builds.MATRIX_KEYS}
    builds.save_cached_matrix(target, sidecar, data, dict(universe_genes=240))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["m.json", "m.npz"]  # no partials
    loaded, mapping = builds.load_cached_matrix(target, sidecar)
    assert np.array_equal(loaded["x"], data["x"]) and mapping == dict(universe_genes=240)
    # Same-size corruption is caught by the checksum and the entry is discarded.
    blob = bytearray(target.read_bytes())
    blob[len(blob) // 2] ^= 0xFF
    target.write_bytes(bytes(blob))
    assert builds.load_cached_matrix(target, sidecar) is None
    assert not target.exists() and not sidecar.exists()
    # A legacy sidecar without a checksum is never trusted.
    builds.save_cached_matrix(target, sidecar, data, {})
    sidecar.write_text(json.dumps(dict(universe_genes=240)))
    assert builds.load_cached_matrix(target, sidecar) is None


def test_cli_matrix_builds_are_marked_unverified_with_input_digest(tmp_path, capsys):
    matrix_path = tmp_path / "matrix.npz"
    np.savez(matrix_path, **synthetic())
    out = tmp_path / "bundle"
    pytest.importorskip("openTSNE")
    args = ["build", "--matrix", str(matrix_path), "--out", str(out), "--k", "5",
            "--components", "8", "--top-genes", "120", "--perplexity", "10"]  # fmt: skip
    assert main(args) == 0
    capsys.readouterr()
    found = json.loads((out / "manifest.json").read_text())["sources"]
    assert found == dict(
        verified=False,
        kind="prepared_matrix",
        matrix_file="matrix.npz",
        matrix_sha256=bundle.sha256(matrix_path),
        matrix_bytes=matrix_path.stat().st_size,
    )


# 5. Bundle identity covers provenance; placement verifies first.


@pytest.mark.parametrize(
    "edit",
    [
        lambda m: m.__setitem__("units", "log2(FPKM+1)"),
        lambda m: m["sources"].__setitem__("note", "forged"),
        lambda m: m["params"].__setitem__("knn_k", 99),
        lambda m: m["counts"].__setitem__("samples", 1),
    ],
    ids=["units", "sources", "params", "counts"],
)
def test_manifest_only_edits_fail_verify(built, tmp_path, edit):
    copy = copy_bundle(built, tmp_path / "copy")
    manifest = json.loads((copy / "manifest.json").read_text())
    edit(manifest)
    (copy / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="bundle_id"):
        bundle.verify(copy)


def rewrite_manifest(path, edit):
    manifest = json.loads((path / "manifest.json").read_text())
    edit(manifest)
    manifest["bundle_id"] = bundle.bundle_id(manifest)  # a consistent forgery
    (path / "manifest.json").write_text(json.dumps(manifest))


def test_layout_must_list_required_arrays_with_matching_dtype(built, tmp_path):
    copy = copy_bundle(built, tmp_path / "missing")
    rewrite_manifest(copy, lambda m: m["files"]["projection.npz"]["arrays"].pop("knn_k"))
    with pytest.raises(ValueError, match="lacks required arrays"):
        bundle.verify(copy)
    copy = copy_bundle(built, tmp_path / "dtype")
    rewrite_manifest(
        copy, lambda m: m["files"]["genome_stats.npz"]["arrays"]["median"].update(dtype="<f8")
    )
    with pytest.raises(ValueError, match="shape/dtype"):
        bundle.verify(copy)


def test_cli_place_refuses_a_tampered_bundle(built, tmp_path):
    copy = copy_bundle(built, tmp_path / "copy")
    data = bytearray((copy / "projection.npz").read_bytes())
    data[-10] ^= 0xFF
    (copy / "projection.npz").write_bytes(bytes(data))
    sample = tmp_path / "sample.tsv"
    sample.write_text("G0001\t5\n")
    with pytest.raises(ValueError, match="Integrity"):
        main(["place", str(copy), str(sample)])


# 6. Concurrent builds use private staging directories.


def test_staging_is_private_and_failed_builds_clean_only_their_own(tmp_path):
    other = tmp_path / ".v1.someone-else.partial"
    other.mkdir()
    (other / "keep").write_text("another build's work")
    legacy = tmp_path / "v1.partial"  # the old shared name is never touched
    legacy.mkdir()

    def boom(coords):
        raise RuntimeError("embedding failed")

    with pytest.raises(RuntimeError):
        build_from_matrix(synthetic(), tmp_path / "v1", params=SMALL_PARAMS, panel=PANEL,
                          embed=boom)  # fmt: skip
    assert sorted(p.name for p in tmp_path.iterdir()) == [other.name, "v1.partial"]
    assert (other / "keep").read_text() == "another build's work"
    build_from_matrix(synthetic(), tmp_path / "v1", params=SMALL_PARAMS, panel=PANEL,
                      embed=first_two)  # fmt: skip
    assert sorted(p.name for p in tmp_path.iterdir()) == [other.name, "v1", "v1.partial"]
    bundle.verify(tmp_path / "v1")


def test_publish_never_replaces_an_output_that_appeared_meanwhile(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "manifest.json").write_text("{}")
    out = tmp_path / "out"
    out.mkdir()
    (out / "manifest.json").write_text("theirs")
    with pytest.raises(FileExistsError):
        builds.publish(staging, out)
    assert (out / "manifest.json").read_text() == "theirs"


def test_publish_turns_a_lost_rename_race_into_file_exists(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    staging.mkdir()

    def lost_race(src, dst):
        raise OSError(66, "Directory not empty")

    monkeypatch.setattr(builds.os, "rename", lost_race)
    with pytest.raises(FileExistsError, match="appeared during the build"):
        builds.publish(staging, tmp_path / "out")
    assert staging.exists()  # the caller, not publish, removes its own staging
