"""Offline unit tests for CIViC PR 2: fusion matching & DOID disease matching."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

from scripts.build_civic_snapshot import _create_schema, build_snapshot
from src.models.schema import ResolvedGene
from src.pipeline.civic import (
    MATCHER_VERSION,
    PAN_CANCER_DOIDS,
    CivicMatcher,
    DoidOntology,
    FusionMatchQuery,
    PartnerSideMatch,
    match_disease,
    match_fusion,
    normalize_doid_id,
)
from src.pipeline.civic_index import CivicSnapshotIndex, DoidTermRow

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "civic"
FIXTURE_MANIFEST = FIXTURE_DIR / "manifest.pinned.json"


# ---------------------------------------------------------------------------
# Small offline SQLite fixture builders
# ---------------------------------------------------------------------------


def _insert_mp_and_variant(
    conn: sqlite3.Connection,
    *,
    mp_id: int,
    mp_name: str,
    variant_id: int,
    feature_type: str = "Fusion",
    feature_name: Optional[str] = None,
    variant: str = "Fusion",
    single_variant_mp_id: Optional[int] = None,
    five_status: Optional[str] = "KNOWN",
    five_partner: Optional[str] = None,
    three_status: Optional[str] = "KNOWN",
    three_partner: Optional[str] = None,
    vicc_name: Optional[str] = None,
    five_tx: Optional[str] = None,
    five_exon: Optional[str] = None,
    five_offset: Optional[str] = None,
    five_offset_dir: Optional[str] = None,
    three_tx: Optional[str] = None,
    three_exon: Optional[str] = None,
    three_offset: Optional[str] = None,
    three_offset_dir: Optional[str] = None,
    mp_flagged: bool = False,
    variant_flagged: bool = False,
    eid_count: int = 1,
    assertion_count: int = 0,
) -> None:
    conn.execute(
        """
        INSERT INTO molecular_profiles (
            molecular_profile_id, name, summary, variant_id,
            accepted_eid_count, accepted_assertion_count, evidence_score,
            aliases, last_review_date, is_flagged, molecular_profile_civic_url
        ) VALUES (?, ?, NULL, ?, ?, ?, NULL, NULL, NULL, ?, ?)
        """,
        (
            mp_id,
            mp_name,
            variant_id,
            eid_count,
            assertion_count,
            1 if mp_flagged else 0,
            f"https://civicdb.org/links/molecular_profiles/{mp_id}",
        ),
    )
    conn.execute(
        """
        INSERT INTO variants (
            variant_id, molecular_profile_id, variant_civic_url, feature_type,
            feature_id, feature_name, feature_civic_url, feature_in_summary,
            feature_aliases, feature_description, variant, variant_aliases,
            is_flagged, variant_types, single_variant_molecular_profile_id,
            gene, entrez_id, five_prime_partner_status, five_prime_partner,
            three_prime_partner_status, three_prime_partner, vicc_compliant_name,
            five_prime_transcript, five_prime_end_exon, five_prime_exon_offset,
            five_prime_exon_offset_direction, three_prime_transcript,
            three_prime_start_exon, three_prime_exon_offset,
            three_prime_exon_offset_direction, iscn_name, last_review_date
        ) VALUES (
            ?, ?, ?, ?, ?, ?, NULL, 1, NULL, NULL, ?, NULL,
            ?, 'transcript_fusion', ?, NULL, NULL, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL
        )
        """,
        (
            variant_id,
            mp_id,
            f"https://civicdb.org/links/variants/{variant_id}",
            feature_type,
            variant_id + 60000,
            feature_name or mp_name,
            variant,
            1 if variant_flagged else 0,
            mp_id if single_variant_mp_id is None else single_variant_mp_id,
            five_status,
            five_partner,
            three_status,
            three_partner,
            vicc_name,
            five_tx,
            five_exon,
            five_offset,
            five_offset_dir,
            three_tx,
            three_exon,
            three_offset,
            three_offset_dir,
        ),
    )


def _insert_eid(
    conn: sqlite3.Connection,
    *,
    eid: int,
    mp_id: int,
    mp_name: str,
    disease: Optional[str] = "Lung Adenocarcinoma",
    doid: Optional[str] = "3910",
    evidence_type: str = "Predictive",
    evidence_direction: str = "Supports",
    evidence_level: str = "C",
    significance: str = "Sensitivity/Response",
    evidence_status: str = "accepted",
    variant_origin: str = "Somatic",
    source_type: str = "PUBMED",
    pmid: Optional[str] = "20979473",
    is_flagged: bool = False,
) -> None:
    conn.execute(
        """
        INSERT INTO accepted_eids (
            evidence_id, molecular_profile_id, molecular_profile, disease, doid,
            phenotypes, therapies, therapy_interaction_type, evidence_type,
            evidence_direction, evidence_level, significance, evidence_statement,
            citation_id, source_type, pmid, asco_abstract_id, citation, nct_ids,
            rating, evidence_status, variant_origin, last_review_date,
            evidence_civic_url, molecular_profile_civic_url, is_flagged
        ) VALUES (
            ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, 'statement',
            ?, ?, ?, NULL, 'citation', NULL, 4, ?, ?, NULL, ?, ?, ?
        )
        """,
        (
            eid,
            mp_id,
            mp_name,
            disease,
            doid,
            evidence_type,
            evidence_direction,
            evidence_level,
            significance,
            pmid,
            source_type,
            pmid,
            evidence_status,
            variant_origin,
            f"https://civicdb.org/links/evidence_items/{eid}",
            f"https://civicdb.org/links/molecular_profiles/{mp_id}",
            1 if is_flagged else 0,
        ),
    )


def _insert_assertion(
    conn: sqlite3.Connection,
    *,
    aid: int,
    mp_id: int,
    mp_name: str,
    disease: Optional[str] = "Cancer",
    doid: Optional[str] = "162",
    assertion_type: str = "Diagnostic",
    assertion_direction: str = "Supports",
    significance: str = "Positive",
    is_flagged: bool = False,
    accepted_eids: tuple[int, ...] = (),
) -> None:
    conn.execute(
        """
        INSERT INTO accepted_assertions (
            assertion_id, molecular_profile_id, molecular_profile, disease, doid,
            phenotypes, therapies, assertion_type, assertion_direction, significance,
            acmg_codes, amp_category, clingen_codes, nccn_guideline,
            nccn_guideline_version, regulatory_approval, fda_companion_test,
            assertion_summary, assertion_description, last_review_date,
            assertion_civic_url, molecular_profile_civic_url, is_flagged
        ) VALUES (
            ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, NULL, 'Tier I - Level A', NULL,
            NULL, NULL, 0, 0, 'summary', 'desc', NULL, ?, ?, ?
        )
        """,
        (
            aid,
            mp_id,
            mp_name,
            disease,
            doid,
            assertion_type,
            assertion_direction,
            significance,
            f"https://civicdb.org/links/assertions/{aid}",
            f"https://civicdb.org/links/molecular_profiles/{mp_id}",
            1 if is_flagged else 0,
        ),
    )
    for eid in accepted_eids:
        conn.execute(
            "INSERT INTO assertion_accepted_eids (assertion_id, evidence_id) VALUES (?, ?)",
            (aid, eid),
        )


def _insert_doid_terms_and_edges(
    conn: sqlite3.Connection,
    terms: list[tuple[str, str, int, list[str]]],
    edges: list[tuple[str, str]],
) -> None:
    conn.executemany(
        "INSERT INTO doid_terms (doid, name, deprecated, synonyms_json) VALUES (?, ?, ?, ?)",
        [(d, name, dep, json.dumps(syns)) for d, name, dep, syns in terms],
    )
    conn.executemany(
        "INSERT INTO doid_edges (child_doid, parent_doid) VALUES (?, ?)",
        edges,
    )


def _make_synthetic_db(path: Path, populate: Any) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        _create_schema(conn)
        conn.executemany(
            "INSERT INTO snapshot_meta (key, value) VALUES (?, ?)",
            [("civic_release", "test-release"), ("doid_version", "test-doid")],
        )
        populate(conn)
        conn.commit()
    finally:
        conn.close()
    return path


@pytest.fixture
def matching_index(tmp_path: Path) -> Path:
    """Small offline SQLite index covering fusion tiers, exclusions, and DOID DAG."""

    def _populate(conn: sqlite3.Connection) -> None:
        # VID5: generic EML4::ALK Fusion with exemplar exon 13/20 coords
        _insert_mp_and_variant(
            conn,
            mp_id=5,
            mp_name="EML4::ALK Fusion",
            variant_id=5,
            feature_name="EML4::ALK",
            variant="Fusion",
            five_partner="EML4",
            three_partner="ALK",
            vicc_name="EML4(entrez:27436)::ALK(entrez:238)",
            five_tx="ENST00000318522.5",
            five_exon="13",
            three_tx="ENST00000389048.3",
            three_exon="20",
        )
        _insert_eid(conn, eid=262, mp_id=5, mp_name="EML4::ALK Fusion", doid="3910")

        # VID503: exon-specific EML4::ALK e6::e20 (canonical boundary, VICC :e.6::...:e.20)
        _insert_mp_and_variant(
            conn,
            mp_id=499,
            mp_name="EML4::ALK e6::e20",
            variant_id=503,
            feature_name="EML4::ALK",
            variant="e6::e20",
            five_partner="EML4",
            three_partner="ALK",
            vicc_name="ENST00000318522.5(EML4):e.6::ENST00000389048.3(ALK):e.20",
            five_tx="ENST00000318522.5",
            five_exon="6",
            three_tx="ENST00000389048.3",
            three_exon="20",
        )
        _insert_eid(conn, eid=5031, mp_id=499, mp_name="EML4::ALK e6::e20", doid="3908")

        # VID504: exon-specific EML4::ALK e6::e20 WITH explicit non-zero offsets (-12 / +5)
        _insert_mp_and_variant(
            conn,
            mp_id=5040,
            mp_name="EML4::ALK e6-12::e20+5",
            variant_id=504,
            feature_name="EML4::ALK",
            variant="e6-12::e20+5",
            five_partner="EML4",
            three_partner="ALK",
            vicc_name="ENST00000318522.5(EML4):e.6-12::ENST00000389048.3(ALK):e.20+5",
            five_tx="ENST00000318522.5",
            five_exon="6",
            five_offset="12",
            five_offset_dir="negative",
            three_tx="ENST00000389048.3",
            three_exon="20",
            three_offset="5",
            three_offset_dir="positive",
        )
        _insert_eid(conn, eid=5041, mp_id=5040, mp_name="EML4::ALK e6-12::e20+5", doid="3910")

        # VID505: exon-specific EML4::ALK e6::e20 with missing offset & no VICC (unknown offset)
        _insert_mp_and_variant(
            conn,
            mp_id=5050,
            mp_name="EML4::ALK e6::e20 (no vicc)",
            variant_id=505,
            feature_name="EML4::ALK",
            variant="e6::e20",
            five_partner="EML4",
            three_partner="ALK",
            vicc_name=None,
            five_tx="ENST00000318522.5",
            five_exon="6",
            three_tx="ENST00000389048.3",
            three_exon="20",
        )
        _insert_eid(conn, eid=5051, mp_id=5050, mp_name="EML4::ALK e6::e20 (no vicc)", doid="3910")

        # VID506: Reverse order ALK::EML4
        _insert_mp_and_variant(
            conn,
            mp_id=5060,
            mp_name="ALK::EML4 Fusion",
            variant_id=506,
            feature_name="ALK::EML4",
            variant="Fusion",
            five_partner="ALK",
            three_partner="EML4",
        )
        _insert_eid(conn, eid=5061, mp_id=5060, mp_name="ALK::EML4 Fusion", doid="3910")

        # Partner-agnostic fusions: v::ALK, v::FOSB (AID212 flagged), ZFTA::v (AID87), BCR::v
        _insert_mp_and_variant(
            conn,
            mp_id=495,
            mp_name="v::ALK Fusion",
            variant_id=499,
            feature_name="v::ALK",
            variant="Fusion",
            five_status="MULTIPLE",
            five_partner=None,
            three_status="KNOWN",
            three_partner="ALK",
        )
        _insert_eid(conn, eid=4951, mp_id=495, mp_name="v::ALK Fusion", doid="3908")

        _insert_mp_and_variant(
            conn,
            mp_id=5889,
            mp_name="v::FOSB Fusion",
            variant_id=5427,
            feature_name="v::FOSB",
            variant="Fusion",
            five_status="MULTIPLE",
            five_partner=None,
            three_status="KNOWN",
            three_partner="FOSB",
            eid_count=0,
            assertion_count=1,
        )
        _insert_assertion(
            conn,
            aid=212,
            mp_id=5889,
            mp_name="v::FOSB Fusion",
            disease="Pseudomyogenic Hemangioendothelioma",
            doid=None,
            assertion_type="Diagnostic",
            is_flagged=True,
        )

        _insert_mp_and_variant(
            conn,
            mp_id=4566,
            mp_name="ZFTA::v Fusion",
            variant_id=4537,
            feature_name="ZFTA::v",
            variant="Fusion",
            five_status="KNOWN",
            five_partner="ZFTA",
            three_status="MULTIPLE",
            three_partner=None,
            eid_count=0,
            assertion_count=1,
        )
        _insert_assertion(
            conn,
            aid=87,
            mp_id=4566,
            mp_name="ZFTA::v Fusion",
            disease="Supratentorial Ependymoma, ZFTA Fusion–positive",
            doid="0081252",
            assertion_type="Diagnostic",
            is_flagged=False,
        )

        _insert_mp_and_variant(
            conn,
            mp_id=6100,
            mp_name="BCR::v Fusion",
            variant_id=6100,
            feature_name="BCR::v",
            variant="Fusion",
            five_status="KNOWN",
            five_partner="BCR",
            three_status="MULTIPLE",
            three_partner=None,
        )
        _insert_eid(conn, eid=6101, mp_id=6100, mp_name="BCR::v Fusion", doid="162")

        # Alternate-partner fusions involving ALK, EML4, FOSB, ZFTA
        _insert_mp_and_variant(
            conn,
            mp_id=7001,
            mp_name="KIF5B::ALK Fusion",
            variant_id=7001,
            feature_name="KIF5B::ALK",
            variant="Fusion",
            five_partner="KIF5B",
            three_partner="ALK",
        )
        _insert_eid(conn, eid=70011, mp_id=7001, mp_name="KIF5B::ALK Fusion", doid="3910")

        _insert_mp_and_variant(
            conn,
            mp_id=7002,
            mp_name="EML4::NTRK3 Fusion",
            variant_id=7002,
            feature_name="EML4::NTRK3",
            variant="Fusion",
            five_partner="EML4",
            three_partner="NTRK3",
        )
        _insert_eid(conn, eid=70021, mp_id=7002, mp_name="EML4::NTRK3 Fusion", doid="162")

        _insert_mp_and_variant(
            conn,
            mp_id=7003,
            mp_name="ALK::PTPN3 Fusion",
            variant_id=7003,
            feature_name="ALK::PTPN3",
            variant="Fusion",
            five_partner="ALK",
            three_partner="PTPN3",
        )
        _insert_eid(conn, eid=70031, mp_id=7003, mp_name="ALK::PTPN3 Fusion", doid="3908")

        _insert_mp_and_variant(
            conn,
            mp_id=7004,
            mp_name="MN1::ZFTA Fusion",
            variant_id=7004,
            feature_name="MN1::ZFTA",
            variant="Fusion",
            five_partner="MN1",
            three_partner="ZFTA",
        )
        _insert_eid(conn, eid=70041, mp_id=7004, mp_name="MN1::ZFTA Fusion", doid="0081252")

        # DOID hierarchy covering all 6 classes, leading zeros, multi-parent, cycle
        _insert_doid_terms_and_edges(
            conn,
            terms=[
                ("14566", "disease of cellular proliferation", 0, ["neoplasm"]),
                ("162", "cancer", 0, ["malignant neoplasm"]),
                ("3905", "lung carcinoma", 0, []),
                ("299", "adenocarcinoma", 0, []),
                (
                    "3908",
                    "lung non-small cell carcinoma",
                    0,
                    ["NSCLC", "Non-small cell lung cancer"],
                ),
                ("3910", "lung adenocarcinoma", 0, ["adenocarcinoma of lung"]),
                ("9256", "colorectal cancer", 0, ["CRC"]),
                ("0080522", "anaplastic thyroid carcinoma", 0, ["undifferentiated thyroid carcinoma"]),
                ("0081252", "supratentorial ependymoma, ZFTA fusion–positive", 0, []),
                ("5001", "ambiguous syndrome alpha", 0, ["shared syn"]),
                ("5002", "ambiguous syndrome beta", 0, ["shared syn"]),
                ("6001", "cycle node a", 0, []),
                ("6002", "cycle node b", 0, []),
                ("6003", "cycle child c", 0, []),
                ("7777", "obsolete cancer term", 1, ["old cancer"]),
            ],
            edges=[
                ("162", "14566"),
                ("3905", "162"),
                ("299", "162"),
                ("3908", "3905"),
                # Multi-parent: LUAD (3910) has two parents: 3908 (NSCLC) and 299 (adenocarcinoma)
                ("3910", "3908"),
                ("3910", "299"),
                ("9256", "162"),
                ("0080522", "162"),
                ("0081252", "162"),
                # Cycle: 6001 <-> 6002, with 6003 -> 6001
                ("6001", "6002"),
                ("6002", "6001"),
                ("6003", "6001"),
            ],
        )

    return _make_synthetic_db(tmp_path / "civic_matching.sqlite", _populate)


# ---------------------------------------------------------------------------
# Fusion matching: VID5 generic vs VID503 e6::e20, exons, transcripts, offsets
# ---------------------------------------------------------------------------


def test_vid5_generic_never_exact_fusion_exon_even_when_exemplar_coords_match(
    matching_index: Path,
):
    """VID5 carries exemplar exon 13/20 coords, but its variant name is generic 'Fusion'."""
    with CivicSnapshotIndex(matching_index) as idx:
        res = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon=13,
                three_prime_exon=20,
                five_prime_transcript="ENST00000318522.5",
                three_prime_transcript="ENST00000389048.3",
                five_prime_exon_offset=0,
                three_prime_exon_offset=0,
            ),
        )
    assert res.matcher_version == MATCHER_VERSION
    by_vid = {m.variant_id: m for m in res.matches}

    # VID5 MUST be exact_fusion_pair (NOT exact_fusion_exon) and never C3-eligible
    m_vid5 = by_vid[5]
    assert m_vid5.match_tier == "exact_fusion_pair"
    assert m_vid5.is_exon_specific_variant is False
    assert m_vid5.junction_exon_eligible is False

    # VID503 (e6::e20) conflicts with input e13::e20 -> discordant_exon, C3-ineligible
    m_vid503 = by_vid[503]
    assert m_vid503.match_tier == "discordant_exon"
    assert m_vid503.exon_compatibility == "incompatible"
    assert m_vid503.junction_exon_eligible is False
    assert m_vid503.somatic_scoring_eligible is False
    assert "discordant_exon" in m_vid503.ineligibility_reasons


def test_vid503_exact_fusion_exon_matching_exons_transcript_family_and_zero_offsets(
    matching_index: Path,
):
    """VID503 qualifies for exact_fusion_exon with compatible exons, transcript families & offsets."""
    with CivicSnapshotIndex(matching_index) as idx:
        res = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon=6,
                three_prime_exon=20,
                # Different minor version (.10 vs .5, .9 vs .3): same transcript family
                five_prime_transcript="ENST00000318522.10",
                three_prime_transcript="ENST00000389048.9",
                five_prime_exon_offset=0,
                three_prime_exon_offset=0,
            ),
        )
    by_vid = {m.variant_id: m for m in res.matches}

    m_vid503 = by_vid[503]
    assert m_vid503.match_tier == "exact_fusion_exon"
    assert m_vid503.junction_exon_eligible is True
    assert m_vid503.exon_compatibility == "compatible"
    assert m_vid503.transcript_compatibility == "compatible"
    assert m_vid503.offset_compatibility == "compatible"
    assert m_vid503.matched_partner_sides == (
        PartnerSideMatch("EML4", "five_prime", "five_prime"),
        PartnerSideMatch("ALK", "three_prime", "three_prime"),
    )
    assert m_vid503.evidence_ids == (5031,)

    # VID5 stays generic exact_fusion_pair, ranked behind exact_fusion_exon
    assert by_vid[5].match_tier == "exact_fusion_pair"
    assert res.matches[0].variant_id == 503
    assert res.matches[1].variant_id == 5

    # VID504 (offsets -12 / +5) conflicts with input 0 / 0 -> discordant_exon
    m_vid504 = by_vid[504]
    assert m_vid504.match_tier == "discordant_exon"
    assert m_vid504.offset_compatibility == "incompatible"
    assert m_vid504.junction_exon_eligible is False

    # VID505 (no VICC / no structured offsets) has unknown offset -> never exact_fusion_exon
    m_vid505 = by_vid[505]
    assert m_vid505.match_tier == "exact_fusion_pair"
    assert m_vid505.offset_compatibility == "unknown"
    assert m_vid505.junction_exon_eligible is False


def test_vid504_matching_nonzero_offsets_and_differing_offsets(matching_index: Path):
    """Non-zero offsets match when signed value/direction agrees, and conflict when differing."""
    with CivicSnapshotIndex(matching_index) as idx:
        matched = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon="e6",
                three_prime_exon="e20",
                five_prime_transcript="ENST00000318522.5",
                three_prime_transcript="ENST00000389048.3",
                five_prime_exon_offset="12",
                five_prime_exon_offset_direction="negative",
                three_prime_exon_offset="+5",
            ),
        )
        m_504 = {m.variant_id: m for m in matched.matches}[504]
        assert m_504.match_tier == "exact_fusion_exon"
        assert m_504.offset_compatibility == "compatible"
        assert m_504.junction_exon_eligible is True

        # Wrong offset direction (+12 instead of -12) -> incompatible -> discordant_exon
        wrong_dir = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon=6,
                three_prime_exon=20,
                five_prime_transcript="ENST00000318522.5",
                three_prime_transcript="ENST00000389048.3",
                five_prime_exon_offset="12",
                five_prime_exon_offset_direction="positive",
                three_prime_exon_offset=5,
            ),
        )
        m_504_wrong = {m.variant_id: m for m in wrong_dir.matches}[504]
        assert m_504_wrong.match_tier == "discordant_exon"
        assert m_504_wrong.offset_compatibility == "incompatible"
        assert m_504_wrong.junction_exon_eligible is False


def test_missing_exons_transcript_or_offsets_are_unknown_never_compatible(
    matching_index: Path,
):
    """Missing exon, missing transcript, incompatible transcript, or unknown offset never qualifies for exact_fusion_exon."""
    with CivicSnapshotIndex(matching_index) as idx:
        # 1. Missing exons
        r_no_exon = match_fusion(
            idx,
            FusionMatchQuery(five_prime_partner="EML4", three_prime_partner="ALK"),
        )
        by_vid = {m.variant_id: m for m in r_no_exon.matches}
        assert by_vid[5].match_tier == "exact_fusion_pair"
        assert by_vid[503].match_tier == "exact_fusion_pair"
        assert by_vid[503].exon_compatibility == "unknown"
        assert by_vid[503].transcript_compatibility == "unknown"
        assert by_vid[503].offset_compatibility == "unknown"
        assert by_vid[503].junction_exon_eligible is False

        # 2. Missing transcript (even with matching exons & offsets)
        r_no_tx = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon=6,
                three_prime_exon=20,
                five_prime_exon_offset=0,
                three_prime_exon_offset=0,
            ),
        )
        m_503_no_tx = {m.variant_id: m for m in r_no_tx.matches}[503]
        assert m_503_no_tx.match_tier == "exact_fusion_pair"
        assert m_503_no_tx.exon_compatibility == "compatible"
        assert m_503_no_tx.transcript_compatibility == "unknown"
        assert m_503_no_tx.junction_exon_eligible is False

        # 3. Incompatible transcript family -> discordant_exon
        r_bad_tx = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon=6,
                three_prime_exon=20,
                five_prime_transcript="ENST00000999999.1",
                three_prime_transcript="ENST00000389048.3",
                five_prime_exon_offset=0,
                three_prime_exon_offset=0,
            ),
        )
        m_503_bad_tx = {m.variant_id: m for m in r_bad_tx.matches}[503]
        assert m_503_bad_tx.match_tier == "discordant_exon"
        assert m_503_bad_tx.transcript_compatibility == "incompatible"
        assert m_503_bad_tx.junction_exon_eligible is False

        # 4. Missing/unknown input offset (None or unsigned string without direction)
        r_no_off = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon=6,
                three_prime_exon=20,
                five_prime_transcript="ENST00000318522.5",
                three_prime_transcript="ENST00000389048.3",
            ),
        )
        m_503_no_off = {m.variant_id: m for m in r_no_off.matches}[503]
        assert m_503_no_off.match_tier == "exact_fusion_pair"
        assert m_503_no_off.offset_compatibility == "unknown"
        assert m_503_no_off.junction_exon_eligible is False

        r_ambig_off = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon=6,
                three_prime_exon=20,
                five_prime_transcript="ENST00000318522.5",
                three_prime_transcript="ENST00000389048.3",
                five_prime_exon_offset="12",  # unsigned string without direction -> unknown
                three_prime_exon_offset=0,
            ),
        )
        m_503_ambig = {m.variant_id: m for m in r_ambig_off.matches}[503]
        assert m_503_ambig.match_tier == "exact_fusion_pair"
        assert m_503_ambig.offset_compatibility == "unknown"
        assert m_503_ambig.junction_exon_eligible is False


def test_internal_civic_name_vs_exon_inconsistency_takes_conservative_match(tmp_path: Path):
    """Mirrors real VID4881 (VPS18::NTRK3 e4::e1 with three_prime_start_exon='2'): never exact_fusion_exon."""

    def _populate(conn: sqlite3.Connection) -> None:
        _insert_mp_and_variant(
            conn,
            mp_id=5039,
            mp_name="VPS18::NTRK3 e4::e1",
            variant_id=4881,
            feature_name="VPS18::NTRK3",
            variant="e4::e1",
            five_partner="VPS18",
            three_partner="NTRK3",
            vicc_name="ENST00000220509.5(VPS18):e.4::ENST00000360948.2(NTRK3):e.1",
            five_tx="ENST00000220509.5",
            five_exon="4",
            three_tx="ENST00000394480.2",
            three_exon="2",
        )
        _insert_eid(conn, eid=9001, mp_id=5039, mp_name="VPS18::NTRK3 e4::e1")

    db = _make_synthetic_db(tmp_path / "inconsistent.sqlite", _populate)
    with CivicSnapshotIndex(db) as idx:
        for three_exon in (1, 2):
            res = match_fusion(
                idx,
                FusionMatchQuery(
                    five_prime_partner="VPS18",
                    three_prime_partner="NTRK3",
                    five_prime_exon=4,
                    three_prime_exon=three_exon,
                    five_prime_transcript="ENST00000220509.5",
                    three_prime_transcript="ENST00000360948.2",
                    five_prime_exon_offset=0,
                    three_prime_exon_offset=0,
                ),
            )
            assert len(res.matches) == 1
            m = res.matches[0]
            assert m.match_tier == "exact_fusion_pair"
            assert m.exon_compatibility == "unknown"
            assert m.transcript_compatibility == "unknown"
            assert m.junction_exon_eligible is False


# ---------------------------------------------------------------------------
# Reverse order, partner-agnostic, and alternate-partner isolation
# ---------------------------------------------------------------------------


def test_reverse_order_is_never_exact_and_surfaced_distinguishably(matching_index: Path):
    """CIViC ALK::EML4 for input EML4::ALK is tagged reverse_order_fusion, never exact."""
    with CivicSnapshotIndex(matching_index) as idx:
        res = match_fusion(
            idx,
            FusionMatchQuery(five_prime_partner="EML4", three_prime_partner="ALK"),
        )
    by_vid = {m.variant_id: m for m in res.matches}
    rev = by_vid[506]
    assert rev.match_tier == "reverse_order_fusion"
    assert rev.match_tier not in {"exact_fusion_exon", "exact_fusion_pair"}
    assert rev.junction_exon_eligible is False
    assert rev.somatic_scoring_eligible is False
    assert "reverse_order" in rev.ineligibility_reasons
    assert rev.matched_partner_sides == (
        PartnerSideMatch("EML4", "five_prime", "three_prime"),
        PartnerSideMatch("ALK", "three_prime", "five_prime"),
    )
    assert all(not side.same_side for side in rev.matched_partner_sides)


def test_partner_agnostic_correct_side_accepted_and_wrong_side_rejected(matching_index: Path):
    """v::ALK, v::FOSB (AID212), ZFTA::v (AID87), BCR::v match ONLY on the same side."""
    with CivicSnapshotIndex(matching_index) as idx:
        # 1. v::ALK matches 3' ALK (NOVEL::ALK) and is rejected for 5' ALK (ALK::NOVEL)
        r_3alk = match_fusion(idx, FusionMatchQuery("NOVEL", "ALK"))
        assert {m.variant_id: m.match_tier for m in r_3alk.matches}[499] == "partner_agnostic_fusion"
        m_valk = {m.variant_id: m for m in r_3alk.matches}[499]
        assert m_valk.matched_partner_sides == (PartnerSideMatch("ALK", "three_prime", "three_prime"),)

        r_5alk = match_fusion(idx, FusionMatchQuery("ALK", "NOVEL"))
        assert 499 not in {m.variant_id for m in r_5alk.matches}

        # 2. v::FOSB (MP5889 -> AID212, flagged) matches SERPINE1::FOSB, rejected for FOSB::WWTR1
        r_3fosb = match_fusion(idx, FusionMatchQuery("SERPINE1", "FOSB"))
        by_vid = {m.variant_id: m for m in r_3fosb.matches}
        assert by_vid[5427].match_tier == "partner_agnostic_fusion"
        assert by_vid[5427].assertion_ids == (212,)
        assert by_vid[5427].assertions[0].is_flagged is True
        assert by_vid[5427].assertions[0].somatic_scoring_eligible is False
        assert "flagged" in by_vid[5427].assertions[0].ineligibility_reasons

        r_5fosb = match_fusion(idx, FusionMatchQuery("FOSB", "WWTR1"))
        assert 5427 not in {m.variant_id for m in r_5fosb.matches}

        # 3. ZFTA::v (MP4566 -> AID87) matches ZFTA::RELA, rejected for MN1::ZFTA
        r_5zfta = match_fusion(idx, FusionMatchQuery("ZFTA", "RELA"))
        by_vid_z = {m.variant_id: m for m in r_5zfta.matches}
        assert by_vid_z[4537].match_tier == "partner_agnostic_fusion"
        assert by_vid_z[4537].assertion_ids == (87,)
        assert by_vid_z[4537].assertions[0].somatic_scoring_eligible is True
        assert by_vid_z[4537].matched_partner_sides == (
            PartnerSideMatch("ZFTA", "five_prime", "five_prime"),
        )

        r_3zfta = match_fusion(idx, FusionMatchQuery("MN1", "ZFTA"))
        assert 4537 not in {m.variant_id for m in r_3zfta.matches}

        # 4. BCR::v matches BCR::ABL1, rejected for ABL1::BCR
        r_5bcr = match_fusion(idx, FusionMatchQuery("BCR", "ABL1"))
        assert {m.variant_id: m.match_tier for m in r_5bcr.matches}[6100] == "partner_agnostic_fusion"
        r_3bcr = match_fusion(idx, FusionMatchQuery("ABL1", "BCR"))
        assert 6100 not in {m.variant_id for m in r_3bcr.matches}


def test_aid87_and_aid212_reachable_from_pr1_fixture_snapshot(tmp_path: Path):
    """End-to-end check on PR 1's fixture TSVs: AID87 (ZFTA::v) and AID212 (v::FOSB)."""
    db = tmp_path / "pr1_fixture.sqlite"
    build_snapshot(
        pinned_manifest_path=FIXTURE_MANIFEST,
        source_dir=FIXTURE_DIR,
        output_db=db,
        output_manifest=tmp_path / "pr1_fixture.manifest.json",
        download=False,
    )
    with CivicSnapshotIndex(db) as idx:
        zfta_res = match_fusion(
            idx,
            FusionMatchQuery(
                "ZFTA",
                "RELA",
                tumor_type="supratentorial ependymoma, ZFTA fusion-positive",
            ),
        )
        assert len(zfta_res.matches) == 1
        m_zfta = zfta_res.matches[0]
        assert m_zfta.molecular_profile_id == 4566
        assert m_zfta.match_tier == "partner_agnostic_fusion"
        assert m_zfta.assertion_ids == (87,)
        assert m_zfta.assertions[0].disease_match is not None
        assert m_zfta.assertions[0].disease_match.match_class == "exact"
        assert m_zfta.assertions[0].doid == "0081252"

        fosb_res = match_fusion(idx, FusionMatchQuery("SERPINE1", "FOSB", tumor_type="cancer"))
        assert len(fosb_res.matches) == 1
        m_fosb = fosb_res.matches[0]
        assert m_fosb.molecular_profile_id == 5889
        assert m_fosb.match_tier == "partner_agnostic_fusion"
        assert m_fosb.assertion_ids == (212,)
        assert m_fosb.assertions[0].is_flagged is True
        assert m_fosb.assertions[0].somatic_scoring_eligible is False
        assert m_fosb.assertions[0].disease_match is not None
        assert m_fosb.assertions[0].disease_match.match_class == "unresolved"


def test_alternate_partner_matches_record_sides_and_never_become_exact_pair(
    matching_index: Path,
):
    """Alternate-partner fusions record input_side & civic_side and never become exact tiers."""
    with CivicSnapshotIndex(matching_index) as idx:
        res = match_fusion(idx, FusionMatchQuery("EML4", "ALK"))
        z_res = match_fusion(idx, FusionMatchQuery("ZFTA", "RELA"))
    by_vid = {m.variant_id: m for m in res.matches}

    # KIF5B::ALK shares ALK on 3' -> 3'
    m_kif = by_vid[7001]
    assert m_kif.match_tier == "partner_other_fusion"
    assert m_kif.matched_partner_sides == (PartnerSideMatch("ALK", "three_prime", "three_prime"),)
    assert m_kif.matched_partner_sides[0].same_side is True

    # EML4::NTRK3 shares EML4 on 5' -> 5'
    m_ntrk = by_vid[7002]
    assert m_ntrk.match_tier == "partner_other_fusion"
    assert m_ntrk.matched_partner_sides == (PartnerSideMatch("EML4", "five_prime", "five_prime"),)

    # ALK::PTPN3 shares ALK on input 3' vs CIViC 5' (opposite side!)
    m_ptpn = by_vid[7003]
    assert m_ptpn.match_tier == "partner_other_fusion"
    assert m_ptpn.matched_partner_sides == (PartnerSideMatch("ALK", "three_prime", "five_prime"),)
    assert m_ptpn.matched_partner_sides[0].same_side is False

    # MN1::ZFTA for input ZFTA::RELA shares ZFTA on input 5' vs CIViC 3'
    m_mn1 = {m.variant_id: m for m in z_res.matches}[7004]
    assert m_mn1.match_tier == "partner_other_fusion"
    assert m_mn1.matched_partner_sides == (PartnerSideMatch("ZFTA", "five_prime", "three_prime"),)


# ---------------------------------------------------------------------------
# §2.1 Exclusions & HGNC alias input
# ---------------------------------------------------------------------------


def test_all_section_2_1_exclusions_and_ineligibility_markers(tmp_path: Path):
    """Verify every §2.1 exclusion (dropped vs retained-ineligible for scoring)."""

    def _populate(conn: sqlite3.Connection) -> None:
        # 1. Valid somatic fusion (retained & scoring-eligible)
        _insert_mp_and_variant(
            conn,
            mp_id=100,
            mp_name="EML4::ALK Fusion",
            variant_id=100,
            feature_name="EML4::ALK",
            variant="Fusion",
            five_partner="EML4",
            three_partner="ALK",
        )
        _insert_eid(conn, eid=1001, mp_id=100, mp_name="EML4::ALK Fusion", evidence_status="accepted")
        # Unaccepted EID on same MP -> dropped defensively
        _insert_eid(conn, eid=1002, mp_id=100, mp_name="EML4::ALK Fusion", evidence_status="submitted")
        # Rare Germline EID -> retained for display, marked ineligible for somatic scoring
        _insert_eid(
            conn,
            eid=1003,
            mp_id=100,
            mp_name="EML4::ALK Fusion",
            variant_origin="Rare Germline",
        )
        # PREDISPOSING EID -> retained for display, marked ineligible for somatic scoring
        _insert_eid(
            conn,
            eid=1004,
            mp_id=100,
            mp_name="EML4::ALK Fusion",
            evidence_type="Predisposing",
        )
        # Flagged EID -> retained for display, marked ineligible for somatic scoring
        _insert_eid(
            conn,
            eid=1005,
            mp_id=100,
            mp_name="EML4::ALK Fusion",
            is_flagged=True,
        )
        # PREDISPOSING Assertion -> retained for display, marked ineligible
        _insert_assertion(
            conn,
            aid=1006,
            mp_id=100,
            mp_name="EML4::ALK Fusion",
            assertion_type="Predisposing",
        )

        # 2. MP whose ONLY EID is status != accepted -> excluded completely
        _insert_mp_and_variant(
            conn,
            mp_id=101,
            mp_name="EML4::ALK Fusion (unaccepted)",
            variant_id=101,
            feature_name="EML4::ALK",
            variant="Fusion",
            five_partner="EML4",
            three_partner="ALK",
        )
        _insert_eid(conn, eid=1011, mp_id=101, mp_name="EML4::ALK Fusion", evidence_status="rejected")

        # 3. MP failing simple-MP back-reference check (e.g. NOT EML4::ALK Fusion) -> excluded
        _insert_mp_and_variant(
            conn,
            mp_id=102,
            mp_name="NOT EML4::ALK Fusion",
            variant_id=102,
            feature_name="EML4::ALK",
            variant="Fusion",
            single_variant_mp_id=100,  # mismatch!
            five_partner="EML4",
            three_partner="ALK",
        )
        _insert_eid(conn, eid=1021, mp_id=102, mp_name="NOT EML4::ALK Fusion")

        # 4. Non-fusion Gene profiles & categorical gene-class profiles -> excluded
        for vid, vname in (
            (103, "Mutation"),
            (104, "Loss-of-function"),
            (105, "Overexpression"),
            (106, "Wildtype"),
        ):
            _insert_mp_and_variant(
                conn,
                mp_id=vid,
                mp_name=f"ALK {vname}",
                variant_id=vid,
                feature_type="Gene",
                feature_name="ALK",
                variant=vname,
                five_status=None,
                five_partner=None,
                three_status=None,
                three_partner=None,
            )
            _insert_eid(conn, eid=vid * 10, mp_id=vid, mp_name=f"ALK {vname}")

        # 5. Expression / Wildtype / Categorical variant name on a Fusion feature -> excluded
        for vid, vname in ((107, "Expression"), (108, "Wildtype"), (109, "Loss-of-function")):
            _insert_mp_and_variant(
                conn,
                mp_id=vid,
                mp_name=f"EML4::ALK {vname}",
                variant_id=vid,
                feature_type="Fusion",
                feature_name="EML4::ALK",
                variant=vname,
                five_partner="EML4",
                three_partner="ALK",
            )
            _insert_eid(conn, eid=vid * 10, mp_id=vid, mp_name=f"EML4::ALK {vname}")

        # 6. Flagged variant/MP -> retained for display, marked somatic_scoring_eligible=False
        _insert_mp_and_variant(
            conn,
            mp_id=110,
            mp_name="EML4::ALK e6::e20 (flagged)",
            variant_id=110,
            feature_name="EML4::ALK",
            variant="e6::e20",
            five_partner="EML4",
            three_partner="ALK",
            vicc_name="ENST00000318522.5(EML4):e.6::ENST00000389048.3(ALK):e.20",
            five_tx="ENST00000318522.5",
            five_exon="6",
            three_tx="ENST00000389048.3",
            three_exon="20",
            variant_flagged=True,
        )
        _insert_eid(conn, eid=1101, mp_id=110, mp_name="EML4::ALK e6::e20 (flagged)")

    db = _make_synthetic_db(tmp_path / "exclusions.sqlite", _populate)
    with CivicSnapshotIndex(db) as idx:
        res = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner="EML4",
                three_prime_partner="ALK",
                five_prime_exon=6,
                three_prime_exon=20,
                five_prime_transcript="ENST00000318522.5",
                three_prime_transcript="ENST00000389048.3",
                five_prime_exon_offset=0,
                three_prime_exon_offset=0,
            ),
        )

    matched_mps = {m.molecular_profile_id: m for m in res.matches}
    # Only MP 100 and MP 110 survive; 101..109 are hard-excluded
    assert set(matched_mps) == {100, 110}

    m100 = matched_mps[100]
    eids_by_id = {e.evidence_id: e for e in m100.evidence_items}
    assert 1002 not in eids_by_id  # status=submitted dropped
    assert eids_by_id[1001].somatic_scoring_eligible is True
    assert eids_by_id[1003].somatic_scoring_eligible is False
    assert "germline_origin" in eids_by_id[1003].ineligibility_reasons
    assert eids_by_id[1004].somatic_scoring_eligible is False
    assert "predisposing" in eids_by_id[1004].ineligibility_reasons
    assert eids_by_id[1005].somatic_scoring_eligible is False
    assert eids_by_id[1005].is_flagged is True
    assert "flagged" in eids_by_id[1005].ineligibility_reasons
    assert m100.assertions[0].assertion_id == 1006
    assert m100.assertions[0].somatic_scoring_eligible is False
    assert "predisposing" in m100.assertions[0].ineligibility_reasons

    # Flagged MP 110 is displayed (not silently lost), but marked ineligible for scoring & C3
    m110 = matched_mps[110]
    assert m110.match_tier == "exact_fusion_exon"
    assert m110.is_flagged is True
    assert m110.somatic_scoring_eligible is False
    assert m110.junction_exon_eligible is False
    assert "flagged" in m110.ineligibility_reasons
    assert m110.evidence_items[0].is_flagged is True
    assert m110.evidence_items[0].somatic_scoring_eligible is False


def test_hgnc_alias_input_canonicalization(matching_index: Path):
    """HGNC alias/prev_symbol input canonicalizes via ResolvedGene and resolved_genes map."""
    zfta_resolved = ResolvedGene(
        input_symbol="C11orf95",
        canonical_symbol="ZFTA",
        hgnc_id="HGNC:28449",
        alias_symbols=[],
        prev_symbols=["C11orf95"],
        resolved=True,
    )
    rela_resolved = ResolvedGene(
        input_symbol="NFKB3",
        canonical_symbol="RELA",
        hgnc_id="HGNC:9955",
        alias_symbols=["NFKB3", "p65"],
        prev_symbols=[],
        resolved=True,
    )
    with CivicSnapshotIndex(matching_index) as idx:
        # Passing ResolvedGene objects directly
        res = match_fusion(
            idx,
            FusionMatchQuery(
                five_prime_partner=zfta_resolved,
                three_prime_partner=rela_resolved,
            ),
        )
        assert res.query_five_prime_partner == "ZFTA"
        assert res.query_three_prime_partner == "RELA"
        assert any(
            m.variant_id == 4537 and m.match_tier == "partner_agnostic_fusion"
            for m in res.matches
        )

        # Passing raw alias strings + resolved_genes mapping
        res_map = match_fusion(
            idx,
            FusionMatchQuery(five_prime_partner="C11orf95", three_prime_partner="NFKB3"),
            resolved_genes={"C11orf95": zfta_resolved, "NFKB3": rela_resolved},
        )
        assert res_map == res

        # Passing raw alias strings + gene_resolver callback
        res_cb = match_fusion(
            idx,
            FusionMatchQuery(five_prime_partner="C11orf95", three_prime_partner="NFKB3"),
            gene_resolver=lambda s: {"C11ORF95": zfta_resolved, "NFKB3": rela_resolved}.get(s),
        )
        assert res_cb == res


# ---------------------------------------------------------------------------
# Disease matching (§2.2): all 6 classes, LUAD/NSCLC, leading zeros, DAG, cycle
# ---------------------------------------------------------------------------


def test_disease_matching_all_six_classes_and_luad_nsclc_both_directions(
    matching_index: Path,
):
    """Test exact, ancestor, descendant, pan_cancer, other, unresolved + LUAD/NSCLC."""
    with CivicSnapshotIndex(matching_index) as idx:
        matcher = CivicMatcher(idx)

        # exact
        d_exact = matcher.classify_disease("colorectal cancer", "9256")
        assert d_exact.match_class == "exact"
        assert d_exact.input_doid == "9256"
        assert d_exact.civic_doid == "9256"

        # LUAD (3910) input vs NSCLC (3908) CIViC -> CIViC is broader ancestor
        d_anc = matcher.classify_disease("LUAD", "3908")
        assert d_anc.match_class == "ancestor"
        assert d_anc.input_doid == "3910"
        assert d_anc.civic_doid == "3908"

        # NSCLC (3908) input vs LUAD (3910) CIViC -> CIViC is narrower descendant
        d_desc = matcher.classify_disease("NSCLC", "3910")
        assert d_desc.match_class == "descendant"
        assert d_desc.input_doid == "3908"
        assert d_desc.civic_doid == "3910"

        # pan_cancer takes precedence over ancestor for root terms 162 and 14566
        assert PAN_CANCER_DOIDS == frozenset({"162", "14566"})
        d_pan_162 = matcher.classify_disease("lung adenocarcinoma", "162")
        assert d_pan_162.match_class == "pan_cancer"
        d_pan_14566 = matcher.classify_disease("LUAD", "14566")
        assert d_pan_14566.match_class == "pan_cancer"

        # other (distinct non-hierarchical DOIDs)
        d_other = matcher.classify_disease("LUAD", "9256")
        assert d_other.match_class == "other"

        # unresolved (unmapped text, ambiguous text, empty text, missing CIViC DOID)
        d_unmapped = matcher.classify_disease("mystery carcinoma xyz", "3910")
        assert d_unmapped.match_class == "unresolved"
        assert d_unmapped.input_doid is None

        d_ambig = matcher.classify_disease("shared syn", "5001")
        assert d_ambig.match_class == "unresolved"
        assert d_ambig.input_doid is None

        d_empty = matcher.classify_disease("", "3910")
        assert d_empty.match_class == "unresolved"

        d_no_civic = matcher.classify_disease("LUAD", None)
        assert d_no_civic.match_class == "unresolved"


def test_disease_matching_leading_zero_doid_multi_parent_cycle_and_missing_term(
    matching_index: Path,
):
    """Leading zeros preserved; multi-parent DAG, cycles, missing & deprecated terms safe."""
    assert normalize_doid_id("DOID:0080522") == "0080522"
    assert normalize_doid_id("0080522") == "0080522"

    with CivicSnapshotIndex(matching_index) as idx:
        # Leading-zero DOID exact + en-dash normalization
        r_lz = match_disease(idx, "anaplastic thyroid carcinoma", "0080522")
        assert r_lz.match_class == "exact"
        assert r_lz.input_doid == "0080522"
        assert r_lz.civic_doid == "0080522"

        r_dash = match_disease(
            idx,
            "supratentorial ependymoma, ZFTA fusion-positive",
            "DOID:0081252",
        )
        assert r_dash.match_class == "exact"
        assert r_dash.input_doid == "0081252"

        # Multi-parent DAG: LUAD (3910) is a child of BOTH 3908 (NSCLC) and 299 (adenocarcinoma)
        assert match_disease(idx, "LUAD", "3908").match_class == "ancestor"
        assert match_disease(idx, "LUAD", "299").match_class == "ancestor"
        assert match_disease(idx, "adenocarcinoma", "3910").match_class == "descendant"

        # Cycle safety: 6001 <-> 6002, 6003 -> 6001
        # Direct mutual cycle terminates and returns conservative unresolved
        r_mutual_cycle = match_disease(idx, "DOID:6001", "6002")
        assert r_mutual_cycle.match_class == "unresolved"
        # Ancestor into cycle terminates cleanly
        assert match_disease(idx, "DOID:6003", "6001").match_class == "ancestor"
        assert match_disease(idx, "DOID:6003", "6002").match_class == "ancestor"
        # Unrelated node against cyclic graph terminates cleanly
        assert match_disease(idx, "DOID:6003", "9256").match_class == "other"

        # Missing term (even when input == civic) -> unresolved, never exact
        assert match_disease(idx, "DOID:9999999", "9999999").match_class == "unresolved"
        assert match_disease(idx, "LUAD", "9999999").match_class == "unresolved"

        # Deprecated term -> unresolved
        assert match_disease(idx, "DOID:7777", "7777").match_class == "unresolved"
        assert match_disease(idx, "old cancer", "7777").match_class == "unresolved"


def test_doid_ontology_handles_self_loop_without_hanging():
    """Self-loop edge (A is_a A) terminates cleanly."""
    ont = DoidOntology(
        terms=[
            DoidTermRow("100", "alpha", False, ()),
            DoidTermRow("200", "beta", False, ()),
        ],
        edges=[("100", "100"), ("200", "100")],
    )
    assert ont.classify("DOID:100", "100").match_class == "exact"
    assert ont.classify("DOID:200", "100").match_class == "ancestor"
    assert ont.classify("DOID:100", "200").match_class == "descendant"


# ---------------------------------------------------------------------------
# Deterministic ordering & default-off import isolation
# ---------------------------------------------------------------------------


def test_deterministic_ordering_independent_of_insert_order(tmp_path: Path):
    """Identical results in identical order regardless of DB row insertion order."""
    specs = [
        dict(mp_id=5060, mp_name="ALK::EML4 Fusion", variant_id=506, feature_name="ALK::EML4", variant="Fusion", five_partner="ALK", three_partner="EML4"),
        dict(mp_id=7002, mp_name="EML4::NTRK3 Fusion", variant_id=7002, feature_name="EML4::NTRK3", variant="Fusion", five_partner="EML4", three_partner="NTRK3"),
        dict(mp_id=7001, mp_name="KIF5B::ALK Fusion", variant_id=7001, feature_name="KIF5B::ALK", variant="Fusion", five_partner="KIF5B", three_partner="ALK"),
        dict(mp_id=495, mp_name="v::ALK Fusion", variant_id=499, feature_name="v::ALK", variant="Fusion", five_status="MULTIPLE", five_partner=None, three_status="KNOWN", three_partner="ALK"),
        dict(mp_id=500, mp_name="EML4::ALK e20::e20", variant_id=500, feature_name="EML4::ALK", variant="e20::e20", five_partner="EML4", three_partner="ALK", vicc_name="ENST00000318522.5(EML4):e.20::ENST00000389048.3(ALK):e.20", five_tx="ENST00000318522.5", five_exon="20", three_tx="ENST00000389048.3", three_exon="20"),
        dict(mp_id=5, mp_name="EML4::ALK Fusion", variant_id=5, feature_name="EML4::ALK", variant="Fusion", five_partner="EML4", three_partner="ALK"),
        dict(mp_id=499, mp_name="EML4::ALK e6::e20", variant_id=503, feature_name="EML4::ALK", variant="e6::e20", five_partner="EML4", three_partner="ALK", vicc_name="ENST00000318522.5(EML4):e.6::ENST00000389048.3(ALK):e.20", five_tx="ENST00000318522.5", five_exon="6", three_tx="ENST00000389048.3", three_exon="20"),
    ]

    def _build(name: str, ordered_specs: list[dict[str, Any]]) -> Path:
        def _pop(conn: sqlite3.Connection) -> None:
            for idx_i, sp in enumerate(ordered_specs, start=1):
                _insert_mp_and_variant(conn, **sp)
                _insert_eid(conn, eid=idx_i * 100 + sp["mp_id"], mp_id=sp["mp_id"], mp_name=sp["mp_name"])
        return _make_synthetic_db(tmp_path / name, _pop)

    db_fwd = _build("fwd.sqlite", specs)
    db_rev = _build("rev.sqlite", list(reversed(specs)))

    query = FusionMatchQuery(
        five_prime_partner="EML4",
        three_prime_partner="ALK",
        five_prime_exon=6,
        three_prime_exon=20,
        five_prime_transcript="ENST00000318522.5",
        three_prime_transcript="ENST00000389048.3",
        five_prime_exon_offset=0,
        three_prime_exon_offset=0,
    )
    with CivicSnapshotIndex(db_fwd) as i1, CivicSnapshotIndex(db_rev) as i2:
        r1 = match_fusion(i1, query)
        r2 = match_fusion(i2, query)

    order1 = [(m.match_tier, m.molecular_profile_id, m.variant_id) for m in r1.matches]
    order2 = [(m.match_tier, m.molecular_profile_id, m.variant_id) for m in r2.matches]
    assert order1 == order2 == [
        ("exact_fusion_exon", 499, 503),
        ("exact_fusion_pair", 5, 5),
        ("discordant_exon", 500, 500),
        ("partner_agnostic_fusion", 495, 499),
        ("partner_other_fusion", 7001, 7001),
        ("partner_other_fusion", 7002, 7002),
        ("reverse_order_fusion", 5060, 506),
    ]


def test_app_does_not_import_civic_matcher_by_default():
    """Nothing in src/ imports src.pipeline.civic, and importing src.main does not load it."""
    src_dir = REPO_ROOT / "src"
    importers: list[str] = []
    for py_file in src_dir.rglob("*.py"):
        if py_file.name == "civic.py":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                a.name == "src.pipeline.civic" or a.name.endswith(".civic") for a in node.names
            ):
                importers.append(str(py_file.relative_to(REPO_ROOT)))
            elif isinstance(node, ast.ImportFrom) and (
                (node.module and (node.module == "src.pipeline.civic" or node.module.endswith(".civic")))
                or any(a.name == "civic" for a in node.names)
            ):
                importers.append(str(py_file.relative_to(REPO_ROOT)))
    assert importers == [], f"Unexpected src.pipeline.civic imports in PR 2: {importers}"

    # Verify importing src.main in a fresh interpreter does not load civic or civic_index
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, src.main; "
                "assert 'src.pipeline.civic' not in sys.modules; "
                "assert 'src.pipeline.civic_index' not in sys.modules"
            ),
        ],
        cwd=str(REPO_ROOT),
        env={**os.environ, "REDIS_URL": "redis://127.0.0.1:1/0"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_no_live_civic_calls_in_matcher():
    """civic.py must remain strictly offline with no live CIViC/HGNC API calls."""
    text = (REPO_ROOT / "src" / "pipeline" / "civic.py").read_text(encoding="utf-8").lower()
    assert "civicdb.org/api" not in text
    assert "/graphql" not in text
    assert "rest.genenames.org" not in text
    assert "httpx" not in text
    assert "urllib" not in text


# ---------------------------------------------------------------------------
# PR #207 round-1 review regression tests
# ---------------------------------------------------------------------------


def test_disease_name_vs_synonym_collision_is_unresolved_but_same_doid_resolves():
    """Name on one DOID colliding with synonym on another DOID must be unresolved.

    Mirrors real pinned DOID collisions such as 'sebaceous carcinoma' (4840 name
    vs 4839 synonym). A single DOID matched by both its own name and synonym
    still resolves cleanly.
    """
    ont = DoidOntology(
        terms=[
            DoidTermRow("162", "cancer", False, ()),
            DoidTermRow("4840", "sebaceous carcinoma", False, ("sebaceous carcinoma",)),
            DoidTermRow("4839", "sebaceous gland neoplasm", False, ("sebaceous carcinoma",)),
            DoidTermRow("9256", "colorectal cancer", False, ("colorectal cancer", "CRC")),
        ],
        edges=[("4840", "162"), ("4839", "162"), ("9256", "162")],
    )

    # Collision across two distinct active DOIDs (4840 name vs 4839 synonym) -> unresolved
    res_collision = ont.classify("sebaceous carcinoma", "4840")
    assert res_collision.match_class == "unresolved"
    assert res_collision.input_doid is None

    res_collision_other = ont.classify("sebaceous carcinoma", "4839")
    assert res_collision_other.match_class == "unresolved"
    assert res_collision_other.input_doid is None

    # Same DOID hit by both its own name and its own synonym -> still resolves as exact
    res_same = ont.classify("colorectal cancer", "9256")
    assert res_same.match_class == "exact"
    assert res_same.input_doid == "9256"


def test_input_alias_does_not_override_approved_civic_partner_with_or_without_resolver(
    matching_index: Path,
):
    """Input alias list must never rewrite CIViC's approved partner EML4 into OTHER."""
    other_with_eml4_alias = ResolvedGene(
        input_symbol="OTHER",
        canonical_symbol="OTHER",
        hgnc_id="HGNC:99999",
        alias_symbols=["EML4"],
        prev_symbols=[],
        resolved=True,
    )
    query = FusionMatchQuery(
        five_prime_partner=other_with_eml4_alias,
        three_prime_partner="ALK",
    )

    with CivicSnapshotIndex(matching_index) as idx:
        # With an identity gene_resolver (exact repro from review)
        res_with_resolver = match_fusion(idx, query, gene_resolver=lambda s: s)
        by_vid_res = {m.variant_id: m for m in res_with_resolver.matches}
        for vid in (5, 503, 504, 505):
            assert by_vid_res[vid].match_tier == "partner_other_fusion"
            assert by_vid_res[vid].matched_partner_sides == (
                PartnerSideMatch("ALK", "three_prime", "three_prime"),
            )

        # Without a gene_resolver (no-resolver case): still must NOT rewrite CIViC's EML4
        res_no_resolver = match_fusion(idx, query)
        by_vid_no_res = {m.variant_id: m for m in res_no_resolver.matches}
        for vid in (5, 503, 504, 505):
            assert by_vid_no_res[vid].match_tier == "partner_other_fusion"
            assert by_vid_no_res[vid].matched_partner_sides == (
                PartnerSideMatch("ALK", "three_prime", "three_prime"),
            )


def test_ambiguous_alias_and_homodimer_alk_alk_matching(matching_index: Path):
    """Ambiguous aliases never produce exact tiers; ALK::ALK handles same-gene partners safely."""
    g1 = ResolvedGene(
        input_symbol="EML4",
        canonical_symbol="EML4",
        hgnc_id="HGNC:1316",
        alias_symbols=["SHARED_ALIAS"],
        prev_symbols=[],
        resolved=True,
    )
    g2 = ResolvedGene(
        input_symbol="OTHER",
        canonical_symbol="OTHER",
        hgnc_id="HGNC:99999",
        alias_symbols=["SHARED_ALIAS"],
        prev_symbols=[],
        resolved=True,
    )

    with CivicSnapshotIndex(matching_index) as idx:
        # Ambiguous alias in resolved_genes must never produce an exact tier
        res_ambig = match_fusion(
            idx,
            FusionMatchQuery(five_prime_partner="SHARED_ALIAS", three_prime_partner="ALK"),
            resolved_genes={"EML4": g1, "OTHER": g2},
        )
        for m in res_ambig.matches:
            assert m.match_tier not in {"exact_fusion_exon", "exact_fusion_pair"}

        # Conflicting resolver vs resolved_genes for a partner must never produce an exact tier
        res_conflict = match_fusion(
            idx,
            FusionMatchQuery(five_prime_partner="CONFLICT", three_prime_partner="ALK"),
            resolved_genes={"CONFLICT": "EML4"},
            gene_resolver=lambda s: "OTHER" if s == "CONFLICT" else s,
        )
        for m in res_conflict.matches:
            assert m.match_tier not in {"exact_fusion_exon", "exact_fusion_pair"}

        # ALK::ALK: EML4::ALK is partner_other_fusion (never exact/reverse), v::ALK is partner_agnostic
        res_alk_alk = match_fusion(
            idx,
            FusionMatchQuery(five_prime_partner="ALK", three_prime_partner="ALK"),
        )
        by_vid = {m.variant_id: m for m in res_alk_alk.matches}
        assert by_vid[5].match_tier == "partner_other_fusion"
        assert by_vid[5].matched_partner_sides == (
            PartnerSideMatch("ALK", "five_prime", "three_prime"),
            PartnerSideMatch("ALK", "three_prime", "three_prime"),
        )
        assert by_vid[499].match_tier == "partner_agnostic_fusion"
        assert by_vid[499].matched_partner_sides == (
            PartnerSideMatch("ALK", "three_prime", "three_prime"),
        )
        assert all(m.match_tier != "reverse_order_fusion" for m in res_alk_alk.matches)


def test_junction_exon_eligible_requires_at_least_one_scoring_eligible_record(tmp_path: Path):
    """exact_fusion_exon with only flagged + predisposing records is display-only (not C3-eligible)."""

    def _populate(conn: sqlite3.Connection) -> None:
        # 1. Clean only -> somatic=True, junction=True
        _insert_mp_and_variant(
            conn,
            mp_id=901,
            mp_name="EML4::ALK e6::e20 (clean)",
            variant_id=901,
            feature_name="EML4::ALK",
            variant="e6::e20",
            five_partner="EML4",
            three_partner="ALK",
            vicc_name="ENST00000318522.5(EML4):e.6::ENST00000389048.3(ALK):e.20",
            five_tx="ENST00000318522.5",
            five_exon="6",
            three_tx="ENST00000389048.3",
            three_exon="20",
        )
        _insert_eid(conn, eid=9011, mp_id=901, mp_name="EML4::ALK e6::e20 (clean)")

        # 2. Clean + flagged + predisposing -> somatic=True, junction=True
        _insert_mp_and_variant(
            conn,
            mp_id=902,
            mp_name="EML4::ALK e6::e20 (mixed)",
            variant_id=902,
            feature_name="EML4::ALK",
            variant="e6::e20",
            five_partner="EML4",
            three_partner="ALK",
            vicc_name="ENST00000318522.5(EML4):e.6::ENST00000389048.3(ALK):e.20",
            five_tx="ENST00000318522.5",
            five_exon="6",
            three_tx="ENST00000389048.3",
            three_exon="20",
            eid_count=3,
        )
        _insert_eid(conn, eid=9021, mp_id=902, mp_name="EML4::ALK e6::e20 (mixed)")
        _insert_eid(conn, eid=9022, mp_id=902, mp_name="EML4::ALK e6::e20 (mixed)", is_flagged=True)
        _insert_eid(
            conn,
            eid=9023,
            mp_id=902,
            mp_name="EML4::ALK e6::e20 (mixed)",
            evidence_type="Predisposing",
        )

        # 3. Flagged + predisposing only -> structural tier preserved, somatic=False, junction=False
        _insert_mp_and_variant(
            conn,
            mp_id=903,
            mp_name="EML4::ALK e6::e20 (ineligible only)",
            variant_id=903,
            feature_name="EML4::ALK",
            variant="e6::e20",
            five_partner="EML4",
            three_partner="ALK",
            vicc_name="ENST00000318522.5(EML4):e.6::ENST00000389048.3(ALK):e.20",
            five_tx="ENST00000318522.5",
            five_exon="6",
            three_tx="ENST00000389048.3",
            three_exon="20",
            eid_count=2,
        )
        _insert_eid(
            conn,
            eid=9031,
            mp_id=903,
            mp_name="EML4::ALK e6::e20 (ineligible only)",
            is_flagged=True,
        )
        _insert_eid(
            conn,
            eid=9032,
            mp_id=903,
            mp_name="EML4::ALK e6::e20 (ineligible only)",
            evidence_type="Predisposing",
        )

    db = _make_synthetic_db(tmp_path / "junction_elig.sqlite", _populate)
    query = FusionMatchQuery(
        five_prime_partner="EML4",
        three_prime_partner="ALK",
        five_prime_exon=6,
        three_prime_exon=20,
        five_prime_transcript="ENST00000318522.5",
        three_prime_transcript="ENST00000389048.3",
        five_prime_exon_offset=0,
        three_prime_exon_offset=0,
    )
    with CivicSnapshotIndex(db) as idx:
        res = match_fusion(idx, query)
    by_mp = {m.molecular_profile_id: m for m in res.matches}

    assert by_mp[901].match_tier == "exact_fusion_exon"
    assert by_mp[901].somatic_scoring_eligible is True
    assert by_mp[901].junction_exon_eligible is True

    assert by_mp[902].match_tier == "exact_fusion_exon"
    assert by_mp[902].somatic_scoring_eligible is True
    assert by_mp[902].junction_exon_eligible is True

    assert by_mp[903].match_tier == "exact_fusion_exon"
    assert by_mp[903].somatic_scoring_eligible is False
    assert by_mp[903].junction_exon_eligible is False
    assert "no_scoring_eligible_records" in by_mp[903].ineligibility_reasons
