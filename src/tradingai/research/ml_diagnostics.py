"""ML research diagnostics over persisted training records.

Consumes only historical artifacts from ML Training R1 / EXPERIMENTO 24.  It
never trains a model, never touches the protected Parquet files and never
selects a configuration using the historical test partition.  Conclusions are
explicitly labelled OBSERVED / DERIVED / INFERRED / PROPOSED /
INSUFFICIENT_EVIDENCE.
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
from sklearn.metrics import mutual_info_score

from tradingai.backtesting.telemetry import canonical_bytes, content_sha256
from tradingai.data.validation import validate_ohlcv
from tradingai.features.engineering import build_features
from tradingai.ml.labels import make_labels
from tradingai.research.regimes import REGIME_LABELS, RegimeConfig, detect_regimes

ML_DIAGNOSTICS_VERSION = "1.0.0"
SCHEMA_VERSION = 1
REPORT_PREFIX = "MD-"
RECORD_SUFFIX = ".json"

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
INFERRED = "INFERRED"
PROPOSED = "PROPOSED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
EVIDENCE_STATES = (OBSERVED, DERIVED, INFERRED, PROPOSED, INSUFFICIENT_EVIDENCE)

MIN_OBS_FOR_METRICS = 30
MIN_OBS_FOR_REGIME = 50
MIN_FOLDS_FOR_EVIDENCE = 3

FEATURE_DEFINITIONS = {
    "close": "Precio de cierre de la barra (materia prima, no indicador).",
    "ret_1": "Retorno de una barra: close[t]/close[t-1] - 1.",
    "ema_20": "Media exponencial de close con span=20, adjust=False, min_periods=20.",
    "vol_rel": "Volumen actual / media móvil de volumen en 20 barras.",
    "atr_14": "Average True Range con EWM alpha=1/14 sobre H/L/C.",
}

LIMITATIONS = (
    "El diagnóstico no entrena modelos ni modifica los registros de entrenamiento.",
    "El test histórico no se usa para seleccionar targets, features ni hiperparámetros.",
    "Las métricas por fold de los registros son agregados; no se dispone de los índices exactos de cada ventana.",
    "Los folds pueden solaparse y pertenecer al mismo periodo; no se tratan como observaciones independientes.",
    "La importancia por información mutua es descriptiva y no implica causalidad.",
    "Las hipótesis son propuestas, no hallazgos confirmados.",
)


class DiagnosticsError(Exception):
    """Base error for ML diagnostics."""


class DuplicateDiagnosticsError(DiagnosticsError):
    """Raised when a diagnostics report already exists."""


class CorruptDiagnosticsError(DiagnosticsError):
    """Raised when a stored diagnostics report fails validation."""


@dataclass(frozen=True)
class DiagnosticsConfig:
    min_obs_for_metrics: int = MIN_OBS_FOR_METRICS
    min_obs_for_regime: int = MIN_OBS_FOR_REGIME
    min_folds_for_evidence: int = MIN_FOLDS_FOR_EVIDENCE
    n_bins: int = 10
    extreme_z_threshold: float = 5.0
    correlation_threshold: float = 0.9

    def __post_init__(self) -> None:
        if self.min_obs_for_metrics < 2 or self.n_bins < 2:
            raise ValueError("invalid diagnostics thresholds")
        if not np.isfinite(self.extreme_z_threshold) or not np.isfinite(self.correlation_threshold):
            raise ValueError("thresholds must be finite")


@dataclass(frozen=True)
class DiagnosticHypothesis:
    hypothesis_id: str
    title: str
    observation: str
    evidence: tuple[str, ...]
    proposed_experiment: str
    falsification_condition: str
    status: str = PROPOSED

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class DiagnosticsReport:
    dataset: str
    dataset_sha256: str
    training_ids: tuple[str, ...]
    comparability: dict[str, Any]
    target_diagnostics: dict[str, Any]
    feature_diagnostics: dict[str, Any]
    temporal_diagnostics: dict[str, Any]
    regime_diagnostics: dict[str, Any]
    model_diagnostics: dict[str, Any]
    alternative_targets: dict[str, Any]
    conclusions: tuple[dict[str, Any], ...]
    hypotheses: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]
    limitations: tuple[str, ...] = LIMITATIONS
    definitions: dict[str, str] = field(default_factory=lambda: dict(FEATURE_DEFINITIONS))
    analyzer_identity: dict[str, Any] = field(default_factory=lambda: diagnostics_identity())

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def diagnostics_identity(config: DiagnosticsConfig | None = None) -> dict[str, Any]:
    configuration = _jsonable(asdict(config)) if config else {}
    identity: dict[str, Any] = {
        "analyzer_version": ML_DIAGNOSTICS_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "configuration": configuration,
        "configuration_sha256": hashlib.sha256(canonical_bytes(configuration)).hexdigest(),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(_jsonable(identity))).hexdigest()
    return identity


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if np.isfinite(number) else None


def _aggregate(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"status": INSUFFICIENT_EVIDENCE, "n": 0, "value": None}
    array = np.asarray(values, dtype=float)
    return {
        "status": OBSERVED,
        "n": len(array),
        "value": float(array.sum()),
        "mean": float(array.mean()),
        "median": float(np.median(array)),
        "std": float(array.std(ddof=0)),
        "min": float(array.min()),
        "max": float(array.max()),
    }


def _stable_id(prefix: str, payload: dict[str, Any]) -> str:
    return prefix + hashlib.sha256(canonical_bytes(_jsonable(payload))).hexdigest()[:12]


def _content(payload: dict[str, Any]) -> dict[str, Any]:
    value = payload.get("content")
    return value if isinstance(value, dict) else payload


# ---------------------------------------------------------------------------
# Historical audit
# ---------------------------------------------------------------------------


def audit_experiment(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify that the persisted trainings used identical observations.

    The ``model`` field and model-specific hyperparameters are intentionally
    excluded: they are the treatment being compared, not part of the shared
    experimental design.
    """

    contents = [_content(record) for record in records]
    shared_config_keys = (
        "dataset", "train_fraction", "validation_fraction", "gap", "embargo",
        "seed", "walk_forward", "train_window", "test_window", "step", "feature_cols",
    )
    signature = lambda c: json.dumps(
        {
            "dataset_sha256": c.get("dataset_sha256"),
            "features": c.get("features"),
            "target": c.get("target"),
            "temporal": c.get("temporal"),
            "config": {k: (c.get("config") or {}).get(k) for k in shared_config_keys},
        },
        sort_keys=True, default=str,
    )
    representatives = [signature(c) for c in contents]
    differences = {
        "dataset_sha256": len({str(c.get("dataset_sha256")) for c in contents}) == 1,
        "features": len({json.dumps(c.get("features"), sort_keys=True) for c in contents}) == 1,
        "target": len({json.dumps(c.get("target"), sort_keys=True, default=str) for c in contents}) == 1,
        "temporal": len({json.dumps(c.get("temporal"), sort_keys=True, default=str) for c in contents}) == 1,
        "shared_config": len(set(representatives)) == 1,
    }
    models = [str(c.get("config", {}).get("model")) for c in contents]
    hashes = [str(c.get("content_sha256") or "") for c in contents]
    return {
        "status": OBSERVED if contents else INSUFFICIENT_EVIDENCE,
        "n_trainings": len(contents),
        "training_ids": [str(c.get("training_id")) for c in contents],
        "identical": all(differences.values()),
        "differences": differences,
        "models": models,
        "hashes": [h[:16] for h in hashes],
        "code_identities": [
            str(c.get("code_identity", {}).get("source_hash", ""))[:16] for c in contents
        ],
        "note": "Las comparaciones usan el mismo dataset, target, features y particiones.",
    }


