"""Verified prediction evaluation R1 — consumer-only statistical layer.

This module never trains, predicts, recalibrates or rewrites any ledger.  It
reads R3 captures plus Model Provenance R1 and Temporal Contract R2, classifies
each row into mutually exclusive evidence categories, and computes metrics
*only* on VERIFIED rows.  Missing evidence is never converted into a favourable
result.

All functions are pure except ``VerifiedEvaluationStore``, which persists new
evaluation records in its own store.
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
from typing import Any, cast

import numpy as np
from sklearn.metrics import (
    brier_score_loss,
    mean_absolute_error,
    mean_squared_error,
    r2_score,
    roc_auc_score,
)

from tradingai.ml import prediction_analysis_r2 as r2
from tradingai.ml.prediction_capture_r3 import (
    NOT_AVAILABLE,
    OBSERVED,
)
from tradingai.ml.prediction_ledger_r2 import INSUFFICIENT_EVIDENCE
from tradingai.research.ml_temporal_contract import INVALID, NOT_VERIFIABLE, VERIFIED

EVALUATION_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "EV1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

COMPARABLE = "COMPARABLE"
NOT_COMPARABLE = "NOT_COMPARABLE"

VALID_EVIDENCE_STATUSES = (VERIFIED, INVALID, NOT_VERIFIABLE, INSUFFICIENT_EVIDENCE)
CAUSAL_REGIME_SOURCES = ("causal_at_prediction", "unknown_at_prediction")


class EvaluationError(Exception):
    """Base error for verified prediction evaluation."""


class DuplicateEvaluationError(EvaluationError):
    """Raised when an evaluation record already exists."""


class CorruptEvaluationError(EvaluationError):
    """Raised when a stored evaluation record fails validation."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, np.generic):
        return _jsonable(value.item())
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def canonical_bytes(payload: Any) -> bytes:
    return json.dumps(
        _jsonable(payload), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str, allow_nan=False,
    ).encode("utf-8")


def content_sha256(content: Any) -> str:
    return hashlib.sha256(canonical_bytes(content)).hexdigest()


def _label_key(label: Any) -> Any:
    return r2._normalize_label(label)


def _class_keys(classes: Sequence[Any]) -> list[str]:
    return [str(_label_key(label)) for label in classes]


def _probability_matrix(rows: Sequence[Mapping[str, Any]], key: str,
                        classes: Sequence[Any]) -> np.ndarray | None:
    """Reuse R2's ordered, renormalising probability extraction."""

    matrix = r2._probability_matrix(
        cast(list[dict[str, Any]], list(rows)), key=key, classes=tuple(classes)
    )
    return matrix


def _status(reason: str, status: str = NOT_AVAILABLE) -> dict[str, Any]:
    return {"status": status, "reason": reason}


# ---------------------------------------------------------------------------
# Evidence classification
# ---------------------------------------------------------------------------


