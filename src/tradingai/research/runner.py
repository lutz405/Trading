"""Reproducible research runner connecting features, regimes, strategies and backtesting.

The runner does not implement indicators, metrics or execution logic itself.  It
composes the existing modules and records canonical hashes so that the same
input and configuration yield the same result.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from tradingai.backtesting.engine import BacktestEngine
from tradingai.backtesting.metrics import compute_metrics
from tradingai.backtesting.telemetry import (
    DuplicateTelemetryError,
    TelemetryCollector,
    TelemetryError,
    TradeLedgerStore,
    build_ledger,
)
from tradingai.data.validation import REQUIRED_COLUMNS, validate_ohlcv
from tradingai.features.engineering import build_features
from tradingai.ml.pipeline import evaluate, train_rf
from tradingai.ml.walkforward import run_walk_forward

from .regimes import RegimeConfig, detect_regimes
from .strategies import StrategySpec, evaluate_strategy, signals_to_frame


class ResearchRunnerError(Exception):
    """Base error for invalid research experiments."""


class BacktestError(ResearchRunnerError):
    """The backtest engine rejected the experiment inputs."""


@dataclass(frozen=True)
class WalkForwardConfig:
    horizon: int = 5
    train_window: int = 200
    test_window: int = 50
    step: int = 50
    gap: int = 5
    vol_mult: float = 0.5
    rf_params: dict[str, object] = field(
        default_factory=lambda: {
            "n_estimators": 50,
            "max_depth": 4,
            "random_state": 42,
            "n_jobs": 1,
        }
    )

    def __post_init__(self) -> None:
        for name in ("horizon", "train_window", "test_window", "step"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not isinstance(self.gap, int) or isinstance(self.gap, bool) or self.gap < 0:
            raise ValueError("gap must be a non-negative integer")
        if not np.isfinite(float(self.vol_mult)) or float(self.vol_mult) <= 0:
            raise ValueError("vol_mult must be positive and finite")


@dataclass(frozen=True)
class RunnerConfig:
    experiment_id: str = "research_exp"
    timeframe: str = "1h"
    capital: float = 10_000.0
    fee: float = 0.001
    slippage: float = 0.0005
    min_rows: int = 30
    warmup_bars: int = 0
    evaluation_offset: int = 0
    strategy_exit_enabled: bool = True
    feature_cols: tuple[str, ...] = ()
    regime_config: RegimeConfig = field(default_factory=RegimeConfig)
    walk_forward: WalkForwardConfig | None = None

    def __post_init__(self) -> None:
        if not self.experiment_id or not self.timeframe:
            raise ValueError("experiment_id and timeframe must be non-empty")
        for name in ("capital", "fee", "slippage"):
            value = float(getattr(self, name))
            if not np.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        if float(self.capital) <= 0:
            raise ValueError("capital must be positive")
        if not isinstance(self.min_rows, int) or isinstance(self.min_rows, bool) or self.min_rows < 5:
            raise ValueError("min_rows must be an integer >= 5")
        for name in ("warmup_bars", "evaluation_offset"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.evaluation_offset != self.warmup_bars:
            raise ValueError("evaluation_offset must equal warmup_bars")


@dataclass(frozen=True)
class ExperimentResult:
    experiment_id: str
    config_hash: str
    data_hash: str
    code_version: str
    timeframe: str
    period_start: object
    period_end: object
    strategy: StrategySpec
    metrics: dict[str, object]
    non_finite_metrics: tuple[str, ...]
    signals: pd.DataFrame
    walk_forward: dict[str, object] | None
    telemetry: dict[str, object] | None = None


def _code_version() -> str:
    try:
        return importlib.metadata.version("tradingai-btc")
    except importlib.metadata.PackageNotFoundError:
        return "NO_DISPONIBLE"


# Internal modules that can change experiment results, metrics, validation or
# orchestration, derived from the real import graph of run_experiment,
# run_walk_forward, explorer, strategy_validation and run_research.
# External dependencies, config files, schemas and datasets are NOT covered:
# datasets are identified by their own hashes and config by config_hash.
CODE_MODULES = (
    # Research orchestration and persistence
    "src/tradingai/research/runner.py",
    "src/tradingai/research/strategies.py",
    "src/tradingai/research/regimes.py",
    "src/tradingai/research/experiment_store.py",
    "src/tradingai/research/explorer.py",
    "src/tradingai/research/strategy_validation.py",
    "src/tradingai/research/orchestrator.py",
    # Backtesting and accounting/sizing imported by the engine
    "src/tradingai/backtesting/engine.py",
    "src/tradingai/backtesting/metrics.py",
    "src/tradingai/backtesting/telemetry.py",
    "src/tradingai/accounting.py",
    "src/tradingai/risk/sizing.py",
    # Feature pipeline imported by runner/strategies/regimes
    "src/tradingai/features/engineering.py",
    "src/tradingai/features/indicators.py",
    "src/tradingai/features/volume.py",
    "src/tradingai/data/validation.py",
    # ML pipeline imported by runner for optional walk-forward evaluation
    "src/tradingai/ml/pipeline.py",
    "src/tradingai/ml/calibration.py",
    "src/tradingai/ml/dataset.py",
    "src/tradingai/ml/labels.py",
    "src/tradingai/ml/metrics.py",
    "src/tradingai/ml/walkforward.py",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _source_hash(paths: tuple[Path, ...]) -> str:
    digest = hashlib.sha256()
    for path in paths:
        digest.update(str(path).encode("utf-8"))
        digest.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii"))
    return digest.hexdigest()


def _git_info() -> dict[str, str]:
    executable = shutil.which("git")
    if executable is None:
        return {"git_head": "NO_DISPONIBLE", "git_dirty": "NO_DISPONIBLE"}
    root = _repo_root()
    head = subprocess.run(
        [executable, "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False
    )
    # Restrict dirty detection to participating code.  Persisted experiments,
    # documentation and unrelated untracked files must not alter code identity.
    status = subprocess.run(
        [executable, "status", "--porcelain=v1", "--", *CODE_MODULES],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "git_head": head.stdout.strip() if head.returncode == 0 else "NO_DISPONIBLE",
        "git_dirty": str(bool(status.stdout.strip())) if status.returncode == 0 else "NO_DISPONIBLE",
    }


def code_identity() -> dict[str, str]:
    """Deterministic identity of the code state producing an experiment."""

    paths = tuple(_repo_root() / rel for rel in CODE_MODULES)
    identity = {
        "package_version": _code_version(),
        "source_hash": _source_hash(paths),
        "source_scope": ",".join(CODE_MODULES),
    }
    identity.update(_git_info())
    return identity


def code_identity_hash() -> str:
    return hashlib.sha256(
        json.dumps(code_identity(), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _canonical_hash(payload: object) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _data_hash(df: pd.DataFrame) -> str:
    records = df.astype(object).where(pd.notna(df), None).to_dict("records")
    return _canonical_hash(records)


def _config_hash(config: RunnerConfig, spec: StrategySpec, context_hash: str | None = None) -> str:
    payload = {
        "runner": asdict(config),
        "strategy": asdict(spec),
        "execution_delay": "next_bar",
        "code_identity_hash": code_identity_hash(),
        "context_hash": context_hash,
    }
    if context_hash is None:
        payload.pop("context_hash")
    return _canonical_hash(payload)


def _validate_input(df: pd.DataFrame, config: RunnerConfig) -> pd.DataFrame:
    if df.empty:
        raise ResearchRunnerError("empty dataframe")
    if len(df) < config.min_rows:
        raise ResearchRunnerError(f"insufficient rows: {len(df)} < {config.min_rows}")
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ResearchRunnerError(f"missing columns: {missing}")
    values = df[REQUIRED_COLUMNS].to_numpy(dtype=float)
    if not np.isfinite(values).all():
        raise ResearchRunnerError("non-finite values in OHLCV columns")
    if (values <= 0).any():
        raise ResearchRunnerError("non-positive values in OHLCV columns")
    return validate_ohlcv(df)


def _finite_metrics(metrics: dict[str, object]) -> tuple[dict[str, object], tuple[str, ...]]:
    clean: dict[str, object] = {}
    non_finite: list[str] = []
    for key, value in metrics.items():
        if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool):
            number = float(value)
            if math.isfinite(number):
                clean[key] = number
            else:
                clean[key] = None
                non_finite.append(key)
        else:
            clean[key] = value
    return clean, tuple(sorted(non_finite))


def _max_drawdown(equity: list[float], initial_capital: float) -> float:
    peak = float(initial_capital)
    worst = 0.0
    for value in equity:
        peak = max(peak, float(value))
        if peak > 0:
            worst = max(worst, (peak - float(value)) / peak)
    return worst


@dataclass(frozen=True)
class _MetricsView:
    """Duck-typed view consumed by ``compute_metrics``.

    ``equity[0]`` is the first evaluated bar, so ``initial_capital`` is the
    equity at the end of the last warmup bar.  This preserves the return of the
    first evaluated bar without treating warmup bars as evaluated observations.
    """

    trades: list[object]
    equity: list[float]
    initial_capital: float
    max_dd: float


def _evaluation_metrics(engine: BacktestEngine, warmup_bars: int) -> _MetricsView:
    if warmup_bars <= 0:
        return _MetricsView(
            trades=list(engine.trades),
            equity=list(engine.equity),
            initial_capital=float(engine.initial_capital),
            max_dd=float(engine.max_dd),
        )
    evaluation_equity = [float(v) for v in engine.equity[warmup_bars:]]
    initial_capital = float(engine.equity[warmup_bars - 1])
    return _MetricsView(
        trades=[t for t in engine.trades if t.entry_idx >= warmup_bars],
        equity=evaluation_equity,
        initial_capital=initial_capital,
        max_dd=_max_drawdown(evaluation_equity, initial_capital),
    )


def run_experiment(
    df: pd.DataFrame, spec: StrategySpec, config: RunnerConfig | None = None
) -> ExperimentResult:
    """Run one deterministic research experiment on an OHLCV dataframe."""

    cfg = config or RunnerConfig()
    data = _validate_input(df, cfg)
    warmup = cfg.warmup_bars
    if warmup >= len(data):
        raise ResearchRunnerError("warmup_bars must be smaller than dataframe length")
    evaluation = data.iloc[warmup:]
    if len(evaluation) < cfg.min_rows:
        raise ResearchRunnerError(
            f"insufficient evaluation rows: {len(evaluation)} < {cfg.min_rows}"
        )
    context_hash = _data_hash(data.iloc[:warmup]) if warmup > 0 else None

    # Features and regimes use the extended frame, so the first evaluated bar
    # already has causal history.  Warmup bars themselves never trade.
    features = build_features(data)
    regimes = detect_regimes(data, cfg.regime_config)
    signals = evaluate_strategy(features, spec, regimes)
    signal_frame = signals_to_frame(signals[warmup:])

    def decision_fn(i: int, row: pd.Series, engine: BacktestEngine) -> str:
        if i < warmup:
            return "HOLD"
        signal = signals[i].signal
        if signal == "LONG":
            return "LONG_SIMULATED"
        if signal == "SHORT":
            return "SHORT_SIMULATED"
        return "HOLD"

    def exit_fn(i: int, row: pd.Series, engine: BacktestEngine) -> bool:
        # Only the previous bar's signal is available at this bar's open.
        if i < warmup or not cfg.strategy_exit_enabled or i == 0:
            return False
        previous = signals[i - 1]
        return previous.signal == "FLAT" and previous.reason == "exit_conditions"

    collector = TelemetryCollector()
    engine = BacktestEngine(
        capital=cfg.capital, fee=cfg.fee, slippage=cfg.slippage, telemetry=collector
    )
    try:
        engine.run(features, decision_fn, exit_fn=exit_fn)
    except Exception as exc:  # engine failures are reported, never silently ignored
        raise BacktestError(f"backtest failed: {exc}") from exc

    ledger = build_ledger(
        experiment_id=cfg.experiment_id,
        strategy_id=spec.id,
        collector=collector,
        frame=data,
        regimes=regimes,
        signals=signals,
        warmup_bars=warmup,
    )
    ledger["code_identity"] = code_identity()
    try:
        TradeLedgerStore().save(ledger)
    except (DuplicateTelemetryError, TelemetryError):
        pass

    metrics_view = _evaluation_metrics(engine, warmup)
    metrics, non_finite = _finite_metrics(compute_metrics(metrics_view))

    walk_result: dict[str, object] | None = None
    if cfg.walk_forward is not None:
        wf = cfg.walk_forward
        evaluation_features = features.iloc[warmup:]
        feature_cols = list(cfg.feature_cols) or [
            c
            for c in evaluation_features.columns
            if c not in REQUIRED_COLUMNS
            and pd.api.types.is_numeric_dtype(evaluation_features[c])
            and c != "__label__"
        ]
        if not feature_cols:
            raise ResearchRunnerError("no numeric feature columns for walk-forward")

        def train_fn(X: pd.DataFrame, y: pd.Series):
            return train_rf(X, y, dict(wf.rf_params))

        def eval_fn(model, X: pd.DataFrame, y: pd.Series) -> dict[str, object]:
            return evaluate(model, X, y)

        try:
            windows, aggregate = run_walk_forward(
                evaluation_features,
                feature_cols,
                wf.horizon,
                train_fn,
                eval_fn,
                train_window=wf.train_window,
                test_window=wf.test_window,
                step=wf.step,
                gap=wf.gap,
            )
        except Exception as exc:
            raise ResearchRunnerError(f"walk-forward failed: {exc}") from exc
        clean_aggregate, wf_non_finite = _finite_metrics(aggregate)
        walk_result = {
            "config": asdict(wf),
            "windows": windows,
            "aggregate": clean_aggregate,
            "non_finite_metrics": wf_non_finite,
            "feature_cols": feature_cols,
        }

    timestamps = evaluation["timestamp"]
    return ExperimentResult(
        experiment_id=cfg.experiment_id,
        config_hash=_config_hash(cfg, spec, context_hash),
        data_hash=_data_hash(evaluation),
        code_version=_code_version(),
        timeframe=cfg.timeframe,
        period_start=timestamps.iloc[0],
        period_end=timestamps.iloc[-1],
        strategy=spec,
        metrics=metrics,
        non_finite_metrics=non_finite,
        signals=signal_frame,
        walk_forward=walk_result,
        telemetry=ledger,
    )
