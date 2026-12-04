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
from src.pipeline.assessment_store import LoadResult
from src.pipeline.oncotagger_sync import RemoteExport, choose_export, sync_once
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
    def __init__(self, done: dict[str, str] | None = None):
        self.done = dict(done or {})
        self.loaded: list = []
        self.failures: list = []

    async def done_export_ids(self):
        return dict(self.done)

    async def load_export(self, info, records):
        if self.done.get(info.export_id) == info.sha256:
            return LoadResult(info.export_id, "already_loaded", 0)
        records = list(records)
        self.loaded.append((info, records))
        self.done[info.export_id] = info.sha256
        return LoadResult(info.export_id, "loaded", len(records))

    async def record_failure(self, export_id, file_name, error):
        self.failures.append((export_id, file_name, error))


def _tarball_bytes(tmp_path: Path, date: str) -> bytes:
    return build_tarball(tmp_path / date, date).read_bytes()


def _client(files: dict[str, bytes], **kwargs):
    return SimpleNamespace(files=FakeFiles(files, **kwargs))


def _exports(*dates: str) -> list[RemoteExport]:
    return [RemoteExport(f"oncotagger_outputs_{d}.tar.gz", f"/x/{d}", d) for d in dates]


def test_choose_export_picks_newest_unloaded():
    assert choose_export(_exports("20261001", "20261101", "20261201"), []).date == "20261201"
    loaded = ["oncotagger_outputs_20261101"]
    assert choose_export(_exports("20261001", "20261101", "20261201"), loaded).date == "20261201"


def test_choose_export_never_goes_back_to_an_older_export():
    loaded = ["oncotagger_outputs_20261201"]
    assert choose_export(_exports("20261001", "20261101", "20261201"), loaded) is None
    # Even if the newest loaded one has since been removed from the volume.
    assert choose_export(_exports("20261001", "20261101"), loaded) is None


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


def test_workspace_client_uses_oauth_m2m(monkeypatch):
    import databricks.sdk

    captured = {}
    monkeypatch.setattr(
        databricks.sdk, "WorkspaceClient", lambda **kw: captured.update(kw) or "client"
    )
    monkeypatch.setattr(settings, "databricks_host", "https://synthetic.cloud.databricks.com")
    monkeypatch.setattr(settings, "databricks_client_id", "synthetic-id")
    monkeypatch.setattr(settings, "databricks_client_secret", "synthetic-secret")
    assert databricks_files.workspace_client() == "client"
    assert captured == {
        "host": "https://synthetic.cloud.databricks.com",
        "client_id": "synthetic-id",
        "client_secret": "synthetic-secret",
        "auth_type": "oauth-m2m",
    }


def test_list_files_skips_directories():
    client = _client({"oncotagger_outputs_20261101.tar.gz": b"x"})
    files = databricks_files.list_files(client, EXPORT_DIR)
    assert [(f.name, f.size) for f in files] == [("oncotagger_outputs_20261101.tar.gz", 1)]
