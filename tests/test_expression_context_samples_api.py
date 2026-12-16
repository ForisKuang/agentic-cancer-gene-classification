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
    def __init__(self, tmp_path, monkeypatch, *, max_upload_bytes=50 * 1024 * 1024, retention_days=0,
                 gene_maps=None, patch_auth=True, **service_kwargs):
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
                gene_maps=gene_maps or FixedGeneMaps(),
                max_upload_bytes=s.samples_max_upload_bytes,
                max_decompressed_bytes=s.samples_max_expanded_bytes,
                min_mapped_genes=s.samples_min_mapped_genes,
                retention_days=s.samples_retention_days,
                analysis_hook=hook,
                **service_kwargs,
            )
            return self.service

        assert register_expression_context(
            self.app, settings=settings, service_factory=factory, samples_factory=samples_factory
        )

        async def fake_require_auth(request):
            return self.user

        if patch_auth:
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
    form = {"sample_id": "P-0000000-T01-TG1", "cancer_type": "Breast cancer"}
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
        "P-0000000-T01-TG1", "Breast cancer", "BRCA",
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
                               clock=lambda: now, min_genes=1, min_mapped_genes=1)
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

    service = SampleRunService(store=Broken(), storage=SampleStorage(tmp_path), min_genes=1,
                               min_mapped_genes=1)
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
        URL, f"{URL}/cancer-types", f"{URL}/{{run_id}}",
        f"{URL}/{{run_id}}/analysis", f"{URL}/{{run_id}}/impact",
        f"{URL}/{{run_id}}/normalized.tsv.gz",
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
    # The expanded (gunzipped) cap defaults to the wire limit.
    assert defaults.samples_max_expanded_bytes == defaults.samples_max_upload_bytes
    assert ExpressionContextSettings(
        _env_file=None, samples_max_upload_bytes=4096
    ).samples_max_expanded_bytes == 4096
    assert defaults.samples_min_mapped_genes == 5000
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
    assert await store.list_created_before(first.created_at + timedelta(seconds=30)) == [
        (first.created_at, first.run_id)
    ]
    # Pending deletion: a marker beside the status, hidden from list, paged.
    assert await store.list_pending_deletion() == []
    marked_at = later + timedelta(minutes=5)
    assert await store.mark_deletion(second.run_id, marked_at)
    assert await store.mark_deletion(second.run_id, marked_at + timedelta(hours=1))  # keeps first
    pending = await store.get(second.run_id)
    assert pending.deletion_requested_at == marked_at and pending.status == "uploaded"
    assert [r.run_id for r in await store.list(None)] == [first.run_id]
    assert await store.list_pending_deletion() == [(second.created_at, second.run_id)]
    assert await store.list_pending_deletion(after=(second.created_at, second.run_id)) == []
    assert await store.list_created_before(second.created_at + timedelta(days=1)) == [
        (first.created_at, first.run_id)
    ]
    assert await store.mark_deletion("c" * 32, marked_at) is False
    assert await store.delete(first.run_id) is True
    assert await store.delete(first.run_id) is False
    assert await store.list(None) == []  # second is pending deletion
    assert await store.delete(second.run_id) is True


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


# ================================================= review round 1 fixes


def _shipped_pairs(n=N):
    from itertools import islice

    from src.expression_context.sample_runs.gene_map import ensembl_table

    return [(ensembl, names[0]) for ensembl, names in islice(sorted(ensembl_table().items()), n)]


class ShippedSymbolGeneMaps:
    """A bundle that knows the approved symbols of the first N shipped
    Ensembl ids; no ``ensembl=`` given, so GeneMapper.build loads the shipped
    HGNC table exactly as the production loaders do."""

    def __init__(self, pairs):
        self.pairs = pairs

    async def load(self, bundle_tag):
        return GeneMapper.build(f"bundle:{bundle_tag}", [(symbol, None) for _, symbol in self.pairs])


