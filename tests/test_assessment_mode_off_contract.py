"""With assessment mode OFF, the API contract, imports and DB schema match main.

- No assessment module is imported (nothing is constructed) unless the flag is on.
- OpenAPI has no assessment surface at all, with the flag off or on:
  GeneAnnotation.external_assessment and .external_evidence are SkipJsonSchema
  and are documented in docs/schemas/external-*.schema.json instead. (Verified once
  byte-for-byte against origin/main 0d84fbf's app.openapi() when this was
  written; these tests guard the properties that made that true.)
- RunStore startup issues no assessment DDL unless the flag is on.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.config import settings
from src.models.schema import GeneAnnotation

ROOT = Path(__file__).resolve().parents[1]
_ASSESSMENT_MODULES = (
    "src.pipeline.assessment_mode",
    "src.pipeline.assessments",
    "src.models.gene_assessment",
    "src.models.external_assessment",
)


def test_flag_off_import_of_app_and_pipeline_loads_no_assessment_code():
    env = {
        **os.environ,
        "ASSESSMENT_MODE_ENABLED": "false",
        "REDIS_URL": "redis://127.0.0.1:1/0",
        "DD_TRACE_ENABLED": "false",
    }
    code = (
        "import json, sys\n"
        "import src.main, src.pipeline.orchestrator, src.pipeline.run_store\n"
        "print(json.dumps(sorted(m for m in sys.modules if 'assessment' in m)))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    loaded = json.loads(proc.stdout.strip().splitlines()[-1])
    assert loaded == []


def test_orchestrator_has_no_module_level_assessment_references():
    from src.pipeline import orchestrator

    assert not any(name in vars(orchestrator) for name in ("assessment_mode", "load_assessment_index_for_run"))


@pytest.fixture
def fresh_openapi():
    from src.main import app

    app.openapi_schema = None
    yield app
    app.openapi_schema = None


# Pre-existing "assessment" wording owned by other features, as (component,
# property): the fusion oncogenicity classification's qualitative_assessment
# field (with its "Qualitative Assessment" title). Exempt only at exactly this
# path; the same name anywhere else is still assessment-mode surface.
_UNRELATED_ASSESSMENT_PROPERTIES = (("FusionOncogenicityClassification", "qualitative_assessment"),)


def _assessment_scan_text(schema: dict) -> str:
    """The schema as lowercase JSON, minus the known unrelated properties (on a copy)."""
    scanned = copy.deepcopy(schema)
    components = scanned.get("components", {}).get("schemas", {})
    for component, prop in _UNRELATED_ASSESSMENT_PROPERTIES:
        model = components.get(component, {})
        model.get("properties", {}).pop(prop, None)
        if prop in model.get("required", []):
            model["required"].remove(prop)
    return json.dumps(scanned).lower()


@pytest.mark.parametrize("enabled", [False, True])
def test_openapi_has_no_assessment_surface(monkeypatch, fresh_openapi, enabled):
    monkeypatch.setattr(settings, "assessment_mode_enabled", enabled)
    schema = fresh_openapi.openapi()
    before = copy.deepcopy(schema)
    assert "assessment" not in _assessment_scan_text(schema)
    assert schema == before  # the exemption never edits the served schema
    components = schema["components"]["schemas"]
    props = components["GeneAnnotation"]["properties"]
    assert set(props) == set(GeneAnnotation.model_fields) - {"external_assessment", "external_evidence"}
    assert "external_evidence" not in json.dumps(schema)
    assert "run_id" not in components["EnrichmentRequest"]["properties"]
    # The serializer that omits the unset field must not split the schema.
    assert not [name for name in components if name.startswith("GeneAnnotation-")]


def test_assessment_scan_still_catches_the_exempt_name_on_another_model(fresh_openapi):
    schema = fresh_openapi.openapi()
    assert "assessment" not in _assessment_scan_text(schema)
    planted = copy.deepcopy(schema)
    planted["components"]["schemas"]["GeneAnnotation"]["properties"]["qualitative_assessment"] = {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "title": "Qualitative Assessment",
    }
    assert "qualitative_assessment" in _assessment_scan_text(planted)


@pytest.mark.parametrize("field", ["external_assessment", "external_evidence"])
def test_unset_external_record_is_omitted_and_set_one_round_trips(field):
    assert field not in GeneAnnotation(gene="X").model_dump()
    assert field not in GeneAnnotation(gene="X").model_dump_json()
    dumped = GeneAnnotation(gene="X", **{field: {"producer": "p"}}).model_dump()
    assert {"external_assessment", "external_evidence"} & set(dumped) == {field}
    assert getattr(GeneAnnotation(**dumped), field) == {"producer": "p"}


class _RecordingCursor:
    def __init__(self, statements):
        self.statements = statements

    async def execute(self, sql, *args):
        self.statements.append(" ".join(sql.split()))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _RecordingPool:
    def __init__(self):
        self.statements = []

    def acquire(self):
        pool = self

        class _Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def cursor(self):
                return _RecordingCursor(pool.statements)

        return _Conn()


@pytest.mark.parametrize("enabled", [False, True])
async def test_store_startup_issues_assessment_ddl_only_when_enabled(monkeypatch, enabled):
    from src.pipeline.run_store import RunStore

    monkeypatch.setattr(settings, "assessment_mode_enabled", enabled)

    async def noop(self, cursor):
        return None

    for name in ("_ensure_runs_schema", "_ensure_gene_annotation_schema", "_ensure_curation_schema",
                 "_ensure_user_schema"):
        monkeypatch.setattr(RunStore, name, noop)
    pool = _RecordingPool()
    await RunStore(pool)._ensure_schema()
    assessment_ddl = [sql for sql in pool.statements if "assessment" in sql.lower()]
    assert bool(assessment_ddl) is enabled
    assert pool.statements  # the normal tables are still created
