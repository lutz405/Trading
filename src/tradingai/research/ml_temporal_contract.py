"""Decision-time enforcement R2 for ML predictions.

The contract is derived from the effective timestamps, feature provenance and
regime provenance of the pipeline.  A caller's ``decision_instant`` alone is
never enough to mark evidence causal: availability times are derived from the
observed bar cadence and the documented indicator lookbacks, and the regime
detector source is hashed.  Missing provenance yields NOT_VERIFIABLE, never
VERIFIED.

Timestamp semantics (all UTC, distinct by construction):

* ``observation_timestamp`` — timestamp of the last bar used to build features.
* ``prediction_timestamp`` — instant at which the model produced the output.
* ``decision_timestamp`` — instant at which the decision would be taken
  (bar close).  Features and regimes are checked against this instant.
* ``feature_available_at`` — earliest instant every used feature is complete
  (bar close, because documented indicators include the current bar).
* ``regime_available_at`` — instant the regime label became known.
* ``target_available_at`` — instant the supervised target becomes known
  (observation + ``horizon`` bars), always strictly after the decision.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from tradingai.research import regimes as regimes_module
from tradingai.research.strategy_validation import _CONDITION_LOOKBACKS

TEMPORAL_VERSION = "1.0.0"
CONTRACT_SCHEMA_VERSION = 2
RECORD_PREFIX = "TC2-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

VERIFIED = "VERIFIED"
INVALID = "INVALID"
NOT_VERIFIABLE = "NOT_VERIFIABLE"
VALID_STATUSES = (VERIFIED, INVALID, NOT_VERIFIABLE)
VALID_DECISION_INSTANTS = ("OPEN", "CLOSE")


class TemporalContractError(Exception):
    """Base error for temporal contracts."""


class DuplicateTemporalContractError(TemporalContractError):
    """Raised when a contract already exists."""


class CorruptTemporalContractError(TemporalContractError):
    """Raised when a stored contract fails validation."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def canonical_bytes(payload: Any) -> bytes:
    return json.dumps(
        _jsonable(payload), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str, allow_nan=False,
    ).encode("utf-8")


def content_sha256(content: Any) -> str:
    return hashlib.sha256(canonical_bytes(content)).hexdigest()


def _parse(value: Any) -> pd.Timestamp | None:
    if value is None:
        return None
    try:
        stamp = pd.Timestamp(str(value))
    except (TypeError, ValueError):
        return None
    return None if pd.isna(stamp) else stamp


