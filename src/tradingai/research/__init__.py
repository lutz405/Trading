"""Research utilities (regime detection, strategies, runner) for TradingAI_BTC."""

from .regimes import REGIME_LABELS, RegimeConfig, detect_regimes
from .runner import (
    BacktestError,
    ExperimentResult,
    ResearchRunnerError,
    RunnerConfig,
    WalkForwardConfig,
    run_experiment,
)
from .strategies import (
    Condition,
    Signal,
    StrategySpec,
    evaluate_strategy,
    reference_spec,
    signals_to_frame,
)

__all__ = [
    "REGIME_LABELS",
    "BacktestError",
    "Condition",
    "ExperimentResult",
    "RegimeConfig",
    "ResearchRunnerError",
    "RunnerConfig",
    "Signal",
    "StrategySpec",
    "WalkForwardConfig",
    "detect_regimes",
    "evaluate_strategy",
    "reference_spec",
    "run_experiment",
    "signals_to_frame",
]
