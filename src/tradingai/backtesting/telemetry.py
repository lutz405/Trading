"""Execution telemetry and immutable trade ledger for BacktestEngine.

Instrumentation is opt-in at construction time: ``BacktestEngine(..., telemetry=collector)``.
Without a collector the engine behaves exactly as before.  The collector only
observes values the engine already computes; it never changes an order, a fill
or a metric.

Values are labelled explicitly:
  OBSERVED  - written directly by the engine (prices, fees, indices, reasons)
  DERIVED   - calculated afterwards from persisted ledger data and real OHLC
  NOT_AVAILABLE - the engine or the store does not preserve the value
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

import numpy as np
import pandas as pd

TELEMETRY_SCHEMA_VERSION = 1
TELEMETRY_VERSION = "1.1.0"
RECORD_SUFFIX = ".json"
LEDGER_PREFIX = "TL-"

EVENT_TYPES = (
    "SIGNAL_RECEIVED",
    "ORDER_PENDING",
    "ENTRY_EXECUTED",
    "POSITION_UPDATED",
    "STOP_TRIGGERED",
    "TAKE_PROFIT_TRIGGERED",
    "STRATEGY_EXIT_TRIGGERED",
    "GAP_EXIT",
    "POSITION_CLOSED",
    "END_OF_DATA_CLOSE",
)

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
NOT_AVAILABLE = "NOT_AVAILABLE"

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _jsonable(value: Any) -> Any:
    """Normalize tuples to lists before hashing or serialization."""

    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def _reject_non_finite(value: Any, path: str = "$") -> None:
    """Reject NaN/Infinity anywhere, including nested event evidence."""

    if isinstance(value, dict):
        for key, item in value.items():
            _reject_non_finite(item, f"{path}.{key}")
        return
    if isinstance(value, (tuple, list)):
        for index, item in enumerate(value):
            _reject_non_finite(item, f"{path}[{index}]")
        return
    if (
        isinstance(value, (float, int, np.floating, np.integer))
        and not isinstance(value, bool)
        and not math.isfinite(float(value))
    ):
        raise NonFiniteTelemetryError(f"non-finite telemetry value at {path}: {value}")


def canonical_bytes(payload: Any) -> bytes:
    """Canonical JSON: same convention as research stores, strict about NaN/Inf."""

    return json.dumps(
        _jsonable(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
        allow_nan=False,
    ).encode("utf-8")


def content_sha256(content: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(content)).hexdigest()


class TelemetryError(Exception):
    """Base error for telemetry persistence."""


class DuplicateTelemetryError(TelemetryError):
    """Raised when a ledger for an experiment already exists."""


class CorruptTelemetryError(TelemetryError):
    """Raised when a stored ledger fails validation."""


class NonFiniteTelemetryError(TelemetryError):
    """Raised when a ledger contains NaN or Infinity before persistence."""


@dataclass(frozen=True)
class ExecutionEvent:
    sequence: int
    event_type: str
    index: int | None
    timestamp: str | None
    trade_id: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.event_type not in EVENT_TYPES:
            raise ValueError(f"unsupported event type: {self.event_type}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TradeRecord:
    trade_id: str
    experiment_id: str
    strategy_id: str
    direction: str | None = None
    entry_timestamp: str | None = None
    exit_timestamp: str | None = None
    entry_index: int | None = None
    exit_index: int | None = None
    entry_price: float | None = None
    exit_price: float | None = None
    quantity: float | None = None
    notional: float | None = None
    initial_capital: float | None = None
    gross_pnl: float | None = None
    net_pnl: float | None = None
    fees: float | None = None
    entry_slippage: float | None = None
    exit_slippage: float | None = None
    entry_reference_price: float | None = None
    exit_reference_price: float | None = None
    entry_price_impact: float | None = None
    exit_price_impact: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    exit_reason: str | None = None
    holding_bars: int | None = None
    entry_regime: str | None = None
    exit_regime: str | None = None
    regimes_during: tuple[str, ...] = ()
    signal_regime: str | None = None
    maer: float | None = None
    mfer: float | None = None
    initial_risk: float | None = None
    risk_to_result: float | None = None
    field_provenance: dict[str, str] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


class TelemetryCollector:
    """Accumulates events and raw trade snapshots during a single engine run."""

    def __init__(self) -> None:
        self.events: list[ExecutionEvent] = []
        self.raw_trades: list[dict[str, Any]] = []
        self._sequence = 0

    def emit(
        self,
        event_type: str,
        *,
        index: int | None = None,
        timestamp: str | None = None,
        trade_id: str | None = None,
        **evidence: Any,
    ) -> None:
        self._sequence += 1
        self.events.append(
            ExecutionEvent(
                sequence=self._sequence,
                event_type=event_type,
                index=index,
                timestamp=timestamp,
                trade_id=trade_id,
                evidence=evidence,
            )
        )

    def record_trade(
        self, trade: Any, *, trade_id: str, initial_capital: float, **extra: Any
    ) -> None:
        payload = asdict(trade) if hasattr(trade, "__dataclass_fields__") else dict(trade)
        payload.update({"trade_id": trade_id, "initial_capital": initial_capital})
        payload.update(extra)
        self.raw_trades.append(payload)

    def reset(self) -> None:
        self.events = []
        self.raw_trades = []
        self._sequence = 0

    def snapshot(self) -> dict[str, Any]:
        return {
            "telemetry_version": TELEMETRY_VERSION,
            "events": [event.to_dict() for event in self.events],
            "raw_trades": list(self.raw_trades),
        }


# ---------------------------------------------------------------------------
# Ledger construction (derived values documented, no fabricated observations)
# ---------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None or value is pd.NaT:
        return None
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(stamp) else stamp.isoformat()


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


def _regime_at(regimes: pd.Series | None, index: int | None) -> str | None:
    if regimes is None or index is None or index < 0 or index >= len(regimes):
        return None
    value = regimes.iloc[index]
    return None if pd.isna(value) else str(value)


def _exit_timing(
    events: list[ExecutionEvent],
    trade_id: str,
    exit_reason: str | None,
) -> str:
    """Determine when the exit was executed: open, intrabar or bar close.

    Values are derived from events the engine really emitted.  Without
    telemetry, the conservative assumption is an open/intrabar exit so that a
    later bar extreme can never leak into the trade metrics.
    """

    for event in events:
        if event.trade_id != trade_id:
            continue
        if event.event_type in ("GAP_EXIT", "STRATEGY_EXIT_TRIGGERED"):
            return "open"
        if event.event_type == "END_OF_DATA_CLOSE":
            return "close"
        if event.event_type in ("STOP_TRIGGERED", "TAKE_PROFIT_TRIGGERED"):
            reason = event.evidence.get("reason")
            return "open" if reason == "gap" else "intrabar"
    return "close" if exit_reason == "end" else "open"


def build_ledger(
    *,
    experiment_id: str,
    strategy_id: str,
    collector: TelemetryCollector,
    frame: pd.DataFrame,
    regimes: pd.Series | None = None,
    signals: list[Any] | None = None,
    warmup_bars: int = 0,
) -> dict[str, Any]:
    """Convert engine observations into typed, provenance-labelled records."""

    raw_trades = collector.raw_trades
    timestamps = frame["timestamp"] if "timestamp" in frame.columns else pd.Series(list(frame.index))
    records: list[dict[str, Any]] = []

    for trade in raw_trades:
        entry = int(trade["entry_idx"])
        exit_index = int(trade["exit_idx"])
        entry_price = _finite(trade.get("entry_price"))
        quantity = _finite(trade.get("qty"))
        stop = _finite(trade.get("stop")) or _finite(trade.get("stop_loss"))
        take = _finite(trade.get("take")) or _finite(trade.get("take_profit"))
        side = str(trade.get("side") or "")
        entry_slip = _finite(trade.get("entry_slip"))
        exit_slip = _finite(trade.get("exit_slip"))
        fees = _finite(trade.get("fees"))
        exit_price = _finite(trade.get("exit_price"))
        reference_in: float | None = None
        reference_out: float | None = None
        for event in collector.events:
            if event.trade_id != str(trade.get("trade_id") or ""):
                continue
            if event.event_type == "ENTRY_EXECUTED" and reference_in is None:
                reference_in = _finite(event.evidence.get("reference_price"))
            if event.event_type == "POSITION_CLOSED" and reference_out is None:
                reference_out = _finite(event.evidence.get("reference_price"))

        raw_trade_id = str(trade.get("trade_id") or f"T{entry:06d}-{side}")
        trade_id = raw_trade_id if ":" in raw_trade_id else f"{experiment_id}:{raw_trade_id}"
        exit_reason = str(trade.get("reason")) if trade.get("reason") else None
        timing = _exit_timing(collector.events, raw_trade_id, exit_reason)

        # Only fully observed bars are used.  An exit at the open or inside a
        # bar excludes that bar because its extremes may occur after the close.
        # An end-of-data exit at the bar close may include the final bar.
        during: tuple[str, ...] = ()
        if regimes is not None and exit_index > entry:
            values = regimes.iloc[entry + 1 : exit_index].dropna().astype(str).tolist()
            during = tuple(dict.fromkeys(values))

        maer: float | None = None
        mfer: float | None = None
        end = exit_index + 1 if timing == "close" else exit_index
        if entry_price and entry_price > 0 and end > entry:
            segment = frame.iloc[entry:end]
            highs = pd.to_numeric(segment["high"], errors="coerce").dropna() if "high" in segment else pd.Series(dtype=float)
            lows = pd.to_numeric(segment["low"], errors="coerce").dropna() if "low" in segment else pd.Series(dtype=float)
            if len(highs) and len(lows):
                if side == "long":
                    maer = float((entry_price - lows.min()) / entry_price)
                    mfer = float((highs.max() - entry_price) / entry_price)
                elif side == "short":
                    maer = float((highs.max() - entry_price) / entry_price)
                    mfer = float((entry_price - lows.min()) / entry_price)

        initial_risk = None
        if entry_price and stop and quantity:
            initial_risk = float(quantity * abs(entry_price - stop))
        net_pnl = _finite(trade.get("pnl"))
        risk_to_result = (
            float(net_pnl / initial_risk) if net_pnl is not None and initial_risk and initial_risk > 0 else None
        )
        signal_regime = None
        if signals and entry > 0 and entry - 1 < len(signals):
            signal_regime = getattr(signals[entry - 1], "regime", None)

        record = TradeRecord(
            trade_id=trade_id,
            experiment_id=experiment_id,
            strategy_id=strategy_id,
            direction=side or None,
            entry_timestamp=_iso(timestamps.iloc[entry]) if 0 <= entry < len(timestamps) else None,
            exit_timestamp=_iso(timestamps.iloc[exit_index]) if 0 <= exit_index < len(timestamps) else None,
            entry_index=entry,
            exit_index=exit_index,
            entry_price=entry_price,
            exit_price=exit_price,
            entry_reference_price=reference_in,
            exit_reference_price=reference_out,
            entry_price_impact=(
                entry_price - reference_in if entry_price is not None and reference_in is not None else None
            ),
            exit_price_impact=(
                exit_price - reference_out if exit_price is not None and reference_out is not None else None
            ),
            quantity=quantity,
            notional=float(entry_price * quantity) if entry_price and quantity else None,
            initial_capital=_finite(trade.get("initial_capital")),
            gross_pnl=_finite(trade.get("gross_pnl")),
            net_pnl=net_pnl,
            fees=fees,
            entry_slippage=entry_slip,
            exit_slippage=exit_slip,
            stop_loss=stop,
            take_profit=take,
            exit_reason=exit_reason,
            holding_bars=exit_index - entry,
            entry_regime=_regime_at(regimes, entry - 1) if entry > 0 else None,
            exit_regime=(
                _regime_at(regimes, exit_index)
                if timing == "close"
                else _regime_at(regimes, exit_index - 1)
            ),
            regimes_during=during,
            signal_regime=str(signal_regime) if signal_regime is not None else None,
            maer=maer,
            mfer=mfer,
            initial_risk=initial_risk,
            risk_to_result=risk_to_result,
            field_provenance={
                "prices_fees_indices_reason": OBSERVED,
                "regime_attribution": OBSERVED if regimes is not None else NOT_AVAILABLE,
                "signal_regime": "OBSERVED_AT_SIGNAL" if signal_regime is not None else NOT_AVAILABLE,
                "entry_regime": "AVAILABLE_AT_EXECUTION" if regimes is not None else NOT_AVAILABLE,
                "exit_regime": (
                    "AVAILABLE_AT_CLOSE" if timing == "close" else "AVAILABLE_AT_EXECUTION"
                ) if regimes is not None else NOT_AVAILABLE,
                "regimes_during": "COMPLETED_BARS_ONLY" if regimes is not None else NOT_AVAILABLE,
                "mae_mfe": DERIVED if maer is not None else NOT_AVAILABLE,
                "initial_risk_and_ratio": DERIVED if initial_risk is not None else NOT_AVAILABLE,
                "trade_id_scope": "EXPERIMENT_QUALIFIED",
            },
            limitations=(
                (
                    "MAE/MFE usan solo velas [entry_idx, end), donde end excluye la vela de salida "
                    "en cierres en apertura o intrabar; en cierre al final de datos se incluye la "
                    "vela final porque sus extremos ya ocurrieron. Si no quedan velas válidas, "
                    "el valor es NOT_AVAILABLE, nunca cero. No se infiere orden intrabar."
                ),
                (
                    "entry_regime y exit_regime en ejecuciones en apertura/intrabar usan la última "
                    "barra completada; en cierre al final de datos exit_regime usa la barra de "
                    "salida disponible al cierre. signal_regime corresponde a la barra de señal."
                ),
                (
                    "regimes_during conserva el orden de primera aparición en barras completas "
                    "entre entrada y salida; no es la secuencia completa de regímenes por barra."
                ),
                (
                    "Los eventos STOP_TRIGGERED/TAKE_PROFIT_TRIGGERED de apertura se etiquetan GAP_EXIT; "
                    "el motor no emite un motivo 'gap' separado."
                ),
            ),
        )
        records.append(record.to_dict())

    ordered_events = [event.to_dict() for event in collector.events]
    ordered_events.sort(key=lambda item: (item["index"] if item["index"] is not None else -1, item["sequence"]))
    return {
        "telemetry_version": TELEMETRY_VERSION,
        "experiment_id": experiment_id,
        "strategy_id": strategy_id,
        "warmup_bars": warmup_bars,
        "n_bars": len(frame),
        "trades": records,
        "events": ordered_events,
        "counts": {
            "trades": len(records),
            "events": len(ordered_events),
            "by_event": {
                name: sum(1 for event in ordered_events if event["event_type"] == name)
                for name in EVENT_TYPES
            },
        },
    }


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def telemetry_root() -> Path:
    explicit = os.environ.get("TRADINGAI_TELEMETRY_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    store_root = Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
    return (store_root / "telemetry").resolve()


class TradeLedgerStore:
    """Immutable, content-addressed telemetry keyed by experiment_id."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else telemetry_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("telemetry root must be a directory")

    def _path(self, experiment_id: str) -> Path:
        if not isinstance(experiment_id, str) or not _ID_PATTERN.fullmatch(experiment_id):
            raise ValueError("invalid experiment id for telemetry")
        path = (self.root / f"{LEDGER_PREFIX}{experiment_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("telemetry path escapes the store root")
        return path

    def save(self, ledger: dict[str, Any]) -> Path:
        normalized = _jsonable(ledger)
        _reject_non_finite(normalized, "$")
        content = json.loads(
            json.dumps(
                normalized,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
                allow_nan=False,
            )
        )
        payload = {
            "schema_version": TELEMETRY_SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(ledger["experiment_id"]))
        if path.exists():
            raise DuplicateTelemetryError(f"telemetry already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_telemetry_", suffix=".json", delete=False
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

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptTelemetryError(f"unreadable telemetry record: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != TELEMETRY_SCHEMA_VERSION:
            raise CorruptTelemetryError("unsupported telemetry schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "trades" not in content or "events" not in content:
            raise CorruptTelemetryError("missing telemetry content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptTelemetryError("content hash mismatch")
        return payload

    def load(self, experiment_id: str) -> dict[str, Any]:
        path = self._path(experiment_id)
        if not path.exists():
            raise TelemetryError(f"telemetry not found: {experiment_id}")
        return self._load(path)

    def list_experiments(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[len(LEDGER_PREFIX) : -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{LEDGER_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )

    def find_by_strategy(self, strategy_id: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for experiment_id in self.list_experiments():
            payload = self.load(experiment_id)
            if payload["content"].get("strategy_id") == strategy_id:
                found.append(payload)
        return found


def telemetry_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "telemetry_version": TELEMETRY_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": TELEMETRY_SCHEMA_VERSION,
        "event_types": list(EVENT_TYPES),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
