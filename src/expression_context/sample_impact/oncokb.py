"""Send only structured alterations. Never include raw descriptions or query IDs."""

import asyncio
from itertools import chain

import httpx

from .models import CNA, SV, Annotation, ImpactRecord, Mutation

BASE = "https://www.oncokb.org/api/v1/annotate/"


def _query(item):
    if isinstance(item, Mutation) and item.protein_change:
        return "mutations/byProteinChange", dict(
            gene={"hugoSymbol": item.gene}, alteration=item.protein_change.removeprefix("p.")
        )
    if isinstance(item, CNA):
        return "copyNumberAlterations", dict(
            gene={"hugoSymbol": item.gene},
            copyNameAlterationType="LOSS"
            if item.change == "shallow_deletion"
            else item.change.upper(),
        )
    if isinstance(item, SV) and item.origin == "SOMATIC":
        return "structuralVariants", dict(
            geneA={"hugoSymbol": item.gene1},
            geneB={"hugoSymbol": item.gene2},
            functionalFusion=item.fusion,
            structuralVariantType="FUSION" if item.fusion else item.sv_type,
        )
    return None


async def _request(client, endpoint, payload):
    for attempt in range(2):
        try:
            response = await client.post(endpoint, json=[payload])
            if response.status_code < 500 and response.status_code != 429:
                response.raise_for_status()
                (result,) = response.json()
                return Annotation(
                    status="annotated",
                    data_version=result["dataVersion"],
                    highest_sensitive_level=result.get("highestSensitiveLevel"),
                    highest_resistance_level=result.get("highestResistanceLevel"),
                    oncogenic=result.get("oncogenic"),
                )
        except httpx.TransportError:
            pass
        except Exception:
            break
        if not attempt:
            await asyncio.sleep(0.15)
    return Annotation(status="failed")


async def annotate(record: ImpactRecord, token: str | None):
    pending = []
    for item in chain(record.mutations.findings, record.cnas.findings, record.svs.findings):
        # Never trust imported annotations, even when the integration is disabled.
        item.oncokb = Annotation()
        if token and (query := _query(item)):
            endpoint, payload = query
            payload["tumorType"] = record.oncotree_code
            item.oncokb = Annotation(status="failed")
            pending.append((item, endpoint, payload))
    if not pending:
        return
    work = iter(pending)

    async def worker():
        for item, endpoint, payload in work:
            item.oncokb = await _request(client, endpoint, payload)

    try:
        async with (
            asyncio.timeout(30),
            httpx.AsyncClient(
                base_url=BASE, timeout=5, headers={"Authorization": f"Bearer {token}"}
            ) as client,
            asyncio.TaskGroup() as group,
        ):
            for _ in range(min(4, len(pending))):
                group.create_task(worker())
    except Exception:
        # Client setup errors and overall deadline leave unfinished items failed.
        return
