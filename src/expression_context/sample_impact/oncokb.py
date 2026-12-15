"""Allow-listed OncoKB batch requests. No descriptions, identifiers or query IDs."""

import asyncio
import re
from collections import defaultdict
from itertools import batched, chain
from pathlib import Path

import httpx

from .models import CNA, SV, Annotation, ImpactRecord, Mutation
from .symbols import GENES

BASE = "https://www.oncokb.org/api/v1/annotate/"
DEADLINE = 30
BATCH_SIZE = 100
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
        caution = (
            item.frame
            if isinstance(item, SV) and item.frame in ("antisense", "out_of_frame", "mid_exon")
            else None
        )
        reason = _skip_reason(item, record.oncokb_tumor_type) or (
            "pending" if token else "disabled"
        )
        item.oncokb = Annotation(caution=caution, reason=reason)


async def _request(client, endpoint, payload):
    for attempt in range(2):
        delay = 0.15
        try:
            response = await client.post(endpoint, json=payload)
            if response.status_code == 400 and len(payload) > 1:
                # Isolate a rejected alteration without changing result order
                # or spawning extra workers. The same overall deadline applies.
                middle = len(payload) // 2
                results = []
                for part in (payload[:middle], payload[middle:]):
                    subset = await _request(client, endpoint, part)
                    results.extend(subset if subset is not None else [None] * len(part))
                return results
            if response.status_code == 429:
                delay = max(0, float(response.headers.get("Retry-After", delay)))
            elif response.status_code < 500:
                response.raise_for_status()
                results = response.json()
                if isinstance(results, list) and len(results) == len(payload):
                    return results
                return None
        except httpx.TransportError:
            pass
        except (ValueError, httpx.HTTPError):
            return None
        if not attempt:
            await asyncio.sleep(delay)
    return None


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
                status="failed", reason="deadline", caution=item.oncokb.caution
            )
    if not groups:
        return
    work = iter(
        (endpoint, batch)
        for endpoint, entries in groups.items()
        for batch in batched(entries, BATCH_SIZE)
    )

    async def worker():
        for endpoint, batch in work:
            try:
                results = await _request(client, endpoint, [payload for _, payload in batch])
            except Exception:
                results = None
            for i, (item, _) in enumerate(batch):
                item.oncokb.reason = "annotation_failed"
                if results is None:
                    continue
                result = results[i]
                if not isinstance(result, dict) or not result.get("dataVersion"):
                    continue
                try:
                    item.oncokb = Annotation(
                        status="annotated",
                        data_version=result["dataVersion"],
                        highest_sensitive_level=result.get("highestSensitiveLevel"),
                        highest_resistance_level=result.get("highestResistanceLevel"),
                        oncogenic=result.get("oncogenic") or None,
                        caution=item.oncokb.caution,
                    )
                except ValueError:
                    continue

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
