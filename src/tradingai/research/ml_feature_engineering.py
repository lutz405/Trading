"""Causal feature engineering R1 for ML training.

Deterministic, documented features built from OHLCV only.  Every feature
carries its formula, parameters, lookback, source columns and temporal
availability.  No operation looks forward: rolling windows are trailing,
``shift`` uses positive lags, and no scaler is fitted on the full dataset.

This module is a consumer/infrastructure layer: it never trains, predicts or
modifies historic evidence.  New feature names are *not* injected into the
protected Temporal Contract lookback table; instead each manifest declares its
own lookbacks and exposes an explicit availability validation.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.features.engineering import build_features
from tradingai.features.indicators import sma
from tradingai.research.ml_temporal_contract import (
    INVALID,
    NOT_VERIFIABLE,
    VERIFIED,
    canonical_bytes,
    content_sha256,
)

FEATURE_ENGINEERING_VERSION = "1.0.0"
SCHEMA_VERSION = 1
RECORD_PREFIX = "FM1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

CLOSE = "CLOSE"
OPEN = "OPEN"
VALID_INSTANTS = (OPEN, CLOSE)
NOT_AVAILABLE = "NOT_AVAILABLE"
NAN_POLICY = "warmup_nan_preserved_inf_to_nan"

BASELINE_COLUMNS = (
    "close", "ret_1", "log_ret_1", "sma_20", "ema_20", "rsi_14",
    "macd", "macd_signal", "macd_hist", "atr_14", "bb_upper", "bb_mid",
    "bb_lower", "adx_14", "vwap", "vol_mean", "vol_rel", "vol_pct_change",
    "vol_zscore", "vol_anomaly", "high_low_range", "close_open_diff",
)
REQUIRED_OHLCV = ("timestamp", "open", "high", "low", "close", "volume")


class FeatureEngineeringError(Exception):
    """Base error for feature engineering."""


class IncompleteProfileError(FeatureEngineeringError):
    """Raised when required columns are absent or invalid."""


class DuplicateManifestError(FeatureEngineeringError):
    """Raised when a manifest already exists."""


class CorruptManifestError(FeatureEngineeringError):
    """Raised when a stored manifest fails validation."""


ComputeFn = Callable[[pd.DataFrame, dict[str, pd.Series]], pd.Series]


def _implementation_identity(fn: ComputeFn) -> str:
    """Hash the real implementation source, not a free-form description."""

    try:
        source = inspect.getsource(fn)
    except (OSError, TypeError):
        source = getattr(fn, "__qualname__", repr(fn))
    return hashlib.sha256(
        f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', '')}\n{source}"
        .encode()
    ).hexdigest()


@dataclass(frozen=True)
class FeatureDefinition:
    name: str
    category: str
    formula: str
    parameters: dict[str, Any]
    lookback: int
    source_columns: tuple[str, ...]
    availability: str
    nan_policy: str
    version: str
    implementation_identity: str
    compute: ComputeFn = field(repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "formula": self.formula,
            "parameters": dict(self.parameters),
            "lookback": int(self.lookback),
            "source_columns": list(self.source_columns),
            "availability": self.availability,
            "nan_policy": self.nan_policy,
            "version": self.version,
            "implementation_identity": self.implementation_identity,
        }


@dataclass(frozen=True)
class FeatureSet:
    name: str
    version: str
    definitions: tuple[FeatureDefinition, ...]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.definitions)


@dataclass(frozen=True)
class FeatureManifest:
    feature_set: str
    version: str
    definitions: tuple[FeatureDefinition, ...]
    code_identity_hash: str
    manifest_hash: str

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.definitions)

    @property
    def lookbacks(self) -> dict[str, int]:
        return {item.name: item.lookback for item in self.definitions}

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_set": self.feature_set,
            "version": self.version,
            "features": [item.to_dict() for item in self.definitions],
            "code_identity_hash": self.code_identity_hash,
            "manifest_hash": self.manifest_hash,
            "identity": feature_engineering_identity(),
        }


@dataclass(frozen=True)
class FeatureEngineeringResult:
    frame: pd.DataFrame
    manifest: FeatureManifest
    availability: dict[str, Any]
    diagnostics: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest": self.manifest.to_dict(),
            "availability": self.availability,
            "diagnostics": self.diagnostics,
        }


class FeatureRegistry:
    def __init__(self) -> None:
        self._definitions: dict[str, FeatureDefinition] = {}

    def register(self, definition: FeatureDefinition) -> None:
        if definition.name in self._definitions:
            raise FeatureEngineeringError(f"feature already registered: {definition.name}")
        self._definitions[definition.name] = definition

    def get(self, name: str) -> FeatureDefinition:
        try:
            return self._definitions[name]
        except KeyError as exc:
            raise FeatureEngineeringError(f"unknown feature: {name}") from exc

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._definitions))

    def definitions(self) -> tuple[FeatureDefinition, ...]:
        return tuple(self._definitions[name] for name in self.names())

    def subset(self, names: Sequence[str]) -> FeatureSet:
        return FeatureSet(
            name="custom", version=FEATURE_ENGINEERING_VERSION,
            definitions=tuple(self.get(name) for name in names),
        )


# ---------------------------------------------------------------------------
# Compute functions (all trailing/retrospective)
# ---------------------------------------------------------------------------


def _from_cache(name: str) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        return cache[name].copy()
    compute.__name__ = f"cached_{name}"
    return compute


def _log_return(lag: int) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        return np.log(cache["close"] / cache["close"].shift(lag))
    compute.__name__ = f"log_return_{lag}"
    return compute


def _momentum(lag: int) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        return cache["close"] / cache["close"].shift(lag) - 1.0
    compute.__name__ = f"momentum_{lag}"
    return compute


def _change(source: str, lag: int = 1) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        return cache[source].diff(lag)
    compute.__name__ = f"change_{source}_{lag}"
    return compute


def _rolling_std(lag: int, ddof: int) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        return cache["log_ret_1"].rolling(lag, min_periods=lag).std(ddof=ddof)
    compute.__name__ = f"rolling_std_{lag}_{ddof}"
    return compute


def _vol_ratio(fast: int, slow: int) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        fast_series = cache[f"realized_vol_{fast}"]
        slow_series = cache[f"realized_vol_{slow}"]
        return fast_series / slow_series.replace(0, np.nan)
    compute.__name__ = f"vol_ratio_{fast}_{slow}"
    return compute


def _candle_body_rel(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
    return (cache["close"] - cache["open"]).abs() / cache["close"].replace(0, np.nan)


def _candle_range(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
    return (cache["high"] - cache["low"]) / cache["close"].replace(0, np.nan)


def _upper_wick(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
    top = pd.concat([cache["open"], cache["close"]], axis=1).max(axis=1)
    return (cache["high"] - top) / (cache["high"] - cache["low"]).replace(0, np.nan)


def _lower_wick(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
    bottom = pd.concat([cache["open"], cache["close"]], axis=1).min(axis=1)
    return (bottom - cache["low"]) / (cache["high"] - cache["low"]).replace(0, np.nan)


def _close_position(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
    return (cache["close"] - cache["low"]) / (cache["high"] - cache["low"]).replace(0, np.nan)


def _body_range_ratio(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
    return (cache["close"] - cache["open"]).abs() / \
        (cache["high"] - cache["low"]).replace(0, np.nan)


def _volume_trend(window: int) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        mean = cache["volume"].rolling(window, min_periods=window).mean()
        return (cache["volume"] - cache["volume"].shift(window)) / (window * mean.replace(0, np.nan))
    compute.__name__ = f"volume_trend_{window}"
    return compute


def _volume_return_corr(window: int) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        return cache["volume"].pct_change().rolling(window, min_periods=window).corr(
            cache["log_ret_1"]
        )
    compute.__name__ = f"volume_return_corr_{window}"
    return compute


def _distance_to_sma(window: int) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        return cache["close"] / cache[f"sma_{window}"].replace(0, np.nan) - 1.0
    compute.__name__ = f"distance_to_sma_{window}"
    return compute


def _sma_slope(window: int) -> ComputeFn:
    def compute(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
        series = cache[f"sma_{window}"]
        return series.diff(window) / series.shift(window).replace(0, np.nan)
    compute.__name__ = f"sma_slope_{window}"
    return compute


def _sma_spread(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
    return cache["sma_20"] / cache["ema_20"].replace(0, np.nan) - 1.0


def _trend_strength(df: pd.DataFrame, cache: dict[str, pd.Series]) -> pd.Series:
    norm = (cache["atr_14"] / cache["close"].replace(0, np.nan)).replace(0, np.nan)
    return (cache["close"] / cache["sma_20"] - 1.0).abs() / norm


# ---------------------------------------------------------------------------
# Registry and versioned profiles
# ---------------------------------------------------------------------------


def _definition(
    name: str, category: str, formula: str, parameters: dict[str, Any],
    lookback: int, source_columns: tuple[str, ...], compute: ComputeFn,
) -> FeatureDefinition:
    return FeatureDefinition(
        name=name, category=category, formula=formula, parameters=parameters,
        lookback=lookback, source_columns=source_columns, availability=CLOSE,
        nan_policy=NAN_POLICY, version=FEATURE_ENGINEERING_VERSION,
        implementation_identity=_implementation_identity(compute), compute=compute,
    )


def build_registry() -> FeatureRegistry:
    registry = FeatureRegistry()
    for name in BASELINE_COLUMNS:
        registry.register(_definition(
            name=name, category="baseline",
            formula="features.engineering.build_features (indicadores existentes)",
            parameters={}, lookback=_baseline_lookback(name),
            source_columns=("open", "high", "low", "close", "volume"),
            compute=_from_cache(name),
        ))
    for lag in (1, 3, 6, 12, 24):
        if lag != 1:  # log_ret_1 is already provided by the baseline family
            registry.register(_definition(
                name=f"log_ret_{lag}", category="returns_momentum",
                formula=f"log(close / close.shift({lag}))", parameters={"lag": lag},
                lookback=lag + 1, source_columns=("close",),
                compute=_log_return(lag),
            ))
        registry.register(_definition(
            name=f"momentum_{lag}", category="returns_momentum",
            formula=f"close / close.shift({lag}) - 1",
            parameters={"lag": lag}, lookback=lag + 1,
            source_columns=("close",), compute=_momentum(lag),
        ))
        if lag > 1:
            registry.register(_definition(
                name=f"momentum_change_{lag}", category="returns_momentum",
                formula=f"momentum_{lag}.diff(1)", parameters={"lag": lag},
                lookback=lag + 2, source_columns=("close",),
                compute=_change(f"momentum_{lag}"),
            ))
    registry.register(_definition(
        name="return_acceleration", category="returns_momentum",
        formula="log_ret_1.diff(1)", parameters={}, lookback=3,
        source_columns=("close",), compute=_change("log_ret_1"),
    ))
    for window in (6, 12, 24, 48):
        registry.register(_definition(
            name=f"realized_vol_{window}", category="volatility",
            formula=f"std(log_ret_1, {window}, ddof=0)",
            parameters={"window": window, "ddof": 0}, lookback=window + 1,
            source_columns=("close",), compute=_rolling_std(window, 0),
        ))
        registry.register(_definition(
            name=f"return_std_{window}", category="volatility",
            formula=f"std(log_ret_1, {window}, ddof=1)",
            parameters={"window": window, "ddof": 1}, lookback=window + 1,
            source_columns=("close",), compute=_rolling_std(window, 1),
        ))
        registry.register(_definition(
            name=f"vol_change_{window}", category="volatility",
            formula=f"realized_vol_{window}.diff(1)", parameters={"window": window},
            lookback=window + 2, source_columns=("close",),
            compute=_change(f"realized_vol_{window}"),
        ))
    registry.register(_definition(
        name="range_rel", category="volatility",
        formula="(high - low) / close", parameters={}, lookback=1,
        source_columns=("high", "low", "close"), compute=_candle_range,
    ))
    registry.register(_definition(
        name="vol_ratio_24_48", category="volatility",
        formula="realized_vol_24 / realized_vol_48",
        parameters={"fast": 24, "slow": 48}, lookback=49,
        source_columns=("close",), compute=_vol_ratio(24, 48),
    ))
    candle = (
        ("candle_body_rel", "(close - open).abs() / close", _candle_body_rel),
        ("candle_range", "(high - low) / close", _candle_range),
        ("upper_wick_rel", "(high - max(open,close)) / (high-low)", _upper_wick),
        ("lower_wick_rel", "(min(open,close)-low) / (high-low)", _lower_wick),
        ("close_position", "(close-low) / (high-low)", _close_position),
        ("body_range_ratio", "(close-open).abs() / (high-low)", _body_range_ratio),
    )
    for name, formula, compute in candle:
        registry.register(_definition(
            name=name, category="candle_structure", formula=formula,
            parameters={}, lookback=1,
            source_columns=("open", "high", "low", "close"), compute=compute,
        ))
    for window in (6, 12, 24):
        registry.register(_definition(
            name=f"volume_trend_{window}", category="volume",
            formula=f"(volume - volume.shift({window})) / ({window} * mean(volume,{window}))",
            parameters={"window": window}, lookback=window + 1,
            source_columns=("volume",), compute=_volume_trend(window),
        ))
        registry.register(_definition(
            name=f"volume_return_corr_{window}", category="volume",
            formula=f"corr(volume.pct_change(), log_ret_1, {window})",
            parameters={"window": window}, lookback=window + 2,
            source_columns=("volume", "close"), compute=_volume_return_corr(window),
        ))
    for window in (20, 48):
        registry.register(_definition(
            name=f"dist_to_sma_{window}", category="trend",
            formula=f"close / sma_{window} - 1", parameters={"window": window},
            lookback=window, source_columns=("close",),
            compute=_distance_to_sma(window),
        ))
        registry.register(_definition(
            name=f"sma_slope_{window}", category="trend",
            formula=f"(sma_{window} - sma_{window}.shift({window})) / sma_{window}.shift({window})",
            parameters={"window": window}, lookback=2 * window,
            source_columns=("close",), compute=_sma_slope(window),
        ))
    registry.register(_definition(
        name="sma_spread", category="trend", formula="sma_20 / ema_20 - 1",
        parameters={}, lookback=20, source_columns=("close",), compute=_sma_spread,
    ))
    registry.register(_definition(
        name="trend_strength", category="trend",
        formula="abs(close / sma_20 - 1) / (atr_14 / close)",
        parameters={}, lookback=28, source_columns=("close", "high", "low"),
        compute=_trend_strength,
    ))
    return registry


def _baseline_lookback(name: str) -> int:
    # Conservative documented lookbacks, mirroring strategy_validation.
    values = {
        "close": 1, "ret_1": 2, "log_ret_1": 2, "sma_20": 20, "ema_20": 20,
        "rsi_14": 14, "macd": 34, "macd_signal": 34, "macd_hist": 34,
        "atr_14": 28, "adx_14": 28, "bb_upper": 20, "bb_mid": 20,
        "bb_lower": 20, "vwap": 1, "vol_mean": 20, "vol_rel": 20,
        "vol_pct_change": 2, "vol_zscore": 20, "vol_anomaly": 20,
        "high_low_range": 1, "close_open_diff": 1,
    }
    return values[name]


REGISTRY = build_registry()


def _registry_definitions() -> dict[str, FeatureDefinition]:
    return {item.name: item for item in REGISTRY.definitions()}


MOMENTUM_COLUMNS = tuple(
    name for name, item in _registry_definitions().items()
    if item.category == "returns_momentum"
)
VOLATILITY_COLUMNS = tuple(
    name for name, item in _registry_definitions().items()
    if item.category == "volatility"
)
CANDLE_COLUMNS = tuple(
    name for name, item in _registry_definitions().items()
    if item.category == "candle_structure"
)
VOLUME_COLUMNS = tuple(
    name for name, item in _registry_definitions().items()
    if item.category == "volume"
)
TREND_COLUMNS = tuple(
    name for name, item in _registry_definitions().items()
    if item.category == "trend"
)

PROFILES: dict[str, tuple[str, ...]] = {
    "baseline_r1": BASELINE_COLUMNS,
    "momentum_r1": BASELINE_COLUMNS + MOMENTUM_COLUMNS,
    "volatility_r1": BASELINE_COLUMNS + VOLATILITY_COLUMNS,
    "candle_structure_r1": BASELINE_COLUMNS + CANDLE_COLUMNS,
    "volume_r1": BASELINE_COLUMNS + VOLUME_COLUMNS,
    "trend_r1": BASELINE_COLUMNS + TREND_COLUMNS,
    "combined_r1": BASELINE_COLUMNS + MOMENTUM_COLUMNS + VOLATILITY_COLUMNS
    + CANDLE_COLUMNS + VOLUME_COLUMNS + TREND_COLUMNS,
}


def get_profile(name: str) -> FeatureSet:
    try:
        columns = PROFILES[name]
    except KeyError as exc:
        raise FeatureEngineeringError(f"unknown feature profile: {name}") from exc
    return FeatureSet(
        name=name, version=FEATURE_ENGINEERING_VERSION,
        definitions=tuple(REGISTRY.get(column) for column in columns),
    )


def build_manifest(profile: FeatureSet) -> FeatureManifest:
    payload = {
        "feature_set": profile.name,
        "version": profile.version,
        "features": [item.to_dict() for item in profile.definitions],
        "code_identity_hash": feature_engineering_identity()["identity_hash"],
    }
    return FeatureManifest(
        feature_set=profile.name, version=profile.version,
        definitions=profile.definitions,
        code_identity_hash=str(payload["code_identity_hash"]),
        manifest_hash=content_sha256(payload),
    )


# ---------------------------------------------------------------------------
# Validation, construction and diagnostics
# ---------------------------------------------------------------------------


def validate_feature_input(df: pd.DataFrame) -> None:
    missing = [column for column in REQUIRED_OHLCV if column not in df.columns]
    if missing:
        raise IncompleteProfileError(f"missing columns: {missing}")
    if df.empty:
        raise IncompleteProfileError("empty OHLCV frame")
    stamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    if stamps.isna().any():
        raise FeatureEngineeringError("invalid timestamps")
    if stamps.duplicated().any():
        raise FeatureEngineeringError("duplicate timestamps")
    if not stamps.is_monotonic_increasing:
        raise FeatureEngineeringError("timestamps are not ordered")
    numeric = df[["open", "high", "low", "close", "volume"]].apply(
        pd.to_numeric, errors="coerce"
    )
    if not np.isfinite(numeric.to_numpy(dtype=float, na_value=np.nan)).all():
        raise FeatureEngineeringError("non-finite OHLCV values")


def _sanitize(series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(series, errors="coerce")
    return numeric.replace([np.inf, -np.inf], np.nan)


def availability_view(manifest: FeatureManifest, decision_instant: str) -> dict[str, Any]:
    instant = str(decision_instant).upper()
    if instant not in VALID_INSTANTS:
        raise FeatureEngineeringError(f"invalid decision instant: {decision_instant}")
    return {
        "decision_instant": instant,
        "features": {
            item.name: {
                "availability": item.availability,
                "lookback": item.lookback,
                "status": VERIFIED if instant == CLOSE else NOT_VERIFIABLE,
                "reason": None if instant == CLOSE else (
                    "la feature usa la barra actual; requiere desplazamiento OPEN"
                ),
            }
            for item in manifest.definitions
        },
        "note": (
            "CLOSE: disponible al cierre de la barra. OPEN: se requiere el "
            "desplazamiento explícito de una barra."
        ),
    }


def validate_with_temporal_contract(
    manifest: FeatureManifest, contract: Mapping[str, Any]
) -> dict[str, Any]:
    """Consumer-side check; never mutates Temporal Contract R2."""

    status = contract.get("temporal_validation_status")
    if status != VERIFIED:
        return {
            "status": NOT_VERIFIABLE if status == NOT_VERIFIABLE else INVALID,
            "reason": "contrato temporal no verificado",
        }
    unknown = [
        name for name in manifest.names
        if contract.get("feature_provenance_status") != VERIFIED
    ]
    return {
        "status": VERIFIED if not unknown else NOT_VERIFIABLE,
        "features_checked": len(manifest.names),
        "max_lookback": max(manifest.lookbacks.values()),
        "regime_source_identity": contract.get("regime_source_identity"),
        "reason": None if not unknown else "procedencia de features no verificada en el contrato",
    }


def build_profile_frame(
    df: pd.DataFrame,
    profile_name: str,
    *,
    decision_instant: str = CLOSE,
) -> FeatureEngineeringResult:
    """Build one versioned profile without mutating the input frame."""

    instant = str(decision_instant).upper()
    if instant not in VALID_INSTANTS:
        raise FeatureEngineeringError(f"invalid decision instant: {decision_instant}")
    validate_feature_input(df)
    profile = get_profile(profile_name)
    manifest = build_manifest(profile)
    source = build_features(df)
    cache = {column: source[column].copy() for column in source.columns}
    for window in (48,):
        name = f"sma_{window}"
        if name not in cache:
            cache[name] = sma(cache["close"], window)

    volume = pd.to_numeric(df["volume"], errors="coerce").replace([np.inf, -np.inf], np.nan)
    volume_valid = bool(volume.notna().any() and (volume > 0).any())
    frame = source.copy()
    skipped: list[str] = []
    for definition in manifest.definitions:
        if definition.name in frame.columns:
            continue
        if definition.category == "volume" and not volume_valid:
            skipped.append(definition.name)
            continue
        series = _sanitize(definition.compute(df, cache))
        cache[definition.name] = series
        frame[definition.name] = series.reindex(frame.index)

    if instant == OPEN:
        for name in manifest.names:
            if name in frame.columns:
                frame[name] = frame[name].shift(1)

    nan_counts = {
        name: int(frame[name].isna().sum()) for name in manifest.names if name in frame.columns
    }
    inf_counts = {
        name: int(np.isinf(pd.to_numeric(frame[name], errors="coerce").to_numpy(
            dtype=float, na_value=np.nan
        )).sum())
        for name in manifest.names if name in frame.columns
    }
    diagnostics = {
        "n_rows": len(frame),
        "columns": list(frame.columns),
        "nan_counts": nan_counts,
        "inf_counts": inf_counts,
        "coverage": {
            name: float(1 - count / len(frame)) if len(frame) else 0.0
            for name, count in nan_counts.items()
        },
        "skipped_features": skipped,
        "index_preserved": bool(frame.index.equals(df.index)),
        "timestamps_preserved": bool(
            "timestamp" in frame.columns
            and frame["timestamp"].equals(df["timestamp"])
        ),
        "correlations": feature_correlations(frame, manifest.names),
        "note": (
            "Correlaciones Son diagnósticos descriptivos, no evidencia de capacidad predictiva."
        ),
    }
    return FeatureEngineeringResult(
        frame=frame, manifest=manifest,
        availability=availability_view(manifest, instant),
        diagnostics=diagnostics,
    )


def feature_correlations(
    frame: pd.DataFrame, names: Sequence[str]
) -> dict[str, Any]:
    columns = [name for name in names if name in frame.columns]
    matrix = frame[columns].replace([np.inf, -np.inf], np.nan).dropna()
    if matrix.shape[0] < 3 or len(columns) < 2:
        return {"status": NOT_AVAILABLE, "reason": "muestras insuficientes"}
    corr = matrix.corr()
    redundant = [
        {
            "left": columns[index],
            "right": columns[other],
            "correlation": float(corr.iloc[index, other]),
        }
        for index in range(len(columns))
        for other in range(index + 1, len(columns))
        if abs(float(corr.iloc[index, other])) >= 0.98
    ]
    return {
        "status": VERIFIED,
        "matrix": {
            left: {right: float(corr.loc[left, right]) for right in columns}
            for left in columns
        },
        "redundant_pairs": redundant,
        "threshold": 0.98,
    }


# ---------------------------------------------------------------------------
# Manifest persistence
# ---------------------------------------------------------------------------


def feature_manifest_root() -> Path:
    explicit = os.environ.get("TRADINGAI_FEATURE_MANIFEST_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "feature_manifests").resolve()


class FeatureManifestStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else feature_manifest_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("feature manifest root must be a directory")

    def _path(self, manifest_id: str) -> Path:
        if not isinstance(manifest_id, str) or not ID_PATTERN.fullmatch(manifest_id):
            raise ValueError("invalid manifest id")
        path = (self.root / f"{manifest_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("manifest path escapes the store root")
        return path

    def save(self, manifest: FeatureManifest) -> Path:
        record = manifest.to_dict()
        manifest_id = f"{RECORD_PREFIX}{manifest.manifest_hash[:16]}"
        record["manifest_id"] = manifest_id
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": record,
            "content_sha256": content_sha256(record),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(manifest_id)
        if path.exists():
            raise DuplicateManifestError(f"manifest already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_fm1_", suffix=".json", delete=False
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
            raise CorruptManifestError(f"unreadable manifest: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptManifestError("unsupported manifest schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "manifest_hash" not in content:
            raise CorruptManifestError("missing manifest content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptManifestError("manifest hash mismatch")
        return payload

    def load(self, manifest_id: str) -> dict[str, Any]:
        path = self._path(manifest_id)
        if not path.exists():
            raise FeatureEngineeringError(f"manifest not found: {manifest_id}")
        return self._load(path)

    def list_manifests(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{RECORD_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )


def feature_engineering_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "feature_engineering_version": FEATURE_ENGINEERING_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "profiles": sorted(PROFILES),
        "categories": sorted({item.category for item in REGISTRY.definitions()}),
        "availability": list(VALID_INSTANTS),
        "nan_policy": NAN_POLICY,
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity
