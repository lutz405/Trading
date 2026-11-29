"""Read-mostly service layer for the research dashboard.

Presentation code never calls the quantitative core directly.  This module
adapts the existing orchestrator, store and runner APIs to dashboard-friendly
structures without reimplementing research logic or changing stored formats.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pandas as pd

from tradingai.backtesting.telemetry import TradeLedgerStore
from tradingai.data import quality as quality_core
from tradingai.data.validation import validate_ohlcv
from tradingai.ml.prediction_analysis import analyze_predictions
from tradingai.ml.prediction_analysis import prediction_analysis_identity as pred_analysis_identity
from tradingai.ml.prediction_analysis_r2 import (
    analyze_r2,
    prediction_analysis_r2_identity,
)
from tradingai.ml.prediction_capture_r3 import (
    DuplicateCaptureR3Error,
    PredictionCaptureStoreR3,
    capture_identity,
    from_r2,
    to_r2,
)
from tradingai.ml.prediction_ledger import (
    PredictionLedgerError,
    PredictionLedgerStore,
    prediction_ledger_identity,
)
from tradingai.ml.prediction_ledger_r2 import (
    DuplicateLedgerR2Error,
    PredictionLedgerR2Store,
    ledger_r2_identity,
)
from tradingai.research import cost_stress as cost_stress_core
from tradingai.research import intelligence as intelligence_core
from tradingai.research import ml_diagnostics as ml_diagnostics_core
from tradingai.research import ml_experiment_execution as execution_core
from tradingai.research import ml_experimental_protocol as protocol_core
from tradingai.research import ml_feature_availability_verification as availability_core
from tradingai.research import ml_feature_candidate_preflight as preflight_core
from tradingai.research import ml_feature_candidate_training as candidate_training_core
from tradingai.research import ml_feature_candidate_validation as candidate_validation_core
from tradingai.research import ml_feature_diagnostics as feature_diagnostics_core
from tradingai.research import ml_feature_engineering as feature_core
from tradingai.research import ml_feature_evidence_chain as evidence_chain_core
from tradingai.research import ml_feature_scale_normalization_research as scale_core
from tradingai.research import ml_feature_selection as selection_core
from tradingai.research import ml_feature_selection_evidence as binding_core
from tradingai.research import ml_feature_stability_research as stability_core
from tradingai.research import ml_first_experiment_specification as first_spec_core
from tradingai.research import ml_model_provenance as provenance_core
from tradingai.research import ml_partition_evidence_verification as partition_verification_core
from tradingai.research import ml_spe1_execution as spe1_execution_core
from tradingai.research import ml_statistical_reliability as reliability_core
from tradingai.research import ml_temporal_contract as temporal_core
from tradingai.research import ml_training as ml_training_core
from tradingai.research import ml_verified_prediction_evaluation as verified_core
from tradingai.research import performance_analysis as performance_core
from tradingai.research import strategy_intelligence as strategy_intelligence_core
from tradingai.research import trade_analytics as trade_analytics_core
from tradingai.research.experiment_store import ExperimentStore
from tradingai.research.explorer import SearchGrid, SelectionCriteria
from tradingai.research.orchestrator import (
    ResearchConfig,
    _temporal_boundaries,
    load_research,
    run_research,
)
from tradingai.research.regimes import REGIME_LABELS, RegimeConfig
from tradingai.research.runner import RunnerConfig, code_identity
from tradingai.research.strategies import Condition, StrategySpec
from tradingai.research.strategy_validation import WalkForwardSpec, load_validation

STRATEGY_PRESETS = ("trend_long", "trend_both")
METRIC_DEFINITIONS = {
    "net_return": "Retorno neto sobre el capital inicial de evaluación",
    "max_drawdown": "Máxima caída desde el pico de equity evaluado",
    "sharpe": "Ratio de Sharpe anualizado sobre retornos por barra",
    "profit_factor": "Ganancias brutas / pérdidas brutas (None si no computable)",
    "total_trades": "Número de operaciones cerradas en el periodo evaluado",
    "win_rate": "Fracción de operaciones con PnL > 0",
    "total_fees": "Comisiones totales contabilizadas en las operaciones",
    "total_slippage": "Slippage total contabilizado en las operaciones",
}


def store_root() -> Path:
    return Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser().resolve()


def data_dir() -> Path:
    return Path(os.environ.get("TRADINGAI_DATA_DIR", "data/raw")).expanduser().resolve()


def list_datasets(root: Path | None = None) -> list[str]:
    root = root or data_dir()
    if not root.exists():
        return []
    return sorted(p.name for p in root.glob("BTC_USDT_*.parquet"))


def load_dataset(filename: str, root: Path | None = None) -> pd.DataFrame:
    root = root or data_dir()
    if not filename or not re_safe(filename):
        raise ValueError("dataset inválido")
    path = (root / filename).resolve()
    if path.parent != root or not path.exists():
        raise ValueError(f"dataset no encontrado: {filename}")
    frame = pd.read_parquet(path)
    return validate_ohlcv(frame)


def re_safe(value: str) -> bool:
    return bool(value) and "/" not in value and "\\" not in value and ".." not in value


def list_research_summaries(root: Path | None = None) -> list[dict[str, Any]]:
    root = root or store_root()
    if not root.exists():
        return []
    summaries: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.rjson")):
        research_id = path.name[: -len(".rjson")]
        try:
            summaries.append(load_research(root, research_id))
        except Exception as exc:  # noqa: BLE001 - corrupt summaries are surfaced, not hidden
            summaries.append(
                {
                    "research_id": research_id,
                    "status": "CORRUPT",
                    "error": str(exc),
                    "created_at": "",
                }
            )
    return sorted(summaries, key=lambda s: str(s.get("created_at", "")), reverse=True)


def list_experiment_records(root: Path | None = None) -> list[dict[str, Any]]:
    root = root or store_root()
    store = ExperimentStore(root)
    records: list[dict[str, Any]] = []
    for experiment_id in store.list_experiments():
        try:
            records.append(store.load(experiment_id))
        except Exception as exc:  # noqa: BLE001 - corrupt records are surfaced
            records.append({"content": {"experiment_id": experiment_id}, "error": str(exc)})
    records.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return records


def build_research_config(
    *,
    research_id: str,
    timeframe: str,
    strategy_preset: str,
    threshold_low: float,
    threshold_high: float,
    allowed_regimes: tuple[str, ...],
    adx_threshold: float,
    atr_norm_threshold: float,
    ema_span: int,
    objective: str,
    min_trades: int,
    max_drawdown: float,
    max_candidates: int,
    wf_mode: str,
    initial_train_size: int,
    test_size: int,
    step: int,
    gap: int,
    warmup_bars: int,
    min_obs_per_window: int,
    min_folds: int,
) -> ResearchConfig:
    if strategy_preset not in STRATEGY_PRESETS:
        raise ValueError(f"strategia no soportada: {strategy_preset}")
    unknown = [r for r in allowed_regimes if r not in REGIME_LABELS or r == "unknown"]
    if unknown:
        raise ValueError(f"regímenes inválidos: {unknown}")
    if threshold_low <= 0 or threshold_high <= 0:
        raise ValueError("los umbrales deben ser positivos")

    entry_short: tuple[Condition, ...] = ()
    if strategy_preset == "trend_long":
        entry_long = (Condition("close", "gt", float(threshold_low)),)
        exit_conditions = (Condition("atr_norm", "gte", 0.08), Condition("close", "gte", 1e12))
    else:
        entry_long = (Condition("close", "gt", float(threshold_low)),)
        entry_short = (Condition("close", "lt", float(threshold_high)),)
        exit_conditions = (Condition("atr_norm", "gte", 0.08), Condition("close", "gte", 1e12))

    spec = StrategySpec(
        id=f"{strategy_preset}_dashboard",
        name=strategy_preset,
        direction="long" if strategy_preset == "trend_long" else "both",
        allowed_regimes=tuple(allowed_regimes),
        entry_long=entry_long,
        entry_short=entry_short,
        exit_conditions=exit_conditions,
        entry_min_confirmations=1,
    )
    grid = SearchGrid(condition_values={("close", "gt"): (float(threshold_low), float(threshold_high))})
    runner_cfg = RunnerConfig(
        experiment_id=f"{research_id}_runner",
        timeframe=timeframe,
        min_rows=30,
        regime_config=RegimeConfig(
            adx_period=14,
            atr_period=14,
            ema_span=int(ema_span),
            adx_threshold=float(adx_threshold),
            atr_norm_threshold=float(atr_norm_threshold),
        ),
    )
    wf_cfg = WalkForwardSpec(
        validation_id="dashboardwf",
        mode=wf_mode,
        initial_train_size=int(initial_train_size),
        train_window=int(initial_train_size),
        test_size=int(test_size),
        step=int(step),
        gap=int(gap),
        min_obs_per_window=int(min_obs_per_window),
        min_folds=int(min_folds),
        warmup_bars=int(warmup_bars),
        research_fraction=0.5,
        validation_fraction=0.25,
        max_candidates=int(max_candidates),
        criteria=SelectionCriteria(
            min_trades=int(min_trades),
            max_drawdown=float(max_drawdown) if max_drawdown > 0 else None,
            objective=objective,
        ),
    )
    return ResearchConfig(
        research_id=research_id,
        base_spec=spec,
        grid=grid,
        runner_config=runner_cfg,
        walk_forward=wf_cfg,
        selection=SelectionCriteria(
            min_trades=int(min_trades),
            max_drawdown=float(max_drawdown) if max_drawdown > 0 else None,
            objective=objective,
        ),
        max_candidates=int(max_candidates),
        timeframe=timeframe,
        store_root=store_root(),
    )


def validate_research_config(frame: pd.DataFrame, config: ResearchConfig) -> dict[str, Any]:
    return _temporal_boundaries(config, len(frame))


def execute_research(frame: pd.DataFrame, config: ResearchConfig) -> dict[str, Any]:
    return run_research(frame, config)


def compare_records(root: Path | None, experiment_ids: list[str]) -> list[dict[str, Any]]:
    root = root or store_root()
    store = ExperimentStore(root)
    comparisons = []
    for i, first in enumerate(experiment_ids):
        for second in experiment_ids[i + 1 :]:
            comparisons.append(store.compare(first, second))
    return comparisons


def walkforward_view(root: Path | None, research_id: str) -> dict[str, Any]:
    root = root or store_root()
    summary = load_research(root, research_id)
    validation_id = f"{research_id}_wf"
    try:
        stored = load_validation(ExperimentStore(root), validation_id)
    except Exception:  # noqa: BLE001 - summary may predate the validation file
        stored = {}
    folds = list(summary.get("validation", {}).get("folds", []))
    invalid = [f for f in folds if f.get("invalid_reason")]
    return {
        "research_id": research_id,
        "global_candidate_validated": summary.get("global_candidate_validated", False),
        "selected_config_id": summary.get("exploratory_selected_config_id"),
        "validated_config_ids": summary.get("validated_config_ids", []),
        "temporal_separation": summary.get("temporal_separation", {}),
        "folds": folds,
        "invalid_folds": invalid,
        "aggregate_oos": summary.get("validation", {}).get("aggregate_oos", {}),
        "validation_summary_hash": stored.get("content_sha256"),
    }


def provenance_view(root: Path | None, research_id: str | None = None) -> dict[str, Any]:
    identity = dict(code_identity())
    identity["code_identity_hash"] = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    result: dict[str, Any] = dict(identity)
    result["data_hash"] = None
    result["context_hash"] = None
    result["config_hash"] = None
    if research_id:
        summary = load_research(root or store_root(), research_id)
        result["data_hash"] = summary.get("data_hash")
        result["config_hash"] = summary.get("config_hash")
        result["context_hash"] = "incorporado en config_hash; no persistido como campo separado"
    result["coverage_note"] = (
        "source_hash cubre solo CODE_MODULES; no incluye dependencias externas, "
        "configuración, schemas ni datasets"
    )
    return result


def experiments_frame(records: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for record in records:
        content = record.get("content", {})
        metrics = content.get("metrics", {}) or {}
        rows.append(
            {
                "experiment_id": content.get("experiment_id"),
                "strategy_id": (content.get("strategy") or {}).get("id"),
                "timeframe": content.get("timeframe"),
                "period_start": str(content.get("period_start")) if content.get("period_start") else None,
                "period_end": str(content.get("period_end")) if content.get("period_end") else None,
                "data_hash": content.get("data_hash"),
                "config_hash": content.get("config_hash"),
                "code_version": content.get("code_version"),
                "created_at": record.get("created_at"),
                "net_return": metrics.get("net_return"),
                "max_drawdown": metrics.get("max_drawdown"),
                "sharpe": metrics.get("sharpe"),
                "total_trades": metrics.get("total_trades"),
            }
        )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# ML model provenance services (read-only aggregation)
# ---------------------------------------------------------------------------


def model_provenance_store(root: Path | None = None) -> Any:
    return provenance_core.ModelProvenanceStore((root or store_root()) / "model_provenance")


def model_provenance_view(root: Path | None = None) -> dict[str, Any]:
    """Aggregate persisted provenance plus training/capture references."""

    root = root or store_root()
    store = model_provenance_store(root)
    models = store.list_models()
    calibrators = store.list_calibrators()
    capture_ids = set(capture_store_r3(root).list_trainings())
    training_ids = set(ml_training_store(root).list_trainings())
    verification = store.verify_references()
    return {
        "models": models,
        "calibrators": calibrators,
        "verification": verification,
        "n_capture_records": len(capture_ids),
        "n_training_records": len(training_ids),
        "linked": [
            {
                "model_id": item["model_id"],
                "training_linked": bool(item.get("training_id") in training_ids),
                "capture_linked": bool(item.get("training_id") in capture_ids),
            }
            for item in models
        ],
        "identity": provenance_core.provenance_identity(),
        "limitations": (
            "Solo se muestran registros persistidos; la vista no entrena ni verifica modelos.",
            "Los artefactos históricos sin registro de procedencia aparecen como no disponibles.",
        ),
    }


# ---------------------------------------------------------------------------
# ML decision-time enforcement R2 services (read-only aggregation)
# ---------------------------------------------------------------------------


def temporal_contract_store(root: Path | None = None) -> Any:
    return temporal_core.TemporalContractStore((root or store_root()) / "temporal_contracts")


def temporal_diagnostics_view(root: Path | None = None) -> dict[str, Any]:
    """Aggregate persisted temporal contracts and R3 evidence; never writes."""

    root = root or store_root()
    store = temporal_contract_store(root)
    contract_ids = store.list_contracts()
    records: list[dict[str, Any]] = []
    for contract_id in contract_ids:
        payload = store.load(contract_id)
        records.append(payload["content"])

    counts = {status: 0 for status in temporal_core.VALID_STATUSES}
    for item in records:
        status = item.get("temporal_validation_status")
        if status in counts:
            counts[status] += 1

    captures: list[dict[str, Any]] = []
    for training_id in capture_store_r3(root).list_trainings():
        content = capture_store_r3(root).load(training_id)["content"]
        statuses = [
            row.get("temporal_validation_status")
            for row in content.get("predictions", [])
        ]
        captures.append({
            "training_id": training_id,
            "capture_id": content.get("capture_id"),
            "temporal_enforcement": bool(content.get("temporal_enforcement")),
            "verified": statuses.count(temporal_core.VERIFIED),
            "invalid": statuses.count(temporal_core.INVALID),
            "not_verifiable": statuses.count(temporal_core.NOT_VERIFIABLE),
            "missing": sum(1 for status in statuses if status is None),
            "models": sorted({
                str(row.get("model_id")) for row in content.get("predictions", [])
                if row.get("model_id")
            }),
            "folds": sorted({
                str(row.get("fold_id")) for row in content.get("predictions", [])
                if row.get("fold_id")
            }),
        })
    return {
        "contracts": records,
        "status_counts": counts,
        "captures": captures,
        "identity": temporal_core.temporal_identity(),
        "limitations": (
            "Solo se muestran contratos persistidos; la vista no deriva ni valida evidencia nueva.",
            "Una predicción sin contrato VERIFIED no puede aceptarse como evidencia válida.",
        ),
    }


# ---------------------------------------------------------------------------
# ML verified prediction evaluation services (consumer, read-only by default)
# ---------------------------------------------------------------------------


def verified_evaluation_store(root: Path | None = None) -> Any:
    return verified_core.VerifiedEvaluationStore(
        (root or store_root()) / "verified_prediction_evaluation"
    )


def _evaluation_context(root: Path) -> dict[str, Any]:
    """Read-only provenance and temporal context shared by EV1/SR1 builders."""

    provenance = model_provenance_store(root)
    temporal = temporal_contract_store(root)
    return {
        "models": {item["model_id"]: item for item in provenance.list_models()},
        "calibrators": {
            item["calibrator_id"]: item for item in provenance.list_calibrators()
        },
        "contracts": {
            contract_id: temporal.load(contract_id)["content"]
            for contract_id in temporal.list_contracts()
        },
    }


def evaluate_verified_capture(
    training_id: str,
    *,
    root: Path | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Evaluate an existing R3 capture; never trains or writes by default."""

    root = root or store_root()
    capture = capture_store_r3(root).load(training_id)
    context = _evaluation_context(root)
    record = verified_core.evaluate_capture(capture, **context)
    if persist:
        verified_evaluation_store(root).save(record)
    return record


