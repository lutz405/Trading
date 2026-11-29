"""Systematic, reproducible strategy exploration with strict temporal separation.

The explorer generates candidate ``StrategySpec`` values from an explicit grid,
runs each candidate through the existing ``run_experiment`` on a research
segment, confirms the selected candidate on a separated validation segment, and
only then evaluates the final segment.  The final segment is never used for
parameter selection.
"""

from __future__ import annotations

import hashlib
import itertools
import math
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import numpy as np
import pandas as pd

from .experiment_store import ExperimentStore, canonical_bytes
from .regimes import REGIME_LABELS, RegimeConfig
from .runner import ExperimentResult, RunnerConfig, run_experiment
from .strategies import Condition, StrategySpec


class ExplorationError(Exception):
    """A candidate could not be executed or persisted."""


@dataclass(frozen=True)
class SearchGrid:
    """Explicit variation axes; no implicit tuning is performed."""

    condition_values: dict[tuple[str, str], tuple[float | str, ...]] = field(default_factory=dict)
    entry_min_confirmations: tuple[int, ...] = ()
    exit_match: tuple[str, ...] = ()
    allowed_regimes: tuple[tuple[str, ...], ...] = ()
    direction: tuple[str, ...] = ()
    regime_adx_thresholds: tuple[float, ...] = ()
    regime_atr_norm_thresholds: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        for key, values in self.condition_values.items():
            if not isinstance(key, tuple) or len(key) != 2 or not values:
                raise ValueError("condition_values keys must be (column, op) with values")
        for regime in self.allowed_regimes:
            if not isinstance(regime, tuple) or any(r not in REGIME_LABELS for r in regime):
                raise ValueError("invalid allowed_regimes axis")


@dataclass(frozen=True)
class PeriodSplit:
    research: pd.DataFrame
    validation: pd.DataFrame
    final: pd.DataFrame
    research_end: int
    validation_start: int
    validation_end: int
    final_start: int


@dataclass(frozen=True)
class SelectionCriteria:
    min_trades: int = 5
    max_drawdown: float | None = 0.25
    objective: str = "sharpe"

    def __post_init__(self) -> None:
        if not isinstance(self.min_trades, int) or isinstance(self.min_trades, bool) or self.min_trades < 1:
            raise ValueError("min_trades must be a positive integer")
        if self.max_drawdown is not None:
            value = float(self.max_drawdown)
            if not np.isfinite(value) or value < 0:
                raise ValueError("max_drawdown must be finite and non-negative")
        if self.objective not in ("sharpe", "profit_factor", "net_return", "win_rate"):
            raise ValueError(f"unsupported objective: {self.objective}")


@dataclass(frozen=True)
class Candidate:
    config_id: str
    strategy: StrategySpec
    regime_config: RegimeConfig


@dataclass(frozen=True)
class ExplorerResult:
    candidates: tuple[Candidate, ...]
    research: tuple[dict[str, Any], ...]
    validation: tuple[dict[str, Any], ...]
    selected_config_id: str | None
    validation_ok: bool
    final_experiment_id: str | None
    comparison: dict[str, Any] | None
    warnings: tuple[str, ...]


def _sort_key(value: Any) -> tuple[bool, str]:
    return (isinstance(value, str), str(value))


def _candidate_payload(strategy: StrategySpec, regime: RegimeConfig) -> dict[str, Any]:
    return {"strategy": asdict(strategy), "regime_config": asdict(regime)}


def _replace_values(conditions: tuple[Condition, ...], choices: dict[tuple[str, str], Any]) -> tuple[Condition, ...]:
    return tuple(
        replace(condition, value=choices[(condition.column, condition.op)])
        if (condition.column, condition.op) in choices
        else condition
        for condition in conditions
    )


