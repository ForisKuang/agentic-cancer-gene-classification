import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.convert_rna_adc_knowledge import (
    DATA, OUTPUT, PROGRAMS, WORKBOOK, convert, hgnc_symbols, parse_markers,
)
from src.expression_context import adc_knowledge
from src.expression_context.adc_knowledge import (
    Actionability,
    _tier,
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
    assert sum(adc.status == "late_stage" for adc in kb.adcs) == 9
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


@pytest.fixture
def fixed_target_file(tmp_path, monkeypatch):
    approved = adc_knowledge._DATA / "hgnc_approved_symbols.txt"
    (tmp_path / approved.name).write_bytes(approved.read_bytes())
    knowledge = load_knowledge()
    monkeypatch.setattr(adc_knowledge, "load_knowledge", lambda: knowledge)
    monkeypatch.setattr(adc_knowledge, "_DATA", tmp_path)
    adc_knowledge._fixed_target_overrides.cache_clear()
    yield tmp_path / "fixed_targets.v2.json"
    adc_knowledge._fixed_target_overrides.cache_clear()


@pytest.mark.parametrize(
    "contents, error, message",
    [
        ('{"bladder":{"INVALID_GENE":"reason"}}', ValueError, "Invalid fixed target"),
        ('{"unknown":{"NECTIN4":"reason"}}', ValueError, "Unknown cancer ID"),
        ('{"bladder":{"NECTIN4":" "}}', ValueError, "Invalid fixed target"),
        ('{"bladder":', json.JSONDecodeError, "Expecting value"),
        (None, FileNotFoundError, "fixed_targets.v2.json"),
        ('{"bladder":{},"bladder":{}}', ValueError, "Duplicate JSON key"),
        ('{"bladder":{"NECTIN4":"one","NECTIN4":"two"}}', ValueError, "Duplicate JSON key"),
        (json.dumps({"bladder": dict.fromkeys(
            ("NECTIN4", "TACSTD2", "ERBB2", "ERBB3", "EGFR", "CD274", "DLL3"), "reason",
        )}), ValueError, "exceed max_fixed"),
    ],
)
def test_invalid_fixed_target_file_is_rejected(fixed_target_file, contents, error, message):
    if contents is not None:
        fixed_target_file.write_text(contents)
    with pytest.raises(error, match=message):
        adc_knowledge.fixed_target_rationale("bladder", "NECTIN4")


def test_bladder_targets_and_lineage():
    panel = adc_targets("Bladder")
    assert panel is adc_targets("BLCA")
    assert {item.symbol for item in panel.pan_targets} == {"NECTIN4", "TACSTD2"}
    assert {item.symbol for item in panel.fixed_targets} == {
        "NECTIN4", "TACSTD2", "ERBB2", "ERBB3", "EGFR", "CD274",
    }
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
    assert union["ANO1"].tier == Actionability.NO_ADC


def test_esophagogastric_fixed_target_fallback():
    panel = adc_targets("EG")
    assert panel.pan_targets == ()
    assert panel.fixed_targets == panel.subtype_targets
    targets = {item.symbol: item for item in panel.fixed_targets}
    assert set(targets) == {"CLDN18", "ERBB2", "MET", "EGFR"}
    assert targets["CLDN18"].tier == Actionability.LATE_STAGE
    assert targets["ERBB2"].tier == Actionability.APPROVED_THIS_CANCER
    assert targets["ERBB2"].approval_conditions == ("HER2 IHC 3+ solid tumors",)
    assert next(adc for adc in targets["ERBB2"].adcs if adc.tumor_agnostic
                ).tumor_agnostic_condition == "HER2 IHC 3+ solid tumors"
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


def test_non_adc_programs_do_not_contribute_actionability():
    panel = adc_targets("BLCA")
    union = {target.symbol: target for target in panel.any_cancer_targets}
    other = {target.symbol: target for target in panel.other_modalities}
    assert not {"ROBO1", "ITGB1"} & union.keys()
    for symbol, name, modality in (
        ("ROBO1", "ROBO1-targeted BiCAR NKT cells", "cell_therapy"),
        ("ITGB1", "OS2966", "antibody"),
    ):
        target = other[symbol]
        assert target.tier == Actionability.NO_ADC
        assert not target.adcs
        program, = target.other_modalities
        assert (program.name, program.modality) == (name, modality)
        assert any(p.source == "curated_override" for p in program.provenance)
    assert any(p.source == "dmt" for p in other["ROBO1"].provenance)

    cldn18 = union["CLDN18"]
    assert cldn18.tier == Actionability.LATE_STAGE
    assert {program.name for program in cldn18.adcs} == {
        "Sonesitatug vedotin (AZD0901)", "Arcotatug tavatecan (IBI343)",
    }
    assert [(program.name, program.modality) for program in cldn18.other_modalities] == [
        ("Zolbetuximab", "antibody"),
    ]
    dll3 = union["DLL3"]
    assert dll3.tier == Actionability.CLINICAL_ACTIVITY
    assert all(program.modality == "adc" for program in dll3.adcs)
    tarlatamab, = dll3.other_modalities
    assert (tarlatamab.name, tarlatamab.modality, tarlatamab.status) == (
        "Tarlatamab", "bispecific_t_cell_engager", "approved",
    )
    assert any(p.sheet == "Cross-cancer subtypes" and p.row == 2 for p in tarlatamab.provenance)
    assert any(
        program.name == "Briquilimab" and program.modality == "antibody"
        for program in union["KIT"].other_modalities
    )
    assert union["KIT"].tier == Actionability.DISCONTINUED_PRECLINICAL
    sigvotatug, = union["ITGB6"].adcs
    assert (sigvotatug.name, sigvotatug.modality, union["ITGB6"].tier) == (
        "Sigvotatug vedotin", "adc", Actionability.LATE_STAGE,
    )
    assert any(p.source == "dmt" for p in sigvotatug.provenance)


def test_workbook_non_adc_modalities():
    kb = load_knowledge()
    assert all(program.modality == "adc" for program in kb.adcs)
    expected = {
        "Dinutuximab": ("GD2", "antibody"),
        "Naxitamab": ("GD2", "antibody"),
        "Tebentafusp": ("PMEL", "bispecific_t_cell_engager"),
        "Zanidatamab": ("ERBB2", "antibody"),
        "Lu-177 vipivotide tetraxetan": ("FOLH1", "radioligand"),
    }
    actual = {
        program.name: (program.target_symbol, program.modality) for program in kb.other_programs
        if any(p.source == "workbook" for p in program.provenance)
    }
    assert expected.items() <= actual.items()


def test_tier_precedence_and_unknown():
    cancer = get_cancer_type("BLCA")
    met_programs = tuple(adc for adc in load_knowledge().adcs if adc.target_symbol == "MET")
    assert {adc.status for adc in met_programs} == {"approved", "late_stage"}
    approved = next(adc for adc in met_programs if adc.status == "approved")
    assert _tier(cancer, met_programs) == Actionability.APPROVED_OTHER
    assert _tier(cancer, tuple(reversed(met_programs))) == Actionability.APPROVED_OTHER
    assert _tier(cancer, (approved.model_copy(update={"status": "unknown"}),)) == Actionability.NO_ADC


def test_curated_adc_statuses():
    kb = load_knowledge()
    programs = {adc.name: adc for adc in kb.adcs}
    assert all(programs[name].status_basis for name in PROGRAMS)
    panel = adc_targets("RCC")
    ca9 = next(target for target in panel.subtype_targets if target.symbol == "CA9")
    assert ca9.tier == Actionability.DISCONTINUED_PRECLINICAL
    pivekimab = programs["Pivekimab sunirine"]
    assert pivekimab.status == "approved" and not pivekimab.approval_cancers
    assert "BPDCN" in (pivekimab.approval_mapping_note or "")
    assert {p.name for p in kb.other_programs if p.status == "approved"} >= {
        "Zolbetuximab", "Tebentafusp", "Lu-177 vipivotide tetraxetan",
    }


def test_hgnc_allow_list_and_normalization_report():
    kb = load_knowledge()
    markers = [
        marker
        for cancer in kb.cancer_types for row in (*cancer.subtypes, *cancer.pan_rows)
        for marker in row.markers
    ]
    markers.extend(marker for group in kb.cross_cancer_classes for marker in group.defining_genes)
    assert {m.symbol for m in markers if m.kind == "gene"} <= hgnc_symbols()
    assert parse_markers("MSI, TLS") == ([], ["MSI", "TLS"])
    assert "where B cells or TLS" in {entry.removed for entry in kb.normalization_fragments}
    assert any(entry.removed.casefold() == "immune-response genes:"
               for entry in kb.normalization_fragments)


def test_provenance_and_workbook_checksum_rejection(tmp_path):
    snapshot = load_knowledge()
    dmt = ROOT / "src/expression_context/dmt_adc_index.json"
    assert snapshot.dmt_adc_index_sha256 == hashlib.sha256(dmt.read_bytes()).hexdigest()
    corrupted = tmp_path / WORKBOOK
    corrupted.write_bytes((DATA / WORKBOOK).read_bytes() + b"invalid")
    with pytest.raises(ValueError, match="Workbook SHA-256 mismatch"):
        convert(corrupted)


def test_all_adc_programs_have_known_status():
    kb = load_knowledge()
    unknown_adcs = [
        program.name for program in (*kb.adcs, *kb.other_programs)
        if program.modality == "adc" and program.status == "unknown"
    ]
    assert not unknown_adcs
