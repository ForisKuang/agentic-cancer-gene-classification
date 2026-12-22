"""Cache of OncoTagger EVIDENCE-tier genes (src/pipeline/oncotagger_evidence_cache.py).

SYNTHOT2 (class IIIa) is annotated through run_pipeline with a store keyed like the
MySQL table; the last tests use real MySQL when allowed, else skip. All records are
SYNTHETIC (tests/fixtures/oncotagger_export/).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.models.gene_assessment import GeneAssessment
from src.models.schema import FusionInput, GeneAnnotation, ResolvedGene
from src.pipeline import db_lookups, literature, llm_client, orchestrator, selection, synthesis
from src.pipeline import oncotagger_policy as policy
from tests.test_assessment_mode import mysql_store  # noqa: F401  (real-MySQL fixture)
from tests.test_oncotagger_policy import (  # noqa: F401  (fixtures)
    FakeDBStore,
    _as_class,
    _one,
    _paper,
    classed,
    mysql_mode,
    oncotagger_records,
    pipeline,
    policy_settings,
)

GENE = "SYNTHOT2"


class Store:
    """In-memory RunStore: the normal cache, and assessment_gene_annotations by its full key."""

    def __init__(self):
        self.normal, self.normal_calls = {}, []
        self.rows, self.reads, self.saves = {}, 0, 0

    async def get_gene_annotation(self, gene, tumor_type=None):
        self.normal_calls.append(("get", gene))
        return self.normal.get(gene)

    async def save_gene_annotation(self, annotation, updated_at, tumor_type=None):
        self.normal_calls.append(("save", annotation.gene))

    async def mark_gene_pubmed_checked(self, gene, *args, **kwargs):
        self.normal_calls.append(("mark", gene))

    async def get_current_gene_curations(self, *args, **kwargs):
        return {}

    @staticmethod
    def _key(gene, key):
        assert set(key) == {"assessment_id", "rationale_model", "prompt_version", "tumor_type", "max_papers"}
        # The table's column limits.
        assert len(key["assessment_id"]) <= 128 and len(key["rationale_model"]) <= 128
        assert len(key["prompt_version"]) <= 64
        return (gene, *sorted(key.items()))

    async def get_assessment_annotation(self, gene, **key):
        self.reads += 1
        row = self.rows.get(self._key(gene, key))
        return row and {"annotation": json.loads(row["json"]), "updated_at": row["updated_at"]}

    async def save_assessment_annotation(self, annotation, updated_at, **key):
        self.saves += 1
        self.rows[self._key(annotation.gene, key)] = {
            "json": json.dumps(annotation.model_dump()), "updated_at": updated_at,
        }

    async def mark_assessment_pubmed_checked(self, annotation, updated_at, **key):
        row = self.rows[self._key(annotation.gene, key)]
        if row["updated_at"] == updated_at:
            row["json"] = json.dumps(annotation.model_dump())

    def age(self, **delta):
        """Make every row that much older."""
        for row in self.rows.values():
            data = json.loads(row["json"])
            row["updated_at"] -= timedelta(**delta)
            data["last_pubmed_checked_at"] = row["updated_at"].isoformat()
            row["json"] = json.dumps(data)


@pytest.fixture
def store():
    return Store()


@pytest.fixture
def run(mysql_mode, pipeline, monkeypatch, store):  # noqa: F811
    """Annotate SYNTHOT2; run.models / run.searches count model calls and literature searches."""
    real_llm, real_search = synthesis.complete_with_tool, orchestrator.retrieve_literature

    async def annotate(inputs=(GENE,), run_store=store, **kwargs):
        return _one(await orchestrator.run_pipeline(list(inputs), run_store=run_store, **kwargs))

    async def llm(**kwargs):
        annotate.models += 1
        return await real_llm(**kwargs)

    async def search(*args, **kwargs):
        annotate.searches += 1
        return await real_search(*args, **kwargs)

    annotate.models = annotate.searches = 0
    monkeypatch.setattr(synthesis, "complete_with_tool", llm)
    monkeypatch.setattr(selection, "complete_with_tool", llm)
    monkeypatch.setattr(orchestrator, "retrieve_literature", search)
    return annotate


def _change(record, *, export=None, pmids=None, final_class=None) -> GeneAssessment:
    if final_class:
        record = _as_class(record, final_class)
    data = record.model_dump(mode="json")
    if export:  # everything a daily export renews for an unchanged gene
        data["assessment_id"] = data["assessment_id"].replace("20261101", export)
        data["provenance"]["run_id"] = data["provenance"]["run_id"].replace("20261101", export)
        assert data["assessment_id"] != record.assessment_id
    if pmids:
        data["decisions"]["levels"] = []
        data["decisions"]["actionable"]["supporting_ids"] = []
        data["decisions"]["bucket"]["supporting_ids"] = [{"type": "pmid", "id": p} for p in pmids]
    return GeneAssessment.model_validate(data)


def _publish(record):
    """Replace SYNTHOT2's record in the live table."""
    FakeDBStore.records = [record if r.gene.symbol == GENE else r for r in FakeDBStore.records]


