"""Walk-forward temporal validation for strategies.

Each fold selects a candidate using only its training window, freezes it and
evaluates it once on a later out-of-sample window.  OOS results are never fed
back into earlier selections.  Experiment records are persisted with the
existing ``ExperimentStore``; a separate ``.wfjson`` file stores the validation
summary without changing the experiment format.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .experiment_store import ExperimentStore, canonical_bytes, content_sha256
from .explorer import ExplorerResult, SearchGrid, SelectionCriteria, explore
from .runner import RunnerConfig, run_experiment
from .strategies import StrategySpec

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SUMMARY_SUFFIX = ".wfjson"
_AGG_KEYS = (
    "net_return",
    "max_drawdown",
    "sharpe",
    "profit_factor",
    "total_trades",
    "win_rate",
    "fees",
    "slippage",
)
# Conservative lookbacks of the existing indicators in features/indicators.py
# and features/engineering.py.  MACD needs slow+signal, ADX needs two chained
# EWM stages (DI then DX).
_CONDITION_LOOKBACKS = {
    "close": 1,
    "open": 1,
    "high": 1,
    "low": 1,
    "volume": 1,
    "ret_1": 2,
    "log_ret_1": 2,
    "high_low_range": 1,
    "close_open_diff": 1,
    "sma_20": 20,
    "ema_20": 20,
    "rsi_14": 14,
    "macd": 34,
    "macd_signal": 34,
    "macd_hist": 34,
    "atr_14": 28,
    "adx_14": 28,
    "bb_upper": 20,
    "bb_mid": 20,
    "bb_lower": 20,
    "vwap": 1,
    "vol_mean": 20,
    "vol_rel": 20,
    "vol_pct_change": 2,
    "vol_zscore": 20,
    "vol_anomaly": 20,
    "atr_norm": 28,
    "regime": 1,
}


class StrategyValidationError(Exception):
    """Base error for walk-forward validation."""


def required_warmup(strategy: StrategySpec, regime_config: Any) -> int:
    """Minimum causal history needed before a strategy can be evaluated."""

    columns: set[str] = set()
    for group in (strategy.entry_long, strategy.entry_short, strategy.exit_conditions):
        for condition in group:
            columns.add(condition.column)
            if isinstance(condition.value, str):
                columns.add(condition.value)
    unknown = sorted(c for c in columns if c not in _CONDITION_LOOKBACKS)
    if unknown:
        raise StrategyValidationError(f"unknown indicator lookback for columns: {unknown}")
    regime_lookback = max(
        int(regime_config.adx_period) * 2,
        int(regime_config.atr_period) * 2,
        int(regime_config.ema_span),
    )
    return max([regime_lookback] + [_CONDITION_LOOKBACKS[c] for c in columns])


@dataclass(frozen=True)
class WalkForwardSpec:
    validation_id: str = "wf"
    mode: str = "expanding"  # or "sliding"
    initial_train_size: int = 200
    train_window: int = 150
    test_size: int = 60
    step: int = 60
    gap: int = 5
    min_obs_per_window: int = 60
    min_folds: int = 2
    warmup_bars: int = 40
    research_fraction: float = 0.5
    validation_fraction: float = 0.25
    max_candidates: int = 8
    criteria: SelectionCriteria = field(default_factory=SelectionCriteria)

    def __post_init__(self) -> None:
        if not isinstance(self.validation_id, str) or not _ID_PATTERN.fullmatch(self.validation_id):
            raise ValueError("invalid validation_id")
        if self.mode not in ("expanding", "sliding"):
            raise ValueError("mode must be expanding or sliding")
        for name in ("initial_train_size", "train_window", "test_size", "step", "min_obs_per_window",
                     "min_folds", "warmup_bars", "max_candidates"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not isinstance(self.gap, int) or isinstance(self.gap, bool) or self.gap < 0:
            raise ValueError("gap must be a non-negative integer")
        if not 0 < self.research_fraction < 1 or not 0 < self.validation_fraction < 1:
            raise ValueError("fractions must be between 0 and 1")
        if self.research_fraction + self.validation_fraction >= 1.0:
            raise ValueError("training fractions must leave room for an internal final segment")
        if self.warmup_bars >= self.min_obs_per_window:
            raise ValueError("warmup_bars must be smaller than min_obs_per_window")


@dataclass(frozen=True)
class FoldBounds:
    fold_id: str
    train_start: int
    train_end: int
    test_start: int
    test_end: int


@dataclass(frozen=True)
class FoldResult:
    fold_id: str
    train_start: int
    train_end: int
    test_start: int
    test_end: int
    warmup_start: int
    evaluation_start: int
    evaluation_end: int
    selected_config_id: str | None
    config_hash: str | None
    data_hash: str | None
    training_experiment_id: str | None
    oos_experiment_id: str | None
    train_metrics: dict[str, Any]
    oos_metrics: dict[str, Any]
    invalid_reason: str | None = None


@dataclass(frozen=True)
class ValidationResult:
    validation_id: str
    spec: WalkForwardSpec
    folds: tuple[FoldResult, ...]
    aggregate_oos: dict[str, Any]
    warnings: tuple[str, ...]
    summary_path: str


def _iter_folds(n: int, spec: WalkForwardSpec) -> list[FoldBounds]:
    folds: list[FoldBounds] = []
    index = 0
    while True:
        if spec.mode == "expanding":
            train_start = 0
            train_end = spec.initial_train_size + index * spec.step
        else:
            train_start = index * spec.step
            train_end = train_start + spec.train_window
        test_start = train_end + spec.gap
        test_end = test_start + spec.test_size
        if test_end > n:
            break
        fold = FoldBounds(
            fold_id=f"{spec.validation_id}_f{index:03d}",
            train_start=train_start,
            train_end=train_end,
            test_start=test_start,
            test_end=test_end,
        )
        if len(folds) > 0 and fold.test_start <= folds[-1].test_end:
            raise StrategyValidationError("fold windows overlap")
        folds.append(fold)
        index += 1
    return folds


def _metric(metrics: dict[str, Any], key: str) -> Any:
    if key in metrics:
        return metrics[key]
    if key == "fees":
        return metrics.get("total_fees")
    if key == "slippage":
        return metrics.get("total_slippage")
    return None


def _aggregate(folds: tuple[FoldResult, ...]) -> dict[str, Any]:
    output: dict[str, Any] = {
        "n_folds": len(folds),
        "method": "mean of per-fold metrics; no concatenated OOS return series",
    }
    for key in _AGG_KEYS:
        values = [
            float(value)
            for fold in folds
            if (value := _metric(fold.oos_metrics, key)) is not None
            and isinstance(value, (int, float, np.integer, np.floating))
            and math.isfinite(float(value))
        ]
        output[f"{key}_mean"] = float(np.mean(values)) if values else None
        output[f"{key}_n"] = len(values)
    return output


def _write_summary(store: ExperimentStore, validation_id: str, payload: dict[str, Any]) -> Path:
    path = (store.root / f"{validation_id}{_SUMMARY_SUFFIX}").resolve()
    if path.parent != store.root:
        raise ValueError("summary path escapes store root")
    if path.exists():
        raise StrategyValidationError(f"validation summary already exists: {validation_id}")
    store.root.mkdir(parents=True, exist_ok=True)
    body = dict(payload)
    body["content_sha256"] = content_sha256(body)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=store.root, prefix=".tmp_wf_", suffix=_SUMMARY_SUFFIX, delete=False
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(canonical_bytes(body))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
    return path


def load_validation(store: ExperimentStore, validation_id: str) -> dict[str, Any]:
    """Load and integrity-check a stored validation summary."""

    if not isinstance(validation_id, str) or not _ID_PATTERN.fullmatch(validation_id):
        raise ValueError("invalid validation_id")
    path = (store.root / f"{validation_id}{_SUMMARY_SUFFIX}").resolve()
    if path.parent != store.root or not path.exists():
        raise StrategyValidationError(f"validation summary not found: {validation_id}")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StrategyValidationError("unreadable validation summary") from exc
    digest = body.get("content_sha256")
    content = {k: v for k, v in body.items() if k != "content_sha256"}
    if not isinstance(digest, str) or digest != content_sha256(content):
        raise StrategyValidationError("validation summary hash mismatch")
    return body


def validate_strategy_walk_forward(
    df: pd.DataFrame,
    base_spec: StrategySpec,
    grid: SearchGrid,
    base_config: RunnerConfig,
    store: ExperimentStore,
    spec: WalkForwardSpec | None = None,
) -> ValidationResult:
    """Run chronological walk-forward validation of a strategy grid."""

    cfg = spec or WalkForwardSpec()
    if df.empty:
        raise StrategyValidationError("empty dataframe")
    fold_bounds = _iter_folds(len(df), cfg)
    valid: list[FoldResult] = []
    invalid: list[FoldResult] = []

    for bounds in fold_bounds:
        train_len = bounds.train_end - bounds.train_start
        test_len = bounds.test_end - bounds.test_start
        if train_len < cfg.min_obs_per_window or test_len < cfg.min_obs_per_window:
            invalid.append(FoldResult(
                fold_id=bounds.fold_id,
                train_start=bounds.train_start,
                train_end=bounds.train_end,
                test_start=bounds.test_start,
                test_end=bounds.test_end,
                warmup_start=max(0, bounds.test_start - cfg.warmup_bars),
                evaluation_start=bounds.test_start,
                evaluation_end=bounds.test_end,
                selected_config_id=None,
                config_hash=None,
                data_hash=None,
                training_experiment_id=None,
                oos_experiment_id=None,
                train_metrics={},
                oos_metrics={},
                invalid_reason="insufficient observations",
            ))
            continue
        try:
            train_frame = df.iloc[bounds.train_start:bounds.train_end]
            warmup_start = max(0, bounds.test_start - cfg.warmup_bars)
            evaluation_start = bounds.test_start
            evaluation_end = bounds.test_end
            explorer_cfg = replace(
                base_config,
                experiment_id=f"{bounds.fold_id}_train",
                timeframe=base_config.timeframe,
            )
            exploration: ExplorerResult = explore(
                train_frame,
                base_spec,
                grid,
                explorer_cfg,
                store,
                research_fraction=cfg.research_fraction,
                validation_fraction=cfg.validation_fraction,
                gap=cfg.gap,
                max_candidates=cfg.max_candidates,
                criteria=cfg.criteria,
                id_prefix=bounds.fold_id,
            )
            if exploration.selected_config_id is None:
                raise StrategyValidationError("no candidate selected in training window")
            selected = next(
                c for c in exploration.candidates if c.config_id == exploration.selected_config_id
            )
            needed = required_warmup(selected.strategy, selected.regime_config)
            if cfg.warmup_bars < needed:
                raise StrategyValidationError(
                    f"warmup_bars={cfg.warmup_bars} below required {needed}"
                )
            training_summary = next(
                s for s in exploration.research if s["config_id"] == selected.config_id
            )
            # Extended OOS frame: historical context before evaluation_start is
            # used only to initialise causal features; no bar before the boundary
            # can trade because the runner suppresses it.
            oos_frame = df.iloc[warmup_start:evaluation_end]
            oos_config = replace(
                base_config,
                experiment_id=f"{bounds.fold_id}_oos",
                regime_config=selected.regime_config,
                warmup_bars=cfg.warmup_bars,
                evaluation_offset=cfg.warmup_bars,
            )
            oos_result = run_experiment(oos_frame, selected.strategy, oos_config)
            store.save(oos_result, selected.regime_config, oos_config)
            valid.append(FoldResult(
                fold_id=bounds.fold_id,
                train_start=bounds.train_start,
                train_end=bounds.train_end,
                test_start=bounds.test_start,
                test_end=bounds.test_end,
                warmup_start=warmup_start,
                evaluation_start=evaluation_start,
                evaluation_end=evaluation_end,
                selected_config_id=selected.config_id,
                config_hash=oos_result.config_hash,
                data_hash=oos_result.data_hash,
                training_experiment_id=training_summary["experiment_id"],
                oos_experiment_id=oos_result.experiment_id,
                train_metrics=dict(training_summary["metrics"]),
                oos_metrics=dict(oos_result.metrics),
            ))
        except Exception as exc:  # noqa: BLE001 - fold failures are recorded, not silently dropped
            invalid.append(FoldResult(
                fold_id=bounds.fold_id,
                train_start=bounds.train_start,
                train_end=bounds.train_end,
                test_start=bounds.test_start,
                test_end=bounds.test_end,
                warmup_start=max(0, bounds.test_start - cfg.warmup_bars),
                evaluation_start=bounds.test_start,
                evaluation_end=bounds.test_end,
                selected_config_id=None,
                config_hash=None,
                data_hash=None,
                training_experiment_id=None,
                oos_experiment_id=None,
                train_metrics={},
                oos_metrics={},
                invalid_reason=str(exc),
            ))

    if len(valid) < cfg.min_folds:
        raise StrategyValidationError(
            f"only {len(valid)} valid folds, minimum is {cfg.min_folds}"
        )

    warnings = [
        "warmup bars precede evaluation_start and never trade or enter OOS metrics",
        "context may overlap earlier OOS windows but only as raw historical input, never as results",
        "each OOS window is evaluated once and its result is never used for selection",
        "open positions are liquidated at evaluation_end by the existing engine rule",
        "no concatenated OOS return series is constructed; aggregate is the mean of fold metrics",
    ]
    warnings.extend(f"{f.fold_id}: {f.invalid_reason}" for f in invalid)

    folds_tuple = tuple(valid + invalid)
    aggregate = _aggregate(tuple(valid))
    payload = {
        "schema_version": 1,
        "validation_id": cfg.validation_id,
        "spec": asdict(cfg),
        "folds": [asdict(f) for f in folds_tuple],
        "aggregate_oos": aggregate,
        "warnings": warnings,
        "validation_id_hash": hashlib.sha256(canonical_bytes(asdict(cfg))).hexdigest(),
    }
    summary_path = _write_summary(store, cfg.validation_id, payload)

    return ValidationResult(
        validation_id=cfg.validation_id,
        spec=cfg,
        folds=folds_tuple,
        aggregate_oos=aggregate,
        warnings=tuple(warnings),
        summary_path=str(summary_path),
    )
