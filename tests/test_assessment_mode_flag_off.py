"""Assessment mode OFF must leave the normal pipeline byte-identical.

The golden file tests/fixtures/assessment_mode/flag_off_golden.json was
generated from this module's ``run_snapshot`` on the commit BEFORE assessment
mode existed (origin/main 0d84fbf), so it pins "today's" behaviour: the JSON
of the AnnotationResult and of the payload written to the gene cache. Only
wall-clock values (run id, timestamps, timings) are normalised away.

All network and LLM boundaries are faked; nothing here calls NCBI or Claude.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from src.models.schema import LiteratureRecord, ResolvedGene
from src.pipeline import orchestrator, synthesis

GOLDEN = Path(__file__).parent / "fixtures" / "assessment_mode" / "flag_off_golden.json"
# Raw serialized bytes (key order, separators, number formatting), also from 0d84fbf.
GOLDEN_BYTES = Path(__file__).parent / "fixtures" / "assessment_mode" / "flag_off_golden_bytes.txt"
SYNTHETIC_ASSESSMENTS = (
    Path(__file__).parent / "fixtures" / "assessment_mode" / "synthetic_assessments.jsonl"
)

_RECORDS = [
    LiteratureRecord(
        pmid="90000001",
        title="SYNTHGENE1 mutations drive proliferation in a synthetic lung cancer cohort",
        abstract=(
            "SYNTHGENE1 somatic mutation was associated with poor survival in a cohort of "
            "patients with lung adenocarcinoma. Knockdown reduced proliferation."
        ),
        journal="Synthetic J Oncol",
        publication_types=["Journal Article"],
        publication_year=2024,
    ),
    LiteratureRecord(
        pmid="90000002",
        title="SYNTHGENE1 expression in synthetic breast tumors",
        abstract="SYNTHGENE1 overexpression was observed in breast cancer patients and cell lines.",
        journal="Synthetic Cancer Res",
        publication_types=["Journal Article"],
        publication_year=2023,
    ),
]


class _GeneMap(dict):
    inputs: dict = {}


class _RecordingStore:
    """Gene-cache store double: no cached rows; records every save."""

    def __init__(self):
        self.saved = []

    async def get_gene_annotation(self, gene, tumor_type=None):
        return None

    async def save_gene_annotation(self, annotation, updated_at, tumor_type=None):
        self.saved.append(
            {"gene": annotation.gene, "tumor_type": tumor_type, "payload": annotation.model_dump()}
        )

    async def mark_gene_pubmed_checked(self, *args, **kwargs):
        return None

    async def get_current_gene_curations(self, *args, **kwargs):
        return {}


_VOLATILE_KEYS = {"run_id", "timestamp", "timings_ms", "cached_at", "last_pubmed_checked_at",
                  "date_annotated"}


def _normalise(value):
    if isinstance(value, dict):
        return {
            key: ("<volatile>" if key in _VOLATILE_KEYS else _normalise(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalise(item) for item in value]
    return value


async def run_snapshot(monkeypatch) -> dict:
    """Run the normal pipeline for one gene with every external boundary faked."""

    async def fake_normalize_fusions(_inputs, **_kwargs):
        gene_map = _GeneMap()
        gene_map["SYNTHGENE1"] = (
            ResolvedGene(
                input_symbol="SYNTHGENE1",
                canonical_symbol="SYNTHGENE1",
                hgnc_id="HGNC:999001",
                name="synthetic gene one",
                resolved=True,
            ),
            ["SYNTHGENE1"],
        )
        return gene_map

    async def fake_retrieve_literature(gene, fusions, **_kwargs):
        return list(_RECORDS), 1

    async def fake_oncokb(gene, lookup=None):
        return False

    async def fake_complete_with_tool(**kwargs):
        return {
            "cancer_associated": True,
            "insufficient_evidence": False,
            "cancer_association_rationale": "Mutation and expression evidence in lung and breast cancer.",
            "gene_summary": (
                "SYNTHGENE1 mutation associates with survival in lung adenocarcinoma "
                "(PMID 90000001) and is overexpressed in breast cancer (PMID 90000002)."
            ),
            "citations": ["90000001", "90000002"],
            "supporting_quotes": [
                {"pmid": "90000001", "quote": "Knockdown reduced proliferation."}
            ],
        }

    monkeypatch.setattr(orchestrator, "normalize_fusions", fake_normalize_fusions)
    monkeypatch.setattr(orchestrator, "retrieve_literature", fake_retrieve_literature)
    monkeypatch.setattr(orchestrator, "check_oncokb_membership", fake_oncokb)
    monkeypatch.setattr(orchestrator, "get_msk_genie_prevalence", lambda gene: None)
    monkeypatch.setattr(synthesis, "complete_with_tool", fake_complete_with_tool)
    monkeypatch.setattr(orchestrator.settings, "gene_cache_enabled", True)
    monkeypatch.setattr(orchestrator.settings, "pmid_distillation_enabled", False)
    monkeypatch.setattr(orchestrator.settings, "synthesis_model_escalation", False)

    store = _RecordingStore()
    result = await orchestrator.run_pipeline(["SYNTHGENE1"], run_store=store)
    return _normalise({"result": result.model_dump(), "result_json": json.loads(
        result.model_dump_json()), "saved": store.saved})


_VOLATILE_RAW = [
    (re.compile(r'("(?:run_id|timestamp|cached_at|last_pubmed_checked_at|date_annotated)":\s*)'
                r'(?:"[^"]*"|null)'), r'\1"<volatile>"'),
    (re.compile(r'("timings_ms":\s*)\{[^{}]*\}'), r'\1{"<volatile>": 0}'),
]


def _normalise_raw(text: str) -> str:
    for pattern, replacement in _VOLATILE_RAW:
        text = pattern.sub(replacement, text)
    return text


async def run_snapshot_bytes(monkeypatch) -> str:
    """Byte-level form: AnnotationResult.model_dump_json() and each gene-cache
    payload exactly as RunStore.save_gene_annotation serializes it."""
    captured = {}
    real_run_pipeline = orchestrator.run_pipeline

    async def capture(*args, **kwargs):
        result = await real_run_pipeline(*args, **kwargs)
        captured["result"] = result
        captured["store"] = kwargs["run_store"]
        return result

    monkeypatch.setattr(orchestrator, "run_pipeline", capture)
    await run_snapshot(monkeypatch)
    lines = [captured["result"].model_dump_json()]
    lines += [json.dumps(saved["payload"]) for saved in captured["store"].saved]
    return _normalise_raw("\n".join(lines)) + "\n"


async def test_flag_off_matches_pre_assessment_golden_bytes(monkeypatch):
    assert await run_snapshot_bytes(monkeypatch) == GOLDEN_BYTES.read_text()


async def test_flag_off_matches_pre_assessment_golden(monkeypatch):
    snapshot = await run_snapshot(monkeypatch)
    assert snapshot == json.loads(GOLDEN.read_text())


async def test_flag_off_ignores_a_configured_file_that_assesses_the_gene(monkeypatch):
    """Even with a valid file assessing SYNTHGENE1 configured, OFF means today's output."""
    from src.pipeline import assessments

    # The synthetic fixture would otherwise be usable for SYNTHGENE1 (HGNC:999001).
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_enabled", False)
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_file", str(SYNTHETIC_ASSESSMENTS))
    monkeypatch.setattr(orchestrator.settings, "assessment_mode_allow_synthetic", True)

    def must_not_load(_path):
        raise AssertionError("assessment file loaded with assessment mode off")

    monkeypatch.setattr(assessments, "get_assessment_index", must_not_load)
    snapshot = await run_snapshot(monkeypatch)
    assert snapshot == json.loads(GOLDEN.read_text())
