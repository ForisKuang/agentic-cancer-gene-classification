"""Tests for CIViC PR 1: pinned snapshot ingestion & accepted-only SQLite index."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import build_civic_snapshot as builder_module
from scripts.build_civic_snapshot import (
    CompletenessValidationError,
    DigestMismatchError,
    UnacceptedEvidenceError,
    build_snapshot,
    compute_sha256,
)
from src.config import Settings
from src.pipeline.civic_index import CivicSnapshotIndex

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "civic"
FIXTURE_MANIFEST = FIXTURE_DIR / "manifest.pinned.json"


@pytest.fixture
def built_fixture_index(tmp_path: Path):
    """Build the SQLite index from the offline fixture TSVs + DOID JSON."""
    output_db = tmp_path / "civic_fixture.sqlite"
    output_manifest = tmp_path / "civic_fixture.manifest.json"
    manifest = build_snapshot(
        pinned_manifest_path=FIXTURE_MANIFEST,
        source_dir=FIXTURE_DIR,
        output_db=output_db,
        output_manifest=output_manifest,
        download=False,
    )
    return output_db, output_manifest, manifest


def test_assertion_only_fusion_mps_survive_via_feature_left_join(built_fixture_index):
    """VID4537/MP4566/AID87 and VID5427/MP5889/AID212 survive without FeatureSummaries rows."""
    db_path, _, _ = built_fixture_index
    with CivicSnapshotIndex(db_path) as idx:
        # ZFTA::v (VID4537 -> MP4566 -> AID87)
        mp_zfta = idx.get_molecular_profile(4566)
        assert mp_zfta is not None
        assert mp_zfta.variant_id == 4537
        assert mp_zfta.accepted_eid_count == 0
        assert mp_zfta.accepted_assertion_count == 1

        v_zfta = idx.get_variant(4537)
        assert v_zfta is not None
        assert v_zfta.feature_type == "Fusion"
        assert v_zfta.feature_in_summary is False
        assert v_zfta.five_prime_partner == "ZFTA"
        assert v_zfta.five_prime_partner_status == "KNOWN"
        assert v_zfta.three_prime_partner is None
        assert v_zfta.three_prime_partner_status == "MULTIPLE"

        aid87 = idx.get_assertion(87)
        assert aid87 is not None
        assert aid87.molecular_profile_id == 4566
        assert aid87.assertion_civic_url == "https://civicdb.org/links/assertions/87"
        assert idx.get_assertions_for_mp(4566) == [aid87]

        # v::FOSB (VID5427 -> MP5889 -> AID212)
        mp_fosb = idx.get_molecular_profile(5889)
        assert mp_fosb is not None
        assert mp_fosb.variant_id == 5427
        assert mp_fosb.accepted_eid_count == 0
        assert mp_fosb.accepted_assertion_count == 1

        v_fosb = idx.get_variant(5427)
        assert v_fosb is not None
        assert v_fosb.feature_type == "Fusion"
        assert v_fosb.feature_in_summary is False
        assert v_fosb.five_prime_partner is None
        assert v_fosb.five_prime_partner_status == "MULTIPLE"
        assert v_fosb.three_prime_partner == "FOSB"
        assert v_fosb.three_prime_partner_status == "KNOWN"

        aid212 = idx.get_assertion(212)
        assert aid212 is not None
        assert aid212.molecular_profile_id == 5889
        assert aid212.assertion_civic_url == "https://civicdb.org/links/assertions/212"

        # Fusion partner lookup surfaces both
        assert any(v.variant_id == 4537 for v in idx.get_fusion_variants(five_prime_partner="ZFTA"))
        assert any(v.variant_id == 5427 for v in idx.get_fusion_variants(three_prime_partner="FOSB"))


def test_aid286_has_empty_accepted_eid_edges_and_never_parses_prose(built_fixture_index):
    """AID286's EIDs are all SUBMITTED (not in accepted_eids), so its edge list must be empty."""
    db_path, _, _ = built_fixture_index
    with CivicSnapshotIndex(db_path) as idx:
        aid286 = idx.get_assertion(286)
        assert aid286 is not None
        assert aid286.molecular_profile_id == 12
        assert idx.get_accepted_eids_for_assertion(286) == []

        # AID2 lists 528,1122,529, of which only 528 is in AcceptedClinicalEvidenceSummaries
        assert idx.get_accepted_eids_for_assertion(2) == [528]


def test_pubmed_normalization_and_non_numeric_citation_rejection(built_fixture_index):
    """'PubMed' normalizes to 'PUBMED'; PMID harvested only for PUBMED + ^\\d{1,9}$."""
    db_path, _, _ = built_fixture_index
    with CivicSnapshotIndex(db_path) as idx:
        # Valid PubMed row
        eid262 = idx.get_evidence_item(262)
        assert eid262 is not None
        assert eid262.source_type == "PUBMED"
        assert eid262.pmid is not None and eid262.pmid.isdigit()
        assert eid262.evidence_civic_url == "https://civicdb.org/links/evidence_items/262"

        # Non-PubMed (ASCO) row: normalized uppercase, pmid is None
        eid_asco = idx.get_evidence_item(7066)
        assert eid_asco is not None
        assert eid_asco.source_type == "ASCO"
        assert eid_asco.pmid is None

        # PubMed with non-numeric citation_id ("PMC123456") -> pmid rejected (None)
        eid_non_num = idx.get_evidence_item(999001)
        assert eid_non_num is not None
        assert eid_non_num.source_type == "PUBMED"
        assert eid_non_num.citation_id == "PMC123456"
        assert eid_non_num.pmid is None

        # PubMed with >9 digit citation_id ("1234567890") -> pmid rejected (None)
        eid_too_long = idx.get_evidence_item(999002)
        assert eid_too_long is not None
        assert eid_too_long.source_type == "PUBMED"
        assert eid_too_long.citation_id == "1234567890"
        assert eid_too_long.pmid is None


def test_leading_zero_doid_strings_preserved(built_fixture_index):
    """DOIDs are stored as TEXT strings preserving leading zeros in assertions and DOID tables."""
    db_path, _, _ = built_fixture_index
    with CivicSnapshotIndex(db_path) as idx:
        aid270 = idx.get_assertion(270)
        assert aid270 is not None
        assert aid270.doid == "0080522"
        assert isinstance(aid270.doid, str)

        aid87 = idx.get_assertion(87)
        assert aid87 is not None
        assert aid87.doid == "0081252"

        term = idx.get_doid_term("0080522")
        assert term is not None
        assert term.doid == "0080522"
        assert term.name == "anaplastic thyroid carcinoma"
        assert "undifferentiated thyroid carcinoma" in term.synonyms
        assert idx.get_doid_parents("0080522") == ["162"]
        # Prefix form also resolves cleanly
        assert idx.get_doid_term("DOID:0080522") == term


def test_not_kit_d816v_and_complex_and_empty_mps_rejected(built_fixture_index):
    """Reject NOT KIT D816V (back-ref mismatch), complex MPs (len>1), and empty MPs."""
    db_path, _, _ = built_fixture_index
    with CivicSnapshotIndex(db_path) as idx:
        # NOT KIT D816V (MP4353 points to VID65 whose single_variant_molecular_profile_id == 65)
        assert idx.get_molecular_profile(4353) is None
        assert idx.get_variant_by_mp(4353) is None
        # Real KIT D816V (MP65) IS admitted
        assert idx.get_molecular_profile(65) is not None

        # Complex MP (MP4170: BRAF V600E AND BRAF V600M, 2 variant IDs) rejected
        assert idx.get_molecular_profile(4170) is None
        assert idx.get_variant_by_mp(4170) is None

        # Simple MP with 0 accepted EIDs and 0 accepted assertions (MP499 in fixture) rejected
        assert idx.get_molecular_profile(499) is None


def test_build_manifest_records_all_digests_and_counts(built_fixture_index):
    """Build manifest records CIViC release, DOID version, all source SHA-256s, and index SHA-256."""
    db_path, manifest_path, manifest = built_fixture_index
    disk_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert disk_manifest == manifest
    assert manifest["civic_release"] == "01-Dec-2026-fixture"
    assert manifest["doid_version"] == "fixture-v1"
    assert manifest["output_index"]["sha256"] == compute_sha256(db_path)
    assert len(manifest["sources"]) == 6
    with CivicSnapshotIndex(db_path) as idx:
        meta = idx.get_metadata()
        assert meta["civic_release"] == "01-Dec-2026-fixture"
        assert meta["doid_version"] == "fixture-v1"


def test_final_index_completeness_fails_when_fusion_eid_dropped(tmp_path: Path):
    """Build fails if an accepted simple fusion EID is dropped from the final SQLite index."""
    output_db = tmp_path / "dropped_eid.sqlite"

    def drop_fusion_eid(conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM accepted_eids WHERE evidence_id = 262")

    with pytest.raises(CompletenessValidationError, match="262"):
        build_snapshot(
            pinned_manifest_path=FIXTURE_MANIFEST,
            source_dir=FIXTURE_DIR,
            output_db=output_db,
            _post_populate_hook=drop_fusion_eid,
        )
    assert not output_db.exists()


def test_final_index_completeness_fails_when_fusion_assertion_dropped(tmp_path: Path):
    """Build fails if an accepted simple fusion Assertion (e.g. AID87) is dropped."""
    output_db = tmp_path / "dropped_aid.sqlite"

    def drop_aid87_mp(conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM molecular_profiles WHERE molecular_profile_id = 4566")

    with pytest.raises(CompletenessValidationError, match="87"):
        build_snapshot(
            pinned_manifest_path=FIXTURE_MANIFEST,
            source_dir=FIXTURE_DIR,
            output_db=output_db,
            _post_populate_hook=drop_aid87_mp,
        )
    assert not output_db.exists()


def test_final_index_completeness_fails_when_fusion_mp_dropped_before_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Build fails if an eligible fusion MP (MP4566 / AID87) is dropped during admission."""
    orig_admit = builder_module._admit_simple_molecular_profiles

    def drop_mp4566_during_admission(**kwargs):
        filtered_mps = [
            row for row in kwargs["raw_mps"] if int(row["molecular_profile_id"]) != 4566
        ]
        return orig_admit(**{**kwargs, "raw_mps": filtered_mps})

    monkeypatch.setattr(
        builder_module,
        "_admit_simple_molecular_profiles",
        drop_mp4566_during_admission,
    )

    output_db = tmp_path / "dropped_pre_populate.sqlite"
    with pytest.raises(CompletenessValidationError) as exc_info:
        build_snapshot(
            pinned_manifest_path=FIXTURE_MANIFEST,
            source_dir=FIXTURE_DIR,
            output_db=output_db,
        )
    msg = str(exc_info.value)
    assert "4566" in msg
    assert "87" in msg
    assert not output_db.exists()


def test_civic_urls_stored_verbatim_without_stripping(tmp_path: Path):
    """evidence_civic_url and assertion_civic_url round-trip byte-for-byte including whitespace."""
    src_copy = tmp_path / "sources"
    shutil.copytree(FIXTURE_DIR, src_copy)

    raw_eid_url = "  https://civicdb.org/links/evidence_items/262  "
    raw_aid_url = " https://civicdb.org/links/assertions/87  "

    eids_path = src_copy / "AcceptedClinicalEvidenceSummaries.tsv"
    eids_text = eids_path.read_text(encoding="utf-8")
    assert "https://civicdb.org/links/evidence_items/262" in eids_text
    eids_path.write_text(
        eids_text.replace("https://civicdb.org/links/evidence_items/262", raw_eid_url, 1),
        encoding="utf-8",
    )

    aids_path = src_copy / "AcceptedAssertionSummaries.tsv"
    aids_text = aids_path.read_text(encoding="utf-8")
    assert "https://civicdb.org/links/assertions/87" in aids_text
    aids_path.write_text(
        aids_text.replace("https://civicdb.org/links/assertions/87", raw_aid_url, 1),
        encoding="utf-8",
    )

    manifest_path = src_copy / "manifest.pinned.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sources"]["accepted_clinical_evidence_summaries"]["sha256"] = hashlib.sha256(
        eids_path.read_bytes()
    ).hexdigest()
    manifest["sources"]["accepted_assertion_summaries"]["sha256"] = hashlib.sha256(
        aids_path.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    output_db = tmp_path / "verbatim_urls.sqlite"
    build_snapshot(
        pinned_manifest_path=manifest_path,
        source_dir=src_copy,
        output_db=output_db,
    )

    with CivicSnapshotIndex(output_db) as idx:
        eid262 = idx.get_evidence_item(262)
        assert eid262 is not None
        assert eid262.evidence_civic_url == raw_eid_url

        aid87 = idx.get_assertion(87)
        assert aid87 is not None
        assert aid87.assertion_civic_url == raw_aid_url


def test_digest_mismatch_fails_build(tmp_path: Path):
    """Tampering any source file causes DigestMismatchError and produces no output DB."""
    src_copy = tmp_path / "sources"
    shutil.copytree(FIXTURE_DIR, src_copy)
    # Tamper one byte in VariantSummaries.tsv
    variants_path = src_copy / "VariantSummaries.tsv"
    variants_path.write_text(
        variants_path.read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
    )

    output_db = tmp_path / "should_not_exist.sqlite"
    with pytest.raises(DigestMismatchError, match="variant_summaries"):
        build_snapshot(
            pinned_manifest_path=src_copy / "manifest.pinned.json",
            source_dir=src_copy,
            output_db=output_db,
        )
    assert not output_db.exists()


def test_unaccepted_evidence_status_fails_build(tmp_path: Path):
    """Non-accepted evidence_status in AcceptedClinicalEvidenceSummaries fails the build."""
    src_copy = tmp_path / "sources"
    shutil.copytree(FIXTURE_DIR, src_copy)
    eids_path = src_copy / "AcceptedClinicalEvidenceSummaries.tsv"
    tampered = eids_path.read_text(encoding="utf-8").replace("\taccepted\t", "\tsubmitted\t", 1)
    eids_path.write_text(tampered, encoding="utf-8")

    # Update the fixture manifest digest so we reach the status assertion
    manifest_path = src_copy / "manifest.pinned.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sources"]["accepted_clinical_evidence_summaries"]["sha256"] = hashlib.sha256(
        eids_path.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    output_db = tmp_path / "unaccepted.sqlite"
    with pytest.raises(UnacceptedEvidenceError, match="submitted"):
        build_snapshot(
            pinned_manifest_path=manifest_path,
            source_dir=src_copy,
            output_db=output_db,
        )
    assert not output_db.exists()


def test_loader_is_strictly_read_only(built_fixture_index):
    """CivicSnapshotIndex enforces both PRAGMA query_only=1 and SQLite mode=ro."""
    db_path, _, _ = built_fixture_index
    with CivicSnapshotIndex(db_path) as idx:
        assert idx.connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            idx.connection.execute(
                "INSERT INTO snapshot_meta (key, value) VALUES ('tamper', '1')"
            )
        with pytest.raises(sqlite3.OperationalError):
            idx.connection.execute("DELETE FROM accepted_eids WHERE evidence_id = 262")

        # Even if PRAGMA query_only is turned off, mode=ro still refuses writes.
        idx.connection.execute("PRAGMA query_only = OFF")
        assert idx.connection.execute("PRAGMA query_only").fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError):
            idx.connection.execute(
                "INSERT INTO snapshot_meta (key, value) VALUES ('tamper2', '1')"
            )
        with pytest.raises(sqlite3.OperationalError):
            idx.connection.execute("DELETE FROM accepted_eids WHERE evidence_id = 262")


def test_loader_missing_file_raises_file_not_found(tmp_path: Path):
    """CivicSnapshotIndex raises FileNotFoundError when the index file does not exist."""
    missing_path = tmp_path / "does_not_exist.sqlite"
    with pytest.raises(FileNotFoundError, match="does_not_exist.sqlite"):
        CivicSnapshotIndex(missing_path)


def test_default_config_inert_and_app_does_not_import_civic_index():
    """With defaults, civic_evidence_enabled is False and nothing in src/ imports civic_index."""
    cfg = Settings(_env_file=None)
    assert cfg.civic_evidence_enabled is False
    assert cfg.civic_index_path.endswith(".sqlite")

    # Verify no application module under src/ imports civic_index (except src/pipeline/civic.py)
    src_dir = REPO_ROOT / "src"
    importers = []
    for py_file in src_dir.rglob("*.py"):
        if py_file.relative_to(REPO_ROOT).as_posix() in {
            "src/pipeline/civic_index.py",
            "src/pipeline/civic.py",
        }:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any("civic_index" in a.name for a in node.names):
                importers.append(str(py_file.relative_to(REPO_ROOT)))
            elif isinstance(node, ast.ImportFrom) and (
                (node.module and "civic_index" in node.module)
                or any(a.name == "civic_index" for a in node.names)
            ):
                importers.append(str(py_file.relative_to(REPO_ROOT)))
    assert importers == [], f"Unexpected civic_index imports: {importers}"

    # Verify importing src.main in a fresh interpreter does not import src.pipeline.civic_index
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, src.main; assert 'src.pipeline.civic_index' not in sys.modules",
        ],
        cwd=str(REPO_ROOT),
        env={**os.environ, "REDIS_URL": "redis://127.0.0.1:1/0"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_no_live_civic_graphql_or_api_calls():
    """Builder and loader must never call live CIViC GraphQL or REST APIs."""
    for rel in ("scripts/build_civic_snapshot.py", "src/pipeline/civic_index.py"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8").lower()
        assert "civicdb.org/api" not in text
        assert "/graphql" not in text


@pytest.mark.skipif(
    os.environ.get("CIVIC_LIVE_SNAPSHOT_TEST") != "1",
    reason="Set CIVIC_LIVE_SNAPSHOT_TEST=1 to run the live 01-Dec-2026 release build check.",
)
def test_live_pinned_01_dec_2026_release_build(tmp_path: Path):
    """Build from the real pinned 01-Dec-2026 release + DOID and verify plan §0 counts."""
    pinned_manifest = REPO_ROOT / "data" / "civic" / "manifest.pinned.json"
    source_dir_env = os.environ.get("CIVIC_LIVE_SOURCE_DIR")
    source_dir = Path(source_dir_env) if source_dir_env else tmp_path / "raw"
    output_db = tmp_path / "civic_01-Dec-2026.sqlite"
    output_manifest = tmp_path / "civic_01-Dec-2026.manifest.json"

    manifest = build_snapshot(
        pinned_manifest_path=pinned_manifest,
        source_dir=source_dir,
        output_db=output_db,
        output_manifest=output_manifest,
        download=not bool(source_dir_env),
    )

    counts = manifest["counts"]
    assert counts["raw_eids"] == 5030
    assert counts["accepted_eids"] == 5030
    assert counts["raw_assertions"] == 190
    assert counts["accepted_assertions"] == 190
    assert counts["raw_pubmed_eids"] == 5007
    assert counts["pubmed_valid_pmids"] == 5007
    assert counts["raw_mps"] == 2025
    assert counts["simple_fusion_mps"] == 229
    assert counts["simple_fusion_eids"] == 726
    assert counts["simple_fusion_assertions"] == 101

    with CivicSnapshotIndex(output_db) as idx:
        assert idx.get_molecular_profile(4566) is not None
        assert idx.get_assertion(87) is not None
        assert idx.get_molecular_profile(5889) is not None
        assert idx.get_assertion(212) is not None
        assert idx.get_accepted_eids_for_assertion(286) == []
        assert idx.get_molecular_profile(4353) is None  # NOT KIT D816V rejected
        aid270 = idx.get_assertion(270)
        assert aid270 is not None and aid270.doid == "0080522"
        doid_term = idx.get_doid_term("0080522")
        assert doid_term is not None and doid_term.doid == "0080522"