def classify_row(
    row: Mapping[str, Any],
    *,
    models: Mapping[str, Mapping[str, Any]] | None = None,
    calibrators: Mapping[str, Mapping[str, Any]] | None = None,
    contracts: Mapping[str, Mapping[str, Any]] | None = None,
    require_calibrator: bool = False,
) -> dict[str, Any]:
    """Classify one R3 row into exactly one evidence category.

    Order is deliberate: integrity contradictions first, then missing
    verification inputs, then incompleteness for the requested evaluation.
    """

    models = models or {}
    calibrators = calibrators or {}
    contracts = contracts or {}
    reasons: list[str] = []

    temporal_status = row.get("temporal_validation_status")
    contract_id = row.get("decision_contract_id")
    contract = contracts.get(str(contract_id), {}) if contract_id else {}
    if temporal_status == INVALID or contract.get("temporal_validation_status") == INVALID:
        return {"status": INVALID, "reasons": ["contradicción temporal verificada"]}

    model_id = row.get("model_id")
    model_record = models.get(str(model_id), {}) if model_id else {}
    row_model_hash = row.get("model_artifact_sha256")
    record_model_hash = model_record.get("model_artifact_sha256")
    if row_model_hash and record_model_hash and row_model_hash != record_model_hash:
        return {"status": INVALID, "reasons": ["hash del artefacto de modelo no coincide"]}

    calibrator_id = row.get("calibrator_id")
    calibrator_record = calibrators.get(str(calibrator_id), {}) if calibrator_id else {}
    row_cal_hash = row.get("calibrator_artifact_sha256")
    record_cal_hash = calibrator_record.get("calibrator_artifact_sha256")
    if row_cal_hash and record_cal_hash and row_cal_hash != record_cal_hash:
        return {"status": INVALID, "reasons": ["hash del artefacto de calibrador no coincide"]}
    if calibrator_record and model_id and calibrator_record.get("model_id") != model_id:
        return {"status": INVALID, "reasons": ["calibrador pertenece a otro modelo/fold"]}

    regime_at = row.get("regime_available_at")
    timestamp = row.get("timestamp")
    if regime_at and timestamp and str(regime_at) > str(timestamp):
        return {"status": INVALID, "reasons": ["régimen disponible después de la predicción"]}

    if temporal_status != VERIFIED or not contract_id:
        reasons.append("contrato temporal no verificado")
    if not model_id or not row_model_hash or not model_record:
        reasons.append("procedencia de modelo insuficiente")
    if require_calibrator and (not calibrator_id or not calibrator_record):
        reasons.append("calibrador requerido no identificado")
    if reasons:
        return {"status": NOT_VERIFIABLE, "reasons": reasons}

    if row.get("true_label") is None or row.get("predicted_label") is None:
        return {"status": INSUFFICIENT_EVIDENCE, "reasons": ["etiqueta o predicción ausente"]}
    if not row.get("base_probabilities") and not row.get("calibrated_probabilities"):
        return {"status": INSUFFICIENT_EVIDENCE, "reasons": ["sin probabilidades individuales"]}

    return {"status": VERIFIED, "reasons": []}


