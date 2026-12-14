import gzip
import json

import numpy as np
import pytest

from sample_reference import COHORTS, build, matrix, sources

HGNC = (
    "hgnc_id\tsymbol\tstatus\tlocus_group\tensembl_gene_id\n"
    "HGNC:1\tERBB2\tApproved\tprotein-coding gene\tENSG00000141736\n"
    "HGNC:2\tGATA3\tApproved\tprotein-coding gene\tENSG00000107485\n"
    "HGNC:3\tNKX2-1\tApproved\tprotein-coding gene\t\n"
    "HGNC:4\tMALAT1\tApproved\tnon-coding RNA\tENSG00000251562\n"
    "HGNC:5\tOLD1\tSymbol Withdrawn\tprotein-coding gene\tENSG00000000001\n"
    "HGNC:6\tCD99\tApproved\tprotein-coding gene\tENSG00000002586\n"
)
PROBES = [
    ("ENSG00000141736.13", "ERBB2"),
    ("ENSG00000107485.15", "GATA3"),
    ("ENSG00000999999.1", "NKX2-1"),  # unknown id, approved GENCODE name -> fallback
    ("ENSG00000251562.7", "MALAT1"),  # non-coding: not in the universe
    ("ENSG00000000001.1", "OLD1"),  # withdrawn
    ("ENSG00000002586.17", "CD99"),
    ("ENSG00000002586.17_PAR_Y", "CD99"),  # PAR_Y copy dropped
    ("ENSG00000888888.2", "ERBB2"),  # second id whose GENCODE name is ERBB2 -> summed
]


@pytest.fixture
def hgnc_file(tmp_path):
    path = tmp_path / "hgnc.tsv"
    path.write_text(HGNC)
    return path


def test_hgnc_tables_and_gene_mapping(hgnc_file):
    by_ensembl, approved = matrix.hgnc_tables(hgnc_file)
    assert by_ensembl == {
        "ENSG00000141736": "ERBB2",
        "ENSG00000107485": "GATA3",
        "ENSG00000002586": "CD99",
    }
    assert approved == {"ERBB2", "GATA3", "NKX2-1", "CD99"}
    ids, names = zip(*PROBES, strict=True)
    symbols, counts = matrix.map_genes(ids, names, by_ensembl, approved)
    assert symbols == ["ERBB2", "GATA3", "NKX2-1", "", "", "CD99", "", "ERBB2"]
    assert counts == dict(rows=8, by_ensembl=3, by_gencode_name=2, unmapped=2, par_y=1)


def case_list(samples):
    return "cancer_study_identifier: x\ncase_list_ids: " + "\t".join(samples) + "\n"


def all_case_lists(**members):
    return {cohort: case_list(members.get(cohort, [])) for cohort in COHORTS}


def test_select_samples_one_primary_per_patient_in_cohort_order():
    columns = [
        "TCGA-AA-0001-01", "TCGA-AA-0001-11", "TCGA-AA-0002-01", "TCGA-AA-0002-02",
        "TCGA-BB-0003-03", "TCGA-BB-0004-01", "TCGA-CC-0005-01", "TCGA-DD-0006-01",
    ]  # fmt: skip
    lists = all_case_lists(
        BRCA=["TCGA-AA-0001-01", "TCGA-AA-0001-11", "TCGA-AA-0002-02", "TCGA-ZZ-9999-01"],
        LAML=["TCGA-BB-0003-03", "TCGA-BB-0004-01"],
        LUAD=["TCGA-CC-0005-01", "TCGA-AA-0001-01"],  # patient already used by BRCA
        ACC=["TCGA-DD-0006-01"],
    )
    indices, labels, samples = matrix.select_samples(columns, lists)
    assert samples == ["TCGA-DD-0006-01", "TCGA-AA-0001-01", "TCGA-BB-0003-03", "TCGA-CC-0005-01"]
    assert [COHORTS[i] for i in labels] == ["ACC", "BRCA", "LAML", "LUAD"]
    assert [columns[i] for i in indices] == samples


def write_toil(path, rows, samples):
    with gzip.open(path, "wt") as stream:
        stream.write("sample\t" + "\t".join(samples) + "\n")
        for name, values in rows:
            stream.write(name + "\t" + "\t".join(f"{v:.4f}" for v in values) + "\n")


def test_read_toil_to_tpm_aggregate_and_normalize(tmp_path):
    samples = ["S1", "S2", "S3"]
    tpm = {
        "ENSG00000141736.13": [100.0, 0.0, 5.0],
        "ENSG00000107485.15": [50.0, 200.0, 0.0],
        "ENSG00000251562.7": [999.0, 999.0, 999.0],
        "ENSG00000888888.2": [10.0, 0.0, 5.0],
    }
    rows = [(name, np.log2(np.asarray(v) + 0.001)) for name, v in tpm.items()]
    path = tmp_path / "toil"  # cache objects have no .gz suffix
    write_toil(path, rows, samples)
    assert matrix.toil_header(path)[1:] == samples
    keep = {"ENSG00000141736.13", "ENSG00000107485.15", "ENSG00000888888.2"}
    raw, ids = matrix.read_toil(path, keep, [2, 0], chunksize=2)
    assert ids == ["ENSG00000141736.13", "ENSG00000107485.15", "ENSG00000888888.2"]
    assert raw.dtype == np.float32 and raw.shape == (3, 2)
    linear = matrix.toil_to_tpm(raw)
    assert linear[0].tolist() == pytest.approx([5.0, 100.0], rel=1e-3)
    assert abs(linear[1, 0]) < 1e-6  # log2(0 + 0.001): only rounding noise is left
    genes, summed = matrix.aggregate(linear, ["ERBB2", "GATA3", "ERBB2"])
    assert genes.tolist() == ["ERBB2", "GATA3"]
    assert summed[0].tolist() == pytest.approx([10.0, 110.0], rel=1e-3)
    x = matrix.normalize(summed, 1e6, 1e-4)
    assert x.dtype == np.float32
    assert np.allclose((np.exp2(x.astype(np.float64)) - 1).sum(axis=0), 1e6, rtol=1e-5)
    assert x[1, 0] == 0
    with pytest.raises(ValueError, match="no expression"):
        matrix.normalize(np.zeros((2, 1)), 1e6, 1e-4)


def test_prepare_matrix_end_to_end_and_cache(tmp_path, hgnc_file, monkeypatch):
    samples = ["TCGA-AA-0001-01", "TCGA-AA-0002-01", "TCGA-AA-0003-11", "TCGA-BB-0004-03"]
    rows = [(probe, np.log2(np.asarray([1.0, 2.0, 3.0, 4.0]) * (i + 1) + 0.001))
            for i, (probe, _) in enumerate(PROBES)]  # fmt: skip
    toil, probemap = tmp_path / "toil", tmp_path / "probemap"
    write_toil(toil, rows, samples)
    probemap.write_text(
        "id\tgene\tchrom\tchromStart\tchromEnd\tstrand\n"
        + "".join(f"{i}\t{g}\tchr1\t1\t2\t+\n" for i, g in PROBES)
    )
    paths = dict(expression=toil, probemap=probemap)
    monkeypatch.setattr(sources, "fetch_pinned", lambda name, cache: paths[name])
    monkeypatch.setattr(
        sources, "fetch_hgnc", lambda cache: (hgnc_file, dict(url="u", sha256="h"))
    )
    lists = all_case_lists(BRCA=samples[:3], LAML=samples[3:])
    monkeypatch.setattr(
        sources,
        "fetch_case_lists",
        lambda commit, cache: {c: ("sha-" + c, text) for c, text in lists.items()},
    )
    data, inputs, mapping, timings = build.prepare_matrix(tmp_path / "cache", "a" * 40)
    assert timings["matrix_cache"] == "miss" and timings["parse_seconds"] >= 0
    assert "parse_seconds" not in mapping  # timing never enters hashed provenance
    assert data["genes"].tolist() == ["CD99", "ERBB2", "GATA3", "NKX2-1"]
    assert data["sample_ids"].tolist() == [samples[0], samples[1], samples[3]]
    assert [COHORTS[i] for i in data["labels"]] == ["BRCA", "BRCA", "LAML"]
    assert np.allclose((np.exp2(data["x"].astype(float)) - 1).sum(axis=0), 1e6, rtol=1e-5)
    assert inputs["datahub"]["case_lists_sha256"]["BRCA"] == "sha-BRCA"
    assert mapping["universe_genes"] == 4 and mapping["par_y"] == 1
    # Second call is served from the parsed-matrix cache without re-reading Toil.
    monkeypatch.setattr(matrix, "read_toil", lambda *a, **k: pytest.fail("not cached"))
    again, _, mapping_again, timings_again = build.prepare_matrix(tmp_path / "cache", "a" * 40)
    assert np.array_equal(again["x"], data["x"]) and mapping_again == json.loads(
        json.dumps(mapping)
    )
    assert timings_again == dict(matrix_cache="hit", parse_seconds=timings["parse_seconds"])


def test_pinned_sources_are_reviewed():
    for name in ("expression", "probemap"):
        pin = sources.SOURCES[name]
        assert len(pin["sha256"]) == 64 and pin["bytes"] > 0
        assert pin["url"].startswith("https://toil.xenahubs.net/download/")
    assert sources.study_id("COADREAD") == "coadread_tcga_pan_can_atlas_2018"
    assert len(COHORTS) == 32 and "COADREAD" in COHORTS and "COAD" not in COHORTS
