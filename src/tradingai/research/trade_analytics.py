"""Performance attribution over persisted execution telemetry.

This is a consumer of the trade ledger produced by ``backtesting.telemetry``.
It never executes research or trades, and it never rewrites historical records.
All figures are derived from observed ledger fields; unavailable values stay
explicitly unavailable.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from tradingai.backtesting.telemetry import (
    NOT_AVAILABLE,
    OBSERVED,
    canonical_bytes,
    telemetry_identity,
)

TRADE_ANALYTICS_VERSION = "1.1.0"
SCHEMA_VERSION = 1

COST_NOTE = (
    "El slippage ya está incorporado en los precios efectivos de entrada y salida "
    "mediante accounting.execution_price; net_pnl = gross_pnl - fees no lo resta "
    "por segunda vez. 'explicit_costs_recorded' es solo contabilidad expositiva y "
    "no debe restarse de gross_pnl."
)

FORMULAS = {
    "net_pnl": "Trade.pnl observado: gross_pnl - entry_fee - exit_fee (motor).",
    "gross_pnl": "qty * (exit - entry) para long; qty * (entry - exit) para short (accounting.gross_pnl).",
    "explicit_costs_recorded": "fees + entry_slippage + exit_slippage del ledger. " + COST_NOTE,
    "costs": "Alias deprecado de explicit_costs_recorded. " + COST_NOTE,
    "price_impact": "entry_price - entry_reference_price; exit_price - exit_reference_price (derivado).",
    "holding_bars": "exit_index - entry_index (índices observados del motor).",
    "maer": (
        "(entry - min(low)) / entry para long; (max(high) - entry) / entry para short, "
        "sobre velas [entry_idx, end); end excluye la vela de salida salvo en cierre al final de datos."
    ),
    "mfer": (
        "(max(high) - entry) / entry para long; (entry - min(low)) / entry para short, "
        "sobre velas [entry_idx, end); end excluye la vela de salida salvo en cierre al final de datos."
    ),
    "initial_risk": "qty * abs(entry_price - stop_loss), con stop_loss observado en la apertura.",
    "risk_to_result": "net_pnl / initial_risk, solo si initial_risk > 0.",
    "concentration": "suma de los n mayores PnL positivos / suma de todos los PnL positivos.",
    "confidence": "Con menos de 5 operaciones las agregaciones se marcan como poca evidencia.",
}

LOW_EVIDENCE_THRESHOLD = 5


class TradeAnalyticsError(Exception):
    """Base error for trade analytics."""


@dataclass(frozen=True)
class TradeAnalyticsReport:
    experiment_id: str
    strategy_id: str
    n_trades: int
    n_events: int
    pnl_summary: dict[str, Any]
    by_direction: dict[str, Any]
    by_exit_reason: dict[str, Any]
    by_entry_regime: dict[str, Any]
    by_exit_regime: dict[str, Any]
    duration: dict[str, Any]
    cost_analysis: dict[str, Any]
    distribution: dict[str, Any]
    concentration: dict[str, Any]
    individual_contribution: tuple[dict[str, Any], ...]
    position_analytics: dict[str, Any]
    timeline: tuple[dict[str, Any], ...]
    confidence: dict[str, Any]
    formulas: dict[str, str] = field(default_factory=lambda: dict(FORMULAS))
    telemetry_identity: dict[str, Any] = field(default_factory=telemetry_identity)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["individual_contribution"] = list(self.individual_contribution)
        payload["timeline"] = list(self.timeline)
        return payload


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _aggregate(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"status": NOT_AVAILABLE, "reason": "sin observaciones suficientes"}
    ordered = sorted(values)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    return {
        "status": OBSERVED,
        "n": len(values),
        "sum": sum(values),
        "mean": sum(values) / len(values),
        "median": median,
        "min": ordered[0],
        "max": ordered[-1],
    }


def analyze_trade_ledger(ledger: dict[str, Any]) -> TradeAnalyticsReport:
    """Build attribution from a persisted ledger, without modifying it."""

    content_value = ledger.get("content")
    content: dict[str, Any] = content_value if isinstance(content_value, dict) else ledger
    trades: list[dict[str, Any]] = list(content.get("trades") or [])
    events: list[dict[str, Any]] = list(content.get("events") or [])

    nets = [value for t in trades if (value := _number(t.get("net_pnl"))) is not None]
    gross = [value for t in trades if (value := _number(t.get("gross_pnl"))) is not None]
    fees = [value for t in trades if (value := _number(t.get("fees"))) is not None]
    entry_slip = [value for t in trades if (value := _number(t.get("entry_slippage"))) is not None]
    exit_slip = [value for t in trades if (value := _number(t.get("exit_slippage"))) is not None]
    slippage = [a + b for a, b in zip(entry_slip, exit_slip)] if entry_slip and exit_slip else []
    costs = [value for t in trades if (value := _number(t.get("fees"))) is not None]
    if costs and entry_slip and exit_slip and len(costs) == len(entry_slip) == len(exit_slip):
        costs = [a + b + c for a, b, c in zip(costs, entry_slip, exit_slip)]

    def group_by(key: str) -> dict[str, Any]:
        grouped: dict[str, list[float]] = {}
        for trade in trades:
            label = trade.get(key)
            value = _number(trade.get("net_pnl"))
            if label is None or value is None:
                continue
            grouped.setdefault(str(label), []).append(value)
        return {name: _aggregate(values) for name, values in sorted(grouped.items())}

    durations = [
        float(value) for t in trades if (value := _number(t.get("holding_bars"))) is not None
    ]
    winners = [value for value in nets if value > 0]
    losers = [value for value in nets if value <= 0]
    concentration: dict[str, Any] = {"status": NOT_AVAILABLE, "reason": "sin PnL positivo"}
    if winners and sum(winners) > 0:
        ordered = sorted(winners, reverse=True)
        top1 = ordered[0] / sum(winners)
        top3 = sum(ordered[:3]) / sum(winners)
        concentration = {
            "status": OBSERVED,
            "top1_share": top1,
            "top3_share": top3,
            "note": "Concentración alta implica dependencia de pocas operaciones; no es una conclusión estadística.",
        }

    individual = tuple(
        {
            "trade_id": t.get("trade_id"),
            "net_pnl": t.get("net_pnl"),
            "exit_reason": t.get("exit_reason"),
            "entry_regime": t.get("entry_regime"),
            "holding_bars": t.get("holding_bars"),
        }
        for t in trades
        if t.get("trade_id") is not None
    )
    position_metrics: dict[str, dict[str, Any]] = {}
    for key in ("maer", "mfer", "initial_risk", "risk_to_result"):
        values = [value for t in trades if (value := _number(t.get(key))) is not None]
        position_metrics[key] = _aggregate(values)

    n_trades = len(trades)
    low_evidence = n_trades < LOW_EVIDENCE_THRESHOLD
    return TradeAnalyticsReport(
        experiment_id=str(content.get("experiment_id") or ""),
        strategy_id=str(content.get("strategy_id") or ""),
        n_trades=n_trades,
        n_events=len(events),
        pnl_summary={
            "gross": _aggregate(gross),
            "net": _aggregate(nets),
            "explicit_costs_recorded": _aggregate(costs),
            "costs": _aggregate(costs),  # deprecated alias, same meaning
            "cost_note": COST_NOTE,
        },
        by_direction=group_by("direction"),
        by_exit_reason=group_by("exit_reason"),
        by_entry_regime=group_by("entry_regime"),
        by_exit_regime=group_by("exit_regime"),
        duration=_aggregate(durations),
        cost_analysis={
            "fees": _aggregate(fees),
            "slippage_recorded": _aggregate(slippage),
            "slippage": _aggregate(slippage),  # deprecated alias
            "explicit_costs_recorded": _aggregate(costs),
            "total_costs": _aggregate(costs),  # deprecated alias
            "entry_price_impact": _aggregate([
                value for t in trades if (value := _number(t.get("entry_price_impact"))) is not None
            ]),
            "exit_price_impact": _aggregate([
                value for t in trades if (value := _number(t.get("exit_price_impact"))) is not None
            ]),
            "note": COST_NOTE + " Slippage registrado = entry_slippage + exit_slippage; "
            "impacto en precio = precio efectivo - precio de referencia.",
        },
        distribution={
            "winners": len(winners),
            "losers": len(losers),
            "win_rate": len(winners) / len(nets) if nets else None,
            "best": _aggregate(winners),
            "worst": _aggregate(losers),
        },
        concentration=concentration,
        individual_contribution=individual,
        position_analytics=position_metrics,
        timeline=tuple(sorted(events, key=lambda e: (e.get("index", -1), e.get("sequence", 0)))),
        confidence={
            "status": OBSERVED if not low_evidence else "LOW_EVIDENCE",
            "n_trades": n_trades,
            "threshold": LOW_EVIDENCE_THRESHOLD,
            "note": (
                "Agregaciones con menos de 5 operaciones no sostienen conclusiones sólidas."
                if low_evidence
                else "Muestra suficiente para describir, no para predecir rendimiento futuro."
            ),
        },
    )


def trade_analytics_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "analyzer_version": TRADE_ANALYTICS_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "telemetry_identity": telemetry_identity(),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(_jsonable(identity))).hexdigest()
    return identity
