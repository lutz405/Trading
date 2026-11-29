"""Market data quality validation for TradingAI_BTC.

This module is read-only with respect to market data: it detects and documents
problems but never cleans, drops, repairs or rewrites a single row.  It reuses
the existing OHLCV contract (``data.validation.REQUIRED_COLUMNS``) and the
canonical hashing convention of the research core.

There is deliberately no ``data_quality_score``: no justified formula exists,
so an arbitrary number would be misleading.  Eligibility is a documented
policy over issue severities instead.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.data.validation import REQUIRED_COLUMNS
from tradingai.research.experiment_store import canonical_bytes, content_sha256

QUALITY_SCHEMA_VERSION = 1
VALIDATOR_VERSION = "1.0.0"
RECORD_SUFFIX = ".json"
REPORT_PREFIX = "QR-"

SEVERITIES = ("INFO", "WARNING", "HIGH", "CRITICAL")
ELIGIBILITY_STATUSES = ("PASS", "PASS_WITH_WARNINGS", "BLOCKED")

TIMEFRAME_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

SEVERITY_POLICY = {
    "CRITICAL": "Bloquea siempre la investigación.",
    "HIGH": "Bloquea según la política configurada (block_on_high).",
    "WARNING": "No bloquea por sí solo; produce PASS_WITH_WARNINGS.",
    "INFO": "Informativo; sin impacto en la aptitud.",
}

METHOD_NOTE = (
    "Detección determinista y no destructiva. Las anomalías estadísticas son "
    "señales, no clasificaciones automáticas de corrupción. No se calcula una "
    "puntuación arbitraria: la aptitud se deriva de la política de severidades."
)


class QualityError(Exception):
    """Base error for quality persistence."""


class DuplicateQualityError(QualityError):
    """Raised when a quality report already exists."""


class CorruptQualityError(QualityError):
    """Raised when a stored quality report fails validation."""


@dataclass(frozen=True)
class DataQualityConfig:
    """Configurable thresholds and policy for the quality analyzer."""

    expected_interval_seconds: int | None = None
    gap_ratio_warning: float = 1.5
    gap_ratio_critical: float = 10.0
    irregular_ratio_warning: float = 0.05
    expected_gaps: tuple[tuple[str, str], ...] = ()
    min_rows: int = 30
    min_coverage_ratio: float = 0.95
    max_nan_ratio: float = 0.0
    price_jump_mad_threshold: float = 10.0
    extreme_return_threshold: float = 0.50
    volume_mad_threshold: float = 10.0
    distribution_shift_threshold: float = 6.0
    min_stat_samples: int = 20
    block_on_high: bool = True
    high_block_categories: tuple[str, ...] = (
        "OHLCV_INTEGRITY",
        "TEMPORAL_INTEGRITY",
        "CROSS_TIMEFRAME",
    )
    cross_tf_relative_tolerance: float = 0.001
    cross_tf_volume_tolerance: float = 0.01

    def __post_init__(self) -> None:
        if self.gap_ratio_warning <= 1 or self.gap_ratio_critical <= self.gap_ratio_warning:
            raise ValueError("gap ratios must be ordered and greater than one")
        if self.min_rows < 1 or not 0 <= self.min_coverage_ratio <= 1:
            raise ValueError("invalid coverage configuration")
        if not 0 <= self.max_nan_ratio <= 1:
            raise ValueError("invalid max_nan_ratio")
        if any(threshold <= 0 for threshold in (
            self.price_jump_mad_threshold,
            self.extreme_return_threshold,
            self.volume_mad_threshold,
            self.distribution_shift_threshold,
        )):
            raise ValueError("statistical thresholds must be positive")


@dataclass(frozen=True)
class DataQualityIssue:
    issue_id: str
    category: str
    severity: str
    description: str
    potential_impact: str = ""
    recommendation: str = ""
    timestamp: str | None = None
    range_start: str | None = None
    range_end: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"invalid severity: {self.severity}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DataQualityReport:
    dataset: str
    timeframe: str
    n_rows: int
    period_start: str | None
    period_end: str | None
    checks: tuple[str, ...]
    issues: tuple[DataQualityIssue, ...]
    metrics: dict[str, Any]
    research_eligible: bool
    eligibility_status: str
    blocking_reasons: tuple[str, ...]
    dataset_sha256: str
    validator_identity: dict[str, Any]
    method_note: str = METHOD_NOTE

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "timeframe": self.timeframe,
            "n_rows": self.n_rows,
            "period_start": self.period_start,
            "period_end": self.period_end,
            "checks": list(self.checks),
            "issues": [i.to_dict() for i in self.issues],
            "metrics": self.metrics,
            "research_eligible": self.research_eligible,
            "eligibility_status": self.eligibility_status,
            "blocking_reasons": list(self.blocking_reasons),
            "dataset_sha256": self.dataset_sha256,
            "validator_identity": self.validator_identity,
            "method_note": self.method_note,
        }


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def dataset_sha256(df: pd.DataFrame) -> str:
    """Hash content using the same convention as the research runner."""

    records = df.astype(object).where(pd.notna(df), None).to_dict("records")
    text = json.dumps(records, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validator_identity(config: DataQualityConfig | None = None) -> dict[str, Any]:
    config = config or DataQualityConfig()
    configuration = _jsonable(asdict(config))
    identity: dict[str, Any] = {
        "validator_version": VALIDATOR_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "quality_schema_version": QUALITY_SCHEMA_VERSION,
        "configuration": configuration,
        "configuration_sha256": hashlib.sha256(canonical_bytes(configuration)).hexdigest(),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(_jsonable(identity))).hexdigest()
    return identity


def _iso(value: Any) -> str | None:
    if value is None or value is pd.NaT:
        return None
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(stamp) else stamp.isoformat()


def _index_location(df: pd.DataFrame, position: int) -> dict[str, Any]:
    timestamp_col = df["timestamp"] if "timestamp" in df.columns else None
    return {
        "index": str(df.index[position]),
        "timestamp": _iso(timestamp_col.iloc[position]) if timestamp_col is not None else None,
    }


def _first_locations(df: pd.DataFrame, mask: pd.Series, limit: int = 5) -> list[dict[str, Any]]:
    positions = [int(i) for i in np.flatnonzero(np.asarray(mask, dtype=bool))[:limit]]
    return [_index_location(df, pos) for pos in positions]


def _issue(
    category: str,
    code: str,
    severity: str,
    description: str,
    impact: str,
    recommendation: str,
    **extra: Any,
) -> DataQualityIssue:
    payload = {
        "category": category,
        "severity": severity,
        "description": description,
        "potential_impact": impact,
        "recommendation": recommendation,
    }
    payload.update(extra)
    return DataQualityIssue(issue_id=f"DQ-{category}-{code}", **payload)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Temporal integrity
# ---------------------------------------------------------------------------


def _expected_interval(df: pd.DataFrame, config: DataQualityConfig) -> int:
    if config.expected_interval_seconds:
        return int(config.expected_interval_seconds)
    stamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    deltas = stamps.diff().dropna().dt.total_seconds()
    deltas = deltas[deltas > 0]
    if deltas.empty:
        return 60
    return max(1, round(float(deltas.median())))


def _as_utc(value: Any) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _in_expected_gaps(start: pd.Timestamp, end: pd.Timestamp, config: DataQualityConfig) -> bool:
    first, last = _as_utc(start), _as_utc(end)
    for raw_start, raw_end in config.expected_gaps:
        low, high = _as_utc(raw_start), _as_utc(raw_end)
        if first < high and last > low:
            return True
    return False


def analyze_temporal_integrity(
    df: pd.DataFrame,
    config: DataQualityConfig,
    interval_seconds: int,
) -> tuple[list[DataQualityIssue], dict[str, Any]]:
    issues: list[DataQualityIssue] = []
    if "timestamp" not in df.columns:
        return issues, {"n_invalid": 0, "n_duplicates": 0, "n_gaps": 0}

    stamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    invalid = pd.Series(stamps.isna(), index=df.index)
    invalid_positions = [int(i) for i in np.flatnonzero(np.asarray(invalid, dtype=bool))]
    if invalid_positions:
        issues.append(_issue(
            "TEMPORAL_INTEGRITY", "INVALID_TIMESTAMP", "HIGH",
            f"{len(invalid_positions)} timestamps inválidos o no convertibles a UTC.",
            "El motor de investigación no puede ordenar ni delimitar ventanas.",
            "Revisar la fuente de timestamps; no se corrigen automáticamente.",
            evidence={"count": len(invalid_positions), "locations": _first_locations(df, invalid)},
        ))

    valid = stamps.dropna()
    out_of_order = pd.Series(valid.diff().dt.total_seconds() < 0, index=valid.index)
    n_out_of_order = int(out_of_order.sum())
    if n_out_of_order:
        positions = [df.index.get_loc(label) for label in out_of_order[out_of_order].index[:5]]
        issues.append(_issue(
            "TEMPORAL_INTEGRITY", "UNSORTED_TIMESTAMPS", "HIGH",
            f"{n_out_of_order} timestamps desordenados.",
            "validate_ohlcv reordena silenciosamente; las ventanas pueden diferir del archivo.",
            "Verificar el orden de la fuente antes de ejecutar investigación.",
            evidence={"count": n_out_of_order, "locations": [_index_location(df, p) for p in positions]},
        ))

    duplicated = stamps[stamps.duplicated(keep=False) & stamps.notna()]
    n_duplicate_timestamps = int(duplicated.nunique())
    metrics: dict[str, Any] = {
        "n_invalid": len(invalid_positions),
        "n_duplicates": n_duplicate_timestamps,
        "n_gaps": 0,
        "n_expected_gaps": 0,
        "expected_interval_seconds": interval_seconds,
    }
    if n_duplicate_timestamps:
        issues.append(_issue(
            "TEMPORAL_INTEGRITY", "DUPLICATE_TIMESTAMP", "WARNING",
            f"{n_duplicate_timestamps} timestamps duplicados.",
            "El validador existente conserva solo la primera fila, ocultando el conflicto.",
            "Inspeccionar los duplicados antes de usar el dataset.",
            evidence={"count": n_duplicate_timestamps, "sample": [str(x) for x in duplicated.index[:5]]},
        ))

    deltas = valid.diff().dt.total_seconds().dropna()
    threshold_warning = interval_seconds * config.gap_ratio_warning
    threshold_critical = interval_seconds * config.gap_ratio_critical
    gaps: list[dict[str, Any]] = []
    expected_gaps = 0
    for position in np.flatnonzero(np.asarray(deltas > threshold_warning, dtype=bool)):
        label = deltas.index[position]
        gap_seconds = float(deltas.iloc[position])
        end = pd.Timestamp(valid.loc[label])
        start = end - pd.Timedelta(seconds=gap_seconds)
        missing = max(0, round(gap_seconds / interval_seconds) - 1)
        if _in_expected_gaps(start, end, config):
            expected_gaps += 1
            severity = "INFO"
        elif gap_seconds >= threshold_critical:
            severity = "HIGH"
        else:
            severity = "WARNING"
        gaps.append({
            "start": _iso(start), "end": _iso(end), "gap_seconds": gap_seconds,
            "missing_bars": missing, "severity": severity,
        })
    metrics["n_gaps"] = len(gaps) - expected_gaps
    metrics["n_expected_gaps"] = expected_gaps
    if gaps:
        unexpected = [g for g in gaps if g["severity"] != "INFO"]
        if unexpected:
            issues.append(_issue(
                "TEMPORAL_INTEGRITY", "GAP", "HIGH" if any(g["severity"] == "HIGH" for g in unexpected)
                else "WARNING",
                f"{len(unexpected)} discontinuidades temporales inesperadas "
                f"({expected_gaps} clasificadas como esperadas).",
                "Las ventanas OOS pueden incluir periodos sin observaciones.",
                "Confirmar si la interrupción es esperada o revisar la fuente.",
                evidence={"gaps": unexpected[:10], "total_gaps": len(unexpected)},
                range_start=unexpected[0]["start"], range_end=unexpected[-1]["end"],
            ))
        if expected_gaps:
            issues.append(_issue(
                "TEMPORAL_INTEGRITY", "EXPECTED_GAP", "INFO",
                f"{expected_gaps} huecos coinciden con periodos esperados declarados.",
                "No implican corrupción; se documentan para trazabilidad.",
                "Mantener el calendario de interrupciones configurado actualizado.",
                evidence={"count": expected_gaps},
            ))

    irregular = float((np.abs(deltas - interval_seconds) > interval_seconds * config.irregular_ratio_warning).mean()) \
        if not deltas.empty else 0.0
    metrics["irregular_ratio"] = irregular
    if irregular > config.irregular_ratio_warning:
        issues.append(_issue(
            "TEMPORAL_INTEGRITY", "IRREGULAR_FREQUENCY", "WARNING",
            f"Frecuencia irregular en {irregular:.1%} de los intervalos.",
            "La agregación y los warmup pueden calcularse sobre ventanas desiguales.",
            "Revisar la regularidad de la fuente antes de agregar temporalidades.",
            evidence={"irregular_ratio": irregular, "expected_interval_seconds": interval_seconds},
        ))

    if len(valid) >= 2:
        span = (valid.iloc[-1] - valid.iloc[0]).total_seconds()
        expected_rows = int(span // interval_seconds) + 1
        coverage = len(valid) / expected_rows if expected_rows else 1.0
        metrics["coverage_ratio"] = coverage
        metrics["expected_rows"] = expected_rows
        if coverage < config.min_coverage_ratio:
            issues.append(_issue(
                "TEMPORAL_INTEGRITY", "INCOMPLETE_COVERAGE", "WARNING",
                f"Cobertura observada {coverage:.1%} frente al mínimo "
                f"{config.min_coverage_ratio:.1%}.",
                "Pueden faltar velas completas dentro del periodo declarado.",
                "Comparar con la fuente original antes de usar el dataset.",
                evidence={"coverage_ratio": coverage, "observed_rows": len(valid), "expected_rows": expected_rows},
            ))
    return issues, metrics


# ---------------------------------------------------------------------------
# OHLCV integrity
# ---------------------------------------------------------------------------


def analyze_ohlcv_integrity(
    df: pd.DataFrame,
    config: DataQualityConfig,
) -> tuple[list[DataQualityIssue], dict[str, Any]]:
    issues: list[DataQualityIssue] = []
    missing = [column for column in REQUIRED_COLUMNS if column not in df.columns]
    if missing:
        return (
            [_issue(
                "OHLCV_INTEGRITY", "MISSING_COLUMNS", "CRITICAL",
                f"Faltan columnas obligatorias: {missing}.",
                "El motor de investigación no puede evaluar la estrategia.",
                "Rechazar el dataset hasta que esté completo.",
                evidence={"missing": missing},
            )],
            {"missing_columns": missing},
        )

    metrics: dict[str, Any] = {}
    for column in ("open", "high", "low", "close", "volume"):
        series = pd.to_numeric(df[column], errors="coerce")
        nan_mask = series.isna()
        inf_mask = np.isinf(series.to_numpy(dtype=float, na_value=np.nan))
        bad_mask = nan_mask | pd.Series(inf_mask, index=df.index)
        count = int(bad_mask.sum())
        metrics[f"{column}_non_finite"] = count
        if count and count / max(1, len(df)) > config.max_nan_ratio:
            issues.append(_issue(
                "OHLCV_INTEGRITY", "NON_FINITE", "CRITICAL",
                f"{column} contiene {count} valores NaN o infinitos.",
                "runner._validate_input rechaza valores no finitos.",
                "Rechazar el dataset; no se imputan valores.",
                evidence={"column": column, "count": count, "locations": _first_locations(df, bad_mask)},
            ))

    for column in ("open", "high", "low", "close"):
        series = pd.to_numeric(df[column], errors="coerce")
        mask = series <= 0
        count = int(mask.sum())
        if count:
            issues.append(_issue(
                "OHLCV_INTEGRITY", "NON_POSITIVE_PRICE", "CRITICAL",
                f"{column} contiene {count} precios cero o negativos.",
                "Los retornos logarítmicos y el motor de investigación fallan.",
                "Rechazar el dataset; no se corrigen precios.",
                evidence={"column": column, "count": count, "locations": _first_locations(df, mask)},
            ))

    volume = pd.to_numeric(df["volume"], errors="coerce")
    negative_volume = volume < 0
    if bool(negative_volume.any()):
        issues.append(_issue(
            "OHLCV_INTEGRITY", "NEGATIVE_VOLUME", "CRITICAL",
            f"{int(negative_volume.sum())} registros con volumen negativo.",
            "VWAP, features de volumen y métricas dejan de ser interpretables.",
            "Rechazar el dataset; no se ajusta el volumen.",
            evidence={"count": int(negative_volume.sum()),
                      "locations": _first_locations(df, negative_volume)},
        ))

    high = pd.to_numeric(df["high"], errors="coerce")
    low = pd.to_numeric(df["low"], errors="coerce")
    open_ = pd.to_numeric(df["open"], errors="coerce")
    close = pd.to_numeric(df["close"], errors="coerce")
    high_below_low = high < low
    if bool(high_below_low.any()):
        issues.append(_issue(
            "OHLCV_INTEGRITY", "HIGH_BELOW_LOW", "CRITICAL",
            f"{int(high_below_low.sum())} velas con high < low.",
            "Indica corrupción estructural del OHLC.",
            "Rechazar el dataset sin corregir las velas.",
            evidence={"count": int(high_below_low.sum()),
                      "locations": _first_locations(df, high_below_low)},
        ))
    bounds = high.notna() & low.notna()
    out_of_range = bounds & (
        (open_ > high) | (open_ < low) | (close > high) | (close < low)
    )
    if bool(out_of_range.any()):
        issues.append(_issue(
            "OHLCV_INTEGRITY", "OUT_OF_RANGE", "CRITICAL",
            f"{int(out_of_range.sum())} velas con open o close fuera de [low, high].",
            "Las señales y el PnL se calculan sobre precios inconsistentes.",
            "Rechazar el dataset; verificar la fuente.",
            evidence={"count": int(out_of_range.sum()),
                      "locations": _first_locations(df, out_of_range)},
        ))

    if "timestamp" in df.columns:
        stamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
        duplicate_mask = stamps.duplicated(keep=False) & stamps.notna()
        value_columns = [c for c in REQUIRED_COLUMNS if c != "timestamp" and c in df.columns]
        exact = 0
        conflicting = 0
        for stamp in pd.unique(stamps[duplicate_mask].dropna()):
            rows = df.loc[stamps == stamp, value_columns].reset_index(drop=True)
            if len(rows) < 2:
                continue
            normalized = rows.astype(object).where(pd.notna(rows), None).to_dict("records")
            if all(record == normalized[0] for record in normalized):
                exact += 1
            else:
                conflicting += 1
        metrics["exact_duplicates"] = exact
        metrics["conflicting_duplicates"] = conflicting
        if exact:
            issues.append(_issue(
                "OHLCV_INTEGRITY", "EXACT_DUPLICATE", "INFO",
                f"{exact} grupos de duplicados exactos.",
                "validate_ohlcv conserva uno; el resto no aporta información.",
                "Documentar; no eliminar automáticamente.",
                evidence={"count": exact},
            ))
        if conflicting:
            issues.append(_issue(
                "OHLCV_INTEGRITY", "CONFLICTING_DUPLICATE", "HIGH",
                f"{conflicting} grupos de duplicados con valores distintos.",
                "La primera fila se conserva silenciosamente, ocultando versiones distintas.",
                "Investigar la fuente antes de aceptar el dataset.",
                evidence={"count": conflicting},
            ))
    return issues, metrics


# ---------------------------------------------------------------------------
# Statistical analysis (non-destructive, robust)
# ---------------------------------------------------------------------------


def _robust_flags(values: pd.Series, threshold: float, minimum: int) -> dict[str, Any]:
    clean = pd.to_numeric(values, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
    if len(clean) < minimum:
        return {"n": len(clean), "flagged": 0}
    median = float(np.median(clean.to_numpy()))
    mad = float(np.median(np.abs(clean.to_numpy() - median)))
    sigma = 1.4826 * mad
    if sigma <= 0:
        return {"n": len(clean), "flags": [], "median": median, "sigma": sigma}
    z_scores = (clean - median) / sigma
    flagged = z_scores[np.abs(z_scores) > threshold]
    return {
        "n": len(clean),
        "median": median,
        "sigma": sigma,
        "flagged": len(flagged),
        "max_abs_z": float(np.abs(z_scores).max()),
        "locations": [
            {"index": str(label), "value": float(clean.loc[label]), "z": float(z_scores.loc[label])}
            for label in flagged.index[:5]
        ],
    }


def analyze_statistical(
    df: pd.DataFrame,
    config: DataQualityConfig,
) -> tuple[list[DataQualityIssue], dict[str, Any]]:
    issues: list[DataQualityIssue] = []
    close = pd.to_numeric(df.get("close", pd.Series(dtype=float)), errors="coerce")
    returns = np.log(close.replace([np.inf, -np.inf], np.nan)).diff()
    return_flags = _robust_flags(returns, config.price_jump_mad_threshold, config.min_stat_samples)
    extreme = returns[np.abs(returns) > config.extreme_return_threshold].dropna()
    metrics: dict[str, Any] = {"returns": return_flags, "extreme_returns": len(extreme)}

    if return_flags.get("flagged"):
        issues.append(_issue(
            "STATISTICAL", "PRICE_JUMP", "WARNING",
            f"{return_flags['flagged']} retornos con z robusto atípico.",
            "Pueden reflejar eventos reales o problemas de datos; no se decide automáticamente.",
            "Contrastar con la fuente y con ventanas independientes antes de concluir.",
            evidence=return_flags,
        ))
    if len(extreme):
        issues.append(_issue(
            "STATISTICAL", "EXTREME_RETURN", "WARNING",
            f"{len(extreme)} retornos absolutos por encima de {config.extreme_return_threshold}.",
            "Pueden dominar métricas de rentabilidad y drawdown.",
            "Evaluar el impacto en OOS sin eliminar observaciones.",
            evidence={
                "count": len(extreme),
                "samples": [
                    {"index": str(label), "return": float(value)}
                    for label, value in list(extreme.items())[:5]
                ],
            },
        ))

    volume = pd.to_numeric(df.get("volume", pd.Series(dtype=float)), errors="coerce")
    volume_flags = _robust_flags(
        np.log1p(volume.where(volume >= 0)), config.volume_mad_threshold, config.min_stat_samples
    )
    metrics["volume"] = volume_flags
    if volume_flags.get("flagged"):
        issues.append(_issue(
            "STATISTICAL", "VOLUME_ANOMALY", "WARNING",
            f"{volume_flags['flagged']} valores de volumen con z robusto atípico.",
            "Pueden sesgar VWAP, vol_zscore y filtros de liquidez.",
            "Verificar eventos de mercado antes de atribuirlos a corrupción.",
            evidence=volume_flags,
        ))

    if "timestamp" in df.columns:
        stamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce").dropna()
        deltas = stamps.diff().dt.total_seconds().dropna()
        changes = int((np.abs(deltas.diff()) > deltas.median() * config.gap_ratio_warning).sum()) \
            if not deltas.empty else 0
        metrics["frequency_changes"] = changes
        if changes:
            issues.append(_issue(
                "STATISTICAL", "FREQUENCY_CHANGE", "WARNING",
                f"{changes} cambios abruptos de frecuencia.",
                "La ventana temporal puede no representar el intervalo declarado.",
                "Revisar discontinuidades antes de agregar temporalidades.",
                evidence={"count": changes},
            ))

    if len(close.dropna()) >= config.min_stat_samples * 2:
        chunk = max(config.min_stat_samples, len(close) // 10)
        medians = close.dropna().rolling(chunk, min_periods=chunk).median().dropna()
        shifts = medians.diff().dropna()
        global_median = float(np.median(close.dropna().to_numpy()))
        mad = float(np.median(np.abs(close.dropna().to_numpy() - global_median))) or 1.0
        big_shifts = shifts[np.abs(shifts) > config.distribution_shift_threshold * 1.4826 * mad]
        metrics["distribution_shifts"] = len(big_shifts)
        if len(big_shifts):
            issues.append(_issue(
                "STATISTICAL", "DISTRIBUTION_SHIFT", "WARNING",
                f"{len(big_shifts)} desplazamientos bruscos de la mediana móvil.",
                "La distribución de precios no es homogénea en el periodo.",
                "Segmentar el análisis por periodo antes de sacar conclusiones.",
                evidence={"count": len(big_shifts), "samples": [
                    {"index": str(label), "shift": float(value)}
                    for label, value in list(big_shifts.items())[:5]
                ]},
            ))
    return issues, metrics


# ---------------------------------------------------------------------------
# Cross-timeframe consistency
# ---------------------------------------------------------------------------


def analyze_cross_timeframe(
    low: pd.DataFrame,
    high: pd.DataFrame,
    config: DataQualityConfig,
    *,
    low_timeframe: str,
    high_timeframe: str,
) -> tuple[list[DataQualityIssue], dict[str, Any]]:
    """Compare 1m/5m using candle OPEN timestamps in UTC.

    A 5m bar labelled ``t`` covers ``[t, t + 5m)``; aggregation therefore uses
    ``label="left", closed="left"`` and an exact match at ``t`` is allowed.
    """

    issues: list[DataQualityIssue] = []
    interval = TIMEFRAME_SECONDS.get(high_timeframe)
    if interval is None:
        return issues, {"status": "unsupported_timeframe"}
    high_stamps = pd.to_datetime(high["timestamp"], utc=True, errors="coerce").dropna()
    high_seconds = high_stamps.to_numpy(dtype="datetime64[s]").astype("int64")
    misaligned = int((high_seconds % interval != 0).sum())
    metrics: dict[str, Any] = {"misaligned_high_timestamps": misaligned}
    if misaligned:
        issues.append(_issue(
            "CROSS_TIMEFRAME", "MISALIGNED_BOUNDARY", "WARNING",
            f"{misaligned} timestamps de {high_timeframe} no están alineados al límite de vela.",
            "La agregación desde la temporalidad menor no es comparable.",
            "Verificar la convención de la fuente antes de agregar.",
            evidence={"count": misaligned},
        ))

    low_copy = low.copy()
    high_copy = high.copy()
    low_copy["timestamp"] = pd.to_datetime(low_copy["timestamp"], utc=True, errors="coerce")
    high_copy["timestamp"] = pd.to_datetime(high_copy["timestamp"], utc=True, errors="coerce")
    low_copy = low_copy.dropna(subset=["timestamp"]).sort_values("timestamp")
    high_copy = high_copy.dropna(subset=["timestamp"]).sort_values("timestamp")
    rule = f"{interval}s"
    aggregated = (
        low_copy.set_index("timestamp")
        .resample(rule, label="left", closed="left")
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            source_rows=("close", "size"),
        )
        .dropna(subset=["open"])
    )
    joined = aggregated.join(
        high_copy.set_index("timestamp")[["open", "high", "low", "close", "volume"]],
        how="inner",
        suffixes=("_agg", "_high"),
    )
    expected_rows_per_bar = max(1, interval // TIMEFRAME_SECONDS.get(low_timeframe, 60))
    incomplete = joined[joined["source_rows"] < expected_rows_per_bar]
    metrics.update({
        "high_bars": len(high_copy),
        "matched_bars": len(joined),
        "common_coverage": len(joined) / len(high_copy) if len(high_copy) else 0.0,
        "incomplete_bars": len(incomplete),
        "expected_low_rows_per_bar": expected_rows_per_bar,
    })
    if len(high_copy) and len(joined) < len(high_copy):
        issues.append(_issue(
            "CROSS_TIMEFRAME", "COVERAGE_MISMATCH", "WARNING",
            f"Solo {len(joined)} de {len(high_copy)} velas de {high_timeframe} "
            "tienen contrapartida agregada.",
            "La cobertura común incompleta limita la validación cruzada.",
            "Ampliar el historial de la temporalidad menor o revisar huecos.",
            evidence={
                "matched": len(joined), "high_bars": len(high_copy),
                "missing": len(high_copy) - len(joined),
            },
        ))
    if len(incomplete):
        issues.append(_issue(
            "CROSS_TIMEFRAME", "INCOMPLETE_BAR", "WARNING",
            f"{len(incomplete)} velas agregadas tienen menos de {expected_rows_per_bar} filas.",
            "El OHLC agregado no representa una vela completa.",
            "Excluir esas velas de la comparación o revisar la fuente.",
            evidence={"count": len(incomplete), "expected_rows": expected_rows_per_bar},
        ))

    ohlc_mismatches: list[dict[str, Any]] = []
    for column in ("open", "high", "low", "close"):
        agg = joined[f"{column}_agg"]
        original = joined[f"{column}_high"]
        diff = (agg - original).abs() / original.abs().replace(0, np.nan)
        flagged = diff[diff > config.cross_tf_relative_tolerance]
        for label, value in list(flagged.items())[:5]:
            ohlc_mismatches.append({
                "timestamp": _iso(label), "field": column,
                "relative_diff": float(value), "aggregated": float(agg.loc[label]),
                "original": float(original.loc[label]),
            })
        metrics[f"{column}_mismatches"] = len(flagged)
    if ohlc_mismatches:
        issues.append(_issue(
            "CROSS_TIMEFRAME", "OHLC_MISMATCH", "WARNING",
            f"{sum(int(metrics.get(f'{c}_mismatches', 0)) for c in ('open','high','low','close'))} "
            "campos OHLC difieren tras agregar.",
            "Una de las dos temporalidades puede estar desalineada o incompleta.",
            "Localizar las velas afectadas y verificar la convención de cierre.",
            evidence={"samples": ohlc_mismatches[:10]},
        ))

    volume_diff = (joined["volume_agg"] - joined["volume_high"]).abs() / \
        joined["volume_high"].abs().replace(0, np.nan)
    volume_flagged = volume_diff[volume_diff > config.cross_tf_volume_tolerance]
    metrics["volume_mismatches"] = len(volume_flagged)
    if len(volume_flagged):
        issues.append(_issue(
            "CROSS_TIMEFRAME", "VOLUME_MISMATCH", "WARNING",
            f"{len(volume_flagged)} velas tienen volumen agregado distinto.",
            "Las métricas de volumen pueden diferir entre temporalidades.",
            "Verificar suma de volumen y velas incompletas.",
            evidence={"count": len(volume_flagged), "samples": [
                {"timestamp": _iso(label), "relative_diff": float(value)}
                for label, value in list(volume_flagged.items())[:5]
            ]},
        ))
    return issues, metrics


# ---------------------------------------------------------------------------
# Policy and report
# ---------------------------------------------------------------------------


def evaluate_eligibility(
    issues: list[DataQualityIssue],
    config: DataQualityConfig,
) -> tuple[str, bool, tuple[str, ...]]:
    """Explicit, configurable eligibility policy."""

    blocking: list[str] = []
    critical = [i for i in issues if i.severity == "CRITICAL"]
    blocking.extend(f"{i.issue_id}: {i.description}" for i in critical)
    high = [i for i in issues if i.severity == "HIGH"]
    blocking_high = [
        i for i in high if i.category in config.high_block_categories
    ] if config.block_on_high else []
    blocking.extend(f"{i.issue_id}: {i.description}" for i in blocking_high)
    if blocking:
        return "BLOCKED", False, tuple(blocking)
    if high:
        return "PASS_WITH_WARNINGS", True, (
            "HIGH no bloqueante según política; requiere revisión explícita.",
        )
    if any(i.severity == "WARNING" for i in issues):
        return "PASS_WITH_WARNINGS", True, ()
    return "PASS", True, ()


def analyze_dataset(
    df: pd.DataFrame,
    *,
    dataset: str,
    timeframe: str | None = None,
    config: DataQualityConfig | None = None,
    comparison: tuple[pd.DataFrame, str, pd.DataFrame, str] | None = None,
) -> DataQualityReport:
    """Analyze a dataset without modifying it and produce a typed report."""

    config = config or DataQualityConfig()
    resolved_timeframe = timeframe or _infer_timeframe(dataset) or "unknown"
    interval = _expected_interval(df, config)
    checks = [
        "temporal_integrity", "ohlcv_integrity", "statistical_analysis", "eligibility_policy"
    ]
    issues: list[DataQualityIssue] = []
    temporal_issues, temporal_metrics = analyze_temporal_integrity(df, config, interval)
    ohlcv_issues, ohlcv_metrics = analyze_ohlcv_integrity(df, config)
    statistical_issues, statistical_metrics = analyze_statistical(df, config)
    issues.extend([*temporal_issues, *ohlcv_issues, *statistical_issues])
    cross_metrics: dict[str, Any] = {}
    if comparison is not None:
        low, low_tf, high, high_tf = comparison
        cross_issues, cross_metrics = analyze_cross_timeframe(
            low, high, config, low_timeframe=low_tf, high_timeframe=high_tf
        )
        issues.extend(cross_issues)
        checks.append("cross_timeframe_consistency")

    counts = {severity: sum(1 for i in issues if i.severity == severity) for severity in SEVERITIES}
    status, eligible, blocking = evaluate_eligibility(issues, config)
    stamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce") \
        if "timestamp" in df.columns else pd.Series(dtype="datetime64[ns, UTC]")
    rank = {severity: index for index, severity in enumerate(SEVERITIES)}
    ordered = tuple(sorted(issues, key=lambda i: (-rank[i.severity], i.issue_id)))
    return DataQualityReport(
        dataset=dataset,
        timeframe=resolved_timeframe,
        n_rows=len(df),
        period_start=_iso(stamps.min()) if not stamps.empty else None,
        period_end=_iso(stamps.max()) if not stamps.empty else None,
        checks=tuple(checks),
        issues=ordered,
        metrics={
            "severity_counts": counts,
            "temporal": temporal_metrics,
            "ohlcv": ohlcv_metrics,
            "statistical": statistical_metrics,
            "cross_timeframe": cross_metrics,
        },
        research_eligible=eligible,
        eligibility_status=status,
        blocking_reasons=blocking,
        dataset_sha256=dataset_sha256(df),
        validator_identity=validator_identity(config),
    )


def _infer_timeframe(dataset: str) -> str | None:
    match = re.search(r"_(\d+[mhd])\.parquet$", dataset)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def quality_root() -> Path:
    return Path(os.environ.get("TRADINGAI_QUALITY_ROOT", "data/quality")).expanduser().resolve()


class QualityStore:
    """Immutable, versioned and content-addressed quality reports."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else quality_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("quality root must be a directory")

    def report_id(self, report: DataQualityReport) -> str:
        payload = {
            "dataset_sha256": report.dataset_sha256,
            "validator_identity_hash": report.validator_identity["identity_hash"],
        }
        return REPORT_PREFIX + hashlib.sha256(canonical_bytes(payload)).hexdigest()[:16]

    def _path(self, report_id: str) -> Path:
        if not re.fullmatch(r"QR-[A-Za-z0-9]{1,64}", report_id):
            raise ValueError("invalid quality report id")
        path = (self.root / f"{report_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("quality path escapes the store root")
        return path

    def save_report(self, report: DataQualityReport) -> Path:
        content = _jsonable(report.to_dict())
        payload = {
            "schema_version": QUALITY_SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(self.report_id(report))
        if path.exists():
            raise DuplicateQualityError(f"quality report already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_quality_", suffix=".json", delete=False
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

    def load_report(self, report_id: str) -> dict[str, Any]:
        path = self._path(report_id)
        if not path.exists():
            raise QualityError(f"quality report not found: {report_id}")
        return self._load(path)

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptQualityError(f"unreadable quality report: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != QUALITY_SCHEMA_VERSION:
            raise CorruptQualityError("unsupported quality schema")
        content = payload.get("content")
        if not isinstance(content, dict):
            raise CorruptQualityError("missing quality content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptQualityError("content hash mismatch")
        return payload

    def list_reports(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{REPORT_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )

    def find_by_dataset(self, dataset_hash: str) -> dict[str, Any] | None:
        for report_id in self.list_reports():
            payload = self.load_report(report_id)
            if (payload.get("content") or {}).get("dataset_sha256") == dataset_hash:
                return payload
        return None