def test_ensembl_only_upload_default_mapping_and_downloaded_tpms(tmp_path, monkeypatch):
    pairs = _shipped_pairs()
    harness = Harness(tmp_path, monkeypatch, gene_maps=ShippedSymbolGeneMaps(pairs))
    tpms = {symbol: float(i % 97) + 0.5 for i, (_, symbol) in enumerate(pairs)}
    lines = ["gene_id\tTPM"] + [f"{ensembl}.{i % 3 + 1}\t{tpms[symbol]!r}"
                                for i, (ensembl, symbol) in enumerate(pairs)]
    data = ("\n".join(lines) + "\n").encode()
    with TestClient(harness.app) as client:
        response = upload(client, data=data)
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["gene_id_type"] == "ensembl" and body["n_genes"] == N and body["n_unmapped"] == 0
        assert body["report"]["n_mapped"] == N
        download = client.get(body["download_url"])
    assert download.status_code == 200
    rows = gzip.decompress(download.content).decode().splitlines()
    assert rows[0] == "hugo_symbol\ttpm" and len(rows) == N + 1
    got = {symbol: float(value) for symbol, value in (row.split("\t") for row in rows[1:])}
    assert got == pytest.approx(tpms)


def test_unmapped_upload_rejected_before_anything_is_stored(harness, client):
    lines = ["gene_id\tTPM"] + [f"ENSG9{i:010d}\t{TPM}" for i in range(N)]  # not real ids
    response = upload(client, data=("\n".join(lines) + "\n").encode())
    assert response.status_code == 422
    report = response.json()["detail"]["report"]
    assert report["n_mapped"] == 0 and "distinct HGNC symbols" in report["errors"][0]
    assert harness.store.runs == {} and not any(harness.dir.iterdir())


@pytest.mark.parametrize("rows", [
    ["GENE1\t1e308", "GENE1\t1e308"],  # duplicate sum overflows
    ["GENE1\t1e308", "GENE2\t1e308"],  # distinct rows, total overflows
])
def test_non_finite_aggregates_rejected_before_writing(tmp_path, monkeypatch, rows):
    harness = Harness(tmp_path, monkeypatch, min_genes=1)
    body = "gene\tTPM\n" + "\n".join([f"GENE{i}\t1" for i in range(3, N)] + rows) + "\n"
    with TestClient(harness.app) as client:
        response = upload(client, data=body.encode())
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["report"]["accepted"] is False
    assert harness.store.runs == {} and not any(harness.dir.iterdir())


def test_chunked_upload_without_length_is_capped(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch, max_upload_bytes=64 * 1024)

    def multipart(payload: bytes, boundary=b"XyZbound"):
        def gen():
            yield b"--" + boundary + b'\r\nContent-Disposition: form-data; name="sample_id"\r\n\r\nP-1\r\n'
            yield b"--" + boundary + b'\r\nContent-Disposition: form-data; name="cancer_type"\r\n\r\nBRCA\r\n'
            yield (b"--" + boundary + b'\r\nContent-Disposition: form-data; name="file"; '
                   b'filename="s.tsv"\r\nContent-Type: text/plain\r\n\r\n')
            for start in range(0, len(payload), 4096):
                yield payload[start:start + 4096]
            yield b"\r\n--" + boundary + b"--\r\n"
        return gen()

    headers = {**SAME_ORIGIN, "Content-Type": "multipart/form-data; boundary=XyZbound"}
    with TestClient(harness.app) as client:
        big = b"gene\tTPM\n" + b"GENE1\t1\n" * 40_000  # ~320 KB, streamed, no Content-Length
        response = client.post(URL, content=multipart(big), headers=headers)
        assert response.status_code == 413
        small = sample_bytes(n=N)[:30_000]  # under the cap: parsed (then rejected for content)
        response = client.post(URL, content=multipart(small), headers=headers)
        assert response.status_code == 422
    assert harness.store.runs == {}


def test_gzip_within_wire_limit_but_over_expanded_cap_is_rejected(tmp_path, monkeypatch):
    raw = sample_bytes()
    packed = gzip.compress(raw)
    limit = len(packed) * 2
    assert len(packed) < limit < len(raw)
    harness = Harness(tmp_path, monkeypatch, max_upload_bytes=limit)  # expanded cap = limit
    with TestClient(harness.app) as client:
        response = upload(client, data=packed, name="s.tsv.gz")
    assert response.status_code == 422
    assert "decompressed file is larger" in response.json()["detail"]["message"]
    assert harness.store.runs == {}


# ----------------------------------------------------- delete / retention


def _break_storage(monkeypatch, service, exc=PermissionError(13, "Permission denied")):
    calls = []

    def broken(run_id):
        calls.append(run_id)
        raise exc

    monkeypatch.setattr(service.storage, "delete", broken)
    return calls


def test_delete_with_filesystem_failure_keeps_retryable_record(harness, client, monkeypatch, caplog):
    run_id = upload(client).json()["run_id"]
    original_delete = harness.service.storage.delete
    calls = _break_storage(monkeypatch, harness.service)
    with caplog.at_level("ERROR"):
        response = client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN)
    assert response.status_code == 503 and calls == [run_id]
    stored = harness.store.runs[run_id]
    assert stored.pending_deletion and stored.status == "uploaded"  # status untouched
    assert (harness.dir / run_id / "normalized.tsv.gz").exists()
    assert run_id in caplog.text and "PermissionError" in caplog.text
    assert "P-0000000-T01-TG1" not in caplog.text  # never the sample id
    assert client.get(f"{URL}/{run_id}").status_code == 404  # hidden while pending
    assert client.get(URL).json()["runs"] == []
    assert client.get(f"{URL}/{run_id}/normalized.tsv.gz").status_code == 404

    monkeypatch.setattr(harness.service.storage, "delete", original_delete)
    assert client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN).status_code == 204
    assert run_id not in harness.store.runs and not (harness.dir / run_id).exists()


def test_delete_with_files_already_gone_succeeds(harness, client):
    import shutil

    run_id = upload(client).json()["run_id"]
    shutil.rmtree(harness.dir / run_id)
    assert client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN).status_code == 204
    assert run_id not in harness.store.runs


async def test_purge_with_filesystem_failure_retries_next_pass(tmp_path, monkeypatch, caplog):
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    store = InMemorySampleRunStore()
    service = SampleRunService(store=store, storage=SampleStorage(tmp_path), retention_days=30,
                               clock=lambda: now, min_genes=1, min_mapped_genes=1)
    old = await service.upload(owner="a@x.org", data=sample_bytes(n=5), filename="a.tsv",
                               sample_id="SECRET-SAMPLE", cancer_type="BRCA")
    store.runs[old.run_id].created_at = now - timedelta(days=31)
    original_delete = service.storage.delete
    calls = _break_storage(monkeypatch, service, OSError(16, "Device or resource busy"))
    with caplog.at_level("ERROR"):
        assert await service.purge_expired() == 0
    assert calls == [old.run_id]  # tried once per pass, not looped on
    assert store.runs[old.run_id].pending_deletion
    assert (tmp_path / old.run_id).exists()
    assert "SECRET-SAMPLE" not in caplog.text and "could not be removed" in caplog.text

    monkeypatch.setattr(service.storage, "delete", original_delete)
    # Retried even with retention switched off: pending deletions always are.
    service.retention_days = 0
    assert await service.purge_expired() == 1
    assert store.runs == {} and not (tmp_path / old.run_id).exists()


async def test_purge_loop_runs_without_retention_to_retry_deletes(tmp_path):
    service = SampleRunService(store=InMemorySampleRunStore(), storage=SampleStorage(tmp_path),
                               retention_days=0, purge_interval_seconds=3600)
    service.start()
    try:
        assert service._purge_task is not None
    finally:
        await service.aclose()


# ------------------------------------------------------------------ auth


def test_auth_disabled_refuses_real_dependency(tmp_path, monkeypatch):
    """No patched require_auth: ACGC's real one hands out a synthetic admin
    when auth is off, and the sample routes must refuse it."""
    monkeypatch.setattr(acgc_settings, "auth_enabled", False)
    harness = Harness(tmp_path, monkeypatch, patch_auth=False)
    run_id = "0" * 32
    with TestClient(harness.app) as client:
        assert upload(client).status_code == 403
        assert client.get(URL).status_code == 403
        assert client.get(f"{URL}/cancer-types").status_code == 403
        assert client.get(f"{URL}/{run_id}").status_code == 403
        assert client.get(f"{URL}/{run_id}/normalized.tsv.gz").status_code == 403
        assert client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN).status_code == 403
        assert "AUTH_ENABLED" in client.get(URL).json()["detail"]
    assert harness.store.runs == {}


