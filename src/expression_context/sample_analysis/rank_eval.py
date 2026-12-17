"""Compare ranking weights against curator grades (offline; changes nothing).

    python -m src.expression_context.sample_analysis.rank_eval grades.json

For every weight triple on a 0.05 grid (231 of them) each case is ranked with
the production selection, i.e. the list of at most 15 genes a report shows, in
display order. With leave-one-case-out, each case is scored with the weights
that maximise mean NDCG@15 - lambda * ||w - default||^2 on the other cases.
The shipped weights live in ``config.py`` and are only ever changed there, by
hand. Input format: ``docs/rna-sample-analysis.md``.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Dict, List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.expression_context.sample_analysis.config import DEFAULT_CONFIG, RankWeights
from src.expression_context.sample_analysis.ranking import RankItem, select

TOP_K = 15  # Metric cutoff, independent of the display capacity.
GRID_STEPS = 20  # 0.05
MIN_CASES = 3
DEFAULT_PENALTY = 0.1


class GradeFileError(ValueError):
    """The message is printed: it says where the problem is, never what the
    file contains (grades and candidates come from patient samples)."""


class CandidateRow(BaseModel):
    """The fields of a result's ``candidates`` the ranking depends on."""

    model_config = ConfigDict(allow_inf_nan=False)

    symbol: str
    fixed_target: bool
    a: float = Field(ge=0, le=1)
    l: float = Field(ge=0, le=1)  # noqa: E741
    o: Optional[float] = Field(default=None, ge=0, le=1)
    e: Optional[float] = Field(default=None, ge=0, le=1)
    z: Optional[float] = None

    @model_validator(mode="after")
    def _all_or_none(self) -> "CandidateRow":
        if len({self.o is None, self.e is None, self.z is None}) != 1:
            raise ValueError("o, e and z must be given together, or all be null")
        return self


class CaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    grades: Dict[str, Literal[0, 1, 2]]
    analysis: Optional[str] = None
    candidates: Optional[List[CandidateRow]] = None
    has_declared_cohort: bool = True  # for inline candidates


class GradeFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"]
    cases: List[CaseInput]


