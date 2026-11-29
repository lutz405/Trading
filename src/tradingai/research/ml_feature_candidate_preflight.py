"""Executable preflight for FC1-based trainings.

Runs the real ML Training data-preparation path (feature construction, labels,
chronological partition, temporal contract) and stops *before* any fit,
predict, predict_proba, calibration, walk-forward training, ledger or R3
capture.  It produces PF1 evidence for a future training decision.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.research import ml_feature_availability_verification as availability
from tradingai.research import ml_feature_candidate_training as fct
from tradingai.research import ml_open_alignment as open_alignment
from tradingai.research import ml_training as mlt
from tradingai.research.ml_feature_engineering import canonical_bytes, content_sha256
from tradingai.research.ml_temporal_contract import (
    NOT_VERIFIABLE as TEMPORAL_NOT_VERIFIABLE,
)
from tradingai.research.ml_temporal_contract import (
    VERIFIED as TEMPORAL_VERIFIED,
)
from tradingai.research.ml_temporal_contract import (
    derive_temporal_contract,
    infer_bar_duration,
)

PREFLIGHT_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "PF1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

VALIDATED = "VALIDATED"
READY_FOR_TRAINING = "READY_FOR_TRAINING"
READY_WITH_WARNINGS = "READY_WITH_WARNINGS"
INVALID = "INVALID"
NOT_VERIFIABLE = "NOT_VERIFIABLE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

DEFAULT_PREFLIGHT_CRITERIA: dict[str, Any] = {
    "min_training_rows": 30,
    "min_partition_rows": 10,
    "min_joint_coverage": 0.80,
    "max_warmup_drop": 0.60,
}


class PreflightError(Exception):
    """Base error for candidate training preflight."""


class DuplicatePreflightError(PreflightError):
    """Raised when a PF1 record already exists."""


class CorruptPreflightError(PreflightError):
    """Raised when a stored PF1 record fails validation."""


def _status(status: str, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "reason": reason}


# ---------------------------------------------------------------------------
# Matrix and partition diagnostics
# ---------------------------------------------------------------------------


def matrix_diagnostics(
    X: pd.DataFrame,
    y: pd.Series,
    *,
    raw_frame: pd.DataFrame,
    features: Sequence[str],
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    params = {**DEFAULT_PREFLIGHT_CRITERIA, **(criteria or {})}
    ordered = [name for name in features if name in X.columns]
    numeric = X[ordered].apply(pd.to_numeric, errors="coerce")
    finite = np.isfinite(
        numeric.to_numpy(dtype=float, na_value=np.nan)
    ).all(axis=1)
    n_total = len(raw_frame)
    n_after_warmup = len(X)
    n_usable = int(finite.sum()) if len(X) else 0
    coverage = float(n_usable / n_after_warmup) if n_after_warmup else 0.0
    drop_ratio = float(1 - n_after_warmup / n_total) if n_total else 1.0
    per_feature = {
        name: {
            "n_valid": int(np.isfinite(
                pd.to_numeric(raw_frame[name], errors="coerce").to_numpy(
                    dtype=float, na_value=np.nan
                )
            ).sum()) if name in raw_frame.columns else 0,
            "n_nan": int(pd.isna(raw_frame[name]).sum()) if name in raw_frame.columns else 0,
        }
        for name in ordered
    }
    warnings: list[str] = []
    if n_after_warmup < int(params["min_training_rows"]):
        warnings.append("filas insuficientes después del warmup")
    if coverage < float(params["min_joint_coverage"]):
        warnings.append("cobertura conjunta baja")
    if drop_ratio > float(params["max_warmup_drop"]):
        warnings.append("warmup elimina una fracción elevada de observaciones")
    present_order = [column for column in X.columns if column in ordered]
    if present_order != ordered:
        warnings.append("orden de columnas distinto al del candidato")
    return {
        "status": VALIDATED if not warnings else READY_WITH_WARNINGS,
        "n_original_rows": n_total,
        "n_after_warmup": n_after_warmup,
        "n_usable_joint": n_usable,
        "joint_coverage": coverage,
        "warmup_drop_ratio": drop_ratio,
        "features": ordered,
        "feature_order_exact": list(X.columns) == list(ordered),
        "n_nan": int(np.isnan(
            numeric.to_numpy(dtype=float, na_value=np.nan)
        ).sum()),
        "n_inf": int(np.isinf(
            numeric.to_numpy(dtype=float, na_value=np.nan)
        ).sum()),
        "per_feature": per_feature,
        "X_shape": list(X.shape),
        "y_shape": list(getattr(y, "shape", (len(y),))),
        "warnings": warnings,
        "note": "No se rellenan NaN ni se calculan métricas predictivas.",
    }


def partition_diagnostics(
    partition: Mapping[str, Any],
    *,
    timestamps: Sequence[str],
    config: Any,
    criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    params = {**DEFAULT_PREFLIGHT_CRITERIA, **(criteria or {})}
    train = list(partition.get("train_indices") or [])
    validation = list(partition.get("validation_indices") or [])
    test = list(partition.get("test_indices") or [])
    horizon = int(config.horizon)
    gap = int(partition["gap"])
    embargo = int(partition["embargo"])
    checks: dict[str, Any] = {}
    checks["chronological"] = {
        "status": (
            TEMPORAL_VERIFIED
            if (not train or not validation or max(train) < min(validation))
            and (not validation or not test or max(validation) < min(test))
            else INVALID
        )
    }
    checks["gap_embargo"] = {
        "status": TEMPORAL_VERIFIED if gap >= horizon and embargo >= 0 else INVALID,
        "gap": gap, "embargo": embargo, "horizon": horizon,
    }
    expected_val_start = int(partition["train_end_position"]) + gap + embargo
    checks["purge"] = {
        "status": (
            TEMPORAL_VERIFIED
            if int(partition["validation_start_position"]) == expected_val_start
            and bool(partition.get("label_purge_satisfied"))
            else INVALID
        ),
        "expected_validation_start": expected_val_start,
        "declared_validation_start": int(partition["validation_start_position"]),
    }
    checks["label_boundaries"] = {
        "status": (
            TEMPORAL_VERIFIED
            if (not train or max(train) + horizon < int(partition["validation_start_position"]))
            and (not validation or max(validation) + horizon < int(partition["test_start_position"]))
            else INVALID
        )
    }
    counts = {
        "train": len(train), "validation": len(validation), "test": len(test),
    }
    low = [name for name, value in counts.items()
           if value < int(params["min_partition_rows"])]
    bounds: dict[str, Any] = {}
    for name, indices in (("train", train), ("validation", validation), ("test", test)):
        if indices:
            bounds[name] = {
                "start": str(timestamps[min(indices)]) if min(indices) < len(timestamps) else None,
                "end": str(timestamps[max(indices)]) if max(indices) < len(timestamps) else None,
            }
        else:
            bounds[name] = {"start": None, "end": None}
    return {
        "status": INVALID if any(item["status"] == INVALID for item in checks.values())
                   else READY_WITH_WARNINGS if low else VALIDATED,
        "checks": checks,
        "counts": counts,
        "bounds": bounds,
        "warnings": [f"{name} con pocas filas" for name in low],
        "note": "No se usa validation ni test para construir o seleccionar features.",
    }


def temporal_contract_check(
    *,
    rows: Sequence[Mapping[str, Any]],
    features: Sequence[str],
    dataset_hash: str,
    feature_hash: str,
    horizon: int,
    decision_instant: str,
    uses_regime: bool = False,
) -> dict[str, Any]:
    """Derive an R2 contract from real timestamps and compare with declarations."""


    instant = str(decision_instant).upper()
    if instant not in ("OPEN", "CLOSE"):
        return _status(NOT_VERIFIABLE, "instante de decisión inválido")
    if not rows:
        return _status(INSUFFICIENT_EVIDENCE, "sin observaciones para derivar contrato")
    stamps = [str(row.get("timestamp")) for row in rows if row.get("timestamp")]
    if len(stamps) < 3:
        return _status(INSUFFICIENT_EVIDENCE, "timestamps insuficientes")
    duration = infer_bar_duration(stamps)
    if duration is None or duration <= pd.Timedelta(0):
        return _status(NOT_VERIFIABLE, "cadencia temporal no inferible")
    contract = derive_temporal_contract(
        decision_instant=instant,
        observation_timestamp=stamps[0],
        timestamps=stamps,
        features=list(features),
        dataset_hash=dataset_hash,
        feature_hash=feature_hash,
        target_horizon=horizon,
    )
    status = contract.temporal_validation_status
    reasons = list(contract.rejection_reasons)
    if not uses_regime:
        reasons = [reason for reason in reasons if "régimen" not in reason]
        if status == INVALID and not reasons:
            status = TEMPORAL_VERIFIED
    warnings: list[str] = []
    if status == TEMPORAL_NOT_VERIFIABLE:
        warnings.append("procedencia temporal de features no verificable")
    if status == INVALID:
        warnings.extend(reasons)
    if instant == "OPEN":
        return {
            "status": NOT_VERIFIABLE,
            "reason": "OPEN requiere features desplazadas explícitamente; no disponible en preflight",
            "contract": contract.to_dict(),
        }
    return {
        "status": (
            VALIDATED if status == TEMPORAL_VERIFIED
            else NOT_VERIFIABLE if status == TEMPORAL_NOT_VERIFIABLE else INVALID
        ),
        "contract": contract.to_dict(),
        "warnings": warnings,
        "bar_duration_seconds": float(duration.total_seconds()),
        "note": "Contrato R2 derivado de timestamps reales, no declarado por el llamador.",
    }


# ---------------------------------------------------------------------------
# Train-only selection evidence (F-02)
# ---------------------------------------------------------------------------


def train_selection_evidence(
    X: pd.DataFrame,
    *,
    train_indices: Sequence[int],
    features: Sequence[str],
    dataset_hash: str,
    manifest_hash: str,
    candidate_id: str,
) -> dict[str, Any]:
    """Compute eligibility diagnostics using training rows exclusively."""

    columns = [name for name in features if name in X.columns]
    train = X.iloc[list(train_indices)]
    numeric = train[columns].apply(pd.to_numeric, errors="coerce")
    finite = np.isfinite(numeric.to_numpy(dtype=float, na_value=np.nan)).all(axis=1)
    n_total = len(train)
    n_usable = int(finite.sum())
    coverage = float(n_usable / n_total) if n_total else 0.0
    per_feature = {
        name: {
            "n_valid": int(np.isfinite(
                pd.to_numeric(train[name], errors="coerce").to_numpy(
                    dtype=float, na_value=np.nan
                )
            ).sum()),
            "n_nan": int(pd.isna(train[name]).sum()),
        }
        for name in columns
    }
    status = VALIDATED
    if n_usable < 30 or coverage < 0.80:
        status = READY_WITH_WARNINGS if n_usable >= 10 else INSUFFICIENT_EVIDENCE
    payload = {
        "n_train_rows": n_total,
        "n_usable_train_rows": n_usable,
        "joint_coverage": coverage,
        "n_nan": int(np.isnan(
            numeric.to_numpy(dtype=float, na_value=np.nan)
        ).sum()),
        "n_inf": int(np.isinf(
            numeric.to_numpy(dtype=float, na_value=np.nan)
        ).sum()),
        "per_feature": per_feature,
        "status": status,
        "test_consulted": False,
        "validation_consulted": False,
    }
    payload["selection_sha256"] = content_sha256({
        "dataset_hash": dataset_hash, "manifest_hash": manifest_hash,
        "candidate_id": candidate_id, "features": list(features),
        "train_indices": [int(value) for value in train_indices],
        **{key: value for key, value in payload.items() if key != "selection_sha256"},
    })
    return payload


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def run_preflight(
    validation_id: str,
    df: pd.DataFrame,
    config: Any,
    *,
    fc1_store: Any,
    fs1_store: Any,
    fb1_store: Any,
    pv1_store: Any,
    manifest: Any,
    decision_instant: str = "CLOSE",
    criteria: Mapping[str, Any] | None = None,
    feature_diagnostics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve, prepare and validate; never fit, predict or calibrate."""

    params = {**DEFAULT_PREFLIGHT_CRITERIA, **(criteria or {})}
    provenance = fct.resolve_validated_candidate(
        validation_id, fc1_store=fc1_store, fs1_store=fs1_store,
        fb1_store=fb1_store, pv1_store=pv1_store, manifest=manifest,
        dataset_hash=mlt.dataset_sha256(df),
    )
    instant = str(decision_instant).upper()
    if instant not in ("OPEN", "CLOSE"):
        return {
            **_status(NOT_VERIFIABLE, "instante de decisión inválido"),
            "identity": preflight_identity(),
        }
    bound_config = fct.candidate_training_config(config, provenance)
    X, y, metadata = mlt.build_supervised(df, bound_config)
    alignment_result: dict[str, Any] | None = None
    if instant == "OPEN":
        alignment_result = open_alignment.align_supervised_open(
            X, y, metadata["timestamps"], manifest
        )
        if alignment_result["status"] != TEMPORAL_VERIFIED:
            return {
                **_status(NOT_VERIFIABLE, "alineación OPEN no verificable"),
                "decision_instant": "OPEN",
                "alignment": {
                    key: value for key, value in alignment_result.items()
                    if key not in ("X", "y")
                },
                "identity": preflight_identity(),
            }
        X, y = alignment_result["X"], alignment_result["y"]
    effective_timestamps = (
        [str(value) for value in X["decision_timestamp"].tolist()]
        if "decision_timestamp" in X.columns else metadata["timestamps"]
    )
    partition = mlt.temporal_partition(
        np.asarray(metadata["positions"][:len(X)]), np.arange(len(X)),
        len(df), bound_config,
    )
    clean = mlt.validate_ohlcv(df)
    raw_frame = mlt._enrich_frame(clean, bound_config)
    matrix = matrix_diagnostics(
        X, y, raw_frame=raw_frame, features=provenance.features, criteria=params
    )
    selection_evidence = train_selection_evidence(
        X, train_indices=partition["train_indices"],
        features=provenance.features,
        dataset_hash=mlt.dataset_sha256(df),
        manifest_hash=manifest.manifest_hash,
        candidate_id=provenance.feature_candidate_id,
    )
    partitions = partition_diagnostics(
        partition, timestamps=effective_timestamps, config=bound_config, criteria=params
    )
    temporal = temporal_contract_check(
        rows=[{"timestamp": value} for value in effective_timestamps],
        features=provenance.features,
        dataset_hash=mlt.dataset_sha256(df),
        feature_hash=manifest.manifest_hash,
        horizon=int(bound_config.horizon),
        decision_instant=instant,
        uses_regime=any(
            item.name == "regime" or item.category == "regime"
            for item in manifest.definitions
        ),
    )
    availability_result: dict[str, Any] | None = None
    if instant == "OPEN" and alignment_result is not None:
        availability_result = availability.finalize_result(availability.verify_feature_availability(
            manifest,
            timestamps=effective_timestamps,
            decision_timestamps=effective_timestamps,
            source_timestamp_semantics="OPEN",
            decision_instant="OPEN",
            manifest_available_at={
                name: item["available_at"]
                for name, item in alignment_result["availability"].items()
            },
            alignment_hash=alignment_result["policy"].get("alignment_hash"),
            dataset_hash=mlt.dataset_sha256(df),
        ))
        if availability_result["status"] in (availability.VERIFIED, availability.VERIFIED_WITH_WARNINGS):
            temporal = {
                "status": VALIDATED,
                "availability": alignment_result["availability"],
                "derived_contract": temporal.get("contract"),
                "verification": availability_result,
                "note": "Disponibilidad OPEN demostrada con semántica de timestamps verificada.",
            }
        else:
            temporal = {
                **_status(
                    (
                        INVALID if availability_result["status"] == availability.INVALID
                        else NOT_VERIFIABLE
                    ),
                    "disponibilidad OPEN no demostrable por AV2",
                ),
                "availability": alignment_result["availability"],
                "verification": availability_result,
            }
    checks = {
        "evidence": {
            "status": TEMPORAL_VERIFIED,
            "fc1_id": provenance.feature_candidate_id,
            "fb1_id": provenance.fb1_id,
            "pv1_id": provenance.pv1_id,
        },
        "matrix": matrix,
        "selection_evidence": selection_evidence,
        "partitions": partitions,
        "temporal_contract": temporal,
        "alignment": (
            {key: value for key, value in alignment_result.items()
             if key not in ("X", "y")}
            if alignment_result is not None
            else {"status": "CLOSE_NO_SHIFT", "shift_bars": 0}
        ),
    }
    statuses = {
        "evidence": TEMPORAL_VERIFIED,
        "matrix": matrix["status"],
        "partitions": partitions["status"],
        "temporal": temporal["status"],
    }
    warnings = [
        f"{name}: {item.get('reason') or item.get('warnings')}"
        for name, item in checks.items()
        if item.get("warnings") or item.get("reason")
    ]
    if INVALID in statuses.values():
        final = INVALID
    elif INSUFFICIENT_EVIDENCE in statuses.values():
        final = INSUFFICIENT_EVIDENCE
    elif NOT_VERIFIABLE in statuses.values():
        final = NOT_VERIFIABLE
    elif READY_WITH_WARNINGS in statuses.values():
        final = READY_WITH_WARNINGS
    else:
        final = READY_FOR_TRAINING
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "preflight_version": PREFLIGHT_VERSION,
        "candidate": provenance.to_dict(),
        "selection_id": provenance.fs1_id,
        "binding_id": provenance.fb1_id,
        "partition_verification_id": provenance.pv1_id,
        "feature_manifest_hash": manifest.manifest_hash,
        "feature_set_hash": provenance.feature_set_hash,
        "dataset_hash": mlt.dataset_sha256(df),
        "decision_instant": instant,
        "alignment_policy": (
            alignment_result["policy"] if alignment_result is not None else None
        ),
        "alignment_identity": open_alignment.alignment_identity(),
        "availability_verification": availability_result,
        "period": {
            "start": metadata["timestamps"][0] if metadata["timestamps"] else None,
            "end": metadata["timestamps"][-1] if metadata["timestamps"] else None,
        },
        "parameters": params,
        "feature_diagnostics_id": (feature_diagnostics or {}).get("diagnostics_id"),
        "feature_diagnostics_sha256": (feature_diagnostics or {}).get("result_sha256"),
        "selection_evidence": selection_evidence,
        "checks": checks,
        "warnings": warnings,
        "status": final,
        "identity": preflight_identity(),
        "limitations": (
            "No se ejecutan fit, predict, calibración ni walk-forward.",
            "No se generan ledgers ni Prediction Capture R3.",
            "READY no implica capacidad predictiva ni rentabilidad.",
        ),
        "note": "Preparación real detenida antes de cualquier entrenamiento o predicción.",
    }
    digest = content_sha256({
        "candidate": provenance.to_dict(), "dataset_hash": record["dataset_hash"],
        "parameters": params, "checks": checks,
        "feature_diagnostics_id": record["feature_diagnostics_id"],
        "feature_diagnostics_sha256": record["feature_diagnostics_sha256"],
        "selection_evidence": selection_evidence,
        "alignment_identity": record["alignment_identity"],
        "availability_verification": availability_result,
    })
    record["preflight_id"] = f"{RECORD_PREFIX}{digest[:16]}"
    record["result_sha256"] = content_sha256(record)
    return record


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def preflight_root() -> Path:
    explicit = os.environ.get("TRADINGAI_CANDIDATE_PREFLIGHT_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "feature_candidate_preflight").resolve()


class FeatureCandidatePreflightStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else preflight_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("preflight root must be a directory")

    def _path(self, record_id: str) -> Path:
        if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
            raise ValueError("invalid preflight id")
        path = (self.root / f"{record_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("preflight path escapes the store root")
        return path

    def save(self, record: Mapping[str, Any]) -> Path:
        content = dict(record)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["preflight_id"]))
        if path.exists():
            raise DuplicatePreflightError(f"preflight already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_pf1_", suffix=".json", delete=False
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
            raise CorruptPreflightError(f"unreadable preflight: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptPreflightError("unsupported preflight schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "preflight_id" not in content:
            raise CorruptPreflightError("missing preflight content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptPreflightError("content hash mismatch")
        return payload

    def load(self, record_id: str) -> dict[str, Any]:
        path = self._path(record_id)
        if not path.exists():
            raise PreflightError(f"preflight not found: {record_id}")
        return self._load(path)

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def preflight_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "preflight_version": PREFLIGHT_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "statuses": [
            READY_FOR_TRAINING, READY_WITH_WARNINGS, INVALID,
            NOT_VERIFIABLE, INSUFFICIENT_EVIDENCE,
        ],
        "pipeline_steps": ("build_supervised", "temporal_partition", "derive_temporal_contract"),
        "forbidden_operations": (
            "fit", "predict", "predict_proba", "calibration",
            "walk_forward_training", "prediction_ledger", "prediction_capture_r3",
        ),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
