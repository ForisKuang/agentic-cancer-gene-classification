import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.convert_rna_adc_knowledge import DATA, OUTPUT, WORKBOOK, parse_markers
from src.expression_context.adc_knowledge import (
    Actionability,
    adc_targets,
    get_cancer_type,
    lineage_panel,
    load_knowledge,
    subtype_markers,
)

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.no_real_redis


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("SLC39A6 (LIV-1), MME (CD10), ADGRG1 (GPR56), CSPG4 (NG2), MELTF (CD228)",
         ["SLC39A6", "MME", "ADGRG1", "CSPG4", "MELTF"]),
        ("TROP2; Nectin-4; CD30; CLDN18.2", ["TACSTD2", "NECTIN4", "TNFRSF8", "CLDN18"]),
        ("—; NA; See pan-B row; As LumP", []),
    ],
)
def test_parse_markers(raw, expected):
    markers, unresolved = parse_markers(raw)
    assert [marker["symbol"] for marker in markers] == expected
    assert not unresolved


def test_marker_directions_kinds_and_raw():
    value = "Low ASCL1/NEUROD1, DLL3; MELTF (CD228), EGFR-mutant enriched; E2F targets, GD2"
    markers, unresolved = parse_markers(value)
    assert [(m["symbol"], m["direction"], m["kind"]) for m in markers] == [
        ("ASCL1", "low", "gene"), ("NEUROD1", "low", "gene"), ("DLL3", "low", "gene"),
        ("MELTF", "high", "gene"), ("EGFR", "high", "genomic"),
        ("E2F targets", "high", "gene_family"), ("GD2", "high", "non_gene"),
    ]
    assert markers[3]["raw"] == "MELTF (CD228)"
    assert not unresolved
    assert parse_markers("low endothelial genes")[1] == ["low endothelial genes"]


def test_snapshot_and_lookup():
    kb = load_knowledge()
    assert kb.workbook_sha256 == hashlib.sha256((DATA / WORKBOOK).read_bytes()).hexdigest()
    assert len(kb.cancer_types) == 21
    assert len(kb.cross_cancer_classes) == 10
    assert sum(adc.status == "approved" for adc in kb.adcs) == 15
    assert sum(adc.status == "late_stage" for adc in kb.adcs) == 4  # Includes a row in CRC.
    assert kb.unresolved_tokens
    assert {item.provenance.sheet for item in kb.unresolved_tokens} == {"Subtypes x ADCs"}
    assert get_cancer_type("Bladder") is get_cancer_type("BLCA")
    assert get_cancer_type("luad") is get_cancer_type("NSCLC")
    assert get_cancer_type("SCLC").tcga_cohorts == ()
    assert get_cancer_type("neuroblastoma").notes == ("No TCGA cohort mapping.",)
    assert {m.symbol for m in subtype_markers("Bladder", "Neuroendocrine-like")} >= {"CHGA", "SYP"}
    assert subtype_markers("BLCA", "NE-like") == subtype_markers("BLCA", "Neuroendocrine-like")
    gcb = get_cancer_type("DLBC").subtypes[0]
    assert gcb.approved_adcs == ()
    assert "See pan-B row" in gcb.notes


def test_bladder_targets_and_lineage():
    panel = adc_targets("Bladder")
    assert panel is adc_targets("BLCA")
    assert {item.symbol for item in panel.fixed_targets} == {"NECTIN4", "TACSTD2"}
    assert panel.pan_targets == panel.fixed_targets
    fixed = {item.symbol: item for item in panel.fixed_targets}
    assert fixed["NECTIN4"].tier == Actionability.APPROVED_THIS_CANCER
    assert fixed["TACSTD2"].tier == Actionability.APPROVED_OTHER
    assert any(p.sheet == "Subtypes x ADCs" and p.row == 112 for p in fixed["NECTIN4"].provenance)
    class_targets = {
        item.symbol: item for item in panel.class_linked_targets if "Neuroendocrine" in item.classes
    }
    for symbol in ("DLL3", "SEZ6"):
        assert "Neuroendocrine-like" in class_targets[symbol].subtypes
        assert class_targets[symbol].tier == Actionability.CLINICAL_ACTIVITY
        assert any(p.sheet == "Cross-cancer subtypes" and p.row == 2
                   for p in class_targets[symbol].provenance)
    groups = {group.name: group for group in lineage_panel("bladder")}
    neuroendocrine = groups["Neuroendocrine"]
    assert neuroendocrine.subtypes == ("Neuroendocrine-like",)
    assert {"NCAM1", "SEZ6", "DLL3"} <= {item.marker.symbol for item in neuroendocrine.markers}
    assert {
        item.marker.symbol for group in groups.values() for item in group.markers
        if item.provenance.source == "curated_supplement"
    } == {"NCAM1", "FOXA1", "UPK1A"}
    assert all(item.marker.kind == "gene" for group in groups.values() for item in group.markers)
    union = {item.symbol: item for item in panel.any_cancer_targets}
    assert any(p.source == "dmt" for p in union["ANO1"].provenance)
    assert union["ANO1"].tier == Actionability.DISCONTINUED_PRECLINICAL


def test_esophagogastric_fixed_target_fallback():
    panel = adc_targets("EG")
    assert panel.pan_targets == ()
    assert panel.fixed_targets == panel.subtype_targets
    targets = {item.symbol: item for item in panel.fixed_targets}
    assert set(targets) == {"CLDN18", "ERBB2", "MET", "EGFR"}
    assert targets["CLDN18"].tier == Actionability.LATE_STAGE
    assert targets["ERBB2"].tier == Actionability.APPROVED_THIS_CANCER
    for cancer in ("EG", "Hepatobiliary", "Germ cell", "Soft tissue sarcoma"):
        assert not get_cancer_type(cancer).pan_rows


def test_converter_is_idempotent(tmp_path):
    output = tmp_path / OUTPUT
    subprocess.run(
        [sys.executable, "-I", "scripts/convert_rna_adc_knowledge.py", "--output", str(output)],
        cwd=ROOT,
        check=True,
    )
    assert output.read_bytes() == (DATA / OUTPUT).read_bytes()
