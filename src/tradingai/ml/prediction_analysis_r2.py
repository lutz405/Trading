"""Prediction analysis R2: calibration quality, class errors and regime evidence.

Reads only persisted R2 ledgers.  It never trains, recalibrates or executes an
experiment.  Missing calibrated probabilities or non-causal regimes are
reported explicitly instead of being inferred from global aggregates.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    brier_score_loss,
    confusion_matrix,
    f1_score,
    log_loss,
    precision_score,
    recall_score,
)

from tradingai.ml.prediction_ledger_r2 import (
    INSUFFICIENT_EVIDENCE,
    NOT_AVAILABLE,
    OBSERVED,
    canonical_bytes,
)

MIN_SAMPLES = 30
MIN_SAMPLES_REGIME = 50
N_BINS = 10


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if np.isfinite(number) else None


def _status(n: int, minimum: int = MIN_SAMPLES) -> str:
    return OBSERVED if n >= minimum else INSUFFICIENT_EVIDENCE


def _safe_div(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator > 0 else None


def _class_key(label: Any) -> str:
    if isinstance(label, (int, float, np.integer, np.floating)) and float(label).is_integer():
        return str(int(label))
    return str(label)


def _probability_matrix(rows: list[dict[str, Any]], key: str,
                        classes: tuple[Any, ...]) -> np.ndarray | None:
    vectors: list[list[float]] = []
    for row in rows:
        probabilities = row.get(key) or {}
        if not probabilities:
            return None
        vector = [float(probabilities.get(_class_key(label), 0.0)) for label in classes]
        total = sum(vector)
        if total <= 0:
            return None
        vectors.append([value / total for value in vector])
    return np.asarray(vectors, dtype=float)


def expected_calibration_error(
    y_true: list[Any], probabilities: np.ndarray, classes: tuple[Any, ...],
    *, n_bins: int = N_BINS,
) -> dict[str, Any]:
    """ECE and reliability bins; empty bins never contribute."""

    if len(y_true) == 0 or probabilities.size == 0:
        return {"status": INSUFFICIENT_EVIDENCE, "n": 0, "ece": None, "bins": []}
    truth_index = [classes.index(label) for label in y_true]
    confidences = probabilities.max(axis=1)
    predicted = probabilities.argmax(axis=1)
    correct = (predicted == np.asarray(truth_index)).astype(float)
    edges = np.linspace(0.0, 1.0, n_bins + 1)
    bins: list[dict[str, Any]] = []
    weighted_error = 0.0
    total = len(y_true)
    for index in range(n_bins):
        if index == n_bins - 1:
            mask = (confidences >= edges[index]) & (confidences <= edges[index + 1])
        else:
            mask = (confidences >= edges[index]) & (confidences < edges[index + 1])
        count = int(mask.sum())
        if count == 0:
            continue
        mean_conf = float(confidences[mask].mean())
        mean_acc = float(correct[mask].mean())
        gap = abs(mean_acc - mean_conf)
        weighted_error += (count / total) * gap
        bins.append({
            "bin": index,
            "lower": float(edges[index]),
            "upper": float(edges[index + 1]),
            "n": count,
            "mean_confidence": mean_conf,
            "mean_accuracy": mean_acc,
            "gap": gap,
        })
    return {"status": _status(total), "n": total, "ece": float(weighted_error), "bins": bins}


def calibration_error_by_class(
    y_true: list[Any], probabilities: np.ndarray, classes: tuple[Any, ...]
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for index, label in enumerate(classes):
        binary = np.asarray([1 if value == label else 0 for value in y_true], dtype=int)
        if len(set(binary.tolist())) < 2:
            result[str(label)] = {
                "status": INSUFFICIENT_EVIDENCE, "reason": "clase ausente en la partición"
            }
            continue
        values = probabilities[:, index]
        result[str(label)] = {
            "status": OBSERVED,
            "brier": float(brier_score_loss(binary, values)),
            "mean_probability": float(values.mean()),
            "observed_frequency": float(binary.mean()),
            "gap": float(abs(values.mean() - binary.mean())),
        }
    return result


def _classification_metrics(rows: list[dict[str, Any]], classes: tuple[Any, ...]) -> dict[str, Any]:
    truth = [row.get("true_label") for row in rows]
    pred = [row.get("predicted_label") for row in rows]
    n = len(rows)
    if n == 0:
        return {"status": INSUFFICIENT_EVIDENCE, "n": 0}
    by_class = {
        str(label): {
            "precision": float(precision_score(
                truth, pred, labels=[label], average="macro", zero_division=0
            )),
            "recall": float(recall_score(
                truth, pred, labels=[label], average="macro", zero_division=0
            )),
            "f1": float(f1_score(
                truth, pred, labels=[label], average="macro", zero_division=0
            )),
            "support_true": int(sum(1 for value in truth if value == label)),
            "support_predicted": int(sum(1 for value in pred if value == label)),
        }
        for label in classes
    }
    matrix = confusion_matrix(truth, pred, labels=list(classes)).tolist()
    return {
        "status": _status(n),
        "n": n,
        "accuracy": float(accuracy_score(truth, pred)),
        "balanced_accuracy": float(balanced_accuracy_score(truth, pred)),
        "by_class": by_class,
        "confusion_matrix": matrix,
    }


def _log_loss_safe(rows: list[dict[str, Any]], key: str,
                   classes: tuple[Any, ...]) -> dict[str, Any]:
    truth = [row.get("true_label") for row in rows]
    matrix = _probability_matrix(rows, key, classes)
    if matrix is None:
        return {"status": NOT_AVAILABLE, "reason": f"sin probabilidades {key}"}
    try:
        return {
            "status": _status(len(rows)),
            "n": len(rows),
            "value": float(log_loss(truth, matrix, labels=list(classes))),
        }
    except ValueError as exc:
        return {"status": INSUFFICIENT_EVIDENCE, "reason": str(exc)}


def _base_probabilities(row: dict[str, Any]) -> dict[str, Any]:
    return dict(row.get("base_probabilities") or row.get("probabilities") or {})


def _is_usable(row: dict[str, Any]) -> bool:
    status = row.get("evidence_status", row.get("prediction_status"))
    return status == OBSERVED and row.get("true_label") is not None \
        and row.get("predicted_label") is not None


def analyze_probability_quality(rows: list[dict[str, Any]], *,
                                classes: tuple[Any, ...]) -> dict[str, Any]:
    rows = [row for row in rows if _is_usable(row)]
    normalized: list[dict[str, Any]] = []
    for row in rows:
        clone = dict(row)
        clone["base_probabilities"] = _base_probabilities(row)
        normalized.append(clone)
    rows = normalized
    base_rows = [row for row in rows if (row.get("base_probabilities") or {})]
    calibrated_rows = [row for row in rows if (row.get("calibrated_probabilities") or {})]
    if not base_rows:
        return {"status": NOT_AVAILABLE, "reason": "sin probabilidades base"}
    base_matrix = _probability_matrix(base_rows, "base_probabilities", classes)
    truth = [row.get("true_label") for row in base_rows]
    base_block: dict[str, Any] = {
        "status": _status(len(base_rows)), "n": len(base_rows),
        "expected_calibration_error": expected_calibration_error(truth, base_matrix, classes)
        if base_matrix is not None else {"status": NOT_AVAILABLE},
        "calibration_error_by_class": calibration_error_by_class(truth, base_matrix, classes)
        if base_matrix is not None else {},
        "log_loss": _log_loss_safe(base_rows, "base_probabilities", classes),
        "confidence": _confidence_report(base_rows, "base_probabilities"),
    }
    if not calibrated_rows:
        return {
            "status": OBSERVED,
            "base": base_block,
            "calibrated": {
                "status": NOT_AVAILABLE,
                "reason": "el ledger no contiene probabilidades calibradas por observación",
            },
            "comparison": {
                "status": NOT_AVAILABLE,
                "reason": "no existen probabilidades calibradas para comparar",
            },
        }
    cal_matrix = _probability_matrix(calibrated_rows, "calibrated_probabilities", classes)
    cal_truth = [row.get("true_label") for row in calibrated_rows]
    cal_block: dict[str, Any] = {
        "status": _status(len(calibrated_rows)), "n": len(calibrated_rows),
        "expected_calibration_error": expected_calibration_error(cal_truth, cal_matrix, classes)
        if cal_matrix is not None else {"status": NOT_AVAILABLE},
        "calibration_error_by_class": calibration_error_by_class(cal_truth, cal_matrix, classes)
        if cal_matrix is not None else {},
        "log_loss": _log_loss_safe(calibrated_rows, "calibrated_probabilities", classes),
        "confidence": _confidence_report(calibrated_rows, "calibrated_probabilities"),
    }
    base_loss = base_block["log_loss"].get("value")
    cal_loss = cal_block["log_loss"].get("value")
    comparison: dict[str, Any] = {
        "status": OBSERVED if base_loss is not None and cal_loss is not None
        else INSUFFICIENT_EVIDENCE,
        "base_log_loss": base_loss,
        "calibrated_log_loss": cal_loss,
        "delta": (cal_loss - base_loss)
        if base_loss is not None and cal_loss is not None else None,
        "degraded": bool(base_loss is not None and cal_loss is not None and cal_loss > base_loss),
        "note": "El ECE aislado no prueba buena calibración; se reporta junto a Brier y log loss.",
    }
    return {"status": OBSERVED, "base": base_block, "calibrated": cal_block,
            "comparison": comparison}


def _confidence_report(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    correct: list[float] = []
    incorrect: list[float] = []
    for row in rows:
        probabilities = row.get(key) or {}
        if not probabilities:
            continue
        confidence = max(float(value) for value in probabilities.values())
        if row.get("true_label") == row.get("predicted_label"):
            correct.append(confidence)
        else:
            incorrect.append(confidence)
    return {
        "status": _status(len(rows)),
        "correct": {"n": len(correct), "mean": float(np.mean(correct)) if correct else None},
        "incorrect": {"n": len(incorrect), "mean": float(np.mean(incorrect)) if incorrect else None},
    }


def analyze_errors(rows: list[dict[str, Any]], classes: tuple[Any, ...]) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    folds: dict[str, list[dict[str, Any]]] = defaultdict(list)
    regimes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[str(row.get("partition"))].append(row)
        if row.get("fold_id"):
            folds[str(row["fold_id"])].append(row)
        if row.get("regime_source") in {"causal_at_prediction", "unknown_at_prediction"} \
                and row.get("regime_available_at"):
            regimes[str(row.get("regime_label") or "unknown")].append(row)
    errors = [
        row for row in rows
        if _is_usable(row) and row.get("true_label") != row.get("predicted_label")
    ]
    distribution = CounterBy(str(row.get("true_label")) for row in errors)
    return {
        "status": _status(len(rows)),
        "n": len(rows),
        "n_errors": len(errors),
        "error_rate": _safe_div(len(errors), len(rows)),
        "errors_by_true_class": dict(distribution),
        "by_partition": {
            name: _classification_metrics(group, classes)
            for name, group in sorted(groups.items())
        },
        "by_fold": {
            name: _classification_metrics(group, classes)
            for name, group in sorted(folds.items())
        },
        "by_regime": {
            name: _classification_metrics(group, classes)
            if len(group) >= MIN_SAMPLES_REGIME
            else {"status": INSUFFICIENT_EVIDENCE, "n": len(group),
                  "reason": f"se requieren {MIN_SAMPLES_REGIME} observaciones por régimen"}
            for name, group in sorted(regimes.items())
        },
        "regime_evidence": {
            "status": OBSERVED if regimes else NOT_AVAILABLE,
            "reason": None if regimes else "sin régimen causal disponible en el instante de predicción",
        },
    }


def CounterBy(values: Any) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for value in values:
        counts[str(value)] += 1
    return dict(counts)


def _normalize_label(value: Any) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return value
        return int(number) if number.is_integer() else number
    return value


def analyze_r2(ledger: dict[str, Any]) -> dict[str, Any]:
    content_value = ledger.get("content")
    content: dict[str, Any] = content_value if isinstance(content_value, dict) else ledger
    rows: list[dict[str, Any]] = []
    for row in content.get("predictions") or []:
        if not _is_usable(row):
            continue
        clone = dict(row)
        clone["true_label"] = _normalize_label(row.get("true_label"))
        clone["predicted_label"] = _normalize_label(row.get("predicted_label"))
        rows.append(clone)
    classes = tuple(sorted({row["true_label"] for row in rows} |
                           {row["predicted_label"] for row in rows}))
    if len(rows) < MIN_SAMPLES or len(classes) < 2:
        return {"status": INSUFFICIENT_EVIDENCE, "n": len(rows),
                "reason": "muestra insuficiente o menos de dos clases"}
    return {
        "status": OBSERVED,
        "n": len(rows),
        "classes": list(classes),
        "classification": _classification_metrics(rows, classes),
        "probability_quality": analyze_probability_quality(rows, classes=classes),
        "errors": analyze_errors(rows, classes),
        "calibration_metadata": content.get("calibration_metadata") or {},
        "limitations": (
            "Los folds pueden solaparse; no se tratan como observaciones independientes.",
            "El régimen solo se usa si fue declarado disponible en el instante de predicción.",
            "No se realizan inferencias causales ni se recalibra durante el análisis.",
        ),
    }


def prediction_analysis_r2_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "analyzer_version": "1.0.0",
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": 1,
        "min_samples": MIN_SAMPLES,
        "min_samples_regime": MIN_SAMPLES_REGIME,
        "n_bins": N_BINS,
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
