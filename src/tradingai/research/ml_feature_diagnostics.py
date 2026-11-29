"""Quantitative diagnostics for R1 feature profiles.

Descriptive only: it never trains, predicts, recalibrates or declares
predictive capacity.  Every statistic is computed from already-built feature
frames, using chronological segments and aligned observations only.  NaNs are
counted, never filled; observations are never silently dropped from the counts.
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

from tradingai.research import ml_feature_engineering as fe
from tradingai.research.ml_feature_engineering import canonical_bytes, content_sha256
from tradingai.research.runner import code_identity

DIAGNOSTICS_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "FD1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

VALID = "VALID"
WARNING = "WARNING"
INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
NOT_VERIFIABLE = "NOT_VERIFIABLE"
NOT_AVAILABLE = "NOT_AVAILABLE"
INVALID = "INVALID"
VALID_STATUSES = (VALID, WARNING, INSUFFICIENT_DATA, NOT_VERIFIABLE)

DEFAULT_THRESHOLDS: dict[str, Any] = {
    "min_coverage": 0.80,
    "min_valid_observations": 30,
    "near_zero_variance": 1e-8,
    "correlation_warning": 0.95,
    "correlation_high": 0.98,
    "psi_warning": 0.10,
    "psi_high": 0.25,
    "mean_shift_warning": 0.50,
    "min_segment_observations": 30,
    "n_segments": 4,
    "psi_bins": 10,
}


class FeatureDiagnosticsError(Exception):
    """Base error for feature diagnostics."""


class DuplicateDiagnosticsError(FeatureDiagnosticsError):
    """Raised when a diagnostics record already exists."""


class CorruptDiagnosticsError(FeatureDiagnosticsError):
    """Raised when a stored diagnostics record fails validation."""


def _status(status: str, reason: str | None = None) -> dict[str, Any]:
    return {"status": status, "reason": reason}


def _finite_values(series: pd.Series) -> np.ndarray:
    numeric = pd.to_numeric(series, errors="coerce")
    array = np.asarray(numeric.to_numpy(dtype=float, na_value=np.nan), dtype=float)
    return array[np.isfinite(array)]


# ---------------------------------------------------------------------------
# Per-feature descriptive statistics
# ---------------------------------------------------------------------------


def describe_feature(
    series: pd.Series,
    *,
    thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Descriptive statistics without replacing NaNs or dropping rows silently."""

    params = dict(thresholds or DEFAULT_THRESHOLDS)
    numeric = pd.to_numeric(series, errors="coerce")
    array = np.asarray(numeric.to_numpy(dtype=float, na_value=np.nan), dtype=float)
    n_total = int(array.size)
    n_inf = int(np.isinf(array).sum())
    n_nan = int(pd.isna(numeric).sum())
    finite = array[np.isfinite(array)]
    n_valid = int(finite.size)
    coverage = float(n_valid / n_total) if n_total else 0.0

    result: dict[str, Any] = {
        "n_total": n_total,
        "n_valid": n_valid,
        "n_nan": n_nan,
        "n_inf": n_inf,
        "coverage": coverage,
    }
    if n_valid == 0:
        result.update(_status(INSUFFICIENT_DATA, "sin valores finitos"))
        return result

    percentiles = np.percentile(finite, [5, 25, 50, 75, 95])
    variance = float(np.var(finite, ddof=0))
    n_unique = int(np.unique(finite).size)
    near_zero = bool(
        variance < float(params["near_zero_variance"]) or n_unique <= 1
    )
    result.update({
        "mean": float(np.mean(finite)),
        "std": float(np.std(finite, ddof=0)),
        "min": float(np.min(finite)),
        "max": float(np.max(finite)),
        "median": float(percentiles[2]),
        "p5": float(percentiles[0]), "p25": float(percentiles[1]),
        "p75": float(percentiles[3]), "p95": float(percentiles[4]),
        "variance": variance,
        "n_unique": n_unique,
        "near_zero_variance": near_zero,
    })
    if n_valid < int(params["min_valid_observations"]):
        result.update(_status(
            INSUFFICIENT_DATA,
            f"{n_valid} valores válidos < {params['min_valid_observations']}",
        ))
    elif near_zero:
        result.update(_status(WARNING, "varianza nula o casi nula"))
    elif coverage < float(params["min_coverage"]):
        result.update(_status(WARNING, f"cobertura {coverage:.3f} por debajo del umbral"))
    else:
        result.update(_status(VALID))
    return result


# ---------------------------------------------------------------------------
# Redundancy
# ---------------------------------------------------------------------------


def correlation_diagnostics(
    frame: pd.DataFrame,
    features: Sequence[str],
    *,
    thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pearson and Spearman on temporally aligned, pairwise-finite rows."""

    params = dict(thresholds or DEFAULT_THRESHOLDS)
    columns = [name for name in features if name in frame.columns]
    if len(columns) < 2:
        return _status(INSUFFICIENT_DATA, "se requieren al menos dos features")
    pearson: dict[str, dict[str, float | None]] = {}
    spearman: dict[str, dict[str, float | None]] = {}
    pairs: list[dict[str, Any]] = []
    for left in columns:
        pearson[left] = {}
        spearman[left] = {}
        for right in columns:
            if left == right:
                pearson[left][right] = 1.0
                spearman[left][right] = 1.0
                continue
            joined = frame[[left, right]].apply(pd.to_numeric, errors="coerce").replace(
                [np.inf, -np.inf], np.nan
            ).dropna()
            n_valid = len(joined)
            if n_valid < 3 or joined[left].nunique() < 2 or joined[right].nunique() < 2:
                pearson[left][right] = None
                spearman[left][right] = None
                pairs.append({
                    "left": left, "right": right, "n_valid": n_valid,
                    "pearson": None, "spearman": None,
                    "status": INSUFFICIENT_DATA,
                })
                continue
            p_value = float(joined[left].corr(joined[right], method="pearson"))
            s_value = float(joined[left].corr(joined[right], method="spearman"))
            pearson[left][right] = p_value
            spearman[left][right] = s_value
            magnitude = max(abs(p_value), abs(s_value))
            level = (
                HIGH_CORRELATION if magnitude >= float(params["correlation_high"])
                else WARNING if magnitude >= float(params["correlation_warning"])
                else VALID
            )
            pairs.append({
                "left": left, "right": right, "n_valid": n_valid,
                "pearson": p_value, "spearman": s_value,
                "status": level,
            })
    flagged = [
        pair for pair in pairs
        if pair["status"] in (WARNING, HIGH_CORRELATION)
    ]
    return {
        "status": VALID,
        "pearson": pearson,
        "spearman": spearman,
        "pairs": pairs,
        "flagged_pairs": flagged,
        "thresholds": {
            "warning": params["correlation_warning"],
            "high": params["correlation_high"],
        },
        "note": (
            "Correlación es un diagnóstico de redundancia descriptiva, no evidencia "
            "de capacidad predictiva. No se eliminan features automáticamente."
        ),
    }


HIGH_CORRELATION = "HIGH_CORRELATION"


# ---------------------------------------------------------------------------
# Chronological segments
# ---------------------------------------------------------------------------


def chronological_segments(
    timestamps: Sequence[Any],
    *,
    n_segments: int = DEFAULT_THRESHOLDS["n_segments"],
) -> dict[str, Any]:
    """Split into reproducible contiguous chronological ranges."""

    count = int(n_segments)
    if count < 2:
        return _status(INSUFFICIENT_DATA, "se requieren al menos dos segmentos")
    parsed = [pd.Timestamp(str(value)) for value in timestamps]
    if any(pd.isna(value) for value in parsed):
        return _status(NOT_VERIFIABLE, "timestamps inválidos")
    if parsed != sorted(parsed) or len(set(parsed)) != len(parsed):
        return _status(NOT_VERIFIABLE, "timestamps desordenados o duplicados")
    n = len(parsed)
    if n < 2 * count:
        return _status(INSUFFICIENT_DATA, f"{n} observaciones para {count} segmentos")
    edges = np.linspace(0, n, count + 1).astype(int)
    segments = [
        {
            "label": f"segment_{index + 1:02d}",
            "start": int(edges[index]),
            "end": int(edges[index + 1]),
            "start_timestamp": parsed[int(edges[index])].isoformat(),
            "end_timestamp": parsed[int(edges[index + 1]) - 1].isoformat(),
        }
        for index in range(count)
    ]
    return {"status": VALID, "segments": segments}


def _segment_stats(frame: pd.DataFrame, columns: Sequence[str]) -> dict[str, Any]:
    return {name: describe_feature(frame[name]) for name in columns if name in frame.columns}


def temporal_stability(
    frame: pd.DataFrame,
    features: Sequence[str],
    timestamps: Sequence[Any],
    *,
    thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Per-segment descriptive statistics with forward-only variation."""

    params = dict(thresholds or DEFAULT_THRESHOLDS)
    segments = chronological_segments(timestamps, n_segments=params["n_segments"])
    if segments["status"] != VALID:
        return segments
    columns = [name for name in features if name in frame.columns]
    per_segment = []
    for segment in segments["segments"]:
        block = frame.iloc[segment["start"]:segment["end"]]
        stats = _segment_stats(block, columns)
        per_segment.append({
            "label": segment["label"],
            "start": segment["start"],
            "end": segment["end"],
            "start_timestamp": segment["start_timestamp"],
            "end_timestamp": segment["end_timestamp"],
            "n_observations": len(block),
            "features": stats,
        })
    variation: dict[str, list[dict[str, Any]]] = {name: [] for name in columns}
    for index in range(1, len(per_segment)):
        previous = per_segment[index - 1]["features"]
        current = per_segment[index]["features"]
        for name in columns:
            before = previous.get(name, {})
            after = current.get(name, {})
            variation[name].append({
                "from": per_segment[index - 1]["label"],
                "to": per_segment[index]["label"],
                "mean_delta": (
                    float(after["mean"] - before["mean"])
                    if "mean" in before and "mean" in after else None
                ),
                "median_delta": (
                    float(after["median"] - before["median"])
                    if "median" in before and "median" in after else None
                ),
                "std_delta": (
                    float(after["std"] - before["std"])
                    if "std" in before and "std" in after else None
                ),
            })
    return {
        "status": VALID,
        "segments": per_segment,
        "variation": variation,
        "note": (
            "Cada segmento usa solo sus propias observaciones; no se usa información "
            "futura para estadísticas de segmentos anteriores."
        ),
    }


# ---------------------------------------------------------------------------
# Drift (descriptive)
# ---------------------------------------------------------------------------


def population_stability_index(
    base: pd.Series,
    current: pd.Series,
    *,
    bins: int = DEFAULT_THRESHOLDS["psi_bins"],
) -> dict[str, Any]:
    """PSI with quantile bins derived only from the base (earlier) segment."""

    base_values = _finite_values(base)
    current_values = _finite_values(current)
    if base_values.size < 10 or current_values.size < 10:
        return _status(INSUFFICIENT_DATA, "se requieren al menos 10 valores por segmento")
    edges = np.unique(np.quantile(base_values, np.linspace(0, 1, int(bins) + 1)))
    if edges.size < 3:
        return _status(NOT_AVAILABLE, "base constante o sin cuantiles distintos; PSI no definido")
    edges = np.concatenate(([float("-inf")], edges[1:-1], [float("inf")]))
    base_counts = np.histogram(base_values, bins=edges)[0].astype(float) + 1e-6
    current_counts = np.histogram(current_values, bins=edges)[0].astype(float) + 1e-6
    base_share = base_counts / base_counts.sum()
    current_share = current_counts / current_counts.sum()
    psi = float(np.sum((current_share - base_share) * np.log(current_share / base_share)))
    return {
        "status": VALID,
        "psi": psi,
        "bins": int(bins),
        "n_base": int(base_values.size),
        "n_current": int(current_values.size),
        "edge_count": int(len(edges) - 1),
        "note": (
            "Bins por cuantiles de la base, extremos en (-inf, inf), suavizado 1e-6. "
            "PSI es descriptivo, no una prueba de significancia."
        ),
    }


def drift_diagnostics(
    frame: pd.DataFrame,
    features: Sequence[str],
    timestamps: Sequence[Any],
    *,
    thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Descriptive distribution change between consecutive chronological segments."""

    params = dict(thresholds or DEFAULT_THRESHOLDS)
    stability = temporal_stability(frame, features, timestamps, thresholds=params)
    if stability["status"] != VALID:
        return stability
    results: dict[str, Any] = {}
    for name in [item for item in features if item in frame.columns]:
        changes = []
        for index in range(1, len(stability["segments"])):
            earlier = stability["segments"][index - 1]
            later = stability["segments"][index]
            base = frame.iloc[earlier["start"]:earlier["end"]][name]
            current = frame.iloc[later["start"]:later["end"]][name]
            psi = population_stability_index(base, current, bins=params["psi_bins"])
            before = earlier["features"].get(name, {})
            after = later["features"].get(name, {})
            std_before = float(before.get("std") or 0.0)
            mean_shift = None
            if "mean" in before and "mean" in after and std_before > 0:
                mean_shift = float(abs(after["mean"] - before["mean"]) / std_before)
            median_shift = (
                float(abs(after["median"] - before["median"]))
                if "median" in before and "median" in after else None
            )
            dispersion = (
                float(after["std"] / std_before) if std_before > 0 and "std" in after else None
            )
            reasons = []
            psi_value = psi.get("psi")
            if psi_value is not None:
                if psi_value >= float(params["psi_high"]):
                    reasons.append("psi_alto")
                elif psi_value >= float(params["psi_warning"]):
                    reasons.append("psi_moderado")
            if mean_shift is not None and mean_shift >= float(params["mean_shift_warning"]):
                reasons.append("desplazamiento_de_media")
            if psi["status"] != VALID:
                reasons.append(f"psi_{psi['status'].lower()}")
            changes.append({
                "from": earlier["label"], "to": later["label"],
                "psi": psi, "normalized_mean_shift": mean_shift,
                "median_shift": median_shift, "dispersion_ratio": dispersion,
                "status": WARNING if reasons else VALID, "reasons": reasons,
            })
        results[name] = changes
    return {
        "status": VALID,
        "segments": [item["label"] for item in stability["segments"]],
        "changes": results,
        "psi_is_descriptive_only": True,
        "note": "El drift no invalida automáticamente una feature; solo la marca para inspección.",
    }


# ---------------------------------------------------------------------------
# Regime diagnostics (optional, causal only)
# ---------------------------------------------------------------------------


def regime_diagnostics(
    frame: pd.DataFrame,
    features: Sequence[str],
    *,
    regime_labels: pd.Series | None = None,
    regime_available_at: Mapping[int, Any] | None = None,
    regime_source_identity: str | None = None,
    decision_instant: str = "CLOSE",
    thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Segment by regime only when causal provenance is demonstrable."""

    params = dict(thresholds or DEFAULT_THRESHOLDS)
    instant = str(decision_instant).upper()
    if instant not in ("OPEN", "CLOSE"):
        return _status(NOT_VERIFIABLE, "instante de decisión inválido")
    if regime_labels is None or regime_source_identity is None:
        return _status(NOT_VERIFIABLE, "régimen sin etiqueta o fuente identificable")
    if regime_available_at is None:
        return _status(NOT_VERIFIABLE, "régimen sin timestamp de disponibilidad")
    if len(regime_labels) != len(frame):
        return _status(NOT_VERIFIABLE, "etiquetas de régimen desalineadas")
    stamps = [pd.Timestamp(str(value)) for value in frame["timestamp"]]
    features_by_regime: dict[str, list[int]] = {}
    for position, value in regime_labels.items():
        if position not in regime_available_at:
            return _status(NOT_VERIFIABLE, f"régimen {position} sin disponibilidad")
        available = pd.Timestamp(str(regime_available_at[position]))
        decision = stamps[int(position)]
        if available > decision or (instant == "OPEN" and available >= decision):
            return _status(NOT_VERIFIABLE, "régimen disponible después del instante de decisión")
        if pd.isna(value):
            continue
        features_by_regime.setdefault(str(value), []).append(int(position))
    stats: dict[str, Any] = {}
    for label, positions in sorted(features_by_regime.items()):
        block = frame.iloc[positions]
        stats[label] = {
            "n_observations": len(block),
            "features": _segment_stats(block, [item for item in features if item in frame.columns]),
            "status": (
                VALID if len(block) >= int(params["min_valid_observations"])
                else INSUFFICIENT_DATA
            ),
        }
    return {
        "status": VALID,
        "regime_source_identity": regime_source_identity,
        "decision_instant": instant,
        "by_regime": stats,
        "note": "No se calculan ni reconstruyen regímenes; solo se agrupan evidencias verificables.",
    }


# ---------------------------------------------------------------------------
# Orchestration and persistence
# ---------------------------------------------------------------------------


def classify_quality(diagnostics: Mapping[str, Any]) -> dict[str, Any]:
    """Combine diagnostics into descriptive, non-predictive statuses."""

    quality: dict[str, Any] = {}
    features = diagnostics["per_feature"]
    redundancy = diagnostics["redundancy"]
    correlated = {
        name for pair in redundancy.get("flagged_pairs", [])
        for name in (pair["left"], pair["right"])
    }
    for name, stats in features.items():
        reasons: list[str] = []
        status = stats.get("status", NOT_VERIFIABLE)
        if status != VALID:
            reasons.append(f"descriptiva_{status.lower()}")
        if name in correlated:
            reasons.append("correlacion_alta")
        drift = diagnostics["drift"].get("changes", {}).get(name, [])
        if any(item["status"] == WARNING for item in drift):
            reasons.append("drift_detectado")
        if "rechazo" in diagnostics["regime"].get("reason", "").lower():
            reasons.append("regimen_no_verificable")
        final = WARNING if status == VALID and reasons else status
        quality[name] = {
            "status": final if reasons or status != VALID else VALID,
            "reasons": reasons,
            "note": "Estado descriptivo; no mide capacidad predictiva.",
        }
    return quality


def build_diagnostics(
    built: fe.FeatureEngineeringResult,
    *,
    dataset_hash: str | None = None,
    profile_id: str | None = None,
    thresholds: Mapping[str, Any] | None = None,
    regime_context: Mapping[str, Any] | None = None,
    train_positions: Sequence[int] | None = None,
    selection_period: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one FD1 record from a feature-engineering result."""

    params = dict(thresholds or DEFAULT_THRESHOLDS)
    frame = built.frame
    features = list(built.manifest.names)
    timestamps = frame["timestamp"].astype(str).tolist() if "timestamp" in frame.columns else []
    per_feature = {
        name: describe_feature(frame[name], thresholds=params)
        for name in features if name in frame.columns
    }
    redundancy = correlation_diagnostics(frame, features, thresholds=params)
    stability = temporal_stability(frame, features, timestamps, thresholds=params)
    drift = drift_diagnostics(frame, features, timestamps, thresholds=params)
    regime = (
        regime_diagnostics(frame, features, thresholds=params, **dict(regime_context))
        if regime_context
        else _status(NOT_VERIFIABLE, "sin contexto de régimen verificable")
    )
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "diagnostics_version": DIAGNOSTICS_VERSION,
        "feature_manifest_hash": built.manifest.manifest_hash,
        "profile_id": profile_id or built.manifest.feature_set,
        "dataset_hash": dataset_hash,
        "temporal_range": {
            "start": timestamps[0] if timestamps else None,
            "end": timestamps[-1] if timestamps else None,
        },
        "n_observations": len(frame),
        "parameters": params,
        "thresholds": dict(params),
        "selection_period": dict(selection_period or {
            "start": timestamps[0] if timestamps else None,
            "end": timestamps[-1] if timestamps else None,
            "partition": "train",
        }),
        "train_positions_hash": (
            content_sha256([int(value) for value in train_positions])
            if train_positions is not None else None
        ),
        "train_timestamps_hash": (
            content_sha256([
                timestamps[int(value)] for value in train_positions
                if 0 <= int(value) < len(timestamps)
            ]) if train_positions is not None else None
        ),
        "code_identity": code_identity(),
        "producer_identity": producer_identity(),
        "coverage": {
            name: item.get("coverage") for name, item in per_feature.items()
        },
        "missing": {
            name: item.get("n_nan", 0) for name, item in per_feature.items()
        },
        "non_finite": {
            name: item.get("n_inf", 0) for name, item in per_feature.items()
        },
        "per_feature": per_feature,
        "redundancy": redundancy,
        "stability": stability,
        "drift": drift,
        "regime": regime,
        "identity": feature_diagnostics_identity(),
        "limitations": (
            "Los umbrales son descriptivos y configurables, no umbrales de significancia.",
            "PSI no es una prueba estadística y no invalida features por sí solo.",
            "La calidad descriptiva de una feature no implica capacidad predictiva.",
            "No se entrenan modelos ni se generan predicciones.",
        ),
        "note": "Módulo consumidor: no modifica manifiestos ni frames históricos.",
    }
    record["quality"] = classify_quality(record)
    # Normalize through canonical JSON before hashing so that numpy scalars and
    # tuples serialize identically on every later reload.
    record = json.loads(canonical_bytes(record))
    record["warnings"] = [
        f"{name}: {item.get('reason') or item.get('status')}"
        for name, item in record["quality"].items()
        if item["status"] != VALID
    ]
    record["reasons"] = [
        reason for name, item in record["quality"].items()
        for reason in item.get("reasons", [])
    ]
    digest = content_sha256({
        "feature_manifest_hash": record["feature_manifest_hash"],
        "dataset_hash": dataset_hash,
        "n_observations": record["n_observations"],
        "parameters": params,
        "per_feature": per_feature,
        "train_positions_hash": record["train_positions_hash"],
        "train_timestamps_hash": record["train_timestamps_hash"],
        "code_identity": record["code_identity"],
        "thresholds": record["thresholds"],
        "warnings": record["warnings"],
        "producer_identity": record["producer_identity"],
    })
    record["diagnostics_id"] = f"{RECORD_PREFIX}{digest[:16]}"
    record["result_sha256"] = content_sha256(record)
    return record


def producer_identity() -> str:
    """Independent hash of the module that actually produces FD1 records."""

    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def legacy_diagnostics_id(record: Mapping[str, Any]) -> str:
    """Identifier used by artifacts persisted before the extended manifest."""

    digest = content_sha256({
        "feature_manifest_hash": record.get("feature_manifest_hash"),
        "dataset_hash": record.get("dataset_hash"),
        "n_observations": record.get("n_observations"),
        "parameters": record.get("parameters") or record.get("thresholds") or {},
        "per_feature": record.get("per_feature"),
    })
    return f"{RECORD_PREFIX}{digest[:16]}"


def verify_diagnostics(
    record: Mapping[str, Any],
    *,
    dataset_hash: str | None = None,
    manifest_hash: str | None = None,
    expected_id: str | None = None,
) -> dict[str, Any]:
    """Recompute the FD1 identity and reject any silent reconstruction."""

    rest = {key: value for key, value in record.items() if key != "result_sha256"}
    checks = {
        "content_hash": record.get("result_sha256") == content_sha256(rest),
        "diagnostics_id": record.get("diagnostics_id") in (
            legacy_extended_id(record), legacy_diagnostics_id(record)
        ),
        "schema": record.get("schema_version") == SCHEMA_VERSION,
        "thresholds": bool(record.get("thresholds")),
        "code_identity": bool(record.get("code_identity")),
        "train_provenance": bool(
            record.get("train_positions_hash") and record.get("train_timestamps_hash")
        ),
        "coverage": bool(record.get("coverage")),
    }
    if dataset_hash is not None:
        checks["dataset_hash"] = record.get("dataset_hash") == dataset_hash
    if manifest_hash is not None:
        checks["manifest_hash"] = record.get("feature_manifest_hash") == manifest_hash
    if expected_id is not None:
        checks["expected_id"] = expected_id in (
            record.get("diagnostics_id"), legacy_diagnostics_id(record)
        )
    producer = record.get("producer_identity")
    if producer is None:
        checks["producer_identity"] = None
    else:
        checks["producer_identity"] = producer == producer_identity()
    legacy_ambiguity = record.get("legacy_diagnostics_id") not in (
        None, legacy_diagnostics_id(record)
    )
    failed = [key for key, value in checks.items() if value is False]
    missing = [key for key, value in checks.items() if value is None]
    return {
        "status": INVALID if failed else NOT_VERIFIABLE if missing else VALID,
        "checks": checks, "failed": failed, "missing": missing,
        "legacy_ambiguity": legacy_ambiguity,
        "provenance": (
            "HISTORICAL_INCOMPLETE_COVERAGE" if producer is None else "CURRENT_PRODUCER"
        ),
    }


def legacy_extended_id(record: Mapping[str, Any]) -> str:
    """Digest formula used by ``build_diagnostics`` for the extended schema."""

    payload: dict[str, Any] = {
        "feature_manifest_hash": record.get("feature_manifest_hash"),
        "dataset_hash": record.get("dataset_hash"),
        "n_observations": record.get("n_observations"),
        "parameters": record.get("parameters"),
        "per_feature": record.get("per_feature"),
        "train_positions_hash": record.get("train_positions_hash"),
        "train_timestamps_hash": record.get("train_timestamps_hash"),
        "code_identity": record.get("code_identity"),
        "thresholds": record.get("thresholds"),
        "warnings": record.get("warnings"),
    }
    if record.get("producer_identity") is not None:
        payload["producer_identity"] = record["producer_identity"]
    return f"{RECORD_PREFIX}{content_sha256(payload)[:16]}"


def feature_diagnostics_root() -> Path:
    explicit = os.environ.get("TRADINGAI_FEATURE_DIAGNOSTICS_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "feature_diagnostics").resolve()


class FeatureDiagnosticsStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else feature_diagnostics_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("feature diagnostics root must be a directory")

    def _path(self, record_id: str) -> Path:
        if not isinstance(record_id, str) or not ID_PATTERN.fullmatch(record_id):
            raise ValueError("invalid diagnostics id")
        path = (self.root / f"{record_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("diagnostics path escapes the store root")
        return path

    def save(self, record: Mapping[str, Any]) -> Path:
        content = dict(record)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(str(content["diagnostics_id"]))
        if path.exists():
            raise DuplicateDiagnosticsError(f"diagnostics already exist: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_fd1_", suffix=".json", delete=False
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
            raise CorruptDiagnosticsError(f"unreadable diagnostics: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptDiagnosticsError("unsupported diagnostics schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "diagnostics_id" not in content:
            raise CorruptDiagnosticsError("missing diagnostics content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptDiagnosticsError("content hash mismatch")
        return payload

    def load(self, record_id: str) -> dict[str, Any]:
        path = self._path(record_id)
        if not path.exists():
            raise FeatureDiagnosticsError(f"diagnostics not found: {record_id}")
        return self._load(path)

    def list_records(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def feature_diagnostics_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "diagnostics_version": DIAGNOSTICS_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "statuses": list(VALID_STATUSES),
        "correlation_methods": ("pearson", "spearman"),
        "default_thresholds": dict(DEFAULT_THRESHOLDS),
        "drift_method": "population_stability_index_descriptive",
        "regime_requires": (
            "regime_label", "regime_available_at",
            "regime_source_identity", "causal_decision_instant",
        ),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
