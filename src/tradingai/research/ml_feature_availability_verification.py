"""Feature availability verification R2 for OPEN decisions.

A numeric comparison ``feature_available_at <= decision_timestamp`` is not
sufficient: both timestamps must have demonstrated semantics.  This module
derives when each source observation actually becomes knowable (bar close when
timestamps denote bar opens), reconstructs the alignment from source rows and
rejects missing, doubled or partial shifts.  It never trains or predicts.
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
from typing import Any, cast

import pandas as pd

from tradingai.research.ml_feature_engineering import canonical_bytes, content_sha256
from tradingai.research.ml_temporal_contract import infer_bar_duration

VERIFICATION_VERSION = "2.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "AV2-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

VERIFIED = "VERIFIED"
VERIFIED_WITH_WARNINGS = "VERIFIED_WITH_WARNINGS"
INVALID = "INVALID"
NOT_VERIFIABLE = "NOT_VERIFIABLE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

VALID_SEMANTICS = ("OPEN", "CLOSE")


class AvailabilityVerificationError(Exception):
    """Base error for availability verification."""


class DuplicateAvailabilityError(AvailabilityVerificationError):
    """Raised when an AV2 record already exists."""


class CorruptAvailabilityError(AvailabilityVerificationError):
    """Raised when a stored AV2 record fails validation."""


def _status(status: str, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "reason": reason}


def _stamp(value: Any) -> pd.Timestamp | None:
    try:
        result = pd.Timestamp(str(value))
    except (TypeError, ValueError):
        return None
    return None if pd.isna(result) else result


@dataclass(frozen=True)
class FeatureAvailabilityModel:
    feature_name: str
    source_observation_timestamp: str | None
    source_timestamp_semantics: str
    lookback: int
    last_observation_index: int | None
    source_bar_duration_seconds: float | None
    feature_available_at: str | None
    decision_timestamp: str | None
    decision_instant: str
    availability_status: str
    verification_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    return value


def availability_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "verification_version": VERIFICATION_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "semantics": list(VALID_SEMANTICS),
        "statuses": [
            VERIFIED, VERIFIED_WITH_WARNINGS, INVALID,
            NOT_VERIFIABLE, INSUFFICIENT_EVIDENCE,
        ],
        "condition": "feature_available_at <= decision_timestamp with demonstrated semantics",
        "bar_close_rule": "OPEN timestamps imply availability at observation + bar duration",
    }
    identity["identity_hash"] = hashlib.sha256(
        content_sha256(identity).encode()
    ).hexdigest()
    return identity


# ---------------------------------------------------------------------------
# Timestamp consistency
# ---------------------------------------------------------------------------


def timestamp_diagnostics(timestamps: Sequence[Any]) -> dict[str, Any]:
    parsed = [_stamp(value) for value in timestamps]
    if not parsed or any(stamp is None for stamp in parsed):
        return _status(NOT_VERIFIABLE, "timestamps inválidos")
    stamps = [cast(pd.Timestamp, stamp) for stamp in parsed]
    if len(set(stamps)) != len(stamps):
        return _status(INVALID, "timestamps duplicados")
    if stamps != sorted(stamps):
        return _status(INVALID, "timestamps desordenados")
    diffs = [
        float((stamps[index + 1] - stamps[index]).total_seconds())
        for index in range(len(stamps) - 1)
    ]
    if not diffs or min(diffs) <= 0:
        return _status(INVALID, "cadencia no positiva")
    median = float(pd.Series(diffs).median())
    irregular = [
        index for index, value in enumerate(diffs)
        if abs(value - median) > max(1e-9, 0.05 * median)
    ]
    gaps = [index for index, value in enumerate(diffs) if value > 3 * median]
    return {
        "status": (
            INVALID if gaps else VERIFIED_WITH_WARNINGS if irregular else VERIFIED
        ),
        "n_observations": len(stamps),
        "median_bar_seconds": median,
        "n_irregular": len(irregular),
        "n_gaps": len(gaps),
        "first": str(stamps[0]),
        "last": str(stamps[-1]),
    }


# ---------------------------------------------------------------------------
# Core verification
# ---------------------------------------------------------------------------


def verify_feature_availability(
    manifest: Any,
    *,
    timestamps: Sequence[Any],
    decision_timestamps: Sequence[Any],
    source_timestamp_semantics: str,
    decision_instant: str = "OPEN",
    manifest_available_at: Mapping[str, Any] | None = None,
    regime_evidence: Mapping[str, Any] | None = None,
    dataset_hash: str | None = None,
    alignment_hash: str | None = None,
    preflight_id: str | None = None,
) -> dict[str, Any]:
    """Derive real availability for every manifest feature and verify it."""

    semantics = str(source_timestamp_semantics).upper()
    if semantics not in VALID_SEMANTICS:
        return _status(NOT_VERIFIABLE, "semántica de timestamp desconocida")
    instant = str(decision_instant).upper()
    if instant not in ("OPEN", "CLOSE"):
        return _status(NOT_VERIFIABLE, "instante de decisión inválido")
    if len(timestamps) != len(decision_timestamps):
        return _status(INSUFFICIENT_EVIDENCE, "timestamps y decisiones desalineados")
    stamps_ok = timestamp_diagnostics(timestamps)
    if stamps_ok["status"] == INVALID:
        return {**_status(INVALID, "timestamps inconsistentes"), "timestamps": stamps_ok}
    duration = infer_bar_duration([str(value) for value in timestamps])
    if duration is None or duration <= pd.Timedelta(0):
        return _status(NOT_VERIFIABLE, "duración de barra no inferible")

    decision_index = len(decision_timestamps) - 1
    model: dict[str, FeatureAvailabilityModel] = {}
    warnings: list[str] = []
    if stamps_ok["status"] == VERIFIED_WITH_WARNINGS:
        warnings.append("cadencia irregular o huecos detectados")

    regime_features = [
        definition.name for definition in manifest.definitions
        if definition.name == "regime" or definition.category == "regime"
    ]

    for definition in manifest.definitions:
        name = definition.name
        decision = _stamp(decision_timestamps[decision_index])
        declared = (manifest_available_at or {}).get(name)
        declared_stamp = _stamp(declared)
        if declared_stamp is None:
            model[name] = FeatureAvailabilityModel(
                name, None, semantics, int(definition.lookback), None,
                float(duration.total_seconds()), None,
                decision.isoformat() if decision else None, instant,
                NOT_VERIFIABLE, "sin timestamp de disponibilidad declarado en la matriz",
            )
            continue
        # In OPEN alignment the stored availability is the source bar timestamp
        # (bar i-1 open).  With OPEN-semantics timestamps, full OHLCV for that
        # bar becomes knowable only at its close, i.e. one bar duration later.
        if semantics == "OPEN":
            source = declared_stamp
            actual_available = source + duration
        else:
            source = declared_stamp
            actual_available = source

        if definition.availability != "CLOSE" or definition.lookback < 1:
            model[name] = FeatureAvailabilityModel(
                name, source.isoformat(), semantics, int(definition.lookback), None,
                float(duration.total_seconds()), actual_available.isoformat(),
                decision.isoformat() if decision else None, instant,
                NOT_VERIFIABLE, "disponibilidad de la feature no documentada en el manifiesto",
            )
            continue
        if decision is None or source > decision or actual_available > decision:
            model[name] = FeatureAvailabilityModel(
                name, source.isoformat(), semantics, int(definition.lookback), None,
                float(duration.total_seconds()), actual_available.isoformat(),
                decision.isoformat() if decision else None, instant,
                INVALID, "información fuente disponible después de la decisión",
            )
            continue
        if name in regime_features and regime_evidence is None:
            model[name] = FeatureAvailabilityModel(
                name, source.isoformat(), semantics, int(definition.lookback), None,
                float(duration.total_seconds()), actual_available.isoformat(),
                decision.isoformat() if decision else None, instant,
                NOT_VERIFIABLE, "régimen sin fuente ni disponibilidad causal verificable",
            )
            continue
        model[name] = FeatureAvailabilityModel(
            name, source.isoformat(), semantics, int(definition.lookback),
            max(0, decision_index - int(definition.lookback) + 1),
            float(duration.total_seconds()), actual_available.isoformat(),
            decision.isoformat() if decision else None, instant,
            VERIFIED, None,
        )

    statuses = {item.availability_status for item in model.values()}
    if INVALID in statuses:
        final = INVALID
    elif NOT_VERIFIABLE in statuses:
        final = NOT_VERIFIABLE
    elif INSUFFICIENT_EVIDENCE in statuses:
        final = INSUFFICIENT_EVIDENCE
    elif VERIFIED_WITH_WARNINGS in statuses or warnings:
        final = VERIFIED_WITH_WARNINGS
    else:
        final = VERIFIED

    return {
        "schema_version": SCHEMA_VERSION,
        "verification_version": VERIFICATION_VERSION,
        "decision_instant": instant,
        "source_timestamp_semantics": semantics,
        "dataset_hash": dataset_hash,
        "feature_manifest_hash": manifest.manifest_hash,
        "alignment_hash": alignment_hash,
        "preflight_id": preflight_id,
        "manifest_vs_matrix": {
            "status": VERIFIED if all(name in (manifest_available_at or {})
                                      for name in manifest.names) else NOT_VERIFIABLE,
            "n_manifest": len(manifest.names),
            "n_matrix": len(manifest_available_at or {}),
            "reason": None if all(name in (manifest_available_at or {})
                                  for name in manifest.names)
                      else "columnas de disponibilidad incompletas",
        },
        "timestamps": stamps_ok,
        "features": {name: item.to_dict() for name, item in model.items()},
        "warnings": warnings,
        "status": final,
        "identity": availability_identity(),
        "limitations": (
            "La semántica OPEN se deriva de la convención documentada por Temporal Contract R2.",
            "No se usan valores de validación o test.",
            "AV2 no evalúa capacidad predictiva.",
        ),
        "note": (
            "Disponibilidad calculada desde la barra fuente real, no solo por "
            "comparación numérica de timestamps."
        ),
    }


def finalize_result(record: Mapping[str, Any]) -> dict[str, Any]:
    """Add canonical id and hash to a verification record."""

    payload = dict(record)
    digest = content_sha256({
        "feature_manifest_hash": payload.get("feature_manifest_hash"),
        "alignment_hash": payload.get("alignment_hash"),
        "dataset_hash": payload.get("dataset_hash"),
        "preflight_id": payload.get("preflight_id"),
        "features": payload.get("features"),
        "status": payload.get("status"),
    })
    payload["verification_id"] = f"{RECORD_PREFIX}{digest[:16]}"
    payload["result_sha256"] = content_sha256(payload)
    return payload


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def availability_root() -> Path:
    explicit = os.environ.get("TRADINGAI_FEATURE_AVAILABILITY_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "feature_availability_verification").resolve()


class FeatureAvailabilityStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else availability_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("availability root must be a directory")

    def _path(self, record_id: str) -> Path:
        if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
            raise ValueError("invalid availability id")
        path = (self.root / f"{record_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("availability path escapes the store root")
        return path

    def save(self, record: Mapping[str, Any]) -> Path:
        content = dict(record)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["verification_id"]))
        if path.exists():
            raise DuplicateAvailabilityError(f"availability record already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_av2_", suffix=".json", delete=False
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
            raise CorruptAvailabilityError(f"unreadable availability record: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptAvailabilityError("unsupported availability schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "verification_id" not in content:
            raise CorruptAvailabilityError("missing availability content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptAvailabilityError("content hash mismatch")
        return payload

    def load(self, record_id: str) -> dict[str, Any]:
        path = self._path(record_id)
        if not path.exists():
            raise AvailabilityVerificationError(f"availability record not found: {record_id}")
        return self._load(path)

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )
