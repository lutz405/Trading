"""Integrated, temporally safe ML training pipeline (historical research only).

This module orchestrates existing ML building blocks; it does not reimplement
labels, models, metrics, calibration or walk-forward.  It adds the missing
pieces: an explicit target specification, strict train/validation/test with
purge and embargo, interpretable baselines, a versioned training store with
verifiable model artifacts, and a service-friendly report.

No live trading, no broker, no orders.  Classification metrics are never
presented as evidence of profitability.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import joblib
import numpy as np
import pandas as pd
from sklearn.dummy import DummyClassifier, DummyRegressor
from sklearn.ensemble import RandomForestRegressor
from sklearn.linear_model import LinearRegression, LogisticRegression
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

from tradingai.backtesting.telemetry import canonical_bytes, content_sha256
from tradingai.data.validation import validate_ohlcv
from tradingai.features.engineering import build_features
from tradingai.ml import calibration as calibration_module
from tradingai.ml.calibration import Calibrator
from tradingai.ml.labels import make_labels
from tradingai.ml.pipeline import evaluate, train_rf
from tradingai.ml.prediction_capture_r3 import (
    NOT_AVAILABLE,
    PredictionCaptureStoreR3,
    calibrator_artifact_sha256,
    calibrator_identity,
    capture_predictions,
)
from tradingai.ml.prediction_ledger import (
    build_prediction_evidence,
    prediction_ledger_identity,
)
from tradingai.ml.walkforward import run_walk_forward
from tradingai.research import ml_feature_engineering as feature_engineering
from tradingai.research.ml_model_provenance import (
    adapt_decision_instant,
    artifact_bytes,
    artifact_hash,
    build_calibrator_provenance,
    build_model_identity,
)
from tradingai.research.ml_temporal_contract import (
    INVALID,
    NOT_VERIFIABLE,
    VERIFIED,
    TemporalContractStore,
    derive_temporal_contract,
)
from tradingai.research.regimes import RegimeConfig, detect_regimes
from tradingai.research.runner import code_identity

ML_TRAINING_VERSION = "1.0.0"
SCHEMA_VERSION = 1
REPORT_PREFIX = "TR-"
RECORD_SUFFIX = ".json"
MODEL_SUFFIX = ".joblib"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

TARGET_KINDS = ("direction", "return")
MODEL_KINDS = ("baseline", "logistic", "random_forest")

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

TARGET_DEFINITIONS = {
    "direction": (
        "make_labels(close, horizon=h, vol_mult=v): "
        "2=up si close[t+h]/close[t]-1 > vol(t)*v; "
        "0=down si < -vol(t)*v; 1=sideways en otro caso. "
        "vol(t)=std de pct_change en 20 barras. Las últimas h filas son NaN."
    ),
    "return": (
        "future_return[t] = close[t+h]/close[t]-1; objetivo de regresión. "
        "Las últimas h filas son NaN. No se usa señal de estrategia alguna."
    ),
}


class TrainingError(Exception):
    """Base error for the training pipeline."""


class TemporalLeakageError(TrainingError):
    """Raised when temporal separation cannot be guaranteed."""


class InsufficientDataError(TrainingError):
    """Raised when the dataset cannot support a valid training run."""


class DuplicateTrainingError(TrainingError):
    """Raised when a training record or artifact already exists."""


class CorruptTrainingError(TrainingError):
    """Raised when a stored training record or model fails validation."""


@dataclass(frozen=True)
class TargetSpec:
    kind: str = "direction"
    horizon: int = 5
    vol_mult: float = 0.5

    def __post_init__(self) -> None:
        if self.kind not in TARGET_KINDS:
            raise ValueError(f"unsupported target kind: {self.kind}")
        if not isinstance(self.horizon, int) or self.horizon < 1:
            raise ValueError("horizon must be a positive integer")
        if not isinstance(self.vol_mult, (int, float)) or not np.isfinite(self.vol_mult) or self.vol_mult <= 0:
            raise ValueError("vol_mult must be finite and positive")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TrainingConfig:
    dataset: str = ""
    target: TargetSpec = field(default_factory=TargetSpec)
    model: str = "logistic"
    feature_cols: tuple[str, ...] = ("close", "ret_1", "rsi_14", "ema_20", "vol_rel")
    train_fraction: float = 0.5
    validation_fraction: float = 0.2
    gap: int | None = None
    embargo: int | None = None
    seed: int = 42
    rf_params: dict[str, Any] = field(default_factory=lambda: {
        "n_estimators": 50, "max_depth": 4, "random_state": 42, "n_jobs": 1
    })
    logistic_params: dict[str, Any] = field(default_factory=lambda: {
        "max_iter": 500, "C": 1.0, "random_state": 42
    })
    walk_forward: bool = True
    train_window: int = 200
    test_window: int = 50
    step: int = 50
    feature_profile: str | None = None
    feature_candidate_id: str | None = None

    def __post_init__(self) -> None:
        if self.model not in MODEL_KINDS:
            raise ValueError(f"unsupported model: {self.model}")
        if not 0 < self.train_fraction < 1 or not 0 < self.validation_fraction < 1:
            raise ValueError("invalid partition fractions")
        if self.train_fraction + self.validation_fraction >= 1:
            raise ValueError("train + validation must leave a test partition")
        gap = self.horizon if self.gap is None else self.gap
        embargo = self.horizon if self.embargo is None else self.embargo
        if gap < self.horizon or embargo < 0:
            raise ValueError("gap must be >= horizon and embargo must be non-negative")

    @property
    def horizon(self) -> int:
        return self.target.horizon

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("feature_profile", None)
        payload.pop("feature_candidate_id", None)
        if self.feature_profile is not None:
            payload["feature_profile"] = self.feature_profile
        if self.feature_candidate_id is not None:
            payload["feature_candidate_id"] = self.feature_candidate_id
        payload["target"] = self.target.to_dict()
        payload["gap"] = self.gap if self.gap is not None else self.horizon
        payload["embargo"] = self.embargo if self.embargo is not None else self.horizon
        return _jsonable(payload)


@dataclass(frozen=True)
class TrainingReport:
    training_id: str
    config: dict[str, Any]
    dataset_sha256: str
    n_rows: int
    features: tuple[str, ...]
    target: dict[str, Any]
    temporal: dict[str, Any]
    metrics: dict[str, Any]
    walk_forward: dict[str, Any]
    calibration: dict[str, Any]
    evidence: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]
    limitations: tuple[str, ...]
    code_identity: dict[str, str]
    analyzer_identity: dict[str, Any] = field(default_factory=lambda: training_identity())
    feature_candidate: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if self.feature_candidate is None:
            payload.pop("feature_candidate", None)
        payload["features"] = list(self.features)
        payload["evidence"] = list(self.evidence)
        payload["warnings"] = list(self.warnings)
        payload["limitations"] = list(self.limitations)
        return _jsonable(payload)


LIMITATIONS = (
    "Las métricas de clasificación no demuestran rentabilidad.",
    "El test se usa una sola vez para evaluar y nunca para seleccionar hiperparámetros.",
    "La calibración se ajusta solo con validación; si hay pocas muestras queda sin ajustar.",
    "El walk-forward usa la etiqueta de dirección y no admite objetivos de regresión.",
    "Las features se construyen con información disponible al cierre de cada barra.",
    "Los archivos joblib solo deben cargarse si proceden de fuentes locales confiables.",
    (
        "La verificación SHA-256 detecta cambios en los artifacts, pero no acredita la autenticidad "
        "del manifiesto si un tercero puede modificar ambos archivos; no protege contra código "
        "malicioso incluido en un artifact firmado por el propio manifiesto."
    ),
)


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def training_identity(config: TrainingConfig | None = None) -> dict[str, Any]:
    configuration = _jsonable(config.to_dict()) if config else {}
    identity: dict[str, Any] = {
        "analyzer_version": ML_TRAINING_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "configuration": configuration,
        "configuration_sha256": hashlib.sha256(canonical_bytes(configuration)).hexdigest(),
        "code_identity": code_identity(),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(_jsonable(identity))).hexdigest()
    return identity


def dataset_sha256(df: pd.DataFrame) -> str:
    records = df.astype(object).where(pd.notna(df), None).to_dict("records")
    return hashlib.sha256(json.dumps(
        records, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")).hexdigest()


def _finite_frame(df: pd.DataFrame) -> None:
    if df.empty:
        raise InsufficientDataError("empty dataframe")
    if "timestamp" not in df.columns:
        raise InsufficientDataError("missing timestamp column")
    numeric = df.select_dtypes(include=[np.number])
    if numeric.isna().any().any() or not np.isfinite(numeric.to_numpy(dtype=float)).all():
        raise InsufficientDataError("non-finite values in historical data")


def _enrich_frame(df: pd.DataFrame, config: TrainingConfig) -> pd.DataFrame:
    """Default behaviour stays identical; a profile is strictly opt-in."""

    if config.feature_profile is None:
        return build_features(df)
    return feature_engineering.build_profile_frame(df, config.feature_profile).frame


def build_supervised(
    df: pd.DataFrame,
    config: TrainingConfig,
) -> tuple[pd.DataFrame, pd.Series, dict[str, Any]]:
    """Build causal features and a target independent of any strategy signal."""

    clean = validate_ohlcv(df)
    _finite_frame(clean)
    features = _enrich_frame(clean, config)
    missing = [column for column in config.feature_cols if column not in features.columns]
    if missing:
        raise InsufficientDataError(f"missing feature columns: {missing}")
    if config.target.kind == "direction":
        labels = make_labels(
            clean, horizon=config.target.horizon, vol_mult=config.target.vol_mult
        )
        X = features.loc[:, list(config.feature_cols)].copy()
        X["__target__"] = labels
        X = X.dropna()
        if X.empty:
            raise InsufficientDataError("no labeled rows with complete features")
        y = X.pop("__target__").astype(int)
    else:
        close = pd.to_numeric(clean["close"], errors="coerce")
        future = close.shift(-config.target.horizon) / close - 1
        X = features.loc[:, list(config.feature_cols)].copy()
        X["__target__"] = future
        X = X.dropna()
        if X.empty:
            raise InsufficientDataError("no labeled rows with complete features")
        y = X.pop("__target__").astype(float)
    if len(X) < 30:
        raise InsufficientDataError("fewer than 30 labeled rows with complete features")
    if not X.index.equals(y.index):
        raise TrainingError("features and target indices diverged")
    positions = clean.index.get_indexer(X.index)
    if (positions < 0).any():
        raise TrainingError("dataset rows are not present in the source frame")
    metadata = {
        "n_rows": len(X),
        "positions": positions,
        "timestamps": clean.loc[X.index, "timestamp"].astype(str).tolist(),
        "target_definition": TARGET_DEFINITIONS[config.target.kind],
    }
    return X, y, metadata


def temporal_partition(
    source_positions: np.ndarray,
    ordinals: np.ndarray,
    n_rows: int,
    config: TrainingConfig,
) -> dict[str, Any]:
    """Strict chronological split with purge and embargo; fails closed."""

    gap = config.horizon if config.gap is None else config.gap
    embargo = config.horizon if config.embargo is None else config.embargo
    train_end = int(n_rows * config.train_fraction)
    val_end = train_end + int(n_rows * config.validation_fraction)
    val_start = train_end + gap + embargo
    val_end = val_start + int(n_rows * config.validation_fraction)
    test_start = val_end + gap + embargo
    if train_end <= 0 or val_start >= val_end or test_start >= n_rows:
        raise InsufficientDataError("insufficient data for train/validation/test partitions")

    def select(start: int, end: int, purge_horizon: int) -> tuple[np.ndarray, np.ndarray]:
        mask = (
            (source_positions >= start)
            & (source_positions <= end - purge_horizon - 1)
        )
        return source_positions[mask], ordinals[mask]

    train_pos, train_ord = select(0, train_end, config.horizon)
    validation_pos, validation_ord = select(val_start, val_end, config.horizon)
    test_mask = source_positions >= test_start
    test_pos, test_ord = source_positions[test_mask], ordinals[test_mask]
    if min(len(train_pos), len(validation_pos), len(test_pos)) < 2:
        raise InsufficientDataError("partition has fewer than two usable observations")
    if train_pos.max() + config.horizon >= val_start \
            or validation_pos.max() + config.horizon >= test_start:
        raise TemporalLeakageError("label window crosses a partition boundary")
    return {
        "train_indices": train_ord.tolist(),
        "validation_indices": validation_ord.tolist(),
        "test_indices": test_ord.tolist(),
        "train_end_position": train_end,
        "validation_start_position": val_start,
        "validation_end_position": val_end,
        "test_start_position": test_start,
        "gap": gap,
        "embargo": embargo,
        "label_purge_satisfied": True,
    }


def _make_model(config: TrainingConfig) -> Any:
    if config.target.kind == "return":
        if config.model == "baseline":
            return DummyRegressor(strategy="mean")
        if config.model == "random_forest":
            params = dict(config.rf_params)
            params.setdefault("random_state", config.seed)
            return RandomForestRegressor(**params)
        return LinearRegression()
    if config.model == "baseline":
        return DummyClassifier(strategy="prior")
    if config.model == "logistic":
        params = dict(config.logistic_params)
        params.setdefault("random_state", config.seed)
        return LogisticRegression(**params)
    raise TrainingError("random forests for classification use train_rf directly")


def _regression_metrics(model: Any, X: pd.DataFrame, y: pd.Series) -> dict[str, Any]:
    prediction = np.asarray(model.predict(X), dtype=float)
    actual = np.asarray(y, dtype=float)
    finite = np.isfinite(prediction) & np.isfinite(actual)
    if not finite.any():
        return {"status": INSUFFICIENT_EVIDENCE, "n": 0}
    p, a = prediction[finite], actual[finite]
    return {
        "status": OBSERVED,
        "n": len(p),
        "mae": float(mean_absolute_error(a, p)),
        "mse": float(mean_squared_error(a, p)),
        "rmse": float(np.sqrt(mean_squared_error(a, p))),
        "r2": float(r2_score(a, p)) if len(set(a.tolist())) > 1 else None,
        "sign_accuracy": float(np.mean(np.sign(p) == np.sign(a))),
    }


class _CalibratedModel:
    """Wraps a fitted calibrator so the existing evaluator can consume it."""

    def __init__(self, model: Any, calibrator: Calibrator, classes: list[Any]) -> None:
        self.model = model
        self.calibrator = calibrator
        self.classes_ = np.asarray(classes)

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        return self.calibrator.transform(self.model.predict_proba(X))

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        return self.classes_[self.predict_proba(X).argmax(axis=1)]


def derivation_hashes(config: TrainingConfig) -> dict[str, str]:
    """Deterministic provenance hashes for model, target and feature config."""

    payload = config.to_dict()
    return {
        "model_identity_hash": content_sha256(_jsonable({
            "model": payload["model"],
            "rf_params": payload["rf_params"],
            "logistic_params": payload["logistic_params"],
            "seed": payload["seed"],
        })),
        "target_config_hash": content_sha256(_jsonable(payload["target"])),
        "feature_config_hash": (
            feature_engineering.build_manifest(
                feature_engineering.get_profile(config.feature_profile)
            ).manifest_hash
            if config.feature_profile is not None
            else content_sha256(_jsonable(list(payload["feature_cols"])))
        ),
    }


def _probability_rows(model: Any, X: pd.DataFrame) -> dict[str, list[float]]:
    """Class-keyed probabilities for already-fitted models, without refitting."""

    classes = getattr(model, "classes_", None)
    if classes is None or not hasattr(model, "predict_proba"):
        return {}
    array = np.asarray(model.predict_proba(X), dtype=float)
    if array.ndim != 2 or array.shape[0] != len(X) or array.shape[1] != len(classes):
        return {}
    sums = array.sum(axis=1, keepdims=True)
    if (sums <= 0).any():
        return {}
    array = array / sums
    return {
        str(label): array[:, index].tolist()
        for index, label in enumerate(classes)
    }


def _partition_rows(
    model: Any,
    X: pd.DataFrame,
    y: pd.Series,
    *,
    partition: str,
    fold_id: str | None,
    timestamps: list[str],
    observation_indices: list[int],
    hashes: dict[str, str],
    training_id: str,
    dataset_hash: str,
) -> list[dict[str, Any]]:
    probability_map = _probability_rows(model, X)
    probabilities = [
        [values[position] for values in probability_map.values()]
        for position in range(len(X))
    ] if probability_map else None
    return build_prediction_evidence(
        experiment_id=None,
        training_id=training_id,
        model_id=hashes["model_identity_hash"][:16],
        dataset_hash=dataset_hash,
        timestamps=timestamps,
        observation_indices=observation_indices,
        partition=partition,
        fold_id=fold_id,
        true_labels=y.tolist(),
        predicted_labels=list(model.predict(X)),
        probabilities=probabilities,
        model_identity_hash=hashes["model_identity_hash"],
        target_config_hash=hashes["target_config_hash"],
        feature_config_hash=hashes["feature_config_hash"],
    )


def _r3_capture_rows(
    model: Any,
    X: pd.DataFrame,
    y: pd.Series,
    *,
    partition: str,
    fold_id: str | None,
    timestamps: list[str],
    observation_indices: list[int],
    hashes: dict[str, str],
    training_id: str,
    dataset_hash: str,
    calibrator: Calibrator | None = None,
    calibrator_id: str | None = None,
    regime_series: pd.Series | None = None,
    decision_instant: str = "close",
    fold_bounds: dict[str, Any] | None = None,
    model_artifact_sha256: str | None = None,
    calibrator_artifact_sha256: str | None = None,
    enforce_temporal: bool = False,
    target_horizon: int | None = None,
    temporal_store: TemporalContractStore | None = None,
    feature_candidate_id: str | None = None,
    feature_candidate_hash: str | None = None,
) -> list[dict[str, Any]]:
    """Capture R3 evidence from already-computed model/calibrator outputs."""

    classes = tuple(int(label) for label in getattr(model, "classes_", []))
    if not classes:
        return []
    base_map = _probability_rows(model, X)
    base_matrix = [
        [values[position] for values in base_map.values()] for position in range(len(X))
    ] if base_map else None
    calibrated_model = _CalibratedModel(model, calibrator, list(classes)) if calibrator and calibrator.fitted else None
    cal_map = _probability_rows(calibrated_model, X) if calibrated_model else {}
    cal_matrix = [
        [values[position] for values in cal_map.values()] for position in range(len(X))
    ] if cal_map else None

    regimes: dict[int, dict[str, Any]] = {}
    if regime_series is not None:
        for position, label in enumerate(regime_series.loc[X.index].tolist()):
            if pd.isna(label):
                continue
            available_at = timestamps[position] if position < len(timestamps) else None
            if available_at is None:
                continue
            regimes[position] = {
                "regime_label": str(label),
                "regime_source": (
                    "unknown_at_prediction" if str(label) == "unknown" else "causal_at_prediction"
                ),
                "regime_available_at": available_at,
                "prediction_timestamp": timestamps[position],
            }

    temporal_contracts: dict[int, Any] = {}
    if enforce_temporal:
        for position in range(len(X)):
            timestamp = timestamps[position] if position < len(timestamps) else None
            if timestamp is None:
                continue
            regime = regimes.get(position, {})
            contract = derive_temporal_contract(
                decision_instant=decision_instant,
                observation_timestamp=timestamp,
                timestamps=timestamps,
                features=list(X.columns),
                dataset_hash=dataset_hash,
                feature_hash=hashes["feature_config_hash"],
                regime_available_at=regime.get("regime_available_at"),
                regime_source=regime.get("regime_source"),
                target_horizon=target_horizon,
                fold_id=fold_id,
            )
            if fold_bounds:
                reasons = list(contract.rejection_reasons)
                start = fold_bounds.get("train_start")
                train_end = fold_bounds.get("train_end")
                gap = fold_bounds.get("gap")
                horizon = fold_bounds.get("horizon")
                test_start = fold_bounds.get("test_start")
                test_end = fold_bounds.get("test_end")
                values = (start, train_end, gap, horizon, test_start, test_end)
                if all(isinstance(value, int) for value in values):
                    train_end_i = cast(int, train_end)
                    gap_i = cast(int, gap)
                    horizon_i = cast(int, horizon)
                    test_start_i = cast(int, test_start)
                    test_end_i = cast(int, test_end)
                    consistent = (
                        test_start_i == train_end_i + 1 + gap_i
                        and train_end_i + horizon_i < test_start_i
                        and test_end_i >= test_start_i
                    )
                else:
                    consistent = False
                if not consistent:
                    reasons.append("fold inconsistente: límites/gap/horizon no coherentes")
                    contract = replace(
                        contract,
                        temporal_validation_status=INVALID,
                        rejection_reasons=tuple(reasons),
                    )
            temporal_contracts[position] = contract.to_dict()
            if temporal_store is not None:
                try:
                    temporal_store.save(contract)
                except Exception:  # noqa: BLE001, S110 - persistence must not alter evidence
                    pass

    rows = capture_predictions(
        experiment_id=None, training_id=training_id,
        model_id=hashes["model_identity_hash"][:16], dataset_hash=dataset_hash,
        code_identity_hash=code_identity()["source_hash"],
        target_hash=hashes["target_config_hash"], feature_hash=hashes["feature_config_hash"],
        timestamps=timestamps, observation_indices=observation_indices,
        partition=partition, fold_id=fold_id, true_labels=y.tolist(),
        predicted_labels=list(model.predict(X)), base_probabilities=base_matrix,
        classes=classes, calibrated_probabilities=cal_matrix,
        calibration_status=OBSERVED if cal_matrix is not None else NOT_AVAILABLE,
        calibrator_id=calibrator_id, regimes=regimes, decision_instant=decision_instant,
        model_artifact_sha256=model_artifact_sha256,
        calibrator_artifact_sha256=calibrator_artifact_sha256,
        temporal_contracts=temporal_contracts or None,
        enforce_temporal=enforce_temporal,
        feature_candidate_id=feature_candidate_id,
        feature_candidate_hash=feature_candidate_hash,
    )
    if fold_bounds:
        for row in rows:
            row["fold_bounds"] = fold_bounds
    return rows


def _train_internal(
    df: pd.DataFrame,
    config: TrainingConfig,
    *,
    capture_predictions: bool = False,
    capture_r3: bool = False,
    r3_store: PredictionCaptureStoreR3 | None = None,
    decision_instant: str = "close",
    provenance_store: Any | None = None,
    enforce_temporal: bool = False,
    temporal_store: TemporalContractStore | None = None,
    feature_candidate: Mapping[str, Any] | None = None,
) -> tuple[TrainingReport, Any, Calibrator | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Train one model and keep the fitted calibrator for persistence."""

    X, y, metadata = build_supervised(df, config)
    dataset_hash_value = dataset_sha256(df)
    ledger_hashes = derivation_hashes(config)
    temporal = temporal_partition(
        np.asarray(metadata["positions"]), np.arange(len(X)), len(df), config
    )
    X_train = X.iloc[temporal["train_indices"]]
    y_train = y.iloc[temporal["train_indices"]]
    X_val = X.iloc[temporal["validation_indices"]]
    y_val = y.iloc[temporal["validation_indices"]]
    X_test = X.iloc[temporal["test_indices"]]
    y_test = y.iloc[temporal["test_indices"]]
    warnings: list[str] = []
    if config.target.kind == "direction":
        for name, partition in (("train", y_train), ("validation", y_val), ("test", y_test)):
            missing = [label for label in (0, 1, 2) if label not in set(partition.tolist())]
            if missing:
                raise InsufficientDataError(
                    f"{name} partition is missing classes: {missing}"
                )

    if config.model == "random_forest" and config.target.kind == "direction":
        params = dict(config.rf_params)
        params.setdefault("random_state", config.seed)
        model = train_rf(X_train, y_train, params)
    else:
        model = _make_model(config)
        model.fit(X_train, y_train)

    if config.target.kind == "return":
        train_metrics = _regression_metrics(model, X_train, y_train)
        validation_metrics = _regression_metrics(model, X_val, y_val)
        test_metrics = _regression_metrics(model, X_test, y_test)
    else:
        train_metrics = evaluate(model, X_train, y_train)
        validation_metrics = evaluate(model, X_val, y_val)
        test_metrics = evaluate(model, X_test, y_test)

    calibration: dict[str, Any] = {
        "status": INSUFFICIENT_EVIDENCE, "fitted": False, "reason": ""
    }
    fitted_calibrator: Calibrator | None = None
    calibrator_id: str | None = None
    calibrated_metrics: dict[str, Any] = {}
    if config.target.kind == "direction" and len(y_val) >= 30:
        calibrator = Calibrator()
        calibrator.fit(model.predict_proba(X_val), y_val.to_numpy(), classes=[0, 1, 2])
        calibration = {
            "status": OBSERVED if calibrator.fitted else INSUFFICIENT_EVIDENCE,
            "fitted": calibrator.fitted,
            "reason": calibrator.reason,
            "metadata": calibrator.metadata(),
        }
        if calibrator.fitted:
            fitted_calibrator = calibrator
            if capture_r3:
                calibrator_id = calibrator_identity(
                    calibrator,
                    fit_partition="validation",
                    calibration_source_sha256=hashlib.sha256(
                        Path(calibration_module.__file__).read_bytes()
                    ).hexdigest(),
                )["identity_hash"]
            calibrated = _CalibratedModel(model, calibrator, [0, 1, 2])
            calibrated_metrics = evaluate(calibrated, X_test, y_test)
    else:
        calibration["reason"] = "calibration requires a direction target and >= 30 validation rows"
        warnings.append(calibration["reason"])

    folds: list[dict[str, Any]] = []
    valid_folds: list[dict[str, Any]] = []
    fold_prediction_rows: list[dict[str, Any]] = []
    r3_fold_rows: list[dict[str, Any]] = []
    fold_models_for_provenance: list[tuple[dict[str, Any], Any]] = []
    regime_series = detect_regimes(validate_ohlcv(df), RegimeConfig()) if capture_r3 else None
    aggregate: dict[str, Any] = {}
    if config.walk_forward and config.target.kind == "direction":
        gap = config.horizon if config.gap is None else config.gap
        wf_gap = max(gap, config.horizon)
        clean_frame = validate_ohlcv(df)
        enriched = _enrich_frame(clean_frame, config)
        wf_frame = enriched.loc[:, list(config.feature_cols)].copy()
        wf_frame.insert(0, "timestamp", clean_frame["timestamp"])
        wf_frame = wf_frame.dropna()

        def train_fn(X: pd.DataFrame, y: pd.Series) -> Any:
            if config.model == "random_forest":
                params = dict(config.rf_params)
                params.setdefault("random_state", config.seed)
                return train_rf(X, y, params)
            local = _make_model(config)
            local.fit(X, y)
            return local

        hashes = ledger_hashes

        def on_fold(base: dict[str, Any], Xte: pd.DataFrame, yte: pd.Series,
                    fold_model: Any, _metrics: dict[str, Any]) -> None:
            if not capture_predictions:
                return
            fold_prediction_rows.extend(_partition_rows(
                fold_model, Xte, yte,
                partition="walk_forward",
                fold_id=f"wf_{int(base['window']):03d}",
                timestamps=base.get("test_timestamps") or [],
                observation_indices=base.get("test_observation_indices") or [],
                hashes=hashes,
                training_id="pending",
                dataset_hash=dataset_hash_value,
            ))
            if capture_r3 and regime_series is not None:
                bounds = {key: base.get(key) for key in (
                    "train_start", "train_end", "validation_start", "validation_end",
                    "test_start", "test_end", "gap", "horizon",
                )}
                r3_fold_rows.extend(_r3_capture_rows(
                    fold_model, Xte, yte,
                    partition="walk_forward",
                    fold_id=f"wf_{int(base['window']):03d}",
                    timestamps=base.get("test_timestamps") or [],
                    observation_indices=base.get("test_observation_indices") or [],
                    hashes=hashes, training_id="pending",
                    dataset_hash=dataset_hash_value,
                    regime_series=regime_series,
                    decision_instant=adapt_decision_instant(decision_instant),
                    fold_bounds=bounds,
                    model_artifact_sha256=artifact_hash(artifact_bytes(fold_model))
                    if provenance_store is not None else None,
                    enforce_temporal=enforce_temporal,
                    target_horizon=config.target.horizon,
                    temporal_store=temporal_store,
                    feature_candidate_id=(
                        feature_candidate.get("feature_candidate_id")
                        if feature_candidate else None
                    ),
                    feature_candidate_hash=(
                        feature_candidate.get("fc1_sha256") if feature_candidate else None
                    ),
                ))
            if provenance_store is not None:
                fold_models_for_provenance.append((dict(base), fold_model))

        windows, aggregate = run_walk_forward(
            wf_frame, list(config.feature_cols), config.target.horizon,
            train_fn, evaluate,
            train_window=config.train_window, test_window=config.test_window,
            step=config.step, gap=wf_gap, vol_mult=config.target.vol_mult,
            on_fold=on_fold if capture_predictions else None,
        )
        folds = [
            {
                "window": w.get("window"),
                "status": w.get("status"),
                "metrics": w.get("metrics"),
                "train_label_end_position": w.get("train_label_end_position"),
                "test_start": w.get("test_start"),
                "vol_mult": w.get("vol_mult"),
            }
            for w in windows
        ]
        required_metrics = ("accuracy", "precision", "recall", "f1")
        valid_folds = [
            fold for fold in folds
            if fold["status"] == "ok"
            and isinstance(fold["metrics"], dict)
            and all(
                isinstance(fold["metrics"].get(key), (int, float))
                and np.isfinite(fold["metrics"][key])
                for key in required_metrics
            )
        ]
        if len(valid_folds) < len(folds):
            warnings.append(
                f"{len(folds) - len(valid_folds)} folds no válidos excluidos de la estabilidad."
            )
    else:
        if config.walk_forward:
            warnings.append("walk-forward no disponible para objetivos de regresión")

    if len(y_test) < 30:
        warnings.append(f"test con {len(y_test)} observaciones; evidencia insuficiente")
    if not calibration.get("fitted"):
        warnings.append("calibración no ajustada; no se afirma probabilidad calibrada")

    content: dict[str, Any] = {
        "config": config.to_dict(),
        "dataset_sha256": dataset_hash_value,
        "n_rows": len(X),
        "features": list(config.feature_cols),
        "target": {"kind": config.target.kind, "horizon": config.target.horizon,
                   "vol_mult": config.target.vol_mult,
                   "definition": TARGET_DEFINITIONS[config.target.kind]},
        "temporal": temporal,
        "metrics": {
            "train": train_metrics, "validation": validation_metrics, "test": test_metrics,
            "calibrated_test": calibrated_metrics,
        },
        "walk_forward": {"folds": folds, "aggregate": aggregate if config.walk_forward else {}},
        "calibration": calibration,
        "evidence": (
            {"conclusion": "métricas de test", "status": OBSERVED if len(y_test) >= 30
             else INSUFFICIENT_EVIDENCE, "n": len(y_test)},
            {"conclusion": "estabilidad entre folds",
             "status": OBSERVED if len(valid_folds) >= 3 else INSUFFICIENT_EVIDENCE,
             "n_folds": len(valid_folds), "n_total_folds": len(folds)},
        ),
        "warnings": tuple(warnings),
        "limitations": LIMITATIONS,
        "code_identity": code_identity(),
    }
    training_id = "TR-" + hashlib.sha256(canonical_bytes({
        "dataset_sha256": content["dataset_sha256"],
        "config": content["config"],
        "identity_hash": training_identity(config)["identity_hash"],
    })).hexdigest()[:16]

    model_artifact_sha256: str | None = None
    calibrator_artifact_sha256_r3: str | None = None
    if provenance_store is not None:
        code_hash = code_identity()["source_hash"]
        main_identity = build_model_identity(
            model, training_id=training_id, dataset_hash=dataset_hash_value,
            feature_hash=ledger_hashes["feature_config_hash"],
            target_hash=ledger_hashes["target_config_hash"],
            code_identity_hash=code_hash, training_partition="train",
            training_window={
                "train_end_position": temporal["train_end_position"],
                "validation_start_position": temporal["validation_start_position"],
                "test_start_position": temporal["test_start_position"],
            },
            feature_candidate=feature_candidate,
        )
        provenance_store.save(main_identity.to_dict())
        provenance_store.save_artifact(main_identity.model_id, artifact_bytes(model))
        model_artifact_sha256 = main_identity.model_artifact_sha256
        if fitted_calibrator is not None:
            cal_prov = build_calibrator_provenance(
                fitted_calibrator, model_id=main_identity.model_id,
                fit_dataset_hash=dataset_hash_value,
                fit_observation_range={
                    "start_position": temporal["validation_start_position"],
                    "end_position": temporal["validation_end_position"],
                },
            )
            provenance_store.save(cal_prov.to_dict())
            provenance_store.save_artifact(cal_prov.calibrator_id, artifact_bytes(fitted_calibrator))
            calibrator_artifact_sha256_r3 = cal_prov.calibrator_artifact_sha256
        for base, fold_model in fold_models_for_provenance:
            fold_id = f"wf_{int(base['window']):03d}"
            fold_identity = build_model_identity(
                fold_model, training_id=training_id, dataset_hash=dataset_hash_value,
                feature_hash=ledger_hashes["feature_config_hash"],
                target_hash=ledger_hashes["target_config_hash"],
                code_identity_hash=code_hash,
                training_partition="walk_forward_train", fold_id=fold_id,
                training_window={
                    "train_start": base.get("train_start"), "train_end": base.get("train_end"),
                    "test_start": base.get("test_start"), "test_end": base.get("test_end"),
                    "gap": base.get("gap"), "horizon": base.get("horizon"),
                },
            )
            provenance_store.save(fold_identity.to_dict())
            provenance_store.save_artifact(fold_identity.model_id, artifact_bytes(fold_model))

    prediction_ledger: dict[str, Any] | None = None
    if capture_predictions:
        timestamps = metadata["timestamps"]
        positions = np.asarray(metadata["positions"])
        partitions = (
            ("train", temporal["train_indices"]),
            ("validation", temporal["validation_indices"]),
            ("test", temporal["test_indices"]),
        )
        rows: list[dict[str, Any]] = []
        for partition, indices in partitions:
            ordinals = list(indices)
            rows.extend(_partition_rows(
                model, X.iloc[ordinals], y.iloc[ordinals],
                partition=partition, fold_id=None,
                timestamps=[timestamps[i] for i in ordinals if 0 <= i < len(timestamps)],
                observation_indices=[int(positions[i]) for i in ordinals if 0 <= i < len(positions)],
                hashes=ledger_hashes, training_id=training_id,
                dataset_hash=dataset_hash_value,
            ))
        for row in fold_prediction_rows:
            row["training_id"] = training_id
            row["experiment_id"] = None
        rows.extend(fold_prediction_rows)
        prediction_ledger = {
            "experiment_id": None,
            "training_id": training_id,
            "model_id": ledger_hashes["model_identity_hash"][:16],
            "dataset_hash": dataset_hash_value,
            "predictions": rows,
            "calibration": calibration,
            "code_identity": code_identity(),
            "analyzer_identity": prediction_ledger_identity(),
            "note": "Predicciones del modelo base por partición y fold; sin selección basada en test.",
        }

    r3_capture: dict[str, Any] | None = None
    if capture_r3 and regime_series is not None:
        timestamps = metadata["timestamps"]
        positions = np.asarray(metadata["positions"])
        r3_rows: list[dict[str, Any]] = []
        for partition, indices in (
            ("train", temporal["train_indices"]),
            ("validation", temporal["validation_indices"]),
            ("test", temporal["test_indices"]),
        ):
            ordinals = list(indices)
            # The calibrator was fitted only on validation; calibrated
            # probabilities are captured only where it was actually applied.
            use_calibrator = partition == "test" and fitted_calibrator is not None
            r3_rows.extend(_r3_capture_rows(
                model, X.iloc[ordinals], y.iloc[ordinals],
                partition=partition, fold_id=None,
                timestamps=[timestamps[i] for i in ordinals if 0 <= i < len(timestamps)],
                observation_indices=[int(positions[i]) for i in ordinals if 0 <= i < len(positions)],
                hashes=ledger_hashes, training_id=training_id,
                dataset_hash=dataset_hash_value,
                calibrator=fitted_calibrator if use_calibrator else None,
                calibrator_id=calibrator_id if use_calibrator else None,
                regime_series=regime_series,
                decision_instant=adapt_decision_instant(decision_instant),
                model_artifact_sha256=model_artifact_sha256,
                calibrator_artifact_sha256=(
                    calibrator_artifact_sha256_r3 if use_calibrator else None
                ),
                enforce_temporal=enforce_temporal,
                target_horizon=config.target.horizon,
                temporal_store=temporal_store,
                feature_candidate_id=(
                    feature_candidate.get("feature_candidate_id") if feature_candidate else None
                ),
                feature_candidate_hash=(
                    feature_candidate.get("fc1_sha256") if feature_candidate else None
                ),
            ))
        for row in r3_fold_rows:
            row["training_id"] = training_id
            row["experiment_id"] = None
        r3_rows.extend(r3_fold_rows)
        r3_capture = {
            "experiment_id": None,
            "training_id": training_id,
            "model_id": ledger_hashes["model_identity_hash"][:16],
            "dataset_hash": dataset_hash_value,
            "code_identity": code_identity(),
            "calibration": calibration,
            "calibrator_id": calibrator_id,
            "calibrator_artifact_sha256": (
                calibrator_artifact_sha256(fitted_calibrator) if fitted_calibrator else None
            ),
            "predictions": r3_rows,
            "decision_instant": decision_instant,
            "temporal_enforcement": bool(enforce_temporal),
            "feature_candidate": dict(feature_candidate) if feature_candidate else None,
            "temporal_status_counts": {
                status: sum(
                    1 for row in r3_rows
                    if row.get("temporal_validation_status") == status
                )
                for status in (VERIFIED, INVALID, NOT_VERIFIABLE)
            },
            "note": (
                "Probabilidades base y calibradas capturadas en el instante de predicción; "
                "régimen causal según disponibilidad declarada."
            ),
        }
        store = r3_store or PredictionCaptureStoreR3()
        try:
            store.save(r3_capture)
            r3_capture["capture_id"] = store.load(training_id)["content"]["capture_id"]
        except Exception:  # noqa: BLE001 - capture failures must not alter metrics
            warnings.append("la persistencia R3 no se completó; la captura no se guardó.")

    report = TrainingReport(
        training_id=training_id,
        config=config.to_dict(),
        dataset_sha256=content["dataset_sha256"],
        n_rows=len(X),
        features=tuple(config.feature_cols),
        target=content["target"],
        temporal=temporal,
        metrics=content["metrics"],
        walk_forward=content["walk_forward"],
        calibration=calibration,
        evidence=tuple(content["evidence"]),
        warnings=tuple(warnings),
        limitations=LIMITATIONS,
        code_identity=dict(code_identity()),
        analyzer_identity=training_identity(config),
        feature_candidate=dict(feature_candidate) if feature_candidate else None,
    )
    return report, model, fitted_calibrator, prediction_ledger, r3_capture


