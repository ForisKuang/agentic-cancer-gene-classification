"""Normalize only unambiguous retired HGNC symbols from the pinned RNA map."""

import re
from functools import cache
from pathlib import Path
from typing import Literal

from ..sample_runs.gene_map import ensembl_table

_SOURCE = Path(__file__).parents[1] / "adc_knowledge/data/hgnc_approved_symbols.txt"
GENES = frozenset(
    line for line in _SOURCE.read_text().splitlines() if line and not line.startswith("#")
)


@cache
def _previous() -> dict[str, str]:
    targets: dict[str, set[str]] = {}
    for current, *previous in ensembl_table().values():
        for old in previous:
            targets.setdefault(old.upper(), set()).add(current)
    return {old: next(iter(names)) for old, names in targets.items() if len(names) == 1}


def canonical(symbol: str) -> str:
    symbol = symbol.upper()
    if symbol in GENES:
        return symbol
    return _previous().get(symbol, symbol)


CDKN2A_TRANSCRIPTS: dict[str, Literal["p14arf", "p16"]] = {
    "CDKN2AP16INK4A": "p16",
    "P16INK4A": "p16",
    "P16": "p16",
    "INK4A": "p16",
    "P16-INK4A": "p16",
    "CDKN2AP14ARF": "p14arf",
    "P14ARF": "p14arf",
    "P14-ARF": "p14arf",
    "ARF": "p14arf",
    "CDKN2A-P14ARF": "p14arf",
    "P14": "p14arf",
    "P19ARF": "p14arf",
    "CDKN2A.P14ARF": "p14arf",
}


def cdkn2a_source(source: str) -> Literal["p14arf", "p16", "gene"]:
    """Only whole transcript names establish a CDKN2A identity."""
    return CDKN2A_TRANSCRIPTS.get(source.upper(), "gene")


def transcript_mismatch(source: str | None, target: str | None) -> bool:
    return bool(
        source
        and target
        and source.upper() != target.upper()
        and cdkn2a_source(source) != "gene"
        and canonical(target) != "CDKN2A"
    )


def cdkn2a_reason(source: str, target: str | None) -> str | None:
    """Broad matches may withhold an existing CDKN2A call, never assign one."""
    kind = cdkn2a_source(source)
    if transcript_mismatch(source, target):
        return "gene_id_mismatch"
    if kind == "p14arf":
        return "p14arf_reading_frame"
    if target == "CDKN2A" and source and kind == "gene" and canonical(source) != "CDKN2A":
        if "ARF" in source.upper() or "P14" in source.upper():
            return "p14arf_reading_frame"
        return "gene_id_mismatch"
    return None


def resolve(symbol: str, *, sequence: bool = False, mapped: str | None = None) -> str:
    """Keep non-symbol text local even if the row also contains an Entrez ID."""
    key = symbol.upper()
    kind = cdkn2a_source(key)
    if kind != "gene":
        if mapped and canonical(mapped) != "CDKN2A":
            return canonical(mapped)
        return symbol if sequence and kind == "p14arf" else "CDKN2A"
    if sequence and cdkn2a_reason(symbol, mapped):
        return symbol
    if key in GENES:
        return key
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{0,63}", symbol):
        return symbol
    return canonical(mapped or symbol)
