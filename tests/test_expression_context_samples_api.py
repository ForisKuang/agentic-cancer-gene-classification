"""Sample uploads API (expression-context sample_runs) with the module and
samples enabled: curator/admin-only upload, owner/admin read/delete/download,
size limit, same-origin check, storage layout, retention purge, the store
(in-memory always, real MySQL when reachable) and the flag wiring.

The real ``require_curator`` runs: ``src.auth.require_auth`` is patched to
return the test user and auth is switched on so roles count.
"""

from __future__ import annotations

import gzip
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import auth
from src.auth import AuthenticatedUser
from src.config import settings as acgc_settings
from src.expression_context import register_expression_context
from src.expression_context.sample_runs.gene_map import GeneMapper, InMemoryGeneMapSource
from src.expression_context.sample_runs.models import SampleRunRecord
from src.expression_context.sample_runs.service import SampleRunService
from src.expression_context.sample_runs.storage import SampleStorage
from src.expression_context.sample_runs.store import (
    SAMPLE_RUNS_TABLE,
    InMemorySampleRunStore,
    MySQLSampleRunStore,
)
from src.expression_context.store import MySQLExpressionContextStore
from tests.expression_context_helpers import (
    FakeLiteratureGate,
    make_service,
    make_settings,
    seeded_bundles,
)

pytestmark = [
    pytest.mark.no_real_redis,
    pytest.mark.httpx_mock(assert_all_responses_were_requested=False),
]

URL = "/v1/expression-context/samples"
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}
N = 10_000
TPM = 100.0

CURATOR = AuthenticatedUser(email="cura@example.org", name="Cura", domain="example.org", role="curator")
OTHER = AuthenticatedUser(email="other@example.org", name="Other", domain="example.org", role="curator")
ADMIN = AuthenticatedUser(email="admin@example.org", name="Admin", domain="example.org", role="admin")
VIEWER = AuthenticatedUser(email="view@example.org", name="View", domain="example.org", role="viewer")


def sample_bytes(n=N, value=TPM) -> bytes:
    lines = ["gene\tTPM"] + [f"GENE{i}\t{value}" for i in range(n)]
    return ("\n".join(lines) + "\n").encode()


class FixedGeneMaps:
    async def load(self, bundle_tag):
        return GeneMapper.build(f"bundle:{bundle_tag}", [(f"GENE{i}", i + 1) for i in range(N)])


class Harness:
    def __init__(self, tmp_path, monkeypatch, *, max_upload_bytes=50 * 1024 * 1024, retention_days=0):
        self.user = CURATOR
        self.dir = tmp_path / "samples"
        self.store = InMemorySampleRunStore()
        self.hook_calls = []
        self.app = FastAPI()
        settings = make_settings(
            samples_enabled=True,
            samples_dir=str(self.dir),
            samples_max_upload_bytes=max_upload_bytes,
            samples_retention_days=retention_days,
        )

        async def factory(app, s):
            return make_service(gate=FakeLiteratureGate(), bundles=seeded_bundles())

        async def hook(run_id):
            self.hook_calls.append(run_id)

        async def samples_factory(app, s, service):
            self.service = SampleRunService(
                store=self.store,
                storage=SampleStorage(s.samples_dir),
                catalog=service.catalog,
                gene_maps=FixedGeneMaps(),
                max_upload_bytes=s.samples_max_upload_bytes,
                retention_days=s.samples_retention_days,
                analysis_hook=hook,
            )
            return self.service

        assert register_expression_context(
            self.app, settings=settings, service_factory=factory, samples_factory=samples_factory
        )

        async def fake_require_auth(request):
            return self.user

        monkeypatch.setattr(auth, "require_auth", fake_require_auth)
        monkeypatch.setattr(acgc_settings, "auth_enabled", True)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


@pytest.fixture
def client(harness):
    with TestClient(harness.app) as test_client:
        yield test_client


def upload(client, data=None, name="P-1.tsv", headers=SAME_ORIGIN, **fields):
    form = {"sample_id": "P-0095866-T05-TG1", "cancer_type": "Breast cancer"}
    form.update(fields)
    return client.post(
        URL, files={"file": (name, sample_bytes() if data is None else data)}, data=form,
        headers=headers,
    )


# ---------------------------------------------------------------- upload


