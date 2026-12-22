"""A run reading gene_assessments fetches only its own genes, with whole-table results.

The tests using ``table`` need real MySQL (see tests/test_assessment_store.py) and
skip without it. All records are SYNTHETIC.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from src.models.gene_assessment import GeneAssessment
from src.models.schema import ResolvedGene
from src.pipeline import assessment_store, assessments, orchestrator
from src.pipeline.assessments import load_assessment_index_for_run_async as load
from tests.test_assessment_store import store  # noqa: F401  (real-MySQL fixture)
from tests.test_oncotagger_policy import (  # noqa: F401  (fixtures)
    FakeDBStore,
    _as_class,
    _RunStore,
    classed,
    mysql_mode,
    oncotagger_records,
    pipeline,
    policy_settings,
)

CLASSES = ("Ia", "Ib", "IIa", "IIb", "IIIa", "IIIb", "IIIc", "IV")
N = 80


def _gene(symbol, hgnc_id=None, **kwargs):
    return ResolvedGene(input_symbol=symbol or "x", canonical_symbol=symbol, hgnc_id=hgnc_id,
                        **{"resolved": True, **kwargs})  # fmt: skip


def _records(template: GeneAssessment, export: str = "20261101", n: int = N) -> list[GeneAssessment]:
    """``n`` records cycling through every class; every 7th has no HGNC ID, and
    symbols are mixed case (like C1orf112)."""
    records = []
    for i in range(n):
        data = _as_class(template, CLASSES[i % len(CLASSES)]).model_dump(mode="json")
        data["gene"] = {
            "symbol": f"SYNTH{i}orf{i}",
            "hgnc_id": None if i % 7 == 0 else f"HGNC:{990000 + i}",
            "aliases_searched": [f"SYNTHALIAS{i}"],
        }
        data["assessment_id"] = f"oncotagger:{export}:{i}"
        data["provenance"]["run_id"] = f"oncotagger_outputs_{export}:{i}"
        records.append(GeneAssessment.model_validate(data))
    return records


def _export(date: str):
    name = f"oncotagger_outputs_{date}"
    return SimpleNamespace(export_id=name, file_name=f"{name}.tar.gz", sha256=date * 8)


def _scored(records, score=lambda i: None if i % 5 == 0 else (i % 10) / 10):
    return [(r, SimpleNamespace(central_score=score(i))) for i, r in enumerate(records)]


async def _execute(store, sql, args=()):  # noqa: F811
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(sql, args)


@pytest.fixture
def clean_caches():
    caches = [assessments._DB_INDEX_CACHE, getattr(assessments, "_DB_FACTS_CACHE", {})]
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()


@pytest.fixture
async def table(store, monkeypatch, policy_settings, oncotagger_records, clean_caches):  # noqa: F811
    """A real gene_assessments table with N records, and assessment mode reading it."""
    s = policy_settings
    monkeypatch.setattr(s, "assessment_db_table_prefix", store.table[: -len("gene_assessments")])
    monkeypatch.setattr(s, "assessment_mode_enabled", True)
    monkeypatch.setattr(s, "assessment_mode_source", "mysql")
    monkeypatch.setattr(s, "assessment_mode_db_producer", "oncotagger")
    monkeypatch.setattr(s, "assessment_mode_file", "")
    monkeypatch.setattr(s, "assessment_mode_require_full_blinding", True)
    monkeypatch.setattr(s, "assessment_mode_allow_unknown_blinding_producers", "oncotagger")
    records = _records(oncotagger_records[0])
    await store.load_export(_export("20261101"), _scored(records))
    return SimpleNamespace(store=store, records=records, settings=s, template=oncotagger_records[0])


@pytest.fixture
def annotate_stub(monkeypatch):
    """run_pipeline with everything but the assessment lookup stubbed; records each route."""
    from src.models.schema import GeneAnnotation

    routes = {}

    async def normalize(inputs, **_kwargs):
        return {value: (_gene(value), [value]) for value in inputs}

    async def from_assessment(**kwargs):
        routes[kwargs["gene"]] = ("reuse", kwargs["assessment"].assessment_id)
        return GeneAnnotation(gene=kwargs["gene"], cancer_associated=True)

    async def evidence_records(assessment):
        from src.models.external_assessment import ExternalEvidence

        routes[assessment.gene.symbol] = ("evidence", assessment.assessment_id)
        return [], ExternalEvidence(producer=assessment.provenance.producer)

    async def annotate(**kwargs):
        routes.setdefault(kwargs["gene"], ("normal", None))
        return GeneAnnotation(gene=kwargs["gene"], cancer_associated=True)

    async def no_fusion_warnings(*_args, **_kwargs):
        return []

    monkeypatch.setattr(orchestrator, "normalize_fusions", normalize)
    monkeypatch.setattr(orchestrator, "unparsed_fusion_warnings", no_fusion_warnings)
    monkeypatch.setattr(orchestrator, "_annotate_gene_from_assessment", from_assessment)
    monkeypatch.setattr(orchestrator, "_oncotagger_evidence_records", evidence_records)
    monkeypatch.setattr(orchestrator, "_annotate_gene", annotate)
    return routes


@pytest.fixture
def validations(monkeypatch):
    """Every record validated: [(assessment_id, thread)]."""
    seen = []
    real = GeneAssessment.model_validate.__func__

    def counting(cls, obj, *args, **kwargs):
        record = real(cls, obj, *args, **kwargs)
        seen.append((record.assessment_id, threading.current_thread()))
        return record

    monkeypatch.setattr(GeneAssessment, "model_validate", classmethod(counting))
    return seen


# --- only the run's genes are read ---------------------------------------------------


async def test_a_small_run_never_reads_the_whole_table(mysql_mode, pipeline):  # noqa: F811
    result = await orchestrator.run_pipeline(["SYNTHOT1"], run_store=_RunStore())
    assert pipeline["from_assessment"] == ["SYNTHOT1"] and result.warnings == []
    assert FakeDBStore.score_reads == 0  # fetch_oncotagger_rows: every row of the producer


async def test_a_small_run_validates_only_its_own_records(table, annotate_stub, validations):
    genes = [table.records[i].gene.symbol for i in (0, 4, 7)]  # Ia, IIIa, IV
    await orchestrator.run_pipeline(genes)
    assert annotate_stub == {
        genes[0]: ("reuse", "oncotagger:20261101:0"),
        genes[1]: ("evidence", "oncotagger:20261101:4"),
        genes[2]: ("normal", None),
    }
    assert sorted(a for a, _ in validations) == [f"oncotagger:20261101:{i}" for i in (0, 4, 7)]
    assert threading.main_thread() not in {thread for _, thread in validations}


async def test_concurrent_first_runs_do_not_load_the_table(
    table, annotate_stub, validations, monkeypatch
):
    snapshot = getattr(assessment_store, "AssessmentSnapshot", None)
    checks = []
    if snapshot is not None:
        real = snapshot.has_duplicate_genes

        async def counting(self):
            checks.append(1)
            return await real(self)

        monkeypatch.setattr(snapshot, "has_duplicate_genes", counting)
    runs = [[table.records[i].gene.symbol, table.records[i + 10].gene.symbol] for i in range(6)]
    results = await asyncio.gather(*[orchestrator.run_pipeline(genes) for genes in runs])
    assert all(result.warnings == [] for result in results)
    assert len(validations) == 12  # two records per run, not 6 x N
    assert len(checks) == 1  # the whole-export check is shared


@pytest.mark.parametrize(
    ("enabled", "source", "frozen"),
    [(True, "mysql", ["collect", "freeze"]), (True, "file", []), (False, "mysql", [])],
)
async def test_startup_heap_is_frozen_only_when_runs_read_mysql(monkeypatch, enabled, source, frozen):
    from src import main

    class Store:
        @classmethod
        async def create(cls):
            return cls()

        async def close(self):
            pass

    calls = []
    monkeypatch.setattr(main, "RunStore", Store)
    monkeypatch.setattr(main, "mysql_user_store_enabled", lambda: False)
    monkeypatch.setattr(main, "init_statsd", lambda: None)
    monkeypatch.setattr(main, "shutdown_statsd", lambda: None)
    monkeypatch.setattr(main.settings, "assessment_mode_enabled", enabled)
    monkeypatch.setattr(main.settings, "assessment_mode_source", source)
    monkeypatch.setattr(main, "gc", SimpleNamespace(
        collect=lambda: calls.append("collect"), freeze=lambda: calls.append("freeze")))
    async with main.lifespan(SimpleNamespace(state=SimpleNamespace())):
        assert calls == frozen


# --- same answers as the whole table ---------------------------------------------------


def _variants(record):
    symbol, hgnc_id = record.gene.symbol, record.gene.hgnc_id
    yield _gene(symbol, hgnc_id)
    yield _gene(symbol)
    yield _gene(symbol.lower())
    yield _gene(symbol.upper(), hgnc_id)
    yield _gene("SYNTHRENAMED", hgnc_id)  # the record has the previous symbol
    yield _gene(symbol, "HGNC:1")  # reassigned symbol: refused if the record names another ID
    yield _gene(record.gene.aliases_searched[0], hgnc_id)
    yield _gene(record.gene.aliases_searched[0])  # aliases_searched is never a lookup key
    yield _gene(None, hgnc_id)
    yield _gene(symbol, hgnc_id, resolved=False)
    yield _gene(symbol, hgnc_id, unresolvable=True)


def _answers(index, genes):
    found = [(gene, index.lookup(gene)) for gene in genes]
    return [(g.canonical_symbol, g.hgnc_id, r, r and index.tier(r)) for g, r in found]


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"oncotagger_evidence_min_score": 0.5},
        {"oncotagger_evidence_min_score": 0.0},
        {"oncotagger_reuse_min_class": "Ib", "oncotagger_evidence_min_class": "IIIc"},
        {"assessment_mode_allow_unknown_blinding_producers": ""},
        {"assessment_mode_require_full_blinding": False},
    ],
    ids=lambda o: "-".join(map(str, o.values())) or "default",
)
@pytest.mark.parametrize("collation", ["utf8mb4_0900_ai_ci", "utf8mb4_bin"])
async def test_every_lookup_matches_the_whole_table(table, monkeypatch, overrides, collation):
    await _execute(
        table.store, f"ALTER TABLE {table.store.table} MODIFY gene VARCHAR(64) COLLATE {collation} NOT NULL"
    )
    for name, value in overrides.items():
        monkeypatch.setattr(table.settings, name, value)
    genes = [gene for record in table.records for gene in _variants(record)]
    genes += [_gene("SYNTHUNKNOWN"), _gene("SYNTHUNKNOWN", "HGNC:2")]
    whole, whole_warning = await load()
    part, warning = await load(genes)
    assert _answers(part, genes) == _answers(whole, genes)
    assert warning == whole_warning
    one, _ = await load(genes[:1])  # nothing outside the run is in the index
    assert len(one.by_symbol) <= 1


async def test_renamed_and_reassigned_genes_need_both_keys(table):
    """The HGNC ID finds one record and the symbol another: the HGNC ID wins,
    unless the class policy ignored that record (then the symbol decides)."""
    by_id, ignored, by_symbol = table.records[1], table.records[6], table.records[0]
    assert by_symbol.gene.hgnc_id is None
    for gene in (
        _gene(by_symbol.gene.symbol, by_id.gene.hgnc_id),
        _gene(by_symbol.gene.symbol, ignored.gene.hgnc_id),
    ):
        whole, _ = await load()
        part, _ = await load([gene])
        assert part.lookup(gene) == whole.lookup(gene) is not None


async def test_missing_scores_warning_describes_the_export_not_the_run(table, monkeypatch):
    monkeypatch.setattr(table.settings, "oncotagger_evidence_min_score", 0.5)
    strong = [_gene(table.records[0].gene.symbol)]
    unscored_evidence = [_gene(table.records[5].gene.symbol)]  # IIIb without a score
    assert (await load(unscored_evidence))[1] is None  # other evidence records have one
    await _execute(table.store, f"UPDATE {table.store.table} SET central_score = NULL")
    assessments._DB_FACTS_CACHE.clear()
    _, whole_warning = await load()
    index, warning = await load(strong)
    assert "no evidence-class OncoTagger record has a central score" in warning
    assert warning == whole_warning and index.lookup(strong[0]) is not None


# --- one export per run ------------------------------------------------------------------


async def test_an_import_during_a_run_does_not_mix_two_exports(table):
    genes = {r.gene.symbol.upper() for r in table.records}
    newer = _records(table.template, "20261201")
    async with table.store.read_snapshot("oncotagger") as snapshot:
        first = await snapshot.fetch_rows(sorted(genes)[:40], [])
        importer = await assessment_store.AssessmentStore.create(
            table.settings.assessment_db_table_prefix
        )
        task = asyncio.create_task(importer.load_export(_export("20261201"), newer))
        await asyncio.sleep(1)  # staged by now; its RENAME waits for this snapshot
        rest = await snapshot.fetch_rows(sorted(genes)[40:], [])
        assert not task.done()
    assert {row[2] for row in first + rest} == {"oncotagger_outputs_20261101"}
    assert len(first) + len(rest) == N
    assert (await asyncio.wait_for(task, 20)).status == "loaded"
    await importer.close()


async def test_a_new_import_is_used_by_the_next_run(table):
    gene = _gene(table.records[0].gene.symbol)
    index, _ = await load([gene])
    assert index.lookup(gene).assessment_id == "oncotagger:20261101:0"
    await table.store.load_export(_export("20261201"), _records(table.template, "20261201"))
    index, _ = await load([gene])
    assert index.lookup(gene).assessment_id == "oncotagger:20261201:0"


# --- an unusable table -------------------------------------------------------------------

UNUSABLE = "Assessment table could not be loaded; normal pipeline used for every gene."


async def test_missing_or_empty_table_falls_back(table, annotate_stub):
    gene = table.records[0].gene.symbol
    await _execute(table.store, f"DELETE FROM {table.store.table}")
    assert (await orchestrator.run_pipeline([gene])).warnings == [UNUSABLE]
    await _execute(table.store, f"DROP TABLE {table.store.table}")
    assert (await orchestrator.run_pipeline([gene])).warnings == [UNUSABLE]
    assert annotate_stub == {gene: ("normal", None)}


async def test_invalid_record_rejects_the_table_for_the_runs_that_read_it(table, annotate_stub):
    bad, good = table.records[0].gene.symbol, table.records[1].gene.symbol
    await _execute(
        table.store,
        f"UPDATE {table.store.table} SET record_json = JSON_REMOVE(record_json, '$.decisions') "
        "WHERE gene = %s",
        (bad,),
    )
    assert (await orchestrator.run_pipeline([bad, good])).warnings == [UNUSABLE]
    assert annotate_stub == {bad: ("normal", None), good: ("normal", None)}
    annotate_stub.clear()
    assert (await orchestrator.run_pipeline([good])).warnings == []
    assert annotate_stub == {good: ("reuse", "oncotagger:20261101:1")}


@pytest.mark.parametrize("clash", ["symbol", "hgnc_id"])
async def test_two_records_for_one_gene_reject_the_table_for_every_run(table, clash):
    original = table.records[1]
    symbol, hgnc_id = original.gene.symbol, original.gene.hgnc_id
    columns = ("SYNTHOTHER", hgnc_id) if clash == "hgnc_id" else (symbol.upper(), "HGNC:3")
    await _execute(
        table.store,
        f"INSERT INTO {table.store.table} (assessment_id, gene, hgnc_id, producer, export_id, "
        "final_class, record_json, created_at) SELECT 'synthetic:dup', %s, %s, producer, export_id, "
        f"final_class, JSON_SET(record_json, '$.assessment_id', 'synthetic:dup', '$.gene.symbol', %s, "
        f"'$.gene.hgnc_id', %s), created_at FROM {table.store.table} WHERE gene = %s",
        (*columns, *columns, symbol),
    )
    unrelated = [_gene(table.records[2].gene.symbol)]
    assert await load() == await load(unrelated) == (None, UNUSABLE)


async def test_another_producers_record_for_the_same_gene_is_not_a_duplicate(table):
    other = [_as_class(r, "Ia", producer="other-assessor") for r in table.records[:3]]
    other = [r.model_copy(update={"assessment_id": f"other:{i}"}) for i, r in enumerate(other)]
    await table.store.load_export(_export("20261102"), other, producer="other-assessor")
    gene = _gene(table.records[1].gene.symbol)
    index, warning = await load([gene])
    assert warning is None and index.lookup(gene).assessment_id == "oncotagger:20261101:1"


async def test_a_table_that_never_answers_does_not_block_the_run(
    mysql_mode, pipeline, monkeypatch  # noqa: F811
):
    async def hang(cls, table_prefix=None):
        await asyncio.sleep(3600)

    monkeypatch.setattr(FakeDBStore, "create", classmethod(hang))
    monkeypatch.setattr(assessments, "_DB_READ_TIMEOUT_SECONDS", 0.05)
    results = await asyncio.wait_for(
        asyncio.gather(*[orchestrator.run_pipeline(["SYNTHOT1"]) for _ in range(3)]), 10
    )
    assert [r.warnings for r in results] == [[UNUSABLE]] * 3
    assert pipeline["from_assessment"] == []
