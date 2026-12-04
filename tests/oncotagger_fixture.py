"""Build the SYNTHETIC OncoTagger export tarball from tests/fixtures/oncotagger_export/.

Everything in that directory is invented (see its README.md). Gene records are
written BEFORE the TSVs so the converter's two-pass ordering is exercised, and
tags/ and site/ are included to prove they are ignored.

    python -m tests.oncotagger_fixture <out_dir> [YYYYMMDD]
"""

from __future__ import annotations

import io
import json
import sys
import tarfile
from pathlib import Path
from typing import Callable, Dict, Optional

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "oncotagger_export"
DEFAULT_DATE = "20261101"
TAG_MARKER = "SYNTHETIC_TAG_MARKER_DO_NOT_LEAK"


def _ordered_members() -> list[Path]:
    files = sorted(p for p in FIXTURE_DIR.rglob("*") if p.is_file() and p.name != "README.md")
    records = [p for p in files if "/genes/" in p.as_posix()]
    tags_site = [p for p in files if p.relative_to(FIXTURE_DIR).parts[0] in ("tags", "site")]
    tsvs = [p for p in files if p.suffix == ".tsv" and p not in tags_site]
    rest = [p for p in files if p not in records and p not in tags_site and p not in tsvs]
    # tags/ first, then gene records, then the TSVs LAST.
    return tags_site + rest + records + tsvs


def build_tarball(
    out_dir: Path,
    export_date: str = DEFAULT_DATE,
    *,
    mutate: Optional[Callable[[str, bytes], Optional[bytes]]] = None,
    extra: Optional[Dict[str, bytes]] = None,
) -> Path:
    """Write ``oncotagger_outputs_<date>.tar.gz`` into ``out_dir`` and return its path.

    ``mutate(relative_name, data)`` may return replacement bytes (or None to drop
    the member); ``extra`` adds members (relative name -> bytes) after the rest.
    """
    top = f"oncotagger_outputs_{export_date}"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{top}.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        members = [
            (p.relative_to(FIXTURE_DIR).as_posix(), p.read_bytes()) for p in _ordered_members()
        ]
        members += list((extra or {}).items())
        for relative, data in members:
            if mutate is not None:
                data = mutate(relative, data)
                if data is None:
                    continue
            info = tarfile.TarInfo(f"{top}/{relative}")
            info.size = len(data)
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return path


def gene_record(symbol: str) -> dict:
    for path in FIXTURE_DIR.rglob(f"genes/{symbol}.json"):
        return json.loads(path.read_text())
    raise KeyError(symbol)


if __name__ == "__main__":  # pragma: no cover
    print(build_tarball(Path(sys.argv[1]), *(sys.argv[2:3] or [DEFAULT_DATE])))