def generate_candidates(
    base_spec: StrategySpec,
    base_regime: RegimeConfig,
    grid: SearchGrid,
    max_candidates: int,
) -> tuple[Candidate, ...]:
    """Generate deterministic, de-duplicated candidates from an explicit grid."""

    if not isinstance(max_candidates, int) or isinstance(max_candidates, bool) or max_candidates < 1:
        raise ValueError("max_candidates must be a positive integer")

    known_keys = {
        (c.column, c.op)
        for group in (base_spec.entry_long, base_spec.entry_short, base_spec.exit_conditions)
        for c in group
    }
    unknown = sorted(set(grid.condition_values) - known_keys)
    if unknown:
        raise ValueError(f"condition axes not present in base strategy: {unknown}")

    axes: list[tuple[str, tuple[Any, ...]]] = []
    for key in sorted(grid.condition_values):
        axes.append((str(key), tuple(sorted(grid.condition_values[key], key=_sort_key))))
    for name in ("entry_min_confirmations", "exit_match", "allowed_regimes", "direction",
                 "regime_adx_thresholds", "regime_atr_norm_thresholds"):
        values = getattr(grid, name)
        if values:
            axes.append((name, tuple(sorted(values, key=_sort_key))))

    if not axes:
        axes.append(("base", (None,)))

    total = 1
    for _, values in axes:
        total *= len(values)
    if total > max_candidates:
        raise ValueError(f"grid expands to {total} candidates, above max_candidates={max_candidates}")

    candidates: dict[str, Candidate] = {}
    for combination in itertools.product(*(values for _, values in axes)):
        choices = {name: value for (name, _), value in zip(axes, combination)}
        condition_choices = {
            grid_key: choices[str(grid_key)] for grid_key in grid.condition_values
        }
        strategy = replace(
            base_spec,
            entry_long=_replace_values(base_spec.entry_long, condition_choices),
            entry_short=_replace_values(base_spec.entry_short, condition_choices),
            exit_conditions=_replace_values(base_spec.exit_conditions, condition_choices),
            entry_min_confirmations=choices.get("entry_min_confirmations", base_spec.entry_min_confirmations),
            exit_match=choices.get("exit_match", base_spec.exit_match),
            allowed_regimes=tuple(choices.get("allowed_regimes", base_spec.allowed_regimes)),
            direction=choices.get("direction", base_spec.direction),
        )
        regime = replace(
            base_regime,
            adx_threshold=float(choices.get("regime_adx_thresholds", base_regime.adx_threshold)),
            atr_norm_threshold=float(
                choices.get("regime_atr_norm_thresholds", base_regime.atr_norm_threshold)
            ),
        )
        config_id = hashlib.sha256(canonical_bytes(_candidate_payload(strategy, regime))).hexdigest()
        strategy = replace(strategy, id=f"{base_spec.id}_{config_id[:8]}")
        candidates.setdefault(config_id, Candidate(config_id, strategy, regime))

    if len(candidates) > max_candidates:
        raise ValueError(f"unique candidates exceed max_candidates={max_candidates}")
    return tuple(candidates[key] for key in sorted(candidates))


def split_periods(
    df: pd.DataFrame,
    research_fraction: float = 0.5,
    validation_fraction: float = 0.2,
    gap: int = 5,
) -> PeriodSplit:
    """Split a chronologically ordered frame into research/validation/final.

    Gaps are dropped rows between segments, so no observation is shared and no
    future information can enter an earlier segment.
    """

    for name, value in (("research_fraction", research_fraction), ("validation_fraction", validation_fraction)):
        if not np.isfinite(float(value)) or not 0 < float(value) < 1:
            raise ValueError(f"{name} must be between 0 and 1")
    if float(research_fraction) + float(validation_fraction) >= 1.0:
        raise ValueError("research and validation fractions must leave room for the final period")
    if not isinstance(gap, int) or isinstance(gap, bool) or gap < 0:
        raise ValueError("gap must be a non-negative integer")

    n = len(df)
    research_end = int(n * float(research_fraction))
    validation_start = research_end + gap
    validation_end = validation_start + int(n * float(validation_fraction))
    final_start = validation_end + gap
    if validation_start >= n or validation_end >= n or final_start >= n:
        raise ValueError("insufficient rows for temporal split with configured gaps")
    return PeriodSplit(
        research=df.iloc[:research_end].copy(),
        validation=df.iloc[validation_start:validation_end].copy(),
        final=df.iloc[final_start:].copy(),
        research_end=research_end,
        validation_start=validation_start,
        validation_end=validation_end,
        final_start=final_start,
    )


def _summary(result: ExperimentResult, candidate: Candidate, stage: str) -> dict[str, Any]:
    return {
        "stage": stage,
        "config_id": candidate.config_id,
        "experiment_id": result.experiment_id,
        "config_hash": result.config_hash,
        "data_hash": result.data_hash,
        "timeframe": result.timeframe,
        "period_start": result.period_start,
        "period_end": result.period_end,
        "strategy_id": candidate.strategy.id,
        "regime_config": asdict(candidate.regime_config),
        "metrics": dict(result.metrics),
        "non_finite_metrics": tuple(result.non_finite_metrics),
    }