def train_model(
    df: pd.DataFrame,
    config: TrainingConfig,
) -> tuple[TrainingReport, Any]:
    """Backward-compatible entry point: returns the report and base model."""

    report, model, _, _, _ = _train_internal(df, config)
    return report, model


def train_with_calibration(
    df: pd.DataFrame,
    config: TrainingConfig,
) -> tuple[TrainingReport, dict[str, Any]]:
    """Return a composite artifact with the model and its fitted calibrator."""

    report, model, calibrator, _, _ = _train_internal(df, config)
    return report, {"model": model, "calibrator": calibrator}


def train_with_prediction_evidence(
    df: pd.DataFrame,
    config: TrainingConfig,
) -> tuple[TrainingReport, dict[str, Any], dict[str, Any]]:
    """Train and additionally return a per-observation prediction ledger."""

    report, model, calibrator, ledger, _ = _train_internal(df, config, capture_predictions=True)
    if ledger is None:
        raise TrainingError("prediction ledger was not captured")
    return report, {"model": model, "calibrator": calibrator}, ledger


def train_with_r3_evidence(
    df: pd.DataFrame,
    config: TrainingConfig,
    *,
    r3_store: PredictionCaptureStoreR3 | None = None,
    decision_instant: str = "close",
    provenance_store: Any | None = None,
    enforce_temporal: bool = False,
    temporal_store: TemporalContractStore | None = None,
) -> tuple[TrainingReport, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Train with R1 and R3 evidence capture enabled explicitly."""

    report, model, calibrator, ledger, r3 = _train_internal(
        df, config, capture_predictions=True, capture_r3=True,
        r3_store=r3_store, decision_instant=decision_instant,
        provenance_store=provenance_store,
        enforce_temporal=enforce_temporal, temporal_store=temporal_store,
    )
    if ledger is None or r3 is None:
        raise TrainingError("R1/R3 evidence capture was not completed")
    return report, {"model": model, "calibrator": calibrator}, ledger, r3


def train_with_validated_candidate(
    df: pd.DataFrame,
    config: TrainingConfig,
    *,
    candidate: Mapping[str, Any],
    r3_store: PredictionCaptureStoreR3 | None = None,
    decision_instant: str = "close",
    provenance_store: Any | None = None,
    enforce_temporal: bool = False,
    temporal_store: TemporalContractStore | None = None,
) -> tuple[TrainingReport, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Train with an FC1-validated candidate; fails closed on any mismatch."""

    features = tuple(candidate.get("features") or ())
    if not features:
        raise TrainingError("candidate has no features")
    if tuple(config.feature_cols) != features:
        raise TrainingError("config.feature_cols must come from the validated candidate")
    enriched = _enrich_frame(validate_ohlcv(df), config)
    missing = [name for name in features if name not in enriched.columns]
    if missing:
        raise TrainingError(f"candidate features missing from training frame: {missing}")
    report, model, calibrator, ledger, r3 = _train_internal(
        df, config, capture_predictions=True, capture_r3=True,
        r3_store=r3_store, decision_instant=decision_instant,
        provenance_store=provenance_store, enforce_temporal=enforce_temporal,
        temporal_store=temporal_store, feature_candidate=candidate,
    )
    if ledger is None or r3 is None:
        raise TrainingError("R1/R3 evidence capture was not completed")
    return report, {"model": model, "calibrator": calibrator}, ledger, r3


def calibrated_predictions(model: Any, calibrator: Calibrator | None,
                           X: pd.DataFrame) -> np.ndarray:
    """Rebuild calibrated probabilities from persisted artifacts."""

    base = np.asarray(model.predict_proba(X), dtype=float)
    if calibrator is None or not calibrator.fitted:
        return base
    return np.asarray(_CalibratedModel(model, calibrator, [0, 1, 2]).predict_proba(X))


def ml_root() -> Path:
    explicit = os.environ.get("TRADINGAI_ML_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "ml_training").resolve()


class TrainingStore:
    """Versioned, content-addressed training records with verifiable models."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else ml_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("ML root must be a directory")

    def _paths(self, training_id: str) -> tuple[Path, Path, Path]:
        if not ID_PATTERN.fullmatch(training_id):
            raise ValueError("invalid training id")
        record = (self.root / f"{training_id}{RECORD_SUFFIX}").resolve()
        model = (self.root / f"{training_id}{MODEL_SUFFIX}").resolve()
        calibrator = (self.root / f"{training_id}.calibrator{MODEL_SUFFIX}").resolve()
        if record.parent != self.root or model.parent != self.root or calibrator.parent != self.root:
            raise ValueError("training path escapes the store root")
        return record, model, calibrator

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_ml_", suffix=path.suffix, delete=False
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()

    def save(self, report: TrainingReport, artifact: Any,
             calibrator: Calibrator | None = None) -> Path:
        """Save a model or a composite artifact, with independent SHA-256 hashes.

        ``artifact`` may be a fitted estimator (historical usage) or a dict with
        ``model`` and ``calibrator`` keys.  Both files are staged, hashed and
        verified before the record is written, so a failed serialization never
        leaves a partial or final artifact.
        """

        record, model_path, calibrator_path = self._paths(report.training_id)
        if record.exists() or model_path.exists() or calibrator_path.exists():
            raise DuplicateTrainingError(f"training already exists: {report.training_id}")
        if isinstance(artifact, dict):
            model = artifact["model"]
            calibrator = artifact.get("calibrator") if calibrator is None else calibrator
        else:
            model = artifact
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": _jsonable(report.to_dict()),
            "content_sha256": content_sha256(_jsonable(report.to_dict())),
            "created_at": datetime.now(UTC).isoformat(),
        }
        with tempfile.TemporaryDirectory() as folder:
            staged_model = Path(folder) / model_path.name
            joblib.dump(model, staged_model)
            model_bytes = staged_model.read_bytes()
            payload["content"]["model_sha256"] = hashlib.sha256(model_bytes).hexdigest()
            if calibrator is not None and calibrator.fitted:
                staged_cal = Path(folder) / calibrator_path.name
                joblib.dump(calibrator, staged_cal)
                cal_bytes = staged_cal.read_bytes()
                payload["content"]["calibrator_sha256"] = hashlib.sha256(cal_bytes).hexdigest()
                payload["content"]["calibration"]["persisted"] = True
            else:
                payload["content"]["calibrator_sha256"] = None
                payload["content"]["calibration"]["persisted"] = False
            payload["content_sha256"] = content_sha256(payload["content"])
            self._atomic_write(model_path, model_bytes)
            if calibrator is not None and calibrator.fitted:
                self._atomic_write(calibrator_path, cal_bytes)
        self._atomic_write(record, canonical_bytes(payload))
        return record

    def load(self, training_id: str) -> dict[str, Any]:
        record, _, _ = self._paths(training_id)
        if not record.exists():
            raise TrainingError(f"training not found: {training_id}")
        try:
            payload = json.loads(record.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptTrainingError(f"unreadable training record: {training_id}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptTrainingError("unsupported training schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "model_sha256" not in content:
            raise CorruptTrainingError("missing training content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptTrainingError("content hash mismatch")
        return payload

    def _load_artifact(self, training_id: str, filename: Path, expected_key: str) -> Any:
        payload = self.load(training_id)
        if not filename.exists():
            raise CorruptTrainingError(f"artifact missing: {filename.name}")
        data = filename.read_bytes()
        if hashlib.sha256(data).hexdigest() != payload["content"][expected_key]:
            raise CorruptTrainingError(f"{expected_key} mismatch")
        try:
            return joblib.load(io.BytesIO(data))
        except Exception as exc:
            raise CorruptTrainingError(f"unloadable artifact: {exc}") from exc

    def load_model(self, training_id: str) -> Any:
        _, model_path, _ = self._paths(training_id)
        model = self._load_artifact(training_id, model_path, "model_sha256")
        if isinstance(model, dict) and "model" in model:
            return model["model"]
        return model

    def load_calibrator(self, training_id: str) -> Calibrator | None:
        payload = self.load(training_id)
        if not payload["content"].get("calibrator_sha256"):
            return None
        _, _, calibrator_path = self._paths(training_id)
        return self._load_artifact(training_id, calibrator_path, "calibrator_sha256")

    def load_calibrated_model(self, training_id: str) -> tuple[Any, Calibrator | None]:
        """Load base model plus calibrator, verifying both hashes first."""

        return self.load_model(training_id), self.load_calibrator(training_id)

    def list_trainings(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{REPORT_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )
