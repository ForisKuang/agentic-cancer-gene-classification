"""Read-only accessor for the compiled offline CIViC + DOID SQLite index.

This module opens the snapshot SQLite file strictly read-only (`mode=ro` +
`PRAGMA query_only = ON`) and exposes simple lookups by molecular profile,
variant, evidence item (EID), assertion (AID), and DOID term.

PR 1 intentionally keeps this module inert: nothing in the application imports
or opens the index yet, and `settings.civic_evidence_enabled` defaults to False.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import quote


@dataclass(frozen=True)
class CivicMolecularProfileRow:
    molecular_profile_id: int
    name: str
    summary: Optional[str]
    variant_id: int
    accepted_eid_count: int
    accepted_assertion_count: int
    evidence_score: Optional[float]
    aliases: Optional[str]
    last_review_date: Optional[str]
    is_flagged: bool
    molecular_profile_civic_url: Optional[str]


@dataclass(frozen=True)
class CivicVariantRow:
    variant_id: int
    molecular_profile_id: int
    variant_civic_url: Optional[str]
    feature_type: str
    feature_id: Optional[int]
    feature_name: Optional[str]
    feature_civic_url: Optional[str]
    feature_in_summary: bool
    feature_aliases: Optional[str]
    feature_description: Optional[str]
    variant: str
    variant_aliases: Optional[str]
    is_flagged: bool
    variant_types: Optional[str]
    single_variant_molecular_profile_id: int
    gene: Optional[str]
    entrez_id: Optional[str]
    five_prime_partner_status: Optional[str]
    five_prime_partner: Optional[str]
    three_prime_partner_status: Optional[str]
    three_prime_partner: Optional[str]
    vicc_compliant_name: Optional[str]
    five_prime_transcript: Optional[str]
    five_prime_end_exon: Optional[str]
    five_prime_exon_offset: Optional[str]
    five_prime_exon_offset_direction: Optional[str]
    three_prime_transcript: Optional[str]
    three_prime_start_exon: Optional[str]
    three_prime_exon_offset: Optional[str]
    three_prime_exon_offset_direction: Optional[str]
    iscn_name: Optional[str]
    last_review_date: Optional[str]


@dataclass(frozen=True)
class CivicEvidenceRow:
    evidence_id: int
    molecular_profile_id: int
    molecular_profile: str
    disease: Optional[str]
    doid: Optional[str]
    phenotypes: Optional[str]
    therapies: Optional[str]
    therapy_interaction_type: Optional[str]
    evidence_type: Optional[str]
    evidence_direction: Optional[str]
    evidence_level: Optional[str]
    significance: Optional[str]
    evidence_statement: Optional[str]
    citation_id: Optional[str]
    source_type: str
    pmid: Optional[str]
    asco_abstract_id: Optional[str]
    citation: Optional[str]
    nct_ids: Optional[str]
    rating: Optional[int]
    evidence_status: str
    variant_origin: Optional[str]
    last_review_date: Optional[str]
    evidence_civic_url: str
    molecular_profile_civic_url: Optional[str]
    is_flagged: bool


@dataclass(frozen=True)
class CivicAssertionRow:
    assertion_id: int
    molecular_profile_id: int
    molecular_profile: str
    disease: Optional[str]
    doid: Optional[str]
    phenotypes: Optional[str]
    therapies: Optional[str]
    assertion_type: Optional[str]
    assertion_direction: Optional[str]
    significance: Optional[str]
    acmg_codes: Optional[str]
    amp_category: Optional[str]
    clingen_codes: Optional[str]
    nccn_guideline: Optional[str]
    nccn_guideline_version: Optional[str]
    regulatory_approval: bool
    fda_companion_test: bool
    assertion_summary: Optional[str]
    assertion_description: Optional[str]
    last_review_date: Optional[str]
    assertion_civic_url: str
    molecular_profile_civic_url: Optional[str]
    is_flagged: bool


@dataclass(frozen=True)
class DoidTermRow:
    doid: str
    name: str
    deprecated: bool
    synonyms: tuple[str, ...]


class CivicSnapshotIndex:
    """Read-only connection wrapper over the compiled CIViC + DOID SQLite index."""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        if not self._path.is_file():
            raise FileNotFoundError(f"CIViC snapshot index not found: {self._path}")
        uri = f"file:{quote(str(self._path.resolve()))}?mode=ro"
        self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA query_only = ON")

    @property
    def path(self) -> Path:
        return self._path

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "CivicSnapshotIndex":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def get_metadata(self) -> dict[str, str]:
        rows = self._conn.execute("SELECT key, value FROM snapshot_meta").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    def get_molecular_profile(
        self, molecular_profile_id: int
    ) -> Optional[CivicMolecularProfileRow]:
        row = self._conn.execute(
            "SELECT * FROM molecular_profiles WHERE molecular_profile_id = ?",
            (molecular_profile_id,),
        ).fetchone()
        return _row_to_mp(row) if row is not None else None

    def get_variant(self, variant_id: int) -> Optional[CivicVariantRow]:
        row = self._conn.execute(
            "SELECT * FROM variants WHERE variant_id = ?",
            (variant_id,),
        ).fetchone()
        return _row_to_variant(row) if row is not None else None

    def get_variant_by_mp(self, molecular_profile_id: int) -> Optional[CivicVariantRow]:
        row = self._conn.execute(
            "SELECT * FROM variants WHERE molecular_profile_id = ?",
            (molecular_profile_id,),
        ).fetchone()
        return _row_to_variant(row) if row is not None else None

    def get_fusion_variants(
        self,
        five_prime_partner: Optional[str] = None,
        three_prime_partner: Optional[str] = None,
    ) -> list[CivicVariantRow]:
        clauses = ["LOWER(feature_type) = 'fusion'"]
        params: list[object] = []
        if five_prime_partner is not None:
            clauses.append("UPPER(five_prime_partner) = UPPER(?)")
            params.append(five_prime_partner)
        if three_prime_partner is not None:
            clauses.append("UPPER(three_prime_partner) = UPPER(?)")
            params.append(three_prime_partner)
        sql = f"SELECT * FROM variants WHERE {' AND '.join(clauses)} ORDER BY variant_id"
        rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_variant(r) for r in rows]

    def get_evidence_item(self, evidence_id: int) -> Optional[CivicEvidenceRow]:
        row = self._conn.execute(
            "SELECT * FROM accepted_eids WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()
        return _row_to_evidence(row) if row is not None else None

    def get_evidence_items_for_mp(
        self, molecular_profile_id: int
    ) -> list[CivicEvidenceRow]:
        rows = self._conn.execute(
            "SELECT * FROM accepted_eids WHERE molecular_profile_id = ? ORDER BY evidence_id",
            (molecular_profile_id,),
        ).fetchall()
        return [_row_to_evidence(r) for r in rows]

    def get_assertion(self, assertion_id: int) -> Optional[CivicAssertionRow]:
        row = self._conn.execute(
            "SELECT * FROM accepted_assertions WHERE assertion_id = ?",
            (assertion_id,),
        ).fetchone()
        return _row_to_assertion(row) if row is not None else None

    def get_assertions_for_mp(
        self, molecular_profile_id: int
    ) -> list[CivicAssertionRow]:
        rows = self._conn.execute(
            "SELECT * FROM accepted_assertions WHERE molecular_profile_id = ? ORDER BY assertion_id",
            (molecular_profile_id,),
        ).fetchall()
        return [_row_to_assertion(r) for r in rows]

    def get_accepted_eids_for_assertion(self, assertion_id: int) -> list[int]:
        rows = self._conn.execute(
            """
            SELECT evidence_id
            FROM assertion_accepted_eids
            WHERE assertion_id = ?
            ORDER BY evidence_id
            """,
            (assertion_id,),
        ).fetchall()
        return [int(r["evidence_id"]) for r in rows]

    def get_doid_term(self, doid: str) -> Optional[DoidTermRow]:
        key = doid.strip()
        if key.upper().startswith("DOID:"):
            key = key[5:].strip()
        row = self._conn.execute(
            "SELECT doid, name, deprecated, synonyms_json FROM doid_terms WHERE doid = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        return DoidTermRow(
            doid=str(row["doid"]),
            name=str(row["name"]),
            deprecated=bool(row["deprecated"]),
            synonyms=tuple(json.loads(row["synonyms_json"])),
        )

    def get_doid_parents(self, doid: str) -> list[str]:
        key = doid.strip()
        if key.upper().startswith("DOID:"):
            key = key[5:].strip()
        rows = self._conn.execute(
            "SELECT parent_doid FROM doid_edges WHERE child_doid = ? ORDER BY parent_doid",
            (key,),
        ).fetchall()
        return [str(r["parent_doid"]) for r in rows]

    def get_doid_children(self, doid: str) -> list[str]:
        key = doid.strip()
        if key.upper().startswith("DOID:"):
            key = key[5:].strip()
        rows = self._conn.execute(
            "SELECT child_doid FROM doid_edges WHERE parent_doid = ? ORDER BY child_doid",
            (key,),
        ).fetchall()
        return [str(r["child_doid"]) for r in rows]

    def get_all_doid_terms(self) -> list[DoidTermRow]:
        rows = self._conn.execute(
            "SELECT doid, name, deprecated, synonyms_json FROM doid_terms ORDER BY doid"
        ).fetchall()
        return [
            DoidTermRow(
                doid=str(r["doid"]),
                name=str(r["name"]),
                deprecated=bool(r["deprecated"]),
                synonyms=tuple(json.loads(r["synonyms_json"])),
            )
            for r in rows
        ]

    def get_all_doid_edges(self) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT child_doid, parent_doid FROM doid_edges ORDER BY child_doid, parent_doid"
        ).fetchall()
        return [(str(r["child_doid"]), str(r["parent_doid"])) for r in rows]


def _row_to_mp(row: sqlite3.Row) -> CivicMolecularProfileRow:
    return CivicMolecularProfileRow(
        molecular_profile_id=int(row["molecular_profile_id"]),
        name=str(row["name"]),
        summary=row["summary"],
        variant_id=int(row["variant_id"]),
        accepted_eid_count=int(row["accepted_eid_count"]),
        accepted_assertion_count=int(row["accepted_assertion_count"]),
        evidence_score=row["evidence_score"],
        aliases=row["aliases"],
        last_review_date=row["last_review_date"],
        is_flagged=bool(row["is_flagged"]),
        molecular_profile_civic_url=row["molecular_profile_civic_url"],
    )


def _row_to_variant(row: sqlite3.Row) -> CivicVariantRow:
    return CivicVariantRow(
        variant_id=int(row["variant_id"]),
        molecular_profile_id=int(row["molecular_profile_id"]),
        variant_civic_url=row["variant_civic_url"],
        feature_type=str(row["feature_type"]),
        feature_id=row["feature_id"],
        feature_name=row["feature_name"],
        feature_civic_url=row["feature_civic_url"],
        feature_in_summary=bool(row["feature_in_summary"]),
        feature_aliases=row["feature_aliases"],
        feature_description=row["feature_description"],
        variant=str(row["variant"]),
        variant_aliases=row["variant_aliases"],
        is_flagged=bool(row["is_flagged"]),
        variant_types=row["variant_types"],
        single_variant_molecular_profile_id=int(row["single_variant_molecular_profile_id"]),
        gene=row["gene"],
        entrez_id=row["entrez_id"],
        five_prime_partner_status=row["five_prime_partner_status"],
        five_prime_partner=row["five_prime_partner"],
        three_prime_partner_status=row["three_prime_partner_status"],
        three_prime_partner=row["three_prime_partner"],
        vicc_compliant_name=row["vicc_compliant_name"],
        five_prime_transcript=row["five_prime_transcript"],
        five_prime_end_exon=row["five_prime_end_exon"],
        five_prime_exon_offset=row["five_prime_exon_offset"],
        five_prime_exon_offset_direction=row["five_prime_exon_offset_direction"],
        three_prime_transcript=row["three_prime_transcript"],
        three_prime_start_exon=row["three_prime_start_exon"],
        three_prime_exon_offset=row["three_prime_exon_offset"],
        three_prime_exon_offset_direction=row["three_prime_exon_offset_direction"],
        iscn_name=row["iscn_name"],
        last_review_date=row["last_review_date"],
    )


def _row_to_evidence(row: sqlite3.Row) -> CivicEvidenceRow:
    return CivicEvidenceRow(
        evidence_id=int(row["evidence_id"]),
        molecular_profile_id=int(row["molecular_profile_id"]),
        molecular_profile=str(row["molecular_profile"]),
        disease=row["disease"],
        doid=row["doid"],
        phenotypes=row["phenotypes"],
        therapies=row["therapies"],
        therapy_interaction_type=row["therapy_interaction_type"],
        evidence_type=row["evidence_type"],
        evidence_direction=row["evidence_direction"],
        evidence_level=row["evidence_level"],
        significance=row["significance"],
        evidence_statement=row["evidence_statement"],
        citation_id=row["citation_id"],
        source_type=str(row["source_type"]),
        pmid=row["pmid"],
        asco_abstract_id=row["asco_abstract_id"],
        citation=row["citation"],
        nct_ids=row["nct_ids"],
        rating=row["rating"],
        evidence_status=str(row["evidence_status"]),
        variant_origin=row["variant_origin"],
        last_review_date=row["last_review_date"],
        evidence_civic_url=str(row["evidence_civic_url"]),
        molecular_profile_civic_url=row["molecular_profile_civic_url"],
        is_flagged=bool(row["is_flagged"]),
    )


def _row_to_assertion(row: sqlite3.Row) -> CivicAssertionRow:
    return CivicAssertionRow(
        assertion_id=int(row["assertion_id"]),
        molecular_profile_id=int(row["molecular_profile_id"]),
        molecular_profile=str(row["molecular_profile"]),
        disease=row["disease"],
        doid=row["doid"],
        phenotypes=row["phenotypes"],
        therapies=row["therapies"],
        assertion_type=row["assertion_type"],
        assertion_direction=row["assertion_direction"],
        significance=row["significance"],
        acmg_codes=row["acmg_codes"],
        amp_category=row["amp_category"],
        clingen_codes=row["clingen_codes"],
        nccn_guideline=row["nccn_guideline"],
        nccn_guideline_version=row["nccn_guideline_version"],
        regulatory_approval=bool(row["regulatory_approval"]),
        fda_companion_test=bool(row["fda_companion_test"]),
        assertion_summary=row["assertion_summary"],
        assertion_description=row["assertion_description"],
        last_review_date=row["last_review_date"],
        assertion_civic_url=str(row["assertion_civic_url"]),
        molecular_profile_civic_url=row["molecular_profile_civic_url"],
        is_flagged=bool(row["is_flagged"]),
    )
