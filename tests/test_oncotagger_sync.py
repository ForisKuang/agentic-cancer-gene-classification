"""OncoTagger sync job (src/pipeline/oncotagger_sync.py, databricks_files.py).

The Databricks client is a fake built from the SDK's own response types; no
network. Data is SYNTHETIC (tests/fixtures/oncotagger_export/).
"""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from databricks.sdk.service.files import DirectoryEntry, DownloadResponse

from src.config import settings
from src.pipeline import databricks_files, oncotagger_sync
from src.pipeline.assessment_store import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_SUPERSEDED,
    AssessmentStore,
    LoadResult,
)
from src.pipeline.oncotagger_sync import RemoteExport, plan_sync, sync_once
from tests.oncotagger_fixture import build_tarball
from tests.test_assessment_store import store  # noqa: F401  (real-MySQL fixture)

EXPORT_DIR = "/Volumes/synthetic/oncotagger/files/runs/exports"


class FakeFiles:
    def __init__(self, files: dict[str, bytes], fail_download: bool = False):
        self._files = files
        self.downloads: list[str] = []
        self.fail_download = fail_download

    def list_directory_contents(self, directory_path: str):
        assert directory_path == EXPORT_DIR
        yield DirectoryEntry(name="older_runs", path=f"{EXPORT_DIR}/older_runs", is_directory=True)
        for name, data in self._files.items():
            yield DirectoryEntry(
                name=name, path=f"{EXPORT_DIR}/{name}", file_size=len(data), is_directory=False
            )

    def download(self, file_path: str) -> DownloadResponse:
        self.downloads.append(file_path)
        if self.fail_download:
            raise ConnectionError("synthetic download failure")
        name = file_path.rsplit("/", 1)[1]
        return DownloadResponse(contents=io.BytesIO(self._files[name]))


class FakeStore:
    """The ledger and live table as plain dicts (no database)."""

    def __init__(self, done: dict[str, str] | None = None):
        self.done = dict(done or {})  # export_id -> sha256
        self.statuses = {export_id: "done" for export_id in self.done}
        self.live = max(self.done, default=None)
        self.loaded: list = []
        self.failures: list = []
        self.superseded: list = []

    async def list_imports(self):
        return [SimpleNamespace(export_id=k, status=v) for k, v in self.statuses.items()]

    async def live_export_ids(self, producer):
        assert producer == "oncotagger"
        return [self.live] if self.live else []

    async def reconcile(self):
        self.reconciled = getattr(self, "reconciled", 0) + 1
        return []

    async def load_export(self, info, records, *, accept_large_change=None):
        if self.done.get(info.export_id) == info.sha256:
            return LoadResult(info.export_id, "already_loaded", 0)
        records = list(records)
        self.loaded.append((info, records))
        self.done[info.export_id] = info.sha256
        self.statuses[info.export_id] = "done"
        self.live = info.export_id
        return LoadResult(info.export_id, "loaded", len(records))

    def _unloaded(self, export_id, status, keep):
        if self.statuses.get(export_id) not in keep:
            self.statuses[export_id] = status

    async def record_failure(self, export_id, file_name, error):
        self.failures.append((export_id, file_name, error))
        self._unloaded(export_id, "failed", ("done", "running", "superseded"))

    async def mark_superseded(self, export_id, file_name, reason):
        self.superseded.append(export_id)
        self._unloaded(export_id, "superseded", ("done", "running"))


def _tarball_bytes(tmp_path: Path, date: str) -> bytes:
    return build_tarball(tmp_path / date, date).read_bytes()


def _client(files: dict[str, bytes], **kwargs):
    return SimpleNamespace(files=FakeFiles(files, **kwargs))


def _exports(*dates: str) -> list[RemoteExport]:
    return [RemoteExport(f"oncotagger_outputs_{d}.tar.gz", f"/x/{d}", d) for d in dates]


def _ids(exports) -> list[str]:
    return [e.date for e in exports]


def test_plan_takes_the_newest_candidate_when_nothing_is_live():
    plan = plan_sync(_exports("20261001", "20261101", "20261201"), {}, [])
    assert plan.load.date == "20261201" and plan.supersede == []


def test_plan_supersedes_older_candidates_without_loading_them():
    exports = _exports("20261001", "20261101", "20261201")
    done = {"oncotagger_outputs_20261201": "done"}
    plan = plan_sync(exports, done, ["oncotagger_outputs_20261201"])
    assert plan.load is None and _ids(plan.supersede) == ["20261101", "20261001"]