def _card(annotation) -> dict:
    return annotation.model_dump(
        exclude={"cache_status", "cache_reason", "cached_at", "last_pubmed_checked_at", "timings_ms"}
    )


# --- 1. storage ---------------------------------------------------------------------


async def test_second_identical_run_makes_no_model_call_or_search(run, store):
    fresh = await run()
    assert (fresh.cache_status, fresh.cache_reason) == ("refreshed", "computed_new_annotation")
    assert run.models == run.searches == 1 and store.saves == 1
    cached = await run()
    assert run.models == run.searches == 1 and store.saves == 1
    assert cached.cache_status == "reused" and cached.cached_at == fresh.cached_at


async def test_the_normal_cache_is_never_touched(run, store):
    store.normal[GENE] = {
        "annotation": GeneAnnotation(gene=GENE, gene_summary="mode off").model_dump(),
        "updated_at": datetime.now(timezone.utc),
    }
    for kwargs in ({}, {}, {"force_refresh": True}):
        assert (await run(**kwargs)).gene_summary != "mode off"
    store.age(days=300)
    await run()
    assert store.normal_calls == [] and store.rows


async def test_row_id_can_never_be_an_assessment_id(run, store, classed):  # noqa: F811
    await run()
    ((_gene, *columns),) = store.rows
    row_id = dict(columns)["assessment_id"]
    with pytest.raises(ValueError, match="assessment_id"):
        GeneAssessment.model_validate({**classed[1].model_dump(mode="json"), "assessment_id": row_id})


async def test_a_row_without_the_evidence_record_is_not_served(run, store):
    await run()
    (row,) = store.rows.values()
    data = json.loads(row["json"])
    del data["external_evidence"]
    row["json"] = json.dumps(data)
    await run()
    assert run.models == 2


# --- 2. key ---------------------------------------------------------------------------


async def test_new_export_with_unchanged_content_still_hits(run, store, classed):  # noqa: F811
    await run()
    _publish(_change(classed[1], export="20261102"))
    FakeDBStore.scores = {FakeDBStore.records[1].assessment_id: 0.123}  # percentiles move daily
    cached = await run()
    assert run.models == 1 and cached.cache_status == "reused"
    (flag,) = [f for f in cached.quality_flags if f.code == policy.EVIDENCE_FLAG_CODE]
    assert "20261102" in flag.detail and "20261101" not in flag.detail  # the card names the live export
    assert policy.evidence_outcome(flag.detail)[0] == policy.PAPERS_ADDED


@pytest.mark.parametrize("change", ["pmid_added", "pmid_removed", "pmid_order", "class"])
async def test_changed_record_content_misses(run, classed, change):  # noqa: F811
    record = classed[1]
    pmids = record.supporting_pmids()
    base = _change(record, pmids=pmids)
    _publish(base)
    await run()
    _publish({
        "pmid_added": _change(base, pmids=[*pmids, "91000777"]),
        "pmid_removed": _change(base, pmids=pmids[:-1]),
        "pmid_order": _change(base, pmids=pmids[::-1]),
        "class": _change(base, final_class="IIIb"),
    }[change])
    await run()
    assert run.models == 2
    _publish(base)
    assert (await run()).cache_status == "reused" and run.models == 2


