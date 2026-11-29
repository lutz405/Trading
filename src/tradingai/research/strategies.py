"""Deterministic, parameterised strategy engine for quantitative research.

A strategy emits one signal per bar.  Signals are computed from information
available at the close of that bar and are **executable no earlier than the
next valid bar**.  The module deliberately performs no optimisation, no model
inference and no order execution; it only produces reproducible signals that a
future research runner can feed into ``BacktestEngine`` or ``PaperBroker``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd

from tradingai.features.engineering import build_features

from .regimes import REGIME_LABELS

SignalName = Literal["LONG", "SHORT", "FLAT", "ABSTAIN"]
Direction = Literal["long", "short", "both"]
Operator = Literal["gt", "gte", "lt", "lte"]
ExitMatch = Literal["all", "any"]

# Signals are labelled with the bar whose close produced them.  A consumer must
# delay execution to the next valid bar; no same-bar entry is permitted.
EXECUTION_DELAY = "next_bar"


@dataclass(frozen=True)
class Condition:
    """Comparison of a context column against a number or another column.

    ``value`` may be a float or the name of another numeric column, which makes
    rules such as ``close > ema_20`` possible without introducing new logic.
    """

    column: str
    op: Operator
    value: float | str

    def __post_init__(self) -> None:
        if not self.column or not isinstance(self.column, str):
            raise ValueError("condition column must be a non-empty string")
        if self.op not in ("gt", "gte", "lt", "lte"):
            raise ValueError(f"unsupported operator: {self.op}")
        if isinstance(self.value, str):
            if not self.value:
                raise ValueError("condition column reference must not be empty")
        else:
            value = float(self.value)
            if not np.isfinite(value):
                raise ValueError("condition threshold must be finite")


@dataclass(frozen=True)
class StrategySpec:
    """Immutable description of a research strategy."""

    id: str
    name: str
    direction: Direction
    allowed_regimes: tuple[str, ...]
    entry_long: tuple[Condition, ...]
    entry_short: tuple[Condition, ...]
    exit_conditions: tuple[Condition, ...]
    entry_min_confirmations: int = 1
    exit_match: ExitMatch = "any"
    abstain_on_missing_data: bool = True

    def __post_init__(self) -> None:
        if not self.id or not self.name:
            raise ValueError("strategy id and name must be non-empty")
        if self.direction not in ("long", "short", "both"):
            raise ValueError(f"unsupported direction: {self.direction}")
        if not self.allowed_regimes:
            raise ValueError("at least one regime must be allowed")
        invalid = [r for r in self.allowed_regimes if r not in REGIME_LABELS or r == "unknown"]
        if invalid:
            raise ValueError(f"invalid allowed regimes: {invalid}")
        if self.entry_min_confirmations < 1:
            raise ValueError("entry_min_confirmations must be >= 1")
        if self.exit_match not in ("all", "any"):
            raise ValueError(f"unsupported exit_match: {self.exit_match}")
        for group in (self.entry_long, self.entry_short, self.exit_conditions):
            if not all(isinstance(c, Condition) for c in group):
                raise ValueError("all rules must be Condition instances")


@dataclass(frozen=True)
class Signal:
    """One reproducible signal, labelled by the bar that produced it."""

    timestamp: object
    strategy_id: str
    signal: SignalName
    regime: str
    reason: str
    params: dict[str, float | str | int | bool]

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp": self.timestamp,
            "strategy_id": self.strategy_id,
            "signal": self.signal,
            "regime": self.regime,
            "reason": self.reason,
            "params": dict(self.params),
            "execution_delay": EXECUTION_DELAY,
        }


def reference_spec() -> StrategySpec:
    """Simple reference strategy using only existing features and regimes.

    Long: trend regime, ADX strength, RSI not overbought, close above EMA20,
    non-degenerate volume and controlled volatility.  Short is the symmetric
    variant.  Exit on RSI extremes or a volatility spike.
    """

    common_entry = (
        Condition("adx_14", "gte", 25.0),
        Condition("atr_norm", "lte", 0.05),
        Condition("vol_rel", "gte", 0.5),
    )
    return StrategySpec(
        id="ref_trend_rsi_v1",
        name="Reference trend/RSI strategy",
        direction="both",
        allowed_regimes=("trend_up", "trend_down", "range"),
        entry_long=common_entry + (
            Condition("rsi_14", "lte", 60.0),
            Condition("close", "gt", "ema_20"),
        ),
        entry_short=common_entry + (
            Condition("rsi_14", "gte", 40.0),
            Condition("close", "lt", "ema_20"),
        ),
        exit_conditions=(
            Condition("rsi_14", "gte", 70.0),
            Condition("rsi_14", "lte", 30.0),
            Condition("atr_norm", "gte", 0.08),
        ),
        entry_min_confirmations=5,
        exit_match="any",
    )


def signals_to_frame(signals: list[Signal]) -> pd.DataFrame:
    """Convert signals to a tabular form for inspection or reporting."""

    if not signals:
        return pd.DataFrame(
            columns=[
                "timestamp",
                "strategy_id",
                "signal",
                "regime",
                "reason",
                "params",
                "execution_delay",
            ]
        )
    return pd.DataFrame([s.to_dict() for s in signals])


def _resolve(row: pd.Series, value: float | str) -> float:
    if isinstance(value, str):
        return float(row[value])
    return float(value)


def _holds(row: pd.Series, condition: Condition) -> bool:
    left = float(row[condition.column])
    right = _resolve(row, condition.value)
    if not np.isfinite(left) or not np.isfinite(right):
        return False
    if condition.op == "gt":
        return left > right
    if condition.op == "gte":
        return left >= right
    if condition.op == "lt":
        return left < right
    return left <= right


def _required_columns(spec: StrategySpec) -> set[str]:
    columns: set[str] = {"regime"}
    for group in (spec.entry_long, spec.entry_short, spec.exit_conditions):
        for condition in group:
            columns.add(condition.column)
            if isinstance(condition.value, str):
                columns.add(condition.value)
    return columns


def evaluate_strategy(
    df: pd.DataFrame, spec: StrategySpec, regimes: pd.Series
) -> list[Signal]:
    """Evaluate ``spec`` on ``df`` using externally supplied regime labels.

    ``regimes`` must be aligned with ``df`` and will typically come from
    ``tradingai.research.detect_regimes``.  The input frames are never mutated.
    """

    if len(regimes) != len(df):
        raise ValueError("regimes length must match dataframe length")

    context = build_features(df)
    context["atr_norm"] = context["atr_14"] / context["close"]
    context["regime"] = np.asarray(regimes, dtype=object)

    required = _required_columns(spec)
    missing = sorted(c for c in required if c not in context.columns)
    if missing:
        raise ValueError(f"strategy requires missing columns: {missing}")

    timestamps = list(df["timestamp"]) if "timestamp" in df.columns else list(df.index)
    params: dict[str, float | str | int | bool] = {
        "direction": spec.direction,
        "entry_min_confirmations": spec.entry_min_confirmations,
        "exit_match": spec.exit_match,
    }

    signals: list[Signal] = []
    for i in range(len(context)):
        row = context.iloc[i]
        regime = str(row["regime"]) if row["regime"] is not None else "unknown"

        values = [row[c] for c in required]
        numeric_ok = all(
            isinstance(v, (int, float, np.integer, np.floating)) and np.isfinite(float(v))
            for v in values
            if not isinstance(v, str)
        )
        if spec.abstain_on_missing_data and (not numeric_ok or regime == "unknown"):
            reason = "unknown_regime" if regime == "unknown" and numeric_ok else "missing_or_nonfinite_data"
            signals.append(
                Signal(timestamps[i], spec.id, "ABSTAIN", regime, reason, dict(params))
            )
            continue

        if regime not in spec.allowed_regimes:
            signals.append(
                Signal(timestamps[i], spec.id, "FLAT", regime, "regime_not_allowed", dict(params))
            )
            continue

        exit_flags = [_holds(row, c) for c in spec.exit_conditions]
        exit_hit = any(exit_flags) if spec.exit_match == "any" else all(exit_flags)
        if exit_hit:
            signals.append(
                Signal(timestamps[i], spec.id, "FLAT", regime, "exit_conditions", dict(params))
            )
            continue

        long_hits = sum(_holds(row, c) for c in spec.entry_long)
        short_hits = sum(_holds(row, c) for c in spec.entry_short)
        long_ok = spec.direction in ("long", "both") and long_hits >= spec.entry_min_confirmations
        short_ok = spec.direction in ("short", "both") and short_hits >= spec.entry_min_confirmations

        if long_ok and short_ok:
            signals.append(
                Signal(timestamps[i], spec.id, "ABSTAIN", regime, "conflicting_signals", dict(params))
            )
        elif long_ok:
            signals.append(
                Signal(timestamps[i], spec.id, "LONG", regime, "entry_conditions", dict(params))
            )
        elif short_ok:
            signals.append(
                Signal(timestamps[i], spec.id, "SHORT", regime, "entry_conditions", dict(params))
            )
        else:
            signals.append(
                Signal(timestamps[i], spec.id, "FLAT", regime, "no_entry_signal", dict(params))
            )

    return signals
