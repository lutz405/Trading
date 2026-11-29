"""Strategy performance and robustness analysis.

Consumes only persisted Trade Ledgers and Walk-Forward results.  It never
executes research, never recalibrates a strategy and never treats training
results as out-of-sample evidence.  Every conclusion carries an explicit
evidence state and a falsification condition.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from tradingai.backtesting.telemetry import canonical_bytes, content_sha256

PERFORMANCE_VERSION = "1.0.0"
SCHEMA_VERSION = 1
REPORT_PREFIX = "PA-"
RECORD_SUFFIX = ".json"

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
INFERRED = "INFERRED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
EVIDENCE_STATES = (OBSERVED, DERIVED, INFERRED, INSUFFICIENT_EVIDENCE)

MIN_TRADES_FOR_EVIDENCE = 20
MIN_FOLDS_FOR_OOS = 3
MIN_TRADES_FOR_BOOTSTRAP = 20

DEFINITIONS: dict[str, dict[str, str]] = {
    "gross_pnl": {
        "formula": "suma de gross_pnl por operación",
        "denominator": "operaciones con gross_pnl finito",
        "missing": "se excluyen valores no finitos; si no hay valores, INSUFFICIENT_EVIDENCE",
        "limitations": "No incluye comisiones; el slippage ya está dentro de los precios efectivos.",
    },
    "net_pnl": {
        "formula": "suma de net_pnl observado = gross_pnl - fees",
        "denominator": "operaciones con net_pnl finito",
        "missing": "se excluyen valores no finitos; sin valores, INSUFFICIENT_EVIDENCE",
        "limitations": "No es una estimación de rendimiento futuro.",
    },
    "expectancy": {
        "formula": "media de net_pnl por operación",
        "denominator": "operaciones con net_pnl finito",
        "missing": "si no hay valores, INSUFFICIENT_EVIDENCE",
        "limitations": "Una media positiva no implica independencia entre operaciones.",
    },
    "profit_factor": {
        "formula": "suma de net_pnl positivos / abs(suma de net_pnl no positivos)",
        "denominator": "operaciones con net_pnl finito agrupadas por signo",
        "missing": "sin pérdidas, el valor es None y se documenta como no computable",
        "limitations": "Sensible a pocas pérdidas grandes; no es una razón de Sharpe.",
    },
    "win_rate": {
        "formula": "operaciones con net_pnl > 0 / operaciones con net_pnl finito",
        "denominator": "operaciones con net_pnl finito",
        "missing": "si denominador es cero, INSUFFICIENT_EVIDENCE",
        "limitations": "No pondera el tamaño de ganancias y pérdidas.",
    },
    "fees": {
        "formula": "suma de fees observados",
        "denominator": "operaciones con fees finitos",
        "missing": "se excluyen valores no finitos",
        "limitations": "No incluye slippage, que ya está en los precios ejecutados.",
    },
    "slippage": {
        "formula": "suma de entry_slippage + exit_slippage registrados",
        "denominator": "operaciones con ambos componentes finitos",
        "missing": "pares incompletos se excluyen",
        "limitations": "Contabilidad expositiva; no restar por segunda vez del PnL neto.",
    },
    "duration": {
        "formula": "exit_index - entry_index (barras mantenidas)",
        "denominator": "operaciones con índices finitos",
        "missing": "índices ausentes se excluyen",
        "limitations": "Es duración en barras, no tiempo reloj.",
    },
    "mae_mfe": {
        "formula": "MAE/MFE sobre velas [entry_idx, end) con end definido por el momento real de cierre",
        "denominator": "operaciones con extremos OHLC válidos en el rango",
        "missing": "sin velas válidas, NOT_AVAILABLE (nunca cero)",
        "limitations": "No se infiere trayectoria intrabar ni orden de extremos.",
    },
    "risk_to_result": {
        "formula": "net_pnl / initial_risk, initial_risk = qty * abs(entry - stop)",
        "denominator": "operaciones con riesgo inicial > 0 y finito",
        "missing": "riesgo ausente o cero se excluye",
        "limitations": "El stop usado es el de la configuración observada.",
    },
    "concentration": {
        "formula": "participación de las mayores ganancias en el total de ganancias positivas",
        "denominator": "suma de net_pnl positivos",
        "missing": "sin ganancias positivas, INSUFFICIENT_EVIDENCE",
        "limitations": "Una concentración alta indica dependencia de pocas operaciones.",
    },
    "trade_dependence": {
        "formula": "net_total sin la mejor operación / net_total; signo de ambos",
        "denominator": "total de operaciones con net_pnl finito",
        "missing": "sin operaciones, INSUFFICIENT_EVIDENCE",
        "limitations": "No mide independencia estadística; diagnosis de sensibilidad.",
    },
    "oos_consistency": {
        "formula": "media, desviación y reparto de signos de net_return por fold OOS válido",
        "denominator": "folds válidos con net_return finito",
        "missing": "folds inválidos o métricas no finitas se excluyen",
        "limitations": "La media de folds no es una serie concatenada ni una distribución muestral.",
    },
    "cost_sensitivity": {
        "formula": "(fees + slippage registrado) / abs(gross_pnl) por operación y media por fold",
        "denominator": "operaciones con gross_pnl finito distinto de cero",
        "missing": "gross nulo o ausente se excluye",
        "limitations": "Descriptivo del coste observado; no simula escenarios alternativos.",
    },
    "block_bootstrap": {
        "formula": "bootstrap determinista por bloques contiguos de net_pnl en orden temporal",
        "denominator": "operaciones con net_pnl finito en una sola configuración",
        "missing": "si hay menos del mínimo configurado, INSUFFICIENT_EVIDENCE",
        "limitations": "No establece independencia entre folds ni validez externa.",
    },
}

LIMITATIONS = (
    "Los ledgers no contienen curva de equity, series por barra ni escenarios de coste alternativos.",
    "Las operaciones dentro de un experimento pueden estar correlacionadas; el bootstrap usa bloques contiguos.",
    "Los folds OOS pueden usar el mismo experimento con configuraciones distintas; se comprueba solapamiento de ventanas.",
    "La media de métricas por fold no sustituye una serie OOS concatenada.",
    "Ninguna métrica aquí se usa para recalibrar o seleccionar parámetros.",
)


class PerformanceError(Exception):
    """Base error for performance analysis."""


class DuplicatePerformanceError(PerformanceError):
    """Raised when a performance report already exists."""


class CorruptPerformanceError(PerformanceError):
    """Raised when a stored performance report fails validation."""


@dataclass(frozen=True)
class PerformanceConfig:
    min_trades: int = MIN_TRADES_FOR_EVIDENCE
    min_folds: int = MIN_FOLDS_FOR_OOS
    bootstrap_samples: int = 200
    bootstrap_block: int = 5
    bootstrap_seed: int = 42

    def __post_init__(self) -> None:
        if self.min_trades < 1 or self.min_folds < 1:
            raise ValueError("minimum evidence thresholds must be positive")
        if self.bootstrap_samples < 1 or self.bootstrap_block < 1:
            raise ValueError("bootstrap configuration must be positive")


@dataclass(frozen=True)
class PerformanceReport:
    strategy_id: str
    experiment_ids: tuple[str, ...]
    performance: dict[str, Any]
    regime_performance: dict[str, Any]
    robustness: dict[str, Any]
    evidence: tuple[dict[str, Any], ...]
    confidence: dict[str, Any]
    warnings: tuple[str, ...]
    limitations: tuple[str, ...]
    falsification_conditions: tuple[str, ...]
    definitions: dict[str, dict[str, str]] = field(default_factory=lambda: dict(DEFINITIONS))
    analyzer_identity: dict[str, Any] = field(default_factory=lambda: performance_identity())

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["experiment_ids"] = list(self.experiment_ids)
        payload["evidence"] = list(self.evidence)
        payload["warnings"] = list(self.warnings)
        payload["limitations"] = list(self.limitations)
        payload["falsification_conditions"] = list(self.falsification_conditions)
        return _jsonable(payload)


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def performance_identity(config: PerformanceConfig | None = None) -> dict[str, Any]:
    config = config or PerformanceConfig()
    configuration = _jsonable(asdict(config))
    identity: dict[str, Any] = {
        "analyzer_version": PERFORMANCE_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "configuration": configuration,
        "configuration_sha256": hashlib.sha256(canonical_bytes(configuration)).hexdigest(),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(_jsonable(identity))).hexdigest()
    return identity


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if np.isfinite(number) else None


def _values(trades: list[dict[str, Any]], key: str) -> list[float]:
    return [value for trade in trades if (value := _number(trade.get(key))) is not None]


def _aggregate(values: list[float]) -> dict[str, Any]:
    if not values:
        return {
            "status": INSUFFICIENT_EVIDENCE, "n": 0, "value": None,
            "mean": None, "median": None, "std": None, "min": None, "max": None,
        }
    array = np.asarray(values, dtype=float)
    return {
        "status": OBSERVED,
        "n": len(values),
        "value": float(array.sum()),
        "mean": float(array.mean()),
        "median": float(np.median(array)),
        "std": float(array.std(ddof=0)),
        "min": float(array.min()),
        "max": float(array.max()),
    }


def _metric(definition: str, value: Any, denominator: int, status: str | None = None) -> dict[str, Any]:
    return {
        "definition": definition,
        "status": status or (OBSERVED if denominator > 0 and value is not None else INSUFFICIENT_EVIDENCE),
        "value": value,
        "denominator": denominator,
    }


def _group_metrics(
    trades: list[dict[str, Any]],
    key: str,
    *,
    attribution_basis: str,
    note: str,
) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for trade in trades:
        label = trade.get(key)
        if label is None:
            continue
        grouped.setdefault(str(label), []).append(trade)
    result: dict[str, Any] = {}
    for label, group in sorted(grouped.items()):
        nets = _values(group, "net_pnl")
        gross = _values(group, "gross_pnl")
        winners = [v for v in nets if v > 0]
        losses = [v for v in nets if v <= 0]
        result[label] = {
            "attribution_basis": attribution_basis,
            "note": note,
            "n_trades": len(group),
            "gross_pnl": _aggregate(gross),
            "net_pnl": _aggregate(nets),
            "expectancy": _metric("expectancy", float(np.mean(nets)) if nets else None, len(nets)),
            "profit_factor": _metric(
                "profit_factor",
                float(sum(winners) / abs(sum(losses))) if winners and sum(losses) != 0 else None,
                len(nets),
            ),
            "win_rate": _metric("win_rate", len(winners) / len(nets) if nets else None, len(nets)),
            "fees": _aggregate(_values(group, "fees")),
            "slippage": _aggregate([
                a + b for a, b in zip(_values(group, "entry_slippage"), _values(group, "exit_slippage"))
            ]),
            "distribution": {
                "winners": len(winners), "losers": len(losses),
                "best": _aggregate(winners), "worst": _aggregate(losses),
            },
            "by_direction": {
                side: {"n": len(rows), "net_pnl": _aggregate(_values(rows, "net_pnl"))}
                for side, rows in (
                    ("long", [t for t in group if t.get("direction") == "long"]),
                    ("short", [t for t in group if t.get("direction") == "short"]),
                )
            },
            "by_exit_reason": {
                reason: {"n": len(rows), "net_pnl": _aggregate(_values(rows, "net_pnl"))}
                for reason, rows in _by_field(group, "exit_reason")
            },
        }
    return result


def _by_field(trades: list[dict[str, Any]], key: str) -> list[tuple[str, list[dict[str, Any]]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for trade in trades:
        label = trade.get(key)
        if label is not None:
            grouped.setdefault(str(label), []).append(trade)
    return sorted(grouped.items())


def _block_bootstrap(values: list[float], config: PerformanceConfig) -> dict[str, Any]:
    if len(values) < MIN_TRADES_FOR_BOOTSTRAP:
        return {
            "status": INSUFFICIENT_EVIDENCE,
            "reason": f"se requieren al menos {MIN_TRADES_FOR_BOOTSTRAP} operaciones",
            "n": len(values),
        }
    rng = np.random.default_rng(config.bootstrap_seed)
    means: list[float] = []
    n = len(values)
    for _ in range(config.bootstrap_samples):
        sampled: list[float] = []
        while len(sampled) < n:
            start = int(rng.integers(0, n))
            sampled.extend(values[start : start + config.bootstrap_block])
        means.append(float(np.mean(sampled[:n])))
    array = np.asarray(means)
    return {
        "status": DERIVED,
        "definition": "block_bootstrap",
        "n": n,
        "samples": config.bootstrap_samples,
        "block": config.bootstrap_block,
        "mean_of_means": float(array.mean()),
        "p05": float(np.percentile(array, 5)),
        "p95": float(np.percentile(array, 95)),
        "fraction_nonpositive": float(np.mean(array <= 0)),
        "note": "Bloques contiguos preservan adyacencia temporal dentro de un experimento.",
    }


def analyze_performance(
    ledgers: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
    config: PerformanceConfig | None = None,
) -> PerformanceReport:
    """Aggregate persisted ledgers and OOS folds into an evidenced report."""

    config = config or PerformanceConfig()
    trades: list[dict[str, Any]] = []
    experiment_ids: list[str] = []
    for payload in ledgers:
        content_value = payload.get("content")
        content: dict[str, Any] = content_value if isinstance(content_value, dict) else payload
        identifier = str(content.get("experiment_id") or "")
        if identifier:
            experiment_ids.append(identifier)
        trades.extend(content.get("trades") or [])
    trades.sort(key=lambda t: (t.get("entry_index") if isinstance(t.get("entry_index"), int) else -1,
                               str(t.get("trade_id") or "")))

    nets = _values(trades, "net_pnl")
    gross = _values(trades, "gross_pnl")
    winners = [v for v in nets if v > 0]
    losses = [v for v in nets if v <= 0]
    fees = _values(trades, "fees")
    slippage = [
        a + b for a, b in zip(_values(trades, "entry_slippage"), _values(trades, "exit_slippage"))
    ]
    positive_sum = sum(winners)
    best = max(nets) if nets else None
    without_best = sum(nets) - best if best is not None and nets else None
    net_total = sum(nets) if nets else None
    top1 = max(winners) / positive_sum if winners and positive_sum > 0 else None
    top3 = sum(sorted(winners, reverse=True)[:3]) / positive_sum if winners and positive_sum > 0 else None

    performance: dict[str, Any] = {
        "gross_pnl": _metric("gross_pnl", sum(gross) if gross else None, len(gross)),
        "net_pnl": _metric("net_pnl", net_total, len(nets)),
        "expectancy": _metric("expectancy", float(np.mean(nets)) if nets else None, len(nets)),
        "profit_factor": _metric(
            "profit_factor",
            positive_sum / abs(sum(losses)) if winners and sum(losses) != 0 else None,
            len(nets),
        ),
        "win_rate": _metric("win_rate", len(winners) / len(nets) if nets else None, len(nets)),
        "fees": _metric("fees", sum(fees) if fees else None, len(fees)),
        "slippage": _metric("slippage", sum(slippage) if slippage else None, len(slippage)),
        "duration": _metric("duration", _aggregate(_values(trades, "holding_bars")),
                            len(_values(trades, "holding_bars"))),
        "mae": _metric("mae_mfe", _aggregate(_values(trades, "maer")), len(_values(trades, "maer"))),
        "mfe": _metric("mae_mfe", _aggregate(_values(trades, "mfer")), len(_values(trades, "mfer"))),
        "risk_to_result": _metric(
            "risk_to_result", _aggregate(_values(trades, "risk_to_result")),
            len(_values(trades, "risk_to_result")),
        ),
        "concentration": _metric(
            "concentration", {"top1_share": top1, "top3_share": top3}, len(winners)
        ),
        "trade_dependence": _metric(
            "trade_dependence",
            {
                "best_net_pnl": best,
                "net_total": net_total,
                "net_without_best": without_best,
                "sign_flips": bool(
                    net_total is not None and without_best is not None
                    and net_total * without_best < 0
                ),
            },
            len(nets),
        ),
        "by_direction": {
            side: {
                "n": len(rows),
                "net_pnl": _aggregate(_values(rows, "net_pnl")),
                "win_rate": _metric(
                    "win_rate",
                    sum(1 for v in _values(rows, "net_pnl") if v > 0) / len(_values(rows, "net_pnl"))
                    if _values(rows, "net_pnl") else None,
                    len(_values(rows, "net_pnl")),
                ),
            }
            for side, rows in (
                ("long", [t for t in trades if t.get("direction") == "long"]),
                ("short", [t for t in trades if t.get("direction") == "short"]),
            )
        },
        "by_exit_reason": {
            reason: {"n": len(rows), "net_pnl": _aggregate(_values(rows, "net_pnl"))}
            for reason, rows in _by_field(trades, "exit_reason")
        },
        "contribution": [
            {
                "trade_id": t.get("trade_id"),
                "net_pnl": t.get("net_pnl"),
                "share_of_positive": (
                    float(t["net_pnl"]) / positive_sum
                    if positive_sum > 0 and isinstance(t.get("net_pnl"), (int, float)) and t["net_pnl"] > 0
                    else None
                ),
            }
            for t in trades
            if t.get("trade_id") is not None
        ],
    }

    regime_performance = {
        "by_entry_regime": _group_metrics(
            trades, "entry_regime",
            attribution_basis="entry_regime",
            note="Atribución causal: la operación se asocia al régimen disponible al ejecutar.",
        ),
        "by_exit_regime": _group_metrics(
            trades, "exit_regime",
            attribution_basis="exit_regime_descriptive",
            note="Descriptivo del régimen al cierre; no atribuye causalmente todo el PnL a ese régimen.",
        ),
        "intermediate_regimes": {
            label: {
                "n_trades": count,
                "attribution_basis": "regimes_during",
                "note": "Solo presencia; no se atribuye PnL a un régimen intermedio.",
            }
            for label, count in sorted(
                Counter(
                    label
                    for trade in trades
                    for label in (trade.get("regimes_during") or [])
                ).items()
            )
        },
    }

    folds: list[dict[str, Any]] = []
    invalid = 0
    for summary in summaries:
        for fold in (summary.get("validation") or {}).get("folds") or []:
            if fold.get("invalid_reason"):
                invalid += 1
                continue
            folds.append(fold)
    folds.sort(key=lambda f: (f.get("evaluation_start") or -1, str(f.get("fold_id") or "")))
    overlap = any(
        folds[i - 1]["evaluation_end"] > folds[i]["evaluation_start"]
        for i in range(1, len(folds))
        if isinstance(folds[i - 1].get("evaluation_end"), int)
        and isinstance(folds[i].get("evaluation_start"), int)
    )
    fold_returns = [
        value for f in folds if (value := _number((f.get("oos_metrics") or {}).get("net_return"))) is not None
    ]
    fold_agg = _aggregate(fold_returns)
    cost_burden = [
        (a + b) / abs(g)
        for g, a, b in zip(gross, _values(trades, "fees"), slippage)
        if g != 0
    ]
    by_direction_net = [
        _aggregate(_values([t for t in trades if t.get("direction") == side], "net_pnl"))
        for side in ("long", "short")
    ]
    entry_regime_shares = {
        label: (agg["net_pnl"]["value"] or 0) / net_total
        for label, agg in regime_performance["by_entry_regime"].items()
        if net_total and agg.get("net_pnl", {}).get("value") is not None
    }

    warnings: list[str] = []
    if len(nets) < config.min_trades:
        warnings.append(f"Solo {len(nets)} operaciones; por debajo de {config.min_trades} para evidencia sólida.")
    if len(folds) < config.min_folds:
        warnings.append(f"Solo {len(folds)} folds OOS válidos; consistencia no concluyente.")
    if overlap:
        warnings.append("Las ventanas OOS se solapan; no se puede afirmar independencia.")
    if top1 is not None and top1 > 0.5:
        warnings.append("Más del 50% de las ganancias proviene de una sola operación.")
    if any(item and item.get("sign_flips") for item in [performance["trade_dependence"]["value"]]):
        warnings.append("Eliminar la mejor operación cambia el signo del resultado agregado.")
    if not slippage or len(slippage) != len(trades):
        warnings.append("Slippage incompleto en algunos ledgers; sensibilidad a costes limitada.")

    robustness = {
        "oos_consistency": _metric(
            "oos_consistency", fold_agg, len(fold_returns),
            status=OBSERVED if len(fold_returns) >= config.min_folds and not overlap
            else INSUFFICIENT_EVIDENCE,
        ),
        "fold_details": [
            {
                "fold_id": f.get("fold_id"),
                "evaluation_start": f.get("evaluation_start"),
                "evaluation_end": f.get("evaluation_end"),
                "net_return": (f.get("oos_metrics") or {}).get("net_return"),
                "max_drawdown": (f.get("oos_metrics") or {}).get("max_drawdown"),
                "selected_config_id": f.get("selected_config_id"),
            }
            for f in folds
        ],
        "independent_windows": {
            "status": OBSERVED if folds and not overlap else INSUFFICIENT_EVIDENCE,
            "n": len(folds) if folds and not overlap else 0,
            "overlap_detected": overlap,
            "invalid_folds": invalid,
            "rule": "ventanas [evaluation_start, evaluation_end) no solapables",
        },
        "profit_concentration": performance["concentration"],
        "cost_sensitivity": _metric(
            "cost_sensitivity", _aggregate(cost_burden), len(cost_burden), status=INFERRED
        ),
        "long_short_stability": {
            "status": OBSERVED if len(nets) >= config.min_trades else INSUFFICIENT_EVIDENCE,
            "long": by_direction_net[0],
            "short": by_direction_net[1],
            "opposite_signs": bool(
                by_direction_net[0].get("mean") is not None
                and by_direction_net[1].get("mean") is not None
                and by_direction_net[0]["mean"] * by_direction_net[1]["mean"] < 0
            ),
        },
        "regime_dependence": {
            "status": OBSERVED if entry_regime_shares else INSUFFICIENT_EVIDENCE,
            "shares_of_net": entry_regime_shares,
            "max_share": max(entry_regime_shares.values()) if entry_regime_shares else None,
        },
        "temporal_dependence": {
            "status": OBSERVED if folds else INSUFFICIENT_EVIDENCE,
            "first_oos": folds[0].get("evaluation_start") if folds else None,
            "last_oos_end": folds[-1].get("evaluation_end") if folds else None,
            "n_folds": len(folds),
            "note": "Orden cronológico verificado; no se concatenan retornos OOS.",
        },
        "trade_sensitivity": performance["trade_dependence"],
        "block_bootstrap": _block_bootstrap(nets, config),
    }

    evidence: list[dict[str, Any]] = [
        {
            "conclusion": "rendimiento agregado",
            "status": OBSERVED if len(nets) >= config.min_trades else INSUFFICIENT_EVIDENCE,
            "n_trades": len(nets), "n_folds": 0, "n_independent_windows": 0,
            "source": "Trade Ledgers persistidos",
        },
        {
            "conclusion": "consistencia OOS",
            "status": robustness["oos_consistency"]["status"],
            "n_trades": 0, "n_folds": len(folds),
            "n_independent_windows": robustness["independent_windows"]["n"],
            "source": "validation.folds de informes .rjson",
        },
        {
            "conclusion": "bootstrap por bloques",
            "status": robustness["block_bootstrap"]["status"],
            "n_trades": len(nets), "n_folds": 0, "n_independent_windows": 0,
            "source": "net_pnl de ledgers en orden temporal",
        },
    ]
    confidence_status = (
        INSUFFICIENT_EVIDENCE
        if all(item["status"] == INSUFFICIENT_EVIDENCE for item in evidence)
        else "LIMITED" if any(item["status"] == INSUFFICIENT_EVIDENCE for item in evidence)
        else "MODERATE"
    )
    return PerformanceReport(
        strategy_id=str(ledgers[0].get("content", {}).get("strategy_id") or "") if ledgers else "",
        experiment_ids=tuple(sorted(set(experiment_ids))),
        performance=performance,
        regime_performance=regime_performance,
        robustness=robustness,
        evidence=tuple(evidence),
        confidence={
            "status": confidence_status,
            "n_trades": len(nets),
            "n_folds": len(folds),
            "n_independent_windows": robustness["independent_windows"]["n"],
            "coverage": {
                "first_oos": robustness["temporal_dependence"]["first_oos"],
                "last_oos_end": robustness["temporal_dependence"]["last_oos_end"],
            },
            "note": "Un mínimo de operaciones no equivale a independencia estadística.",
        },
        warnings=tuple(warnings),
        limitations=LIMITATIONS,
        falsification_conditions=(
            "La conclusión de consistencia se refuta si nuevos folds OOS independientes cambian el signo del agregado.",
            "La conclusión de robustez se refuta si al excluir la mejor operación el resultado deja de ser estable.",
            "La atribución por régimen se refuta si la diferencia no se mantiene en ventanas OOS independientes.",
        ),
    )


def performance_root() -> Path:
    explicit = os.environ.get("TRADINGAI_PERFORMANCE_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser() / "performance").resolve()


class PerformanceStore:
    """Immutable, content-addressed performance reports."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else performance_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("performance root must be a directory")

    def report_id(self, report: PerformanceReport) -> str:
        payload = {
            "strategy_id": report.strategy_id,
            "content_sha256": content_sha256(_jsonable(report.to_dict())),
            "identity_hash": performance_identity()["identity_hash"],
        }
        return REPORT_PREFIX + hashlib.sha256(canonical_bytes(payload)).hexdigest()[:16]

    def _path(self, report_id: str) -> Path:
        if not re.fullmatch(r"PA-[A-Za-z0-9]{1,64}", report_id):
            raise ValueError("invalid performance report id")
        path = (self.root / f"{report_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("performance path escapes the store root")
        return path

    def save_report(self, report: PerformanceReport) -> Path:
        content = _jsonable(report.to_dict())
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(self.report_id(report))
        if path.exists():
            raise DuplicatePerformanceError(f"performance report already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_performance_", suffix=".json", delete=False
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
            raise PerformanceError(f"performance report not found: {report_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptPerformanceError(f"unreadable performance report: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptPerformanceError("unsupported performance schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "performance" not in content:
            raise CorruptPerformanceError("missing performance content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptPerformanceError("content hash mismatch")
        return payload

    def list_reports(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{REPORT_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )
