"""Normalize only unambiguous retired HGNC symbols from the pinned RNA map."""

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