def test_auth_enabled_real_dependency_rejects_anonymous(tmp_path, monkeypatch):
    monkeypatch.setattr(acgc_settings, "auth_enabled", True)
    harness = Harness(tmp_path, monkeypatch, patch_auth=False)
    with TestClient(harness.app) as client:
        assert client.get(URL).status_code == 401
        assert upload(client).status_code == 401


# ------------------------------------------------------ smaller fixes


def test_boundary_like_content_inside_file_part_is_kept():
    from src.expression_context.sample_runs.multipart import parse_multipart

    boundary = "XyZbound"
    content = (b"gene\tTPM\r\n--XyZboundNOT-A-DELIMITER\t1\r\n--XyZbound-x\t2\r\n"
               b"--XyZbound \tpadded-but-no-crlf\r\nEND\t3")
    body = (b"--XyZbound\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.tsv\"\r\n\r\n"
            + content + b"\r\n--XyZbound  \r\n"
            b"Content-Disposition: form-data; name=\"sample_id\"\r\n\r\nP-1\r\n--XyZbound--\r\n")
    parts = parse_multipart(body, f"multipart/form-data; boundary={boundary}")
    assert parts["file"].content == content
    assert parts["sample_id"].text() == "P-1"


def test_download_filename_uses_run_id_and_responses_are_no_store(harness, client):
    created = upload(client)
    assert created.headers["cache-control"] == "no-store"
    run_id = created.json()["run_id"]
    assert client.get(URL).headers["cache-control"] == "no-store"
    assert client.get(f"{URL}/{run_id}").headers["cache-control"] == "no-store"
    download = client.get(f"{URL}/{run_id}/normalized.tsv.gz")
    disposition = download.headers["content-disposition"]
    assert disposition == f'attachment; filename="sample-run-{run_id}.normalized.tsv.gz"'
    assert "P-0000000" not in disposition


# ================================================= review round 2 fixes


def test_false_closing_delimiter_inside_final_part_is_preserved(harness, client):
    """``\\r\\n--<boundary>--suffix`` inside the file is content, not the end
    of the body: the stored original and its SHA-256 cover every byte."""
    import hashlib

    from src.expression_context.sample_runs.multipart import parse_multipart

    # The fake close delimiter starts a row whose identifier is invalid (it is
    # skipped with a warning), so the file itself is acceptable.
    content = sample_bytes() + b"\r\n--XyZbound--x\t5\nGENE1\t1\n"
    body = (b'--XyZbound\r\nContent-Disposition: form-data; name="sample_id"\r\n\r\nP-1\r\n'
            b'--XyZbound\r\nContent-Disposition: form-data; name="cancer_type"\r\n\r\nBRCA\r\n'
            b'--XyZbound\r\nContent-Disposition: form-data; name="file"; filename="s.tsv"\r\n\r\n'
            + content + b"\r\n--XyZbound-- \r\nepilogue ignored")
    content_type = "multipart/form-data; boundary=XyZbound"
    assert parse_multipart(body, content_type)["file"].content == content
    # Close delimiter at the very end of the body (padding, no CRLF): fine too.
    at_end = body[: body.rindex(b" \r\nepilogue")] + b"  "
    assert parse_multipart(at_end, content_type)["file"].content == content
    # '--boundary--' followed by other text never closes, even as the last line.
    tricky = content + b"\r\n--XyZbound--\ttail"
    assert parse_multipart(body.replace(content, tricky), content_type)["file"].content == tricky

    response = client.post(URL, content=body, headers={**SAME_ORIGIN, "Content-Type": content_type})
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["report"]["n_rows"] == N + 2  # the rows after the fake delimiter were read
    assert {"invalid_gene_ids", "duplicate_genes"} <= {w["code"] for w in created["warnings"]}
    run = harness.store.runs[created["run_id"]]
    assert (harness.dir / run.original_path).read_bytes() == content
    assert run.sha256 == hashlib.sha256(content).hexdigest() and run.size_bytes == len(content)