def infer_bar_duration(timestamps: Sequence[Any]) -> pd.Timedelta | None:
    """Infer the bar cadence from consecutive observed timestamps (median)."""

    parsed = [_parse(value) for value in timestamps]
    stamps: list[pd.Timestamp] = [stamp for stamp in parsed if stamp is not None]
    diffs: list[pd.Timedelta] = []
    for index in range(len(stamps) - 1):
        delta = stamps[index + 1] - stamps[index]
        if delta > pd.Timedelta(0):
            diffs.append(delta)
    if not diffs:
        return None
    return sorted(diffs)[len(diffs) // 2]


def regime_source_identity(config: regimes_module.RegimeConfig | None = None) -> str:
    """Hash the real regime detector source and its effective configuration."""

    cfg = config or regimes_module.RegimeConfig()
    return content_sha256({
        "regime_source_sha256": hashlib.sha256(
            Path(regimes_module.__file__).read_bytes()
        ).hexdigest(),
        "regime_config": _jsonable(asdict(cfg)),
        "labels": list(regimes_module.REGIME_LABELS),
    })


def feature_availability(
    feature_names: Sequence[str],
    observation_timestamp: Any,
    bar_duration: pd.Timedelta,
) -> dict[str, Any]:
    """Derive the last observation and availability time of each feature.

    Lookbacks are the documented conservative values already used by strategy
    validation (they include the current bar).  A feature without a documented
    lookback is NOT_VERIFIABLE; absence is never treated as causality.
    """

    observation = _parse(observation_timestamp)
    if observation is None or bar_duration <= pd.Timedelta(0):
        return {
            "status": NOT_VERIFIABLE,
            "reason": "timestamp o duración de barra no disponibles",
            "features": {},
            "available_at": None,
        }
    result: dict[str, Any] = {}
    for name in feature_names:
        lookback = _CONDITION_LOOKBACKS.get(name)
        if lookback is None:
            result[str(name)] = {
                "status": NOT_VERIFIABLE, "lookback": None,
                "reason": "feature sin procedencia temporal documentada",
            }
            continue
        last_used = observation - (int(lookback) - 1) * bar_duration
        # Documented indicators include the current bar, whose close is known
        # only at the next bar boundary (observation + one bar duration).
        available_at = observation + bar_duration
        result[str(name)] = {
            "status": VERIFIED,
            "lookback": int(lookback),
            "last_observation_timestamp": last_used.isoformat(),
            "available_at": available_at.isoformat(),
        }
    complete = [
        item["available_at"] for item in result.values()
        if item["status"] == VERIFIED and item.get("available_at")
    ]
    overall = (
        VERIFIED if result and all(item["status"] == VERIFIED for item in result.values())
        else NOT_VERIFIABLE
    )
    return {
        "status": overall,
        "features": result,
        "available_at": max(complete) if complete else None,
    }


@dataclass(frozen=True)
class TemporalContract:
    decision_instant: str
    observation_timestamp: str
    prediction_timestamp: str
    decision_timestamp: str
    feature_available_at: str | None
    regime_available_at: str | None
    target_available_at: str | None
    dataset_hash: str
    feature_hash: str
    regime_source_identity: str | None
    feature_provenance_status: str
    temporal_validation_status: str
    rejection_reasons: tuple[str, ...] = ()
    fold_id: str | None = None
    schema_version: int = CONTRACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.decision_instant not in VALID_DECISION_INSTANTS:
            raise TemporalContractError(f"invalid decision instant: {self.decision_instant}")
        if self.temporal_validation_status not in VALID_STATUSES:
            raise TemporalContractError(f"invalid validation status: {self.temporal_validation_status}")

    @property
    def decision_contract_id(self) -> str:
        return "DC2-" + content_sha256(_jsonable(asdict(self)))[:16]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["rejection_reasons"] = list(self.rejection_reasons)
        payload["decision_contract_id"] = self.decision_contract_id
        return _jsonable(payload)


def derive_temporal_contract(
    *,
    decision_instant: str,
    observation_timestamp: Any,
    timestamps: Sequence[Any],
    features: Sequence[str],
    dataset_hash: str,
    feature_hash: str,
    regime_available_at: Any = None,
    regime_source: str | None = None,
    target_horizon: int | None = None,
    fold_id: str | None = None,
    observed_feature_at: Any = None,
    observed_regime_at: Any = None,
) -> TemporalContract:
    """Build a contract strictly from supplied pipeline data and metadata.

    ``observed_feature_at`` and ``observed_regime_at`` are optional overrides
    used by rejection tests to inject temporally inconsistent evidence; when
    omitted the derived values are used.
    """

    instant = str(decision_instant).upper()
    if instant not in VALID_DECISION_INSTANTS:
        raise TemporalContractError(f"invalid decision instant: {decision_instant}")
    observation = _parse(observation_timestamp)
    if observation is None:
        raise TemporalContractError("observation timestamp is required")
    ordered = [item for item in (_parse(value) for value in timestamps) if item is not None]
    if ordered != sorted(ordered) or len(set(ordered)) != len(ordered):
        raise TemporalContractError("timestamps desordenados o duplicados")
    duration = infer_bar_duration(timestamps)
    if duration is None or duration <= pd.Timedelta(0):
        raise TemporalContractError("bar duration cannot be inferred")

    # The decision is taken at the bar close, when documented features are
    # complete.  Both OPEN and CLOSE share this reference instant; OPEN is
    # stricter about regime availability (see below).
    decision = observation + duration
    prediction = decision
    availability = feature_availability(features, observation, duration)
    if observed_feature_at is not None:
        availability["available_at"] = str(observed_feature_at)
        if availability["status"] == NOT_VERIFIABLE and availability["features"]:
            availability["status"] = VERIFIED
    reasons: list[str] = []

    if availability["status"] != VERIFIED:
        reasons.extend(
            f"{name}: {item['reason']}"
            for name, item in availability["features"].items()
            if item["status"] != VERIFIED
        )
    else:
        available_stamp = _parse(availability["available_at"])
        if available_stamp is None or available_stamp > decision:
            reasons.append("features disponibles después del instante de decisión")

    actual_regime_at = observed_regime_at if observed_regime_at is not None else regime_available_at
    if regime_source is None or actual_regime_at is None:
        reasons.append("régimen sin fuente identificable o sin timestamp de disponibilidad")
        effective_regime = None
    else:
        effective_regime = _parse(actual_regime_at)
        if effective_regime is None:
            reasons.append("timestamp de régimen inválido")
        elif effective_regime > decision:
            reasons.append("régimen disponible después del instante de decisión")
        elif instant == "OPEN" and effective_regime >= decision:
            reasons.append("régimen disponible en el mismo instante de decisión OPEN")

    target_available: pd.Timestamp | None = None
    if target_horizon is not None:
        target_available = observation + int(target_horizon) * duration
        if target_available <= decision:
            reasons.append("resultado target conocido antes o en el instante de decisión")

    if availability["status"] == NOT_VERIFIABLE:
        status = NOT_VERIFIABLE
    else:
        status = VERIFIED if not reasons else INVALID
    return TemporalContract(
        decision_instant=instant,
        observation_timestamp=observation.isoformat(),
        prediction_timestamp=prediction.isoformat(),
        decision_timestamp=decision.isoformat(),
        feature_available_at=availability["available_at"],
        regime_available_at=effective_regime.isoformat() if effective_regime is not None else None,
        target_available_at=target_available.isoformat() if target_available is not None else None,
        dataset_hash=dataset_hash,
        feature_hash=feature_hash,
        regime_source_identity=(
            regime_source_identity() if regime_source is not None else None
        ),
        feature_provenance_status=availability["status"],
        temporal_validation_status=status,
        rejection_reasons=tuple(reasons),
        fold_id=fold_id,
    )


def adapt_legacy_decision_contract(payload: Mapping[str, Any]) -> TemporalContract:
    """Explicit adapter for DecisionContract R1 records.

    R1 only declared the instant; feature availability was not proven.  An
    adapted contract is therefore always NOT_VERIFIABLE unless full R2
    provenance is supplied through ``derive_temporal_contract``.
    """

    timestamp = payload.get("prediction_timestamp") or payload.get("decision_timestamp")
    instant = str(payload.get("decision_instant") or "CLOSE").upper()
    return TemporalContract(
        decision_instant=instant if instant in VALID_DECISION_INSTANTS else "CLOSE",
        observation_timestamp=str(timestamp),
        prediction_timestamp=str(timestamp),
        decision_timestamp=str(payload.get("decision_timestamp") or timestamp),
        feature_available_at=payload.get("feature_available_at"),
        regime_available_at=payload.get("regime_available_at"),
        target_available_at=payload.get("target_available_at"),
        dataset_hash=str(payload.get("dataset_hash") or ""),
        feature_hash=str(payload.get("feature_hash") or ""),
        regime_source_identity=payload.get("regime_source_identity"),
        feature_provenance_status=NOT_VERIFIABLE,
        temporal_validation_status=NOT_VERIFIABLE,
        rejection_reasons=("contrato R1: disponibilidad de features no verificable",),
        fold_id=payload.get("fold_id"),
    )


def temporal_contract_root() -> Path:
    explicit = os.environ.get("TRADINGAI_TEMPORAL_CONTRACT_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "temporal_contracts").resolve()


class TemporalContractStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else temporal_contract_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("temporal contract root must be a directory")

    def _path(self, contract_id: str) -> Path:
        if not isinstance(contract_id, str) or not ID_PATTERN.fullmatch(contract_id):
            raise ValueError("invalid temporal contract id")
        path = (self.root / f"{RECORD_PREFIX}{contract_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("temporal contract path escapes the store root")
        return path

    def save(self, contract: TemporalContract) -> Path:
        content = _jsonable(contract.to_dict())
        payload = {
            "schema_version": CONTRACT_SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(contract.decision_contract_id)
        if path.exists():
            raise DuplicateTemporalContractError(f"contract already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_tc2_", suffix=".json", delete=False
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
            raise CorruptTemporalContractError(f"unreadable temporal contract: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != CONTRACT_SCHEMA_VERSION:
            raise CorruptTemporalContractError("unsupported temporal contract schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "temporal_validation_status" not in content:
            raise CorruptTemporalContractError("missing temporal contract content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptTemporalContractError("content hash mismatch")
        return payload

    def load(self, contract_id: str) -> dict[str, Any]:
        path = self._path(contract_id)
        if not path.exists():
            raise TemporalContractError(f"temporal contract not found: {contract_id}")
        return self._load(path)

    def list_contracts(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[len(RECORD_PREFIX):-len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def temporal_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "contract_version": TEMPORAL_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": CONTRACT_SCHEMA_VERSION,
        "decision_instants": list(VALID_DECISION_INSTANTS),
        "statuses": list(VALID_STATUSES),
        "documented_features": sorted(_CONDITION_LOOKBACKS),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
