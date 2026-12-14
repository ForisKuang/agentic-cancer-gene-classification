"""Gene identifier → canonical HGNC symbol, from the active statistics bundle.

The bundle carries every gene's ``hugo_symbol`` and ``entrez_gene_id``
(``expression_context_stats``) and symbol aliases (``expression_context_aliases``).
It has no Ensembl identifiers, so Ensembl-only uploads stay unmapped unless an
``ensembl`` mapping is supplied (see docs, "Sample uploads").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Optional, Tuple

from src.expression_context.bundle_store import ALIASES_TABLE, STATS_TABLE


@dataclass
class GeneMapper:
    """Case-insensitive lookups; values are canonical symbols."""

    source: str
    symbols: Dict[str, str] = field(default_factory=dict)
    aliases: Dict[str, str] = field(default_factory=dict)
    entrez: Dict[str, str] = field(default_factory=dict)
    ensembl: Dict[str, str] = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return bool(self.symbols)

    @classmethod
    def unavailable(cls) -> "GeneMapper":
        return cls(source="unavailable")

    @classmethod
    def build(
        cls,
        source: str,
        genes: Iterable[Tuple[str, Optional[int]]],
        aliases: Iterable[Tuple[str, str]] = (),
        ensembl: Iterable[Tuple[str, str]] = (),
    ) -> "GeneMapper":
        mapper = cls(source=source)
        for symbol, entrez in genes:
            mapper.symbols[symbol.upper()] = symbol
            if entrez is not None:
                mapper.entrez[str(int(entrez))] = symbol
        for alias, symbol in aliases:
            mapper.aliases.setdefault(alias.upper(), symbol)
        for ensembl_id, symbol in ensembl:
            mapper.ensembl[ensembl_id.upper()] = symbol
        return mapper

    def map(self, gene_id: str, id_type: str) -> Optional[str]:
        if id_type == "symbol":
            if not self.available:
                return gene_id  # nothing to validate against: keep as given
            key = gene_id.upper()
            return self.symbols.get(key) or self.aliases.get(key)
        if id_type == "entrez":
            return self.entrez.get(gene_id)
        if id_type == "ensembl":
            return self.ensembl.get(gene_id.upper())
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
