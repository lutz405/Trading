"""Analysis of persisted prediction evidence.

Every metric is computed only from a stored ledger.  Regime attribution uses a
regime series supplied by the caller and aligned by ``observation_index``;
callers must derive that series causally.  Insufficient samples or a single
class produce INSUFFICIENT_EVIDENCE instead of a number.
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
from sklearn.metrics import (
    average_precision_score,
    balanced_accuracy_score,
    brier_score_loss,
    confusion_matrix,
    log_loss,
    roc_auc_score,
)

from tradingai.ml.prediction_ledger import (
    INSUFFICIENT_EVIDENCE,
    OBSERVED,
    canonical_bytes,
)

MIN_SAMPLES = 30


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _confidence(values: dict[str, float], n: int) -> dict[str, Any]:
    return {
        "status": OBSERVED if n >= MIN_SAMPLES else INSUFFICIENT_EVIDENCE,
        "n": n,
        "values": values,
    }


def analyze_predictions(
    rows: list[dict[str, Any]],
    *,
    regimes: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    """Compute descriptive evidence from stored prediction rows."""

    usable = [
        row for row in rows
        if row.get("prediction_status") == OBSERVED
        and row.get("true_label") is not None
        and row.get("predicted_label") is not None
    ]
    y_true = [row["true_label"] for row in usable]
    y_pred = [row["predicted_label"] for row in usable]
    classes = sorted({value for value in y_true} | {value for value in y_pred})
    n = len(usable)
    if n < MIN_SAMPLES or len(classes) < 2:
        return {
            "status": INSUFFICIENT_EVIDENCE,
            "n": n,
            "reason": f"se requieren {MIN_SAMPLES} observaciones y al menos dos clases",
        }

    matrix = confusion_matrix(y_true, y_pred, labels=classes)
    by_partition: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_fold: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_regime: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in usable:
        by_partition[str(row.get("partition"))].append(row)
        if row.get("fold_id"):
            by_fold[str(row["fold_id"])].append(row)
        if regimes is not None and row.get("observation_index") in regimes:
            by_regime[str(regimes[row["observation_index"]])].append(row)

    def metrics_for(group: list[dict[str, Any]]) -> dict[str, Any]:
        truth: list[Any] = [row["true_label"] for row in group]
        pred: list[Any] = [row["predicted_label"] for row in group]
        present = sorted(set(truth))
        values: dict[str, float] = {
            "accuracy": float(np.mean(np.asarray(truth) == np.asarray(pred))),
            "balanced_accuracy": float(balanced_accuracy_score(truth, pred)),
        }
        if len(present) >= 2:
            try:
                values["roc_auc"] = float(roc_auc_score(truth, pred))
            except ValueError:
                pass
        scores: list[list[float]] = []
        for row in group:
            probabilities = row.get("probabilities") or {}
            vector = [probabilities.get(str(label), 0.0) for label in classes]
            total = sum(vector)
            scores.append([value / total for value in vector] if total > 0 else vector)
        array = np.asarray(scores, dtype=float)
        if array.shape[1] == len(classes) and (array.sum(axis=1) > 0).all():
            try:
                values["log_loss"] = float(log_loss(truth, array, labels=classes))
            except ValueError:
                pass
            try:
                binary = array[:, 1] if len(classes) == 2 else array
                values["pr_auc"] = float(
                    average_precision_score(np.asarray(truth) == classes[1], binary)
                    if len(classes) == 2 else average_precision_score(
                        np.eye(len(classes))[np.searchsorted(classes, truth)], array, average="macro"
                    )
                )
            except ValueError:
                pass
        for label in present:
            index = classes.index(label)
            binary_labels: list[int] = [1 if value == label else 0 for value in truth]
            if array.shape[1] > index and len(set(binary_labels)) > 1:
                values[f"brier_{label}"] = float(brier_score_loss(binary_labels, array[:, index]))
        return _confidence(values, len(group))

    confidence = [max((row.get("probabilities") or {}).values()) for row in usable
                  if (row.get("probabilities") or {})]
    return {
        "status": OBSERVED,
        "n": n,
        "classes": classes,
        "overall": metrics_for(usable),
        "by_partition": {name: metrics_for(group) for name, group in sorted(by_partition.items())},
        "by_fold": {name: metrics_for(group) for name, group in sorted(by_fold.items())},
        "by_regime": {name: metrics_for(group) for name, group in sorted(by_regime.items())},
        "confusion_matrix": matrix.tolist(),
        "confidence_distribution": _confidence({
            "mean": float(np.mean(confidence)) if confidence else 0.0,
            "min": float(np.min(confidence)) if confidence else 0.0,
            "max": float(np.max(confidence)) if confidence else 0.0,
        }, len(confidence)),
        "limitations": (
            "Los folds pueden solaparse; no se tratan como observaciones independientes.",
            "El régimen se asocia por observation_index; el llamador garantiza su disponibilidad temporal.",
        ),
    }


def prediction_analysis_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "analyzer_version": "1.0.0",
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": 1,
        "min_samples": MIN_SAMPLES,
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