def test_plan_ignores_settled_exports_and_retries_failed_ones():
    exports = _exports("20261001", "20261101", "20261201")
    statuses = {
        "oncotagger_outputs_20261001": "superseded",
        "oncotagger_outputs_20261101": "done",
        "oncotagger_outputs_20261201": "failed",
    }
    plan = plan_sync(exports, statuses, ["oncotagger_outputs_20261101"])
    assert plan.load.date == "20261201" and plan.supersede == []


def test_plan_loads_the_first_newer_than_live_and_leaves_the_rest():
    exports = _exports("20261101", "20270101", "20270201")
    plan = plan_sync(exports, {}, ["oncotagger_outputs_20261201"])
    assert plan.load.date == "20270201"
    assert _ids(plan.supersede) == []  # walked newest first: stopped at the load


def test_plan_never_reloads_the_live_export_id():
    plan = plan_sync(_exports("20261201"), {}, ["oncotagger_outputs_20261201"])
    assert plan.load is None and plan.supersede == [] and _ids(plan.skipped_live) == ["20261201"]


async def test_sync_downloads_and_loads_the_newest_unloaded_export(tmp_path):
    files = {
        "oncotagger_outputs_20261001.tar.gz": _tarball_bytes(tmp_path, "20261001"),
        "oncotagger_outputs_20261101.tar.gz": _tarball_bytes(tmp_path, "20261101"),
        "README_oncotagger_outputs_20261101.txt": b"SYNTHETIC readme",
        "oncotagger_outputs_20261101.tar.gz.partial": b"ignored",
    }
    client = _client(files)
    fake = FakeStore(done={"oncotagger_outputs_20261001": "x" * 64})
    summary = await sync_once(client, fake, directory=EXPORT_DIR, spool_dir=str(tmp_path))
    assert summary["status"] == "loaded"
    assert fake.superseded == []
    assert fake.reconciled == 1  # the ledger is reconciled before choosing
    assert client.files.downloads == [f"{EXPORT_DIR}/oncotagger_outputs_20261101.tar.gz"]
    ((info, records),) = fake.loaded
    assert info.export_id == "oncotagger_outputs_20261101"
    assert info.file_name == "oncotagger_outputs_20261101.tar.gz"
    assert info.sha256 == hashlib.sha256(files[info.file_name]).hexdigest()
    assert len(records) == 4 and summary["conversion"]["records"] == 4
    assert list(tmp_path.glob("oncotagger-export-*")) == []  # spool cleaned up

    # Second run: nothing newer -> no download at all.
    again = await sync_once(client, fake, directory=EXPORT_DIR, spool_dir=str(tmp_path))
    assert again["status"] == "up_to_date"
    assert len(client.files.downloads) == 1


async def test_sync_with_no_exports_is_up_to_date():
    summary = await sync_once(_client({}), FakeStore(), directory=EXPORT_DIR)
    assert summary["status"] == "up_to_date" and summary["exports_found"] == []


async def test_download_failure_is_recorded(tmp_path):
    files = {"oncotagger_outputs_20261101.tar.gz": _tarball_bytes(tmp_path, "20261101")}
    fake = FakeStore()
    with pytest.raises(ConnectionError):
        await sync_once(_client(files, fail_download=True), fake, directory=EXPORT_DIR)
    ((export_id, file_name, error),) = fake.failures
    assert export_id == "oncotagger_outputs_20261101"
    assert "synthetic download failure" in error
    assert fake.loaded == []


async def test_sync_against_mysql_loads_then_is_a_no_op(store, tmp_path):  # noqa: F811
    files = {
        "oncotagger_outputs_20261101.tar.gz": _tarball_bytes(tmp_path, "20261101"),
        "oncotagger_outputs_20261201.tar.gz": _tarball_bytes(tmp_path, "20261201"),
    }
    client = _client(files)
    first = await sync_once(client, store, directory=EXPORT_DIR)
    assert first["load"] == {
        "export_id": "oncotagger_outputs_20261201",
        "status": "loaded",
        "n_records": 4,
    }
    assert set(await store.done_export_ids()) == {"oncotagger_outputs_20261201"}
    # The sync job loads scores.tsv into the score columns too.
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(f"SELECT central_score FROM {store.table} WHERE gene = 'SYNTHOT1'")
            assert await cursor.fetchall() == ((0.93456789,),)
    second = await sync_once(client, store, directory=EXPORT_DIR)
    assert second["status"] == "up_to_date"


