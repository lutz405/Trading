"""Statistical reliability R1 — inference over EV1 verified evaluations.

Consumer only: it never trains, predicts, recalibrates or rewrites EV1/R3/R2/R1
evidence.  Confidence intervals use a *block* bootstrap by default because the
observations are chronological and label horizons overlap; an IID bootstrap is
computed only as an explicit diagnostic, never as the primary method.

No result here asserts profitability, predictive skill or statistical
superiority unless the evidence and assumptions genuinely support it.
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
    accuracy_score,
    balanced_accuracy_score,
    log_loss,
    precision_recall_fscore_support,
)

from tradingai.research import ml_verified_prediction_evaluation as ev
from tradingai.research.ml_temporal_contract import infer_bar_duration
from tradingai.research.ml_verified_prediction_evaluation import (
    VALID_EVIDENCE_STATUSES,
)

RELIABILITY_VERSION = "2.0.0"
SCHEMA_VERSION = 2
COMPATIBLE_SCHEMA_VERSIONS = (1, 2)
RECORD_PREFIX = "SR1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

NOT_AVAILABLE = "NOT_AVAILABLE"
FAVORABLE_EVIDENCE = "FAVORABLE_EVIDENCE"
NO_CLEAR_DIFFERENCE = "NO_CLEAR_DIFFERENCE"
UNFAVORABLE_EVIDENCE = "UNFAVORABLE_EVIDENCE"
NOT_COMPARABLE = "NOT_COMPARABLE"

VALID_METRICS = (
    "accuracy", "balanced_accuracy", "precision", "recall", "macro_f1",
    "brier", "log_loss", "roc_auc",
)
HIGHER_IS_BETTER = frozenset(
    ("accuracy", "balanced_accuracy", "precision", "recall", "macro_f1", "roc_auc")
)
MIN_SAMPLES = 30
DEFAULT_REPLICAS = 300
DEFAULT_ALPHA = 0.05
DEFAULT_CONFIDENCE = 1 - DEFAULT_ALPHA
GAP_FACTOR = 3.0
# The AR(1) variance inflation applies to the mean of a 0/1 correctness series
# only.  It is NOT transferred to F1, Brier, log loss or ROC-AUC.
NEFF_APPLICABLE_METRICS = ("accuracy",)


class ReliabilityError(Exception):
    """Base error for statistical reliability."""


class DuplicateReliabilityError(ReliabilityError):
    """Raised when a reliability record already exists."""


class CorruptReliabilityError(ReliabilityError):
    """Raised when a stored reliability record fails validation."""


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


def _status(reason: str) -> dict[str, Any]:
    return {"status": NOT_AVAILABLE, "reason": reason}


def _label_key(label: Any) -> Any:
    return ev._label_key(label)


def _probability_matrix(rows: Sequence[Mapping[str, Any]],
                        classes: Sequence[Any]) -> np.ndarray | None:
    return cast(np.ndarray | None, ev._probability_matrix(
        cast(list[dict[str, Any]], list(rows)),
        key="base_probabilities", classes=tuple(classes),
    ))


# ---------------------------------------------------------------------------
# Metric evaluation on an arbitrary set of rows
# ---------------------------------------------------------------------------


def metric_value(rows: Sequence[Mapping[str, Any]], *, metric: str,
                 classes: Sequence[Any]) -> float | None:
    """Compute one metric from already-classified VERIFIED rows."""

    if metric not in VALID_METRICS or not rows:
        return None
    truth = [_label_key(row.get("true_label")) for row in rows]
    predicted = [_label_key(row.get("predicted_label")) for row in rows]
    try:
        if metric == "accuracy":
            return float(accuracy_score(truth, predicted))
        if metric == "balanced_accuracy":
            return float(balanced_accuracy_score(truth, predicted))
        if metric in ("precision", "recall", "macro_f1"):
            precision, recall, f1, _ = precision_recall_fscore_support(
                truth, predicted, average="macro", zero_division=0,
                labels=list(classes),
            )
            return float({"precision": precision, "recall": recall, "macro_f1": f1}[metric])
        matrix = _probability_matrix(rows, classes)
        if matrix is None:
            return None
        if metric == "brier":
            result = ev._brier(truth, matrix, tuple(classes))
            return float(result["value"]) if result.get("value") is not None else None
        if metric == "log_loss":
            present = set(truth)
            if len({_label_key(item) for item in classes} & present) != len(present):
                return None
            return float(log_loss(truth, matrix, labels=list(classes)))
        if metric == "roc_auc":
            result = ev._roc_auc(truth, matrix, tuple(classes))
            return float(result["value"]) if result.get("value") is not None else None
    except (ValueError, TypeError, IndexError):
        return None
    return None


def ordered_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Chronological view used by every block-based procedure."""

    return sorted(
        (dict(row) for row in rows),
        key=lambda row: str(row.get("timestamp") or ""),
    )


