"""Normalize only unambiguous retired HGNC symbols from the pinned RNA map."""

import re
from functools import cache
from pathlib import Path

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


P14 = {"CDKN2AP14ARF", "P14ARF"}
P16 = {"CDKN2AP16INK4A", "P16INK4A"}


def cdkn2a_reason(source: str, target: str | None) -> str | None:
    """Only allow known CDKN2A names to inherit its reading frame."""
    key = source.upper()
    if (
        not key
        or key == "CDKN2A"
        or key in P16 | {"P16", "INK4A", "P16-INK4A"}
        or (target == "CDKN2A" and _previous().get(key) == "CDKN2A")
    ):
        return None
    resolved = canonical(key)
    if target == "CDKN2A" or resolved == "CDKN2A" or resolved not in GENES:
        if "ARF" in key or "P14" in key:
            return "p14arf_reading_frame"
        if target == "CDKN2A":
            return "gene_id_mismatch"
    return None


def resolve(symbol: str, *, sequence: bool = False, mapped: str | None = None) -> str:
    """Keep non-symbol text local even if the row also contains an Entrez ID."""
    key = symbol.upper()
    if sequence and cdkn2a_reason(symbol, mapped):
        return symbol
    if key in P14:
        return "CDKN2A"
    if key in P16:
        return "CDKN2A"
    if key in GENES:
        return key
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{0,63}", symbol):
        return symbol
    return canonical(mapped or symbol)
