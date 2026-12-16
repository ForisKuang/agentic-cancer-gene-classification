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


def cdkn2a_source(source: str) -> Literal["p14arf", "p16", "gene"]:
    """Classify a source in the context of a CDKN2A call."""
    key = source.upper()
    if key in {"CDKN2AP16INK4A", "P16INK4A", "P16", "INK4A", "P16-INK4A"}:
        return "p16"
    if "ARF" in key or "P14" in key:
        return "p14arf"
    return "gene"


def cdkn2a_reason(source: str, target: str | None) -> str | None:
    """Only allow known CDKN2A names to inherit its reading frame."""
    resolved = canonical(source)
    if target != "CDKN2A" and resolved in GENES and resolved != "CDKN2A":
        return None
    kind = cdkn2a_source(source)
    if kind == "p14arf":
        return "p14arf_reading_frame"
    if target == "CDKN2A" and source and kind == "gene" and resolved != "CDKN2A":
        return "gene_id_mismatch"
    return None


def resolve(symbol: str, *, sequence: bool = False, mapped: str | None = None) -> str:
    """Keep non-symbol text local even if the row also contains an Entrez ID."""
    key = symbol.upper()
    if sequence and cdkn2a_reason(symbol, mapped):
        return symbol
    kind = cdkn2a_source(key)
    if kind == "p16" or (
        kind == "p14arf"
        and not sequence
        and mapped in (None, "CDKN2A")
        and canonical(key) not in GENES
    ):
        return "CDKN2A"
    if key in GENES:
        return key
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{0,63}", symbol):
        return symbol
    return canonical(mapped or symbol)