def test_upload_stores_run_files_and_report(harness, client):
    response = upload(client, assay="WTS / RSEM", notes="first pass")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "uploaded"
    assert (body["sample_id"], body["cancer_type_raw"], body["cancer_type_resolved"]) == (
        "P-0095866-T05-TG1", "Breast cancer", "BRCA",
    )
    assert body["owner"] == "cura@example.org" and body["assay"] == "WTS / RSEM"
    assert body["gene_id_type"] == "symbol" and body["n_genes"] == N and body["n_unmapped"] == 0
    assert body["report"]["accepted"] and body["report"]["gene_mapping"].startswith("bundle:")
    run_id = body["run_id"]
    assert body["download_url"] == f"{URL}/{run_id}/normalized.tsv.gz"
    assert harness.hook_calls == [run_id]  # analysis hook called, run left 'uploaded'

    run_dir = harness.dir / run_id
    assert sorted(p.name for p in run_dir.iterdir()) == ["normalized.tsv.gz", "original.tsv"]
    assert (run_dir / "original.tsv").read_bytes() == sample_bytes()
    assert stat.S_IMODE(os.stat(run_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(run_dir / "original.tsv").st_mode) == 0o600
    record = harness.store.runs[run_id]
    import hashlib

    assert record.sha256 == hashlib.sha256(sample_bytes()).hexdigest()
    assert record.original_path == f"{run_id}/original.tsv"


def test_upload_gz_keeps_original_compressed(harness, client):
    data = gzip.compress(sample_bytes())
    response = upload(client, data=data, name="s.tsv.gz")
    assert response.status_code == 201, response.text
    run_dir = harness.dir / response.json()["run_id"]
    assert (run_dir / "original.tsv.gz").read_bytes() == data


def test_validation_failure_returns_report_and_stores_nothing(harness, client):
    response = upload(client, data=sample_bytes(n=50))
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["report"]["accepted"] is False and "Only 50 distinct genes" in detail["message"]
    assert harness.store.runs == {} and not any(harness.dir.iterdir())


@pytest.mark.parametrize(
    "fields, message",
    [({"sample_id": ""}, "sample_id"), ({"sample_id": "bad id!"}, "sample_id"),
     ({"cancer_type": "nonsense"}, "Unknown cancer type"), ({"cancer_type": "NSCLC"}, "several cohorts"),
     ({"notes": "x" * 2001}, "notes")],
)
def test_invalid_fields_422(client, fields, message):
    response = upload(client, **fields)
    assert response.status_code == 422 and message in response.json()["detail"]


def test_missing_file_and_bad_type(client):
    response = client.post(URL, data={"sample_id": "S1", "cancer_type": "BRCA"},
                           files={"other": ("x.tsv", b"a")}, headers=SAME_ORIGIN)
    assert response.status_code == 422 and "'file'" in response.json()["detail"]
    response = upload(client, name="s.xlsx")
    assert response.status_code == 422 and "Unsupported file type" in response.json()["detail"]["message"]
    response = client.post(URL, json={"sample_id": "S1"}, headers=SAME_ORIGIN)
    assert response.status_code == 422 and "multipart" in response.json()["detail"]


def test_size_limit_is_413(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch, max_upload_bytes=64 * 1024)
    with TestClient(harness.app) as client:
        too_big = b"gene\tTPM\n" + b"GENE1\t1\n" * 20_000  # ~160 KB
        response = upload(client, data=too_big)
        assert response.status_code == 413
        assert harness.store.runs == {}


def test_upload_requires_same_origin_for_sessions(harness, client):
    response = upload(client, headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403
    response = upload(client, headers={})
    assert response.status_code == 403
    harness.user = CURATOR.model_copy(update={"auth_method": "api_key"})
    assert upload(client, headers={}).status_code == 201


# ----------------------------------------------------------------- authz


def test_non_curator_is_403_everywhere(harness, client):
    created = upload(client).json()["run_id"]
    harness.user = VIEWER
    assert upload(client).status_code == 403
    assert client.get(URL).status_code == 403
    assert client.get(f"{URL}/{created}").status_code == 403
    assert client.get(f"{URL}/{created}/normalized.tsv.gz").status_code == 403
    assert client.delete(f"{URL}/{created}", headers=SAME_ORIGIN).status_code == 403
    assert client.get(f"{URL}/cancer-types").status_code == 403


def test_inactive_curator_is_403(harness, client):
    harness.user = CURATOR.model_copy(update={"status": "disabled"})
    assert upload(client).status_code == 403


def test_other_owner_is_denied_admin_allowed(harness, client):
    run_id = upload(client).json()["run_id"]
    harness.user = OTHER
    assert client.get(f"{URL}/{run_id}").status_code == 404
    assert client.get(f"{URL}/{run_id}/normalized.tsv.gz").status_code == 404
    assert client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN).status_code == 404
    assert client.get(URL).json()["runs"] == []
    assert run_id in harness.store.runs

    harness.user = ADMIN
    assert client.get(f"{URL}/{run_id}").status_code == 200
    assert client.get(URL).json()["runs"] == []  # admin: own runs by default
    assert [r["run_id"] for r in client.get(URL, params={"all": "true"}).json()["runs"]] == [run_id]
    assert client.get(f"{URL}/{run_id}/normalized.tsv.gz").status_code == 200
    assert client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN).status_code == 204
    assert run_id not in harness.store.runs


# ----------------------------------------------------- list / get / delete


def test_list_detail_download_delete(harness, client):
    first = upload(client).json()["run_id"]
    second = upload(client, sample_id="P-2", cancer_type="LUAD").json()["run_id"]
    harness.user = OTHER
    upload(client, sample_id="P-3")
    harness.user = CURATOR

    runs = client.get(URL).json()["runs"]
    assert [r["run_id"] for r in runs] == [second, first]
    assert runs[0]["cancer_type_name"] == "Lung adenocarcinoma"

    detail = client.get(f"{URL}/{first}").json()
    assert detail["report"]["n_genes"] == N and detail["value_column"] == "TPM"

    download = client.get(f"{URL}/{first}/normalized.tsv.gz")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/gzip"
    assert download.headers["cache-control"] == "no-store"
    assert "attachment" in download.headers["content-disposition"]
    lines = gzip.decompress(download.content).decode().splitlines()
    assert lines[0] == "hugo_symbol\ttpm" and len(lines) == N + 1

    assert client.delete(f"{URL}/{first}", headers=SAME_ORIGIN).status_code == 204
    assert not (harness.dir / first).exists()
    assert client.get(f"{URL}/{first}").status_code == 404
    assert client.delete(f"{URL}/{first}", headers=SAME_ORIGIN).status_code == 404
    assert client.get(f"{URL}/not-a-run-id").status_code == 404