def contiguous_segments(
    rows: Sequence[Mapping[str, Any]],
    *,
    gap_factor: float = GAP_FACTOR,
    respect_folds: bool = True,
) -> dict[str, Any]:  # values are heterogeneous: segments, counts, cadence
    """Split the chronological series where a block must not cross a boundary.

    Boundaries are time discontinuities (gaps larger than ``gap_factor`` times
    the median cadence) and fold-id changes.  Returned ranges are half-open
    indices into the chronologically ordered series.
    """

    ordered = ordered_rows(rows)
    n = len(ordered)
    if n == 0:
        return {"segments": [], "n_discontinuities": 0, "median_seconds": None}
    stamps = [pd_timestamp(row.get("timestamp")) for row in ordered]
    separations = [
        float((stamps[index] - stamps[index - 1]).total_seconds())
        for index in range(1, n)
        if stamps[index] is not None and stamps[index - 1] is not None
        and stamps[index] > stamps[index - 1]
    ]
    median = float(np.median(separations)) if separations else None
    segments: list[tuple[int, int]] = []
    discontinuities = 0
    start = 0
    previous_fold = ordered[0].get("fold_id")
    for index in range(1, n):
        gap = None
        if stamps[index] is not None and stamps[index - 1] is not None:
            gap = float((stamps[index] - stamps[index - 1]).total_seconds())
        discontinuous = (
            median is not None and gap is not None
            and gap > float(gap_factor) * median
        )
        fold_change = bool(
            respect_folds and ordered[index].get("fold_id") != previous_fold
        )
        if discontinuous or fold_change:
            segments.append((start, index))
            start = index
            if discontinuous:
                discontinuities += 1
        previous_fold = ordered[index].get("fold_id")
    segments.append((start, n))
    return {
        "segments": segments,
        "n_discontinuities": discontinuities,
        "median_seconds": median,
    }


def _bootstrap_indices(
    n: int, *, method: str, block_length: int,
    replicas: int, seed: int, segments: Sequence[tuple[int, int]] | None = None,
) -> list[np.ndarray]:
    """Draw block indices that keep internal order and never cross boundaries."""

    rng = np.random.default_rng(seed)
    length = max(1, min(int(block_length), n))
    result: list[np.ndarray] = []
    if method == "iid":
        for _ in range(int(replicas)):
            result.append(rng.integers(0, n, size=n))
        return result
    ranges = [
        (int(start), int(end)) for start, end in (segments or [(0, n)])
        if int(end) - int(start) >= length
    ]
    if not ranges:
        return []
    blocks = int(np.ceil(n / length))
    for _ in range(int(replicas)):
        indices: list[int] = []
        for _ in range(blocks):
            start, end = ranges[int(rng.integers(len(ranges)))]
            position = int(rng.integers(start, end - length + 1))
            indices.extend(range(position, position + length))
        result.append(np.asarray(indices[:n], dtype=int))
    return result