async def test_sync_records_download_failure_in_mysql(store, tmp_path):  # noqa: F811
    files = {"oncotagger_outputs_20261101.tar.gz": _tarball_bytes(tmp_path, "20261101")}
    with pytest.raises(ConnectionError):
        await sync_once(_client(files, fail_download=True), store, directory=EXPORT_DIR)
    record = await store.get_import("oncotagger_outputs_20261101")
    assert record.status == "failed" and "synthetic download failure" in record.error


def test_main_is_a_no_op_when_disabled(monkeypatch, capsys):
    monkeypatch.setattr(settings, "oncotagger_sync_enabled", False)

    def must_not_connect():
        raise AssertionError("disabled sync must not build a Databricks client")

    monkeypatch.setattr(databricks_files, "workspace_client", must_not_connect)
    assert oncotagger_sync.main([]) == 0
    assert "disabled" in capsys.readouterr().out


def test_main_fails_cleanly_without_credentials(monkeypatch, caplog):
    monkeypatch.setattr(settings, "oncotagger_sync_enabled", True)
    monkeypatch.setattr(settings, "databricks_host", "")
    monkeypatch.setattr(settings, "databricks_client_id", "")
    monkeypatch.setattr(settings, "databricks_client_secret", "synthetic-secret-value")
    assert oncotagger_sync.main([]) == 1
    assert "DATABRICKS_HOST, DATABRICKS_CLIENT_ID" in caplog.text
    assert "synthetic-secret-value" not in caplog.text


def test_workspace_client_uses_oauth_m2m_and_direct_files_api(monkeypatch):
    import databricks.sdk
    import databricks.sdk.config

    captured = {}

    def fake_config(**kwargs):
        captured.update(kwargs)
        return "config"

    monkeypatch.setattr(databricks.sdk.config, "Config", fake_config)
    monkeypatch.setattr(databricks.sdk, "WorkspaceClient", lambda *, config: ("client", config))
    monkeypatch.setattr(settings, "databricks_host", "https://synthetic.cloud.databricks.com")
    monkeypatch.setattr(settings, "databricks_client_id", "synthetic-id")
    monkeypatch.setattr(settings, "databricks_client_secret", "synthetic-secret")
    assert databricks_files.workspace_client() == ("client", "config")
    assert captured == {
        "host": "https://synthetic.cloud.databricks.com",
        "client_id": "synthetic-id",
        "client_secret": "synthetic-secret",
        "auth_type": "oauth-m2m",
        # No presigned cloud-storage URLs: download via the workspace host only.
        "disable_experimental_files_api_client": True,
    }


def test_direct_download_flag_is_a_real_sdk_setting():
    from databricks.sdk.config import Config
    from databricks.sdk.mixins.files import FilesExt

    names = {attr.name: attr for attr in Config.attributes()}
    assert names["disable_experimental_files_api_client"].env == (
        "DATABRICKS_DISABLE_EXPERIMENTAL_FILES_API_CLIENT"
    )
    import inspect

    assert "disable_experimental_files_api_client" in inspect.getsource(FilesExt.download)


def test_list_files_skips_directories():
    client = _client({"oncotagger_outputs_20261101.tar.gz": b"x"})
    files = databricks_files.list_files(client, EXPORT_DIR)
    assert [(f.name, f.size) for f in files] == [("oncotagger_outputs_20261101.tar.gz", 1)]


async def test_slower_older_sync_cannot_publish_after_a_newer_one(store, tmp_path):  # noqa: F811
    """Sync A picks 20261101 (then the newest); while it downloads, sync B
    publishes 20261201. A's load is refused under the lock and recorded."""
    old = {"oncotagger_outputs_20261101.tar.gz": _tarball_bytes(tmp_path, "20261101")}
    new = {"oncotagger_outputs_20261201.tar.gz": _tarball_bytes(tmp_path, "20261201")}
    newer_sync_done = []

    class SlowFiles(FakeFiles):
        def download(self, file_path):
            # The faster, newer sync runs to completion before A's download returns.
            # (A separate thread and event loop, like a separate pod.)
            import asyncio as _asyncio
            import concurrent.futures

            async def newer_sync():
                other = await AssessmentStore.create(store.table[: -len("gene_assessments")])
                try:
                    return await sync_once(_client(new), other, directory=EXPORT_DIR)
                finally:
                    await other.close()

            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                newer_sync_done.append(pool.submit(_asyncio.run, newer_sync()).result())
            return super().download(file_path)

    # Refused under the lock, recorded, and NOT an error (exit 0).
    summary = await sync_once(SimpleNamespace(files=SlowFiles(old)), store, directory=EXPORT_DIR)
    assert summary["status"] == "superseded"
    assert summary["load"]["export_id"] == "oncotagger_outputs_20261101"
    assert newer_sync_done[0]["status"] == "loaded"
    assert await store.live_export_ids("oncotagger") == ["oncotagger_outputs_20261201"]
    stale = await store.get_import("oncotagger_outputs_20261101")
    assert stale.status == "superseded"
    assert set(await store.done_export_ids()) == {"oncotagger_outputs_20261201"}


