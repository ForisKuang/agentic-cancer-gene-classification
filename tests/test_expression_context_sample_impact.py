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
from src.expression_context.sample_impact.symbols import CDKN2A_TRANSCRIPTS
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
    for desc in ["", "chr2:12345678 P-1111111-T01 TCGA-AB-1234 s_C_001234_P001_d MRN 35012345"]:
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


@pytest.mark.parametrize(
    "supplied,description,expected,conflict",
    [
        ("out_of_frame", "EML4-ALK", "out_of_frame", False),
        ("out_of_frame", "in frame", "out_of_frame", True),
        ("in_frame", "antisense", "antisense", True),
        ("unknown", "not in frame", "out_of_frame", False),
        ("unknown", "mid-exon", "mid_exon", False),
    ],
)
def test_frame_precedence(paired, outbound, supplied, description, expected, conflict):
    sv = dict(gene1="EML4", gene2="ALK", description=description, frame=supplied)
    r = put(paired, doc=DOC | dict(svs=dict(status="assessed", findings=[sv])))
    for response in (r, paired.client.get(paired.url)):
        s = response.json()["svs"]["findings"][0]
        assert s["frame"] == s["oncokb"]["caution"] == expected
        assert s["frame_conflict"] is conflict
        assert s["oncokb"]["highest_sensitive_level"] == "LEVEL_1"


def test_same_gene_deletion(paired, outbound):
    assert put(paired, {"sv": ("x", SV.replace("EML4", "ALK"))}).status_code == 200
    assert outbound[0][0]["structuralVariantType"] == "DELETION"


def test_retired_codes(paired, outbound):
    for old, new in {
        "GBM": "GB",
        "AASTR": "ASTR",
        "AODG": "ODG",
        "AOAST": "GNOS",
        "OAST": "GNOS",
        "DIPG": "DMG",
    }.items():
        data = put(paired, FILES, oncotree_code=old).json()
        assert data["oncotree_code"] == old and data["oncokb_tumor_type"] == new
        assert len(outbound) == 3 and all(b[0]["tumorType"] == new for b in outbound)
        outbound.clear()
    assert put(paired, FILES, oncotree_code="ALL").json()["oncokb_tumor_type"] is None
    assert not outbound


def test_previous_symbols(paired, outbound, monkeypatch):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build("test", [("KMT2D", 123)])

    monkeypatch.setattr(paired.service, "gene_mapper", mapper)
    rows = [
        "Hugo_Symbol\tEntrez_Gene_Id\tTumor_Sample_Barcode\tHGVSp_Short\tVariant_Classification"
    ]
    for gene in ["RETIRED", "MLL2", "MLL3", "PARK2", "MRE11A", "H3F3A"]:
        number = "123" if gene == "RETIRED" else ""
        rows.append(f"{gene}\t{number}\t{DNA}\tp.G12D\tmissense")
    data = put(paired, {"maf": ("x", "\n".join(rows))}).json()
    expected = ["KMT2D", "KMT2D", "KMT2C", "PRKN", "MRE11", "H3-3A"]
    assert [m["gene"] for m in data["mutations"]["findings"]] == expected
    assert [q["gene"]["hugoSymbol"] for q in outbound[0]] == expected


def test_tert_promoter(paired, outbound):
    text = MAF.replace("BRAF", "TERT").replace("p.V600E", "").replace("missense", "5'Flank")
    m = put(paired, {"maf": ("x", text)}).json()["mutations"]["findings"][0]
    assert m["protein_change"] == "Promoter"
    assert outbound[0][0]["alteration"] == "Promoter Mutation"


def test_redaction_boundaries(paired):
    safe = "chr17 41245466 chr2: 29446394 chr16:g. 81934177 MAP-4-ALK P2"
    text = SV.replace("Fusion", safe + " MRN 35012345. P0001234-T01")
    desc = put(paired, {"sv": ("x", text)}).json()["svs"]["findings"][0]["description"]
    assert desc.startswith(safe)
    assert "35012345" not in desc and "P0001234" not in desc


def test_odd_calls_stay_local(paired, outbound):
    row = MAF.splitlines()[-1]
    text = "\n".join(
        [
            MAF,
            row.replace("p.V600E", "p.G12D;"),
            row.replace("p.V600E", "G12ins" + "A" * 150),
            row.replace("BRAF", "HLA_A"),
        ]
    )
    r = put(paired, {"maf": ("x", text)})
    assert r.status_code == 200
    calls = r.json()["mutations"]["findings"]
    assert [m["oncokb"]["reason"] for m in calls] == [
        None,
        "unknown_protein_change",
        "unknown_protein_change",
        "unknown_gene",
    ]
    assert len(outbound) == len(outbound[0]) == 1


def test_isolate_bad_query(paired, outbound, monkeypatch):
    async def send(self, request, **kwargs):
        batch = json.loads(request.content)
        outbound.append(batch)
        if any(q["alteration"] == "V600K" for q in batch):
            return httpx.Response(400, request=request)
        return httpx.Response(
            200,
            json=[{"dataVersion": "v2", "oncogenic": q["alteration"]} for q in batch],
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    row = MAF.splitlines()[-1]
    text = "\n".join([MAF, row.replace("V600E", "V600K"), row.replace("V600E", "V600G")])
    calls = put(paired, {"maf": ("x", text)}).json()["mutations"]["findings"]
    assert [m["oncokb"]["status"] for m in calls] == ["annotated", "failed", "annotated"]
    assert calls[2]["oncokb"]["oncogenic"] == "V600G"


def test_impact_doc_removal():
    from pathlib import Path

    assert (
        "docs/sample-impact.md"
        in (Path(router.__file__).parents[1] / "REMOVAL.md")
        .read_text()
        .split("4. **")[1]
        .split("5. **")[0]
    )


@pytest.mark.parametrize("layout", ["two", "wide", "json"])
def test_alias_merge(paired, outbound, layout):
    def submit(rows):
        if layout == "json":
            names = {
                0: "neutral",
                -2: "deletion",
                -1.5: "deletion",
                2: "amplification",
                None: "not_assessed",
            }
            calls = [dict(gene=g, change=names[v], value=v) for g, v in rows]
            return put(paired, doc=DOC | dict(cnas=dict(status="assessed", findings=calls)))
        extra = "\tOTHER" if layout == "wide" else ""
        text = f"Hugo_Symbol{extra}\t{DNA}\n"
        for g, v in rows:
            text += g + ("\t2" if extra else "") + "\t" + ("NA" if v is None else str(v)) + "\n"
        return put(paired, {"cna": ("x", text)})

    for left, right, expected in [
        (0, None, None),
        (None, None, None),
        (-2, -2, "deletion"),
        (-1.5, -2, "deletion"),
        (0, -2, "deletion"),
        (2, -2, "conflicting"),
    ]:
        rows = [("MLL2", left), ("KMT2D", right)]
        outbound.clear()
        forward = submit(rows)
        assert forward.status_code == 200, forward.text
        section = forward.json()["cnas"]
        assert section == submit(rows[::-1]).json()["cnas"]
        if expected is None:
            assert not section["findings"]
            assert section["status"] == ("not_assessed" if left is None else "assessed")
            continue
        (call,) = section["findings"]
        assert (call["gene"], call["change"]) == ("KMT2D", expected)
        assert {s["gene"]: s["value"] for s in call["sources"]} == dict(rows)
        if expected == "conflicting":
            assert not outbound and call["oncokb"]["reason"] == "conflicting"
        else:
            assert len(outbound) == 2
        assert put(paired, doc=forward.json()).json()["cnas"] == section
    assert submit([("MLL2", -2), ("MLL2", -2)]).status_code == 422


def test_transcript_and_headline_conflicts(paired, outbound, monkeypatch):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build(
            "test", [("CDKN2A", 1029), ("MET", 11), ("EGFR", 12), ("ERBB2", 13)]
        )

    monkeypatch.setattr(paired.service, "gene_mapper", mapper)
    header = f"Hugo_Symbol\tEntrez_Gene_Id\t{DNA}\n"
    rows = ["CDKN2Ap14ARF\t1029\t0", "CDKN2Ap16INK4A\t1029\t-2"]
    for i, g in enumerate(["MET", "EGFR", "ERBB2"], 11):
        rows.extend([f"{g}\t{i}\t2", f"OLD{g}\t{i}\t-2"])

    def send(lines):
        return put(paired, {"cna": ("x", header + "\n".join(lines))}).json()

    result = send(rows)
    assert result["cnas"] == send(rows[::-1])["cnas"]
    assert set(result["amplification"].values()) == {"conflicting"}
    assert len(result["cnas"]["findings"]) == 4 and not outbound
    assert all(c["change"] == "conflicting" for c in result["cnas"]["findings"])
    equal = send([rows[0].replace("\t0", "\t-2"), rows[1]])
    assert equal["cnas"]["findings"][0]["change"] == "deletion"


@pytest.mark.parametrize("layout", ["maf", "json"])
def test_reading_frame_and_source(paired, outbound, layout, monkeypatch):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build("test", [("CDKN2A", 1029)])

    monkeypatch.setattr(paired.service, "gene_mapper", mapper)
    genes = ["CDKN2Ap14ARF", "CDKN2Ap16INK4A", "MLL2"]
    if layout == "json":
        mutations = [dict(gene=g, protein_change="p.R58*", consequence="nonsense") for g in genes]
        r = put(paired, doc=DOC | dict(mutations=dict(status="assessed", findings=mutations)))
    else:
        lines = [
            "Hugo_Symbol\tEntrez_Gene_Id\tTumor_Sample_Barcode\tHGVSp_Short\tVariant_Classification"
        ]
        for g in genes:
            number = "1029" if g != "MLL2" else ""
            lines.append(f"{g}\t{number}\t{DNA}\tp.R58*\tnonsense")
        r = put(paired, {"maf": ("x", "\n".join(lines))})
    a, b, c = r.json()["mutations"]["findings"]
    assert a["gene"] == genes[0] and a["oncokb"]["reason"] == "p14arf_reading_frame"
    assert b["gene"] == "CDKN2A" and b["source_gene"] == genes[1]
    assert c["gene"] == "KMT2D" and c["source_gene"] == "MLL2"
    assert [q["gene"]["hugoSymbol"] for q in outbound[0]] == ["CDKN2A", "KMT2D"]
    assert paired.client.get(paired.url).json() == r.json()


def test_mismatch_and_odd_values(paired, outbound, monkeypatch):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build("test", [("KRAS", 677)])

    monkeypatch.setattr(paired.service, "gene_mapper", mapper)
    lines = [
        "Hugo_Symbol\tEntrez_Gene_Id\tTumor_Sample_Barcode\tHGVSp_Short\tVariant_Classification\tChromosome"
    ]
    for gene in ["BRF1", "7SK", "1-Mar", "IGH@", "TMPRSS2;ERG", "ERG fusion", "KRAS"]:
        chrom = "GL000192.1" if gene == "KRAS" else "1"
        number = "677" if gene != "KRAS" else ""
        lines.append(f"{gene}\t{number}\t{DNA}\tp.G12D\tmissense\t{chrom}")
    r = put(paired, {"maf": ("x", "\n".join(lines))})
    assert r.status_code == 200 and not outbound
    calls = r.json()["mutations"]["findings"]
    assert [c["oncokb"]["reason"] for c in calls] == ["gene_id_mismatch"] + ["unknown_gene"] * 5 + [
        "unknown_chromosome"
    ]


@pytest.mark.parametrize(
    "phrase",
    [
        "not in-frame",
        "non in-frame",
        "not in frame",
        "out of reading frame",
        "frameshift",
    ],
)
def test_negated_frame(paired, phrase):
    s = put(paired, {"sv": ("x", SV.replace("Fusion", phrase))}).json()["svs"]["findings"][0]
    assert s["frame"] == s["oncokb"]["caution"] == "out_of_frame" and not s["frame_conflict"]


def test_same_gene_caution_and_source(paired, outbound):
    text = (
        SV.replace("ALK", "ERBB")
        .replace("EML4", "EGFR")
        .replace("Event_Info", "Event_Info\tClass")
        .replace("private", "private\tUNKNOWN")
        .replace("Fusion", "mid-exon\tDUPLICATION")
    )
    s = put(paired, {"sv": ("x", text)}).json()["svs"]["findings"][0]
    assert s["source_gene1"] == "ERBB" and s["gene1"] == "EGFR"
    assert s["oncokb"]["highest_sensitive_level"] == "LEVEL_1"
    assert s["oncokb"]["queried_as_deletion"] and s["oncokb"]["caution"] == "mid_exon"
    assert outbound[0][0]["structuralVariantType"] == "DELETION"


def test_more_identifier_patterns(paired):
    safe = "chr17 41245466 chr2: 29446394 chr16:g. 81934177 MAP-4-ALK bp41245466 bp_41245466 chr2p29446394 dup2345678"
    text = SV.replace(
        "Fusion",
        safe
        + " DMP-0001234 P_0001234_T01 MRNs 35012345 MRN is 35012345 xP-0001234-T01 DMP_0001234 DMP0001234 MRN was 12345 MRN number 12345 MRN no. 12345 MRN#12345 MRN:12345",
    )
    desc = put(paired, {"sv": ("x", text)}).json()["svs"]["findings"][0]["description"]
    assert desc == safe + " [redacted]" * 12


@pytest.mark.parametrize("stop", ["deadline", "request_limit"])
def test_split_preserves_success(paired, outbound, monkeypatch, stop):
    from src.expression_context.sample_impact import oncokb

    if stop == "deadline":
        monkeypatch.setattr(oncokb, "DEADLINE", 1)
    else:
        monkeypatch.setattr(oncokb, "MAX_REQUESTS", 2)

    async def send(self, request, **kwargs):
        batch = json.loads(request.content)
        outbound.append(batch)
        if len(batch) > 1:
            return httpx.Response(400, request=request)
        if len(outbound) == 3:
            await asyncio.sleep(5)
        return httpx.Response(200, json=[{"dataVersion": "v1"}], request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    text = MAF + "\n" + MAF.splitlines()[-1].replace("V600E", "V600K")
    a, b = put(paired, {"maf": ("x", text)}).json()["mutations"]["findings"]
    assert len(outbound) == (3 if stop == "deadline" else 2)
    assert a["oncokb"]["status"] == "annotated"
    assert b["oncokb"]["reason"] == stop and b["oncokb"]["retryable"]


def test_json_alias_calls_without_values(paired, outbound):
    findings = [{"gene": gene, "change": "deletion"} for gene in ("MLL2", "KMT2D")]
    doc = DOC | {"cnas": {"status": "assessed", "findings": findings}}
    result = put(paired, doc=doc).json()
    (call,) = result["cnas"]["findings"]
    assert call["change"] == "deletion" and len(call["sources"]) == 2
    assert len(outbound) == len(outbound[0]) == 1
    call["sources"][0]["change"] = "amplification"
    assert put(paired, doc=result).status_code == 422
    assert len(outbound) == 1


def test_cdkn2a_allowlist(paired, outbound, monkeypatch):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build("test", [("CDKN2A", 1029)])

    monkeypatch.setattr(paired.service, "gene_mapper", mapper)
    blocked = ["p14-ARF", "ARF", "CDKN2A-p14ARF", "p14", "p19ARF", "CDKN2A.p14ARF", "OTHER", "BRAF"]
    allowed = [
        "",
        "CDKN2A",
        "p16",
        "INK4A",
        "p16-INK4A",
        "p16INK4A",
        "CDKN2Ap16INK4A",
        "CDKN2",
        "MLM",
    ]
    rows = [
        "Hugo_Symbol\tEntrez_Gene_Id\tTumor_Sample_Barcode\tHGVSp_Short\tVariant_Classification"
    ]
    rows.extend(f"{g}\t1029\t{DNA}\tp.R58*\tnonsense" for g in blocked + allowed)
    calls = put(paired, {"maf": ("x", "\n".join(rows))}).json()["mutations"]["findings"]
    assert [c["gene"] for c in calls] == blocked + ["CDKN2A"] * len(allowed)
    assert [c["oncokb"]["reason"] for c in calls[: len(blocked)]] == [
        "p14arf_reading_frame"
    ] * 6 + ["gene_id_mismatch"] * 2
    assert len(outbound[0]) == len(allowed)


def test_arf_sv_partners(paired, outbound):
    rows = [
        "Sample_Id\tSite1_Hugo_Symbol\tSite2_Hugo_Symbol\tSV_Status\tSite1_Entrez_Gene_Id\tSite2_Entrez_Gene_Id",
        f"{DNA}\tCDKN2Ap14ARF\tBRAF\tSOMATIC\t1029\t",
        f"{DNA}\tBRAF\tp19ARF\tSOMATIC\t\t1029",
    ]
    table = put(paired, {"sv": ("x", "\n".join(rows))}).json()
    svs = [dict(gene1="p14ARF"), dict(gene1="BRAF", gene2="CDKN2A", source_gene2="ARF")]
    doc = put(paired, doc=DOC | dict(svs=dict(status="assessed", findings=svs))).json()
    for result, names in [(table, ["CDKN2Ap14ARF", "p19ARF"]), (doc, ["p14ARF", "ARF"])]:
        a, b = result["svs"]["findings"]
        assert [a["gene1"], b["gene2"]] == names
        assert a["oncokb"]["reason"] == b["oncokb"]["reason"] == "p14arf_reading_frame"
    assert not outbound


def test_unclear_frame(paired, outbound):
    phrases = [
        "In-frame fusion, no frameshift",
        "predicted not to be in frame",
        "not predicted to be in frame",
        "is not an in-frame fusion",
        "in frame or out of frame",
        "no frameshift",
        "frame unclear",
        "without in frame",
        "never in frame",
        "unlikely in frame",
        "cannot be in frame",
        "isn't in frame",
    ]
    svs = [dict(gene1="ALK", description=text) for text in phrases]
    svs.append(dict(gene1="ALK", description=phrases[0], frame="in_frame"))
    result = put(paired, doc=DOC | dict(svs=dict(status="assessed", findings=svs))).json()
    calls = result["svs"]["findings"]
    assert [s["frame"] for s in calls] == ["unknown"] * len(phrases) + ["in_frame"]
    assert all(
        not s["frame_conflict"] and s["oncokb"]["caution"] == "frame_wording_unclear" for s in calls
    )
    assert paired.client.get(paired.url).json() == result


def test_mismatch_headlines(paired, outbound, monkeypatch):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build("test", [("KRAS", 677)])

    monkeypatch.setattr(paired.service, "gene_mapper", mapper)
    rows = f"Hugo_Symbol\tEntrez_Gene_Id\t{DNA}\nMET\t677\t0\nEGFR\t677\t2\nERBB2\t677\t-2"
    result = put(paired, {"cna": ("x", rows)}).json()
    assert set(result["amplification"].values()) == {"not_assessed"} and not outbound


@pytest.mark.parametrize("status", [429, 503, None, 400])
def test_retryable_failures(paired, outbound, monkeypatch, status):
    async def send(self, request, **kwargs):
        if status is None:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(status, request=request, headers={"Retry-After": "0"})

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    ann = put(paired, {"maf": ("x", MAF)}).json()["mutations"]["findings"][0]["oncokb"]
    assert ann["status"] == "failed" and ann["retryable"] is (status != 400)


def test_missing_and_lowercase_chromosomes(paired, outbound):
    rows = [MAF.splitlines()[0]] + [
        MAF.splitlines()[-1].replace("\t7\t", f"\t{v}\t")
        for v in ["NA", ".", "", "x", "y", "CHRX", "CHRY"]
    ]
    calls = put(paired, {"maf": ("x", "\n".join(rows))}).json()["mutations"]["findings"]
    assert [c["chromosome"] for c in calls] == [None, None, None, "X", "Y", "chrX", "chrY"]
    assert len(outbound[0]) == 7


@pytest.mark.parametrize(
    "base,arf,p16,expected",
    [
        ("NA", -2, -2, "deletion"),
        ("NA", 2, 2, "amplification"),
        ("NA", -2, "NA", "p14arf_reading_frame"),
        ("NA", -2, 0, "conflicting"),
        (-2, -2, "NA", "deletion"),
    ],
)
def test_cdkn2a_cna_contributors(paired, outbound, base, arf, p16, expected):
    text = f"Hugo_Symbol\t{DNA}\nCDKN2A\t{base}\nCDKN2Ap14ARF\t{arf}\nCDKN2Ap16INK4A\t{p16}"
    response = put(paired, {"cna": ("x", text)})
    for r in (response, paired.client.get(paired.url)):
        (call,) = r.json()["cnas"]["findings"]
        assert call["gene"] == "CDKN2A"
        if expected in ("deletion", "amplification"):
            assert call["change"] == expected and call["oncokb"]["status"] == "annotated"
            assert outbound == [
                [
                    dict(
                        gene={"hugoSymbol": "CDKN2A"},
                        copyNameAlterationType=expected.upper(),
                        tumorType="BRCA",
                    )
                ]
            ]
        else:
            assert not outbound and call["oncokb"]["reason"] == expected
            if expected == "conflicting":
                assert call["change"] == "conflicting"


def test_strong_frame_caution(paired, outbound):
    rows = [
        ("out_of_frame", "In-frame fusion, no frameshift", "out_of_frame"),
        ("unknown", "Antisense fusion, not predicted to be in frame", "antisense"),
        ("unknown", "mid-exon, frame unclear", "mid_exon"),
        ("in_frame", "frame unclear", "frame_wording_unclear"),
    ]
    svs = [dict(gene1="EML4", gene2="ALK", frame=f, description=d) for f, d, _ in rows]
    response = put(paired, doc=DOC | dict(svs=dict(status="assessed", findings=svs)))
    for r in (response, paired.client.get(paired.url)):
        annotations = [s["oncokb"] for s in r.json()["svs"]["findings"]]
        assert [a["caution"] for a in annotations] == [c for _, _, c in rows]
        assert all(a["highest_sensitive_level"] == "LEVEL_1" for a in annotations)


def test_retired_arf_names(paired, outbound):
    rows = [MAF.splitlines()[0]] + [
        MAF.splitlines()[-1].replace("BRAF", g) for g in ("NARFL", "ARF4L")
    ]
    calls = put(paired, {"maf": ("x", "\n".join(rows))}).json()["mutations"]["findings"]
    assert [c["source_gene"] for c in calls] == ["NARFL", "ARF4L"]
    assert [q["gene"]["hugoSymbol"] for q in outbound[0]] == ["CIAO3", "ARL4D"]


@pytest.mark.parametrize("layout", ["table", "json"])
@pytest.mark.parametrize(
    "source,arf",
    [
        (name, True)
        for name in (
            "CDKN2Ap14ARF",
            "p14ARF",
            "p14-ARF",
            "ARF",
            "CDKN2A-p14ARF",
            "p14",
            "p19ARF",
            "CDKN2A.p14ARF",
        )
    ]
    + [(name, False) for name in ("CDKN2Ap16INK4A", "p16INK4A", "p16", "INK4A", "p16-INK4A")],
)
def test_cdkn2a_transcript_sources(paired, outbound, layout, source, arf, monkeypatch):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build("test", [("CDKN2A", 1029)])

    monkeypatch.setattr(paired.service, "gene_mapper", mapper)
    changes = {-2: "deletion", 0: "neutral", None: "not_assessed"}
    for other in ("CDKN2A", "p16" if source != "p16" else "p16INK4A"):
        for value in (0, None, -2):
            outbound.clear()
            if layout == "table":
                text = (
                    f"Hugo_Symbol\tEntrez_Gene_Id\t{DNA}\n{other}\t1029\t"
                    f"{'NA' if value is None else value}\n{source}\t1029\t-2"
                )
                response = put(paired, {"cna": ("x", text)})
            else:
                rows = [
                    dict(gene=g, change=changes[v], value=v)
                    for g, v in [(source, -2), (other, value)]
                ]
                response = put(paired, doc=DOC | dict(cnas=dict(status="assessed", findings=rows)))
            assert response.status_code == 200, response.text
            for r in (response, paired.client.get(paired.url)):
                (call,) = r.json()["cnas"]["findings"]
                assert call["gene"] == "CDKN2A"
                assert call["change"] == ("conflicting" if value == 0 else "deletion")
                if value == 0 or (arf and value is None):
                    assert not outbound
                    assert call["oncokb"]["reason"] == (
                        "conflicting" if value == 0 else "p14arf_reading_frame"
                    )
                else:
                    assert call["oncokb"]["status"] == "annotated"
                    assert outbound == [
                        [
                            dict(
                                gene={"hugoSymbol": "CDKN2A"},
                                copyNameAlterationType="DELETION",
                                tumorType="BRCA",
                            )
                        ]
                    ]


@pytest.mark.parametrize("support", ["p19ARF", "p16-INK4A", "CDKN2A"])
def test_cdkn2a_json_source_and_sources(paired, outbound, support):
    call = dict(
        gene="CDKN2A",
        source_gene="p14-ARF",
        change="deletion",
        sources=[dict(gene=support, change="deletion")],
    )
    response = put(paired, doc=DOC | dict(cnas=dict(status="assessed", findings=[call])))
    for r in (response, paired.client.get(paired.url)):
        (stored,) = r.json()["cnas"]["findings"]
        assert stored["source_gene"] == "p14-ARF"
        assert {s["gene"] for s in stored["sources"]} == {"p14-ARF", support}
        if support == "p19ARF":
            assert not outbound and stored["oncokb"]["reason"] == "p14arf_reading_frame"
        else:
            assert len(outbound) == 1 and stored["oncokb"]["status"] == "annotated"


@pytest.mark.parametrize("layout", ["table", "json"])
def test_substrings_do_not_assign_cdkn2a(paired, outbound, layout):
    names = ["MRP14", "TRIP14", "XARFY", "RP11-14P14.1"]

    def submit(rows):
        outbound.clear()
        if layout == "table":
            text = f"Hugo_Symbol\t{DNA}\n" + "\n".join(f"{g}\t{v}" for g, v in rows)
            r = put(paired, {"cna": ("x", text)})
        else:
            changes = {-2: "deletion", 2: "amplification", 0: "neutral", "NA": "not_assessed"}
            calls = [dict(gene=g, change=changes[v]) for g, v in rows]
            r = put(paired, doc=DOC | dict(cnas=dict(status="assessed", findings=calls)))
        assert r.status_code == 200, r.text
        section = r.json()["cnas"]
        assert paired.client.get(paired.url).json()["cnas"] == section
        findings = {c["gene"]: c for c in section["findings"]}
        for name, v in rows:
            if name != "CDKN2A" and v:
                assert findings[name]["oncokb"]["reason"] == "unknown_gene"
        return (findings.get("CDKN2A"), "CDKN2A" in section["covered_genes"], list(outbound))

    empty = (None, False, [])
    for name in names:
        assert submit([(name, -2)]) == empty
    assert submit([(g, 2 if i % 2 else -2) for i, g in enumerate(names)]) == empty
    for value in (-2, 0, "NA"):
        base = [("CDKN2A", value)]
        expected = submit(base)
        for name in names:
            assert submit(base + [(name, 0 if value == -2 else -2)]) == expected
    if layout == "json":
        r = put(paired, doc=DOC | dict(cnas=dict(status="assessed", covered_genes=names)))
        assert r.json()["cnas"]["covered_genes"] == sorted(names)
        assert paired.client.get(paired.url).json() == r.json()


def _mapped_transcript_upload(paired, monkeypatch, source, number):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build(
            "test", [("CDKN2A", 1029), ("ARPC5", 10092), ("ERBB2", 2064), ("S100A9", 6280)]
        )

    monkeypatch.setattr(paired.service, "gene_mapper", mapper)
    cna = f"Hugo_Symbol\tEntrez_Gene_Id\t{DNA}\n{source}\t{number}\t2"
    maf = (
        "Hugo_Symbol\tEntrez_Gene_Id\tTumor_Sample_Barcode\tHGVSp_Short\tVariant_Classification\n"
        f"{source}\t{number}\t{DNA}\tp.R58*\tnonsense"
    )
    sv = (
        "Sample_Id\tSite1_Hugo_Symbol\tSite2_Hugo_Symbol\tSV_Status\tSite1_Entrez_Gene_Id\tSite2_Entrez_Gene_Id\n"
        f"{DNA}\t{source}\tBRAF\tSOMATIC\t{number}\t\n{DNA}\tBRAF\t{source}\tSOMATIC\t\t{number}"
    )
    r = put(paired, {"cna": ("x", cna), "maf": ("x", maf), "sv": ("x", sv)})
    assert r.status_code == 200, r.text
    assert paired.client.get(paired.url).json() == r.json()
    return r.json()


@pytest.mark.parametrize("source,kind", CDKN2A_TRANSCRIPTS.items())
@pytest.mark.parametrize(
    "number,target", [("", "CDKN2A"), ("1029", "CDKN2A"), ("10092", "ARPC5"), ("2064", "ERBB2")]
)
def test_transcript_entrez_identity(paired, outbound, monkeypatch, source, kind, number, target):
    source = source.lower()
    doc = _mapped_transcript_upload(paired, monkeypatch, source, number)
    mismatch = target != "CDKN2A"
    arf = kind == "p14arf" and not mismatch
    reason = "gene_id_mismatch" if mismatch else "p14arf_reading_frame" if arf else None
    assert doc["amplification"]["ERBB2"] == "not_assessed"
    if mismatch:
        assert doc["cnas"]["covered_genes"] == []

    def check(record):
        (cna,) = record["cnas"]["findings"]
        (mutation,) = record["mutations"]["findings"]
        first, second = record["svs"]["findings"]
        assert cna["gene"] == target and cna["source_gene"] == source
        assert mutation["gene"] == first["gene1"] == second["gene2"] == (source if arf else target)
        if not arf:
            assert (
                mutation["source_gene"] == first["source_gene1"] == second["source_gene2"] == source
            )
        for call in (cna, mutation, first, second):
            assert call["gene_id_mismatch"] is mismatch
            assert call["oncokb"]["reason"] == reason

    check(doc)
    if reason:
        assert not outbound
    else:
        assert sorted(
            (q.get("gene") or q["geneA"])["hugoSymbol"] for batch in outbound for q in batch
        ) == ["BRAF", "CDKN2A", "CDKN2A", "CDKN2A"]
        assert [q["geneB"]["hugoSymbol"] for batch in outbound for q in batch if "geneB" in q] == [
            "BRAF",
            "CDKN2A",
        ]
    if mismatch:
        for section in ("mutations", "cnas", "svs"):
            for call in doc[section]["findings"]:
                del call["gene_id_mismatch"]
        result = put(paired, doc=doc)
        assert result.status_code == 200, result.text
        check(result.json())
        assert paired.client.get(paired.url).json() == result.json() and not outbound


def test_mrp14_uses_mapped_gene(paired, outbound, monkeypatch):
    doc = _mapped_transcript_upload(paired, monkeypatch, "MRP14", "6280")
    for section in ("mutations", "cnas"):
        (call,) = doc[section]["findings"]
        assert call["gene"] == "S100A9" and call["source_gene"] == "MRP14"
        assert not call["gene_id_mismatch"] and call["oncokb"]["status"] == "annotated"
    assert [q["gene"]["hugoSymbol"] for batch in outbound for q in batch if "gene" in q] == [
        "S100A9"
    ] * 2