def test_overlong_value_label_rejected_before_files(harness, client):
    label = "TPM_" + "x" * 300
    data = ("gene\t" + label + "\n" + "\n".join(f"GENE{i}\t{TPM}" for i in range(N)) + "\n").encode()
    response = upload(client, data=data)
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert "longer than 255" in response.json()["detail"]["message"]
    assert harness.store.runs == {} and not any(harness.dir.iterdir())


async def test_service_rejects_values_the_table_cannot_hold(tmp_path, monkeypatch):
    from src.expression_context.sample_runs import service as service_module
    from src.expression_context.sample_runs.service import InvalidUpload

    real = service_module.parse_expression_file

    def long_label(*args, **kwargs):
        parsed = real(*args, **kwargs)
        parsed.report.value_column = "v" * 256
        return parsed

    monkeypatch.setattr(service_module, "parse_expression_file", long_label)
    service = SampleRunService(store=InMemorySampleRunStore(), storage=SampleStorage(tmp_path),
                               min_genes=1, min_mapped_genes=1)
    with pytest.raises(InvalidUpload, match="value_column is longer than 255"):
        await service.upload(owner="a@x.org", data=sample_bytes(n=5), filename="a.tsv",
                             sample_id="S", cancer_type="BRCA")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["validation", "multipart", "too_large"])
def test_upload_errors_are_no_store(client, kind):
    if kind == "validation":
        response = upload(client, data=sample_bytes(n=10))
    elif kind == "multipart":
        response = client.post(URL, json={"x": 1}, headers=SAME_ORIGIN)
    else:
        response = upload(client, data=b"x" * (51 * 1024 * 1024))
    assert response.status_code in (413, 422)
    assert response.headers["cache-control"] == "no-store"


def test_download_of_vanished_file_is_404(harness, client):
    run_id = upload(client).json()["run_id"]
    (harness.dir / run_id / "normalized.tsv.gz").unlink()
    assert client.get(f"{URL}/{run_id}/normalized.tsv.gz").status_code == 404
    run_id = upload(client).json()["run_id"]
    download = client.get(f"{URL}/{run_id}/normalized.tsv.gz")
    path = harness.dir / run_id / "normalized.tsv.gz"
    assert download.content == path.read_bytes()
    assert download.headers["content-length"] == str(path.stat().st_size)


def test_pending_deletion_is_not_a_status():
    from fastapi.openapi.utils import get_openapi

    from src.expression_context.sample_runs.models import SAMPLE_RUN_STATUSES
    from src.expression_context.sample_runs.router import router

    assert SAMPLE_RUN_STATUSES == ("uploaded", "analyzing", "done", "failed")
    schema = get_openapi(title="t", version="0", routes=router.routes)
    enums = [
        prop["enum"] for model in schema["components"]["schemas"].values()
        for name, prop in model.get("properties", {}).items() if name == "status" and "enum" in prop
    ]
    assert enums and all(enum == list(SAMPLE_RUN_STATUSES) for enum in enums)


# ------------------------------------------ concurrent removal / pagination


def _service(tmp_path, store=None, **kw):
    return SampleRunService(store=store or InMemorySampleRunStore(), storage=SampleStorage(tmp_path),
                            min_genes=1, min_mapped_genes=1, **kw)


async def _stored_run(service, sample_id="S"):
    return await service.upload(owner="a@x.org", data=sample_bytes(n=5), filename="a.tsv",
                                sample_id=sample_id, cancer_type="BRCA")


def _fail_after_removing_one_entry(storage):
    """A remover that deletes one entry of the run directory, then fails."""
    real = storage.delete
    calls = []

    def flaky(run_id):
        calls.append(run_id)
        if len(calls) == 1:
            (storage.root / run_id / "normalized.tsv.gz").unlink()
            raise OSError(5, "I/O error")
        real(run_id)

    return flaky, calls


