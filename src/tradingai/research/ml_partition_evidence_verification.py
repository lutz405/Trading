"""Reproducible verification of temporal partition evidence.

A component hash identifies code, not execution.  This module rebuilds the
partition with the real ``ml_training.temporal_partition`` implementation from
the original dataset, source positions, ordinals and configuration, then
compares every position and boundary against the supplied evidence.  VERIFIED
means reproducible consistency, not cryptographic certification against a
malicious caller.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd

from tradingai.research import ml_training as mlt
from tradingai.research.ml_feature_engineering import canonical_bytes, content_sha256

VERIFICATION_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "PV1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

VERIFIED = "VERIFIED"
INVALID = "INVALID"
NOT_VERIFIABLE = "NOT_VERIFIABLE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class PartitionVerificationError(Exception):
    """Base error for partition verification."""


class DuplicateVerificationError(PartitionVerificationError):
    """Raised when a verification record already exists."""


class CorruptVerificationError(PartitionVerificationError):
    """Raised when a stored verification record fails validation."""


def _status(status: str, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "reason": reason}


def _stamp(value: Any) -> pd.Timestamp | None:
    try:
        result = pd.Timestamp(str(value))
    except (TypeError, ValueError):
        return None
    return None if pd.isna(result) else result


def partition_component_identity() -> str:
    return hashlib.sha256(Path(mlt.__file__).read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Evidence representations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PartitionConfiguration:
    n_rows: int
    train_fraction: float
    validation_fraction: float
    horizon: int
    gap: int | None
    embargo: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_rows": int(self.n_rows),
            "train_fraction": float(self.train_fraction),
            "validation_fraction": float(self.validation_fraction),
            "horizon": int(self.horizon),
            "gap": self.gap,
            "embargo": self.embargo,
        }

    def to_training_config(self) -> mlt.TrainingConfig:
        return mlt.TrainingConfig(
            dataset="reconstruction",
            target=mlt.TargetSpec("direction", int(self.horizon), 0.5),
            feature_cols=("close",),
            train_fraction=float(self.train_fraction),
            validation_fraction=float(self.validation_fraction),
            gap=self.gap,
            embargo=self.embargo,
            walk_forward=False,
        )

    @property
    def config_hash(self) -> str:
        return content_sha256(self.to_dict())


@dataclass(frozen=True)
class SourcePositions:
    positions: tuple[int, ...]
    ordinals: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"positions": list(self.positions), "ordinals": list(self.ordinals)}


@dataclass(frozen=True)
class TemporalPartitionEvidence:
    evidence_id: str
    dataset_hash: str
    config_hash: str
    component_identity: str
    n_rows: int
    horizon: int
    gap: int
    embargo: int
    train_positions: tuple[int, ...]
    validation_positions: tuple[int, ...]
    test_positions: tuple[int, ...]
    train_start_position: int
    train_end_position: int
    validation_start_position: int
    validation_end_position: int
    test_start_position: int
    train_start_timestamp: str
    train_end_timestamp: str
    validation_start_timestamp: str
    validation_end_timestamp: str
    test_start_timestamp: str
    test_end_timestamp: str
    evidence_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "dataset_hash": self.dataset_hash,
            "config_hash": self.config_hash,
            "component_identity": self.component_identity,
            "n_rows": self.n_rows, "horizon": self.horizon,
            "gap": self.gap, "embargo": self.embargo,
            "train_positions": list(self.train_positions),
            "validation_positions": list(self.validation_positions),
            "test_positions": list(self.test_positions),
            "train_start_position": self.train_start_position,
            "train_end_position": self.train_end_position,
            "validation_start_position": self.validation_start_position,
            "validation_end_position": self.validation_end_position,
            "test_start_position": self.test_start_position,
            "train_start_timestamp": self.train_start_timestamp,
            "train_end_timestamp": self.train_end_timestamp,
            "validation_start_timestamp": self.validation_start_timestamp,
            "validation_end_timestamp": self.validation_end_timestamp,
            "test_start_timestamp": self.test_start_timestamp,
            "test_end_timestamp": self.test_end_timestamp,
            "evidence_sha256": self.evidence_sha256,
        }


def build_partition_evidence(
    *,
    df: pd.DataFrame,
    config: PartitionConfiguration,
    source: SourcePositions,
) -> TemporalPartitionEvidence:
    """Build full evidence from the real partition component."""

    if len(df) != config.n_rows or len(source.positions) != config.n_rows \
            or len(source.ordinals) != config.n_rows:
        raise PartitionVerificationError("dataset and source positions differ in length")
    partition = mlt.temporal_partition(
        np.asarray(source.positions, dtype=int),
        np.asarray(source.ordinals, dtype=int),
        int(config.n_rows), config.to_training_config(),
    )
    payload = {
        "dataset_hash": mlt.dataset_sha256(df),
        "config_hash": config.config_hash,
        "component_identity": partition_component_identity(),
        "n_rows": int(config.n_rows),
        "horizon": int(config.horizon),
        "gap": int(partition["gap"]),
        "embargo": int(partition["embargo"]),
        "train_positions": [int(value) for value in partition["train_indices"]],
        "validation_positions": [int(value) for value in partition["validation_indices"]],
        "test_positions": [int(value) for value in partition["test_indices"]],
        "train_start_position": int(min(partition["train_indices"])),
        "train_end_position": int(partition["train_end_position"]),
        "validation_start_position": int(partition["validation_start_position"]),
        "validation_end_position": int(partition["validation_end_position"]),
        "test_start_position": int(partition["test_start_position"]),
        "train_start_timestamp": str(df["timestamp"].iloc[min(partition["train_indices"])]),
        "train_end_timestamp": str(df["timestamp"].iloc[max(partition["train_indices"])]),
        "validation_start_timestamp": str(
            df["timestamp"].iloc[min(partition["validation_indices"])]
        ),
        "validation_end_timestamp": str(
            df["timestamp"].iloc[max(partition["validation_indices"])]
        ),
        "test_start_timestamp": str(df["timestamp"].iloc[min(partition["test_indices"])]),
        "test_end_timestamp": str(df["timestamp"].iloc[max(partition["test_indices"])]),
    }
    return TemporalPartitionEvidence(
        evidence_id="PT2-" + content_sha256(payload)[:16],
        evidence_sha256=content_sha256(payload),
        dataset_hash=str(payload["dataset_hash"]),
        config_hash=str(payload["config_hash"]),
        component_identity=str(payload["component_identity"]),
        n_rows=cast(int, payload["n_rows"]),
        horizon=cast(int, payload["horizon"]),
        gap=cast(int, payload["gap"]),
        embargo=cast(int, payload["embargo"]),
        train_positions=tuple(cast(list[int], payload["train_positions"])),
        validation_positions=tuple(cast(list[int], payload["validation_positions"])),
        test_positions=tuple(cast(list[int], payload["test_positions"])),
        train_start_position=cast(int, payload["train_start_position"]),
        train_end_position=cast(int, payload["train_end_position"]),
        validation_start_position=cast(int, payload["validation_start_position"]),
        validation_end_position=cast(int, payload["validation_end_position"]),
        test_start_position=cast(int, payload["test_start_position"]),
        train_start_timestamp=str(payload["train_start_timestamp"]),
        train_end_timestamp=str(payload["train_end_timestamp"]),
        validation_start_timestamp=str(payload["validation_start_timestamp"]),
        validation_end_timestamp=str(payload["validation_end_timestamp"]),
        test_start_timestamp=str(payload["test_start_timestamp"]),
        test_end_timestamp=str(payload["test_end_timestamp"]),
    )


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def verify_partition_evidence(
    evidence: TemporalPartitionEvidence | Mapping[str, Any] | None,
    *,
    df: pd.DataFrame | None,
    config: PartitionConfiguration | None,
    source: SourcePositions | None,
) -> dict[str, Any]:
    """Reconstruct the partition and compare every registered element."""

    if evidence is None or df is None or config is None or source is None:
        return _status(NOT_VERIFIABLE, "faltan datos, configuración o evidencia para reconstruir")
    values = evidence.to_dict() if isinstance(evidence, TemporalPartitionEvidence) else dict(evidence)
    required = (
        "train_positions", "validation_positions", "test_positions",
        "dataset_hash", "component_identity",
    )
    missing = [key for key in required if key not in values or values[key] is None]
    if missing:
        return _status(INSUFFICIENT_EVIDENCE, f"evidencia incompleta: {missing}")

    checks: dict[str, dict[str, Any]] = {}
    checks["dataset_identity"] = (
        {"status": VERIFIED} if values["dataset_hash"] == mlt.dataset_sha256(df)
        else _status(INVALID, "dataset_hash no coincide con el dataset real")
    )
    positions = list(source.positions)
    ordinals = list(source.ordinals)
    valid_source = (
        len(positions) == config.n_rows == len(df)
        and len(ordinals) == config.n_rows
        and len(set(positions)) == len(positions)
        and len(set(ordinals)) == len(ordinals)
        and all(0 <= int(value) < config.n_rows for value in positions + ordinals)
    )
    checks["source_positions"] = (
        {"status": VERIFIED} if valid_source
        else _status(INVALID, "source_positions u ordinals inconsistentes")
    )
    if not valid_source:
        return _assemble(checks, NOT_VERIFIABLE, "source positions no verificables")

    try:
        rebuilt = mlt.temporal_partition(
            np.asarray(positions, dtype=int), np.asarray(ordinals, dtype=int),
            int(config.n_rows), config.to_training_config(),
        )
    except Exception as exc:  # noqa: BLE001 - reconstruction failures are evidence
        return _assemble(
            checks, INSUFFICIENT_EVIDENCE, f"reconstrucción no disponible: {exc}"
        )

    comparisons = {
        "train_positions": (
            [int(value) for value in rebuilt["train_indices"]],
            [int(value) for value in values["train_positions"]],
        ),
        "validation_positions": (
            [int(value) for value in rebuilt["validation_indices"]],
            [int(value) for value in values["validation_positions"]],
        ),
        "test_positions": (
            [int(value) for value in rebuilt["test_indices"]],
            [int(value) for value in values["test_positions"]],
        ),
    }
    for name, (actual, declared) in comparisons.items():
        checks[name] = (
            {"status": VERIFIED, "n": len(actual)} if actual == declared
            else _status(INVALID, f"{name} no coincide con la reconstrucción")
        )

    boundary_keys = (
        "train_end_position", "validation_start_position",
        "validation_end_position", "test_start_position",
        "gap", "embargo",
    )
    boundary_mismatches = [
        key for key in boundary_keys
        if int(rebuilt[key]) != int(values.get(key, -1))
    ]
    checks["temporal_boundaries"] = (
        {"status": VERIFIED} if not boundary_mismatches
        else _status(INVALID, f"límites inconsistentes: {boundary_mismatches}")
    )

    timestamp_keys = (
        "train_start_timestamp", "train_end_timestamp",
        "validation_start_timestamp", "validation_end_timestamp",
        "test_start_timestamp", "test_end_timestamp",
    )
    bad_stamps = []
    for key in timestamp_keys:
        declared_stamp = _stamp(values.get(key))
        if declared_stamp is None:
            bad_stamps.append(key)
            continue
        index_lookup = {
            "train_start_timestamp": min(int(value) for value in rebuilt["train_indices"]),
            "train_end_timestamp": max(int(value) for value in rebuilt["train_indices"]),
            "validation_start_timestamp": min(
                int(value) for value in rebuilt["validation_indices"]
            ),
            "validation_end_timestamp": max(
                int(value) for value in rebuilt["validation_indices"]
            ),
            "test_start_timestamp": min(int(value) for value in rebuilt["test_indices"]),
            "test_end_timestamp": max(int(value) for value in rebuilt["test_indices"]),
        }
        index = index_lookup[key]
        actual_stamp = _stamp(df["timestamp"].iloc[index])
        if actual_stamp is None or actual_stamp != declared_stamp:
            bad_stamps.append(key)
    checks["timestamps"] = (
        {"status": VERIFIED} if not bad_stamps
        else _status(INVALID, f"timestamps inconsistentes: {bad_stamps}")
    )
    checks["component_identity"] = (
        {"status": VERIFIED} if values["component_identity"] == partition_component_identity()
        else _status(INVALID, "component_identity no corresponde al componente real")
    )
    if values.get("config_hash") not in (None, config.config_hash):
        checks["configuration"] = _status(INVALID, "config_hash declarado distinto")
    else:
        checks["configuration"] = {"status": VERIFIED}

    statuses = {item["status"] for item in checks.values()}
    if INVALID in statuses:
        overall = INVALID
    elif INSUFFICIENT_EVIDENCE in statuses:
        overall = INSUFFICIENT_EVIDENCE
    elif NOT_VERIFIABLE in statuses:
        overall = NOT_VERIFIABLE
    else:
        overall = VERIFIED
    return {
        **_assemble(checks, overall, None),
        "reconstructed": {
            "train_positions": [int(value) for value in rebuilt["train_indices"]],
            "validation_positions": [int(value) for value in rebuilt["validation_indices"]],
            "test_positions": [int(value) for value in rebuilt["test_indices"]],
            "boundaries": {key: int(rebuilt[key]) for key in boundary_keys},
        },
        "config_hash": config.config_hash,
        "dataset_hash": mlt.dataset_sha256(df),
        "note": (
            "Garantía: verificación reproducible de procedencia y consistencia. "
            "No es una certificación criptográfica frente a un llamador malicioso."
        ),
    }


def _assemble(
    checks: Mapping[str, Mapping[str, Any]], overall: str, reason: str | None
) -> dict[str, Any]:
    return {
        "status": overall,
        "reason": reason,
        "checks": dict(checks),
        "reasons": [
            f"{name}: {item.get('reason') or item['status']}"
            for name, item in checks.items() if item["status"] != VERIFIED
        ],
        "identity": partition_verification_identity(),
    }


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def verification_root() -> Path:
    explicit = os.environ.get("TRADINGAI_PARTITION_VERIFICATION_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "partition_verification").resolve()


class PartitionVerificationStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else verification_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("verification root must be a directory")

    def _path(self, record_id: str) -> Path:
        if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
            raise ValueError("invalid verification id")
        path = (self.root / f"{record_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("verification path escapes the store root")
        return path

    @staticmethod
    def _record_id(payload: Mapping[str, Any]) -> str:
        return f"{RECORD_PREFIX}{content_sha256(payload)[:16]}"

    def save(self, payload: Mapping[str, Any]) -> Path:
        content = dict(payload)
        content["verification_id"] = self._record_id(content)
        record = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["verification_id"]))
        if path.exists():
            raise DuplicateVerificationError(f"verification already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_pv1_", suffix=".json", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(canonical_bytes(record))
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
            raise CorruptVerificationError(f"unreadable verification: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptVerificationError("unsupported verification schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "verification_id" not in content:
            raise CorruptVerificationError("missing verification content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptVerificationError("content hash mismatch")
        return payload

    def load(self, record_id: str) -> dict[str, Any]:
        path = self._path(record_id)
        if not path.exists():
            raise PartitionVerificationError(f"verification not found: {record_id}")
        return self._load(path)

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def partition_verification_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "verification_version": VERIFICATION_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "statuses": [VERIFIED, INVALID, NOT_VERIFIABLE, INSUFFICIENT_EVIDENCE],
        "component_identity": partition_component_identity(),
        "method": "independent_reconstruction_with_ml_training.temporal_partition",
        "guarantee": (
            "Verificación reproducible de procedencia y consistencia; "
            "no certificación criptográfica contra un llamador malicioso."
        ),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