# --- round 2: consecutive runs never re-download a stale export -----------------


class _Directory:
    """A Databricks volume whose contents change between runs."""

    def __init__(self, tmp_path: Path):
        self._tmp = tmp_path
        self._cache: dict[str, bytes] = {}
        self.client = _client({})

    def holds(self, *dates: str, fail_download: bool = False) -> None:
        for date in dates:
            if date not in self._cache:
                self._cache[date] = _tarball_bytes(self._tmp, date)
        files = {f"oncotagger_outputs_{d}.tar.gz": self._cache[d] for d in dates}
        downloads = self.client.files.downloads
        self.client.files = FakeFiles(files, fail_download=fail_download)
        self.client.files.downloads = downloads  # one download log across runs

    def downloaded(self) -> list[str]:
        return [p.rsplit("_", 1)[1].split(".")[0] for p in self.client.files.downloads]


async def _run_layouts(target, tmp_path):
    """Layouts (i)-(iv) over consecutive runs against ``target`` (fake or MySQL)."""
    volume = _Directory(tmp_path)

    async def sync():
        return await sync_once(volume.client, target, directory=EXPORT_DIR)

    async def status(date):
        statuses = {r.export_id: r.status for r in await target.list_imports()}
        return statuses.get(f"oncotagger_outputs_{date}")

    # Run 1: Dec is the newest and nothing is live -> Dec loads.
    volume.holds("20261101", "20261201")
    assert (await sync())["status"] == "loaded"
    assert volume.downloaded() == ["20261201"]

    # (i) Dec done, Nov never loaded -> Nov superseded with no download, exit 0.
    summary = await sync()
    assert summary["status"] == "up_to_date"
    assert summary["superseded_without_download"] == ["oncotagger_outputs_20261101"]
    assert await status("20261101") == STATUS_SUPERSEDED
    assert volume.downloaded() == ["20261201"]
    # ... and on every later run Nov is no longer even a candidate.
    again = await sync()
    assert again["status"] == "up_to_date" and again["superseded_without_download"] == []
    assert volume.downloaded() == ["20261201"]

    # (ii) Dec gone from the directory but still live; Oct never loaded -> same.
    volume.holds("20261001")
    summary = await sync()
    assert summary["status"] == "up_to_date"
    assert summary["superseded_without_download"] == ["oncotagger_outputs_20261001"]
    assert await status("20261001") == STATUS_SUPERSEDED
    assert volume.downloaded() == ["20261201"]

    # (iii) Jan is new, Dec live -> Jan loads (only Jan is downloaded).
    volume.holds("20261101", "20261201", "20270101")
    summary = await sync()
    assert summary["status"] == "loaded" and summary["load"]["export_id"].endswith("20270101")
    assert volume.downloaded() == ["20261201", "20270101"]
    assert await target.live_export_ids("oncotagger") == ["oncotagger_outputs_20270101"]

    # (iv) Feb fails to download; it is still the newest -> retried and loaded.
    volume.holds("20270101", "20270201", fail_download=True)
    with pytest.raises(ConnectionError):
        await sync()
    assert await status("20270201") == STATUS_FAILED
    volume.holds("20270101", "20270201")
    summary = await sync()
    assert summary["status"] == "loaded" and summary["load"]["export_id"].endswith("20270201")
    assert volume.downloaded() == ["20261201", "20270101", "20270201", "20270201"]
    assert await status("20270201") == STATUS_DONE
    assert await target.live_export_ids("oncotagger") == ["oncotagger_outputs_20270201"]

    # Steady state: nothing newer than Feb -> no download, nothing to mark.
    volume.holds("20270101", "20270201")
    summary = await sync()
    assert summary["superseded_without_download"] == []  # Jan is 'done', not a candidate
    assert summary["status"] == "up_to_date" and len(volume.downloaded()) == 4


async def test_consecutive_runs_with_fake_store(tmp_path):
    await _run_layouts(FakeStore(), tmp_path)


async def test_consecutive_runs_against_mysql(store, tmp_path):  # noqa: F811
    await _run_layouts(store, tmp_path)


def test_main_exits_0_when_only_stale_exports_remain(monkeypatch, tmp_path, capsys):
    from src.pipeline import assessment_store

    fake = FakeStore(done={"oncotagger_outputs_20261201": "x" * 64})
    files = {"oncotagger_outputs_20261101.tar.gz": b"never downloaded"}
    client = _client(files)

    class FakeStoreFactory:
        @staticmethod
        async def create():
            return SimpleNamespace(
                **{
                    name: getattr(fake, name)
                    for name in (
                        "list_imports",
                        "live_export_ids",
                        "reconcile",
                        "load_export",
                        "record_failure",
                        "mark_superseded",
                    )
                },
                ensure_schema=_async_none,
                close=_async_none,
            )

    monkeypatch.setattr(settings, "oncotagger_sync_enabled", True)
    monkeypatch.setattr(settings, "oncotagger_export_dir", EXPORT_DIR)
    monkeypatch.setattr(databricks_files, "workspace_client", lambda: client)
    monkeypatch.setattr(assessment_store, "AssessmentStore", FakeStoreFactory)
    for _ in range(2):  # the second run must not even consider it again
        assert oncotagger_sync.main([]) == 0
    assert client.files.downloads == []
    assert fake.superseded == ["oncotagger_outputs_20261101"]
    assert fake.statuses["oncotagger_outputs_20261101"] == "superseded"


async def _async_none():
    return None


# --- round 3: a late download failure never reopens a superseded export ----------


def _run_elsewhere(coro_factory):
    """Run a coroutine on its own thread and event loop, like another pod."""
    import asyncio as _asyncio
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(_asyncio.run, coro_factory()).result()


async def test_late_download_failure_keeps_the_export_superseded(store, tmp_path):  # noqa: F811
    """A starts downloading Nov; B publishes Dec; C marks Nov superseded; then
    A's download fails. Nov must stay superseded and A must not exit non-zero."""
    nov = {"oncotagger_outputs_20261101.tar.gz": _tarball_bytes(tmp_path, "20261101")}
    dec = {"oncotagger_outputs_20261201.tar.gz": _tarball_bytes(tmp_path, "20261201")}
    prefix = store.table[: -len("gene_assessments")]
    others = []

    async def other_sync(files):
        other = await AssessmentStore.create(prefix)
        try:
            return await sync_once(_client(files), other, directory=EXPORT_DIR)
        finally:
            await other.close()

    class FailingLateFiles(FakeFiles):
        def download(self, file_path):
            others.append(_run_elsewhere(lambda: other_sync(dec)))  # B
            others.append(_run_elsewhere(lambda: other_sync({**nov, **dec})))  # C
            raise ConnectionError("synthetic late download failure")

    summary = await sync_once(
        SimpleNamespace(files=FailingLateFiles(nov)), store, directory=EXPORT_DIR
    )
    assert others[0]["status"] == "loaded"
    assert others[1]["superseded_without_download"] == ["oncotagger_outputs_20261101"]
    assert summary["status"] == "superseded"
    record = await store.get_import("oncotagger_outputs_20261101")
    assert record.status == STATUS_SUPERSEDED
    assert await store.live_export_ids("oncotagger") == ["oncotagger_outputs_20261201"]


async def test_download_failure_of_an_export_overtaken_meanwhile_is_superseded(tmp_path):
    """Without C: the newer export is live but Nov was never marked; the failed
    download records 'superseded', as the locked load path would."""
    fake = FakeStore()

    class FailingFiles(FakeFiles):
        def download(self, file_path):
            fake.live = "oncotagger_outputs_20261201"  # B published meanwhile
            raise ConnectionError("synthetic download failure")

    files = {"oncotagger_outputs_20261101.tar.gz": b"never read"}
    summary = await sync_once(
        SimpleNamespace(files=FailingFiles(files)), fake, directory=EXPORT_DIR
    )
    assert summary["status"] == "superseded"
    assert "synthetic download failure" in summary["load"]["detail"]
    assert fake.statuses["oncotagger_outputs_20261101"] == "superseded"
    assert fake.failures == []
