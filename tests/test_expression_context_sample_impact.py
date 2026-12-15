"""Synthetic paired records only. External annotation is intercepted at HTTP transport."""

import asyncio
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
    assert len(list(h.path.parent.iterdir())) == 4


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
def test_delete_races_attach(paired, monkeypatch, purge, outbound):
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
    assert (
        put(h, {"maf": ("x", bad)}).json()["mutations"]["findings"][0]["oncokb"]["reason"]
        == "unknown_protein_change"
    )
    monkeypatch.setattr(h.service, "max_upload_bytes", 100)
    assert put(h, FILES).status_code == 413
    assert h.path.exists()


@pytest.fixture
def outbound(paired, monkeypatch):
    paired.app.state.impact_oncokb_enabled = True
    monkeypatch.setattr(settings, "oncokb_api_token", "fake")
    calls = []

    async def send(self, request, **kwargs):
        batch = json.loads(request.content)
        calls.append(batch)
        return httpx.Response(
            200,
            json=[{"dataVersion": "v1", "highestSensitiveLevel": "LEVEL_1"} for _ in batch],
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return calls


def test_sv_frame_and_single_gene(paired, outbound):
    descriptions = [
        "Protein fusion: in frame (EML4-ALK)",
        "Protein fusion: out of frame (EML4-ALK)",
        "Antisense fusion",
        "Fusion",
        "Intron 3 chr2:23456789",
    ]
    rows = ["Sample_Id\tSite1_Hugo_Symbol\tSite2_Hugo_Symbol\tSV_Status\tEvent_Info\tClass"]
    for gene, description in zip(["ALK", "ALK", "ALK", "EML4", ""], descriptions):
        rows.append(f"{DNA}\tEML4\t{gene}\tSOMATIC\t{description}\tINVERSION")
    data = put(paired, {"sv": ("x", "\n".join(rows))}).json()["svs"]["findings"]
    assert [s["description"] for s in data] == descriptions
    assert [s["frame"] for s in data] == [
        "in_frame",
        "out_of_frame",
        "antisense",
        "unknown",
        "unknown",
    ]
    assert [s["oncokb"]["caution"] for s in data] == [None, "out_of_frame", "antisense", None, None]
    assert [q["functionalFusion"] for q in outbound[0]] == [True, True, True, False, False]
    assert data[-1]["gene2"] is None


def test_sv_redaction(paired):
    rows = ["Sample_Id\tSite1_Hugo_Symbol\tSite2_Hugo_Symbol\tSV_Status\tEvent_Info\tAnnotation"]
    for desc in ["", "chr2:12345678 P-1111111-T01 TCGA-AB-1234 s_C_001234_P001_d 35012345"]:
        rows.append(f"{DNA}\tALK\tEML4\tSOMATIC\t{desc}\tSECRET")
    r = put(paired, {"sv": ("x", "\n".join(rows))})
    assert r.status_code == 200
    for token in ("SECRET", "1111111", "TCGA-AB", "001234", "35012345"):
        assert token not in paired.path.read_text()
    assert "chr2:12345678" in r.text


def test_proteins_and_batch(paired, outbound):
    values = [
        "P772_H773dup",
        "P780_Y781insGSP",
        "G12D",
        "R213*",
        "V600Efs*5",
        "E746_A750del",
        "G12delinsAA",
        "X125_splice",
        "M1?",
        "*123Qext*5",
        "promoter",
    ]
    rows = [MAF.splitlines()[0]] + [MAF.splitlines()[-1].replace("V600E", v) for v in values]
    r = put(paired, {"maf": ("x", "\n".join(rows))})
    assert r.status_code == 200
    assert len(outbound) == 1 and [q["alteration"] for q in outbound[0]] == values


@pytest.mark.parametrize(
    "gene,protein,code",
    [
        ("KRAS", "p.G12D-P-0001234-T01", "BRCA"),
        ("KRAS-P-0001234-T01-IM6", "G12D", "BRCA"),
        ("KRAS", "s_C_001234_P001_d", "BRCA"),
        ("KRAS", "G12D", "35012345"),
    ],
)
def test_outbound_allowlists(paired, outbound, gene, protein, code):
    text = MAF.replace("BRAF", gene).replace("p.V600E", protein)
    r = put(paired, {"maf": ("x", text)}, oncotree_code=code)
    ann = r.json()["mutations"]["findings"][0]["oncokb"]
    assert not outbound and ann["status"] == "not_annotated" and ann["reason"]


def test_mutation_status_and_coordinates(paired, outbound):
    rows = [
        "Hugo_Symbol\tTumor_Sample_Barcode\tHGVSp_Short\tVariant_Classification\tMutation_Status\tChromosome\tNCBI_Build\tStart_Position"
    ]
    for status, protein, chrom in [
        ("Wildtype", "G12A", 1),
        ("LOH", "G12C", 1),
        ("None", "G12V", 1),
        ("Somatic", "G12D", 23),
        ("Germline", "G12C", 24),
        ("Unknown", "NA", 2),
        ("", "", 3),
    ]:
        rows.append(f"KRAS\t{DNA}\t{protein}\tmissense\t{status}\t{chrom}\tGRCh38\t123")
    section = put(paired, {"maf": ("x", "\n".join(rows))}).json()["mutations"]
    assert section["excluded_count"] == 3
    a, b, c, d = section["findings"]
    assert [a["origin"], b["origin"], c["origin"]] == ["somatic", "germline", "unknown"]
    assert [a["chromosome"], b["chromosome"], a["genome_build"]] == ["X", "Y", "GRCh38"]
    assert c["protein_change"] is d["protein_change"] is None
    assert b["oncokb"]["reason"] == "germline"
    assert len(outbound) == len(outbound[0]) == 1 and outbound[0][0]["alteration"] == "G12D"


def test_wide_matrix_and_fractional_deletion(paired):
    text = (
        "Hugo_Symbol\t"
        + "\t".join(f"S{i}" for i in range(25999))
        + f"\t{DNA}\nMET"
        + "\t0" * 25999
        + "\t-1.5"
    )
    call = put(paired, {"cna": ("x", text)}).json()["cnas"]["findings"][0]
    assert call["change"] == "deletion" and call["value"] == -1.5


def test_entrez_resolution(paired):
    text = f"Entrez_Gene_Id\t{DNA}\n1\t2"
    assert put(paired, {"cna": ("x", text)}).json()["cnas"]["findings"][0]["gene"] == "GENE0"
    bad = put(paired, {"cna": ("x", text.replace("1\t2", "99999999\t2"))})
    assert bad.status_code == 422 and "Entrez" in bad.text and "line 2" in bad.text


@pytest.mark.parametrize(
    "section",
    [
        {
            "cnas": {
                "status": "assessed",
                "findings": [dict(gene="MET", change="deletion", value=2)],
            }
        },
        {"tmb": {"status": "assessed", "value": None}},
    ],
)
def test_contradictory_json(paired, section):
    assert put(paired, doc=DOC | section).status_code == 422


def test_corrupt_record(paired, caplog):
    paired.path.write_text(json.dumps(DOC))
    r = paired.client.get(paired.url)
    assert r.status_code == 503 and DNA not in r.text + caplog.text


@pytest.mark.parametrize("other", ["TCGA-AB-1234-DNA", "P-1234567-DNA"])
def test_tcga_pairing(paired, other):
    paired.store.runs[paired.run].sample_id = "TCGA-CD-5678-RNA"
    r = put(paired, impact_sample_id=other, doc=DOC | {"impact_sample_id": other})
    assert r.status_code == 422 and "prefix" in r.text


@pytest.mark.parametrize("remove", [False, True])
def test_stale_save(paired, monkeypatch, remove, outbound):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    started, release = threading.Event(), threading.Event()

    async def slow(record, token):
        if record.assay == "old":
            started.set()
            await asyncio.to_thread(release.wait, 15)

    monkeypatch.setattr(router, "annotate", slow)
    with ThreadPoolExecutor() as pool:
        old = pool.submit(put, paired, assay="old")
        try:
            assert started.wait(10)
            assert paired.client.get(paired.url).json()["assay"] == "old"
            assert put(paired, assay="new").status_code == 200
            if remove:
                assert paired.client.delete(paired.url, headers=SAME_ORIGIN).status_code == 204
        finally:
            release.set()
        assert old.result().status_code == 409
    result = paired.client.get(paired.url)
    assert result.status_code == 404 if remove else result.json()["assay"] == "new"


def test_retry_and_partial_batch(paired, outbound, monkeypatch):
    async def send(self, request, **kwargs):
        outbound.append(json.loads(request.content))
        if len(outbound) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, request=request)
        return httpx.Response(200, json=[{}, {"dataVersion": "v2"}], request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    text = MAF + "\n" + MAF.splitlines()[-1].replace("V600E", "V600K")
    a, b = put(paired, {"maf": ("x", text)}).json()["mutations"]["findings"]
    assert len(outbound) == 2 and outbound[0] == outbound[1]
    assert [a["oncokb"]["status"], b["oncokb"]["status"]] == ["failed", "annotated"]


def test_annotation_deadline(paired, outbound, monkeypatch):
    from src.expression_context.sample_impact import oncokb

    assert oncokb.DEADLINE == 30
    monkeypatch.setattr(oncokb, "DEADLINE", 0.2)

    async def slow(self, request, **kwargs):
        outbound.append(1)
        await asyncio.sleep(5)

    monkeypatch.setattr(httpx.AsyncClient, "send", slow)
    r = put(paired, FILES)
    assert outbound and r.json()["svs"]["findings"][0]["oncokb"]["reason"] == "deadline"


def test_run_removal_fences_file_landing(paired, monkeypatch):
    """Pause removal after the pending marker, then attempt a late disk commit."""
    import threading
    import fcntl
    import os
    from concurrent.futures import ThreadPoolExecutor

    h = paired
    assert put(h).status_code == 200
    disk = h.service.storage
    record = storage.read(disk, h.run)
    revision = storage.revision(disk, h.run)
    started, release = threading.Event(), threading.Event()
    delete = disk.delete

    def pause(run_id):
        started.set()
        assert release.wait(20)
        delete(run_id)

    monkeypatch.setattr(disk, "delete", pause)
    with ThreadPoolExecutor() as pool:
        removal = pool.submit(h.client.delete, f"{URL}/{h.run}", headers=SAME_ORIGIN)
        try:
            assert started.wait(15)
            fd = os.open(h.path.parent, os.O_RDONLY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            late = pool.submit(storage.replace, disk, record, revision)
        finally:
            release.set()
        assert removal.result().status_code == 204
        with pytest.raises(FileNotFoundError):
            late.result()
    assert not h.path.parent.exists() and not h.store.runs


def test_removal_guide():
    from pathlib import Path

    guide = Path(router.__file__).parents[1] / "REMOVAL.md"
    assert "EXPRESSION_CONTEXT_IMPACT_ONCOKB_ENABLED" in guide.read_text()