def estimate_interval(
    rows: Sequence[Mapping[str, Any]],
    *,
    metric: str,
    classes: Sequence[Any],
    block_length: int | None = None,
    replicas: int = DEFAULT_REPLICAS,
    confidence: float = DEFAULT_CONFIDENCE,
    seed: int = 0,
    method: str = "block",
) -> dict[str, Any]:
    """Percentile confidence interval from a temporal-block bootstrap."""

    if method not in ("block", "iid"):
        return _status(f"método bootstrap desconocido: {method}")
    if not 0.0 < float(confidence) < 1.0:
        return _status("nivel de confianza fuera de (0, 1)")
    ordered = ordered_rows(rows)
    n = len(ordered)
    point = metric_value(ordered, metric=metric, classes=classes)
    if point is None:
        return _status(f"{metric} no calculable sobre la muestra verificada")
    if n < MIN_SAMPLES:
        return _status(f"muestra insuficiente ({n} < {MIN_SAMPLES})")
    horizon = _infer_horizon(ordered)
    length = int(block_length) if block_length is not None else max(2 * horizon, 10)
    length = max(2, min(length, max(2, n // 2)))

    boundaries: dict[str, Any] = contiguous_segments(ordered) if method == "block" else {
        "segments": [(0, n)], "n_discontinuities": 0, "median_seconds": None,
    }
    segments = [tuple(item) for item in boundaries["segments"]]
    usable = [segment for segment in segments if segment[1] - segment[0] >= length]
    if method == "block" and not usable:
        return _status(
            f"ningún segmento continuo admite bloques de {length} observaciones"
        )

    discarded: dict[str, int] = {}
    values: list[float] = []
    for indices in _bootstrap_indices(
        n, method=method, block_length=length, replicas=replicas, seed=seed,
        segments=segments,
    ):
        sample = [ordered[int(index)] for index in indices]
        value = metric_value(sample, metric=metric, classes=classes)
        if value is None or not np.isfinite(value):
            key = "réplica sin clases suficientes, segmentos o métrica no definida"
            discarded[key] = discarded.get(key, 0) + 1
            continue
        values.append(float(value))
    if len(values) < max(20, int(replicas * 0.5)):
        return _status(
            f"réplicas válidas insuficientes ({len(values)}/{replicas})"
        )

    lower = float(np.percentile(values, 100 * (1 - confidence) / 2))
    upper = float(np.percentile(values, 100 * (1 + confidence) / 2))
    return {
        "status": "ESTIMATED",
        "metric": metric,
        "method": "block_bootstrap" if method == "block" else "iid_bootstrap_diagnostic",
        "primary": method == "block",
        "point_estimate": float(point),
        "confidence_interval": [lower, upper],
        "confidence_level": float(confidence),
        "alpha": float(1 - confidence),
        "replicas": int(replicas),
        "valid_replicas": len(values),
        "block_length": length if method == "block" else None,
        "seed": int(seed),
        "n_observations": n,
        "n_segments": len(segments),
        "n_usable_segments": len(usable),
        "n_discontinuities": int(boundaries["n_discontinuities"]),
        "discarded_replicas": discarded,
        "note": (
            "Los bloques conservan el orden interno y no cruzan discontinuidades ni "
            "cambios de fold. El bootstrap IID es diagnóstico y no se usa como método principal."
        ),
    }


def _infer_horizon(rows: Sequence[Mapping[str, Any]]) -> int:
    values = [
        int(row["horizon"]) for row in rows
        if isinstance(row.get("horizon"), int) and int(row["horizon"]) > 0
    ]
    return max(values) if values else 1


def candidate_block_lengths(
    rows: Sequence[Mapping[str, Any]],
    *,
    rho: float | None = None,
    maximum: int | None = None,
) -> dict[str, Any]:
    """Justified block lengths: label horizon and serial-correlation decay."""

    n = len(rows)
    ceiling = min(maximum or max(2, n // 2), max(2, n // 2))
    horizon = _infer_horizon(rows)
    justified: dict[str, int] = {
        "horizon": max(2, horizon),
        "twice_horizon": max(2, 2 * horizon),
    }
    if rho is not None and 0 < rho < 1:
        # Correlation time 1/(1-rho) rounded to a whole number of bars.
        justified["correlation_time"] = max(2, round(1 / (1 - rho)))
    lengths = sorted({min(value, ceiling) for value in justified.values()})
    return {
        "status": "ESTIMATED" if lengths else NOT_AVAILABLE,
        "lengths": lengths,
        "justification": justified,
        "ceiling": ceiling,
        "reason": None if lengths else "sin longitudes defendibles para la muestra",
    }


def block_length_sensitivity(
    rows: Sequence[Mapping[str, Any]],
    *,
    metric: str,
    classes: Sequence[Any],
    lengths: Sequence[int],
    replicas: int,
    confidence: float,
    seed: int,
) -> dict[str, Any]:
    """Check whether conclusions survive alternative defensible block lengths."""

    results: dict[str, Any] = {}
    for length in lengths:
        interval = estimate_interval(
            rows, metric=metric, classes=classes, block_length=int(length),
            replicas=replicas, confidence=confidence, seed=seed, method="block",
        )
        if interval.get("status") != "ESTIMATED":
            results[str(length)] = {
                "block_length": int(length), "status": interval["status"],
                "reason": interval.get("reason"),
            }
            continue
        lower, upper = interval["confidence_interval"]
        results[str(length)] = {
            "block_length": int(length),
            "status": "ESTIMATED",
            "confidence_interval": interval["confidence_interval"],
            "width": float(upper - lower),
            "sign": "positive" if lower > 0 else "negative" if upper < 0 else "crosses_zero",
        }
    widths = [
        item["width"] for item in results.values() if item.get("status") == "ESTIMATED"
    ]
    signs = {
        item["sign"] for item in results.values() if item.get("status") == "ESTIMATED"
    }
    ratio = float(max(widths) / min(widths)) if widths and min(widths) > 0 else None
    return {
        "status": "ANALYZED" if widths else NOT_AVAILABLE,
        "metric": metric,
        "results": results,
        "width_ratio": ratio,
        "signs": sorted(signs),
        "conclusion_changes": bool(len(signs) > 1),
        "substantial_width_change": bool(ratio is not None and ratio > 1.5),
        "note": (
            "La sensibilidad se evalúa solo con longitudes justificadas por horizonte "
            "y desintegración de la autocorrelación; no se elige la más favorable."
        ),
    }


# ---------------------------------------------------------------------------
# Dependence diagnostics
# ---------------------------------------------------------------------------


def _autocorrelation(values: Any, lag: int = 1) -> float | None:
    series = np.asarray(values, dtype=float)
    if len(series) <= lag + 2 or not np.isfinite(series).all():
        return None
    if np.allclose(series, series[0]):
        return None
    first = series[:-lag]
    second = series[lag:]
    denominator = np.std(first) * np.std(second)
    if denominator == 0:
        return None
    value = float(np.corrcoef(first, second)[0, 1])
    return value if np.isfinite(value) else None


def effective_sample_size(
    values: Sequence[float],
    *,
    max_lag: int = 1,
    timestamps: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """AR(1) effective n for the *mean correctness* only.

    The variance-inflation factor ``(1+rho)/(1-rho)`` is the AR(1) result for a
    sample mean.  It does not transfer to F1, Brier, log loss or ROC-AUC, which
    are nonlinear functions of the joint label/probability distribution.
    """

    series = np.asarray(values, dtype=float)
    n = len(series)
    scope = {
        "applicable_metrics": list(NEFF_APPLICABLE_METRICS),
        "not_applicable_metrics": [
            metric for metric in VALID_METRICS if metric not in NEFF_APPLICABLE_METRICS
        ],
        "scope": "solo la media de la serie de aciertos (accuracy)",
        "formula": "n * (1 - rho) / (1 + rho)",
        "universal": False,
    }
    if n < MIN_SAMPLES:
        return {**_status(f"muestra insuficiente para estimar n_eff ({n} < {MIN_SAMPLES})"), **scope}
    if np.allclose(series, series[0]):
        return {**_status("serie constante; autocorrelación no definida"), **scope}
    if timestamps is not None and len(list(timestamps)) == n:
        gaps = contiguous_segments(
            [{"timestamp": value} for value in timestamps], respect_folds=False
        )
        if gaps["n_discontinuities"] > 0:
            return {
                **_status("serie temporal irregular/discontinua; n_eff no defendible"),
                **scope,
            }
    rho = _autocorrelation(series, lag=max_lag)
    if rho is None:
        return {**_status("autocorrelación no estimable"), **scope}
    if rho <= 0 or rho >= 0.95:
        return {
            **_status(f"supuesto AR(1) no defendible con rho={rho:.3f}; n_eff no estimado"),
            **scope,
        }
    estimate = float(n * (1 - rho) / (1 + rho))
    return {
        "status": "ESTIMATED",
        "effective_n": min(float(n), max(1.0, estimate)),
        "raw_n": n,
        "lag": max_lag,
        "autocorrelation": float(rho),
        "assumptions": (
            "Se supone una serie de aciertos estacionaria con correlación AR(1) "
            "y cadencia regular; no se valida un modelo autorregresivo completo. "
            "No se extrapola a F1, Brier, log loss ni ROC-AUC."
        ),
        **scope,
    }


def analyze_dependence(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Diagnose serial dependence without assuming independent observations."""

    if not rows:
        return _status("sin observaciones verificadas")
    ordered = sorted(rows, key=lambda row: str(row.get("timestamp") or ""))
    timestamps = [str(row.get("timestamp")) for row in ordered if row.get("timestamp")]
    stamps = [pd_timestamp(value) for value in timestamps]
    stamps = [stamp for stamp in stamps if stamp is not None]

    correctness = [
        1.0 if _label_key(row.get("true_label")) == _label_key(row.get("predicted_label")) else 0.0
        for row in ordered
    ]
    brier_values = []
    for row in ordered:
        matrix = _probability_matrix([row], (row.get("classes") or ()) or _classes_of(row))
        value = None
        if matrix is not None and matrix.size:
            value = ev._brier(
                [_label_key(row.get("true_label"))], matrix,
                tuple(_classes_of(row)),
            )
        brier_values.append(float(value["value"]) if value and value.get("value") is not None else 0.0)

    rho_outcome = _autocorrelation(correctness)
    rho_error = _autocorrelation(brier_values)

    bar = infer_bar_duration(stamps) if len(stamps) >= 3 else None
    horizon = _infer_horizon(ordered)
    overlapping = 0
    if bar is not None and bar > pd_timedelta_zero() and horizon > 1:
        width = horizon * bar
        for index in range(len(stamps)):
            for other in range(index + 1, len(stamps)):
                if stamps[other] - stamps[index] < width:
                    overlapping += 1
    total_pairs = len(stamps) * (len(stamps) - 1) // 2
    overlap_fraction = float(overlapping / total_pairs) if total_pairs else None

    separations = [
        float((stamps[index + 1] - stamps[index]).total_seconds())
        for index in range(len(stamps) - 1)
    ]
    folds: dict[str, list[Any]] = {}
    for row in ordered:
        if row.get("fold_id"):
            folds.setdefault(str(row["fold_id"]), []).append(row.get("timestamp"))
    overlapping_folds = 0
    fold_ranges = []
    for values in folds.values():
        fold_stamps = [pd_timestamp(value) for value in values if value]
        fold_stamps = [stamp for stamp in fold_stamps if stamp is not None]
        if fold_stamps:
            fold_ranges.append((min(fold_stamps), max(fold_stamps)))
    for index in range(len(fold_ranges)):
        for other in range(index + 1, len(fold_ranges)):
            if fold_ranges[index][0] <= fold_ranges[other][1] \
                    and fold_ranges[other][0] <= fold_ranges[index][1]:
                overlapping_folds += 1

    periods = [str(value)[:7] for value in timestamps]
    concentration = max(
        (periods.count(period) / len(periods) for period in set(periods)),
        default=None,
    )
    median_separation = float(np.median(separations)) if separations else None
    discontinuities = sum(
        1 for value in separations
        if median_separation is not None and value > GAP_FACTOR * median_separation
    )
    if rho_outcome is None or rho_error is None or discontinuities or not folds:
        dependence_structure = "LIMITED"
    else:
        dependence_structure = "IDENTIFIED"
    return {
        "status": "ANALYZED",
        "n_observations": len(ordered),
        "autocorrelation_outcomes": (
            {"status": "ESTIMATED", "lag": 1, "value": rho_outcome}
            if rho_outcome is not None
            else _status("autocorrelación de resultados no estimable")
        ),
        "autocorrelation_errors": (
            {"status": "ESTIMATED", "lag": 1, "value": rho_error}
            if rho_error is not None
            else _status("autocorrelación de errores no estimable")
        ),
        "horizon_overlap": {
            "status": "ESTIMATED" if overlap_fraction is not None else NOT_AVAILABLE,
            "horizon": horizon,
            "overlapping_pairs": overlapping,
            "total_pairs": total_pairs,
            "fraction": overlap_fraction,
            "reason": None if overlap_fraction is not None else "cadencia de barras no inferible",
        },
        "temporal_separation": {
            "status": "ESTIMATED" if separations else NOT_AVAILABLE,
            "median_seconds": float(np.median(separations)) if separations else None,
            "min_seconds": float(np.min(separations)) if separations else None,
        },
        "fold_dependence": {
            "status": "ESTIMATED" if folds else NOT_AVAILABLE,
            "n_folds": len(folds),
            "n_observations_in_folds": sum(len(items) for items in folds.values()),
            "overlapping_fold_ranges": overlapping_folds,
            "note": "El número de folds nunca se usa como número de observaciones independientes.",
        },
        "period_concentration": {
            "status": "ESTIMATED" if concentration is not None else NOT_AVAILABLE,
            "max_share": float(concentration) if concentration is not None else None,
        },
        "discontinuities": {
            "status": "ESTIMATED" if separations else NOT_AVAILABLE,
            "n_gaps": int(discontinuities),
            "median_seconds": median_separation,
            "max_seconds": float(np.max(separations)) if separations else None,
        },
        "dependence_structure": dependence_structure,
        "effective_sample_size": effective_sample_size(
            correctness, timestamps=timestamps
        ),
        "note": (
            "El solapamiento de horizontes es solo una de varias fuentes de "
            "dependencia; no constituye una estimación completa de la misma."
        ),
    }


def _classes_of(row: Mapping[str, Any]) -> tuple[Any, ...]:
    probabilities = row.get("base_probabilities") or {}
    return tuple(sorted({_label_key(key) for key in probabilities}, key=str))


def pd_timestamp(value: Any) -> Any:
    import pandas as pd

    try:
        stamp = pd.Timestamp(str(value))
    except (TypeError, ValueError):
        return None
    return None if pd.isna(stamp) else stamp


def pd_timedelta_zero() -> Any:
    import pandas as pd

    return pd.Timedelta(0)


# ---------------------------------------------------------------------------
# Paired model comparisons
# ---------------------------------------------------------------------------


def _VERIFIED(row: Mapping[str, Any]) -> bool:
    return (
        row.get("evidence_status") == "OBSERVED"
        and row.get("temporal_validation_status") == "VERIFIED"
        and row.get("timestamp") is not None
    )


def _paired_rows(
    left: Sequence[Mapping[str, Any]], right: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Align by exact timestamp, rejecting duplicates and non-VERIFIED rows."""

    def by_time(rows: Sequence[Mapping[str, Any]]) -> tuple[dict[str, dict[str, Any]], int]:
        counts: dict[str, int] = {}
        for row in rows:
            if row.get("timestamp") is not None:
                key = str(row["timestamp"])
                counts[key] = counts.get(key, 0) + 1
        duplicates = sorted(key for key, value in counts.items() if value > 1)
        valid = {
            str(row["timestamp"]): dict(row) for row in rows if _VERIFIED(row)
        }
        return valid, len(duplicates)

    left_valid, left_duplicates = by_time(left)
    right_valid, right_duplicates = by_time(right)
    diagnostics = {
        "n_left": len(left), "n_right": len(right),
        "n_left_verified": len(left_valid), "n_right_verified": len(right_valid),
        "n_left_unverified": len(left) - len(left_valid),
        "n_right_unverified": len(right) - len(right_valid),
        "n_left_duplicates": left_duplicates,
        "n_right_duplicates": right_duplicates,
        "n_missing_in_right": len(set(left_valid) - set(right_valid)),
        "n_missing_in_left": len(set(right_valid) - set(left_valid)),
    }
    shared = sorted(set(left_valid) & set(right_valid))
    return {
        "status": "ALIGNED",
        "left": [left_valid[key] for key in shared],
        "right": [right_valid[key] for key in shared],
        "diagnostics": diagnostics,
    }


def compare_paired(
    left_evaluation: Mapping[str, Any],
    right_evaluation: Mapping[str, Any],
    *,
    left_rows: Sequence[Mapping[str, Any]],
    right_rows: Sequence[Mapping[str, Any]],
    metric: str,
    block_length: int | None = None,
    replicas: int = DEFAULT_REPLICAS,
    confidence: float = DEFAULT_CONFIDENCE,
    alpha: float | None = None,
    seed: int = 0,
    n_comparisons: int = 1,
) -> dict[str, Any]:
    """Paired block-bootstrap comparison with Bonferroni-adjusted decisions."""

    if alpha is not None:
        confidence = 1 - float(alpha)
    if not 0.0 < float(confidence) < 1.0:
        return {"status": NOT_AVAILABLE, "metric": metric, "reason": "alfa/confianza inválida"}
    comparability = ev.comparability(left_evaluation, right_evaluation)
    if comparability["status"] != "COMPARABLE":
        return {
            "status": NOT_COMPARABLE,
            "metric": metric,
            "reasons": comparability["reasons"],
        }
    aligned = _paired_rows(left_rows, right_rows)
    diagnostics = aligned["diagnostics"]
    if diagnostics["n_left_duplicates"] or diagnostics["n_right_duplicates"]:
        return {
            "status": NOT_AVAILABLE,
            "metric": metric,
            "reason": "timestamps duplicados impiden una alineación pareada inequívoca",
            "diagnostics": diagnostics,
        }
    left_paired: list[dict[str, Any]] = aligned["left"]
    right_paired: list[dict[str, Any]] = aligned["right"]
    if len(left_paired) < MIN_SAMPLES:
        return {
            "status": NOT_AVAILABLE,
            "metric": metric,
            "reason": f"observaciones pareadas insuficientes ({len(left_paired)})",
            "diagnostics": diagnostics,
        }
    left_horizon = _infer_horizon(left_paired)
    right_horizon = _infer_horizon(right_paired)
    if left_horizon != right_horizon:
        return {
            "status": NOT_COMPARABLE,
            "metric": metric,
            "reasons": [f"horizonte distinto: {left_horizon} vs {right_horizon}"],
            "diagnostics": diagnostics,
        }
    left_classes = {_label_key(value) for value in left_evaluation.get("classes") or ()}
    right_classes = {_label_key(value) for value in right_evaluation.get("classes") or ()}
    if left_classes != right_classes:
        return {
            "status": NOT_COMPARABLE,
            "metric": metric,
            "reasons": ["clases incompatibles entre modelos"],
            "diagnostics": diagnostics,
        }
    classes = tuple(left_evaluation.get("classes") or ())
    left_point = metric_value(left_paired, metric=metric, classes=classes)
    right_point = metric_value(right_paired, metric=metric, classes=classes)
    if left_point is None or right_point is None:
        return {
            "status": NOT_AVAILABLE,
            "metric": metric,
            "reason": "métrica no calculable en alguna de las muestras pareadas",
            "diagnostics": diagnostics,
        }

    comparisons = max(1, int(n_comparisons))
    alpha_value = float(1 - confidence)
    adjusted_alpha = alpha_value / comparisons
    adjusted = 1 - adjusted_alpha
    boundaries = contiguous_segments(left_paired)
    segments = [tuple(item) for item in boundaries["segments"]]
    horizon = max(left_horizon, right_horizon)
    length = int(block_length) if block_length is not None else max(2 * horizon, 10)
    length = max(2, min(length, max(2, len(left_paired) // 2)))
    usable = [item for item in segments if item[1] - item[0] >= length]
    if not usable:
        return {
            "status": NOT_AVAILABLE,
            "metric": metric,
            "reason": f"ningún segmento admite bloques de {length}",
            "diagnostics": diagnostics,
        }
    # One index draw applied to BOTH models: identical blocks by construction.
    indices_draw = _bootstrap_indices(
        len(left_paired), method="block", block_length=length,
        replicas=replicas, seed=seed, segments=segments,
    )
    differences: list[float] = []
    discarded = 0
    for indices in indices_draw:
        left_value = metric_value(
            [left_paired[int(index)] for index in indices], metric=metric, classes=classes
        )
        right_value = metric_value(
            [right_paired[int(index)] for index in indices], metric=metric, classes=classes
        )
        if left_value is None or right_value is None:
            discarded += 1
            continue
        differences.append(float(left_value - right_value))
    if len(differences) < max(20, int(replicas * 0.5)):
        return {
            "status": NOT_AVAILABLE,
            "metric": metric,
            "reason": f"réplicas pareadas válidas insuficientes ({len(differences)})",
            "diagnostics": diagnostics,
        }

    adjusted_interval = [
        float(np.percentile(differences, 100 * adjusted_alpha / 2)),
        float(np.percentile(differences, 100 * (1 - adjusted_alpha / 2))),
    ]
    lower, upper = adjusted_interval
    point_difference = float(left_point - right_point)
    if lower > 0:
        outcome = FAVORABLE_EVIDENCE if metric in HIGHER_IS_BETTER else UNFAVORABLE_EVIDENCE
    elif upper < 0:
        outcome = UNFAVORABLE_EVIDENCE if metric in HIGHER_IS_BETTER else FAVORABLE_EVIDENCE
    else:
        outcome = NO_CLEAR_DIFFERENCE
    return {
        "status": outcome,
        "metric": metric,
        "direction": "left_minus_right",
        "point_difference": point_difference,
        "confidence_interval": adjusted_interval,
        "individual_confidence_level": float(confidence),
        "adjusted_confidence_level": float(adjusted),
        "confidence_level": float(confidence),
        "alpha": alpha_value,
        "adjusted_alpha": adjusted_alpha,
        "multiple_comparison_correction": "bonferroni",
        "n_comparisons": comparisons,
        "decision_uses_adjusted_interval": True,
        "interval_kind": "simultaneous_bonferroni",
        "method": "paired_block_bootstrap",
        "block_length": length,
        "replicas": int(replicas),
        "valid_replicas": len(differences),
        "discarded_replicas": discarded,
        "seed": int(seed),
        "n_paired_observations": len(left_paired),
        "n_segments": len(segments),
        "n_discontinuities": int(boundaries["n_discontinuities"]),
        "diagnostics": diagnostics,
        "note": (
            "La decisión usa el intervalo simultáneo ajustado, no el individual. "
            "El estado describe evidencia estadística pareada, no rentabilidad."
        ),
    }


# ---------------------------------------------------------------------------
# Bias controls and orchestration
# ---------------------------------------------------------------------------


def bias_controls(
    *, n_comparisons: int, coverage: float,
    dependence: Mapping[str, Any], comparable_pairs: int,
) -> dict[str, Any]:
    overlap = dependence.get("horizon_overlap", {})
    return {
        "selection_after_results": {
            "status": "NOT_VERIFIABLE",
            "reason": "el historial experimental no permite demostrar ausencia de selección",
        },
        "multiple_tests": {
            "status": "DETECTED" if n_comparisons > 1 else "NOT_APPLICABLE",
            "n": int(n_comparisons),
            "method": "bonferroni" if n_comparisons > 1 else None,
        },
        "sample_reuse": {
            "status": "DETECTED" if n_comparisons > 1 else "NOT_APPLICABLE",
            "reason": "las mismas observaciones intervienen en varias comparaciones",
        },
        "favorable_period_selection": {
            "status": "NOT_VERIFIABLE",
            "reason": "sin registro de decisiones de selección de periodos",
        },
        "horizon_overlap": {
            "status": (
                "DETECTED" if overlap.get("fraction")
                and float(overlap["fraction"]) > 0 else "NOT_DETECTED"
            ),
            "fraction": overlap.get("fraction"),
        },
        "unpaired_comparisons": {
            "status": "DETECTED" if comparable_pairs == 0 and n_comparisons else "NOT_DETECTED",
            "n_comparable_pairs": int(comparable_pairs),
        },
        "low_verified_coverage": {
            "status": "DETECTED" if float(coverage) < 0.8 else "NOT_DETECTED",
            "coverage": float(coverage),
        },
        "note": (
            "La documentación de sesgos no implica que se hayan eliminado."
        ),
    }


def build_reliability(
    evaluation: Mapping[str, Any],
    *,
    observations: Sequence[Mapping[str, Any]],
    metrics: Sequence[str] = VALID_METRICS,
    block_length: int | None = None,
    replicas: int = DEFAULT_REPLICAS,
    confidence: float = DEFAULT_CONFIDENCE,
    alpha: float | None = None,
    seed: int = 0,
    comparisons: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build an SR1 record from one EV1 evaluation and its VERIFIED series."""

    if alpha is not None:
        confidence = 1 - float(alpha)
    rows = [
        dict(row) for row in observations
        if row.get("evidence_status") == "OBSERVED"
        and row.get("temporal_validation_status") == "VERIFIED"
    ]
    excluded_items = [
        {
            "observation_index": row.get("observation_index", position),
            "status": row.get("temporal_validation_status") or "NOT_VERIFIABLE",
        }
        for position, row in enumerate(observations)
        if row not in rows
    ]
    classified = {
        "excluded": excluded_items,
        "counts": {
            "VERIFIED": len(rows),
            "NOT_VERIFIABLE": len(excluded_items),
        },
    }
    classes = tuple(evaluation.get("classes") or ())
    intervals: dict[str, Any] = {}
    for metric in metrics:
        if metric not in VALID_METRICS:
            intervals[metric] = _status(f"métrica no soportada: {metric}")
            continue
        intervals[metric] = estimate_interval(
            rows, metric=metric, classes=classes, block_length=block_length,
            replicas=replicas, confidence=confidence, seed=seed, method="block",
        )
    diagnostic_intervals: dict[str, Any] = {}
    primary = next(
        (metric for metric in metrics if intervals.get(metric, {}).get("status") == "ESTIMATED"),
        None,
    )
    if primary:
        diagnostic_intervals[primary] = estimate_interval(
            rows, metric=primary, classes=classes, block_length=block_length,
            replicas=replicas, confidence=confidence, seed=seed, method="iid",
        )

    dependence = analyze_dependence(rows)
    rho_outcome = dependence.get("autocorrelation_outcomes", {}).get("value")
    lengths = candidate_block_lengths(rows, rho=rho_outcome)
    sensitivity = (
        block_length_sensitivity(
            rows, metric=primary, classes=classes, lengths=lengths["lengths"],
            replicas=replicas, confidence=confidence, seed=seed,
        )
        if primary else _status("sin métrica principal estimable para sensibilidad")
    )
    comparison_list = [dict(item) for item in (comparisons or [])]
    coverage = float((evaluation.get("evidence") or {}).get("coverage") or 0.0)
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "source_evaluation_ids": [evaluation.get("evaluation_id")],
        "dataset_hash": evaluation.get("dataset_hash"),
        "target_hash": evaluation.get("target_hash"),
        "horizon": evaluation.get("horizon"),
        "metrics_evaluated": list(metrics),
        "method": {
            "primary": "temporal_block_bootstrap",
            "diagnostic": "iid_bootstrap",
            "interval": "percentile",
            "multiple_comparison_correction": "bonferroni",
            "boundaries": "timestamp_gaps_and_folds",
            "paired_blocks": "shared_indices",
        },
        "parameters": {
            "block_length": block_length,
            "candidate_block_lengths": lengths["lengths"],
            "replicas": int(replicas),
            "confidence": float(confidence),
            "alpha": float(1 - confidence),
            "seed": int(seed),
            "gap_factor": GAP_FACTOR,
            "respect_folds": True,
            "sensitivity": bool(primary),
        },
        "n_observations": len(rows),
        "observation_ids": [
            {
                "timestamp": row.get("timestamp"),
                "observation_index": row.get("observation_index"),
                "fold_id": row.get("fold_id"),
                "sha256": content_sha256({
                    "timestamp": row.get("timestamp"),
                    "observation_index": row.get("observation_index"),
                    "model_id": row.get("model_id"),
                }),
            }
            for row in rows
        ],
        "excluded_observations": {
            "counts": classified["counts"],
            "items": classified["excluded"],
        },
        "effective_sample_size": dependence.get("effective_sample_size"),
        "intervals": intervals,
        "iid_diagnostic": diagnostic_intervals,
        "block_length_sensitivity": sensitivity,
        "dependence": dependence,
        "comparisons": comparison_list,
        "bias_controls": bias_controls(
            n_comparisons=len(comparison_list), coverage=coverage,
            dependence=dependence,
            comparable_pairs=sum(
                1 for item in comparison_list if item.get("status") != NOT_COMPARABLE
            ),
        ),
        "verified_coverage": coverage,
        "identity": statistical_reliability_identity(),
        "limitations": (
            "El bootstrap por bloques preserva parte de la dependencia serial, no toda.",
            ("n_eff se deriva de la serie de aciertos bajo AR(1): aplica solo a accuracy, "
             "no a F1, Brier, log loss ni ROC-AUC."),
            "La longitud de bloque no es óptima universalmente; se informa sensibilidad.",
            "Los intervalos y estados describen evidencia estadística, no rentabilidad.",
            "No se declara superioridad si el intervalo simultáneo ajustado cruza cero.",
        ),
        "note": "Módulo consumidor: no entrena, no predice y no modifica EV1 ni evidencias previas.",
    }
    digest = content_sha256({
        "source_evaluation_ids": record["source_evaluation_ids"],
        "metrics": list(metrics),
        "parameters": record["parameters"],
        "n_observations": len(rows),
        "observation_ids": record["observation_ids"],
        "intervals": intervals,
    })
    record["reliability_id"] = RECORD_PREFIX + digest[:16]
    record["result_sha256"] = content_sha256(record)
    return record


def reliability_root() -> Path:
    explicit = os.environ.get("TRADINGAI_STATISTICAL_RELIABILITY_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "statistical_reliability").resolve()


class StatisticalReliabilityStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else reliability_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("reliability root must be a directory")

    def _path(self, record_id: str) -> Path:
        if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
            raise ValueError("invalid reliability id")
        path = (self.root / f"{record_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("reliability path escapes the store root")
        return path

    def save(self, record: Mapping[str, Any]) -> Path:
        content = _jsonable(dict(record))
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["reliability_id"]))
        if path.exists():
            raise DuplicateReliabilityError(f"reliability record already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_sr1_", suffix=".json", delete=False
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
            raise CorruptReliabilityError(f"unreadable reliability record: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") not in COMPATIBLE_SCHEMA_VERSIONS:
            raise CorruptReliabilityError("unsupported reliability schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "reliability_id" not in content:
            raise CorruptReliabilityError("missing reliability content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptReliabilityError("content hash mismatch")
        return payload

    def load(self, record_id: str) -> dict[str, Any]:
        path = self._path(record_id)
        if not path.exists():
            raise ReliabilityError(f"reliability record not found: {record_id}")
        return self._load(path)

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def statistical_reliability_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "reliability_version": RELIABILITY_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "compatible_schema_versions": list(COMPATIBLE_SCHEMA_VERSIONS),
        "effective_sample_size_applies_to": list(NEFF_APPLICABLE_METRICS),
        "metrics": list(VALID_METRICS),
        "evidence_statuses": list(VALID_EVIDENCE_STATUSES),
        "comparison_statuses": [
            FAVORABLE_EVIDENCE, NO_CLEAR_DIFFERENCE, UNFAVORABLE_EVIDENCE,
            NOT_COMPARABLE, NOT_AVAILABLE,
        ],
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