def test_delete_requires_same_origin(client):
    run_id = upload(client).json()["run_id"]
    assert client.delete(f"{URL}/{run_id}", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_cancer_types_endpoint(client):
    options = client.get(f"{URL}/cancer-types").json()
    assert len(options) == 32 and {"code": "BRCA", "name": "Breast cancer"} in options


def test_original_file_is_never_served_statically(harness, client):
    run_id = upload(client).json()["run_id"]
    for path in (f"/expression-context/static/{run_id}/original.tsv",
                 "/expression-context/static/original.tsv", f"{URL}/{run_id}/original.tsv"):
        assert client.get(path).status_code in (404, 405)


# ------------------------------------------------------ mapping & purge


async def test_gene_mapper_from_in_memory_bundle_is_cached_per_tag(tmp_path):
    bundles = seeded_bundles()
    service = make_service(gate=FakeLiteratureGate(), bundles=bundles)
    loads = []
    source = InMemoryGeneMapSource(bundles)

    class Counting:
        async def load(self, tag):
            loads.append(tag)
            return await source.load(tag)

    samples = SampleRunService(store=InMemorySampleRunStore(), storage=SampleStorage(tmp_path),
                               catalog=service.catalog, gene_maps=Counting())
    mapper = await samples.gene_mapper()
    assert mapper.map("erbb2", "symbol") == "ERBB2" and mapper.map("HER2", "symbol") == "ERBB2"
    await samples.gene_mapper()
    assert len(loads) == 1
    no_catalog = SampleRunService(store=InMemorySampleRunStore(), storage=SampleStorage(tmp_path))
    assert (await no_catalog.gene_mapper()).available is False


async def test_purge_expired_removes_rows_and_files(tmp_path):
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    store = InMemorySampleRunStore()
    service = SampleRunService(store=store, storage=SampleStorage(tmp_path), retention_days=30,
                               clock=lambda: now, min_genes=1)
    old = await service.upload(owner="a@x.org", data=sample_bytes(n=5), filename="a.tsv",
                               sample_id="OLD", cancer_type="BRCA")
    store.runs[old.run_id].created_at = now - timedelta(days=31)
    fresh = await service.upload(owner="a@x.org", data=sample_bytes(n=5), filename="b.tsv",
                                 sample_id="NEW", cancer_type="BRCA")
    assert await service.purge_expired() == 1
    assert list(store.runs) == [fresh.run_id]
    assert not (tmp_path / old.run_id).exists() and (tmp_path / fresh.run_id).exists()

    keep = SampleRunService(store=store, storage=SampleStorage(tmp_path), retention_days=0)
    store.runs[fresh.run_id].created_at = now - timedelta(days=3650)
    assert await keep.purge_expired() == 0 and fresh.run_id in store.runs


async def test_failed_insert_removes_files(tmp_path):
    class Broken(InMemorySampleRunStore):
        async def insert(self, record):
            raise RuntimeError("db down")

    service = SampleRunService(store=Broken(), storage=SampleStorage(tmp_path), min_genes=1)
    with pytest.raises(RuntimeError):
        await service.upload(owner="a@x.org", data=sample_bytes(n=5), filename="a.tsv",
                             sample_id="S", cancer_type="BRCA")
    assert list(tmp_path.iterdir()) == []


def test_storage_rejects_escaping_paths(tmp_path):
    from src.expression_context.sample_runs.storage import StoragePathError

    storage = SampleStorage(tmp_path)
    with pytest.raises(StoragePathError):
        storage.resolve("../etc/passwd")
    with pytest.raises(StoragePathError):
        storage.delete("../x")


# ------------------------------------------------------------ flag wiring


def test_samples_routes_absent_unless_enabled(tmp_path):
    from fastapi.openapi.utils import get_openapi

    def paths(settings):
        app = FastAPI()
        register_expression_context(app, settings=settings)
        return [p for p in get_openapi(title="t", version="0", routes=app.routes)["paths"]
                if p.startswith(URL)]

    assert paths(make_settings()) == []
    assert sorted(paths(make_settings(samples_enabled=True, samples_dir=str(tmp_path)))) == [
        URL, f"{URL}/cancer-types", f"{URL}/{{run_id}}", f"{URL}/{{run_id}}/normalized.tsv.gz",
    ]


def test_samples_settings(monkeypatch, tmp_path):
    from src.expression_context.settings import ExpressionContextSettings

    for name in ("EXPRESSION_SAMPLES_DIR", "EXPRESSION_CONTEXT_SAMPLES_DIR",
                 "EXPRESSION_CONTEXT_SAMPLES_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    defaults = ExpressionContextSettings(_env_file=None)
    assert defaults.samples_enabled is False and defaults.samples_dir is None
    assert defaults.samples_max_upload_bytes == 50 * 1024 * 1024
    assert defaults.samples_retention_days == 0
    monkeypatch.setenv("EXPRESSION_SAMPLES_DIR", str(tmp_path))
    assert ExpressionContextSettings(_env_file=None).samples_dir == str(tmp_path)
    monkeypatch.delenv("EXPRESSION_SAMPLES_DIR")
    with pytest.raises(ValueError, match="EXPRESSION_SAMPLES_DIR"):
        ExpressionContextSettings(_env_file=None, enabled=True, samples_enabled=True)


# ----------------------------------------------------------------- store


def _record(run_id="a" * 32, owner="a@x.org", created=None):
    now = created or datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    return SampleRunRecord(
        run_id=run_id, owner=owner, sample_id="P-1", cancer_type_raw="breast", cancer_type_resolved="BRCA",
        gene_id_type="symbol", value_column="TPM", n_genes=12000, n_unmapped=3,
        warnings=[{"code": "duplicate_genes", "message": "m", "count": 2}],
        report={"accepted": True, "n_genes": 12000}, status="uploaded", original_filename="x.tsv",
        original_path=f"{run_id}/original.tsv", normalized_path=f"{run_id}/normalized.tsv.gz",
        sha256="0" * 64, normalized_sha256="1" * 64, size_bytes=123, created_at=now, updated_at=now,
        assay="WTS", notes="n",
    )


async def _round_trip(store):
    first = _record()
    second = _record("b" * 32, owner="b@x.org", created=first.created_at + timedelta(minutes=1))
    await store.insert(first)
    await store.insert(second)
    assert await store.get(first.run_id) == first
    assert await store.get("c" * 32) is None
    assert [r.run_id for r in await store.list("a@x.org")] == [first.run_id]
    assert [r.run_id for r in await store.list(None)] == [second.run_id, first.run_id]
    later = first.updated_at + timedelta(hours=1)
    assert await store.set_status(first.run_id, "analyzing", later)
    got = await store.get(first.run_id)
    assert (got.status, got.updated_at) == ("analyzing", later)
    assert await store.list_created_before(first.created_at + timedelta(seconds=30)) == [first.run_id]
    assert await store.delete(first.run_id) is True
    assert await store.delete(first.run_id) is False
    assert [r.run_id for r in await store.list(None)] == [second.run_id]


async def test_in_memory_store_round_trip():
    await _round_trip(InMemorySampleRunStore())


@pytest.fixture
async def mysql_sample_store():
    try:
        base = await MySQLExpressionContextStore.create(maxsize=2)
    except Exception as exc:
        pytest.skip(f"MySQL not reachable: {exc}")

    async def drop():
        async with base.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(f"DROP TABLE IF EXISTS {SAMPLE_RUNS_TABLE}")

    await drop()
    store = MySQLSampleRunStore(base.pool)
    await store.ensure_schema()
    await store.ensure_schema()  # idempotent
    yield store
    await drop()
    await base.close()


async def test_mysql_store_round_trip(mysql_sample_store):
    await _round_trip(mysql_sample_store)