def verified_evaluation_view(root: Path | None = None) -> dict[str, Any]:
    """Aggregate evaluations without writing, training or creating predictions."""

    root = root or store_root()
    evaluations = [
        evaluate_verified_capture(training_id, root=root)
        for training_id in capture_store_r3(root).list_trainings()
    ]
    stored = [
        verified_evaluation_store(root).load(evaluation_id)["content"]
        for evaluation_id in verified_evaluation_store(root).list_evaluations()
    ]
    comparability: list[dict[str, Any]] = []
    for index, left in enumerate(evaluations):
        for right in evaluations[index + 1:]:
            comparability.append({
                "left": left.get("training_id"),
                "right": right.get("training_id"),
                **verified_core.comparability(left, right),
            })
    return {
        "evaluations": evaluations,
        "stored": stored,
        "comparability": comparability,
        "identity": verified_core.verified_evaluation_identity(),
        "limitations": (
            "La vista solo evalúa evidencia ya capturada; no entrena ni genera predicciones.",
            "Las métricas aisladas no demuestran capacidad predictiva ni rentabilidad.",
        ),
    }


# ---------------------------------------------------------------------------
# ML statistical reliability services (consumer, read-only by default)
# ---------------------------------------------------------------------------


def statistical_reliability_store(root: Path | None = None) -> Any:
    return reliability_core.StatisticalReliabilityStore(
        (root or store_root()) / "statistical_reliability"
    )


def verified_observations(training_id: str, *, root: Path | None = None) -> list[dict[str, Any]]:
    """Derive the VERIFIED-only series referenced by an EV1 evaluation."""

    root = root or store_root()
    capture = capture_store_r3(root).load(training_id)
    content = capture.get("content", capture)
    context = _evaluation_context(root)
    classified = verified_core.classify_rows(
        content.get("predictions") or [], **context
    )
    horizon = None
    try:
        horizon = (ml_training_store(root).load(training_id)["content"]
                   ["config"]["target"]["horizon"])
    except Exception:  # noqa: BLE001, S110 - horizon is optional for inference
        pass
    rows = []
    for row in classified["verified"]:
        clone = dict(row)
        if horizon is not None:
            clone["horizon"] = int(horizon)
        rows.append(clone)
    return rows


