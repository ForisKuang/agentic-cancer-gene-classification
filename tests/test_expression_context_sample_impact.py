"""Synthetic paired records only. External annotation is intercepted at HTTP transport."""

import gzip
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from src.config import settings
from src.expression_context.sample_impact import router, storage
from tests.test_expression_context_samples_api import (
    Harness,
    OTHER,
    ADMIN,
    CURATOR,
    VIEWER,
    SAME_ORIGIN,
    URL,
    upload,
)

pytestmark = pytest.mark.no_real_redis
DNA = "P-7777777-DNA"
FORM = dict(impact_sample_id=DNA, oncotree_code="BRCA", pairing="same_specimen_confirmed")
DOC = dict(schema_version=1, impact_sample_id=DNA)
MAF = f"""Hugo_Symbol\tTumor_Sample_Barcode\tHGVSp_Short\tVariant_Classification\tt_alt_count\tt_ref_count\tChromosome\tStart_Position
KRAS\tOTHER-ID\tp.G12C\tmissense\t2\t3\t12\t1
BRAF\t{DNA}\tp.V600E\tmissense\t1\t3\t7\t2"""
CNA = f"Hugo_Symbol\tOTHER-ID\t{DNA}\nERBB2\t0\t2\nMET\t2\t0\nEGFR\t2\tNA"
SV = f"""Sample_Id\tSite1_Hugo_Symbol\tSite2_Hugo_Symbol\tSV_Status\tEvent_Info
OTHER-ID\tA\tB\tSOMATIC\tprivate
{DNA}\tALK\tEML4\tSOMATIC\tFusion"""
FILES = dict(maf=("a.gz", gzip.compress(MAF.encode())), cna=("b", CNA), sv=("c", SV))


@pytest.fixture
def paired(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, retention_days=1)
    with TestClient(h.app) as c:
        run = upload(c, sample_id="P-7777777-RNA", name="rna.tsv").json()["run_id"]
        h.url = f"{URL}/{run}/impact"
        h.run = run
        h.path = h.dir / run / "impact.json"
        h.client = c
        yield h


def put(h, files=None, doc=DOC, headers=SAME_ORIGIN, **fields):
    return h.client.put(
        h.url,
        files=files or {"json": ("sample.json", json.dumps(doc, indent=2))},
        data=FORM | fields,
        headers=headers,
    )


def test_formats_and_privacy(paired):
    h = paired
    r = put(h, FILES)
    assert r.status_code == 200, r.text
    data = r.json()
    assert h.client.get(h.url).json() == data
    assert h.path.stat().st_mode & 0o777 == 0o600
    assert "OTHER-ID" not in h.path.read_text() and "private" not in r.text
    assert data["confirmed_by"] == CURATOR.email and data["confirmed_at"]
    assert data["amplification"] == dict(
        ERBB2="amplified", MET="not_amplified", EGFR="not_assessed"
    )
    assert data["mutations"]["findings"][0]["vaf"] == 0.25
    assert data["svs"]["findings"][0]["description"] == "Fusion"
    assert data["msi"]["status"] == "not_assessed"
    assert put(h, doc=data).json()["amplification"] == data["amplification"]
    assert h.client.delete(h.url, headers=SAME_ORIGIN).status_code == 204
    assert not h.path.exists() and h.client.get(h.url).status_code == 404


def test_negative_and_long(paired):
    data = put(
        paired,
        doc=DOC
        | dict(
            cnas=dict(status="assessed", covered_genes=["MET"]),
            tmb=dict(status="assessed", value=0),
        ),
    ).json()
    assert data["amplification"]["MET"] == "not_amplified"
    assert data["amplification"]["EGFR"] == "not_assessed"
    assert data["mutations"]["status"] == "not_assessed"
    assert data["tmb"]["value"] == 0
    long = f"Hugo_Symbol\tSample_Id\tValue\nMET\tOTHER-ID\t2\nMET\t{DNA}\t-2"
    assert put(paired, {"cna": ("x", long)}).json()["cnas"]["findings"][0]["change"] == "deletion"


@pytest.mark.parametrize(
    "key,content",
    [
        ("maf", MAF.replace(DNA, "OTHER-ID")),
        ("sv", SV.replace(DNA, "OTHER-ID")),
        ("cna", CNA.replace(DNA, "UNKNOWN")),
        ("maf", MAF.replace("\t1\t3", "\tbad\t3")),
        ("sv", SV + '\n"oops'),
        ("cna", CNA.replace("\t0\t2", "\t0\t9")),
    ],
)
def test_invalid_table(paired, key, content):
    r = put(paired, {key: ("x", content)})
    assert r.status_code == 422 and "OTHER-ID" not in r.text
    assert "line" in r.text or "no matching" in r.text


def test_atomic_and_pairing(paired, monkeypatch):
    h = paired
    old = put(h).json()
    assert put(h, pairing="").status_code == 422
    assert (
        put(
            h, impact_sample_id="P-9999999-X", doc=DOC | {"impact_sample_id": "P-9999999-X"}
        ).status_code
        == 422
    )
    invalid = put(h, doc=DOC | dict(tumour_purity=dict(status="assessed", value=7)))
    assert invalid.status_code == 422 and "line 6" in invalid.text

    def fail(*args):
        raise OSError()

    monkeypatch.setattr(storage.os, "replace", fail)
    assert put(h, assay="new").status_code == 503
    assert h.client.get(h.url).json() == old
    assert len(list(h.path.parent.iterdir())) == 3


def test_access(paired, monkeypatch):
    h = paired
    assert put(h, headers={}).status_code == 403
    assert put(h).status_code == 200
    assert h.client.delete(h.url).status_code == 403
    for h.user, status in [(OTHER, 404), (VIEWER, 403)]:
        for r in (put(h), h.client.get(h.url), h.client.delete(h.url, headers=SAME_ORIGIN)):
            assert r.status_code == status and r.headers["cache-control"] == "no-store"
    h.user = ADMIN
    assert put(h).json()["confirmed_by"] == ADMIN.email
    monkeypatch.setattr(settings, "auth_enabled", False)
    assert h.client.get(h.url).status_code == 403


@pytest.mark.parametrize("purge", [False, True])
def test_delete_races_attach(paired, monkeypatch, purge):
    h = paired
    assert put(h).status_code == 200

    async def delete_during_annotation(*args):
        if purge:
            await h.service.purge_expired(h.service.clock() + timedelta(days=2))
        else:
            await h.service.delete(h.run)

    monkeypatch.setattr(router, "annotate", delete_during_annotation)
    assert put(h).status_code == 404
    assert not h.path.parent.exists() and not h.store.runs


@pytest.mark.parametrize(
    "enabled,token,outcome",
    [
        (False, "fake", "not_annotated"),
        (True, None, "not_annotated"),
        (True, "fake", "timeout"),
        (True, "fake", "failed"),
        (True, "fake", "annotated"),
    ],
)
def test_annotation(paired, monkeypatch, enabled, token, outcome):
    h = paired
    h.app.state.impact_oncokb_enabled = enabled
    monkeypatch.setattr(settings, "oncokb_api_token", token)
    calls = []

    async def send(self, request, **kwargs):
        calls.append(request)
        if outcome == "timeout":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(
            503 if outcome == "failed" else 200,
            json=[{"dataVersion": "v1", "highestSensitiveLevel": None}],
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    assert put(h, FILES).status_code == 200
    data = h.client.get(h.url).json()
    for group in ("mutations", "cnas", "svs"):
        annotation = data[group]["findings"][0]["oncokb"]
        assert annotation["status"] == ("failed" if outcome == "timeout" else outcome)
        assert annotation["data_version"] == ("v1" if outcome == "annotated" else None)
        assert annotation["highest_sensitive_level"] is None
    assert len(calls) == {"annotated": 3, "not_annotated": 0}.get(outcome, 6)
    for request in calls:
        assert request.method == "POST" and not request.url.query
        assert json.loads(request.content)[0]["tumorType"] == "BRCA"
        for private in (DNA, "7777777", CURATOR.email, h.run, "OTHER-ID", "missense"):
            assert private not in request.content.decode()


def test_limits_and_identifier_in_alteration(paired, monkeypatch):
    h = paired
    monkeypatch.setattr(h.service, "max_decompressed_bytes", len(MAF.encode()) - 1)
    assert put(h, {"maf": FILES["maf"]}).status_code == 422
    monkeypatch.setattr(h.service, "max_decompressed_bytes", 4096)
    bad = MAF.replace("p.V600E", DNA)
    assert put(h, {"maf": ("x", bad)}).status_code == 422
    monkeypatch.setattr(h.service, "max_upload_bytes", 100)
    assert put(h, FILES).status_code == 413
    assert not h.path.exists()