def classify_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    models: Mapping[str, Mapping[str, Any]] | None = None,
    calibrators: Mapping[str, Mapping[str, Any]] | None = None,
    contracts: Mapping[str, Mapping[str, Any]] | None = None,
    require_calibrator: bool = False,
) -> dict[str, Any]:
    """Split rows into mutually exclusive categories without mutating them."""

    verified: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    counts = {status: 0 for status in VALID_EVIDENCE_STATUSES}
    for position, row in enumerate(rows):
        result = classify_row(
            row, models=models, calibrators=calibrators, contracts=contracts,
            require_calibrator=require_calibrator,
        )
        counts[result["status"]] += 1
        entry = {
            "observation_index": row.get("observation_index", position),
            "training_id": row.get("training_id"),
            "model_id": row.get("model_id"),
            "fold_id": row.get("fold_id"),
            "status": result["status"],
            "reasons": result["reasons"],
        }
        if result["status"] == VERIFIED:
            verified.append(dict(row))
        else:
            excluded.append(entry)
    total = len(rows)
    return {
        "verified": verified,
        "excluded": excluded,
        "counts": counts,
        "coverage": float(len(verified) / total) if total else 0.0,
        "n_total": total,
        "n_verified": len(verified),
        "note": (
            "Solo las predicciones VERIFIED se usan en las métricas principales; "
            "la ausencia de evidencia nunca se trata como resultado favorable."
        ),
    }


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def evaluate_classification(
    rows: Sequence[Mapping[str, Any]],
    *,
    classes: Sequence[Any],
    parameters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate classification metrics on already-classified VERIFIED rows."""

    params = dict(parameters or {})
    classes = tuple(classes)
    if not rows or len(classes) < 2:
        return {
            "status": INSUFFICIENT_EVIDENCE,
            "reason": "se requieren predicciones verificadas y al menos dos clases",
        }
    normalized = []
    for row in rows:
        clone = dict(row)
        clone["true_label"] = _label_key(row.get("true_label"))
        clone["predicted_label"] = _label_key(row.get("predicted_label"))
        clone["evidence_status"] = OBSERVED
        normalized.append(clone)
    truth = [row["true_label"] for row in normalized]

    core = r2._classification_metrics(normalized, classes)
    probability_quality = r2.analyze_probability_quality(normalized, classes=classes)

    base_matrix = _probability_matrix(normalized, "base_probabilities", classes)

    roc_auc = _roc_auc(truth, base_matrix, classes)
    brier = _brier(truth, base_matrix, classes)
    distribution = _probability_distribution(base_matrix, classes)
    coverage = float(params.get("coverage", 1.0))

    return {
        "status": core.get("status", OBSERVED),
        "n": len(normalized),
        "coverage": coverage,
        "accuracy": core.get("accuracy"),
        "balanced_accuracy": core.get("balanced_accuracy"),
        "precision_recall_f1_by_class": core.get("by_class", {}),
        "macro_f1": _macro_f1(core.get("by_class", {})),
        "confusion_matrix": core.get("confusion_matrix"),
        "confusion_matrix_labels": _class_keys(classes),
        "roc_auc": roc_auc,
        "brier": brier,
        "log_loss": probability_quality.get("base", {}).get("log_loss", _status("sin probabilidades base")),
        "expected_calibration_error": probability_quality.get("base", {}).get(
            "expected_calibration_error", _status("sin probabilidades base")
        ),
        "probability_distribution": distribution,
        "calibration_comparison": probability_quality.get("comparison", {}),
        "limitations": (
            "ROC-AUC, Brier y log loss se calculan solo sobre predicciones VERIFIED.",
            "Las métricas no implican capacidad predictiva ni rentabilidad.",
        ),
    }


def _macro_f1(by_class: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    values = [
        item["f1"] for item in by_class.values()
        if isinstance(item.get("f1"), (int, float)) and np.isfinite(item["f1"])
    ]
    if not values:
        return _status("sin F1 por clase calculable")
    return {"status": OBSERVED, "value": float(np.mean(values))}


def _roc_auc(truth: Sequence[Any], matrix: np.ndarray | None,
             classes: Sequence[Any]) -> dict[str, Any]:
    if matrix is None:
        return _status("sin probabilidades base")
    present = {_label_key(label) for label in truth}
    if len(present) < 2:
        return _status("menos de dos clases presentes en la muestra verificada")
    try:
        labels = list(classes)
        indices = [labels.index(label) for label in sorted(present, key=str)]
        if len(indices) == 2:
            value = roc_auc_score(
                [labels.index(label) for label in truth], matrix[:, indices[-1]]
            )
        else:
            if set(labels) != present:
                return _status("faltan clases declaradas en la muestra verificada")
            value = roc_auc_score(
                [labels.index(label) for label in truth], matrix,
                multi_class="ovr", average="macro", labels=labels,
            )
    except (ValueError, TypeError, IndexError) as exc:
        return _status(f"ROC-AUC no aplicable: {exc}")
    return {"status": OBSERVED, "value": float(value)}


def _brier(truth: Sequence[Any], matrix: np.ndarray | None,
           classes: Sequence[Any]) -> dict[str, Any]:
    if matrix is None:
        return _status("sin probabilidades base")
    try:
        labels = list(classes)
        values = []
        for index, label in enumerate(labels):
            binary = np.asarray([1 if item == label else 0 for item in truth], dtype=int)
            if len(np.unique(binary)) < 2:
                continue
            values.append(brier_score_loss(binary, matrix[:, index]))
        if not values:
            return _status("Brier no aplicable: ninguna clase con ambas etiquetas")
    except (ValueError, TypeError, IndexError) as exc:
        return _status(f"Brier no aplicable: {exc}")
    return {"status": OBSERVED, "value": float(np.mean(values))}


def _probability_distribution(matrix: np.ndarray | None,
                              classes: Sequence[Any]) -> dict[str, Any]:
    if matrix is None:
        return _status("sin probabilidades base")
    return {
        "status": OBSERVED,
        "mean_probability": {
            str(_label_key(label)): float(np.mean(matrix[:, index]))
            for index, label in enumerate(classes)
        },
    }


def evaluate_regression(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Evaluate compatible regression values; never fabricate metrics."""

    pairs = [
        (float(row["true_value"]), float(row["predicted_value"]))
        for row in rows
        if row.get("true_value") is not None and row.get("predicted_value") is not None
    ]
    if len(pairs) < 2:
        return _status("se requieren al menos dos pares verdad/predicción numéricos")
    truth = np.asarray([item[0] for item in pairs], dtype=float)
    predicted = np.asarray([item[1] for item in pairs], dtype=float)
    errors = truth - predicted
    r2_value = r2_score(truth, predicted) if len(np.unique(truth)) > 1 else None
    return {
        "status": OBSERVED,
        "n": len(pairs),
        "mae": float(mean_absolute_error(truth, predicted)),
        "rmse": float(np.sqrt(mean_squared_error(truth, predicted))),
        "r2": float(r2_value) if r2_value is not None else None,
        "r2_reason": None if r2_value is not None else "target constante; R² no aplicable",
        "error_distribution": {
            "mean": float(np.mean(errors)),
            "std": float(np.std(errors)),
            "min": float(np.min(errors)),
            "max": float(np.max(errors)),
            "median": float(np.median(errors)),
        },
        "note": "Solo se usan pares compatibles; ningún valor se reconstruye.",
    }


def evaluate_calibration(
    rows: Sequence[Mapping[str, Any]],
    *,
    classes: Sequence[Any],
    calibrators: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate base and calibrated probabilities strictly separately."""

    calibrators = calibrators or {}
    normalized = []
    for row in rows:
        clone = dict(row)
        clone["true_label"] = _label_key(row.get("true_label"))
        clone["evidence_status"] = OBSERVED
        normalized.append(clone)

    quality = r2.analyze_probability_quality(normalized, classes=tuple(classes))
    base_block = dict(quality.get("base") or _status("sin probabilidades base verificadas"))
    calibrated_block = dict(
        quality.get("calibrated") or _status("sin probabilidades calibradas verificadas")
    )
    identifiers: list[dict[str, Any]] = []
    for row in normalized:
        calibrator_id = row.get("calibrator_id")
        if not calibrator_id:
            continue
        record = calibrators.get(str(calibrator_id), {})
        if record:
            identifiers.append({
                "calibrator_id": calibrator_id,
                "model_id": record.get("model_id"),
                "method": record.get("calibrator_method"),
                "fit_partition": record.get("fit_partition"),
                "artifact_sha256": record.get("calibrator_artifact_sha256"),
                "verification": VERIFIED if record.get("fit_partition") == "validation" else INVALID,
            })
    return {
        "status": quality.get("status", INSUFFICIENT_EVIDENCE),
        "base": base_block,
        "calibrated": calibrated_block,
        "comparison": quality.get("comparison", _status("sin ambas variantes")),
        "calibrator_identities": identifiers,
        "note": (
            "La existencia de un calibrador registrado no implica que el modelo esté calibrado; "
            "base y calibrada nunca se mezclan en una misma métrica."
        ),
    }


# ---------------------------------------------------------------------------
# Stability and comparability
# ---------------------------------------------------------------------------


def _period(row: Mapping[str, Any]) -> str:
    timestamp = row.get("timestamp")
    return str(timestamp)[:7] if timestamp else "UNKNOWN"


def _segment_value(row: Mapping[str, Any], dimension: str) -> str:
    if dimension == "period":
        return _period(row)
    if dimension == "true_class":
        return str(_label_key(row.get("true_label")))
    if dimension == "predicted_class":
        return str(_label_key(row.get("predicted_label")))
    if dimension == "regime":
        source = row.get("regime_source")
        available = row.get("regime_available_at")
        if source in CAUSAL_REGIME_SOURCES and available and row.get("regime_label"):
            return str(row["regime_label"])
        return "PROVENANCE_NOT_VERIFIABLE"
    value = row.get(dimension)
    return str(value) if value is not None else "UNKNOWN"


VALID_DIMENSIONS = (
    "model_id", "training_id", "fold_id", "period",
    "true_class", "predicted_class", "regime",
)


def analyze_stability(
    all_rows: Sequence[Mapping[str, Any]],
    verified_rows: Sequence[Mapping[str, Any]],
    *,
    classes: Sequence[Any],
    dimensions: Sequence[str] = VALID_DIMENSIONS,
    min_samples: int = r2.MIN_SAMPLES,
) -> dict[str, Any]:
    """Segment results without treating overlapping folds as independent."""

    segments: dict[str, dict[str, Any]] = {}
    for dimension in dimensions:
        if dimension not in VALID_DIMENSIONS:
            continue
        totals: dict[str, int] = {}
        for row in all_rows:
            key = _segment_value(row, dimension)
            totals[key] = totals.get(key, 0) + 1
        verified_groups: dict[str, list[dict[str, Any]]] = {}
        for row in verified_rows:
            key = _segment_value(row, dimension)
            verified_groups.setdefault(key, []).append(dict(row))
        for key in sorted(set(totals) | set(verified_groups)):
            group = verified_groups.get(key, [])
            total = totals.get(key, 0)
            entry: dict[str, Any] = {
                "dimension": dimension,
                "value": key,
                "n": total,
                "n_verified": len(group),
                "coverage": float(len(group) / total) if total else 0.0,
            }
            if len(group) < min_samples:
                entry["metrics"] = _status(
                    f"muestra insuficiente ({len(group)} < {min_samples})",
                    INSUFFICIENT_EVIDENCE,
                )
            else:
                metrics = evaluate_classification(
                    group, classes=classes, parameters={"coverage": entry["coverage"]}
                )
                entry["metrics"] = metrics
            if dimension == "fold_id" and "metrics" in entry:
                fold_accuracies = [
                    item["value"] for item in [entry["metrics"].get("accuracy")]
                    if isinstance(item, dict) and isinstance(item.get("value"), (int, float))
                ]
                entry["fold_dispersion"] = {
                    "status": OBSERVED if len(fold_accuracies) >= 2 else INSUFFICIENT_EVIDENCE,
                    "n_values": len(fold_accuracies),
                    "std": float(np.std(fold_accuracies)) if len(fold_accuracies) >= 2 else None,
                }
            segments[f"{dimension}:{key}"] = entry

    folds = [
        entry for entry in segments.values()
        if entry["dimension"] == "fold_id" and entry["n_verified"] >= min_samples
    ]
    return {
        "segments": segments,
        "folds": {
            "n_total": sum(1 for entry in segments.values() if entry["dimension"] == "fold_id"),
            "n_valid": len(folds),
            "n_verified": sum(entry["n_verified"] for entry in folds),
        },
        "limitations": (
            ("Los folds pueden solaparse y comparten observaciones: no se tratan como "
             "evaluaciones independientes ni se promedian como una única muestra."),
            "Los horizontes de etiqueta pueden solaparse; las observaciones no son independientes.",
            "Los segmentos de régimen solo se informan con procedencia verificable.",
        ),
    }


def comparability(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    """Permit comparison only under compatible evaluation conditions."""

    fields = (
        "dataset_hash", "target_hash", "horizon", "classes",
        "partition", "period", "inclusion_criteria",
    )
    reasons = [
        f"{field} difiere entre evaluaciones"
        for field in fields if left.get(field) != right.get(field)
    ]
    if not reasons:
        return {"status": COMPARABLE, "reasons": []}
    return {"status": NOT_COMPARABLE, "reasons": reasons}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def evaluate_capture(
    capture: Mapping[str, Any],
    *,
    models: Mapping[str, Mapping[str, Any]] | None = None,
    calibrators: Mapping[str, Mapping[str, Any]] | None = None,
    contracts: Mapping[str, Mapping[str, Any]] | None = None,
    parameters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an independent evaluation record from one R3 capture."""

    params = dict(parameters or {})
    content = dict(capture.get("content", capture))
    rows = list(content.get("predictions") or [])
    classified = classify_rows(
        rows, models=models, calibrators=calibrators, contracts=contracts,
        require_calibrator=bool(params.get("require_calibrator", False)),
    )
    verified = classified["verified"]
    classes = tuple(
        sorted(
            {
                _label_key(row["true_label"])
                for row in verified if row.get("true_label") is not None
            }
            | {
                _label_key(row["predicted_label"])
                for row in verified if row.get("predicted_label") is not None
            },
            key=str,
        )
    )
    classification = (
        evaluate_classification(
            verified, classes=classes,
            parameters={"coverage": classified["coverage"], **params},
        )
        if len(classes) >= 2 else _status(
            "menos de dos clases entre las predicciones verificadas", INSUFFICIENT_EVIDENCE
        )
    )
    regression = evaluate_regression(verified)
    period = sorted({_period(row) for row in rows if _period(row) != "UNKNOWN"})
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "dataset_hash": content.get("dataset_hash"),
        "training_id": content.get("training_id"),
        "period": {"start": period[0] if period else None, "end": period[-1] if period else None},
        "source_capture_ids": [content.get("capture_id")],
        "source_rows_sha256": content_sha256(rows),
        "model_identities": [
            _jsonable(item) for item in (models or {}).values()
            if item.get("training_id") == content.get("training_id")
        ],
        "calibrator_identities": [
            _jsonable(item) for item in (calibrators or {}).values()
            if item.get("model_id") in {row.get("model_id") for row in verified}
        ],
        "parameters": params,
        "target_hash": content.get("target_hash"),
        "horizon": params.get("horizon"),
        "partition": "all",
        "classes": [_label_key(label) for label in classes],
        "inclusion_criteria": {
            "temporal_status": VERIFIED,
            "require_calibrator": bool(params.get("require_calibrator", False)),
        },
        "evidence": {
            "status": classified["coverage"] > 0 and classified["n_verified"] > 0,
            "counts": classified["counts"],
            "coverage": classified["coverage"],
            "n_total": classified["n_total"],
            "n_verified": classified["n_verified"],
            "excluded": classified["excluded"],
        },
        "metrics": {
            "classification": classification,
            "regression": regression,
        },
        "calibration": evaluate_calibration(
            verified, classes=classes, calibrators=calibrators
        ),
        "stability": analyze_stability(rows, verified, classes=classes),
        "comparability": {"self": comparability(
            {
                "dataset_hash": content.get("dataset_hash"),
                "target_hash": content.get("target_hash"),
                "horizon": params.get("horizon"),
                "classes": [_label_key(label) for label in classes],
                "partition": "all",
                "period": period,
                "inclusion_criteria": {"temporal_status": VERIFIED},
            },
            {
                "dataset_hash": content.get("dataset_hash"),
                "target_hash": content.get("target_hash"),
                "horizon": params.get("horizon"),
                "classes": [_label_key(label) for label in classes],
                "partition": "all",
                "period": period,
                "inclusion_criteria": {"temporal_status": VERIFIED},
            },
        )},
        "identity": verified_evaluation_identity(),
        "note": (
            "Evaluación independiente; no modifica R3, ledgers, procedencia ni contratos. "
            "Las métricas aisladas no demuestran capacidad predictiva ni rentabilidad."
        ),
    }
    digest = content_sha256({
        "source_rows_sha256": record["source_rows_sha256"],
        "parameters": params,
        "evidence": record["evidence"]["counts"],
    })
    record["evaluation_id"] = RECORD_PREFIX + digest[:16]
    record["result_sha256"] = content_sha256(record)
    return record


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def verified_evaluation_root() -> Path:
    explicit = os.environ.get("TRADINGAI_VERIFIED_EVALUATION_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "verified_prediction_evaluation").resolve()


class VerifiedEvaluationStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else verified_evaluation_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("verified evaluation root must be a directory")

    def _path(self, evaluation_id: str) -> Path:
        if not isinstance(evaluation_id, str) or not ID_PATTERN.fullmatch(evaluation_id):
            raise ValueError("invalid evaluation id")
        path = (self.root / f"{evaluation_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("evaluation path escapes the store root")
        return path

    def save(self, record: Mapping[str, Any]) -> Path:
        content = _jsonable(dict(record))
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["evaluation_id"]))
        if path.exists():
            raise DuplicateEvaluationError(f"evaluation already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_ev1_", suffix=".json", delete=False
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
            raise CorruptEvaluationError(f"unreadable evaluation record: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptEvaluationError("unsupported evaluation schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "evaluation_id" not in content:
            raise CorruptEvaluationError("missing evaluation content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptEvaluationError("content hash mismatch")
        return payload

    def load(self, evaluation_id: str) -> dict[str, Any]:
        path = self._path(evaluation_id)
        if not path.exists():
            raise EvaluationError(f"evaluation not found: {evaluation_id}")
        return self._load(path)

    def list_evaluations(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def verified_evaluation_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "evaluation_version": EVALUATION_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "evidence_statuses": list(VALID_EVIDENCE_STATUSES),
        "dimensions": list(VALID_DIMENSIONS),
        "comparability_fields": (
            "dataset_hash", "target_hash", "horizon", "classes",
            "partition", "period", "inclusion_criteria",
        ),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