def _run_candidate(
    frame: pd.DataFrame,
    candidate: Candidate,
    base_config: RunnerConfig,
    store: ExperimentStore,
    stage: str,
    id_prefix: str,
) -> tuple[ExperimentResult, RunnerConfig]:
    experiment_id = f"{id_prefix}_{stage}_{candidate.config_id[:16]}"
    config = replace(base_config, experiment_id=experiment_id, regime_config=candidate.regime_config)
    try:
        result = run_experiment(frame, candidate.strategy, config)
        store.save(result, candidate.regime_config, config)
    except Exception as exc:
        raise ExplorationError(f"candidate {candidate.config_id} failed in {stage}: {exc}") from exc
    return result, config


def _eligible(summary: dict[str, Any], criteria: SelectionCriteria) -> bool:
    metrics = summary["metrics"]
    trades = metrics.get("total_trades")
    if not isinstance(trades, (int, float)) or float(trades) < criteria.min_trades:
        return False
    drawdown = metrics.get("max_drawdown")
    if (
        criteria.max_drawdown is not None
        and isinstance(drawdown, (int, float))
        and float(drawdown) > float(criteria.max_drawdown)
    ):
        return False
    score = metrics.get(criteria.objective)
    return isinstance(score, (int, float, np.integer, np.floating)) and math.isfinite(float(score))


def explore(
    df: pd.DataFrame,
    base_spec: StrategySpec,
    grid: SearchGrid,
    base_config: RunnerConfig,
    store: ExperimentStore,
    *,
    research_fraction: float = 0.5,
    validation_fraction: float = 0.2,
    gap: int = 5,
    max_candidates: int = 16,
    criteria: SelectionCriteria | None = None,
    id_prefix: str = "explore",
) -> ExplorerResult:
    """Generate, run, persist and compare strategy candidates chronologically."""

    selection = criteria or SelectionCriteria()
    candidates = generate_candidates(base_spec, base_config.regime_config, grid, max_candidates)
    periods = split_periods(df, research_fraction, validation_fraction, gap)

    research: list[dict[str, Any]] = []
    validation: list[dict[str, Any]] = []
    research_ids: dict[str, str] = {}

    for candidate in candidates:
        result, _ = _run_candidate(
            periods.research, candidate, base_config, store, "research", id_prefix
        )
        research.append(_summary(result, candidate, "research"))
        research_ids[candidate.config_id] = result.experiment_id

    eligible = [s for s in research if _eligible(s, selection)]
    selected_id: str | None = None
    validation_ok = False
    comparison: dict[str, Any] | None = None
    final_experiment_id: str | None = None

    if eligible:
        selected = max(
            eligible,
            key=lambda s: (float(s["metrics"][selection.objective]), s["config_id"]),
        )
        selected_id = selected["config_id"]
        candidate_by_id = {c.config_id: c for c in candidates}
        selected_candidate = candidate_by_id[selected_id]
        validation_result, _ = _run_candidate(
            periods.validation, selected_candidate, base_config, store, "validation", id_prefix
        )
        validation.append(_summary(validation_result, selected_candidate, "validation"))
        validation_ok = _eligible(validation[-1], selection)

    # The final segment is accessed only after research selection and validation.
    if selected_id is not None and validation_ok:
        candidate_by_id = {c.config_id: c for c in candidates}
        selected_candidate = candidate_by_id[selected_id]
        final_result, _ = _run_candidate(
            periods.final, selected_candidate, base_config, store, "final", id_prefix
        )
        final_experiment_id = final_result.experiment_id
        comparison = store.compare(research_ids[selected_id], final_experiment_id)

    warnings = (
        "final period excluded from parameter selection",
        f"temporal gap of {gap} rows between segments",
        "walk-forward in current runner evaluates ML models only, not strategies",
    )
    return ExplorerResult(
        candidates=candidates,
        research=tuple(research),
        validation=tuple(validation),
        selected_config_id=selected_id,
        validation_ok=validation_ok,
        final_experiment_id=final_experiment_id,
        comparison=comparison,
        warnings=warnings,
    )
