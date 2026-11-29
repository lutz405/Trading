"""Controlled execution of frozen ML experimental designs.

The engine verifies a FrozenDesign, delegates training to ml_training, persists
the Prediction Ledger, runs prediction analysis and writes a reproducible
ExecutionReport.  It never trains by itself: every call requires an explicit
confirmation flag.  The initial campaign is fixed to three declared designs;
no automatic expansion to the remaining grid exists.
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

import pandas as pd

from tradingai.backtesting.telemetry import canonical_bytes, content_sha256
from tradingai.ml.prediction_analysis import analyze_predictions
from tradingai.ml.prediction_ledger import PredictionLedgerStore
from tradingai.research.ml_experimental_protocol import (
    HISTORICAL_EXPERIMENT_TEST,
    ExperimentalDesign,
    FrozenDesign,
    candidate_designs,
    protocol_identity,
    validate_frozen_design,
)
from tradingai.research.ml_training import (
    TrainingStore,
    dataset_sha256,
    train_with_prediction_evidence,
)

EXECUTION_VERSION = "1.0.0"
SCHEMA_VERSION = 1
REPORT_PREFIX = "EX-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
INFERRED = "INFERRED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
BLOCKED = "BLOCKED"
COMPLETED = "COMPLETED"
FAILED = "FAILED"

LIMITATIONS = (
    "El motor no selecciona modelos ni hiperparámetros usando el test.",
    "No ejecuta automáticamente los diseños de la rejilla completa.",
    "La calibración por observación no está disponible en el ledger actual; se reporta como no disponible.",
    "Los folds pueden solaparse; no se tratan como observaciones independientes.",
    "Las métricas de clasificación no representan rentabilidad financiera.",
)

CAMPAIGN_DESIGN_KEYS = (
    ("5", "0.5", "logistic", "full"),
    ("5", "0.5", "random_forest", "full"),
    ("5", "0.5", "logistic", "without_ema_20"),
)


class ExecutionError(Exception):
    """Base error for experiment execution."""


class DuplicateExecutionError(ExecutionError):
    """Raised when an execution report already exists."""


class CorruptExecutionError(ExecutionError):
    """Raised when a stored execution report fails validation."""


@dataclass(frozen=True)
class ExecutionReport:
    execution_id: str
    protocol_id: str
    status: str
    design: dict[str, Any]
    frozen_design: dict[str, Any]
    dataset_sha256: str
    training_id: str | None
    prediction_ledger_id: str | None
    metrics: dict[str, Any]
    evidence: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]
    error: str | None = None
    limitations: tuple[str, ...] = LIMITATIONS
    analyzer_identity: dict[str, Any] = field(default_factory=lambda: execution_identity())

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def execution_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "execution_version": EXECUTION_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "campaign_size": len(CAMPAIGN_DESIGN_KEYS),
        "protocol_identity": protocol_identity()["identity_hash"],
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity


def initial_campaign(dataset: str = "") -> tuple[dict[str, Any], ...]:
    """Return exactly the three declared campaign designs, never the full grid."""

    designs = candidate_designs(dataset)
    selected: list[dict[str, Any]] = []
    for horizon, vol_mult, model, feature_set in CAMPAIGN_DESIGN_KEYS:
        for item in designs:
            if (
                item["horizon"] == int(horizon)
                and abs(float(item["vol_mult"]) - float(vol_mult)) < 1e-12
                and item["model"] == model
                and item["feature_set"] == feature_set
            ):
                selected.append(item)
                break
    if len(selected) != len(CAMPAIGN_DESIGN_KEYS):
        raise ExecutionError("la campaña inicial no coincide con la rejilla declarada")
    return tuple(selected)


def verify_frozen(
    frozen: FrozenDesign,
    design: ExperimentalDesign,
    *,
    frame: pd.DataFrame,
) -> dict[str, Any]:
    """Fail closed before any training is attempted."""

    validation = validate_frozen_design(frozen, design)
    checks: dict[str, Any] = dict(validation["checks"])
    computed_hash = dataset_sha256(frame)
    historical = design.protocol_id in HISTORICAL_EXPERIMENT_TEST
    checks["dataset_hash_matches"] = computed_hash == frozen.dataset_sha256
    checks["historical_test_excluded"] = bool(checks.get("historical_test_excluded")) and not historical
    return {
        "status": OBSERVED if all(checks.values()) else INSUFFICIENT_EVIDENCE,
        "checks": checks,
        "design_hash": frozen.design_hash,
        "dataset_sha256": computed_hash,
    }


def _empty_metrics() -> dict[str, Any]:
    return {
        "prediction_analysis": {"status": INSUFFICIENT_EVIDENCE, "n": 0},
        "calibrated_probabilities": {
            "status": "NOT_AVAILABLE",
            "reason": "el ledger no conserva probabilidades calibradas por observación",
        },
    }


def execute_design(
    *,
    design: ExperimentalDesign,
    frozen: FrozenDesign,
    frame: pd.DataFrame,
    confirm: bool,
    training_store: TrainingStore,
    ledger_store: PredictionLedgerStore,
    experiment_id: str | None = None,
) -> ExecutionReport:
    """Execute exactly one frozen design; no side effects without confirmation."""

    if confirm is not True:
        raise ExecutionError("Se requiere confirmación explícita para ejecutar el experimento.")
    verification = verify_frozen(frozen, design, frame=frame)
    warnings: list[str] = []
    base = {
        "execution_id": "",
        "protocol_id": design.protocol_id,
        "design": design.to_dict(),
        "frozen_design": frozen.to_dict(),
        "dataset_sha256": frozen.dataset_sha256,
    }

    def report(status: str, *, training_id: str | None = None,
               ledger_id: str | None = None, metrics: dict[str, Any] | None = None,
               error: str | None = None, extra_warnings: tuple[str, ...] = ()) -> ExecutionReport:
        payload: dict[str, Any] = {
            **base,
            "status": status,
            "training_id": training_id,
            "prediction_ledger_id": ledger_id,
            "metrics": metrics or _empty_metrics(),
            "evidence": (
                {"conclusion": "verificación del diseño congelado",
                 "status": verification["status"], "checks": verification["checks"]},
                {"conclusion": "resultado de ejecución", "status": OBSERVED if status == COMPLETED
                 else INSUFFICIENT_EVIDENCE, "status_value": status},
            ),
            "warnings": tuple(warnings) + extra_warnings,
            "error": error,
        }
        payload["execution_id"] = "EX-" + hashlib.sha256(canonical_bytes({
            k: payload[k] for k in ("protocol_id", "design", "dataset_sha256")
        })).hexdigest()[:16]
        return ExecutionReport(**payload)

    if verification["status"] != OBSERVED:
        warnings.append("El diseño congelado falló la verificación; no se ejecutó.")
        return report(BLOCKED)

    config = design.to_training_config()
    try:
        training_report, artifact, ledger = train_with_prediction_evidence(frame, config)
    except Exception as exc:  # noqa: BLE001 - record failures, never hide them
        warnings.append("La ejecución terminó con error; se registró como FAILED.")
        return report(FAILED, error=f"{type(exc).__name__}: {exc}")

    ledger["experiment_id"] = experiment_id
    ledger_id: str | None = None
    try:
        training_store.save(training_report, artifact)
        ledger_store.save(ledger)
        ledger_id = str(ledger.get("training_id"))
    except Exception as exc:  # noqa: BLE001 - partial executions are explicit
        warnings.append("La persistencia fue incompleta; se registró como FAILED.")
        return report(FAILED, training_id=training_report.training_id,
                      error=f"{type(exc).__name__}: {exc}")

    rows = [
        row for row in ledger.get("predictions") or []
        if row.get("partition") == "test"
    ]
    analysis = analyze_predictions(rows) if rows else {"status": INSUFFICIENT_EVIDENCE, "n": 0}
    metrics = {
        "prediction_analysis": analysis,
        "calibrated_probabilities": {
            "status": "NOT_AVAILABLE",
            "reason": "el ledger no conserva probabilidades calibradas por observación",
        },
        "training_metrics": training_report.metrics.get("test") or {},
    }
    if analysis.get("status") != OBSERVED:
        warnings.append("El análisis de predicciones tiene evidencia insuficiente.")
    return report(COMPLETED, training_id=training_report.training_id,
                  ledger_id=ledger_id, metrics=metrics)


def execution_root() -> Path:
    explicit = os.environ.get("TRADINGAI_EXECUTION_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "experiment_execution").resolve()


class ExecutionStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else execution_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("execution root must be a directory")

    def report_id(self, report: ExecutionReport) -> str:
        return REPORT_PREFIX + hashlib.sha256(canonical_bytes({
            "protocol_id": report.protocol_id,
            "status": report.status,
            "identity_hash": report.analyzer_identity["identity_hash"],
        })).hexdigest()[:16]

    def _path(self, report_id: str) -> Path:
        if not re.fullmatch(r"EX-[A-Za-z0-9]{1,64}", report_id):
            raise ValueError("invalid execution report id")
        path = (self.root / f"{report_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("execution path escapes the store root")
        return path

    def save_report(self, report: ExecutionReport) -> Path:
        content = _jsonable(report.to_dict())
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(self.report_id(report))
        if path.exists():
            raise DuplicateExecutionError(f"execution report already exists: {path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_execution_",
                suffix=".json", delete=False,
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
            raise ExecutionError(f"execution report not found: {report_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptExecutionError(f"unreadable execution report: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptExecutionError("unsupported execution schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "frozen_design" not in content:
            raise CorruptExecutionError("missing execution content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptExecutionError("content hash mismatch")
        return payload

    def list_reports(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{REPORT_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )
