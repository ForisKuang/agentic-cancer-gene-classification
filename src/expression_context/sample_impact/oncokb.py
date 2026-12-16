"""Allow-listed OncoKB batch requests. No descriptions, identifiers or query IDs."""

import asyncio
import re
from collections import defaultdict
from itertools import batched, chain
from pathlib import Path

import httpx

from .models import CNA, SV, Annotation, ImpactRecord, Mutation
from .symbols import GENES, cdkn2a_reason, cdkn2a_source

BASE = "https://www.oncokb.org/api/v1/annotate/"
DEADLINE = 30
BATCH_SIZE = 100
# Up to 300 initial batches across the three 10,000-finding sections.
MAX_REQUESTS = 320
HERE = Path(__file__).parent


def _terms(path):
    return frozenset(
        line for line in path.read_text().splitlines() if line and not line.startswith("#")
    )


TUMOURS = _terms(HERE / "oncotree.txt")
PRECURSORS = {
    old: current
    for line in _terms(HERE / "oncotree_precursors.tsv")
    for old, current in [line.split("\t")]
    if current in TUMOURS
}
# Single-letter HGVS and the compact splice/promoter conventions used in MAF.
AA = r"[ACDEFGHIKLMNPQRSTVWYX*]"
SITE = rf"{AA}[1-9][0-9]{{0,4}}"
PROTEIN = re.compile(
    rf"{SITE}(?:{AA}|Ter|=|\?|_splice)"
    rf"|{SITE}(?:{AA})?fs(?:\*|Ter|X)?[0-9?]{{0,5}}"
    rf"|{SITE}(?:_{SITE})?(?:(?:delins|ins){AA}+|(?:del|dup){AA}*)"
    rf"|(?:\*|X|Ter)[1-9][0-9]{{0,4}}{AA}ext(?:Ter|\*|X)[0-9?]{{1,5}}"
    r"|M1ext-[1-9][0-9]{0,4}|[Pp]romoter|(?:c\.)?-(?:124|146)C>T"
)


def _skip_reason(item, tumour):
    if isinstance(item, CNA) and item.change == "conflicting":
        return "conflicting"
    if isinstance(item, SV):
        pairs = [(item.gene1, item.source_gene1), (item.gene2, item.source_gene2)]
    elif isinstance(item, CNA) and item.gene == "CDKN2A":
        # A merged target is not itself evidence for the call.
        names = [s.gene for s in item.sources if s.change == item.change]
        if not item.sources:
            names = [item.source_gene or item.gene]
        pairs = [(item.gene, name) for name in names if cdkn2a_source(name) != "p14arf"]
        if not pairs:
            return "p14arf_reading_frame"
    elif isinstance(item, CNA) and item.sources:
        pairs = [(item.gene, s.gene) for s in item.sources]
    else:
        pairs = [(item.gene, item.source_gene)]
    for gene, source in pairs:
        if gene:
            for name in (gene, source):
                if name and (
                    reason := cdkn2a_reason(name, "CDKN2A" if item.gene_id_mismatch else gene)
                ):
                    if reason == "p14arf_reading_frame" or not item.gene_id_mismatch:
                        return reason
    if item.gene_id_mismatch:
        return "gene_id_mismatch"
    if (
        isinstance(item, Mutation)
        and item.chromosome
        and not re.fullmatch(r"(?:chr)?(?:[1-9]|1[0-9]|2[0-2]|X|Y|MT?)", item.chromosome)
    ):
        return "unknown_chromosome"
    if isinstance(item, (SV, Mutation)) and item.origin.lower() == "germline":
        return "germline"
    if tumour not in TUMOURS:
        return "unknown_oncotree"
    genes = (item.gene1, item.gene2 or item.gene1) if isinstance(item, SV) else (item.gene,)
    if any(g not in GENES for g in genes):
        return "unknown_gene"
    if isinstance(item, Mutation):
        if not item.protein_change:
            return "missing_protein_change"
        if len(item.protein_change) > 128 or not PROTEIN.fullmatch(
            item.protein_change.removeprefix("p.")
        ):
            return "unknown_protein_change"
    return None


def _query(item):
    if isinstance(item, Mutation):
        alteration = item.protein_change.removeprefix("p.")
        if item.gene == "TERT" and alteration.casefold() == "promoter":
            alteration = "Promoter Mutation"
        return "mutations/byProteinChange", dict(
            gene={"hugoSymbol": item.gene}, alteration=alteration
        )
    if isinstance(item, CNA):
        return "copyNumberAlterations", dict(
            gene={"hugoSymbol": item.gene},
            copyNameAlterationType="LOSS"
            if item.change == "shallow_deletion"
            else item.change.upper(),
        )
    return "structuralVariants", dict(
        geneA={"hugoSymbol": item.gene1},
        geneB={"hugoSymbol": item.gene2 or item.gene1},
        functionalFusion=item.fusion,
        structuralVariantType="DELETION" if item.gene1 == item.gene2 else item.sv_type,
    )


def _items(record):
    return chain(record.mutations.findings, record.cnas.findings, record.svs.findings)


def prepare(record: ImpactRecord, token: str | None):
    """Discard imported annotations before saving, including on disabled installations."""
    code = record.oncotree_code
    record.oncokb_tumor_type = code if code in TUMOURS else PRECURSORS.get(code)
    for item in _items(record):
        caution = item.oncokb.caution if isinstance(item, SV) else None
        reason = _skip_reason(item, record.oncokb_tumor_type) or (
            "pending" if token else "disabled"
        )
        item.oncokb = Annotation(caution=caution, reason=reason)


def _apply_result(item, result):
    if not isinstance(result, dict) or not result.get("dataVersion"):
        return
    try:
        item.oncokb = Annotation(
            status="annotated",
            data_version=result["dataVersion"],
            highest_sensitive_level=result.get("highestSensitiveLevel"),
            highest_resistance_level=result.get("highestResistanceLevel"),
            oncogenic=result.get("oncogenic") or None,
            caution=item.oncokb.caution,
            queried_as_deletion=isinstance(item, SV)
            and item.gene1 == item.gene2
            and item.sv_type != "DELETION",
        )
    except ValueError:
        return


async def _request(client, endpoint, batch, budget):
    """Publish each completed half before awaiting the other half."""
    for attempt in range(2):
        if next(budget, None) is None:
            for item, _ in batch:
                item.oncokb.reason = "request_limit"
            return
        retryable = False
        delay = 0.15
        try:
            response = await client.post(endpoint, json=[payload for _, payload in batch])
            if response.status_code == 400 and len(batch) > 1:
                middle = len(batch) // 2
                await _request(client, endpoint, batch[:middle], budget)
                await _request(client, endpoint, batch[middle:], budget)
                return
            retryable = response.status_code == 429 or response.status_code >= 500
            if response.status_code == 429:
                delay = max(0, float(response.headers.get("Retry-After", delay)))
            elif response.status_code < 500:
                response.raise_for_status()
                results = response.json()
                if isinstance(results, list) and len(results) == len(batch):
                    for (item, _), result in zip(batch, results):
                        item.oncokb.reason = "annotation_failed"
                        item.oncokb.retryable = False
                        _apply_result(item, result)
                    return
                break
        except httpx.TransportError:
            retryable = True
        except (ValueError, httpx.HTTPError):
            break
        if not attempt:
            await asyncio.sleep(delay)
    for item, _ in batch:
        item.oncokb.reason = "annotation_failed"
        item.oncokb.retryable = retryable


async def annotate(record: ImpactRecord, token: str | None):
    if not token:
        return
    groups = defaultdict(list)
    for item in _items(record):
        if item.oncokb.reason == "pending":
            endpoint, payload = _query(item)
            payload["tumorType"] = record.oncokb_tumor_type
            groups[endpoint].append((item, payload))
            item.oncokb = Annotation(
                status="failed", reason="deadline", retryable=True, caution=item.oncokb.caution
            )
    if not groups:
        return
    work = iter(
        (endpoint, batch)
        for endpoint, entries in groups.items()
        for batch in batched(entries, BATCH_SIZE)
    )
    # next() consumes a slot without an await, shared by all four workers,
    # recursive splits and transport retries.
    budget = iter(range(MAX_REQUESTS))

    async def worker():
        for endpoint, batch in work:
            try:
                await _request(client, endpoint, batch, budget)
            except Exception:
                for item, _ in batch:
                    if item.oncokb.reason == "deadline":
                        item.oncokb.reason = "client_error"

    try:
        async with (
            asyncio.timeout(DEADLINE),
            httpx.AsyncClient(
                base_url=BASE, timeout=5, headers={"Authorization": f"Bearer {token}"}
            ) as client,
            asyncio.TaskGroup() as group,
        ):
            for _ in range(4):
                group.create_task(worker())
    except TimeoutError:
        return
    except Exception:
        for item in _items(record):
            if item.oncokb.reason == "deadline":
                item.oncokb.reason = "client_error"
