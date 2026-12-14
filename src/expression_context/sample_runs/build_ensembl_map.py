"""Build ``ensembl_hgnc.tsv.gz`` (Ensembl gene id → HGNC symbol) from HGNC.

Usage (run by hand when refreshing the mapping; never at runtime)::

    curl -sSfLO https://storage.googleapis.com/public-download-files/hgnc/tsv/tsv/hgnc_complete_set.txt
    python -m src.expression_context.sample_runs.build_ensembl_map hgnc_complete_set.txt \\
        --source-date 2026-12-08

The output keeps only Approved HGNC genes that have an Ensembl gene id:
``ensembl_gene_id<TAB>symbol<TAB>previous symbols (|-separated)``. Previous
symbols let the loader land on the symbol a statistics bundle uses when the
bundle predates a rename. ``#`` header lines carry the provenance (source URL,
source date, source SHA-256, row count, format version); the loader exposes
them as ``ensembl_map_provenance()``.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
from datetime import date
from pathlib import Path

SOURCE_URL = (
    "https://storage.googleapis.com/public-download-files/hgnc/tsv/tsv/hgnc_complete_set.txt"
)
FORMAT_VERSION = "1"
OUTPUT = Path(__file__).with_name("ensembl_hgnc.tsv.gz")


def build(source: Path, source_date: str, output: Path = OUTPUT) -> int:
    raw = source.read_bytes()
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
        f"# source: {SOURCE_URL}",
        f"# source_date: {source_date}",
        f"# source_sha256: {hashlib.sha256(raw).hexdigest()}",
        f"# built: {date.today().isoformat()}",
        f"# rows: {len(rows)}",
        "# license: HGNC data are freely available (https://www.genenames.org/about/license/)",
    ]
    body = "\n".join(header + ["ensembl_gene_id\tsymbol\tprev_symbols"] + ["\t".join(r) for r in rows])
    output.write_bytes(gzip.compress((body + "\n").encode("utf-8"), compresslevel=9, mtime=0))
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="hgnc_complete_set.txt")
    parser.add_argument("--source-date", required=True, help="the HGNC file's date (YYYY-MM-DD)")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    print(build(args.source, args.source_date, args.output))


if __name__ == "__main__":
    main()
