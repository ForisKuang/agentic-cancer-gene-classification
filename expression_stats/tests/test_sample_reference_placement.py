import ast
import json
from pathlib import Path

import numpy as np
import pytest
from sample_reference_fixtures import COHORTS, SMALL_PARAMS, draw_tpm, first_two, synthetic

import sample_reference
from sample_reference import bundle, placement, projection
from sample_reference.__main__ import main
from sample_reference.build import build_from_matrix

PANEL = ["G0001", "G0030", "G0100", "NOT_A_GENE"]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("bundle") / "v1"
    manifest = build_from_matrix(
        synthetic(), out, params=SMALL_PARAMS, panel=PANEL, embed=first_two
    )
    return out, manifest


def test_placement_module_imports_only_numpy():
    tree = ast.parse(Path(placement.__file__).read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add("." * node.level + (node.module or ""))
    assert names == {"numpy"}


def test_normalize_sample_renormalises_over_universe():
    universe = np.asarray(["A", "B", "C", "D"])
    x, present = placement.normalize_sample(
        ["a", "B", "B", "X", "C"], [100.0, 50.0, 50.0, 1e6, 0.00001], universe
    )
    assert present.tolist() == [True, True, True, False]
    assert np.isnan(x[3])
    # X is outside the universe; C is below the zero threshold; A and B share 1e6.
    assert np.exp2(x[:3]) - 1 == pytest.approx([5e5, 5e5, 0.0])
    with pytest.raises(ValueError, match="no expression"):
        placement.normalize_sample(["X"], [5.0], universe)
    with pytest.raises(ValueError, match="non-negative"):
        placement.normalize_sample(["A"], [-1.0], universe)
    with pytest.raises(ValueError, match="one TPM"):
        placement.normalize_sample(["A", "B"], [1.0], universe)


def test_project_imputes_missing_with_mean():
    mean = np.asarray([1.0, 2.0, 3.0])
    components = np.asarray([[1.0, 0.0, 0.0], [0.0, 1.0, 1.0]])
    assert placement.project([2.0, np.nan, 5.0], mean, components).tolist() == [1.0, 2.0]


def test_nearest_orders_by_distance_then_index():
    reference = np.asarray([[1.0], [0.0], [-1.0], [3.0]])
    order, distances = placement.nearest([0.0], reference, 3)
    assert order.tolist() == [1, 0, 2] and distances.tolist() == [0, 1, 1]
    with pytest.raises(ValueError):
        placement.nearest([0.0], reference, 5)


def test_vote_fractions_and_tie_break():
    fractions, top = placement.vote([0, 0, 1, 2], [1, 1, 1, 1], 3)
    assert fractions.tolist() == [0.5, 0.25, 0.25] and top == 0
    # 2-2 tie: cohort 2 has the smaller mean neighbour distance.
    assert placement.vote([0, 2, 0, 2], [1.0, 0.5, 2.0, 0.5], 3)[1] == 2
    # Full tie on count and distance: lower cohort index wins.
    assert placement.vote([1, 0], [1.0, 1.0], 2)[1] == 0


def test_tsne_position_is_inverse_distance_weighted():
    xy = np.asarray([[0.0, 0.0], [3.0, 0.0]])
    assert placement.tsne_position(xy, [1.0, 2.0]).tolist() == pytest.approx([1.0, 0.0])
    assert placement.tsne_position(xy, [0.0, 2.0]) == pytest.approx([0.0, 0.0], abs=1e-6)


def test_pca_is_deterministic_with_fixed_signs():
    rng = np.random.default_rng(3)
    samples = rng.normal(size=(40, 12))
    mean, components, coords, ratio = projection.fit_pca(samples, 4)
    assert np.allclose(components @ components.T, np.eye(4), atol=1e-10)
    assert np.allclose(coords, (samples - mean) @ components.T)
    assert np.all(np.diff(ratio) <= 0) and 0 < ratio.sum() <= 1
    for row in components:
        assert row[np.argmax(np.abs(row))] > 0
    again = projection.fit_pca(samples[:, :], 4)
    assert np.array_equal(again[1], components)


def test_top_variable_is_deterministic():
    x = np.asarray([[0, 0], [0, 4], [1, 3], [0, 4], [5, 5]], dtype=float)
    assert projection.top_variable(x, 2).tolist() == [1, 3]  # tie 1 vs 3 kept by index
    assert projection.top_variable(x, 10).tolist() == [0, 1, 2, 3, 4]


def test_bundle_contents_and_manifest(built):
    out, manifest = built
    assert bundle.verify(out) == manifest
    assert sorted(p.name for p in out.iterdir()) == [
        "genome_stats.npz", "manifest.json", "panel.npz", "projection.npz"
    ]  # fmt: skip
    assert manifest["schema_version"] == sample_reference.SCHEMA_VERSION
    assert manifest["units"] == "log2(TPM+1)"
    counts = manifest["counts"]
    assert counts["genes"] == 240 and counts["samples"] == 84 and counts["cohorts"] == 4
    assert counts["samples_per_cohort"] == dict(AAA=30, BBB=24, CCC=18, DDD=12)
    assert counts["panel_genes"] == 3 and counts["panel_genes_missing"] == ["NOT_A_GENE"]
    assert counts["panel_subsample"] == 40 and counts["pca_genes"] == 150
    assert manifest["qc"]["leave_one_out_knn"]["overall"] == 1.0
    for name, entry in manifest["files"].items():
        assert entry["bytes"] == (out / name).stat().st_size
        with np.load(out / name, allow_pickle=False) as data:  # never needs pickle
            assert all(data[a].dtype != object for a in data.files)
            assert set(entry["arrays"]) == set(data.files)
    with np.load(out / "genome_stats.npz", allow_pickle=False) as data:
        assert data["quantiles"].shape == (240, 4, 21) and data["median"].dtype == np.float32
        assert data["frac_zero"][-1].tolist() == [1, 1, 1, 1]
    with np.load(out / "panel.npz", allow_pickle=False) as data:
        assert data["genes"].tolist() == ["G0001", "G0030", "G0100"]
        assert data["quantiles"].shape == (3, 4, 101)
        assert data["values"].shape == (3, 40)
        assert np.bincount(data["sample_cohort_index"]).tolist() == [10, 10, 10, 10]
    # The bundle id is content-derived and excludes only volatile fields.
    assert manifest["bundle_id"] == bundle.bundle_id(
        dict(manifest, generated_at="later", timings=dict(build_seconds=1e9))
    )
    assert manifest["sources"]["verified"] is False  # in-memory matrix: no source chain
    protocol = manifest["qc"]["leave_one_out_knn"]["protocol"]
    assert protocol["feature_selection"] == protocol["pca_fit"] == "full_reference"
    assert protocol["held_out"] == "neighbour_vote_only"


def test_bundle_verification_detects_tampering(built, tmp_path):
    out, _ = built
    copy = tmp_path / "copy"
    copy.mkdir()
    for path in out.iterdir():
        (copy / path.name).write_bytes(path.read_bytes())
    bundle.verify(copy)
    data = bytearray((copy / "panel.npz").read_bytes())
    data[-10] ^= 0xFF
    (copy / "panel.npz").write_bytes(bytes(data))
    with pytest.raises(ValueError, match="Integrity"):
        bundle.verify(copy)


def test_existing_output_is_never_replaced(built):
    out, _ = built
    with pytest.raises(FileExistsError):
        build_from_matrix(synthetic(), out, params=SMALL_PARAMS, panel=PANEL, embed=first_two)


@pytest.mark.parametrize("cohort", range(len(COHORTS)))
def test_new_sample_from_cohort_is_voted_into_it(built, cohort):
    out, _ = built
    model = placement.load_model(out / "projection.npz")
    tpm = draw_tpm(np.random.default_rng(100 + cohort), cohort, 1)[:, 0]
    genes = [f"G{i:04d}" for i in range(len(tpm))]
    result = placement.place(genes, tpm, model)
    assert result["cohort"] == COHORTS[cohort]
    assert result["vote_fractions"][COHORTS[cohort]] >= 0.8
    assert sum(result["vote_fractions"].values()) == pytest.approx(1.0)
    assert len(result["neighbors"]) == SMALL_PARAMS["knn_k"]
    assert result["gene_coverage"] == 1.0 and result["pca_gene_coverage"] == 1.0
    assert result["status"] == "ok" and result["k"] == SMALL_PARAMS["knn_k"]
    assert 0 <= result["distance_percentile"] <= 1
    assert result["distance_percentile_status"] == "ok"
    # The t-SNE position lies within the neighbours' bounding box.
    neighbours = model["ref_tsne"][[n["index"] for n in result["neighbors"]]]
    assert np.all(result["tsne"] >= neighbours.min(axis=0) - 1e-6)
    assert np.all(result["tsne"] <= neighbours.max(axis=0) + 1e-6)


def test_reference_sample_round_trips_to_itself(built):
    out, _ = built
    data = synthetic()
    model = placement.load_model(out / "projection.npz")
    i = 37
    tpm = np.exp2(data["x"][:, i].astype(np.float64)) - 1
    result = placement.place(data["genes"], tpm, model)
    assert result["neighbors"][0]["sample_id"] == data["sample_ids"][i]
    assert result["neighbors"][0]["distance"] < 1e-3
    assert np.allclose(result["pca"], model["ref_pca"][i], atol=1e-3)


def test_missing_genes_are_reported_and_imputed(built):
    out, _ = built
    model = placement.load_model(out / "projection.npz")
    tpm = draw_tpm(np.random.default_rng(5), 2, 1)[:, 0]
    keep = np.arange(len(tpm)) % 10 != 0  # 90% coverage: above both thresholds
    genes = np.asarray([f"G{i:04d}" for i in range(len(tpm))])
    result = placement.place(genes[keep], tpm[keep], model)
    assert result["status"] == "ok" and result["cohort"] == "CCC"
    assert result["gene_coverage"] == pytest.approx(keep.mean())
    assert result["pca_gene_coverage"] < 1


def test_leave_one_out_matches_placement_rule():
    coords = np.asarray([[0.0], [0.1], [0.2], [5.0], [5.1], [5.3]])
    labels = np.asarray([0, 0, 1, 1, 1, 0])
    predicted, distance = projection.leave_one_out(coords, labels, 2, 2, chunk=4)
    assert predicted.tolist() == [0, 0, 0, 1, 1, 1]
    assert distance[0] == pytest.approx(0.15)
    summary = projection.accuracy_by_cohort(labels, predicted, ["X", "Y"])
    assert summary["overall"] == pytest.approx(4 / 6, abs=1e-4)
    assert summary["per_cohort"]["X"] == dict(n=3, accuracy=0.6667, confused_with={"Y": 1})


def test_real_opentsne_embedding_is_seeded(tmp_path):
    pytest.importorskip("openTSNE")
    coords = synthetic()["x"][:30].T.astype(np.float64)
    first = projection.tsne(coords, 30.0, seed=1)
    assert first.shape == (84, 2) and np.all(np.isfinite(first))
    assert np.allclose(first, projection.tsne(coords, 30.0, seed=1))


def test_cli_build_verify_and_place(tmp_path, capsys):
    data = synthetic()
    matrix_path = tmp_path / "matrix.npz"
    np.savez(matrix_path, **data)
    out = tmp_path / "bundle"
    args = ["build", "--matrix", str(matrix_path), "--out", str(out), "--k", "5",
            "--components", "8", "--top-genes", "120", "--perplexity", "10"]  # fmt: skip
    pytest.importorskip("openTSNE")
    assert main(args) == 0
    built = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert built["counts"]["samples"] == 84 and built["qc"] == 1.0
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["params"]["knn_k"] == 5 and manifest["counts"]["pca_components"] == 8
    assert manifest["counts"]["panel_genes"] == 0  # synthetic genes are not panel genes
    assert main(["verify", str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["bundle_id"] == manifest["bundle_id"]
    sample = tmp_path / "sample.tsv"
    tpm = draw_tpm(np.random.default_rng(9), 1, 1)[:, 0]
    sample.write_text("gene\ttpm\n" + "".join(f"G{i:04d}\t{v}\n" for i, v in enumerate(tpm)))
    assert main(["place", str(out), str(sample)]) == 0
    placed = json.loads(capsys.readouterr().out)
    assert placed["cohort"] == "BBB" and "pca" not in placed