@pytest.mark.parametrize(("setting", "value"), [
    ("synthesis_model", "claude-other-1"),
    ("synthesis_fast_model", "claude-other-1"),
    ("selection_model", "claude-other-1"),
    ("retrieval_model", "claude-other-1"),
    ("assessment_mode_max_papers", 3),
    ("max_papers_for_synthesis", 5),
    ("max_citations_per_annotation", 3),
    ("synthesis_model_escalation", True),
    ("citation_score_recency_weight", 0.9),
])  # fmt: skip
async def test_changed_model_or_limit_misses(run, mysql_mode, monkeypatch, setting, value):  # noqa: F811
    await run()
    monkeypatch.setattr(mysql_mode, setting, value)
    calls = run.models
    assert (await run()).cache_status == "refreshed" and run.models > calls


async def test_model_mapping_of_the_transport_is_part_of_the_key(run, monkeypatch):
    await run()
    monkeypatch.setattr(llm_client, "resolve_sdk_model", lambda model, purpose="": f"mapped.{model}")
    assert (await run()).cache_status == "refreshed"


@pytest.mark.parametrize(("module", "name"), [
    (synthesis, "SYSTEM_PROMPT"), (selection, "_SELECT_SYSTEM"), (literature, "_AGENTIC_SYSTEM"),
])  # fmt: skip
async def test_changed_prompt_misses(run, monkeypatch, module, name):
    await run()
    monkeypatch.setattr(module, name, "SYNTHETIC new prompt")
    assert (await run()).cache_status == "refreshed" and run.models == 2


async def test_changed_cache_version_misses(run, monkeypatch):
    from src.pipeline import oncotagger_evidence_cache as cache

    await run()
    monkeypatch.setattr(cache, "EVIDENCE_CACHE_VERSION", "evidence-v0")
    assert (await run()).cache_status == "refreshed"


async def test_tumor_type_and_mode_are_part_of_the_key(run):
    def tumor(name):
        return [FusionInput(fusion=GENE, tumor_type=name)]

    await run()
    assert (await run(tumor("LUAD"))).cache_status == "refreshed"
    assert (await run(tumor("BRCA"))).cache_status == "refreshed"
    assert (await run(mode="core")).cache_status == "refreshed"
    assert run.models == 4
    for args, kwargs in (((), {}), ((tumor(" luad "),), {}), ((), {"mode": "core"})):
        assert (await run(*args, **kwargs)).cache_status == "reused"
    assert run.models == 4


# --- 3. freshness -----------------------------------------------------------------------


@pytest.fixture
def probe(monkeypatch):
    """PubMed's new-paper probe: probe.answer is its result (or the exception it raises)."""
    async def recent(gene, fusions, since, tumor_type=None):
        recent.since.append(since)
        if isinstance(recent.answer, Exception):
            raise recent.answer
        return recent.answer

    recent.since, recent.answer = [], []
    monkeypatch.setattr(orchestrator, "search_recent_pubmed_pmids", recent)
    return recent


async def test_new_papers_after_the_age_windows_refresh_the_gene(run, store, probe):
    await run()
    store.age(days=179)
    assert (await run()).cache_reason == "fresh_final_annotation" and probe.since == []
    store.age(days=2)
    probe.answer = ["91000888"]
    assert (await run()).cache_status == "refreshed" and run.models == 2


async def test_no_new_paper_keeps_the_row_and_records_only_the_check(run, store, probe):
    await run()
    store.age(days=200)
    (row,) = store.rows.values()
    before, written = json.loads(row["json"]), row["updated_at"]
    cached = await run()
    assert cached.cache_reason == "no_new_pubmed_pmids_since_last_check" and run.models == 1
    after = json.loads(row["json"])
    assert after.pop("last_pubmed_checked_at") > before.pop("last_pubmed_checked_at")
    assert after == before and row["updated_at"] == written  # its age is not renewed
    await run()
    assert probe.since[1] > probe.since[0]  # the next probe starts at the last check


async def test_failed_probe_serves_the_row_with_a_flag_and_does_not_store_it(run, store, probe):
    await run()
    store.age(days=200)
    rows = {key: dict(row) for key, row in store.rows.items()}
    probe.answer = literature.httpx.ConnectError("synthetic outage")
    cached = await run()
    assert cached.cache_reason == "pubmed_freshness_check_failed"
    assert "pubmed_freshness_check_unavailable" in {f.code for f in cached.quality_flags}
    assert store.rows == rows


async def test_retracted_oncotagger_paper_is_not_served(run, monkeypatch, classed):  # noqa: F811
    from src.pipeline import result_sanitizer

    fresh = await run()
    retracted = classed[1].supporting_pmids()[0]
    assert retracted not in fresh.citations
    checked = []

    async def find(pmids):
        checked.extend(pmids)
        return {retracted} & set(pmids)

    async def efetch(pmids, client, **_kwargs):
        papers = [_paper(p) for p in pmids]
        for paper in papers:
            if paper.pmid == retracted:
                paper.publication_types = ["Retracted Publication"]
        return papers

    monkeypatch.setattr(result_sanitizer, "find_retracted_pmids", find)
    monkeypatch.setattr(
        orchestrator, "find_retracted_annotation_pmids", result_sanitizer.find_retracted_annotation_pmids
    )
    monkeypatch.setattr(literature, "_efetch", efetch)
    again = await run()
    assert retracted in checked and again.cache_status == "refreshed" and run.models == 2
    assert retracted not in [p["pmid"] for p in again.external_evidence["papers"]]
    # A retracted paper is a settled answer, not a partial fetch: the new result is cached.
    assert (await run()).cache_status == "reused" and run.models == 2


@pytest.mark.parametrize("move", ["reuse", "ignore", "gone", "below_score"])
async def test_a_gene_that_leaves_the_tier_never_uses_the_row(
    run, store, pipeline, mysql_mode, monkeypatch, classed, move  # noqa: F811
):
    await run()
    reads = store.reads
    if move == "gone":
        FakeDBStore.records = [r for r in FakeDBStore.records if r.gene.symbol != GENE]
    elif move == "below_score":
        monkeypatch.setattr(mysql_mode, "oncotagger_evidence_min_score", 0.5)
        FakeDBStore.scores = {classed[1].assessment_id: 0.4}
    else:
        _publish(_change(classed[1], final_class={"reuse": "Ib", "ignore": "IIIc"}[move]))
    moved = await run()
    assert moved.external_evidence is None and moved.cache_status != "reused"
    if move == "reuse":
        assert pipeline["from_assessment"] == [GENE]  # looked up under its assessment_id: a miss
    else:
        assert store.reads == reads and ("get", GENE) in store.normal_calls


# --- 4. incomplete results ---------------------------------------------------------------


async def test_failed_fetch_is_not_cached(run, store, monkeypatch):
    async def down(*_args, **_kwargs):
        raise literature.httpx.ConnectError("synthetic outage")

    monkeypatch.setattr(literature, "_efetch", down)
    annotation = await run()
    assert (annotation.cache_status, annotation.cache_reason) == ("bypassed", "oncotagger_papers_incomplete")
    assert annotation.error is None and store.saves == 0
    await run()
    assert run.models == 2


async def test_partial_fetch_is_not_cached(run, store, monkeypatch):
    async def partial(pmids, client, **_kwargs):
        return [_paper(p) for p in pmids[1:]]

    monkeypatch.setattr(literature, "_efetch", partial)
    annotation = await run()
    assert annotation.external_evidence["papers"]  # the others were used
    assert (annotation.cache_status, annotation.cache_reason) == ("bypassed", "oncotagger_papers_incomplete")
    assert store.saves == 0


@pytest.mark.parametrize("failure", ["raises", "empty"])
async def test_failed_synthesis_is_not_cached(run, store, monkeypatch, failure):
    async def broken(**_kwargs):
        if failure == "raises":
            raise RuntimeError("synthetic outage")
        return {}

    monkeypatch.setattr(synthesis, "complete_with_tool", broken)
    annotation = await run()
    reason = {"raises": "synthesis_error", "empty": "synthesis_empty"}[failure]
    assert (annotation.cache_status, annotation.cache_reason) == ("bypassed", reason)
    assert store.saves == 0


async def test_results_the_normal_cache_refuses_are_not_cached(run, store, monkeypatch):
    async def failed_search(*_args, **_kwargs):
        raise literature.LiteratureRetrievalError("synthetic outage")

    async def in_oncokb(gene, lookup=None):
        return True

    with monkeypatch.context() as patch:
        patch.setattr(orchestrator, "retrieve_literature", failed_search)
        assert (await run()).cache_reason == "literature_retrieval_failed"
    monkeypatch.setattr(orchestrator, "check_oncokb_membership", in_oncokb)
    assert (await run(skip_literature_for_oncokb=True)).cache_reason == "oncokb_literature_skip"
    assert store.saves == 0


# --- 5. switches ---------------------------------------------------------------------------


async def test_force_refresh_recomputes_and_replaces_the_row(run, store):
    await run()
    reads = store.reads
    forced = await run(force_refresh=True)
    assert (forced.cache_status, forced.cache_reason) == ("refreshed", "force_refresh")
    assert store.reads == reads and store.saves == 2 and len(store.rows) == 1
    assert (await run()).cache_status == "reused"


@pytest.mark.parametrize("case", ["local_mode", "no_store", "cache_disabled"])
async def test_no_cache_when_the_normal_one_is_off(run, store, mysql_mode, monkeypatch, case):  # noqa: F811
    if case == "cache_disabled":
        monkeypatch.setattr(mysql_mode, "gene_cache_enabled", False)
    kwargs = {"local_mode": {"local_mode": True}, "no_store": {"run_store": None}}.get(case, {})
    for _ in range(2):
        annotation = await run(**kwargs)
        assert annotation.cache_status == "refreshed" and annotation.cached_at is None
    assert run.models == 2 and store.reads == store.saves == 0


# --- 6. the card ------------------------------------------------------------------------------


async def test_cached_card_equals_the_fresh_card(run, monkeypatch, classed):  # noqa: F811
    papers = classed[1].supporting_pmids()

    async def cites_oncotagger(**_kwargs):
        return {
            "cancer_associated": True, "insufficient_evidence": False,
            "cancer_association_rationale": "ACGC's own call.",
            "gene_summary": f"Synthetic [PMID:{papers[0]}].", "citations": [papers[0]],
        }

    monkeypatch.setattr(synthesis, "complete_with_tool", cites_oncotagger)
    fresh = await run()
    cached = await run()
    assert cached.cache_status == "reused" and _card(cached) == _card(fresh)
    assert cached.external_assessment is None  # "Verdict by ACGC"
    assert [p["pmid"] for p in cached.external_evidence["papers"]] == papers
    assert cached.citations == [papers[0]] and cached.retrieval_count == len(papers) + 1
    (flag,) = [f for f in cached.quality_flags if f.code == policy.EVIDENCE_FLAG_CODE]
    assert policy.evidence_outcome(flag.detail) == (policy.PAPERS_ADDED, len(papers), 0, 1)


@pytest.fixture
def submit(run, monkeypatch, classed):  # noqa: F811
    """submit(*inputs) annotates SYNTHOT2 with those inputs; the model repeats the fusion
    context of its real prompt in the summary."""
    resolved = ResolvedGene(
        input_symbol=GENE, canonical_symbol=GENE, hgnc_id=classed[1].gene.hgnc_id, resolved=True,
        name="synthetic gene 2",
    )
    submit_one = {"gene": resolved}

    async def normalize(inputs, **_kwargs):
        return {GENE: (submit_one["gene"], list(inputs))}

    async def no_warnings(*_args, **_kwargs):
        return []

    counted = synthesis.complete_with_tool

    async def echo(**kwargs):
        answer = await counted(**kwargs)
        (line,) = [x for x in kwargs["user"].splitlines() if x.startswith("Associated fusions:")]
        return {**answer, "gene_summary": line}

    monkeypatch.setattr(orchestrator, "normalize_fusions", normalize)
    monkeypatch.setattr(orchestrator, "unparsed_fusion_warnings", no_warnings)
    monkeypatch.setattr(synthesis, "complete_with_tool", echo)

    async def annotate(*inputs, **kwargs):
        return await run(inputs, **kwargs)

    annotate.state = submit_one
    return annotate


ALK, TP53 = f"{GENE}::ALK", f"TP53::{GENE}"


@pytest.mark.parametrize(("first", "second"), [
    ((ALK,), (GENE,)),
    ((GENE,), (ALK,)),
    ((ALK,), (TP53,)),
    ((ALK,), (ALK, TP53)),
    ((ALK, TP53), (TP53, ALK)),  # order reaches the prompt and the partner-search cap
])  # fmt: skip
async def test_another_fusion_context_misses(submit, run, first, second):
    for inputs in (first, second):
        annotation = await submit(*inputs)
        fusions = [value for value in inputs if value != GENE]
        assert annotation.cache_status == "refreshed" and annotation.fusions == fusions
        assert annotation.gene_summary == f"Associated fusions: {', '.join(fusions) or 'none'}"
    assert run.models == 2
    for inputs in (first, second):  # each has its own row
        again = await submit(*inputs)
        assert again.cache_status == "reused"
        assert again.gene_summary.endswith(", ".join(v for v in inputs if v != GENE) or "none")
    assert run.models == 2


async def test_same_fusion_context_hits_and_the_list_comes_from_the_run(submit, run, store):
    fresh = await submit(ALK)
    (row,) = store.rows.values()
    assert json.loads(row["json"])["fusions"] == []
    cached = await submit(ALK)
    assert cached.cache_status == "reused" and run.models == 1
    assert cached.fusions == [ALK] and _card(cached) == _card(fresh)
    assert cached.resolved_inputs == [] and set(cached.timings_ms) == {"total"}


async def test_a_gene_only_run_has_one_stable_key(submit, store):
    await submit(GENE)
    ((_gene, *columns),) = store.rows
    assert dict(columns)["assessment_id"].endswith("/gene-only")


async def test_changed_gene_identity_text_misses(submit, run):
    await submit(GENE)
    gene = submit.state["gene"]
    submit.state["gene"] = gene.model_copy(update={"alias_symbols": ["SYNTHALIAS"]})  # in the prompts
    assert (await submit(GENE)).cache_status == "refreshed"
    submit.state["gene"] = gene.model_copy(update={"input_symbol": "synthot2"})  # not in the prompts
    assert (await submit(GENE)).cache_status == "reused" and run.models == 2


@pytest.mark.parametrize("in_oncokb", [True, False])
async def test_oncokb_shortcut_is_neither_served_from_nor_stored_in_the_cache(
    run, store, monkeypatch, in_oncokb
):
    async def membership(gene, lookup=None):
        return in_oncokb

    monkeypatch.setattr(orchestrator, "check_oncokb_membership", membership)
    full = await run()
    rows = {key: dict(row) for key, row in store.rows.items()}
    again = await run(skip_literature_for_oncokb=True)
    if in_oncokb:
        assert again.cache_reason == "oncokb_literature_skip" and again.citations == []
    else:  # the shortcut does not apply: the option changes nothing
        assert again.cache_status == "reused"
    assert store.rows == rows and run.models == 1
    assert _card(await run()) == _card(full) and run.models == 1


def _membership(monkeypatch, value):
    async def membership(gene, lookup=None):
        return value

    monkeypatch.setattr(orchestrator, "check_oncokb_membership", membership)


@pytest.fixture(params=["no_token", "timeout"])
def oncokb_down(request, monkeypatch, mysql_mode):  # noqa: F811
    """oncokb_down() makes the real OncoKB lookup fail; .calls counts the list downloads,
    .error is what it raises and .recover(genes) brings OncoKB back."""

    def fail():
        fail.calls = 0
        monkeypatch.setattr(orchestrator, "check_oncokb_membership", db_lookups.check_oncokb_membership)
        monkeypatch.setattr(
            mysql_mode, "oncokb_api_token", "" if request.param == "no_token" else "SYNTHETIC-SECRET"
        )
        monkeypatch.setattr(db_lookups, "cached_call", timeout)

    async def timeout(*_args, **_kwargs):
        fail.calls += 1
        raise httpx.ReadTimeout("timed out; Bearer SYNTHETIC-SECRET")

    def recover(*genes):
        async def listed(*_args, **_kwargs):
            return [{"hugoSymbol": gene} for gene in genes]

        monkeypatch.setattr(mysql_mode, "oncokb_api_token", "SYNTHETIC-SECRET")
        monkeypatch.setattr(db_lookups, "cached_call", listed)

    fail.error = (
        db_lookups.OncoKBConfigurationError if request.param == "no_token" else httpx.ReadTimeout
    )
    fail.recover = recover
    return fail


@pytest.mark.parametrize("stored", [True, False])
async def test_failed_oncokb_check_serves_the_cached_row(
    run, store, monkeypatch, caplog, oncokb_down, stored
):
    _membership(monkeypatch, stored)
    fresh = await run()
    rows = {key: dict(row) for key, row in store.rows.items()}
    oncokb_down()
    with caplog.at_level(logging.WARNING, logger="src.pipeline.orchestrator"):
        cached = await run(skip_literature_for_oncokb=True)
    assert cached.cache_status == "reused" and run.models == 1
    assert cached.in_oncokb is stored and _card(cached) == _card(fresh)
    assert store.rows == rows
    (message,) = [r.getMessage() for r in caplog.records if "membership is unknown" in r.getMessage()]
    assert oncokb_down.error.__name__ in message and "SECRET" not in message
    # The failure is not remembered as "not in OncoKB".
    oncokb_down.recover(GENE)
    again = await run(skip_literature_for_oncokb=True)
    assert again.cache_reason == "oncokb_literature_skip" and again.in_oncokb is True


async def test_failed_oncokb_check_does_not_stop_a_batch(run, store, classed, oncokb_down):  # noqa: F811
    FakeDBStore.records = [
        _change(r, final_class="IIIb") if r.gene.symbol == "SYNTHOT3" else r for r in classed
    ]
    genes = ["SYNTHOT1", GENE, "SYNTHOT3", "SYNTHOT4"]  # reused verdict, evidence x2, normal cache
    store.normal["SYNTHOT4"] = {
        "annotation": GeneAnnotation(gene="SYNTHOT4", gene_summary="normal", in_oncokb=True).model_dump(),
        "updated_at": datetime.now(timezone.utc),
    }
    await orchestrator.run_pipeline(genes, run_store=store)
    oncokb_down()
    result = await orchestrator.run_pipeline(genes, run_store=store, skip_literature_for_oncokb=True)
    by_gene = {a.gene: a for a in result.annotations}
    assert sorted(by_gene) == genes and not any(a.error for a in result.annotations)
    assert all(by_gene[g].cache_status == "reused" for g in genes[1:]) and run.models == 2
    # One failed attempt per run, not one timeout per gene.
    assert oncokb_down.calls == (1 if oncokb_down.error is httpx.ReadTimeout else 0)


async def test_failed_oncokb_check_and_no_row_is_the_uncached_path(
    run, store, monkeypatch, mysql_mode, oncokb_down  # noqa: F811
):
    oncokb_down()
    with pytest.raises(oncokb_down.error):
        await run(skip_literature_for_oncokb=True)
    assert store.reads == 1 and store.rows == {} and run.models == 0  # nothing stored as negative
    monkeypatch.setattr(mysql_mode, "gene_cache_enabled", False)  # no precheck: the same outcome
    with pytest.raises(oncokb_down.error):
        await run(skip_literature_for_oncokb=True)