class Case(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    case_id: str
    grades: Dict[str, int]
    items: List[RankItem]
    has_declared_cohort: bool = True


_FIELDS = {name for model in (GradeFile, CaseInput, CandidateRow) for name in model.model_fields}


def _problem(exc: Exception) -> str:
    """What is wrong, without quoting the input: field names of the format,
    positions (from 0) and error types. Other keys, e.g. genes, show as ``*``."""
    if not isinstance(exc, ValidationError):
        return type(exc).__name__
    first = exc.errors(include_url=False, include_context=False, include_input=False)[0]
    where = ".".join(str(part) if isinstance(part, int) or part in _FIELDS else "*"
                     for part in first["loc"])
    if first["type"] == "value_error":  # raised by this module's own validator
        detail = "o, e and z must be given together, or all be null"
    else:
        detail = first["type"]
    return f"{detail} at {where or 'the top level'}"


def _load_analysis(path: Path) -> Tuple[List[CandidateRow], bool]:
    document = json.loads(path.read_bytes())
    document = document.get("result") or document  # an API response, or the bare result
    version = document.get("config", {}).get("version", DEFAULT_CONFIG.version)
    if version != DEFAULT_CONFIG.version:
        raise GradeFileError("analysis uses a different ranking version; rerun it before evaluation")
    has_declared_cohort = document.get("lineage", {}).get("z_reference", "declared") == "declared"
    return [CandidateRow.model_validate(row) for row in document["candidates"]], has_declared_cohort


_UNREADABLE = (OSError, KeyError, TypeError, AttributeError, ValueError)


def load_cases(path: Path) -> List[Case]:
    """Raises ``GradeFileError``. ``analysis`` paths are relative to the file.
    Cases are named by position: their ids could identify a sample."""
    try:
        parsed = GradeFile.model_validate_json(path.read_bytes())
    except _UNREADABLE as exc:
        raise GradeFileError(f"cannot read the grades: {_problem(exc)}") from None
    cases = []
    for number, case in enumerate(parsed.cases, start=1):
        if (case.analysis is None) == (case.candidates is None):
            raise GradeFileError(f"case number {number}: give either analysis or candidates")
        rows = case.candidates
        has_declared_cohort = case.has_declared_cohort
        if rows is None:
            try:
                rows, has_declared_cohort = _load_analysis(path.parent / case.analysis)
            except GradeFileError as exc:
                raise GradeFileError(f"case number {number}: {exc}") from None
            except _UNREADABLE as exc:
                raise GradeFileError(
                    f"case number {number}: cannot read its analysis: {_problem(exc)}") from None
        if len({row.symbol for row in rows}) != len(rows):
            raise GradeFileError(f"case number {number}: a candidate gene is listed twice")
        if not any(case.grades.values()):
            raise GradeFileError(f"case number {number}: no gene is graded 1 or 2")
        cases.append(Case(case_id=case.case_id, grades=case.grades,
                          has_declared_cohort=has_declared_cohort, items=[
            RankItem(symbol=r.symbol, fixed=r.fixed_target, a=r.a, l=r.l, o=r.o, e=r.e, z=r.z)
            for r in rows
        ]))
    if len({case.case_id for case in cases}) != len(cases):
        raise GradeFileError("case ids must be unique")
    if len(cases) < MIN_CASES:
        raise GradeFileError(f"at least {MIN_CASES} graded cases are needed, got {len(cases)}")
    return cases


def weight_grid(steps: int = GRID_STEPS) -> List[RankWeights]:
    return [
        RankWeights(outlier=i / steps, actionability=j / steps, lineage=(steps - i - j) / steps)
        for i in range(steps + 1) for j in range(steps + 1 - i)
    ]


def ranked_genes(case: Case, weights: RankWeights) -> List[str]:
    decisions = select(case.items, DEFAULT_CONFIG, weights,
                       has_declared_cohort=case.has_declared_cohort)
    chosen = [(d.rank, symbol) for symbol, d in decisions.items() if d.rank is not None]
    return [symbol for _, symbol in sorted(chosen)]


def _dcg(grades: Sequence[int]) -> float:
    return sum((2 ** grade - 1) / math.log2(i + 2) for i, grade in enumerate(grades))


def metrics(case: Case, weights: RankWeights) -> Tuple[float, Optional[float]]:
    """(NDCG@15, recall@15 of grade 2 or None without any). Ungraded genes
    count as 0; graded genes that cannot be shown still count in the ideal."""
    shown = ranked_genes(case, weights)[:TOP_K]
    ideal = sorted(case.grades.values(), reverse=True)[:TOP_K]
    must_show = {gene for gene, grade in case.grades.items() if grade == 2}
    ndcg = _dcg([case.grades.get(gene, 0) for gene in shown]) / _dcg(ideal)
    return ndcg, len(must_show & set(shown)) / len(must_show) if must_show else None


Scores = List[Tuple[float, Optional[float]]]  # one entry per case


def _mean(values: Sequence[Optional[float]]) -> Optional[float]:
    known = [v for v in values if v is not None]
    return sum(known) / len(known) if known else None


def _distance(weights: RankWeights) -> float:
    default = DEFAULT_CONFIG.weights
    return sum((getattr(weights, f) - getattr(default, f)) ** 2 for f in RankWeights.model_fields)


def _best(grid: List[RankWeights], table: List[Scores], rows: List[int], penalty: float) -> int:
    """Index of the best weights on ``rows``: penalised NDCG, then recall,
    then closeness to the defaults, then grid order."""
    def key(index: int):
        chosen = [table[index][row] for row in rows]
        objective = _mean([n for n, _ in chosen]) - penalty * _distance(grid[index])
        recall = _mean([r for _, r in chosen]) or 0.0
        return (-round(objective, 12), -round(recall, 12), _distance(grid[index]), index)

    return min(range(len(grid)), key=key)


def evaluate(cases: List[Case], penalty: float = DEFAULT_PENALTY) -> dict:
    grid = weight_grid()
    table = [[metrics(case, weights) for case in cases] for weights in grid]
    default = [metrics(case, DEFAULT_CONFIG.weights) for case in cases]
    everyone = list(range(len(cases)))

    def summary(scores: Scores) -> dict:
        return {"ndcg_at_15": _mean([n for n, _ in scores]),
                "recall_at_15_grade_2": _mean([r for _, r in scores])}

    folds, held_out = [], []
    for row, case in enumerate(cases):
        best = _best(grid, table, [other for other in everyone if other != row], penalty)
        held_out.append(table[best][row])
        folds.append({
            "held_out_case": case.case_id,
            "weights": grid[best].model_dump(),
            "held_out": summary([table[best][row]]),
            "default_weights": summary([default[row]]),
        })
    return {
        "config_version": DEFAULT_CONFIG.version,
        "n_cases": len(cases),
        "n_weight_combinations": len(grid),
        "penalty_lambda": penalty,
        "default_weights": DEFAULT_CONFIG.weights.model_dump(),
        "default_metrics": summary(default),
        "held_out_metrics": summary(held_out),
        "folds": folds,
        # In-sample: for information, not evidence that they are better.
        "weights_fitted_on_all_cases": grid[_best(grid, table, everyone, penalty)].model_dump(),
        "note": "The shipped weights were not changed.",
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="rank_eval", description=__doc__.split("\n", 1)[0])
    parser.add_argument("grades", type=Path, help="graded cases (JSON)")
    parser.add_argument("--penalty", type=float, default=DEFAULT_PENALTY, metavar="LAMBDA",
                        help="penalty on squared distance from the default weights (%(default)s)")
    args = parser.parse_args(argv)
    if not (math.isfinite(args.penalty) and args.penalty >= 0):
        parser.error("LAMBDA must be a finite number >= 0")
    try:
        cases = load_cases(args.grades)
    except GradeFileError as exc:
        print(f"rank_eval: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(evaluate(cases, args.penalty), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
