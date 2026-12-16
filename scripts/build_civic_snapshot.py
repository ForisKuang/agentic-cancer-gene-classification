#!/usr/bin/env python3
"""Build a read-only, accepted-only CIViC + Disease Ontology SQLite snapshot.

100% offline/static-release pipeline derived from one pinned CIViC monthly
release (5 TSVs) plus one pinned Disease Ontology (DOID) JSON release.
Never calls live GraphQL or any other live CIViC API.

Usage:
    python scripts/build_civic_snapshot.py \\
        --pinned-manifest data/civic/manifest.pinned.json \\
        --source-dir data/civic/raw \\
        --output-db data/civic/civic_01-Dec-2026.sqlite \\
        --download
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

INDEX_SCHEMA_VERSION = 1

_PMID_RE = re.compile(r"^\d{1,9}$")
_DOID_URI_RE = re.compile(r"/DOID_(\d+)$")

REQUIRED_SOURCES = (
    "accepted_clinical_evidence_summaries",
    "accepted_assertion_summaries",
    "molecular_profile_summaries",
    "variant_summaries",
    "feature_summaries",
    "doid",
)


class CivicSnapshotError(RuntimeError):
    """Base error raised when CIViC snapshot ingestion or validation fails."""


class DigestMismatchError(CivicSnapshotError):
    """Raised when a source file is missing or its SHA-256 differs from the pin."""


class UnacceptedEvidenceError(CivicSnapshotError):
    """Raised when a non-accepted row appears in AcceptedClinicalEvidenceSummaries."""


class CompletenessValidationError(CivicSnapshotError):
    """Raised when the final SQLite index drops an accepted simple fusion record."""


def compute_sha256(path: Path) -> str:
    """Compute lowercase hex SHA-256 digest of a file in streaming chunks."""
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_source_type(raw: Optional[str]) -> str:
    """Normalize CIViC source_type explicitly (e.g. 'PubMed' -> 'PUBMED')."""
    return (raw or "").strip().upper()


def extract_pmid(normalized_source_type: str, citation_id: Optional[str]) -> Optional[str]:
    """Harvest PMID only when source_type == 'PUBMED' and citation_id matches ^\\d{1,9}$."""
    if normalized_source_type != "PUBMED":
        return None
    cid = (citation_id or "").strip()
    if _PMID_RE.fullmatch(cid):
        return cid
    return None


def normalize_doid(raw: Optional[str]) -> Optional[str]:
    """Preserve DOID as a string including leading zeros (e.g. '0080522')."""
    val = (raw or "").strip()
    if not val:
        return None
    if val.upper().startswith("DOID:"):
        val = val[5:].strip()
    return val or None


def normalize_partner_status(raw: Optional[str]) -> Optional[str]:
    val = (raw or "").strip().upper()
    return val or None


def parse_bool(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() == "true"


def parse_optional_int(raw: Optional[str]) -> Optional[int]:
    val = (raw or "").strip()
    if not val:
        return None
    return int(val)


def parse_optional_float(raw: Optional[str]) -> Optional[float]:
    val = (raw or "").strip()
    if not val:
        return None
    return float(val)


def parse_optional_str(raw: Optional[str]) -> Optional[str]:
    val = (raw or "").strip()
    return val or None


def parse_int_list(raw: Optional[str]) -> list[int]:
    """Parse a comma-separated list of integer IDs from a CIViC TSV column."""
    if not raw:
        return []
    result: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if token:
            result.append(int(token))
    return result


def load_pinned_manifest(path: Path) -> dict[str, Any]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    sources = manifest.get("sources")
    if not isinstance(sources, dict):
        raise CivicSnapshotError(f"Pinned manifest {path} is missing 'sources' mapping")
    missing_keys = [k for k in REQUIRED_SOURCES if k not in sources]
    if missing_keys:
        raise CivicSnapshotError(
            f"Pinned manifest {path} is missing required sources: {missing_keys}"
        )
    return manifest


def download_sources(
    pinned_manifest: dict[str, Any],
    source_dir: Path,
    timeout_seconds: float = 120.0,
) -> None:
    """Download any missing pinned source files from their static release URLs."""
    source_dir.mkdir(parents=True, exist_ok=True)
    sources = pinned_manifest["sources"]
    for key in REQUIRED_SOURCES:
        entry = sources[key]
        dest = source_dir / entry["filename"]
        if dest.exists():
            continue
        url = entry["url"]
        tmp_path = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "acgc-civic-snapshot-builder/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                with tmp_path.open("wb") as out:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
            os.replace(tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise


def verify_sources(
    pinned_manifest: dict[str, Any],
    source_dir: Path,
) -> dict[str, dict[str, Any]]:
    """Verify every pinned source file exists and matches its pinned SHA-256."""
    verified: dict[str, dict[str, Any]] = {}
    sources = pinned_manifest["sources"]
    for key in REQUIRED_SOURCES:
        entry = sources[key]
        file_path = source_dir / entry["filename"]
        if not file_path.is_file():
            raise DigestMismatchError(
                f"Missing pinned source file for {key}: {file_path}"
            )
        expected_sha = str(entry["sha256"]).strip().lower()
        actual_sha = compute_sha256(file_path)
        if actual_sha != expected_sha:
            raise DigestMismatchError(
                f"SHA-256 mismatch for {key} ({file_path.name}): "
                f"expected {expected_sha}, got {actual_sha}"
            )
        verified[key] = {
            "filename": entry["filename"],
            "url": entry["url"],
            "sha256": actual_sha,
            "size_bytes": file_path.stat().st_size,
            "path": file_path,
        }
    return verified


def _read_tsv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE snapshot_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE molecular_profiles (
            molecular_profile_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            summary TEXT,
            variant_id INTEGER NOT NULL,
            accepted_eid_count INTEGER NOT NULL,
            accepted_assertion_count INTEGER NOT NULL,
            evidence_score REAL,
            aliases TEXT,
            last_review_date TEXT,
            is_flagged INTEGER NOT NULL,
            molecular_profile_civic_url TEXT
        );

        CREATE TABLE variants (
            variant_id INTEGER PRIMARY KEY,
            molecular_profile_id INTEGER NOT NULL,
            variant_civic_url TEXT,
            feature_type TEXT NOT NULL,
            feature_id INTEGER,
            feature_name TEXT,
            feature_civic_url TEXT,
            feature_in_summary INTEGER NOT NULL,
            feature_aliases TEXT,
            feature_description TEXT,
            variant TEXT NOT NULL,
            variant_aliases TEXT,
            is_flagged INTEGER NOT NULL,
            variant_types TEXT,
            single_variant_molecular_profile_id INTEGER NOT NULL,
            gene TEXT,
            entrez_id TEXT,
            five_prime_partner_status TEXT,
            five_prime_partner TEXT,
            three_prime_partner_status TEXT,
            three_prime_partner TEXT,
            vicc_compliant_name TEXT,
            five_prime_transcript TEXT,
            five_prime_end_exon TEXT,
            five_prime_exon_offset TEXT,
            five_prime_exon_offset_direction TEXT,
            three_prime_transcript TEXT,
            three_prime_start_exon TEXT,
            three_prime_exon_offset TEXT,
            three_prime_exon_offset_direction TEXT,
            iscn_name TEXT,
            last_review_date TEXT,
            FOREIGN KEY (molecular_profile_id) REFERENCES molecular_profiles(molecular_profile_id)
        );

        CREATE TABLE accepted_eids (
            evidence_id INTEGER PRIMARY KEY,
            molecular_profile_id INTEGER NOT NULL,
            molecular_profile TEXT NOT NULL,
            disease TEXT,
            doid TEXT,
            phenotypes TEXT,
            therapies TEXT,
            therapy_interaction_type TEXT,
            evidence_type TEXT,
            evidence_direction TEXT,
            evidence_level TEXT,
            significance TEXT,
            evidence_statement TEXT,
            citation_id TEXT,
            source_type TEXT NOT NULL,
            pmid TEXT,
            asco_abstract_id TEXT,
            citation TEXT,
            nct_ids TEXT,
            rating INTEGER,
            evidence_status TEXT NOT NULL,
            variant_origin TEXT,
            last_review_date TEXT,
            evidence_civic_url TEXT NOT NULL,
            molecular_profile_civic_url TEXT,
            is_flagged INTEGER NOT NULL
        );

        CREATE TABLE accepted_assertions (
            assertion_id INTEGER PRIMARY KEY,
            molecular_profile_id INTEGER NOT NULL,
            molecular_profile TEXT NOT NULL,
            disease TEXT,
            doid TEXT,
            phenotypes TEXT,
            therapies TEXT,
            assertion_type TEXT,
            assertion_direction TEXT,
            significance TEXT,
            acmg_codes TEXT,
            amp_category TEXT,
            clingen_codes TEXT,
            nccn_guideline TEXT,
            nccn_guideline_version TEXT,
            regulatory_approval INTEGER NOT NULL,
            fda_companion_test INTEGER NOT NULL,
            assertion_summary TEXT,
            assertion_description TEXT,
            last_review_date TEXT,
            assertion_civic_url TEXT NOT NULL,
            molecular_profile_civic_url TEXT,
            is_flagged INTEGER NOT NULL
        );

        CREATE TABLE assertion_accepted_eids (
            assertion_id INTEGER NOT NULL,
            evidence_id INTEGER NOT NULL,
            PRIMARY KEY (assertion_id, evidence_id),
            FOREIGN KEY (assertion_id) REFERENCES accepted_assertions(assertion_id),
            FOREIGN KEY (evidence_id) REFERENCES accepted_eids(evidence_id)
        );

        CREATE TABLE doid_terms (
            doid TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            deprecated INTEGER NOT NULL,
            synonyms_json TEXT NOT NULL
        );

        CREATE TABLE doid_edges (
            child_doid TEXT NOT NULL,
            parent_doid TEXT NOT NULL,
            PRIMARY KEY (child_doid, parent_doid)
        );

        CREATE INDEX idx_variants_mp_id ON variants(molecular_profile_id);
        CREATE INDEX idx_variants_feature_type ON variants(feature_type);
        CREATE INDEX idx_variants_five_prime ON variants(five_prime_partner);
        CREATE INDEX idx_variants_three_prime ON variants(three_prime_partner);
        CREATE INDEX idx_eids_mp_id ON accepted_eids(molecular_profile_id);
        CREATE INDEX idx_eids_pmid ON accepted_eids(pmid);
        CREATE INDEX idx_assertions_mp_id ON accepted_assertions(molecular_profile_id);
        CREATE INDEX idx_assertion_eids_eid ON assertion_accepted_eids(evidence_id);
        CREATE INDEX idx_doid_edges_parent ON doid_edges(parent_doid);
        """
    )


def _parse_doid_json(path: Path) -> tuple[list[tuple[str, str, int, str]], list[tuple[str, str]]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    graphs = payload.get("graphs") or []
    if not graphs:
        raise CivicSnapshotError(f"DOID JSON {path} contains no graphs")
    graph = graphs[0]

    terms: dict[str, tuple[str, str, int, str]] = {}
    for node in graph.get("nodes") or []:
        node_id = node.get("id") or ""
        match = _DOID_URI_RE.search(node_id)
        if not match:
            continue
        doid_str = match.group(1)  # preserves leading zeros verbatim
        name = (node.get("lbl") or "").strip()
        meta = node.get("meta") or {}
        deprecated = 1 if meta.get("deprecated") else 0
        synonyms = [
            s.get("val").strip()
            for s in (meta.get("synonyms") or [])
            if isinstance(s, dict) and isinstance(s.get("val"), str) and s.get("val").strip()
        ]
        terms[doid_str] = (doid_str, name, deprecated, json.dumps(synonyms, ensure_ascii=False))

    edges: set[tuple[str, str]] = set()
    for edge in graph.get("edges") or []:
        if edge.get("pred") != "is_a":
            continue
        sub_m = _DOID_URI_RE.search(edge.get("sub") or "")
        obj_m = _DOID_URI_RE.search(edge.get("obj") or "")
        if sub_m and obj_m:
            edges.add((sub_m.group(1), obj_m.group(1)))

    return list(terms.values()), sorted(edges)


def compute_expected_simple_fusion_records(
    verified_sources: dict[str, dict[str, Any]],
) -> tuple[set[int], set[int], set[int]]:
    """Derive expected accepted simple fusion MPs, EIDs, and Assertions straight from pinned TSVs.

    Intentionally independent of the MP admission path: reads VariantSummaries,
    MolecularProfileSummaries, AcceptedClinicalEvidenceSummaries, and
    AcceptedAssertionSummaries directly so any bug that drops an eligible fusion
    MP during admission is caught by final-index completeness validation.
    """
    raw_variants = _read_tsv(verified_sources["variant_summaries"]["path"])
    raw_mps = _read_tsv(verified_sources["molecular_profile_summaries"]["path"])
    raw_eids = _read_tsv(verified_sources["accepted_clinical_evidence_summaries"]["path"])
    raw_assertions = _read_tsv(verified_sources["accepted_assertion_summaries"]["path"])

    # Authoritative fusion variants from VariantSummaries.tsv
    fusion_variant_single_mp: dict[int, int] = {}
    for vrow in raw_variants:
        vid_raw = (vrow.get("variant_id") or "").strip()
        if not vid_raw:
            continue
        if (vrow.get("feature_type") or "").strip().lower() != "fusion":
            continue
        single_mp_id = parse_optional_int(vrow.get("single_variant_molecular_profile_id"))
        if single_mp_id is not None:
            fusion_variant_single_mp[int(vid_raw)] = single_mp_id

    # Simple fusion MPs passing the single-variant + back-reference check
    candidate_simple_fusion_mps: set[int] = set()
    for mprow in raw_mps:
        mp_id = int(mprow["molecular_profile_id"])
        variant_ids = parse_int_list(mprow.get("variant_ids"))
        if len(variant_ids) != 1:
            continue
        if fusion_variant_single_mp.get(variant_ids[0]) == mp_id:
            candidate_simple_fusion_mps.add(mp_id)

    expected_fusion_eids: set[int] = set()
    active_fusion_mps: set[int] = set()
    for erow in raw_eids:
        if (erow.get("evidence_status") or "").strip().lower() != "accepted":
            continue
        mp_id = int(erow["molecular_profile_id"])
        if mp_id in candidate_simple_fusion_mps:
            expected_fusion_eids.add(int(erow["evidence_id"]))
            active_fusion_mps.add(mp_id)

    expected_fusion_assertions: set[int] = set()
    for arow in raw_assertions:
        mp_id = int(arow["molecular_profile_id"])
        if mp_id in candidate_simple_fusion_mps:
            expected_fusion_assertions.add(int(arow["assertion_id"]))
            active_fusion_mps.add(mp_id)

    return active_fusion_mps, expected_fusion_eids, expected_fusion_assertions


def validate_final_index_completeness(
    db_path: Path,
    expected_fusion_eid_ids: set[int],
    expected_fusion_assertion_ids: set[int],
    expected_fusion_mp_ids: Optional[set[int]] = None,
) -> None:
    """Validate that EVERY accepted simple fusion MP, EID, and Assertion resolves in the FINAL index.

    Opens the final SQLite database strictly read-only and joins across
    molecular_profiles, variants, and accepted_eids / accepted_assertions.
    """
    uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        actual_fusion_mps = {
            int(row[0])
            for row in conn.execute(
                """
                SELECT mp.molecular_profile_id
                FROM molecular_profiles mp
                INNER JOIN variants v
                    ON v.variant_id = mp.variant_id
                WHERE LOWER(v.feature_type) = 'fusion'
                """
            )
        }
        actual_fusion_eids = {
            int(row[0])
            for row in conn.execute(
                """
                SELECT e.evidence_id
                FROM accepted_eids e
                INNER JOIN molecular_profiles mp
                    ON mp.molecular_profile_id = e.molecular_profile_id
                INNER JOIN variants v
                    ON v.variant_id = mp.variant_id
                WHERE LOWER(v.feature_type) = 'fusion'
                """
            )
        }
        actual_fusion_assertions = {
            int(row[0])
            for row in conn.execute(
                """
                SELECT a.assertion_id
                FROM accepted_assertions a
                INNER JOIN molecular_profiles mp
                    ON mp.molecular_profile_id = a.molecular_profile_id
                INNER JOIN variants v
                    ON v.variant_id = mp.variant_id
                WHERE LOWER(v.feature_type) = 'fusion'
                """
            )
        }
    finally:
        conn.close()

    missing_mps = sorted((expected_fusion_mp_ids or set()) - actual_fusion_mps)
    missing_eids = sorted(expected_fusion_eid_ids - actual_fusion_eids)
    missing_assertions = sorted(expected_fusion_assertion_ids - actual_fusion_assertions)
    if missing_mps or missing_eids or missing_assertions:
        raise CompletenessValidationError(
            "Final SQLite index completeness validation failed: "
            f"missing accepted simple fusion MPs={missing_mps[:20]} (total {len(missing_mps)}), "
            f"missing accepted simple fusion EIDs={missing_eids[:20]} (total {len(missing_eids)}), "
            f"missing accepted simple fusion Assertions={missing_assertions[:20]} "
            f"(total {len(missing_assertions)})"
        )


def _admit_simple_molecular_profiles(
    raw_mps: list[dict[str, str]],
    variants_by_id: dict[int, dict[str, str]],
    features_by_id: dict[int, dict[str, str]],
    eid_counts_by_mp: Counter[int],
    assertion_counts_by_mp: Counter[int],
    mp_url_by_id: dict[int, str],
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Admit simple MPs passing single-variant, back-reference, and accepted-evidence checks."""
    admitted_mp_rows: list[tuple[Any, ...]] = []
    admitted_variant_rows: list[tuple[Any, ...]] = []

    for row in raw_mps:
        mp_id = int(row["molecular_profile_id"])
        variant_ids = parse_int_list(row.get("variant_ids"))
        if len(variant_ids) != 1:
            continue
        vid = variant_ids[0]
        vrow = variants_by_id.get(vid)
        if vrow is None:
            continue
        single_mp_id = parse_optional_int(vrow.get("single_variant_molecular_profile_id"))
        if single_mp_id != mp_id:
            # Rejects boolean NOT MPs (e.g. NOT KIT D816V) and any non-simple MP.
            continue

        eid_count = eid_counts_by_mp.get(mp_id, 0)
        assertion_count = assertion_counts_by_mp.get(mp_id, 0)
        if eid_count == 0 and assertion_count == 0:
            continue

        feature_type = (vrow.get("feature_type") or "").strip()

        admitted_mp_rows.append(
            (
                mp_id,
                (row.get("name") or "").strip(),
                parse_optional_str(row.get("summary")),
                vid,
                eid_count,
                assertion_count,
                parse_optional_float(row.get("evidence_score")),
                parse_optional_str(row.get("aliases")),
                parse_optional_str(row.get("last_review_date")),
                1 if parse_bool(row.get("is_flagged")) else 0,
                mp_url_by_id.get(mp_id),
            )
        )

        fid = parse_optional_int(vrow.get("feature_id"))
        frow = features_by_id.get(fid) if fid is not None else None
        admitted_variant_rows.append(
            (
                vid,
                mp_id,
                parse_optional_str(vrow.get("variant_civic_url")),
                feature_type,
                fid,
                parse_optional_str(vrow.get("feature_name")),
                parse_optional_str(vrow.get("feature_civic_url")),
                1 if frow is not None else 0,
                parse_optional_str(frow.get("feature_aliases")) if frow is not None else None,
                parse_optional_str(frow.get("description")) if frow is not None else None,
                (vrow.get("variant") or "").strip(),
                parse_optional_str(vrow.get("variant_aliases")),
                1 if parse_bool(vrow.get("is_flagged")) else 0,
                parse_optional_str(vrow.get("variant_types")),
                single_mp_id,
                parse_optional_str(vrow.get("gene")),
                parse_optional_str(vrow.get("entrez_id")),
                normalize_partner_status(vrow.get("5_prime_partner_status")),
                parse_optional_str(vrow.get("5_prime_partner")),
                normalize_partner_status(vrow.get("3_prime_partner_status")),
                parse_optional_str(vrow.get("3_prime_partner")),
                parse_optional_str(vrow.get("vicc_compliant_name")),
                parse_optional_str(vrow.get("5_prime_transcript")),
                parse_optional_str(vrow.get("5_prime_end_exon")),
                parse_optional_str(vrow.get("5_prime_exon_offset")),
                parse_optional_str(vrow.get("5_prime_exon_offset_direction")),
                parse_optional_str(vrow.get("3_prime_transcript")),
                parse_optional_str(vrow.get("3_prime_start_exon")),
                parse_optional_str(vrow.get("3_prime_exon_offset")),
                parse_optional_str(vrow.get("3_prime_exon_offset_direction")),
                parse_optional_str(vrow.get("iscn_name")),
                parse_optional_str(vrow.get("last_review_date")),
            )
        )

    return admitted_mp_rows, admitted_variant_rows


def build_snapshot(
    pinned_manifest_path: Path,
    source_dir: Path,
    output_db: Path,
    output_manifest: Optional[Path] = None,
    download: bool = False,
    _post_populate_hook: Optional[Callable[[sqlite3.Connection], None]] = None,
) -> dict[str, Any]:
    """Verify pinned sources, compile the accepted-only SQLite index, and validate it."""
    pinned_manifest = load_pinned_manifest(pinned_manifest_path)
    if download:
        download_sources(pinned_manifest, source_dir)
    verified_sources = verify_sources(pinned_manifest, source_dir)

    civic_release = str(pinned_manifest["civic_release"])
    doid_version = str(pinned_manifest["doid_version"])
    schema_version = int(pinned_manifest.get("index_schema_version", INDEX_SCHEMA_VERSION))

    raw_eids = _read_tsv(verified_sources["accepted_clinical_evidence_summaries"]["path"])
    raw_assertions = _read_tsv(verified_sources["accepted_assertion_summaries"]["path"])
    raw_mps = _read_tsv(verified_sources["molecular_profile_summaries"]["path"])
    raw_variants = _read_tsv(verified_sources["variant_summaries"]["path"])
    raw_features = _read_tsv(verified_sources["feature_summaries"]["path"])
    doid_terms, doid_edges = _parse_doid_json(verified_sources["doid"]["path"])

    # 1. accepted_eids: assert every row is accepted; normalize source_type; harvest PMID strictly.
    accepted_eid_rows: list[tuple[Any, ...]] = []
    accepted_eid_ids: set[int] = set()
    eid_counts_by_mp: Counter[int] = Counter()
    mp_url_by_id: dict[int, str] = {}
    pubmed_row_count = 0
    pubmed_valid_pmid_count = 0

    for row in raw_eids:
        status = (row.get("evidence_status") or "").strip().lower()
        if status != "accepted":
            raise UnacceptedEvidenceError(
                f"Non-accepted evidence_status {row.get('evidence_status')!r} "
                f"for evidence_id={row.get('evidence_id')!r}"
            )
        eid = int(row["evidence_id"])
        mp_id = int(row["molecular_profile_id"])
        norm_source = normalize_source_type(row.get("source_type"))
        pmid = extract_pmid(norm_source, row.get("citation_id"))
        if norm_source == "PUBMED":
            pubmed_row_count += 1
            if pmid is not None:
                pubmed_valid_pmid_count += 1

        mp_url = parse_optional_str(row.get("molecular_profile_civic_url"))
        if mp_url and mp_id not in mp_url_by_id:
            mp_url_by_id[mp_id] = mp_url

        accepted_eid_ids.add(eid)
        eid_counts_by_mp[mp_id] += 1
        accepted_eid_rows.append(
            (
                eid,
                mp_id,
                (row.get("molecular_profile") or "").strip(),
                parse_optional_str(row.get("disease")),
                normalize_doid(row.get("doid")),
                parse_optional_str(row.get("phenotypes")),
                parse_optional_str(row.get("therapies")),
                parse_optional_str(row.get("therapy_interaction_type")),
                parse_optional_str(row.get("evidence_type")),
                parse_optional_str(row.get("evidence_direction")),
                parse_optional_str(row.get("evidence_level")),
                parse_optional_str(row.get("significance")),
                parse_optional_str(row.get("evidence_statement")),
                parse_optional_str(row.get("citation_id")),
                norm_source,
                pmid,
                parse_optional_str(row.get("asco_abstract_id")),
                parse_optional_str(row.get("citation")),
                parse_optional_str(row.get("nct_ids")),
                parse_optional_int(row.get("rating")),
                status,
                parse_optional_str(row.get("variant_origin")),
                parse_optional_str(row.get("last_review_date")),
                row.get("evidence_civic_url") or "",
                mp_url,
                1 if parse_bool(row.get("is_flagged")) else 0,
            )
        )

    # 2. accepted_assertions & assertion_accepted_eids (INNER join against accepted_eid_ids).
    # Never parse EIDs or PMIDs out of assertion_summary or assertion_description.
    accepted_assertion_rows: list[tuple[Any, ...]] = []
    assertion_accepted_eid_rows: list[tuple[int, int]] = []
    assertion_counts_by_mp: Counter[int] = Counter()

    for row in raw_assertions:
        aid = int(row["assertion_id"])
        mp_id = int(row["molecular_profile_id"])
        mp_url = parse_optional_str(row.get("molecular_profile_civic_url"))
        if mp_url and mp_id not in mp_url_by_id:
            mp_url_by_id[mp_id] = mp_url

        assertion_counts_by_mp[mp_id] += 1
        accepted_assertion_rows.append(
            (
                aid,
                mp_id,
                (row.get("molecular_profile") or "").strip(),
                parse_optional_str(row.get("disease")),
                normalize_doid(row.get("doid")),
                parse_optional_str(row.get("phenotypes")),
                parse_optional_str(row.get("therapies")),
                parse_optional_str(row.get("assertion_type")),
                parse_optional_str(row.get("assertion_direction")),
                parse_optional_str(row.get("significance")),
                parse_optional_str(row.get("acmg_codes")),
                parse_optional_str(row.get("amp_category")),
                parse_optional_str(row.get("clingen_codes")),
                parse_optional_str(row.get("nccn_guideline")),
                parse_optional_str(row.get("nccn_guideline_version")),
                1 if parse_bool(row.get("regulatory_approval")) else 0,
                1 if parse_bool(row.get("fda_companion_test")) else 0,
                parse_optional_str(row.get("assertion_summary")),
                parse_optional_str(row.get("assertion_description")),
                parse_optional_str(row.get("last_review_date")),
                row.get("assertion_civic_url") or "",
                mp_url,
                1 if parse_bool(row.get("is_flagged")) else 0,
            )
        )

        seen_eids: set[int] = set()
        for eid in parse_int_list(row.get("evidence_item_ids")):
            if eid in accepted_eid_ids and eid not in seen_eids:
                seen_eids.add(eid)
                assertion_accepted_eid_rows.append((aid, eid))

    # 3. VariantSummaries (authoritative) LEFT JOIN FeatureSummaries (optional).
    features_by_id: dict[int, dict[str, str]] = {
        int(row["feature_id"]): row for row in raw_features if (row.get("feature_id") or "").strip()
    }
    variants_by_id: dict[int, dict[str, str]] = {
        int(row["variant_id"]): row for row in raw_variants if (row.get("variant_id") or "").strip()
    }

    # 4. MP admission rule:
    #    (1) len(variant_ids) == 1
    #    (2) variant.single_variant_molecular_profile_id == mp.molecular_profile_id
    #    (3) accepted_eid_count > 0 or accepted_assertion_count > 0
    admitted_mp_rows, admitted_variant_rows = _admit_simple_molecular_profiles(
        raw_mps=raw_mps,
        variants_by_id=variants_by_id,
        features_by_id=features_by_id,
        eid_counts_by_mp=eid_counts_by_mp,
        assertion_counts_by_mp=assertion_counts_by_mp,
        mp_url_by_id=mp_url_by_id,
    )

    # Independently derive expected accepted simple fusion MPs, EIDs, and Assertions
    # straight from the pinned TSVs, without using any state from the admission path.
    (
        expected_fusion_mp_ids,
        expected_fusion_eid_ids,
        expected_fusion_assertion_ids,
    ) = compute_expected_simple_fusion_records(verified_sources)

    built_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sources_manifest_block = {
        key: {
            "filename": info["filename"],
            "url": info["url"],
            "sha256": info["sha256"],
            "size_bytes": info["size_bytes"],
        }
        for key, info in verified_sources.items()
    }
    counts = {
        "raw_eids": len(raw_eids),
        "raw_assertions": len(raw_assertions),
        "raw_pubmed_eids": pubmed_row_count,
        "pubmed_valid_pmids": pubmed_valid_pmid_count,
        "raw_mps": len(raw_mps),
        "raw_variants": len(raw_variants),
        "raw_features": len(raw_features),
        "admitted_simple_mps": len(admitted_mp_rows),
        "admitted_variants": len(admitted_variant_rows),
        "accepted_eids": len(accepted_eid_rows),
        "accepted_assertions": len(accepted_assertion_rows),
        "assertion_accepted_eids": len(assertion_accepted_eid_rows),
        "simple_fusion_mps": len(expected_fusion_mp_ids),
        "simple_fusion_eids": len(expected_fusion_eid_ids),
        "simple_fusion_assertions": len(expected_fusion_assertion_ids),
        "doid_terms": len(doid_terms),
        "doid_edges": len(doid_edges),
    }

    output_db.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_db.name}.",
        suffix=".tmp",
        dir=str(output_db.parent),
    )
    os.close(fd)
    tmp_db_path = Path(tmp_name)

    try:
        conn = sqlite3.connect(str(tmp_db_path))
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
            _create_schema(conn)

            meta_rows = [
                ("civic_release", civic_release),
                ("doid_version", doid_version),
                ("index_schema_version", str(schema_version)),
                ("built_at_utc", built_at_utc),
                ("sources_json", json.dumps(sources_manifest_block, sort_keys=True)),
                ("counts_json", json.dumps(counts, sort_keys=True)),
            ]
            conn.executemany("INSERT INTO snapshot_meta (key, value) VALUES (?, ?)", meta_rows)
            conn.executemany(
                """
                INSERT INTO molecular_profiles (
                    molecular_profile_id, name, summary, variant_id,
                    accepted_eid_count, accepted_assertion_count, evidence_score,
                    aliases, last_review_date, is_flagged, molecular_profile_civic_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                admitted_mp_rows,
            )
            conn.executemany(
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
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                admitted_variant_rows,
            )
            conn.executemany(
                """
                INSERT INTO accepted_eids (
                    evidence_id, molecular_profile_id, molecular_profile, disease, doid,
                    phenotypes, therapies, therapy_interaction_type, evidence_type,
                    evidence_direction, evidence_level, significance, evidence_statement,
                    citation_id, source_type, pmid, asco_abstract_id, citation, nct_ids,
                    rating, evidence_status, variant_origin, last_review_date,
                    evidence_civic_url, molecular_profile_civic_url, is_flagged
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                accepted_eid_rows,
            )
            conn.executemany(
                """
                INSERT INTO accepted_assertions (
                    assertion_id, molecular_profile_id, molecular_profile, disease, doid,
                    phenotypes, therapies, assertion_type, assertion_direction, significance,
                    acmg_codes, amp_category, clingen_codes, nccn_guideline,
                    nccn_guideline_version, regulatory_approval, fda_companion_test,
                    assertion_summary, assertion_description, last_review_date,
                    assertion_civic_url, molecular_profile_civic_url, is_flagged
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                accepted_assertion_rows,
            )
            conn.executemany(
                "INSERT INTO assertion_accepted_eids (assertion_id, evidence_id) VALUES (?, ?)",
                assertion_accepted_eid_rows,
            )
            conn.executemany(
                "INSERT INTO doid_terms (doid, name, deprecated, synonyms_json) VALUES (?, ?, ?, ?)",
                doid_terms,
            )
            conn.executemany(
                "INSERT INTO doid_edges (child_doid, parent_doid) VALUES (?, ?)",
                doid_edges,
            )

            if _post_populate_hook is not None:
                _post_populate_hook(conn)

            conn.commit()
        finally:
            conn.close()

        # Final-index completeness validation against the closed SQLite file (read-only).
        validate_final_index_completeness(
            tmp_db_path,
            expected_fusion_eid_ids=expected_fusion_eid_ids,
            expected_fusion_assertion_ids=expected_fusion_assertion_ids,
            expected_fusion_mp_ids=expected_fusion_mp_ids,
        )

        os.replace(tmp_db_path, output_db)
    except Exception:
        if tmp_db_path.exists():
            tmp_db_path.unlink()
        raise

    output_sha256 = compute_sha256(output_db)
    build_manifest: dict[str, Any] = {
        "civic_release": civic_release,
        "doid_version": doid_version,
        "index_schema_version": schema_version,
        "built_at_utc": built_at_utc,
        "sources": sources_manifest_block,
        "output_index": {
            "filename": output_db.name,
            "sha256": output_sha256,
            "size_bytes": output_db.stat().st_size,
        },
        "counts": counts,
    }

    manifest_path = output_manifest or output_db.with_suffix(output_db.suffix + ".manifest.json")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(build_manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return build_manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pinned-manifest",
        type=Path,
        default=Path("data/civic/manifest.pinned.json"),
        help="Path to the pinned release URLs and SHA-256 manifest.",
    )
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=Path("data/civic/raw"),
        help="Directory holding (or receiving via --download) the pinned TSVs and DOID JSON.",
    )
    parser.add_argument(
        "--output-db",
        type=Path,
        default=Path("data/civic/civic_01-Dec-2026.sqlite"),
        help="Output path for the compiled read-only SQLite index.",
    )
    parser.add_argument(
        "--output-manifest",
        type=Path,
        default=None,
        help="Output path for the build manifest JSON (default: <output-db>.manifest.json).",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Download any missing source files from the pinned static release URLs.",
    )
    args = parser.parse_args()
    manifest = build_snapshot(
        pinned_manifest_path=args.pinned_manifest,
        source_dir=args.source_dir,
        output_db=args.output_db,
        output_manifest=args.output_manifest,
        download=args.download,
    )
    print(
        f"Built CIViC {manifest['civic_release']} + DOID {manifest['doid_version']} index: "
        f"{args.output_db} (sha256={manifest['output_index']['sha256'][:12]}..., "
        f"admitted_simple_mps={manifest['counts']['admitted_simple_mps']}, "
        f"accepted_eids={manifest['counts']['accepted_eids']}, "
        f"accepted_assertions={manifest['counts']['accepted_assertions']}, "
        f"simple_fusion_eids={manifest['counts']['simple_fusion_eids']}, "
        f"simple_fusion_assertions={manifest['counts']['simple_fusion_assertions']})"
    )


if __name__ == "__main__":
    main()
