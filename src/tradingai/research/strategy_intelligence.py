"""Strategy Intelligence for TradingAI_BTC.

This module complements Research Intelligence: it profiles strategies and
studies their observed behavior, parameter sensitivity and regime context.
It never re-runs research, never selects configurations and never treats OOS
results as training data.

Evidence states are explicit:
  OBSERVED       - read from persisted artifacts or recomputed from real data
  INFERRED       - a cautious reading of observed evidence
  NOT_AVAILABLE  - the current instrumentation does not preserve the variable
  PROPOSED       - instrumentation or experiment needed to obtain evidence
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.features.engineering import build_features
from tradingai.research import intelligence
from tradingai.research.experiment_store import canonical_bytes, content_sha256
from tradingai.research.regimes import RegimeConfig, detect_regimes
from tradingai.research.strategies import evaluate_strategy, signals_to_frame

STRATEGY_INTELLIGENCE_VERSION = "1.0.0"
SCHEMA_VERSION = 1
REPORT_PREFIX = "SI-"
RECORD_SUFFIX = ".json"

SIGNAL_VALUES = ("LONG", "SHORT", "FLAT", "ABSTAIN")
STUDIED_REGIMES = ("trend_up", "trend_down", "range", "high_vol")
EVIDENCE_STATES = ("OBSERVED", "INFERRED", "NOT_AVAILABLE", "PROPOSED")
REGIME_BREAKDOWN_KEYS = ("by_regime", "regime_metrics", "regime_breakdown", "metrics_by_regime")

LIMITATIONS = (
    "ExperimentStore no persiste señales, operaciones individuales ni curvas de equity.",
    "No se conservan contadores de condiciones satisfechas ni órdenes rechazadas por sizing.",
    "No existen métricas de rendimiento desglosadas por régimen.",
    "El análisis de sensibilidad usa solo experimentos exploratorios compatibles, nunca OOS.",
    "Ninguna conclusión establece causalidad ni selecciona una configuración ganadora.",
)


class StrategyIntelligenceError(Exception):
    """Base error for strategy intelligence."""


class DuplicateStrategyReportError(StrategyIntelligenceError):
    """Raised when a strategy intelligence report already exists."""


class CorruptStrategyReportError(StrategyIntelligenceError):
    """Raised when a stored strategy intelligence report fails validation."""


@dataclass(frozen=True)
class StrategyIntelligenceConfig:
    """Thresholds for sensitivity and robustness classifications."""

    min_pairs_for_influence: int = 2
    influence_delta_threshold: float = 0.01
    abrupt_delta_threshold: float = 0.25
    robust_region_spread: float = 0.05

    def __post_init__(self) -> None:
        if self.min_pairs_for_influence < 1 or self.influence_delta_threshold <= 0:
            raise ValueError("invalid influence configuration")
        if self.abrupt_delta_threshold <= self.influence_delta_threshold:
            raise ValueError("abrupt threshold must exceed influence threshold")
        if self.robust_region_spread <= 0:
            raise ValueError("robust_region_spread must be positive")


@dataclass(frozen=True)
class StrategyProfile:
    strategy_id: str
    strategy_version: str
    name: str
    direction: str
    entry_conditions: tuple[dict[str, Any], ...]
    exit_conditions: tuple[dict[str, Any], ...]
    indicators: tuple[str, ...]
    thresholds: tuple[dict[str, Any], ...]
    allowed_regimes: tuple[str, ...]
    timeframe: dict[str, Any]
    warmup_bars: dict[str, Any]
    signal_frequency: dict[str, Any]
    executed_trades: dict[str, Any]
    trade_duration: dict[str, Any]
    metrics: dict[str, Any]
    limitations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class BehaviorAnalysis:
    strategy_id: str
    signal_counts: dict[str, Any]
    reason_counts: dict[str, Any]
    signals_vs_trades: dict[str, Any]
    entry_conditions_met: dict[str, Any]
    exit_conditions_met: dict[str, Any]
    rejected_or_unexecuted: dict[str, Any]
    exposure_by_regime: dict[str, Any]
    fold_behavior: dict[str, Any]
    limitations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class ParameterSensitivity:
    observations: int
    compatible_pairs: int
    excluded_pairs: tuple[dict[str, Any], ...]
    influential_parameters: tuple[str, ...]
    stable_parameters: tuple[str, ...]
    abrupt_changes: tuple[dict[str, Any], ...]
    interactions: tuple[dict[str, Any], ...]
    robust_regions: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class RegimeAnalysis:
    available: bool
    signal_counts_by_regime: dict[str, Any]
    performance_by_regime: dict[str, Any]
    exposure_by_regime: dict[str, Any]
    limitations: tuple[str, ...]
    proposed_instrumentation: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class StrategyComparison:
    pairs: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class StrategyReport:
    strategy_id: str
    strategy_profile: dict[str, Any]
    behavior_analysis: dict[str, Any]
    parameter_sensitivity: dict[str, Any]
    regime_analysis: dict[str, Any]
    robustness_assessment: dict[str, Any]
    strategy_comparison: dict[str, Any]
    evidence: tuple[dict[str, Any], ...]
    uncertainty: str
    limitations: tuple[str, ...]
    recommendations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def strategy_identity(config: StrategyIntelligenceConfig | None = None) -> dict[str, Any]:
    config = config or StrategyIntelligenceConfig()
    configuration = _jsonable(asdict(config))
    identity: dict[str, Any] = {
        "analyzer_version": STRATEGY_INTELLIGENCE_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "configuration": configuration,
        "configuration_sha256": hashlib.sha256(canonical_bytes(configuration)).hexdigest(),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(_jsonable(identity))).hexdigest()
    return identity


def _unavailable(reason: str) -> dict[str, Any]:
    return {"status": "NOT_AVAILABLE", "reason": reason, "value": None}


def _observed(value: Any, source: str) -> dict[str, Any]:
    return {"status": "OBSERVED", "source": source, "value": value}


def _content(record: dict[str, Any]) -> dict[str, Any]:
    payload = record.get("content")
    return payload if isinstance(payload, dict) else {}


def _first_record(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((record for record in records if _content(record).get("strategy")), None)


def _spec_from_record(record: dict[str, Any]):
    return intelligence.strategy_spec_from_payload(_content(record)["strategy"])


def _regime_config_from_record(record: dict[str, Any]) -> RegimeConfig:
    return intelligence.regime_config_from_payload(_content(record).get("regime_config") or {})


def _conditions_payload(conditions: tuple[Any, ...], group: str) -> tuple[dict[str, Any], ...]:
    return tuple(
        {
            "group": group,
            "column": condition.column,
            "op": condition.op,
            "value": condition.value,
        }
        for condition in conditions
    )


def _indicators(conditions: tuple[Any, ...]) -> tuple[str, ...]:
    found = {
        column
        for condition in conditions
        for column in (condition.column, condition.value)
        if isinstance(column, str) and column not in {"regime"}
    }
    return tuple(sorted(found))


# ---------------------------------------------------------------------------
# Strategy profiler
# ---------------------------------------------------------------------------


def build_profile(
    records: list[dict[str, Any]],
    summaries: list[dict[str, Any]] | None = None,
) -> StrategyProfile:
    record = _first_record(records)
    if record is None:
        raise StrategyIntelligenceError("no hay estrategias persistidas para perfilar")
    content = _content(record)
    spec = _spec_from_record(record)
    conditions = (*spec.entry_long, *spec.entry_short, *spec.exit_conditions)
    metrics = dict(content.get("metrics") or {})
    runner_config = content.get("runner_config") or {}
    warmup = (
        _observed(runner_config["warmup_bars"], content["experiment_id"])
        if "warmup_bars" in runner_config
        else _unavailable("runner_config no persistido en este experimento")
    )
    timeframe = _observed(content.get("timeframe"), content["experiment_id"])
    return StrategyProfile(
        strategy_id=str(spec.id),
        strategy_version=str(content.get("config_hash", ""))[:8],
        name=str(spec.name),
        direction=str(spec.direction),
        entry_conditions=_conditions_payload((*spec.entry_long, *spec.entry_short), "entry"),
        exit_conditions=_conditions_payload(spec.exit_conditions, "exit"),
        indicators=_indicators(conditions),
        thresholds=tuple(
            {"column": c.column, "op": c.op, "value": c.value} for c in conditions
            if not isinstance(c.value, str)
        ),
        allowed_regimes=tuple(spec.allowed_regimes),
        timeframe=timeframe,
        warmup_bars=warmup,
        signal_frequency=_unavailable("las señales no se persisten en ExperimentStore"),
        executed_trades=_observed(metrics.get("total_trades"), content["experiment_id"])
        if metrics.get("total_trades") is not None
        else _unavailable("total_trades ausente en las métricas"),
        trade_duration=_unavailable("no se persisten duraciones de operaciones"),
        metrics=metrics,
        limitations=LIMITATIONS,
    )


# ---------------------------------------------------------------------------
# Behavior analyzer
# ---------------------------------------------------------------------------


def analyze_behavior(
    records: list[dict[str, Any]],
    *,
    frame: pd.DataFrame | None = None,
    summaries: list[dict[str, Any]] | None = None,
) -> BehaviorAnalysis:
    record = _first_record(records)
    if record is None:
        raise StrategyIntelligenceError("no hay estrategias persistidas para analizar")
    content = _content(record)
    spec = _spec_from_record(record)
    experiment_id = str(content.get("experiment_id") or spec.id)
    trades = _content(record).get("metrics", {}).get("total_trades")

    if frame is None:
        return BehaviorAnalysis(
            strategy_id=str(spec.id),
            signal_counts=_unavailable("se requiere el dataset histórico para recalcular señales"),
            reason_counts=_unavailable("las razones de señal no se persisten"),
            signals_vs_trades=_unavailable("sin recálculo de señales"),
            entry_conditions_met=_unavailable("sin recálculo de señales"),
            exit_conditions_met=_unavailable("sin recálculo de señales"),
            rejected_or_unexecuted=_unavailable("el motor no persiste rechazos por sizing"),
            exposure_by_regime=_unavailable("no se persisten operaciones con su régimen"),
            fold_behavior=_fold_behavior(summaries),
            limitations=LIMITATIONS,
        )

    regimes = detect_regimes(frame, _regime_config_from_record(record))
    context = build_features(frame)
    context["atr_norm"] = context["atr_14"] / context["close"]
    context["regime"] = np.asarray(regimes, dtype=object)
    signals = evaluate_strategy(context, spec, regimes)
    frame_signals = signals_to_frame(signals)
    counts = Counter(frame_signals["signal"].tolist())
    reasons = Counter(frame_signals["reason"].tolist())
    by_regime: dict[str, dict[str, int]] = {}
    for regime, signal in zip(frame_signals["regime"], frame_signals["signal"]):
        bucket = by_regime.setdefault(str(regime), Counter())
        bucket[str(signal)] += 1
    signal_counts = {
        "counts": {name: int(counts.get(name, 0)) for name in SIGNAL_VALUES},
        "by_regime": {
            regime: {name: int(values.get(name, 0)) for name in SIGNAL_VALUES}
            for regime, values in sorted(by_regime.items())
        },
        "bars": len(frame),
    }
    entry_met = int(reasons.get("entry_conditions", 0))
    exit_met = int(reasons.get("exit_conditions", 0))
    entries = int(counts.get("LONG", 0) + counts.get("SHORT", 0))
    comparison = {
        "signals_long_or_short": entries,
        "executed_trades": trades,
        "interpretation": (
            "INFERRED: una señal no implica ejecución; pending, sizing, warmup y cierres "
            "pueden reducir las operaciones. El motor no persiste rechazos."
        ),
    }
    return BehaviorAnalysis(
        strategy_id=str(spec.id),
        signal_counts=_observed(signal_counts, f"recalculado sobre {experiment_id}"),
        reason_counts=_observed(dict(sorted(reasons.items())), f"recalculado sobre {experiment_id}"),
        signals_vs_trades=_observed(comparison, experiment_id),
        entry_conditions_met=_observed(entry_met, f"recalculado sobre {experiment_id}"),
        exit_conditions_met=_observed(exit_met, f"recalculado sobre {experiment_id}"),
        rejected_or_unexecuted=_unavailable("el motor no persiste rechazos de órdenes"),
        exposure_by_regime=_unavailable("no se persisten operaciones con su régimen"),
        fold_behavior=_fold_behavior(summaries),
        limitations=LIMITATIONS,
    )


def _fold_behavior(summaries: list[dict[str, Any]] | None) -> dict[str, Any]:
    folds: list[dict[str, Any]] = []
    for summary in summaries or []:
        for fold in (summary.get("validation") or {}).get("folds") or []:
            folds.append(
                {
                    "fold": fold.get("fold_id"),
                    "config_id": fold.get("selected_config_id"),
                    "oos_metrics": fold.get("oos_metrics") or {},
                    "invalid_reason": fold.get("invalid_reason"),
                }
            )
    if not folds:
        return _unavailable("no hay folds OOS persistidos")
    return _observed(folds, "validation.folds de informes .rjson")


# ---------------------------------------------------------------------------
# Parameter sensitivity (exploratory evidence only)
# ---------------------------------------------------------------------------


def _flatten_parameters(payload: dict[str, Any], regime: dict[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {
        "direction": payload.get("direction"),
        "entry_min_confirmations": payload.get("entry_min_confirmations"),
        "exit_match": payload.get("exit_match"),
        "allowed_regimes": tuple(payload.get("allowed_regimes") or ()),
        "adx_threshold": regime.get("adx_threshold"),
        "atr_norm_threshold": regime.get("atr_norm_threshold"),
        "ema_span": regime.get("ema_span"),
    }
    for group in ("entry_long", "entry_short", "exit_conditions"):
        for index, condition in enumerate(payload.get(group) or ()):
            key = f"{group}[{index}].{condition.get('column')}.{condition.get('op')}"
            flat[key] = condition.get("value")
    return flat


def _exploratory_observations(
    records: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    for summary in summaries:
        for item in (summary.get("exploration") or {}).get("research") or ():
            observations.append(
                {
                    "config_id": item.get("config_id"),
                    "experiment_id": item.get("experiment_id"),
                    "strategy": (_content(next(
                        (r for r in records if _content(r).get("experiment_id") == item.get("experiment_id")),
                        {},
                    )).get("strategy") or {}),
                    "regime_config": item.get("regime_config") or {},
                    "metrics": item.get("metrics") or {},
                    "data_hash": item.get("data_hash"),
                    "period_start": item.get("period_start"),
                    "period_end": item.get("period_end"),
                    "timeframe": item.get("timeframe"),
                    "stage": "exploratory_research",
                }
            )
    if not observations:
        for record in records:
            content = _content(record)
            if not content.get("strategy"):
                continue
            observations.append(
                {
                    "config_id": str(content.get("config_hash") or "")[:12],
                    "experiment_id": content.get("experiment_id"),
                    "strategy": content["strategy"],
                    "regime_config": content.get("regime_config") or {},
                    "metrics": content.get("metrics") or {},
                    "data_hash": content.get("data_hash"),
                    "period_start": content.get("period_start"),
                    "period_end": content.get("period_end"),
                    "timeframe": content.get("timeframe"),
                    "stage": "record_fallback",
                }
            )
    return [item for item in observations if item["strategy"]]


def analyze_sensitivity(
    records: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
    config: StrategyIntelligenceConfig | None = None,
) -> ParameterSensitivity:
    config = config or StrategyIntelligenceConfig()
    observations = _exploratory_observations(records, summaries)
    parameters = [ _flatten_parameters(item["strategy"], item["regime_config"]) for item in observations ]
    warnings: list[str] = [
        "Las diferencias son observacionales entre configuraciones exploratorias; no implican causalidad.",
        "Los resultados OOS no se utilizan para seleccionar ni entrenar parámetros.",
        "Solo se comparan observaciones con el mismo periodo, datos y timeframe.",
    ]
    excluded: list[dict[str, Any]] = []
    compatible = 0
    changes: Counter[str] = Counter()
    deltas: dict[str, list[float]] = {}
    abrupt: list[dict[str, Any]] = []
    interactions: list[dict[str, Any]] = []
    region_values: dict[tuple[str, str], list[float]] = {}

    for first in range(len(observations)):
        for second in range(first + 1, len(observations)):
            left, right = observations[first], observations[second]
            if (
                left["data_hash"] != right["data_hash"]
                or left["period_start"] != right["period_start"]
                or left["period_end"] != right["period_end"]
                or left["timeframe"] != right["timeframe"]
            ):
                excluded.append({
                    "a": left["experiment_id"], "b": right["experiment_id"],
                    "reason": "periodo, datos o timeframe incompatibles",
                })
                continue
            compatible += 1
            diff = [
                name for name in parameters[first]
                if parameters[first].get(name) != parameters[second].get(name)
            ]
            left_return = _number(left["metrics"].get("net_return"))
            right_return = _number(right["metrics"].get("net_return"))
            if left_return is None or right_return is None:
                continue
            spread = abs(right_return - left_return)
            for name in diff:
                changes[name] += 1
                deltas.setdefault(name, []).append(spread)
                key = (name, str(parameters[first].get(name)))
                region_values.setdefault(key, []).append(left_return)
                region_values.setdefault((name, str(parameters[second].get(name))), []).append(
                    right_return
                )
                if spread >= config.abrupt_delta_threshold:
                    abrupt.append({
                        "a": left["experiment_id"], "b": right["experiment_id"],
                        "parameter": name, "net_return_delta": spread,
                    })
            if len(diff) > 1:
                interactions.append({
                    "a": left["experiment_id"], "b": right["experiment_id"],
                    "parameters": sorted(diff),
                    "note": "varios parámetros cambian; no se aísla efecto individual",
                })

    influential = tuple(sorted(
        name for name, count in changes.items()
        if count >= config.min_pairs_for_influence
        and np.mean(deltas[name]) >= config.influence_delta_threshold
    ))
    stable = tuple(sorted(
        name for name, count in changes.items()
        if count >= config.min_pairs_for_influence
        and np.mean(deltas[name]) < config.influence_delta_threshold
    ))
    robust: list[dict[str, Any]] = []
    for (name, value), values in sorted(region_values.items()):
        if len(values) < 2:
            continue
        spread = float(np.std(values))
        if spread <= config.robust_region_spread:
            robust.append({
                "parameter": name, "value": value,
                "observations": len(values), "net_return_std": spread,
            })

    return ParameterSensitivity(
        observations=len(observations),
        compatible_pairs=compatible,
        excluded_pairs=tuple(excluded),
        influential_parameters=influential,
        stable_parameters=stable,
        abrupt_changes=tuple(abrupt[:10]),
        interactions=tuple(interactions[:10]),
        robust_regions=tuple(robust[:10]),
        warnings=tuple(warnings),
    )


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if np.isfinite(number) else None


# ---------------------------------------------------------------------------
# Regime behavior
# ---------------------------------------------------------------------------


def analyze_regime(
    records: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
    *,
    signal_counts_by_regime: dict[str, Any] | None = None,
) -> RegimeAnalysis:
    has_breakdown = _contains_regime_keys(records) or _contains_regime_keys(summaries)
    performance = {}
    if has_breakdown:
        for source in (*records, *summaries):
            for key in REGIME_BREAKDOWN_KEYS:
                if isinstance(source, dict) and key in source:
                    performance[key] = source[key]
    return RegimeAnalysis(
        available=has_breakdown,
        signal_counts_by_regime=signal_counts_by_regime
        or _unavailable("sin dataset para recalcular señales por régimen"),
        performance_by_regime=performance
        if has_breakdown
        else _unavailable("no existen métricas de rendimiento por régimen"),
        exposure_by_regime=_unavailable("no se persisten operaciones con su régimen de entrada"),
        limitations=(
            "Las señales por régimen son conteos recalculados, no rendimiento por régimen.",
            "No se fabrican resultados cuando no existe desglose persistido.",
        ),
        proposed_instrumentation=(
            "Persistir el régimen de cada señal y de cada operación (entrada y salida).",
            "Agregar métricas por régimen al contenido del experimento sin alterar formatos históricos.",
            "Diseñar un experimento OOS estratificado por trend_up, trend_down, range y high_vol.",
        ),
    )


def _contains_regime_keys(value: Any) -> bool:
    if isinstance(value, dict):
        return any(key in REGIME_BREAKDOWN_KEYS for key in value) or any(
            _contains_regime_keys(item) for item in value.values()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_regime_keys(item) for item in value)
    return False


# ---------------------------------------------------------------------------
# Strategy comparison
# ---------------------------------------------------------------------------


def compare_strategies(
    records: list[dict[str, Any]],
    store: Any | None = None,
) -> StrategyComparison:
    representatives: dict[str, dict[str, Any]] = {}
    for record in records:
        content = _content(record)
        strategy = content.get("strategy") or {}
        identifier = str(strategy.get("id") or "")
        if identifier and identifier not in representatives:
            representatives[identifier] = record
    pairs: list[dict[str, Any]] = []
    identifiers = sorted(representatives)
    for index, first in enumerate(identifiers):
        for second in identifiers[index + 1 :]:
            left, right = representatives[first], representatives[second]
            warnings: list[str] = []
            comparable = True
            if store is not None:
                try:
                    comparison = store.compare(
                        _content(left)["experiment_id"], _content(right)["experiment_id"]
                    )
                    warnings.extend(comparison.get("warnings") or [])
                    comparable = bool(comparison.get("comparable"))
                except Exception as exc:  # noqa: BLE001 - surface the failed comparison
                    warnings.append(f"comparación no disponible: {exc}")
                    comparable = False
            else:
                left_content, right_content = _content(left), _content(right)
                if left_content.get("data_hash") != right_content.get("data_hash"):
                    warnings.append("different data hash")
                if left_content.get("period_start") != right_content.get("period_start"):
                    warnings.append("different period")
                if left_content.get("timeframe") != right_content.get("timeframe"):
                    warnings.append("different timeframe")
                comparable = not warnings
            pairs.append(
                {
                    "a": first,
                    "b": second,
                    "comparable": comparable,
                    "warnings": warnings,
                    "metrics": {
                        key: {
                            "a": (_content(left).get("metrics") or {}).get(key),
                            "b": (_content(right).get("metrics") or {}).get(key),
                        }
                        for key in (
                            "net_return", "max_drawdown", "sharpe", "profit_factor",
                            "total_trades", "total_fees", "total_slippage",
                        )
                    },
                    "note": "Sin ranking universal; net_return no decide por sí solo.",
                }
            )
    return StrategyComparison(
        pairs=tuple(pairs),
        warnings=(
            "Las comparaciones no equivalentes se marcan con advertencias.",
            "No se selecciona sobre resultados OOS como datos de entrenamiento.",
        ),
    )


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def build_report(
    records: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
    *,
    frame: pd.DataFrame | None = None,
    store: Any | None = None,
    config: StrategyIntelligenceConfig | None = None,
) -> StrategyReport:
    profile = build_profile(records, summaries)
    behavior = analyze_behavior(records, frame=frame, summaries=summaries)
    sensitivity = analyze_sensitivity(records, summaries, config)
    regime = analyze_regime(
        records, summaries,
        signal_counts_by_regime=(behavior.signal_counts.get("value") or {}).get("by_regime"),
    )
    comparison = compare_strategies(records, store)
    evidence: list[dict[str, Any]] = [
        {
            "conclusion": "perfil de estrategia",
            "status": "OBSERVED",
            "source": profile.strategy_version,
        },
        {
            "conclusion": "frecuencia de señales",
            "status": behavior.signal_counts["status"],
            "source": behavior.signal_counts.get("source"),
        },
        {
            "conclusion": "sensibilidad de parámetros",
            "status": "OBSERVED" if sensitivity.compatible_pairs else "NOT_AVAILABLE",
            "source": "exploration.research (pares compatibles)",
        },
        {
            "conclusion": "resultados por régimen",
            "status": "OBSERVED" if regime.available else "NOT_AVAILABLE",
            "source": "regímenes persistidos" if regime.available else "sin desglose persistido",
        },
    ]
    robustness = {
        "compatible_pairs": sensitivity.compatible_pairs,
        "excluded_pairs": len(sensitivity.excluded_pairs),
        "robust_regions": len(sensitivity.robust_regions),
        "abrupt_changes": len(sensitivity.abrupt_changes),
        "oos_folds": len(_fold_behavior(summaries).get("value") or []),
        "note": "Robustez observacional; no equivale a validación OOS de una configuración global.",
    }
    uncertainty = (
        f"Cobertura de evidencia: {sum(1 for item in evidence if item['status'] == 'OBSERVED')} "
        f"de {len(evidence)} conclusiones observadas. "
        "Las señales se recalculan desde la especificación persistida y datos históricos; "
        "las operaciones individuales no están disponibles."
    )
    recommendations: list[str] = []
    if not regime.available:
        recommendations.extend(regime.proposed_instrumentation)
    if not behavior.rejected_or_unexecuted.get("value"):
        recommendations.append(
            "Instrumentar rechazos de sizing y duración de operaciones sin alterar el motor."
        )
    if sensitivity.interactions:
        recommendations.append(
            "Diseñar experimentos de un solo parámetro para separar interacciones observadas."
        )
    recommendations.append(
        "Mantener la separación exploración/OOS y no usar resultados OOS para seleccionar."
    )
    return StrategyReport(
        strategy_id=profile.strategy_id,
        strategy_profile=profile.to_dict(),
        behavior_analysis=behavior.to_dict(),
        parameter_sensitivity=sensitivity.to_dict(),
        regime_analysis=regime.to_dict(),
        robustness_assessment=robustness,
        strategy_comparison=comparison.to_dict(),
        evidence=tuple(evidence),
        uncertainty=uncertainty,
        limitations=LIMITATIONS,
        recommendations=tuple(recommendations),
    )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def strategy_intelligence_root() -> Path:
    return Path(
        os.environ.get("TRADINGAI_STRATEGY_INTELLIGENCE_ROOT", "data/strategy_intelligence")
    ).expanduser().resolve()


class StrategyIntelligenceStore:
    """Immutable, versioned strategy intelligence reports."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else strategy_intelligence_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("strategy intelligence root must be a directory")

    def report_id(self, report: StrategyReport) -> str:
        payload = {
            "strategy_id": report.strategy_id,
            "content_sha256": content_sha256(_jsonable(report.to_dict())),
            "identity_hash": strategy_identity()["identity_hash"],
        }
        return REPORT_PREFIX + hashlib.sha256(canonical_bytes(payload)).hexdigest()[:16]

    def _path(self, report_id: str) -> Path:
        if not re.fullmatch(r"SI-[A-Za-z0-9]{1,64}", report_id):
            raise ValueError("invalid strategy intelligence report id")
        path = (self.root / f"{report_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("strategy intelligence path escapes the store root")
        return path

    def save_report(self, report: StrategyReport) -> Path:
        content = {
            "report": _jsonable(report.to_dict()),
            "strategy_identity": strategy_identity(),
        }
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(self.report_id(report))
        if path.exists():
            raise DuplicateStrategyReportError(f"strategy report already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_strategy_", suffix=".json", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(canonical_bytes(payload))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()
        return path

    def load_report(self, report_id: str) -> dict[str, Any]:
        path = self._path(report_id)
        if not path.exists():
            raise StrategyIntelligenceError(f"strategy report not found: {report_id}")
        return self._load(path)

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptStrategyReportError(f"unreadable strategy report: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptStrategyReportError("unsupported strategy intelligence schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "report" not in content:
            raise CorruptStrategyReportError("missing strategy report content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptStrategyReportError("content hash mismatch")
        return payload

    def list_reports(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{REPORT_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )

    def find_by_strategy(self, strategy_id: str) -> dict[str, Any] | None:
        for report_id in self.list_reports():
            payload = self.load_report(report_id)
            if (payload["content"]["report"].get("strategy_id") == strategy_id):
                return payload
        return None