# ---------------------------------------------------------------------------
# Target diagnostics
# ---------------------------------------------------------------------------


def analyze_target(
    frame: pd.DataFrame,
    config: DiagnosticsConfig,
    *,
    horizon: int = 5,
    vol_mult: float = 0.5,
) -> dict[str, Any]:
    clean = frame
    close = pd.to_numeric(clean["close"], errors="coerce")
    future = close.shift(-horizon) / close - 1
    vol = close.pct_change().rolling(20).std()
    labels = make_labels(clean, horizon=horizon, vol_mult=vol_mult)
    valid = labels.dropna()
    counts = {str(int(label)): int(value) for label, value in valid.value_counts().sort_index().items()}
    total = max(1, len(valid))
    shares = {key: value / total for key, value in counts.items()}
    changes = int((valid.diff().fillna(valid.iloc[0]) != 0).sum()) if len(valid) else 0
    chunk = max(MIN_OBS_FOR_METRICS, len(valid) // 10) if len(valid) else 1
    windows = [
        {
            "start": int(i),
            "n": len(part),
            "shares": {
                str(label): float(value)
                for label, value in part.value_counts(normalize=True).sort_index().items()
            },
        }
        for i, part in enumerate(
            valid.iloc[j:j + chunk] for j in range(0, len(valid), chunk)
        )
        if len(part) >= config.min_obs_for_metrics
    ]
    return {
        "horizon": horizon,
        "vol_mult": vol_mult,
        "n_labeled": len(valid),
        "class_counts": counts,
        "class_shares": shares,
        "majority_share": max(shares.values()) if shares else None,
        "class_changes": changes,
        "class_change_rate": changes / total if total else None,
        "future_return": _aggregate(future.dropna().tolist()),
        "volatility": _aggregate(vol.dropna().tolist()),
        "threshold_ratio": _aggregate((vol.dropna() * vol_mult).tolist()),
        "windows": windows,
        "status": OBSERVED if len(valid) >= config.min_obs_for_metrics else INSUFFICIENT_EVIDENCE,
        "note": "Etiquetas 0=down, 1=sideways, 2=up según make_labels; el target no cambió.",
    }


# ---------------------------------------------------------------------------
# Feature diagnostics
# ---------------------------------------------------------------------------


def analyze_features(
    frame: pd.DataFrame,
    feature_names: tuple[str, ...],
    labels: pd.Series,
    config: DiagnosticsConfig,
    *,
    train_indices: list[int] | None = None,
) -> dict[str, Any]:
    enriched = build_features(frame)
    columns = [name for name in feature_names if name in enriched.columns]
    X = enriched.loc[:, columns].copy()
    X["__label__"] = labels
    X = X.dropna()
    if train_indices and len(train_indices) >= config.min_obs_for_metrics:
        basis = X.iloc[train_indices]
        basis_label = "train"
    else:
        basis = X
        basis_label = "all_available"
    distributions: dict[str, Any] = {}
    for column in columns:
        values = pd.to_numeric(basis[column], errors="coerce").dropna().tolist()
        array = np.asarray(values, dtype=float)
        median = float(np.median(array)) if len(array) else 0.0
        scale = float(np.median(np.abs(array - median))) if len(array) else 0.0
        extreme = int((np.abs(array - median) > config.extreme_z_threshold * max(scale, 1e-12)).sum()) \
            if scale > 0 else 0
        discriminative: dict[str, Any] = {}
        if "__label__" in basis.columns and len(basis) >= config.min_obs_for_metrics:
            mi = mutual_info_score(basis["__label__"].astype(int), basis[column].astype(float))
            discriminative = {
                "status": DERIVED,
                "mutual_information": float(mi),
                "note": "Asociación descriptiva con la etiqueta; no causalidad.",
            }
        else:
            discriminative = {"status": INSUFFICIENT_EVIDENCE, "reason": "muestras insuficientes"}
        distributions[column] = {
            "status": OBSERVED if values else INSUFFICIENT_EVIDENCE,
            "definition": FEATURE_DEFINITIONS.get(column, "feature presente en el dataset"),
            "n": len(values),
            "summary": _aggregate(values),
            "extreme_values": extreme,
            "discriminative_power": discriminative,
        }
    corr = basis[columns].corr(numeric_only=True).round(4)
    redundant = [
        {
            "a": str(a), "b": str(b), "correlation": float(corr.loc[a, b]),
            "note": "Correlación alta en la base indicada; no implica causalidad.",
        }
        for i, a in enumerate(columns)
        for b in columns[i + 1:]
        if abs(float(corr.loc[a, b])) >= config.correlation_threshold
    ]
    return {
        "basis": basis_label,
        "n_basis": len(basis),
        "distributions": distributions,
        "correlations": corr.to_dict(),
        "redundant_pairs": redundant,
        "status": OBSERVED if len(basis) >= config.min_obs_for_metrics else INSUFFICIENT_EVIDENCE,
        "note": "La base de cálculo es train cuando hay índices persistentes; nunca test.",
    }


# ---------------------------------------------------------------------------
# Temporal diagnostics
# ---------------------------------------------------------------------------


def analyze_temporal(
    records: list[dict[str, Any]],
    config: DiagnosticsConfig,
) -> dict[str, Any]:
    models: dict[str, dict[str, Any]] = {}
    for record in records:
        content = _content(record)
        name = str(content.get("config", {}).get("model") or "unknown")
        folds = content.get("walk_forward", {}).get("folds") or []
        valid = [
            f for f in folds
            if f.get("status") == "ok" and isinstance(f.get("metrics"), dict)
        ]
        by_metric: dict[str, Any] = {}
        for key in ("accuracy", "balanced_accuracy", "precision", "recall", "f1", "roc_auc"):
            values = [
                value for f in valid
                if (value := _number(f["metrics"].get(key))) is not None
            ]
            by_metric[key] = _aggregate(values)
        starts = [f.get("test_start") for f in folds if isinstance(f.get("test_start"), int)]
        overlaps = any(starts[i - 1] >= starts[i] for i in range(1, len(starts)))
        models[name] = {
            "n_folds": len(folds),
            "n_valid_folds": len(valid),
            "metrics": by_metric,
            "status": OBSERVED if len(valid) >= config.min_folds_for_evidence
            else INSUFFICIENT_EVIDENCE,
            "windows_overlap_or_unknown": overlaps or len(starts) != len(folds),
            "note": "Folds de una misma serie; no se tratan como muestras independientes.",
        }
    return {"by_model": models, "status": OBSERVED if models else INSUFFICIENT_EVIDENCE}


# ---------------------------------------------------------------------------
# Regime diagnostics
# ---------------------------------------------------------------------------


def analyze_regimes(
    frame: pd.DataFrame,
    labels: pd.Series,
    feature_names: tuple[str, ...],
    config: DiagnosticsConfig,
) -> dict[str, Any]:
    clean = frame
    regimes = detect_regimes(clean, RegimeConfig())
    enriched = build_features(clean)
    columns = [name for name in feature_names if name in enriched.columns]
    X = enriched.loc[:, columns].copy()
    X["__label__"] = labels
    data = X.dropna()
    regime_aligned = regimes.loc[data.index]
    output: dict[str, Any] = {}
    for regime in REGIME_LABELS:
        mask = regime_aligned == regime
        n = int(mask.sum())
        if n < config.min_obs_for_regime:
            output[regime] = {
                "status": INSUFFICIENT_EVIDENCE, "n": n,
                "reason": f"se requieren al menos {config.min_obs_for_regime} observaciones",
            }
            continue
        part = data.loc[mask]
        counts = {str(k): int(v) for k, v in part["__label__"].value_counts().sort_index().items()}
        output[regime] = {
            "status": OBSERVED,
            "n": n,
            "class_counts": counts,
            "class_shares": {k: v / n for k, v in counts.items()},
            "feature_means": {
                column: float(pd.to_numeric(part[column], errors="coerce").mean())
                for column in columns
            },
            "note": "Régimen causal disponible al cierre de la barra; sin predicciones por régimen.",
        }
    return {
        "by_regime": output,
        "regime_counts": {
            str(k): int(v) for k, v in regime_aligned.value_counts().sort_index().items()
        },
        "status": OBSERVED if len(regime_aligned) >= config.min_obs_for_regime else INSUFFICIENT_EVIDENCE,
        "note": "No se dispone de predicciones por operación en los informes de entrenamiento; "
        "no se calculan métricas predictivas por régimen.",
    }


# ---------------------------------------------------------------------------
# Model diagnostics and hypotheses
# ---------------------------------------------------------------------------


def analyze_models(records: list[dict[str, Any]]) -> dict[str, Any]:
    models: dict[str, Any] = {}
    for record in records:
        content = _content(record)
        name = str(content.get("config", {}).get("model") or "unknown")
        test = content.get("metrics", {}).get("test") or {}
        matrix = test.get("confusion_matrix") or []
        row_totals = [sum(row) for row in matrix] if matrix else []
        predicted = [sum(row[i] for row in matrix) for i in range(3)] if matrix else []
        dominant = max(predicted) / sum(predicted) if predicted and sum(predicted) else None
        models[name] = {
            "accuracy": test.get("accuracy"),
            "balanced_accuracy": test.get("balanced_accuracy"),
            "f1": test.get("f1"),
            "roc_auc": test.get("roc_auc"),
            "brier": test.get("brier"),
            "log_loss": test.get("log_loss"),
            "ece": test.get("ece"),
            "n_classes_present": test.get("n_classes_present"),
            "row_totals": row_totals,
            "predicted_totals": predicted,
            "dominant_prediction_share": dominant,
            "calibration_fitted": bool(content.get("calibration", {}).get("fitted")),
            "status": OBSERVED if test else INSUFFICIENT_EVIDENCE,
        }
    return {"by_model": models, "status": OBSERVED if models else INSUFFICIENT_EVIDENCE}


def build_hypotheses(
    target: dict[str, Any],
    features: dict[str, Any],
    temporal: dict[str, Any],
    regimes: dict[str, Any],
) -> tuple[DiagnosticHypothesis, ...]:
    proposals: list[DiagnosticHypothesis] = []

    def add(title: str, observation: str, evidence: tuple[str, ...],
            experiment: str, falsification: str) -> None:
        proposals.append(DiagnosticHypothesis(
            hypothesis_id=_stable_id("MLH-", {"title": title, "observation": observation}),
            title=title,
            observation=observation,
            evidence=evidence,
            proposed_experiment=experiment,
            falsification_condition=falsification,
        ))

    majority = target.get("majority_share")
    if majority is not None and majority > 0.35:
        add(
            "El desbalance de clases explica parte del accuracy aparente",
            f"La clase mayoritaria concentra {majority:.1%} de las etiquetas.",
            ("target.class_shares",),
            "Evaluar un target con umbral de volatilidad distinto usando un test cronológico independiente.",
            "Si el balanced accuracy no mejora con una distribución más balanceada, la hipótesis se refuta.",
        )
    if target.get("class_change_rate") is not None and target["class_change_rate"] > 0.3:
        add(
            "La etiqueta actual cambia con demasiada frecuencia para el horizonte usado",
            f"Tasa de cambio de clase {target['class_change_rate']:.1%} entre barras consecutivas.",
            ("target.class_changes", "target.class_change_rate"),
            "Comparar horizontes y reglas de etiquetado en un protocolo con particiones separadas y sin reutilizar el test histórico.",
            "Si una etiqueta más persistente no reduce la variabilidad entre folds, la hipótesis se refuta.",
        )
    redundant = features.get("redundant_pairs") or []
    if redundant:
        add(
            "Existe redundancia entre features que puede degradar el modelo lineal",
            f"{len(redundant)} pares superan el umbral de correlación configurado.",
            ("features.redundant_pairs",),
            "Evaluar un subconjunto de features no redundantes con validación temporal independiente.",
            "Si la eliminación no mejora la estabilidad entre folds, la hipótesis se refuta.",
        )
    low_mi = [
        name for name, info in (features.get("distributions") or {}).items()
        if info.get("discriminative_power", {}).get("mutual_information", 0) < 0.01
    ]
    if low_mi:
        add(
            "Algunas features aportan poca información sobre la etiqueta actual",
            "Información mutua baja en: " + ", ".join(sorted(low_mi)) + ".",
            ("features.distributions.*.discriminative_power",),
            "Probar conjuntos de features alternativos sin usar el test histórico para seleccionarlos.",
            "Si la información mutua sigue siendo baja en datos de validación nuevos, la hipótesis se confirma.",
        )
    if temporal.get("by_model"):
        unstable = [
            name for name, info in temporal["by_model"].items()
            if (info.get("metrics", {}).get("roc_auc", {}).get("std") or 0) > 0.1
        ]
        if unstable:
            add(
                "La discriminación depende fuertemente del periodo evaluado",
                "ROC-AUC inestable entre ventanas en: " + ", ".join(sorted(unstable)) + ".",
                ("temporal.by_model.*.metrics.roc_auc",),
                "Diseñar un experimento estratificado por régimen y periodo con ventanas no solapadas.",
                "Si la dispersión desaparece con ventanas independientes, la hipótesis se refuta.",
            )
    return tuple(proposals)


def build_report(
    frame: pd.DataFrame,
    records: list[dict[str, Any]],
    config: DiagnosticsConfig | None = None,
) -> DiagnosticsReport:
    config = config or DiagnosticsConfig()
    contents = [_content(record) for record in records]
    if not contents:
        raise DiagnosticsError("no hay entrenamientos persistidos para diagnosticar")
    base = contents[0]
    target_cfg = base.get("target") or {}
    horizon = int(target_cfg.get("horizon") or 5)
    vol_mult = float(target_cfg.get("vol_mult") or 0.5)
    features = tuple(base.get("features") or ())
    temporal_indices = (base.get("temporal") or {}).get("train_indices") or []

    clean = validate_ohlcv(frame)
    labels = make_labels(clean, horizon=horizon, vol_mult=vol_mult)

    audit = audit_experiment(records)
    target_diag = analyze_target(clean, config, horizon=horizon, vol_mult=vol_mult)
    feature_diag = analyze_features(clean, features, labels, config, train_indices=temporal_indices)
    temporal_diag = analyze_temporal(records, config)
    regime_diag = analyze_regimes(clean, labels, features, config)
    model_diag = analyze_models(records)
    hypotheses = build_hypotheses(target_diag, feature_diag, temporal_diag, regime_diag)

    conclusions: list[dict[str, Any]] = [
        {
            "conclusion": "comparabilidad de entrenamientos",
            "status": audit["status"],
            "evidence": "dataset_sha256, target, features y particiones idénticos",
        },
        {
            "conclusion": "distribución del target",
            "status": target_diag["status"],
            "evidence": "conteo y frecuencia de clases calculados sobre etiquetas persistidas",
        },
        {
            "conclusion": "redundancia de features",
            "status": DERIVED if feature_diag.get("redundant_pairs") else INSUFFICIENT_EVIDENCE,
            "evidence": "correlaciones calculadas sobre la partición de entrenamiento",
        },
        {
            "conclusion": "estabilidad temporal",
            "status": temporal_diag["status"],
            "evidence": "métricas agregadas de folds válidos de los informes",
        },
        {
            "conclusion": "resultados por régimen",
            "status": INSUFFICIENT_EVIDENCE,
            "evidence": "no se conservan predicciones por observación en los informes de entrenamiento",
        },
    ]
    warnings: list[str] = []
    if not audit["identical"]:
        warnings.append("Los entrenamientos no comparten configuración exacta; no son comparables.")
    if (target_diag.get("majority_share") or 0) > 0.35:
        warnings.append("La clase mayoritaria domina; el accuracy no es suficiente para comparar modelos.")
    if feature_diag.get("redundant_pairs"):
        warnings.append("Existen pares de features altamente correlacionados.")
    if not regime_diag.get("by_regime"):
        warnings.append("Evidencia insuficiente para atribuir rendimiento por régimen.")

    return DiagnosticsReport(
        dataset=str(base.get("dataset_sha256") or "")[:16],
        dataset_sha256=str(base.get("dataset_sha256") or ""),
        training_ids=tuple(audit["training_ids"]),
        comparability=audit,
        target_diagnostics=target_diag,
        feature_diagnostics=feature_diag,
        temporal_diagnostics=temporal_diag,
        regime_diagnostics=regime_diag,
        model_diagnostics=model_diag,
        alternative_targets={
            "status": PROPOSED,
            "protocol": (
                "Definir un nuevo conjunto de particiones cronológicas con gap y purga; "
                "evaluar horizontes y vol_mult alternativos solo en ese conjunto; "
                "no reutilizar el test del EXPERIMENTO 24 para seleccionar."
            ),
            "candidates": [
                {"horizon": h, "vol_mult": v}
                for h in (3, 5, 10) for v in (0.25, 0.5, 1.0)
            ],
            "note": "Opciones de investigación, no resultados ni recomendación de ganador.",
        },
        conclusions=tuple(conclusions),
        hypotheses=tuple(h.to_dict() for h in hypotheses),
        warnings=tuple(warnings),
        analyzer_identity=diagnostics_identity(config),
    )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def diagnostics_root() -> Path:
    explicit = os.environ.get("TRADINGAI_ML_DIAGNOSTICS_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "ml_diagnostics").resolve()


class DiagnosticsStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else diagnostics_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("diagnostics root must be a directory")

    def report_id(self, report: DiagnosticsReport) -> str:
        return REPORT_PREFIX + hashlib.sha256(canonical_bytes({
            "dataset_sha256": report.dataset_sha256,
            "training_ids": list(report.training_ids),
            "identity_hash": report.analyzer_identity["identity_hash"],
        })).hexdigest()[:16]

    def _path(self, report_id: str) -> Path:
        if not re.fullmatch(r"MD-[A-Za-z0-9]{1,64}", report_id):
            raise ValueError("invalid diagnostics report id")
        path = (self.root / f"{report_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("diagnostics path escapes the store root")
        return path

    def save_report(self, report: DiagnosticsReport) -> Path:
        content = _jsonable(report.to_dict())
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(self.report_id(report))
        if path.exists():
            raise DuplicateDiagnosticsError(f"diagnostics report already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_mldiag_", suffix=".json", delete=False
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
            raise DiagnosticsError(f"diagnostics report not found: {report_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptDiagnosticsError(f"unreadable diagnostics report: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptDiagnosticsError("unsupported diagnostics schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "target_diagnostics" not in content:
            raise CorruptDiagnosticsError("missing diagnostics content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptDiagnosticsError("content hash mismatch")
        return payload

    def list_reports(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{REPORT_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )
