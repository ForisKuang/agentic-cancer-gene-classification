"""Build ``ensembl_hgnc.tsv.gz`` (Ensembl gene id → HGNC symbol) from HGNC.

Reproducible: the source is an immutable HGNC *monthly archive* snapshot,
pinned below by URL and SHA-256 (verified before anything is built), and the
output embeds no build time (gzip ``mtime=0``, rows sorted), so the same
snapshot always yields byte-identical output. Run by hand when refreshing the
mapping; never at runtime::

    curl -sSfLO https://storage.googleapis.com/public-download-files/hgnc/archive/archive/monthly/tsv/hgnc_complete_set_2026-12-01.txt
    python -m src.expression_context.sample_runs.build_ensembl_map hgnc_complete_set_2026-12-01.txt

To move to a newer snapshot, update ``SNAPSHOT_DATE`` and ``SNAPSHOT_SHA256``
(``shasum -a 256`` of the downloaded file) together.

The output keeps only Approved HGNC genes that have an Ensembl gene id:
``ensembl_gene_id<TAB>symbol<TAB>previous symbols (|-separated)``. Previous
symbols let the loader land on the symbol a statistics bundle uses when the
bundle predates a rename. ``#`` header lines carry the provenance (snapshot
URL, date and SHA-256, row count, format version); the loader exposes them as
``ensembl_map_provenance()``.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import sys
from pathlib import Path

SNAPSHOT_DATE = "2026-12-01"
SNAPSHOT_URL = (
    "https://storage.googleapis.com/public-download-files/hgnc/archive/archive/monthly/tsv/"
    f"hgnc_complete_set_{SNAPSHOT_DATE}.txt"
)
SNAPSHOT_SHA256 = "93072525b78fe9af096a1ce20faf94aaa2f82344ee45bf690bd7111cf8937d6f"
FORMAT_VERSION = "2"
GZIP_OS_OFFSET = 9  # RFC 1952: ID1 ID2 CM FLG MTIME(4) XFL OS
GZIP_OS_UNKNOWN = 255
OUTPUT = Path(__file__).with_name("ensembl_hgnc.tsv.gz")


class SnapshotMismatch(ValueError):
    pass


def render(raw: bytes, *, source_url: str, source_date: str) -> bytes:
    """The gzipped mapping for HGNC complete-set bytes (deterministic)."""
    rows = []
    reader = csv.DictReader(raw.decode("utf-8").splitlines(), delimiter="\t")
    for row in reader:
        ensembl = (row.get("ensembl_gene_id") or "").strip().upper()
        symbol = (row.get("symbol") or "").strip()
        if row.get("status") != "Approved" or not ensembl.startswith("ENSG") or not symbol:
            continue
        previous = [p.strip() for p in (row.get("prev_symbol") or "").strip('"').split("|") if p.strip()]
        rows.append((ensembl, symbol, "|".join(previous)))
    rows.sort()
    header = [
        "# Ensembl gene id -> HGNC approved symbol (+ previous symbols)",
        f"# format_version: {FORMAT_VERSION}",
        f"# source: {source_url}",
        f"# source_date: {source_date}",
        f"# source_sha256: {hashlib.sha256(raw).hexdigest()}",
        f"# rows: {len(rows)}",
        "# license: HGNC data are freely available (https://www.genenames.org/about/license/)",
    ]
    body = "\n".join(header + ["ensembl_gene_id\tsymbol\tprev_symbols"] + ["\t".join(r) for r in rows])
    packed = bytearray(gzip.compress((body + "\n").encode("utf-8"), compresslevel=9, mtime=0))
    # The gzip header's OS byte depends on the platform/Python that wrote it
    # (RFC 1952 §2.3.1); pin it to 255 ("unknown") so rebuilds are
    # byte-identical everywhere. The CRC covers only the data, not the header.
    packed[GZIP_OS_OFFSET] = GZIP_OS_UNKNOWN
    return bytes(packed)


def build(
    source: Path,
    output: Path = OUTPUT,
    *,
    expected_sha256: str = SNAPSHOT_SHA256,
    source_url: str = SNAPSHOT_URL,
    source_date: str = SNAPSHOT_DATE,
) -> bytes:
    """Verify ``source`` against the pinned digest, then write ``output``."""
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise SnapshotMismatch(
            f"{source} has SHA-256 {digest}, expected {expected_sha256} ({source_url})"
        )
    data = render(raw, source_url=source_url, source_date=source_date)
    output.write_bytes(data)
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help=f"hgnc_complete_set_{SNAPSHOT_DATE}.txt")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    try:
        data = build(args.source, args.output)
    except SnapshotMismatch as exc:
        sys.exit(str(exc))
    print(f"wrote {args.output} ({len(data)} bytes)")


if __name__ == "__main__":
    main()