def build_statistical_reliability(
    training_id: str,
    *,
    root: Path | None = None,
    persist: bool = False,
    metrics: tuple[str, ...] = reliability_core.VALID_METRICS,
    block_length: int | None = None,
    replicas: int = reliability_core.DEFAULT_REPLICAS,
    confidence: float = reliability_core.DEFAULT_CONFIDENCE,
    alpha: float | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    """Build an SR1 record from an existing EV1 evaluation; no writes by default."""

    root = root or store_root()
    evaluation = evaluate_verified_capture(training_id, root=root)
    record = reliability_core.build_reliability(
        evaluation, observations=verified_observations(training_id, root=root),
        metrics=metrics, block_length=block_length, replicas=replicas,
        confidence=confidence, alpha=alpha, seed=seed,
    )
    if persist:
        statistical_reliability_store(root).save(record)
    return record


def statistical_reliability_view(root: Path | None = None) -> dict[str, Any]:
    """Aggregate SR1 diagnostics without writing or running experiments."""

    root = root or store_root()
    training_ids = capture_store_r3(root).list_trainings()[:8]
    records = [
        build_statistical_reliability(
            training_id, root=root, metrics=("accuracy", "brier", "roc_auc"),
            replicas=120, seed=0,
        )
        for training_id in training_ids
    ]
    comparisons: list[dict[str, Any]] = []
    pairs = [
        (index, other)
        for index in range(len(records))
        for other in range(index + 1, len(records))
    ][:10]
    for index, other in pairs:
        left = records[index]
        right = records[other]
        left_obs = verified_observations(training_ids[index], root=root)
        right_obs = verified_observations(training_ids[other], root=root)
        left_horizon = left_obs[0].get("horizon") if left_obs else None
        right_horizon = right_obs[0].get("horizon") if right_obs else None
        result = reliability_core.compare_paired(
            {
                "classes": left.get("classes"),
                "dataset_hash": left.get("dataset_hash"),
                "target_hash": left.get("target_hash"),
                "horizon": left_horizon,
                "partition": "all",
                "period": [],
                "inclusion_criteria": {"temporal_status": "VERIFIED"},
            },
            {
                "classes": right.get("classes"),
                "dataset_hash": right.get("dataset_hash"),
                "target_hash": right.get("target_hash"),
                "horizon": right_horizon,
                "partition": "all",
                "period": [],
                "inclusion_criteria": {"temporal_status": "VERIFIED"},
            },
            left_rows=left_obs, right_rows=right_obs,
            metric="accuracy", replicas=120, seed=0, n_comparisons=max(1, len(pairs)),
        )
        comparisons.append({
            "left": training_ids[index], "right": training_ids[other], **result,
        })
    stored = [
        statistical_reliability_store(root).load(record_id)["content"]
        for record_id in statistical_reliability_store(root).list_records()
    ]
    return {
        "records": records,
        "stored": stored,
        "comparisons": comparisons,
        "identity": reliability_core.statistical_reliability_identity(),
        "limitations": (
            "La vista solo inferencia sobre evidencia existente; no entrena ni predice.",
            "No se presentan rankings cuando la evidencia no es concluyente.",
        ),
    }


# ---------------------------------------------------------------------------
# ML prediction capture R3 services
# ---------------------------------------------------------------------------


def capture_store_r3(root: Path | None = None) -> Any:
    return PredictionCaptureStoreR3((root or store_root()) / "prediction_capture_r3")


def capture_from_r2(training_id: str, root: Path | None = None) -> dict[str, Any]:
    """Adapt an R2 ledger into R3 without training or recalibration."""

    root = root or store_root()
    r2_content = prediction_ledger_r2_store(root).load(training_id)["content"]
    store = capture_store_r3(root)
    try:
        store.save(from_r2(r2_content))
    except DuplicateCaptureR3Error:
        pass
    return store.load(training_id)["content"]


def analyze_capture_r3(training_id: str, root: Path | None = None) -> dict[str, Any]:
    """Reuse R2 analysis on R3 evidence; never duplicate metrics."""

    content = capture_store_r3(root or store_root()).load(training_id)["content"]
    return analyze_r2(to_r2(content))


def capture_identity_view() -> dict[str, Any]:
    return capture_identity()


# ---------------------------------------------------------------------------
# ML prediction evidence R2 services
# ---------------------------------------------------------------------------


def prediction_ledger_r2_store(root: Path | None = None) -> Any:
    return PredictionLedgerR2Store((root or store_root()) / "prediction_ledger_r2")


def migrate_r1_ledger(training_id: str, root: Path | None = None) -> dict[str, Any]:
    """Create an R2 ledger from an R1 record without modifying the original."""

    root = root or store_root()
    store = prediction_ledger_r2_store(root)
    try:
        store.migrate_r1(training_id, r1_root=prediction_ledger_store(root).root)
    except DuplicateLedgerR2Error:
        pass
    return store.load(training_id)["content"]


def analyze_r2_ledger(
    training_id: str | None = None,
    root: Path | None = None,
) -> dict[str, Any] | None:
    store = prediction_ledger_r2_store(root)
    ids = store.list_trainings()
    target = training_id if training_id in ids else (ids[0] if ids else None)
    if target is None:
        return None
    return analyze_r2(store.load(target))


def prediction_evidence_r2_identity_view() -> dict[str, Any]:
    return {
        "ledger": ledger_r2_identity(),
        "analysis": prediction_analysis_r2_identity(),
    }


# ---------------------------------------------------------------------------
# ML experiment execution services
# ---------------------------------------------------------------------------


def execution_store(root: Path | None = None) -> Any:
    return execution_core.ExecutionStore((root or store_root()) / "experiment_execution")


def list_execution_reports(root: Path | None = None) -> list[dict[str, Any]]:
    store = execution_store(root)
    return [store.load_report(report_id) for report_id in store.list_reports()]


def execution_identity_view() -> dict[str, Any]:
    return execution_core.execution_identity()


def initial_campaign_view(dataset: str) -> list[dict[str, Any]]:
    return list(execution_core.initial_campaign(dataset))


def execute_campaign_design(
    protocol_id: str,
    *,
    dataset: str,
    horizon: int,
    vol_mult: float,
    model: str,
    feature_set: str,
    confirm: bool,
    root: Path | None = None,
) -> dict[str, Any]:
    """Execute one frozen campaign design after explicit confirmation."""

    root = root or store_root()
    design = protocol_core.ExperimentalDesign(
        protocol_id=protocol_id, dataset=dataset, horizon=int(horizon),
        vol_mult=float(vol_mult), model=model, feature_set=feature_set,
        feature_cols=protocol_core.FEATURE_SETS[feature_set],
    )
    if any(item["protocol_id"] == protocol_id for item in execution_core.initial_campaign(dataset)) is False:
        raise execution_core.ExecutionError("el diseño no pertenece a la campaña inicial declarada")
    frame = load_dataset(dataset, root=data_dir())
    frozen = protocol_core.freeze_design(
        design, frame,
        dataset_sha256=ml_training_core.dataset_sha256(frame),
        code_identity_hash=ml_training_core.training_identity()["code_identity"]["source_hash"],
    )
    report = execution_core.execute_design(
        design=design, frozen=frozen, frame=frame, confirm=confirm,
        training_store=ml_training_store(root),
        ledger_store=prediction_ledger_store(root),
        experiment_id="EXP27-CAMPAIGN",
    )
    store = execution_store(root)
    report_id = store.report_id(report)
    try:
        store.save_report(report)
    except execution_core.DuplicateExecutionError:
        pass
    return {**report.to_dict(), "report_id": report_id}


# ---------------------------------------------------------------------------
# ML experimental protocol services
# ---------------------------------------------------------------------------


def protocol_store(root: Path | None = None) -> Any:
    return protocol_core.ProtocolStore((root or store_root()) / "experimental_protocol")


def list_protocol_reports(root: Path | None = None) -> list[dict[str, Any]]:
    store = protocol_store(root)
    return [store.load_report(report_id) for report_id in store.list_reports()]


def protocol_identity_view() -> dict[str, Any]:
    return protocol_core.protocol_identity()


def build_protocol_report_view(
    protocol_id: str,
    *,
    dataset: str,
    horizon: int,
    vol_mult: float,
    model: str,
    feature_set: str,
    training_ids: tuple[str, ...] = (),
    root: Path | None = None,
) -> dict[str, Any]:
    """Review a frozen design and already-persisted results; never trains."""

    root = root or store_root()
    if any(training_id in protocol_core.HISTORICAL_EXPERIMENT_TEST for training_id in training_ids):
        raise protocol_core.ProtocolError(
            "El test del EXPERIMENTO 24 no puede reutilizarse para selección."
        )
    design = protocol_core.ExperimentalDesign(
        protocol_id=protocol_id, dataset=dataset, horizon=int(horizon),
        vol_mult=float(vol_mult), model=model, feature_set=feature_set,
        feature_cols=protocol_core.FEATURE_SETS[feature_set],
    )
    frame = load_dataset(dataset, root=data_dir())
    frozen = protocol_core.freeze_design(
        design, frame,
        dataset_sha256=ml_training_core.dataset_sha256(frame),
        code_identity_hash=ml_training_core.training_identity()["code_identity"]["source_hash"],
    )
    report = protocol_core.build_protocol_report(
        design=design, frozen=frozen, frame=frame,
        ledger_store=prediction_ledger_store(root), training_ids=training_ids,
    )
    store = protocol_store(root)
    report_id = store.report_id(report)
    try:
        store.save_report(report)
    except protocol_core.DuplicateProtocolError:
        pass
    return {**report.to_dict(), "report_id": report_id}


# ---------------------------------------------------------------------------
# ML prediction evidence services
# ---------------------------------------------------------------------------


def prediction_ledger_store(root: Path | None = None) -> Any:
    return PredictionLedgerStore((root or store_root()) / "prediction_ledger")


def list_prediction_ledgers(root: Path | None = None) -> list[dict[str, Any]]:
    store = prediction_ledger_store(root)
    return [store.load(training_id) for training_id in store.list_trainings()]


def analyze_prediction_evidence(
    training_id: str | None = None,
    *,
    partition: str | None = None,
    fold_id: str | None = None,
    root: Path | None = None,
) -> dict[str, Any] | None:
    ledgers = list_prediction_ledgers(root)
    target = next(
        (item for item in ledgers if item["content"].get("training_id") == training_id),
        ledgers[0] if ledgers else None,
    )
    if target is None:
        return None
    rows = [
        row for row in target["content"]["predictions"]
        if (partition is None or row.get("partition") == partition)
        and (fold_id is None or row.get("fold_id") == fold_id)
    ]
    analysis = analyze_predictions(rows)
    return {
        "training_id": target["content"].get("training_id"),
        "ledger_id": target["content"].get("ledger_id"),
        "n_available": len(rows),
        "analysis": analysis,
    }


def prediction_evidence_identity_view() -> dict[str, Any]:
    return {"ledger": prediction_ledger_identity(), "analysis": pred_analysis_identity()}


# ---------------------------------------------------------------------------
# ML diagnostics services
# ---------------------------------------------------------------------------


def ml_diagnostics_store(root: Path | None = None) -> Any:
    return ml_diagnostics_core.DiagnosticsStore((root or store_root()) / "ml_diagnostics")


def analyze_ml_diagnostics(
    training_ids: list[str] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Diagnose persisted trainings; never trains or selects configurations."""

    root = root or store_root()
    store = ml_training_store(root)
    ids = training_ids or store.list_trainings()
    records = [store.load(training_id) for training_id in ids]
    if not records:
        raise ml_diagnostics_core.DiagnosticsError("no hay entrenamientos persistidos")
    content = _content_of(records[0])
    dataset = str((content.get("config") or {}).get("dataset") or "")
    frame = load_dataset(dataset, root=data_dir()) if dataset else None
    if frame is None:
        raise ml_diagnostics_core.DiagnosticsError("el dataset histórico no está disponible")
    report = ml_diagnostics_core.build_report(frame, records)
    report_store = ml_diagnostics_store(root)
    report_id = report_store.report_id(report)
    try:
        report_store.save_report(report)
    except ml_diagnostics_core.DuplicateDiagnosticsError:
        pass
    return {**report.to_dict(), "report_id": report_id}


def _content_of(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("content")
    return value if isinstance(value, dict) else {}


def list_ml_diagnostics_reports(root: Path | None = None) -> list[dict[str, Any]]:
    store = ml_diagnostics_store(root)
    return [store.load_report(report_id) for report_id in store.list_reports()]


def ml_diagnostics_identity_view() -> dict[str, Any]:
    return ml_diagnostics_core.diagnostics_identity()


# ---------------------------------------------------------------------------
# ML feature engineering services (read-only)
# ---------------------------------------------------------------------------


def feature_engineering_profiles() -> tuple[str, ...]:
    return tuple(sorted(feature_core.PROFILES))


def feature_manifest_store(root: Path | None = None) -> Any:
    return feature_core.FeatureManifestStore(
        (root or store_root()) / "feature_manifests"
    )


def feature_engineering_view(
    dataset: str | None = None,
    *,
    profile: str = "baseline_r1",
    root: Path | None = None,
) -> dict[str, Any]:
    """Inspect the catalog and profiles; never trains or writes."""

    root = root or store_root()
    catalog = [item.to_dict() for item in feature_core.REGISTRY.definitions()]
    profiles = []
    for name in sorted(feature_core.PROFILES):
        manifest = feature_core.build_manifest(feature_core.get_profile(name))
        profiles.append({
            "profile": name,
            "version": manifest.version,
            "n_features": len(manifest.names),
            "manifest_hash": manifest.manifest_hash,
            "features": list(manifest.names),
        })
    diagnostics: dict[str, Any] = {
        "status": feature_core.NOT_AVAILABLE,
        "reason": "sin dataset seleccionado",
    }
    if dataset:
        try:
            frame = load_dataset(dataset, root=data_dir())
            result = feature_core.build_profile_frame(frame, profile)
            diagnostics = {
                "status": feature_core.VERIFIED,
                "n_rows": result.diagnostics["n_rows"],
                "columns": len(result.diagnostics["columns"]),
                "nan_counts": result.diagnostics["nan_counts"],
                "coverage": result.diagnostics["coverage"],
                "skipped_features": result.diagnostics["skipped_features"],
                "correlations": result.diagnostics["correlations"],
                "manifest_hash": result.manifest.manifest_hash,
                "decision_instant": result.availability["decision_instant"],
            }
        except Exception as exc:  # noqa: BLE001 - surface diagnosis limitation in UI
            diagnostics = {
                "status": feature_core.NOT_AVAILABLE,
                "reason": str(exc),
            }
    stored = [
        feature_manifest_store(root).load(item)["content"]
        for item in feature_manifest_store(root).list_manifests()
    ]
    return {
        "catalog": catalog,
        "profiles": profiles,
        "diagnostics": diagnostics,
        "stored_manifests": stored,
        "identity": feature_core.feature_engineering_identity(),
        "limitations": (
            "Correlaciones son diagnósticos descriptivos, no evidencia de capacidad predictiva.",
            "Ningún perfil se declara mejor sin evaluación experimental controlada.",
            "La vista no entrena, no predice y no persiste manifiestos.",
        ),
    }


# ---------------------------------------------------------------------------
# ML feature diagnostics services (read-only)
# ---------------------------------------------------------------------------


def feature_diagnostics_store(root: Path | None = None) -> Any:
    return feature_diagnostics_core.FeatureDiagnosticsStore(
        (root or store_root()) / "feature_diagnostics"
    )


def feature_diagnostics_view(
    dataset: str | None = None,
    *,
    profile: str = "baseline_r1",
    root: Path | None = None,
) -> dict[str, Any]:
    """Inspect descriptive diagnostics; never trains or writes."""

    root = root or store_root()
    current: dict[str, Any] = feature_diagnostics_core._status(
        feature_diagnostics_core.NOT_AVAILABLE, "sin dataset seleccionado"
    )
    if dataset:
        try:
            frame = load_dataset(dataset, root=data_dir())
            built = feature_core.build_profile_frame(frame, profile)
            current = feature_diagnostics_core.build_diagnostics(
                built, dataset_hash=feature_core.content_sha256(frame.to_dict("records")),
                profile_id=profile,
            )
        except Exception as exc:  # noqa: BLE001 - surface limitation in the UI
            current = feature_diagnostics_core._status(
                feature_diagnostics_core.NOT_AVAILABLE, str(exc)
            )
    stored = [
        feature_diagnostics_store(root).load(item)["content"]
        for item in feature_diagnostics_store(root).list_records()
    ]
    return {
        "current": current,
        "stored": stored,
        "identity": feature_diagnostics_core.feature_diagnostics_identity(),
        "limitations": (
            "Diagnósticos descriptivos: no miden capacidad predictiva ni rentabilidad.",
            "La vista no entrena, no predice y no persiste resultados.",
        ),
    }


def feature_stability_research_view(root: Path | None = None) -> dict[str, Any]:
    """Descriptive train-only stability/redundancy summary; strictly read-only."""

    return {
        "current": stability_core.investigation_summary(root=root or store_root()),
        "stored": [],
        "identity": {
            "investigation_version": stability_core.INVESTIGATION_VERSION,
            "statuses": [
                stability_core.STATUS_OBSERVED,
                stability_core.STATUS_INSUFFICIENT,
                stability_core.STATUS_NOT_VERIFIABLE,
                stability_core.STATUS_NOT_AVAILABLE,
            ],
        },
        "limitations": (
            "Investigación descriptiva: no entrena, no predice y no persiste artefactos.",
            "Solo se analiza el segmento de entrenamiento; sin etiquetas ni métricas de validación/test.",
            "Las propuestas son hipótesis, no candidatos autorizados para SPE1.",
        ),
    }


def feature_scale_normalization_view(root: Path | None = None) -> dict[str, Any]:
    """Descriptive scale vs relative-behaviour summary; strictly read-only."""

    return {
        "current": scale_core.scale_normalization_summary(root=root or store_root()),
        "stored": [],
        "identity": {
            "investigation_version": scale_core.INVESTIGATION_VERSION,
            "classifications": [
                scale_core.SCALE_DRIVEN_DRIFT,
                scale_core.RELATIVE_BEHAVIOR_DRIFT,
                scale_core.MIXED_DRIFT,
                scale_core.INSUFFICIENT_EVIDENCE,
                scale_core.STATUS_NOT_VERIFIABLE,
            ],
        },
        "limitations": (
            "Investigación descriptiva: no entrena, no predice y no persiste artefactos.",
            "Una feature más estable estadísticamente no es necesariamente más predictiva.",
            "Las variantes normalizadas son hipótesis, no candidatos autorizados.",
        ),
    }


# ---------------------------------------------------------------------------
# ML feature candidate validation services (read-only)
# ---------------------------------------------------------------------------


def feature_candidate_validation_store(root: Path | None = None) -> Any:
    return candidate_validation_core.FeatureCandidateValidationStore(
        (root or store_root()) / "feature_candidate_validation"
    )


def feature_candidate_validation_view(
    dataset: str | None = None,
    *,
    profile: str = "baseline_r1",
    root: Path | None = None,
) -> dict[str, Any]:
    """Validate FS1 candidates against all five evidence layers; no writes."""

    root = root or store_root()
    current: dict[str, Any] = {
        "status": candidate_validation_core.NOT_VERIFIABLE,
        "reason": "sin dataset seleccionado", "validations": [],
    }
    if dataset:
        try:
            import numpy as np

            frame = load_dataset(dataset, root=data_dir())
            clean = ml_training_core.validate_ohlcv(frame)
            config = partition_verification_core.PartitionConfiguration(
                n_rows=len(clean), train_fraction=0.5, validation_fraction=0.2,
                horizon=5, gap=5, embargo=5,
            )
            source = partition_verification_core.SourcePositions(
                tuple(int(value) for value in np.arange(len(clean))),
                tuple(int(value) for value in np.arange(len(clean))),
            )
            evidence = partition_verification_core.build_partition_evidence(
                df=clean, config=config, source=source
            )
            partition_result = partition_verification_core.verify_partition_evidence(
                evidence, df=clean, config=config, source=source
            )
            legacy_partition = ml_training_core.temporal_partition(
                np.asarray(source.positions), np.asarray(source.ordinals),
                len(clean), config.to_training_config(),
            )
            legacy_evidence = binding_core.partition_evidence_from_component(
                legacy_partition, timestamps=clean["timestamp"].tolist(),
                dataset_hash=ml_training_core.dataset_sha256(clean),
            )
            train = clean.iloc[list(evidence.train_positions)].reset_index(drop=True)
            built = feature_core.build_profile_frame(train, profile)
            dataset_identity = binding_core.build_dataset_identity(
                clean, source_id=dataset, manifest=built.manifest
            )
            diagnostics = feature_diagnostics_core.build_diagnostics(
                built, dataset_hash=dataset_identity.dataset_hash, profile_id=profile
            )
            selection = selection_core.build_selection(
                built, diagnostics,
                evidence=selection_core.SelectionEvidence(
                    partition="train",
                    train_end_position=legacy_evidence.train_end_position,
                    train_end_timestamp=legacy_evidence.train_end_timestamp,
                    n_observations=legacy_evidence.n_observations,
                    source="dashboard_read_only",
                ),
                dataset_hash=dataset_identity.dataset_hash,
            )
            binding = binding_core.build_binding(
                selection=selection, dataset=dataset_identity, evidence=legacy_evidence,
                diagnostics=diagnostics, manifest=built.manifest, built=built,
                declared_partition="train", partition_verification=partition_result,
                require_partition_reconstruction=True,
            )
            validations = [
                candidate_validation_core.validate_candidate(
                    candidate, built=built, diagnostics=diagnostics, selection=selection,
                    binding=binding, partition_verification=partition_result,
                    dataset_hash=dataset_identity.dataset_hash, horizon=5,
                    training_end=legacy_evidence.train_end_timestamp,
                )
                for candidate in selection.get("candidates") or []
            ]
            current = {
                "status": candidate_validation_core.VALIDATED,
                "validations": validations,
                "comparison": candidate_validation_core.compare_candidates(validations),
            }
        except Exception as exc:  # noqa: BLE001 - surface limitation in the UI
            current = {**current, "reason": str(exc)}
    stored = [
        feature_candidate_validation_store(root).load(item)["content"]
        for item in feature_candidate_validation_store(root).list_records()
    ]
    return {
        "current": current,
        "stored": stored,
        "identity": candidate_validation_core.feature_candidate_validation_identity(),
        "limitations": (
            "La validación es estructural y descriptiva; no mide capacidad predictiva.",
            "La vista no entrena, no predice y no persiste resultados.",
        ),
    }


# ---------------------------------------------------------------------------
# Feature evidence chain services (read-only)
# ---------------------------------------------------------------------------


def _feature_evidence_chain_stores(root: Path) -> dict[str, Any]:
    return {
        "fc1_store": candidate_validation_core.FeatureCandidateValidationStore(
            root / "feature_candidate_validation"
        ),
        "fs1_store": selection_core.FeatureSelectionStore(root / "feature_selection"),
        "fb1_store": binding_core.FeatureSelectionEvidenceStore(
            root / "feature_selection_evidence"
        ),
        "pv1_store": partition_verification_core.PartitionVerificationStore(
            root / "partition_verification"
        ),
        "fd1_store": feature_diagnostics_core.FeatureDiagnosticsStore(
            root / "feature_diagnostics"
        ),
        "pf1_store": preflight_core.FeatureCandidatePreflightStore(
            root / "feature_candidate_preflight"
        ),
        "av2_store": availability_core.FeatureAvailabilityStore(
            root / "feature_availability_verification"
        ),
    }


def feature_evidence_chain_view(
    fc1_id: str | None = None, *,
    dataset: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Verify persisted provenance links; never rebuilds missing evidence."""

    root = root or store_root()
    fc1_store = candidate_validation_core.FeatureCandidateValidationStore(
        (root or store_root()) / "feature_candidate_validation"
    )
    ids = fc1_store.list_records()
    selected = fc1_id or (ids[0] if ids else None)
    dataset_hash = None
    manifest_hash = None
    if dataset:
        try:
            frame = load_dataset(dataset, root=data_dir())
            dataset_hash = ml_training_core.dataset_sha256(frame)
        except Exception:  # noqa: BLE001, S110 - fall back to stored dataset hash
            pass
    fc1 = fc1_store.load(selected)["content"] if selected else None
    dataset_hash = dataset_hash or (fc1 or {}).get("dataset_hash")
    manifest_hash = (fc1 or {}).get("feature_manifest_hash")
    if fc1 is None or dataset_hash is None or manifest_hash is None:
        return {
            "status": evidence_chain_core.NOT_VERIFIABLE,
            "reason": "FC1 o hashes de dataset/manifiesto no disponibles",
            "selected": selected,
        }
    result = evidence_chain_core.verify_chain(
        fc1_id=str(selected), fc1_store=fc1_store,
        fs1_store=selection_core.FeatureSelectionStore(
            (root or store_root()) / "feature_selection"
        ),
        fb1_store=binding_core.FeatureSelectionEvidenceStore(
            (root or store_root()) / "feature_selection_evidence"
        ),
        pv1_store=partition_verification_core.PartitionVerificationStore(
            (root or store_root()) / "partition_verification"
        ),
        fd1_store=feature_diagnostics_core.FeatureDiagnosticsStore(
            (root or store_root()) / "feature_diagnostics"
        ),
        pf1_store=preflight_core.FeatureCandidatePreflightStore(
            (root or store_root()) / "feature_candidate_preflight"
        ),
        av2_store=availability_core.FeatureAvailabilityStore(
            (root or store_root()) / "feature_availability_verification"
        ),
        dataset_hash=dataset_hash, manifest_hash=manifest_hash,
    )
    return {**result, "selected": selected, "available_fc1": ids}


# ---------------------------------------------------------------------------
# First controlled experiment specification services (read-only by default)
# ---------------------------------------------------------------------------


def first_experiment_spec_view(
    dataset: str | None = None,
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    """Inspect or prepare the frozen spec; never trains or predicts."""

    root = root or store_root()
    store = protocol_store(root)
    current: dict[str, Any] = first_spec_core._status("BLOCKED", "sin dataset seleccionado")
    if dataset:
        try:
            frame = load_dataset(dataset, root=data_dir())
            file_path = data_dir() / dataset
            dataset_info = first_spec_core.describe_dataset(
                frame, name=dataset,
                file_sha256=first_spec_core.content_sha256(file_path.read_bytes()),
            )
            selection = first_spec_core.select_candidate(
                dataset_hash=dataset_info["dataset_hash"],
                fc1_store=candidate_validation_core.FeatureCandidateValidationStore(
                    (root or store_root()) / "feature_candidate_validation"
                ),
                fb1_store=binding_core.FeatureSelectionEvidenceStore(
                    (root or store_root()) / "feature_selection_evidence"
                ),
                pv1_store=partition_verification_core.PartitionVerificationStore(
                    (root or store_root()) / "partition_verification"
                ),
                pf1_store=preflight_core.FeatureCandidatePreflightStore(
                    (root or store_root()) / "feature_candidate_preflight"
                ),
                av2_store=availability_core.FeatureAvailabilityStore(
                    (root or store_root()) / "feature_availability_verification"
                ),
            )
            if selection.get("status") == "VERIFIED":
                current = first_spec_core.build_specification(
                    dataset=dataset_info, frame=frame, candidate=selection["candidate"],
                )
            else:
                current = {**selection, "dataset": dataset_info}
        except Exception as exc:  # noqa: BLE001 - surface limitation in the UI
            current = first_spec_core._status("BLOCKED", str(exc))
    return {
        "current": current,
        "frozen": first_spec_core.list_frozen_specifications(store),
        "identity": first_spec_core.spec_identity(),
        "limitations": (
            "La vista no entrena modelos ni genera predicciones.",
            "Experimento 24 y la campaña A/B/C no se reutilizan como este experimento.",
        ),
    }


def freeze_first_experiment_spec(
    dataset: str,
    *,
    confirm: bool = False,
    decision: str = first_spec_core.GATE_BLOCKED,
    root: Path | None = None,
) -> dict[str, Any]:
    """Freeze the spec via the existing ProtocolStore; default is BLOCKED."""

    if confirm is not True:
        raise ValueError("Se requiere confirmación explícita para congelar la especificación.")
    view = first_experiment_spec_view(dataset, root=root)
    current = view["current"]
    if current.get("frozen_hash") is None:
        raise ValueError(f"especificación no lista: {current.get('reason')}")
    if decision == first_spec_core.GATE_READY:
        ready = first_spec_core.authorize_ready_spec(
            current,
            chain_stores=_feature_evidence_chain_stores(root or store_root()),
        )
        if ready["status"] != first_spec_core.GATE_READY:
            raise ValueError(f"no se puede autorizar: {ready.get('reason')}")
        current = ready["spec"]
    path = first_spec_core.persist_specification(
        current, protocol_store(root or store_root()), decision=decision,
        authorization=ready.get("authorization") if decision == first_spec_core.GATE_READY else None,
        chain_stores=(
            _feature_evidence_chain_stores(root or store_root())
            if decision == first_spec_core.GATE_READY else None
        ),
    )
    verification = first_spec_core.verify_frozen_spec(current)
    return {
        **current, "report_id": path.stem,
        "verification": verification,
        "execution_gate": decision,
    }


def spe1_execution_readiness_view(
    dataset: str | None = None, *, root: Path | None = None
) -> dict[str, Any]:
    """Read-only execution plan; never invokes fit or predict."""

    root = root or store_root()
    frozen = first_spec_core.list_frozen_specifications(protocol_store(root))
    if not dataset or not frozen:
        return {
            "status": first_spec_core.GATE_BLOCKED,
            "reason": "sin dataset o sin SPE1 persistido",
            "frozen": frozen,
        }
    frame = load_dataset(dataset, root=data_dir())
    view = first_experiment_spec_view(dataset, root=root)
    spec = view["current"]
    if not spec.get("frozen_hash"):
        return {"status": first_spec_core.GATE_BLOCKED, "reason": "SPE1 no verificable"}
    try:
        plan = spe1_execution_core.validate_execution_readiness(
            spec, frame=frame,
            fc1_store=candidate_validation_core.FeatureCandidateValidationStore(
                (root or store_root()) / "feature_candidate_validation"
            ),
            fs1_store=selection_core.FeatureSelectionStore(
                (root or store_root()) / "feature_selection"
            ),
            fb1_store=binding_core.FeatureSelectionEvidenceStore(
                (root or store_root()) / "feature_selection_evidence"
            ),
            pv1_store=partition_verification_core.PartitionVerificationStore(
                (root or store_root()) / "partition_verification"
            ),
            pf1_store=preflight_core.FeatureCandidatePreflightStore(
                (root or store_root()) / "feature_candidate_preflight"
            ),
            fd1_store=feature_diagnostics_core.FeatureDiagnosticsStore(
                (root or store_root()) / "feature_diagnostics"
            ),
            av2_store=availability_core.FeatureAvailabilityStore(
                (root or store_root()) / "feature_availability_verification"
            ),
        )
    except Exception as exc:  # noqa: BLE001 - fail closed in the UI
        plan = {"status": first_spec_core.GATE_INVALID, "reason": str(exc)}
    return {"status": plan["status"], "plan": plan, "frozen": frozen}


# ---------------------------------------------------------------------------
# ML candidate preflight services (read-only)
# ---------------------------------------------------------------------------


def feature_candidate_preflight_store(root: Path | None = None) -> Any:
    return preflight_core.FeatureCandidatePreflightStore(
        (root or store_root()) / "feature_candidate_preflight"
    )


def feature_candidate_preflight_view(
    validation_id: str | None = None,
    dataset: str | None = None,
    *,
    root: Path | None = None,
    decision_instant: str = "CLOSE",
) -> dict[str, Any]:
    """Run the data-preparation preflight without fitting or predicting."""

    root = root or store_root()
    current: dict[str, Any] = preflight_core._status(
        preflight_core.NOT_VERIFIABLE, "se requieren candidato y dataset"
    )
    if validation_id and dataset:
        try:
            frame = load_dataset(dataset, root=data_dir())
            fc1_store = candidate_validation_core.FeatureCandidateValidationStore(
                (root or store_root()) / "feature_candidate_validation"
            )
            fc1_content = fc1_store.load(validation_id)["content"]
            profile = fc1_content.get("profile_id") or "baseline_r1"
            built = feature_core.build_profile_frame(frame.head(2), profile)
            config = ml_training_core.TrainingConfig(
                dataset=dataset, target=ml_training_core.TargetSpec("direction", 5, 0.5),
                feature_cols=tuple(fc1_content.get("features") or ()),
                feature_profile=profile,
            )
            current = preflight_core.run_preflight(
                validation_id, frame, config,
                fc1_store=fc1_store,
                fs1_store=selection_core.FeatureSelectionStore(
                    (root or store_root()) / "feature_selection"
                ),
                fb1_store=binding_core.FeatureSelectionEvidenceStore(
                    (root or store_root()) / "feature_selection_evidence"
                ),
                pv1_store=partition_verification_core.PartitionVerificationStore(
                    (root or store_root()) / "partition_verification"
                ),
                manifest=built.manifest, decision_instant=decision_instant,
            )
        except Exception as exc:  # noqa: BLE001 - surface limitation in the UI
            current = {
                **current,
                "status": preflight_core.INVALID,
                "reason": str(exc),
            }
    stored = [
        feature_candidate_preflight_store(root).load(item)["content"]
        for item in feature_candidate_preflight_store(root).list_records()
    ]
    return {
        "current": current,
        "stored": stored,
        "identity": preflight_core.preflight_identity(),
        "limitations": (
            "El preflight no ejecuta fit, predict, calibración ni captura R3.",
            "La vista no entrena ni persiste resultados.",
        ),
    }


# ---------------------------------------------------------------------------
# ML feature candidate training integration services (read-only by default)
# ---------------------------------------------------------------------------


def resolve_feature_candidate(
    validation_id: str,
    *,
    dataset: str,
    root: Path | None = None,
) -> dict[str, Any]:
    """Resolve an FC1 candidate against all linked evidence; never trains."""

    root = root or store_root()
    frame = load_dataset(dataset, root=data_dir())
    clean = ml_training_core.validate_ohlcv(frame)
    profile = (candidate_validation_core.FeatureCandidateValidationStore(
        (root or store_root()) / "feature_candidate_validation"
    ).load(validation_id)["content"].get("profile_id") or "baseline_r1")
    built = feature_core.build_profile_frame(clean.head(2), profile)
    provenance = candidate_training_core.resolve_validated_candidate(
        validation_id,
        fc1_store=candidate_validation_core.FeatureCandidateValidationStore(
            (root or store_root()) / "feature_candidate_validation"
        ),
        fs1_store=selection_core.FeatureSelectionStore(
            (root or store_root()) / "feature_selection"
        ),
        fb1_store=binding_core.FeatureSelectionEvidenceStore(
            (root or store_root()) / "feature_selection_evidence"
        ),
        pv1_store=partition_verification_core.PartitionVerificationStore(
            (root or store_root()) / "partition_verification"
        ),
        manifest=built.manifest,
        dataset_hash=ml_training_core.dataset_sha256(clean),
    )
    return provenance.to_dict()


def feature_candidate_training_view(root: Path | None = None) -> dict[str, Any]:
    """Read-only catalog of FC1 candidates and trainings referencing them."""

    root = root or store_root()
    fc1_store = candidate_validation_core.FeatureCandidateValidationStore(
        (root or store_root()) / "feature_candidate_validation"
    )
    candidates = [
        fc1_store.load(record_id)["content"] for record_id in fc1_store.list_records()
    ]
    trainings = []
    for record in ml_training_store(root).list_trainings():
        content = record["content"]
        candidate = content.get("feature_candidate")
        if candidate:
            trainings.append({
                "training_id": content.get("training_id"),
                "validation_id": candidate.get("feature_candidate_id"),
                "features": candidate.get("features"),
            })
    return {
        "candidates": [
            {
                "validation_id": item.get("validation_id"),
                "status": item.get("status"),
                "features": item.get("features"),
                "feature_set_hash": item.get("checks", {}).get("structural", {}).get(
                    "n_features"
                ),
                "dataset_hash": item.get("dataset_hash"),
                "binding_id": item.get("binding_id"),
                "partition_verification_id": item.get("partition_verification_id"),
            }
            for item in candidates
        ],
        "trainings": trainings,
        "identity": candidate_training_core.candidate_identity(),
        "limitations": (
            "La resolución es fail-closed: solo FC1 en estado VALIDATED se habilita.",
            "No se ejecutan entrenamientos desde esta vista.",
        ),
    }


# ---------------------------------------------------------------------------
# ML feature selection research services (read-only)
# ---------------------------------------------------------------------------


def feature_selection_store(root: Path | None = None) -> Any:
    return selection_core.FeatureSelectionStore(
        (root or store_root()) / "feature_selection"
    )


def feature_selection_view(
    dataset: str | None = None,
    *,
    profile: str = "baseline_r1",
    train_fraction: float = 0.6,
    root: Path | None = None,
) -> dict[str, Any]:
    """Propose feature subsets from train-only diagnostics; never writes."""

    root = root or store_root()
    current: dict[str, Any] = selection_core._status(
        selection_core.NOT_VERIFIABLE_STATUS, "sin dataset seleccionado"
    )
    if dataset:
        try:
            frame = load_dataset(dataset, root=data_dir())
            end = max(0, min(len(frame) - 1, int(len(frame) * float(train_fraction)) - 1))
            train = frame.iloc[: end + 1].reset_index(drop=True)
            built = feature_core.build_profile_frame(train, profile)
            train_hash = feature_core.content_sha256(train.to_dict("records"))
            diagnostics = feature_diagnostics_core.build_diagnostics(
                built, dataset_hash=train_hash, profile_id=profile,
            )
            evidence = selection_core.SelectionEvidence(
                partition="train", train_end_position=end,
                train_end_timestamp=str(frame["timestamp"].iloc[end]),
                n_observations=len(train), source="dashboard_read_only",
            )
            current = selection_core.build_selection(
                built, diagnostics, evidence=evidence, dataset_hash=train_hash,
            )
        except Exception as exc:  # noqa: BLE001 - surface limitation in the UI
            current = selection_core._status(
                selection_core.NOT_VERIFIABLE_STATUS, str(exc)
            )
    stored = [
        feature_selection_store(root).load(item)["content"]
        for item in feature_selection_store(root).list_records()
    ]
    return {
        "current": current,
        "stored": stored,
        "identity": selection_core.feature_selection_identity(),
        "limitations": (
            "Las propuestas son hipótesis de investigación, no conclusiones predictivas.",
            "La vista no entrena, no predice y no persiste resultados.",
        ),
    }


# ---------------------------------------------------------------------------
# ML partition evidence verification services (read-only)
# ---------------------------------------------------------------------------


def partition_verification_store(root: Path | None = None) -> Any:
    return partition_verification_core.PartitionVerificationStore(
        (root or store_root()) / "partition_verification"
    )


def partition_verification_view(
    dataset: str | None = None,
    *,
    train_fraction: float = 0.5,
    validation_fraction: float = 0.2,
    horizon: int = 5,
    gap: int = 5,
    embargo: int = 5,
    root: Path | None = None,
) -> dict[str, Any]:
    """Reconstruct and verify a partition from the original dataset."""

    root = root or store_root()
    current: dict[str, Any] = partition_verification_core._status(
        partition_verification_core.NOT_VERIFIABLE, "sin dataset seleccionado"
    )
    if dataset:
        try:
            import numpy as np

            frame = load_dataset(dataset, root=data_dir())
            clean = ml_training_core.validate_ohlcv(frame)
            config = partition_verification_core.PartitionConfiguration(
                n_rows=len(clean), train_fraction=float(train_fraction),
                validation_fraction=float(validation_fraction), horizon=int(horizon),
                gap=int(gap), embargo=int(embargo),
            )
            source = partition_verification_core.SourcePositions(
                tuple(int(value) for value in np.arange(len(clean))),
                tuple(int(value) for value in np.arange(len(clean))),
            )
            evidence = partition_verification_core.build_partition_evidence(
                df=clean, config=config, source=source
            )
            current = partition_verification_core.verify_partition_evidence(
                evidence, df=clean, config=config, source=source
            )
            current["evidence_id"] = evidence.evidence_id
            current["evidence_sha256"] = evidence.evidence_sha256
        except Exception as exc:  # noqa: BLE001 - surface limitation in the UI
            current = {
                **current,
                "status": partition_verification_core.NOT_VERIFIABLE,
                "reason": str(exc),
            }
    stored = [
        partition_verification_store(root).load(item)["content"]
        for item in partition_verification_store(root).list_records()
    ]
    return {
        "current": current,
        "stored": stored,
        "identity": partition_verification_core.partition_verification_identity(),
        "limitations": (
            "El componente hash identifica código; la reconstrucción comprueba consistencia.",
            "No es una certificación criptográfica frente a un llamador malicioso.",
            "La vista no entrena, no predice y no persiste resultados.",
        ),
    }


# ---------------------------------------------------------------------------
# ML feature selection evidence binding services (read-only)
# ---------------------------------------------------------------------------


def feature_selection_evidence_store(root: Path | None = None) -> Any:
    return binding_core.FeatureSelectionEvidenceStore(
        (root or store_root()) / "feature_selection_evidence"
    )


def feature_selection_evidence_view(
    dataset: str | None = None,
    *,
    profile: str = "baseline_r1",
    root: Path | None = None,
) -> dict[str, Any]:
    """Bind a fresh selection to real partition evidence; never writes."""

    root = root or store_root()
    current: dict[str, Any] = binding_core.build_binding(
        selection={}, dataset=None, evidence=None, diagnostics=None,
        manifest=None, built=None,
    )
    if dataset:
        try:
            import numpy as np

            frame = load_dataset(dataset, root=data_dir())
            clean = ml_training_core.validate_ohlcv(frame)
            config = ml_training_core.TrainingConfig(
                dataset=dataset, feature_cols=("close",),
                train_fraction=0.5, validation_fraction=0.2,
            )
            partition = ml_training_core.temporal_partition(
                np.arange(len(clean)), np.arange(len(clean)), len(clean), config
            )
            evidence = binding_core.partition_evidence_from_component(
                partition, timestamps=clean["timestamp"].tolist(),
                dataset_hash=ml_training_core.dataset_sha256(clean),
            )
            train = clean.iloc[list(evidence.train_positions)].reset_index(drop=True)
            built = feature_core.build_profile_frame(train, profile)
            dataset_identity = binding_core.build_dataset_identity(
                clean, source_id=dataset, manifest=built.manifest
            )
            diagnostics = feature_diagnostics_core.build_diagnostics(
                built, dataset_hash=dataset_identity.dataset_hash, profile_id=profile
            )
            selection = selection_core.build_selection(
                built, diagnostics,
                evidence=selection_core.SelectionEvidence(
                    partition="train",
                    train_end_position=evidence.train_end_position,
                    train_end_timestamp=evidence.train_end_timestamp,
                    n_observations=evidence.n_observations,
                    source="dashboard_read_only",
                ),
                dataset_hash=dataset_identity.dataset_hash,
            )
            reconstruction_config = partition_verification_core.PartitionConfiguration(
                n_rows=len(clean), train_fraction=0.5, validation_fraction=0.2,
                horizon=5, gap=5, embargo=5,
            )
            reconstruction_source = partition_verification_core.SourcePositions(
                tuple(int(value) for value in np.arange(len(clean))),
                tuple(int(value) for value in np.arange(len(clean))),
            )
            reconstruction_evidence = partition_verification_core.build_partition_evidence(
                df=clean, config=reconstruction_config, source=reconstruction_source
            )
            reconstruction = partition_verification_core.verify_partition_evidence(
                reconstruction_evidence, df=clean, config=reconstruction_config,
                source=reconstruction_source,
            )
            current = binding_core.build_binding(
                selection=selection, dataset=dataset_identity, evidence=evidence,
                diagnostics=diagnostics, manifest=built.manifest, built=built,
                declared_partition="train", partition_verification=reconstruction,
                require_partition_reconstruction=True,
            )
        except Exception as exc:  # noqa: BLE001 - surface limitation in the UI
            current = {
                **current,
                "status": binding_core.NOT_VERIFIABLE,
                "reasons": [str(exc)],
            }
    stored = [
        feature_selection_evidence_store(root).load(item)["content"]
        for item in feature_selection_evidence_store(root).list_records()
    ]
    legacy = [
        {"selection_id": item, "status": binding_core.NOT_VERIFIABLE,
         "reason": "selección histórica sin evidencia de partición verificable"}
        for item in selection_core.FeatureSelectionStore(
            (root or store_root()) / "feature_selection"
        ).list_records()
    ]
    return {
        "current": current,
        "stored": stored,
        "legacy_selections": legacy,
        "identity": binding_core.feature_selection_evidence_identity(),
        "limitations": (
            "No se fabrica evidencia retroactiva para selecciones históricas.",
            "La vista no entrena, no predice y no persiste bindings.",
        ),
    }


# ---------------------------------------------------------------------------
# ML training services
# ---------------------------------------------------------------------------


def ml_training_store(root: Path | None = None) -> Any:
    return ml_training_core.TrainingStore((root or store_root()) / "ml_training")


def run_ml_training(
    dataset: str,
    *,
    target_kind: str,
    horizon: int,
    model_kind: str,
    feature_cols: tuple[str, ...],
    train_fraction: float,
    validation_fraction: float,
    gap: int,
    embargo: int,
    walk_forward: bool,
    confirm: bool,
    root: Path | None = None,
    vol_mult: float = 0.5,
    experiment_id: str | None = None,
    capture_r3: bool = False,
    decision_instant: str = "close",
    capture_provenance: bool = False,
    enforce_temporal: bool = False,
    capture_temporal: bool = False,
    feature_profile: str | None = None,
) -> dict[str, Any]:
    """Train only after explicit confirmation; historical research only."""

    if confirm is not True:
        raise ValueError("Se requiere confirmación explícita para iniciar el entrenamiento.")
    root = root or store_root()
    frame = load_dataset(dataset, root=data_dir())
    config = ml_training_core.TrainingConfig(
        dataset=dataset,
        target=ml_training_core.TargetSpec(target_kind, int(horizon), float(vol_mult)),
        model=model_kind,
        feature_cols=tuple(feature_cols),
        train_fraction=float(train_fraction),
        validation_fraction=float(validation_fraction),
        gap=int(gap),
        embargo=int(embargo),
        walk_forward=bool(walk_forward),
        feature_profile=feature_profile,
    )
    r3_capture: dict[str, Any] | None = None
    if capture_r3:
        report, artifact, ledger, r3_capture = ml_training_core.train_with_r3_evidence(
            frame, config,
            r3_store=PredictionCaptureStoreR3((root or store_root()) / "prediction_capture_r3"),
            decision_instant=decision_instant,
            provenance_store=model_provenance_store(root) if capture_provenance else None,
            enforce_temporal=enforce_temporal,
            temporal_store=temporal_contract_store(root) if capture_temporal else None,
        )
    else:
        report, artifact, ledger = ml_training_core.train_with_prediction_evidence(frame, config)
    store = ml_training_store(root)
    store.save(report, artifact)
    ledger["experiment_id"] = experiment_id
    try:
        prediction_ledger_store(root).save(ledger)
    except PredictionLedgerError:
        pass
    result: dict[str, Any] = {
        **report.to_dict(),
        "report_id": report.training_id,
        "prediction_ledger_id": ledger["training_id"],
    }
    if r3_capture is not None:
        stored_calibrator_hash = (store.load(report.training_id)["content"]
                                  .get("calibrator_sha256"))
        result["r3_capture_id"] = r3_capture.get("capture_id")
        result["calibrator_artifact_sha256"] = r3_capture.get("calibrator_artifact_sha256")
        result["calibrator_hash_verified"] = bool(
            stored_calibrator_hash
            and stored_calibrator_hash == r3_capture.get("calibrator_artifact_sha256")
        )
        result["temporal_enforcement"] = bool(r3_capture.get("temporal_enforcement"))
        result["temporal_status_counts"] = r3_capture.get("temporal_status_counts", {})
    return result


def list_ml_trainings(root: Path | None = None) -> list[dict[str, Any]]:
    store = ml_training_store(root)
    return [store.load(training_id) for training_id in store.list_trainings()]


def ml_training_identity_view() -> dict[str, Any]:
    return ml_training_core.training_identity()


# ---------------------------------------------------------------------------
# Cost stress services
# ---------------------------------------------------------------------------


def cost_stress_store(root: Path | None = None) -> Any:
    return cost_stress_core.CostStressStore((root or store_root()) / "cost_stress")


def analyze_cost_stress(root: Path | None = None) -> dict[str, Any]:
    root = root or store_root()
    report = cost_stress_core.analyze_cost_stress(
        list_trade_ledgers(), list_research_summaries(root)
    )
    store = cost_stress_store(root)
    report_id = store.report_id(report)
    try:
        store.save_report(report)
    except cost_stress_core.DuplicateCostStressError:
        pass
    return {**report.to_dict(), "report_id": report_id}


def list_cost_stress_reports(root: Path | None = None) -> list[dict[str, Any]]:
    store = cost_stress_store(root)
    return [store.load_report(report_id) for report_id in store.list_reports()]


def cost_stress_identity_view() -> dict[str, Any]:
    return cost_stress_core.cost_stress_identity()


# ---------------------------------------------------------------------------
# Strategy performance services
# ---------------------------------------------------------------------------


def performance_store(root: Path | None = None) -> Any:
    return performance_core.PerformanceStore((root or store_root()) / "performance")


def analyze_strategy_performance(root: Path | None = None) -> dict[str, Any]:
    root = root or store_root()
    report = performance_core.analyze_performance(
        list_trade_ledgers(), list_research_summaries(root)
    )
    store = performance_store(root)
    report_id = store.report_id(report)
    try:
        store.save_report(report)
    except performance_core.DuplicatePerformanceError:
        pass
    return {**report.to_dict(), "report_id": report_id}


def list_performance_reports(root: Path | None = None) -> list[dict[str, Any]]:
    store = performance_store(root)
    return [store.load_report(report_id) for report_id in store.list_reports()]


def performance_identity_view() -> dict[str, Any]:
    return performance_core.performance_identity()


# ---------------------------------------------------------------------------
# Trade analytics services
# ---------------------------------------------------------------------------


def telemetry_store() -> Any:
    return TradeLedgerStore()


def list_trade_ledgers() -> list[dict[str, Any]]:
    store = telemetry_store()
    return [store.load(experiment_id) for experiment_id in store.list_experiments()]


def analyze_trade_analytics(experiment_id: str | None = None) -> dict[str, Any] | None:
    ledgers = list_trade_ledgers()
    target = next(
        (item for item in ledgers if item["content"].get("experiment_id") == experiment_id),
        ledgers[0] if ledgers else None,
    )
    if target is None:
        return None
    return trade_analytics_core.analyze_trade_ledger(target).to_dict()


def trade_analytics_identity_view() -> dict[str, Any]:
    return trade_analytics_core.trade_analytics_identity()


# ---------------------------------------------------------------------------
# Research intelligence services
# ---------------------------------------------------------------------------


def intelligence_store(root: Path | None = None) -> intelligence_core.IntelligenceStore:
    if root is not None:
        return intelligence_core.IntelligenceStore(root / "intelligence")
    return intelligence_core.IntelligenceStore()


def _source_payloads(
    hypothesis: intelligence_core.Hypothesis,
    records: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    chosen = next(
        (
            record
            for record in records
            if str((record.get("content") or {}).get("experiment_id")) in hypothesis.source_ids
        ),
        records[0] if records else {},
    )
    content = chosen.get("content") or {}
    return dict(content.get("strategy") or {}), dict(content.get("regime_config") or {})


def build_diagnosis(root: Path | None = None) -> Any:
    root = root or store_root()
    summaries = list_research_summaries(root)
    records = list_experiment_records(root)
    experiment_ids = [
        str((record.get("content") or {}).get("experiment_id")) for record in records
    ]
    comparisons = intelligence_core.compare_configurations(
        ExperimentStore(root), experiment_ids
    )
    return intelligence_core.diagnose(summaries, records, tuple(comparisons))


def analyze_intelligence(root: Path | None = None) -> dict[str, Any]:
    return build_diagnosis(root).to_dict()


def generate_intelligence_hypotheses(root: Path | None = None) -> list[dict[str, Any]]:
    """Generate and persist hypotheses. Never executes any investigation."""

    root = root or store_root()
    diagnosis = build_diagnosis(root)
    hypotheses = intelligence_core.generate_hypotheses(diagnosis)
    store = intelligence_store(root)
    records = list_experiment_records(root)
    generated: list[dict[str, Any]] = []
    for hypothesis in hypotheses:
        strategy_payload, regime_payload = _source_payloads(hypothesis, records)
        proposal = intelligence_core.plan_experiment(
            hypothesis,
            base_strategy_payload=strategy_payload,
            regime_payload=regime_payload,
            timeframe=str((records[0].get("content") or {}).get("timeframe") or "1h")
            if records
            else "1h",
            n_rows=None,
            store_root=root,
        )
        try:
            store.save_hypothesis(hypothesis, proposal=proposal.to_dict())
        except intelligence_core.DuplicateHypothesisError:
            pass
        generated.append(hypothesis.to_dict())
    return generated


def list_intelligence_hypotheses(root: Path | None = None) -> list[dict[str, Any]]:
    root = root or store_root()
    store = intelligence_store(root)
    items: list[dict[str, Any]] = []
    for identifier in store.list_hypotheses():
        payload = store.load_hypothesis(identifier)
        content = payload["content"]
        hypothesis = dict(content["hypothesis"])
        hypothesis["current_status"] = store.current_status(identifier)
        hypothesis["decision_count"] = len(store.load_decisions(identifier))
        hypothesis["created_at"] = payload.get("created_at")
        hypothesis["has_proposal"] = content.get("proposal") is not None
        items.append(hypothesis)
    priority_order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    return sorted(items, key=lambda h: (priority_order.get(h.get("priority", ""), 3), h.get("hypothesis_id", "")))


# ---------------------------------------------------------------------------
# Market data quality services
# ---------------------------------------------------------------------------


def quality_store(root: Path | None = None) -> Any:
    return quality_core.QualityStore((root or store_root()) / "quality")


def analyze_quality_dataset(
    dataset: str,
    root: Path | None = None,
    config: Any | None = None,
) -> dict[str, Any]:
    """Analyze a dataset with real APIs, persist the report and return it."""

    root = root or store_root()
    data_root = data_dir()
    frame = load_dataset(dataset, root=data_root)
    comparison = None
    other = "BTC_USDT_1m.parquet" if dataset == "BTC_USDT_5m.parquet" else "BTC_USDT_5m.parquet"
    counterpart = data_root / other
    if dataset in {"BTC_USDT_1m.parquet", "BTC_USDT_5m.parquet"} and counterpart.exists():
        other_frame = load_dataset(other, root=data_root)
        comparison = (other_frame, "1m", frame, "5m") if dataset == "BTC_USDT_5m.parquet" \
            else (frame, "1m", other_frame, "5m")
    report = quality_core.analyze_dataset(
        frame, dataset=dataset, config=config, comparison=comparison
    )
    store = quality_store(root)
    report_id = store.report_id(report)
    try:
        store.save_report(report)
    except quality_core.DuplicateQualityError:
        pass
    return {**report.to_dict(), "report_id": report_id}


def quality_for_frame(frame: pd.DataFrame, root: Path | None = None) -> dict[str, Any] | None:
    store = quality_store(root)
    payload = store.find_by_dataset(quality_core.dataset_sha256(frame))
    if payload is None:
        return None
    return {**payload, "report_id": payload.get("report_id") or next(
        (rid for rid in store.list_reports()
         if store.load_report(rid).get("content", {}).get("dataset_sha256")
         == payload["content"]["dataset_sha256"]),
        None,
    )}


def list_quality_reports(root: Path | None = None) -> list[dict[str, Any]]:
    store = quality_store(root)
    return [store.load_report(report_id) for report_id in store.list_reports()]


# ---------------------------------------------------------------------------
# Strategy intelligence services
# ---------------------------------------------------------------------------


def strategy_intelligence_store(root: Path | None = None) -> Any:
    return strategy_intelligence_core.StrategyIntelligenceStore(
        (root or store_root()) / "strategy_intelligence"
    )


def analyze_strategy_intelligence(
    dataset: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Profile and analyze persisted strategies; never runs research."""

    root = root or store_root()
    records = list_experiment_records(root)
    summaries = list_research_summaries(root)
    frame = load_dataset(dataset, root=data_dir()) if dataset else None
    report = strategy_intelligence_core.build_report(
        records, summaries, frame=frame, store=ExperimentStore(root)
    )
    store = strategy_intelligence_store(root)
    report_id = store.report_id(report)
    try:
        store.save_report(report)
    except strategy_intelligence_core.DuplicateStrategyReportError:
        pass
    return {**report.to_dict(), "report_id": report_id}


def list_strategy_reports(root: Path | None = None) -> list[dict[str, Any]]:
    store = strategy_intelligence_store(root)
    return [store.load_report(report_id) for report_id in store.list_reports()]


def strategy_identity_view() -> dict[str, Any]:
    return strategy_intelligence_core.strategy_identity()


def analyzer_identity_view() -> dict[str, Any]:
    return intelligence_core.analyzer_identity()


def intelligence_history(root: Path | None = None) -> list[dict[str, Any]]:
    root = root or store_root()
    return intelligence_store(root).list_decisions()


def _load_hypothesis(identifier: str, root: Path | None) -> Any:
    root = root or store_root()
    payload = intelligence_store(root).load_hypothesis(identifier)
    return intelligence_core.hypothesis_from_dict(payload["content"]["hypothesis"])


def approve_hypothesis(
    identifier: str,
    rationale: str,
    root: Path | None = None,
) -> dict[str, Any]:
    """Record an explicit approval decision; does not execute research."""

    root = root or store_root()
    return intelligence_store(root).save_decision(
        identifier, status="APPROVED", rationale=rationale
    )


def build_hypothesis_proposal(
    identifier: str,
    *,
    n_rows: int | None,
    timeframe: str,
    root: Path | None = None,
    frame: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Build and record a typed experimental proposal; never executes research."""

    root = root or store_root()
    hypothesis = _load_hypothesis(identifier, root)
    strategy_payload, regime_payload = _source_payloads(hypothesis, list_experiment_records(root))
    dataset_hash = quality_core.dataset_sha256(frame) if frame is not None else None
    report = quality_for_frame(frame, root) if frame is not None else None
    proposal = intelligence_core.plan_experiment(
        hypothesis,
        base_strategy_payload=strategy_payload,
        regime_payload=regime_payload,
        timeframe=timeframe,
        n_rows=n_rows,
        store_root=root,
        quality_report=report,
        dataset_sha256=dataset_hash,
    )
    intelligence_store(root).save_decision(
        identifier,
        status="PROPOSED",
        rationale="Configuración experimental generada; requiere confirmación explícita para ejecutarse.",
        conclusion={"proposal": proposal.to_dict()},
    )
    return proposal.to_dict()


def execute_planned_research(
    identifier: str,
    *,
    frame: pd.DataFrame,
    n_rows: int | None,
    timeframe: str,
    confirm: bool,
    root: Path | None = None,
) -> dict[str, Any]:
    """Execute only after an explicit confirmation flag from the caller."""

    if confirm is not True:
        raise ValueError("Se requiere confirmación explícita para iniciar la investigación.")
    root = root or store_root()
    hypothesis = _load_hypothesis(identifier, root)
    strategy_payload, regime_payload = _source_payloads(hypothesis, list_experiment_records(root))
    dataset_hash = quality_core.dataset_sha256(frame)
    report = quality_for_frame(frame, root)
    proposal = intelligence_core.plan_experiment(
        hypothesis,
        base_strategy_payload=strategy_payload,
        regime_payload=regime_payload,
        timeframe=timeframe,
        n_rows=n_rows,
        store_root=root,
        quality_report=report,
        dataset_sha256=dataset_hash,
    )
    if not proposal.executable or proposal.config is None:
        raise ValueError("La propuesta no es ejecutable: " + "; ".join(proposal.validation_errors))
    summary = execute_research(frame, proposal.config)
    intelligence_store(root).save_decision(
        identifier,
        status="RUNNING",
        rationale="Investigación iniciada tras confirmación explícita del usuario.",
        conclusion={"research_id": summary.get("research_id"), "status": summary.get("status")},
    )
    return summary
