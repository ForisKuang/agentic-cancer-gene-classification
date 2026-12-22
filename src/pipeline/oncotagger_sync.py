"""Pull the newest OncoTagger export from Databricks and load it into MySQL.

    python -m src.pipeline.oncotagger_sync

Does nothing unless ONCOTAGGER_SYNC_ENABLED=true. Meant to run as a scheduled
job (docs/k8s/oncotagger-sync-cronjob.yaml).

What "newest not yet loaded" means: the live snapshot only moves forward.

1. Reconcile the ledger (a load that died after publishing is recorded ``done``).
2. List ONCOTAGGER_EXPORT_DIR (Files API) for ``oncotagger_outputs_<YYYYMMDD>.tar.gz``.
   Candidates are those NOT already ``done`` or ``superseded`` in
   assessment_imports (a ``failed`` export is a candidate again: it is
   retried). Walk them newest first (:func:`plan_sync`):

   - older than the live export: record it ``superseded`` WITHOUT downloading
     it, and continue (so a stale export is never downloaded, then or later);
   - the live export itself (same export_id but no ``done`` ledger row, which
     only a hand-edited ledger produces): skip it with a warning, no download;
   - the first candidate NEWER than the live export (or any, if nothing is
     live): load it, and stop.

   If no candidate is newer than live, do nothing and exit 0. Candidates
   between live and the one loaded are left for the next run, which marks
   them ``superseded``.
   The newer-than-live rule is enforced again under the load's MySQL named
   lock, at load start and right before the swap (AssessmentStore.load_export):
   a slow sync of an older export that finishes after a faster sync of a newer
   one is refused and recorded ``superseded``. That is a normal outcome
   (status ``superseded``, exit 0), not a failure. Likewise, if the download
   itself fails but a newer export has gone live meanwhile, the export is
   recorded ``superseded`` (exit 0); otherwise the failure is recorded
   ``failed`` (exit 1). A failure record never overwrites ``superseded``.
3. Stream the download into a temp file (ONCOTAGGER_SPOOL_DIR), computing its
   SHA-256 on the way. Spooling is required because the converter reads the
   archive twice (the class TSVs may come after the 43k gene records; see
   src/pipeline/oncotagger_import.py); re-downloading 374 MB for the second
   pass would double the transfer. Memory stays at one chunk; disk use is the
   compressed size (~374 MB), so give the job ~1 GiB of scratch space.
4. Convert and load through AssessmentStore.load_export (staging table + one
   atomic swap; a no-op if this export_id + sha256 is already loaded).
   An export whose gene counts differ too much from the live ones is refused
   (AssessmentStore "Size guard"): status ``refused``, exit 1, live rows
   untouched. It stays ``failed``, so every run downloads and refuses it again
   until a newer export arrives or an operator accepts that one file:

       python -m src.pipeline.oncotagger_sync --accept-large-change <sha256>

The printed summary has the class-group counts before and after (``counts``)
whenever an export was staged and compared.

Failures are recorded in assessment_imports.error and the exit code is 1.
Only an actual failure exits non-zero; stale exports never do.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional

from src.config import settings
from src.pipeline import databricks_files
from src.pipeline.assessment_store import LargeChangeError, StaleExportError
from src.pipeline.oncotagger_import import (
    EXPORT_NAME_RE,
    ConversionStats,
    export_info,
    iter_scored_assessments,
    materialize,
    sha256_arg,
)
from src.pipeline.oncotagger_import import PRODUCER

# Ledger statuses that take an export out of the candidates for good.
_SETTLED = frozenset({"done", "superseded"})

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RemoteExport:
    name: str
    path: str
    date: str  # YYYYMMDD

    @property
    def export_id(self) -> str:
        return f"oncotagger_outputs_{self.date}"


def list_exports(client: Any, directory: str) -> List[RemoteExport]:
    """Every ``oncotagger_outputs_<YYYYMMDD>.tar.gz`` in ``directory``, oldest first."""
    exports = []
    for remote in databricks_files.list_files(client, directory):
        match = EXPORT_NAME_RE.match(remote.name)
        if match:
            exports.append(RemoteExport(remote.name, remote.path, match.group("date")))
    return sorted(exports, key=lambda e: e.date)


@dataclass
class SyncPlan:
    load: Optional[RemoteExport] = None  # the export to download and load
    supersede: List[RemoteExport] = field(default_factory=list)  # never downloaded
    skipped_live: List[RemoteExport] = field(default_factory=list)
    live_export_id: Optional[str] = None


def plan_sync(
    exports: Iterable[RemoteExport],
    statuses: Mapping[str, str],
    live_export_ids: Iterable[str],
) -> SyncPlan:
    """Decide what one sync run does; see the module docstring, step 2.

    ``statuses`` maps export_id -> ledger status; ``live_export_ids`` are the
    export_ids of the producer's live rows. Pure: no I/O.
    """
    live = max(live_export_ids, default=None)
    plan = SyncPlan(live_export_id=live)
    candidates = [e for e in exports if statuses.get(e.export_id) not in _SETTLED]
    for export in sorted(candidates, key=lambda e: e.date, reverse=True):
        if live is not None and export.export_id < live:
            plan.supersede.append(export)
        elif live is not None and export.export_id == live:
            plan.skipped_live.append(export)
        else:
            plan.load = export
            break
    return plan


async def sync_once(
    client: Any,
    store: Any,
    *,
    directory: str,
    spool_dir: str = "",
    accept_large_change: Optional[str] = None,
) -> Dict[str, Any]:
    """One sync run; returns the summary to print. Status ``refused`` is a failure."""
    exports = list_exports(client, directory)
    await store.reconcile()
    statuses = {record.export_id: record.status for record in await store.list_imports()}
    plan = plan_sync(exports, statuses, await store.live_export_ids(PRODUCER))
    summary: Dict[str, Any] = {
        "directory": directory,
        "exports_found": [e.name for e in exports],
        "already_loaded": sorted(k for k, v in statuses.items() if v == "done"),
        "live_export_id": plan.live_export_id,
        "superseded_without_download": [e.export_id for e in plan.supersede],
    }
    for export in plan.supersede:
        logger.info("%s is older than the live %s; superseded", export.name, plan.live_export_id)
        await store.mark_superseded(
            export.export_id,
            export.name,
            f"older than the live export {plan.live_export_id}; not downloaded",
        )
    for export in plan.skipped_live:
        logger.warning(
            "%s is the live export but the ledger does not say done; not reloading", export.name
        )
    chosen = plan.load
    if chosen is None:
        logger.info("No OncoTagger export newer than the live one in %s", directory)
        return {**summary, "status": "up_to_date"}

    logger.info("Syncing %s", chosen.path)
    stats = ConversionStats()
    loading = False
    try:
        stream = databricks_files.open_download(client, chosen.path)
        try:
            with materialize(stream, spool_dir or None) as (path, digest):
                info = export_info(path, digest, file_name=chosen.name, export_date=chosen.date)
                # From here load_export records conversion / load failures itself.
                loading = True
                result = await store.load_export(
                    info,
                    iter_scored_assessments(path, info, stats),
                    accept_large_change=accept_large_change,
                )
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                close()
    except StaleExportError as exc:
        # A newer export went live while this one downloaded (another run of
        # the job). load_export recorded it 'superseded'; nothing failed.
        logger.info("%s", exc)
        return {
            **summary,
            "status": "superseded",
            "load": {"export_id": chosen.export_id, "status": "superseded", "detail": str(exc)},
            "conversion": stats.as_dict(),
        }
    except LargeChangeError as exc:
        # load_export recorded it 'failed'. Returned rather than raised so that
        # the summary, with the counts, is still printed; main() exits 1.
        logger.error("%s", exc)
        return {
            **summary,
            "status": "refused",
            "load": {"export_id": chosen.export_id, "status": "refused", "detail": str(exc)},
            "counts": exc.counts.as_dict(),
            "conversion": stats.as_dict(),
        }
    except Exception as exc:
        if loading:  # load_export recorded it
            raise
        # e.g. the download or the spool failed. If a newer export went live
        # meanwhile (another run), this one is superseded whatever happened to
        # its download: record that, as the locked load path would, and stop.
        error = f"{type(exc).__name__}: {exc}"
        newer = [e for e in await store.live_export_ids(PRODUCER) if e > chosen.export_id]
        if not newer:
            await store.record_failure(chosen.export_id, chosen.name, error)
            raise
        logger.warning("%s failed (%s), but %s is live; superseded", chosen.name, error, newer[-1])
        detail = f"{newer[-1]} went live while this export was downloading ({error})"
        await store.mark_superseded(chosen.export_id, chosen.name, detail)
        return {
            **summary,
            "status": "superseded",
            "load": {"export_id": chosen.export_id, "status": "superseded", "detail": detail},
            "conversion": stats.as_dict(),
        }
    return {
        **summary,
        "status": result.status,
        "load": result.as_dict(),
        "counts": result.counts.as_dict() if result.counts else None,
        "conversion": stats.as_dict(),
    }


async def _run(accept_large_change: Optional[str] = None) -> Dict[str, Any]:
    from src.pipeline.assessment_store import AssessmentStore

    client = databricks_files.workspace_client()
    store = await AssessmentStore.create()
    try:
        await store.ensure_schema()
        return await sync_once(
            client,
            store,
            directory=settings.oncotagger_export_dir,
            spool_dir=settings.oncotagger_spool_dir,
            accept_large_change=accept_large_change,
        )
    finally:
        await store.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.pipeline.oncotagger_sync",
        description="Load the newest OncoTagger export from Databricks into gene_assessments.",
    )
    parser.add_argument(
        "--accept-large-change",
        metavar="SHA256",
        type=sha256_arg,
        help="Publish the export file with this SHA-256 even if its gene counts differ from the "
        "live export by more than ONCOTAGGER_MAX_CHANGE_FRACTION; no other file is affected",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if not settings.oncotagger_sync_enabled:
        print("OncoTagger sync is disabled (set ONCOTAGGER_SYNC_ENABLED=true); nothing to do.")
        return 0
    try:
        summary = asyncio.run(_run(args.accept_large_change))
    except Exception as exc:
        logger.error("OncoTagger sync failed: %s: %s", type(exc).__name__, exc)
        return 1
    print(json.dumps(summary, indent=2, default=str))
    return 1 if summary["status"] == "refused" else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
