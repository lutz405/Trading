"""Execution cost stress testing over persisted Trade Ledgers.

Historical simulation only.  No orders, no broker, no live trading.  Original
ledgers are never modified.

Critical convention: a ledger's ``entry_price``/``exit_price`` already include
historical slippage.  Alternative cost scenarios are therefore rebuilt from
``entry_reference_price``/``exit_reference_price`` and quantity, never by
subtracting recorded slippage from effective prices.  Those two methods are
kept strictly separate.  Missing inputs produce NOT_AVAILABLE, not a guess.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tradingai.accounting import execution_price
from tradingai.backtesting.telemetry import canonical_bytes, content_sha256

COST_STRESS_VERSION = "1.0.0"
SCHEMA_VERSION = 1
REPORT_PREFIX = "CS-"
RECORD_SUFFIX = ".json"

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
SIMULATED = "SIMULATED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
EVIDENCE_STATES = (OBSERVED, DERIVED, SIMULATED, INSUFFICIENT_EVIDENCE)

MIN_TRADES_FOR_EVIDENCE = 20
MIN_FOLDS_FOR_EVIDENCE = 3

ASSUMPTIONS = (
    "Los precios de referencia son los del ledger (apertura/cierre sin slippage).",
    "La cantidad y la dirección se conservan igual que en la operación original.",
    "El slippage simulado se aplica con accounting.execution_price, igual que el motor.",
    "Las comisiones se calculan sobre los precios ejecutados simulados.",
    "Los escenarios adversos y extremos son hipotéticos; no son resultados observados.",
    "No se recalibra ni se selecciona ninguna configuración con estos resultados.",
)

LIMITATIONS = (
    "Sin precios de referencia, la operación no puede simularse y se marca NOT_AVAILABLE.",
    "El ledger conserva fees agregadas; la tasa base se deriva del total de notionals.",
    "Los resultados por fold asignan operaciones por índice de entrada dentro de la ventana OOS.",
    "PnL por operación y net_return por fold son magnitudes distintas; no se equiparan.",
    "Un PnL positivo bajo costes alternativos no demuestra robustez estadística.",
)


class CostStressError(Exception):
    """Base error for cost stress analysis."""


class DuplicateCostStressError(CostStressError):
    """Raised when a cost stress report already exists."""


class CorruptCostStressError(CostStressError):
    """Raised when a stored cost stress report fails validation."""


@dataclass(frozen=True)
class CostScenario:
    scenario_id: str
    label: str
    category: str
    entry_fee: float
    exit_fee: float
    entry_slippage: float
    exit_slippage: float
    description: str = ""

    def __post_init__(self) -> None:
        if not self.scenario_id or self.category not in {"base", "adverse", "extreme", "custom"}:
            raise ValueError("invalid cost scenario")
        for name in ("entry_fee", "exit_fee", "entry_slippage", "exit_slippage"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or value < 0 or not (_finite_float(value)):
                raise ValueError(f"invalid scenario rate: {name}")

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class CostStressConfig:
    scenarios: tuple[CostScenario, ...] = ()
    min_trades: int = MIN_TRADES_FOR_EVIDENCE
    min_folds: int = MIN_FOLDS_FOR_EVIDENCE

    def __post_init__(self) -> None:
        if self.min_trades < 1 or self.min_folds < 1:
            raise ValueError("evidence thresholds must be positive")
        if len({s.scenario_id for s in self.scenarios}) != len(self.scenarios):
            raise ValueError("duplicate scenario ids")


@dataclass(frozen=True)
class CostStressReport:
    experiment_ids: tuple[str, ...]
    n_trades: int
    n_simulated: int
    scenarios: tuple[dict[str, Any], ...]
    by_scenario: dict[str, Any]
    break_even: dict[str, Any]
    sign_flips: dict[str, Any]
    long_short: dict[str, Any]
    by_entry_regime: dict[str, Any]
    fold_results: tuple[dict[str, Any], ...]
    evidence: tuple[dict[str, Any], ...]
    assumptions: tuple[str, ...] = ASSUMPTIONS
    limitations: tuple[str, ...] = LIMITATIONS
    warnings: tuple[str, ...] = ()
    definitions: dict[str, str] = field(default_factory=lambda: dict(DEFINITIONS))
    analyzer_identity: dict[str, Any] = field(default_factory=lambda: cost_stress_identity())

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


DEFINITIONS: dict[str, str] = {
    "reconstructed_execution": "execution_price(reference, side, simulated_slippage, opening/closing).",
    "gross_pnl": "qty*(exit_exec-entry_exec) para long; qty*(entry_exec-exit_exec) para short.",
    "fees": "entry_exec*qty*entry_fee + exit_exec*qty*exit_fee.",
    "net_pnl": "gross_pnl - fees; el slippage ya está dentro de los precios ejecutados.",
    "degradation": "(net_base - net_scenario) / abs(net_base) si net_base != 0; si no, diferencia absoluta.",
    "sign_flip": "net_scenario * net_base < 0, contado sobre operaciones simuladas con base finita.",
    "break_even": "suma(net_base) / suma(entry_notional + exit_notional): tasa uniforme que anula el resultado.",
    "fold_stress": "PnL simulado por escenario para operaciones con entry_index en [evaluation_start, evaluation_end).",
}


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def _finite_float(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if _finite_float(number) else None


def cost_stress_identity(config: CostStressConfig | None = None) -> dict[str, Any]:
    config = config or CostStressConfig()
    identity: dict[str, Any] = {
        "analyzer_version": COST_STRESS_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "configuration": _jsonable(asdict(config)),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(_jsonable(identity))).hexdigest()
    return identity


def _base_rates(trade: dict[str, Any]) -> dict[str, float] | None:
    """Derive historical fee and slippage rates from the ledger."""

    qty = _number(trade.get("quantity"))
    entry_ref = _number(trade.get("entry_reference_price"))
    exit_ref = _number(trade.get("exit_reference_price"))
    entry_price = _number(trade.get("entry_price"))
    exit_price = _number(trade.get("exit_price"))
    slip_in = _number(trade.get("entry_slippage"))
    slip_out = _number(trade.get("exit_slippage"))
    fees = _number(trade.get("fees"))
    if not all(v is not None for v in (qty, entry_ref, exit_ref, entry_price, exit_price,
                                       slip_in, slip_out, fees)):
        return None
    assert qty is not None and entry_ref is not None and exit_ref is not None
    assert entry_price is not None and exit_price is not None
    assert slip_in is not None and slip_out is not None and fees is not None
    if min(qty, entry_ref, exit_ref, entry_price, exit_price) <= 0:
        return None
    rate_in = slip_in / (qty * entry_ref)
    rate_out = slip_out / (qty * exit_ref)
    notional = entry_price * qty + exit_price * qty
    fee_rate = fees / notional if notional > 0 else None
    if fee_rate is None:
        return None
    return {"entry_slippage": rate_in, "exit_slippage": rate_out, "fee_rate": fee_rate}


def simulate_trade(
    trade: dict[str, Any],
    scenario: CostScenario,
) -> dict[str, Any]:
    """Recompute one trade under a cost scenario using reference prices."""

    rates = _base_rates(trade)
    if rates is None:
        return {
            "status": INSUFFICIENT_EVIDENCE,
            "reason": "faltan precios de referencia, cantidad, costes o precios efectivos",
            "value": None,
        }
    qty = float(trade["quantity"])
    side = str(trade.get("direction") or "")
    entry_ref = float(trade["entry_reference_price"])
    exit_ref = float(trade["exit_reference_price"])
    try:
        entry_exec = execution_price(entry_ref, side, scenario.entry_slippage, opening=True)
        exit_exec = execution_price(exit_ref, side, scenario.exit_slippage, opening=False)
    except ValueError as exc:
        return {"status": INSUFFICIENT_EVIDENCE, "reason": str(exc), "value": None}
    gross = qty * (exit_exec - entry_exec) if side == "long" else qty * (entry_exec - exit_exec)
    fees = entry_exec * qty * scenario.entry_fee + exit_exec * qty * scenario.exit_fee
    # Slippage is embedded in execution prices; it is never subtracted again.
    net = gross - fees
    return {
        "status": SIMULATED if scenario.category != "base" else DERIVED,
        "trade_id": trade.get("trade_id"),
        "side": side,
        "entry_reference_price": entry_ref,
        "exit_reference_price": exit_ref,
        "entry_execution_price": entry_exec,
        "exit_execution_price": exit_exec,
        "quantity": qty,
        "gross_pnl": gross,
        "entry_fee": entry_exec * qty * scenario.entry_fee,
        "exit_fee": exit_exec * qty * scenario.exit_fee,
        "fees": fees,
        "slippage_embedded": True,
        "net_pnl": net,
        "historical_net_pnl": _number(trade.get("net_pnl")),
        "notional": entry_exec * qty + exit_exec * qty,
    }


def _scenario_rate(scenario: CostScenario, rates: dict[str, float], key: str) -> float:
    if scenario.category == "base":
        return rates["fee_rate"] if key.endswith("fee") else rates[key]
    value = getattr(scenario, key)
    return float(value)


def simulate_trade_with_rates(trade: dict[str, Any], scenario: CostScenario) -> dict[str, Any]:
    """Simulate using derived historical rates for the base scenario."""

    rates = _base_rates(trade)
    if rates is None:
        return simulate_trade(trade, scenario)
    resolved = CostScenario(
        scenario_id=scenario.scenario_id,
        label=scenario.label,
        category=scenario.category,
        entry_fee=_scenario_rate(scenario, rates, "entry_fee"),
        exit_fee=_scenario_rate(scenario, rates, "exit_fee"),
        entry_slippage=_scenario_rate(scenario, rates, "entry_slippage"),
        exit_slippage=_scenario_rate(scenario, rates, "exit_slippage"),
        description=scenario.description,
    )
    result = simulate_trade(trade, resolved)
    result["scenario_id"] = scenario.scenario_id
    return result


def _aggregate(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"status": INSUFFICIENT_EVIDENCE, "n": 0, "value": None, "mean": None}
    total = sum(values)
    return {
        "status": OBSERVED,
        "n": len(values),
        "value": total,
        "mean": total / len(values),
        "min": min(values),
        "max": max(values),
    }


def _metrics(simulations: list[dict[str, Any]]) -> dict[str, Any]:
    nets = [item["net_pnl"] for item in simulations if _number(item.get("net_pnl")) is not None]
    winners = [v for v in nets if v > 0]
    losses = [v for v in nets if v <= 0]
    return {
        "n": len(simulations),
        "net_pnl": _aggregate(nets),
        "expectancy": _aggregate([v / len(nets) for v in nets]) if nets else _aggregate([]),
        "profit_factor": (
            sum(winners) / abs(sum(losses)) if winners and sum(losses) != 0 else None
        ),
        "win_rate": len(winners) / len(nets) if nets else None,
        "gross_pnl": _aggregate([item["gross_pnl"] for item in simulations]),
        "fees": _aggregate([item["fees"] for item in simulations]),
    }


def default_scenarios() -> tuple[CostScenario, ...]:
    return (
        CostScenario("base", "Base histórico derivado", "base", 0, 0, 0, 0,
                     "Tasas derivadas del ledger; reconstrucción del resultado observado."),
        CostScenario("adverse", "Adverso hipotético", "adverse", 0.002, 0.002, 0.001, 0.001,
                     "Duplica comisiones y slippage típicos. Simulación, no observación."),
        CostScenario("extreme", "Extremo hipotético", "extreme", 0.005, 0.005, 0.003, 0.003,
                     "Escenario extremo explícitamente hipotético; no implica predicción."),
    )


def analyze_cost_stress(
    ledgers: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
    config: CostStressConfig | None = None,
) -> CostStressReport:
    config = config or CostStressConfig(scenarios=default_scenarios())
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

    simulated: dict[str, list[dict[str, Any]]] = {}
    for scenario in config.scenarios:
        simulated[scenario.scenario_id] = [
            result for trade in trades
            if (result := simulate_trade_with_rates(trade, scenario)).get("status")
            in {DERIVED, SIMULATED}
        ]

    base = simulated.get("base", [])
    base_by_id = {item["trade_id"]: item["net_pnl"] for item in base}
    by_scenario: dict[str, Any] = {}
    sign_flips: dict[str, Any] = {}
    degradation: dict[str, Any] = {}
    for scenario in config.scenarios:
        rows = simulated[scenario.scenario_id]
        metrics = _metrics(rows)
        flips = [
            item["trade_id"] for item in rows
            if item["trade_id"] in base_by_id
            and item["net_pnl"] * base_by_id[item["trade_id"]] < 0
        ]
        deltas: list[float] = []
        for item in rows:
            baseline = base_by_id.get(item["trade_id"])
            if baseline is None:
                continue
            delta = baseline - item["net_pnl"]
            deltas.append(delta / abs(baseline) if baseline != 0 else delta)
        metrics["status"] = SIMULATED if scenario.category != "base" else DERIVED
        metrics["sign_flips"] = flips
        metrics["degradation"] = _aggregate(deltas)
        by_scenario[scenario.scenario_id] = metrics
        sign_flips[scenario.scenario_id] = {
            "status": SIMULATED if scenario.category != "base" else DERIVED,
            "count": len(flips),
            "of": len(rows),
            "trade_ids": flips[:10],
        }
        degradation[scenario.scenario_id] = metrics["degradation"]

    net_total = base_by_id and sum(base_by_id.values()) or 0.0
    notionals = [item["notional"] for item in base if _number(item.get("notional"))]
    break_even = {
        "status": DERIVED if base and notionals else INSUFFICIENT_EVIDENCE,
        "formula": "break_even",
        "net_base": net_total,
        "total_notional": sum(notionals),
        "uniform_cost_rate": (
            net_total / sum(notionals)
            if notionals and sum(notionals) > 0 and net_total > 0
            else None
        ),
        "note": "Tasa uniforme hipotética que anularía el resultado base; no es un coste observado.",
    }

    def group(key: str) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for label in sorted({str(t.get(key)) for t in trades if t.get(key) is not None}):
            subset = {t.get("trade_id") for t in trades if str(t.get(key)) == label}
            result[label] = {
                scenario.scenario_id: _metrics([
                    item for item in simulated[scenario.scenario_id]
                    if item.get("trade_id") in subset
                ])
                for scenario in config.scenarios
            }
        return result

    long_short = group("direction")
    by_regime = group("entry_regime")

    folds: list[dict[str, Any]] = []
    for summary in summaries:
        for fold_data in (summary.get("validation") or {}).get("folds") or []:
            if fold_data.get("invalid_reason"):
                continue
            start, end = fold_data.get("evaluation_start"), fold_data.get("evaluation_end")
            if not isinstance(start, int) or not isinstance(end, int):
                continue
            in_window = {
                t.get("trade_id") for t in trades
                if isinstance(t.get("entry_index"), int) and start <= t["entry_index"] < end
            }
            folds.append({
                "fold_id": fold_data.get("fold_id"),
                "evaluation_start": start,
                "evaluation_end": end,
                "observed_net_return": (fold_data.get("oos_metrics") or {}).get("net_return"),
                "simulated": {
                    scenario.scenario_id: _metrics([
                        item for item in simulated[scenario.scenario_id]
                        if item.get("trade_id") in in_window
                    ])
                    for scenario in config.scenarios
                },
                "status": SIMULATED,
                "note": "PnL simulado por ventana; no es el net_return observado del fold.",
            })
    folds.sort(key=lambda item: (item["evaluation_start"], str(item["fold_id"])))
    overlap = any(
        folds[i - 1]["evaluation_end"] > folds[i]["evaluation_start"]
        for i in range(1, len(folds))
    )

    warnings: list[str] = []
    if len(base) < config.min_trades:
        warnings.append(f"Solo {len(base)} operaciones reconstruibles; evidencia limitada.")
    if len(folds) < config.min_folds or overlap:
        warnings.append("Folds insuficientes o solapados: no se afirma independencia.")
    skipped = len(trades) - len(base)
    if skipped:
        warnings.append(f"{skipped} operaciones no pudieron reconstruirse (NOT_AVAILABLE).")
    for scenario in config.scenarios:
        if scenario.category == "extreme":
            warnings.append(f"{scenario.label} es un escenario hipotético extremo, no una predicción.")

    evidence = tuple(
        {
            "conclusion": scenario.label,
            "status": SIMULATED if scenario.category != "base" else DERIVED,
            "n_trades": len(simulated[scenario.scenario_id]),
            "n_folds": len(folds),
            "n_independent_windows": 0 if overlap else len(folds),
            "source": "Trade Ledgers persistidos + escenario configurado",
        }
        for scenario in config.scenarios
    )
    return CostStressReport(
        experiment_ids=tuple(sorted(set(experiment_ids))),
        n_trades=len(trades),
        n_simulated=len(base),
        scenarios=tuple(s.to_dict() for s in config.scenarios),
        by_scenario=by_scenario,
        break_even=break_even,
        sign_flips=sign_flips,
        long_short=long_short,
        by_entry_regime=by_regime,
        fold_results=tuple(folds),
        evidence=evidence,
        warnings=tuple(warnings),
    )


def cost_stress_root() -> Path:
    explicit = os.environ.get("TRADINGAI_COST_STRESS_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser() / "cost_stress").resolve()


class CostStressStore:
    """Immutable, content-addressed cost stress reports."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else cost_stress_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("cost stress root must be a directory")

    def report_id(self, report: CostStressReport) -> str:
        payload = {
            "content_sha256": content_sha256(_jsonable(report.to_dict())),
            "identity_hash": cost_stress_identity()["identity_hash"],
        }
        return REPORT_PREFIX + hashlib.sha256(canonical_bytes(payload)).hexdigest()[:16]

    def _path(self, report_id: str) -> Path:
        if not re.fullmatch(r"CS-[A-Za-z0-9]{1,64}", report_id):
            raise ValueError("invalid cost stress report id")
        path = (self.root / f"{report_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("cost stress path escapes the store root")
        return path

    def save_report(self, report: CostStressReport) -> Path:
        content = _jsonable(report.to_dict())
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(self.report_id(report))
        if path.exists():
            raise DuplicateCostStressError(f"cost stress report already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_cost_stress_", suffix=".json", delete=False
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
            raise CostStressError(f"cost stress report not found: {report_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptCostStressError(f"unreadable cost stress report: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptCostStressError("unsupported cost stress schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "by_scenario" not in content:
            raise CorruptCostStressError("missing cost stress content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptCostStressError("content hash mismatch")
        return payload

    def list_reports(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{REPORT_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )
