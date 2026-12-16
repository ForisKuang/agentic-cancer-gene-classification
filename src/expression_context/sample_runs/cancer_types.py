"""Resolve a declared cancer type to one of the module's TCGA cohort codes.

Known names come from what the module already ships: the cohort codes and
display names in ``sheet_cancer_names.json`` and the curated phrases and
abbreviations in ``tumor_aliases.COHORT_NAMES``. Matching is on the whole
input, case-insensitive, with spaces, hyphens and underscores interchangeable
("TCGA-BRCA", "brca", "Breast cancer" and "TNBC" all resolve to BRCA). COAD
and READ resolve to COADREAD. A name shared by several cohorts (e.g. NSCLC)
is ambiguous and rejected.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Dict, List, Set

from src.expression_context.csv_export import load_sheet_cancer_names
from src.expression_context.sample_runs.models import CancerTypeOption
from src.expression_context.tumor_aliases import COHORT_NAMES

_EXTRA = {"COAD": "COADREAD", "READ": "COADREAD"}
_SEPARATORS = re.compile(r"[\s_\-]+")


class UnknownCancerType(ValueError):
    pass


class AmbiguousCancerType(ValueError):
    def __init__(self, value: str, candidates: List[str]) -> None:
        super().__init__(
            f"Cancer type {value!r} matches several cohorts ({', '.join(candidates)}); "
            "use a cohort code."
        )
        self.candidates = candidates


def _norm(text: str) -> str:
    key = _SEPARATORS.sub(" ", (text or "").strip().casefold()).strip()
    if key.startswith("tcga "):
        key = key[5:]
    return key


@lru_cache(maxsize=1)
def cancer_type_names() -> Dict[str, str]:
    """Cohort code -> display name, in code order."""
    names = load_sheet_cancer_names()
    for code in COHORT_NAMES:
        names.setdefault(code, code)
    return dict(sorted(names.items()))


@lru_cache(maxsize=1)
def _index() -> Dict[str, Set[str]]:
    index: Dict[str, Set[str]] = {}

    def add(term: str, code: str) -> None:
        index.setdefault(_norm(term), set()).add(code)

    for code, name in cancer_type_names().items():
        add(code, code)
        add(name, code)
    for code, names in COHORT_NAMES.items():
        for term in names.phrases + names.abbreviations:
            add(term, code)
    for alias, code in _EXTRA.items():
        add(alias, code)
    # A code always means its own cohort, even if a phrase elsewhere shares it.
    for code in cancer_type_names():
        index[_norm(code)] = {code}
    return index


def cancer_type_options() -> List[CancerTypeOption]:
    return [CancerTypeOption(code=c, name=n) for c, n in cancer_type_names().items()]


def resolve_cancer_type(value: str) -> str:
    key = _norm(value)
    if not key:
        raise UnknownCancerType("A cancer type is required.")
    codes = _index().get(key)
    if not codes:
        raise UnknownCancerType(
            f"Unknown cancer type {value.strip()!r}; use one of the TCGA cohort codes "
            f"({', '.join(cancer_type_names())}) or their names."
        )
    if len(codes) > 1:
        raise AmbiguousCancerType(value.strip(), sorted(codes))
    return next(iter(codes))
