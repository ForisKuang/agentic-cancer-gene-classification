"""Gene identifier → canonical HGNC symbol.

- Symbols and Entrez ids: the active statistics bundle (``expression_context_stats``
  carries every gene's ``hugo_symbol`` and ``entrez_gene_id``;
  ``expression_context_aliases`` its symbol aliases).
- Ensembl gene ids: the shipped ``ensembl_hgnc.tsv.gz`` (HGNC approved
  symbol + previous symbols per Ensembl id; provenance in its ``#`` header,
  rebuilt with ``build_ensembl_map.py``). An Ensembl id maps to the first of
  its HGNC symbols the bundle knows (directly or as an alias); with no bundle
  loaded, to the approved symbol. Ensembl ids HGNC assigns to several genes
  are left unmapped.

Every loader (``MySQLGeneMapSource``, ``InMemoryGeneMapSource``) and
``GeneMapper.unavailable()`` include the Ensembl table.
"""

from __future__ import annotations

import gzip
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, Optional, Tuple

from src.expression_context.bundle_store import ALIASES_TABLE, STATS_TABLE

ENSEMBL_MAP_PATH = Path(__file__).with_name("ensembl_hgnc.tsv.gz")

EnsemblTable = Dict[str, Tuple[str, ...]]  # ENSG id -> (approved symbol, *previous symbols)


@lru_cache(maxsize=1)
def _load_ensembl_file() -> Tuple[EnsemblTable, Dict[str, str]]:
    table: Dict[str, Tuple[str, ...]] = {}
    ambiguous = set()
    provenance: Dict[str, str] = {}
    with gzip.open(ENSEMBL_MAP_PATH, "rt", encoding="utf-8") as handle:
        for line in handle:
            line = line.rstrip("\n")
            if line.startswith("#"):
                key, sep, value = line[1:].partition(":")
                if sep:
                    provenance[key.strip()] = value.strip()
                continue
            if not line or line.startswith("ensembl_gene_id\t"):
                continue
            ensembl, symbol, previous = (line.split("\t") + [""])[:3]
            names = (symbol,) + tuple(p for p in previous.split("|") if p)
            if ensembl in table:
                ambiguous.add(ensembl)
            table[ensembl] = names
    for ensembl in ambiguous:
        del table[ensembl]
    provenance["ambiguous_ids_dropped"] = str(len(ambiguous))
    return table, provenance


def ensembl_table() -> EnsemblTable:
    return _load_ensembl_file()[0]


def ensembl_map_provenance() -> Dict[str, str]:
    return dict(_load_ensembl_file()[1])


def _hgnc_symbols(table: EnsemblTable) -> FrozenSet[str]:
    """Upper-cased approved and previous HGNC symbols in an Ensembl table."""
    return frozenset(name.upper() for names in table.values() for name in names)


@lru_cache(maxsize=1)
def _shipped_hgnc_symbols() -> FrozenSet[str]:
    return _hgnc_symbols(ensembl_table())


@dataclass
class GeneMapper:
    """Case-insensitive lookups; values are canonical symbols."""

    source: str
    symbols: Dict[str, str] = field(default_factory=dict)
    aliases: Dict[str, str] = field(default_factory=dict)
    entrez: Dict[str, str] = field(default_factory=dict)
    ensembl: EnsemblTable = field(default_factory=dict)

    @property
    def available(self) -> bool:
        """Whether a bundle backs symbol and Entrez lookups."""
        return bool(self.symbols)

    @classmethod
    def unavailable(cls, ensembl: Optional[EnsemblTable] = None) -> "GeneMapper":
        return cls(source="unavailable", ensembl=ensembl_table() if ensembl is None else ensembl)

    @classmethod
    def build(
        cls,
        source: str,
        genes: Iterable[Tuple[str, Optional[int]]],
        aliases: Iterable[Tuple[str, str]] = (),
        ensembl: Optional[EnsemblTable] = None,
    ) -> "GeneMapper":
        mapper = cls(source=source, ensembl=ensembl_table() if ensembl is None else ensembl)
        for symbol, entrez in genes:
            mapper.symbols[symbol.upper()] = symbol
            if entrez is not None:
                mapper.entrez[str(int(entrez))] = symbol
        for alias, symbol in aliases:
            mapper.aliases.setdefault(alias.upper(), symbol)
        return mapper

    def _hgnc(self) -> FrozenSet[str]:
        cached = getattr(self, "_hgnc_cache", None)
        if cached is None:
            cached = (_shipped_hgnc_symbols() if self.ensembl is ensembl_table()
                      else _hgnc_symbols(self.ensembl))
            self._hgnc_cache = cached
        return cached

    def is_known(self, gene_id: str, id_type: str) -> bool:
        """Whether ``gene_id`` (normalized) names a known gene: in the bundle
        (symbols, aliases, Entrez ids) or in the shipped HGNC table (approved
        and previous symbols, Ensembl ids). Unlike ``map`` this never assumes a
        symbol is valid just because no bundle is loaded."""
        if id_type == "symbol":
            return self._symbol(gene_id) is not None or gene_id.upper() in self._hgnc()
        if id_type == "ensembl":
            return gene_id.upper() in self.ensembl
        if id_type == "entrez":
            return gene_id in self.entrez
        return False

    def _symbol(self, name: str) -> Optional[str]:
        key = name.upper()
        return self.symbols.get(key) or self.aliases.get(key)

    def map(self, gene_id: str, id_type: str) -> Optional[str]:
        if id_type == "symbol":
            if not self.available:
                return gene_id  # nothing to validate against: keep as given
            return self._symbol(gene_id)
        if id_type == "entrez":
            return self.entrez.get(gene_id)
        if id_type == "ensembl":
            names = self.ensembl.get(gene_id.upper())
            if not names:
                return None
            if not self.available:
                return names[0]
            for name in names:
                symbol = self._symbol(name)
                if symbol is not None:
                    return symbol
            return None
        return None


class MySQLGeneMapSource:
    """Reads one bundle's genes and aliases with the module's pool (read-only)."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def load(self, bundle_tag: str) -> GeneMapper:
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    f"SELECT hugo_symbol, entrez_gene_id FROM {STATS_TABLE} WHERE bundle_tag = %s",
                    (bundle_tag,),
                )
                genes = list(await cursor.fetchall())
                await cursor.execute(
                    f"SELECT alias, hugo_symbol FROM {ALIASES_TABLE} WHERE bundle_tag = %s",
                    (bundle_tag,),
                )
                aliases = list(await cursor.fetchall())
        return GeneMapper.build(f"bundle:{bundle_tag}", genes, aliases)


class InMemoryGeneMapSource:
    """Reads an ``InMemoryBundleStore`` (tests and local runs)."""

    def __init__(self, bundles: Any) -> None:
        self._bundles = bundles

    async def load(self, bundle_tag: str) -> GeneMapper:
        genes = [
            (symbol, entrez)
            for (tag, symbol), (entrez, _doc) in self._bundles.genes.items()
            if tag == bundle_tag
        ]
        aliases = [
            (alias, symbol)
            for (tag, alias), symbol in self._bundles.aliases.items()
            if tag == bundle_tag
        ]
        return GeneMapper.build(f"bundle:{bundle_tag}", genes, aliases)
