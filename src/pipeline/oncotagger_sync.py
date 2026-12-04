"""Pull the newest OncoTagger export from Databricks and load it into MySQL.

    python -m src.pipeline.oncotagger_sync

Does nothing unless ONCOTAGGER_SYNC_ENABLED=true. Meant to run as a scheduled
job (docs/k8s/oncotagger-sync-cronjob.yaml).

What "newest not yet loaded" means: the live snapshot only moves forward.

1. Reconcile the ledger (a load that died after publishing is recorded ``done``).
2. List ONCOTAGGER_EXPORT_DIR (Files API) for ``oncotagger_outputs_<YYYYMMDD>.tar.gz``
   and take the NEWEST one. If it is already ``done`` in assessment_imports, do
   nothing (exit 0). Otherwise load it. Older exports in the directory are
   never loaded, even if they never were.
   The newer-than-live rule is enforced again at publish time, under the load's
   MySQL named lock (AssessmentStore.load_export): a slow sync of an older
   export that finishes after a faster sync of a newer one is refused and
   recorded as ``superseded``, so it can never replace the newer snapshot.
3. Stream the download into a temp file (ONCOTAGGER_SPOOL_DIR), computing its
   SHA-256 on the way. Spooling is required because the converter reads the
   archive twice (the class TSVs may come after the 43k gene records; see
   src/pipeline/oncotagger_import.py); re-downloading 374 MB for the second
   pass would double the transfer. Memory stays at one chunk; disk use is the
   compressed size (~374 MB), so give the job ~1 GiB of scratch space.
4. Convert and load through AssessmentStore.load_export (staging table + one
   atomic swap; a no-op if this export_id + sha256 is already loaded).

Failures are recorded in assessment_imports.error and the exit code is 1.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from src.config import settings
from src.pipeline import databricks_files
from src.pipeline.oncotagger_import import (
    EXPORT_NAME_RE,
    ConversionStats,
    export_info,
    iter_assessments,
    materialize,
)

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


def choose_export(
    exports: Iterable[RemoteExport], done_ids: Iterable[str]
) -> Optional[RemoteExport]:
    """The newest export in the directory, unless it is already loaded (then None)."""
    newest = max(exports, key=lambda e: e.date, default=None)
    if newest is None or newest.export_id in set(done_ids):
        return None
    return newest


async def sync_once(
    client: Any, store: Any, *, directory: str, spool_dir: str = ""
) -> Dict[str, Any]:
    exports = list_exports(client, directory)
    await store.reconcile()
    done = await store.done_export_ids()
    chosen = choose_export(exports, done)
    summary: Dict[str, Any] = {
        "directory": directory,
        "exports_found": [e.name for e in exports],
        "already_loaded": sorted(done),
    }
    if chosen is None:
        logger.info("No OncoTagger export newer than the loaded ones in %s", directory)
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
                result = await store.load_export(info, iter_assessments(path, info, stats))
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                close()
    except Exception as exc:
        if not loading:  # e.g. the download or the spool failed
            await store.record_failure(
                chosen.export_id, chosen.name, f"{type(exc).__name__}: {exc}"
            )
        raise
    return {
        **summary,
        "status": result.status,
        "load": result.as_dict(),
        "conversion": stats.as_dict(),
    }


async def _run() -> Dict[str, Any]:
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
        )
    finally:
        await store.close()


def main(argv: Optional[List[str]] = None) -> int:
    argparse.ArgumentParser(
        prog="python -m src.pipeline.oncotagger_sync",
        description="Load the newest OncoTagger export from Databricks into gene_assessments.",
    ).parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if not settings.oncotagger_sync_enabled:
        print("OncoTagger sync is disabled (set ONCOTAGGER_SYNC_ENABLED=true); nothing to do.")
        return 0
    try:
        summary = asyncio.run(_run())
    except Exception as exc:
        logger.error("OncoTagger sync failed: %s: %s", type(exc).__name__, exc)
        return 1
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