async def test_cancellation_during_the_oncokb_check_is_not_swallowed(run, store, monkeypatch):
    await run()

    async def cancelled(gene, lookup=None):
        raise asyncio.CancelledError

    monkeypatch.setattr(orchestrator, "check_oncokb_membership", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await run(skip_literature_for_oncokb=True)
    assert store.reads == 1


async def test_row_that_contradicts_oncokb_is_recomputed(run, store, monkeypatch):
    _membership(monkeypatch, True)
    await run()
    _membership(monkeypatch, False)
    assert (await run()).in_oncokb is True and run.models == 1  # without the option: as before
    renewed = await run(skip_literature_for_oncokb=True)
    assert (renewed.cache_status, renewed.cache_reason) == ("refreshed", "oncokb_membership_changed")
    assert renewed.in_oncokb is False and run.models == 2
    (row,) = store.rows.values()  # replaced
    assert json.loads(row["json"])["in_oncokb"] is False
    again = await run(skip_literature_for_oncokb=True)
    assert again.cache_status == "reused" and again.in_oncokb is False and run.models == 2


@pytest.mark.parametrize("change", ["DISTILL_SYSTEM_PROMPT", "DISTILL_TOOL", "model", "mapping"])
@pytest.mark.parametrize("enabled", [True, False])
async def test_distillation_is_in_the_key_only_when_enabled(
    run, mysql_mode, monkeypatch, enabled, change  # noqa: F811
):
    from src.pipeline import pmid_distillation

    async def no_distillation(*_args, **_kwargs):
        return None

    monkeypatch.setattr(orchestrator, "distill_and_save_pmid_evidence", no_distillation)
    monkeypatch.setattr(mysql_mode, "pmid_distillation_enabled", enabled)
    await run()
    if change == "model":
        monkeypatch.setattr(mysql_mode, "pmid_distillation_model", "claude-other-1")
    elif change == "mapping":
        monkeypatch.setattr(
            llm_client, "resolve_sdk_model",
            lambda model, purpose="": "mapped" if purpose == "pmid_distillation" else model,
        )
    else:
        monkeypatch.setattr(pmid_distillation, change, "SYNTHETIC")
    assert (await run()).cache_status == ("refreshed" if enabled else "reused")


async def test_curator_override_is_applied_on_top_and_never_stored(run, store, monkeypatch):
    async def override(annotations, _run_store):
        return [a.model_copy(update={"gene_summary": "curated", "curated": True}) for a in annotations]

    with monkeypatch.context() as patch:
        patch.setattr(orchestrator, "apply_current_gene_overrides", override)
        assert (await run()).curated and (await run()).gene_summary == "curated"
        assert run.models == 1
    (row,) = store.rows.values()
    assert json.loads(row["json"])["gene_summary"] != "curated"
    reverted = await run()
    assert reverted.cache_status == "reused" and not reverted.curated and reverted.gene_summary != "curated"


# --- 7. mode off ---------------------------------------------------------------------------------


async def test_mode_off_after_caching_returns_the_untouched_normal_result(run, store, mysql_mode, monkeypatch):  # noqa: F811
    normal = GeneAnnotation(
        gene=GENE, cancer_associated=False, gene_summary="normal cache", evidence_support_score=0.9
    )
    now = datetime.now(timezone.utc)
    store.normal[GENE] = {"annotation": normal.model_dump(), "updated_at": now}
    await run()
    reads, saves = store.reads, store.saves
    monkeypatch.setattr(mysql_mode, "assessment_mode_enabled", False)
    off = await run()
    assert off.gene_summary == "normal cache" and off.external_evidence is None
    assert off.cache_reason == "fresh_high_evidence_support"
    assert (store.reads, store.saves) == (reads, saves) and run.models == 1


# --- 8. store failures ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", [
    "get_assessment_annotation", "save_assessment_annotation", "mark_assessment_pubmed_checked",
])  # fmt: skip
async def test_store_failure_never_fails_the_run(run, store, probe, monkeypatch, method):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("synthetic database outage")

    if method.startswith("mark"):
        await run()
        store.age(days=200)
    monkeypatch.setattr(store, method, broken)
    annotation = await run()
    assert annotation.error is None and annotation.gene_summary and annotation.external_evidence
    assert annotation.cache_status == ("reused" if method.startswith("mark") else "refreshed")


async def test_unreadable_row_is_a_miss(run, store):
    await run()
    (row,) = store.rows.values()
    row["json"] = json.dumps({"gene": None})
    assert (await run()).cache_status == "refreshed" and run.models == 2


# --- real MySQL -----------------------------------------------------------------------------------


async def test_mysql_round_trip(run, probe, mysql_store):  # noqa: F811
    fresh = await run(run_store=mysql_store)
    cached = await run(run_store=mysql_store)
    assert run.models == 1 and cached.cache_status == "reused" and _card(cached) == _card(fresh)
    assert await mysql_store.get_gene_annotation(GENE) is None
    async with mysql_store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "UPDATE assessment_gene_annotations SET updated_at = updated_at - INTERVAL 200 DAY, "
                "annotation_json = JSON_SET(annotation_json, '$.last_pubmed_checked_at', "
                "'2026-01-01T00:00:00+00:00')"
            )
            assert (await run(run_store=mysql_store)).cache_reason == "no_new_pubmed_pmids_since_last_check"
            await run(run_store=mysql_store)
            await cursor.execute(
                "SELECT COUNT(*), MAX(updated_at) < NOW() - INTERVAL 190 DAY FROM assessment_gene_annotations"
            )
            assert await cursor.fetchone() == (1, 1)
    assert run.models == 1 and probe.since[0].year == 2026 and probe.since[1] > probe.since[0]


async def test_mysql_check_time_does_not_overwrite_a_newer_row(mysql_store):  # noqa: F811
    key = {"assessment_id": "evidence/synthetic", "rationale_model": "m", "prompt_version": "v",
           "tumor_type": "", "max_papers": 15}
    old, new = (datetime(2026, 11, day, tzinfo=timezone.utc) for day in (1, 2))
    await mysql_store.save_assessment_annotation(GeneAnnotation(gene=GENE, gene_summary="new"), new, **key)
    await mysql_store.mark_assessment_pubmed_checked(GeneAnnotation(gene=GENE, gene_summary="old"), old, **key)
    row = await mysql_store.get_assessment_annotation(GENE, **key)
    assert row["annotation"]["gene_summary"] == "new" and row["updated_at"] == new
