"""In-memory stand-in for AssessmentStore.read_snapshot (shared by the fake stores).

The SQL itself is covered on real MySQL by tests/test_assessment_run_lookup.py.
"""

from __future__ import annotations

from collections import Counter
from contextlib import asynccontextmanager


class FakeSnapshot:
    def __init__(self, signature, rows):
        self.signature = signature
        self._rows = rows  # (GeneAssessment, final_class, export_id, central_score)

    async def has_duplicate_genes(self):
        genes = [row[0].gene for row in self._rows]
        keys = Counter(g.symbol.upper() for g in genes) + Counter(g.hgnc_id for g in genes if g.hgnc_id)
        return max(keys.values(), default=0) > 1

    async def score_counts(self, final_classes, *, allow_synthetic, blinding_modes):
        scores = [
            score
            for record, final_class, _export_id, score in self._rows
            if final_class in final_classes
            and (allow_synthetic or not record.synthetic)
            and (blinding_modes is None or record.provenance.blinding_mode in blinding_modes)
        ]
        return len(scores), scores.count(None)

    async def fetch_rows(self, symbols, hgnc_ids):
        return [
            (record.model_dump_json(), *rest)
            for record, *rest in self._rows
            if record.gene.symbol.upper() in symbols or record.gene.hgnc_id in hgnc_ids
        ]


@asynccontextmanager
async def fake_read_snapshot(signature, rows):
    yield FakeSnapshot(signature if rows else None, rows)