async def test_concurrent_delete_and_purge_one_remover_fails_midway(tmp_path, monkeypatch):
    import asyncio

    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    service = _service(tmp_path, retention_days=1, clock=lambda: now)
    run = await _stored_run(service)
    service.store.runs[run.run_id].created_at = now - timedelta(days=2)
    flaky, calls = _fail_after_removing_one_entry(service.storage)
    monkeypatch.setattr(service.storage, "delete", flaky)

    results = await asyncio.gather(service.delete(run.run_id), service.purge_expired(),
                                   return_exceptions=True)
    # Serialized per run: the first remover failed after removing an entry,
    # the second one finished the job; the row went only after the files.
    assert len(calls) == 2
    assert run.run_id not in service.store.runs and not (tmp_path / run.run_id).exists()
    assert any(isinstance(r, Exception) for r in results) or results[1] == 1


async def test_cross_process_removers_never_drop_row_before_files(tmp_path, monkeypatch):
    """Two services sharing store and disk, with separate in-process locks."""
    import asyncio
    import threading

    store = InMemorySampleRunStore()
    first, second = _service(tmp_path, store=store), _service(tmp_path, store=store)
    run = await _stored_run(first)
    flaky, _ = _fail_after_removing_one_entry(first.storage)
    # The healthy remover can otherwise win the directory lock and finish
    # before the injected failure runs. Exercise the partial removal first.
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def fail_under_lock(run_id):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        flaky(run_id)

    monkeypatch.setattr(first.storage, "delete", fail_under_lock)
    first_task = asyncio.create_task(first.delete(run.run_id))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        second_task = asyncio.create_task(second.delete(run.run_id))
        await asyncio.sleep(0)  # let the second service start its delete
    finally:
        release.set()
    results = await asyncio.gather(first_task, second_task, return_exceptions=True)
    from src.expression_context.sample_runs.service import SampleDeleteFailed

    assert isinstance(results[0], SampleDeleteFailed)
    assert (run.run_id in store.runs) == (tmp_path / run.run_id).exists()
    assert run.run_id not in store.runs  # the healthy remover finished


async def test_row_kept_until_directory_confirmed_absent(tmp_path, monkeypatch):
    from src.expression_context.sample_runs.service import SampleDeleteFailed

    service = _service(tmp_path)
    run = await _stored_run(service)
    monkeypatch.setattr(service.storage, "delete", lambda run_id: None)  # claims success
    with pytest.raises(SampleDeleteFailed):
        await service.delete(run.run_id)
    assert service.store.runs[run.run_id].pending_deletion
    assert (tmp_path / run.run_id).exists()


def test_storage_delete_tolerates_entries_vanishing_midway(tmp_path, monkeypatch):
    """Another remover deleting an entry first (FileNotFoundError deep in
    rmtree) is not a failure; the directory ends up gone."""
    import os as os_module

    storage = SampleStorage(tmp_path)
    run_id = "d" * 32
    storage.save(run_id, b"original", ".tsv", b"hugo_symbol\ttpm\n")
    real_unlink = os_module.unlink
    raised = []

    def racing_unlink(path, *args, **kwargs):
        real_unlink(path, *args, **kwargs)
        if not raised:
            raised.append(path)
            raise FileNotFoundError(2, "No such file or directory", str(path))

    monkeypatch.setattr(os_module, "unlink", racing_unlink)
    storage.delete(run_id)
    assert raised and not (tmp_path / run_id).exists()
    storage.delete(run_id)  # already gone: success


async def test_purge_pages_through_every_pending_deletion(tmp_path, monkeypatch):
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    service = _service(tmp_path, clock=lambda: now, purge_page_size=2)
    runs = []
    for i in range(7):
        run = await _stored_run(service, sample_id=f"S{i}")
        service.store.runs[run.run_id].created_at = now - timedelta(minutes=10 - i)
        service.store.runs[run.run_id].deletion_requested_at = now
        runs.append(run.run_id)
    stuck = set(runs[:3])  # the oldest three keep failing
    real = service.storage.delete
    attempts = []

    def delete(run_id):
        attempts.append(run_id)
        if run_id in stuck:
            raise PermissionError(13, "Permission denied")
        real(run_id)

    monkeypatch.setattr(service.storage, "delete", delete)
    assert await service.purge_expired() == 4
    assert sorted(attempts) == sorted(runs)  # every pending run tried once this pass
    assert set(service.store.runs) == stuck
    attempts.clear()
    stuck.clear()
    assert await service.purge_expired() == 3
    assert len(attempts) == 3 and service.store.runs == {}


async def test_retention_sweep_pages_past_failures(tmp_path, monkeypatch):
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    service = _service(tmp_path, clock=lambda: now, retention_days=1, purge_page_size=2)
    runs = []
    for i in range(5):
        run = await _stored_run(service, sample_id=f"S{i}")
        service.store.runs[run.run_id].created_at = now - timedelta(days=5, minutes=-i)
        runs.append(run.run_id)
    real = service.storage.delete

    def delete(run_id):
        if run_id == runs[0]:
            raise PermissionError(13, "Permission denied")
        real(run_id)

    monkeypatch.setattr(service.storage, "delete", delete)
    assert await service.purge_expired() == 4
    assert list(service.store.runs) == [runs[0]] and service.store.runs[runs[0]].pending_deletion


# ================================================= review round 3: schema upgrade


class _FakeCursor:
    """Records SQL; SHOW checks answer from ``present``; DDL may fail."""

    def __init__(self, present, fail=None):
        self.present, self.fail, self.sql, self._last = present, fail or {}, [], None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, *args):
        self.sql.append(sql)
        for needle, exc in self.fail.items():
            if needle in sql and sql.startswith("ALTER"):
                raise exc
        self._last = sql

    async def fetchone(self):
        return ("x",) if any(name in self._last for name in self.present) else None


class _FakePool:
    def __init__(self, cursor):
        self._cursor = cursor

    def acquire(self):
        pool = self

        class _Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def cursor(self):
                return pool._cursor

        return _Conn()


async def test_schema_upgrade_adds_missing_column_indexes_and_backfills():
    from src.expression_context.sample_runs.store import MySQLSampleRunStore

    cursor = _FakeCursor(present=set())  # a table from before the marker
    await MySQLSampleRunStore(_FakePool(cursor)).ensure_schema()
    alters = [sql for sql in cursor.sql if sql.startswith("ALTER")]
    assert len(alters) == 6 and "ADD COLUMN deletion_requested_at" in alters[0]
    backfill = cursor.sql[-1]
    assert backfill.startswith("UPDATE") and "WHERE status = 'deleting'" in backfill
    assert "COALESCE(deletion_requested_at, updated_at)" in backfill and "status = 'uploaded'" in backfill


async def test_schema_upgrade_is_idempotent_and_tolerates_concurrent_upgrade():
    from src.expression_context.sample_runs.store import MySQLSampleRunStore

    names = {"deletion_requested_at", "idx_expression_context_sample_runs_created",
             "idx_expression_context_sample_runs_deletion",
             "analysis_attempt", "analysis_lease_at", "analysis_result"}
    cursor = _FakeCursor(present=names)  # already current
    await MySQLSampleRunStore(_FakePool(cursor)).ensure_schema()
    assert not any(sql.startswith("ALTER") for sql in cursor.sql)
    assert cursor.sql[-1].startswith("UPDATE")  # backfill is a no-op then

    class Duplicate(Exception):
        pass

    cursor = _FakeCursor(present=set(), fail={"ADD COLUMN": Duplicate(1060, "Duplicate column"),
                                              "ADD INDEX": Duplicate(1061, "Duplicate key name")})
    await MySQLSampleRunStore(_FakePool(cursor)).ensure_schema()  # raced: swallowed
    cursor = _FakeCursor(present=set(), fail={"ADD COLUMN": Duplicate(1142, "denied")})
    with pytest.raises(Duplicate):
        await MySQLSampleRunStore(_FakePool(cursor)).ensure_schema()


async def test_mysql_legacy_table_upgraded(mysql_sample_store):
    """Real MySQL (skips without one): a table from before the marker, with a
    'deleting' row, is upgraded and the row becomes a hidden pending deletion."""
    from src.expression_context.sample_runs.store import CREATE_SAMPLE_RUNS_SQL

    store = mysql_sample_store
    legacy = (CREATE_SAMPLE_RUNS_SQL
              .replace("    deletion_requested_at DATETIME(6) NULL,\n", "")
              .replace("    analysis_attempt CHAR(32) NULL,\n", "")
              .replace("    analysis_lease_at DATETIME(6) NULL,\n", "")
              .replace("    analysis_result CHAR(32) NULL,\n", "")
              .replace(",\n    INDEX idx_expression_context_sample_runs_created (created_at, id)", "")
              .replace(",\n    INDEX idx_expression_context_sample_runs_deletion "
                       "(deletion_requested_at, created_at, id)", ""))
    assert "deletion_requested_at" not in legacy and "analysis_" not in legacy
    record = _record()
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(f"DROP TABLE {SAMPLE_RUNS_TABLE}")
            await cursor.execute(legacy)
    await store.ensure_schema()
    await store.insert(record)
    async with store._pool.acquire() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(f"UPDATE {SAMPLE_RUNS_TABLE} SET status = 'deleting', "
                                 "deletion_requested_at = NULL")
    await store.ensure_schema()
    await store.ensure_schema()
    upgraded = await store.get(record.run_id)
    assert upgraded.pending_deletion and upgraded.status == "uploaded"
    assert await store.list(None) == []


def test_column_override_form_fields(harness, client):
    ambiguous = ("id\tcounts\tabundance\n"
                 + "".join(f"GENE{i}\t{i + 1}\t{TPM}\n" for i in range(N))).encode()
    response = upload(client, data=ambiguous)
    assert response.status_code == 422 and "Ambiguous value column" in response.json()["detail"]["message"]
    response = upload(client, data=ambiguous, value_column="abundance", gene_column="1")
    assert response.status_code == 201, response.text
    report = response.json()["report"]
    assert (report["gene_column"], report["value_column"], report["columns_from"]) == (
        "id", "abundance", "override")
    run = harness.store.runs[response.json()["run_id"]]
    assert run.value_column == "abundance"
    response = upload(client, data=ambiguous, value_column="nope")
    assert response.status_code == 422 and response.headers["cache-control"] == "no-store"
    assert "no header column has that name" in response.json()["detail"]["message"]
    response = upload(client, data=ambiguous, value_column="x" * 256)
    assert response.status_code == 422 and "value_column is longer than 255" in response.text
    assert len(harness.store.runs) == 1


@pytest.mark.parametrize("header,spec,message", [
    ("gene,TPM,counts", "3", "conflicts with the TPM-labelled column"),
    ("gene,TPM,counts", "counts", "conflicts with the TPM-labelled column"),
    ("gene,TPM,sample.TPM", "2", "several TPM columns"),
])
def test_value_override_respects_tpm_labels(harness, client, header, spec, message):
    data = (header + "\n" + "".join(f"GENE{i},{TPM},7\n" for i in range(N))).encode()
    response = upload(client, data=data, name="sample.csv", value_column=spec)
    assert response.status_code == 422
    report = response.json()["detail"]["report"]
    assert report["accepted"] is False
    assert message in report["errors"][0]
    assert not harness.store.runs


@pytest.mark.parametrize("first,field,spec", [
    ("?,oops", "value_column", "oops"),
    ("GENE0,oops", "value_column", "oops"),
    ("GENE0,oops", "gene_column", "GENE0"),
])
def test_named_override_cannot_make_first_row_a_header(client, first, field, spec):
    data = (first + "\n" + "".join(f"GENE{i},{TPM}\n" for i in range(N))).encode()
    response = upload(client, data=data, name="sample.csv", **{field: spec})
    assert response.status_code == 422
    report = response.json()["detail"]["report"]
    assert report["accepted"] is False
    assert report["has_header"] is False
    assert "first row is not a header" in report["errors"][0]


@pytest.mark.parametrize("field", ["gene_column", "value_column"])
@pytest.mark.parametrize("spec,message", [
    ("²", "unsigned ASCII column number"),
    ("٣", "unsigned ASCII column number"),
    ("-1", "unsigned ASCII column number"),
    ("0", "out of range"),
    ("9", "out of range"),
    ("9" * 255, "out of range"),
    ("9" * 256, "longer than 255 characters"),
    ("unknown", "no header column has that name"),
    ("?!", "no header column has that name"),
])
def test_malformed_column_override_returns_validation_report(client, field, spec, message):
    response = upload(client, **{field: spec})
    assert response.status_code == 422
    report = response.json()["detail"]["report"]
    assert report["accepted"] is False
    assert message in report["errors"][0]
