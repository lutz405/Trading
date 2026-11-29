"""Reproducible ML experimental protocol built on Prediction Evidence R1.

The protocol freezes a complete design before the test partition is accessed.
It never reuses the historical test from EXPERIMENTO 24 for selection, never
runs all combinations automatically and never trains by itself: execution is
delegated to the existing ``ml_training`` API through an explicit service call.

Consumer-only module: it does not alter experiment results, so it stays out of
``CODE_MODULES`` and carries its own reproducible identity.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.backtesting.telemetry import canonical_bytes, content_sha256
from tradingai.ml.prediction_analysis import analyze_predictions
from tradingai.ml.prediction_ledger import PredictionLedgerStore
from tradingai.research.ml_training import (
    TargetSpec,
    TrainingConfig,
    temporal_partition,
)

PROTOCOL_VERSION = "1.0.0"
SCHEMA_VERSION = 1
REPORT_PREFIX = "EP-"
# Frozen SPE1 specs share this store.  Their READY transition must go through
# the authorized SPE1 gate, never through the generic report persistence path.
SPE1_KIND = "FIRST_CONTROLLED_ML_EXPERIMENT"
SPE1_ID_PREFIX = "SPE1-"
RECORD_SUFFIX = ".json"
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

OBSERVED = "OBSERVED"
DERIVED = "DERIVED"
INFERRED = "INFERRED"
PROPOSED = "PROPOSED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

HORIZONS = (3, 5, 10)
VOL_MULTIPLIERS = (0.25, 0.5, 1.0)
MODELS = ("baseline", "logistic", "random_forest")
FULL_FEATURES = (
    "close", "ret_1", "ema_20", "vol_rel", "atr_14", "bb_mid", "macd",
)
FEATURE_SETS = {
    "full": FULL_FEATURES,
    "without_close": tuple(name for name in FULL_FEATURES if name != "close"),
    "without_ema_20": tuple(name for name in FULL_FEATURES if name != "ema_20"),
}

HISTORICAL_EXPERIMENT_TEST = {
    "TR-297028914328fd6a", "TR-93e95f37458bee54", "TR-38128370cbeb8837",
}


class ProtocolError(Exception):
    """Base error for the experimental protocol."""


class DuplicateProtocolError(ProtocolError):
    """Raised when a protocol report already exists."""


class CorruptProtocolError(ProtocolError):
    """Raised when a stored protocol report fails validation."""


@dataclass(frozen=True)
class ExperimentalDesign:
    protocol_id: str
    dataset: str
    horizon: int
    vol_mult: float
    model: str
    feature_set: str
    feature_cols: tuple[str, ...]
    train_fraction: float = 0.5
    validation_fraction: float = 0.2
    gap: int | None = None
    embargo: int | None = None
    seed: int = 42
    train_window: int = 200
    test_window: int = 50
    step: int = 50

    def __post_init__(self) -> None:
        if not self.protocol_id or not ID_PATTERN.fullmatch(self.protocol_id):
            raise ValueError("invalid protocol id")
        if self.horizon < 1 or not np.isfinite(self.vol_mult) or self.vol_mult <= 0:
            raise ValueError("invalid target configuration")
        if self.model not in MODELS:
            raise ValueError(f"unsupported model: {self.model}")
        if self.feature_set not in FEATURE_SETS:
            raise ValueError(f"unsupported feature set: {self.feature_set}")
        if tuple(self.feature_cols) != FEATURE_SETS[self.feature_set]:
            raise ValueError("feature_cols does not match the declared feature_set")
        if not 0 < self.train_fraction < 1 or not 0 < self.validation_fraction < 1 \
                or self.train_fraction + self.validation_fraction >= 1:
            raise ValueError("invalid partition fractions")
        gap = self.horizon if self.gap is None else self.gap
        if gap < self.horizon:
            raise ValueError("gap must be >= horizon")

    @property
    def resolved_gap(self) -> int:
        return self.horizon if self.gap is None else self.gap

    @property
    def resolved_embargo(self) -> int:
        return self.horizon if self.embargo is None else self.embargo

    def to_training_config(self) -> TrainingConfig:
        return TrainingConfig(
            dataset=self.dataset,
            target=TargetSpec("direction", self.horizon, self.vol_mult),
            model=self.model,
            feature_cols=tuple(self.feature_cols),
            train_fraction=self.train_fraction,
            validation_fraction=self.validation_fraction,
            gap=self.resolved_gap,
            embargo=self.resolved_embargo,
            seed=self.seed,
            walk_forward=True,
            train_window=self.train_window,
            test_window=self.test_window,
            step=self.step,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = _jsonable(asdict(self))
        payload["gap"] = self.resolved_gap
        payload["embargo"] = self.resolved_embargo
        return payload


@dataclass(frozen=True)
class FrozenDesign:
    """A design whose hash is sealed before the test partition is touched."""

    design: dict[str, Any]
    design_hash: str
    temporal_plan: dict[str, Any]
    dataset_sha256: str
    code_identity_hash: str
    instrument_identity_hash: str

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


@dataclass(frozen=True)
class ProtocolReport:
    protocol_id: str
    frozen_design: dict[str, Any]
    decision: str
    training_id: str | None
    dataset_sha256: str
    temporal: dict[str, Any]
    evidence: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]
    limitations: tuple[str, ...]
    training_ids: tuple[str, ...] = ()
    prediction_ledger_id: str | None = None
    analyzer_identity: dict[str, Any] = field(default_factory=lambda: protocol_identity())

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(asdict(self))


LIMITATIONS = (
    "El protocolo no entrena modelos por sí mismo; la ejecución requiere una acción explícita.",
    "La comparación usa solo experimentos ejecutados con el mismo protocolo y dataset.",
    "Los folds pueden solaparse; no se tratan como observaciones independientes.",
    "El test histórico del EXPERIMENTO 24 está explícitamente excluido de la selección.",
    "Una métrica de clasificación no demuestra rentabilidad.",
)


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def protocol_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "schema_version": SCHEMA_VERSION,
        "horizons": list(HORIZONS),
        "vol_multipliers": list(VOL_MULTIPLIERS),
        "models": list(MODELS),
        "feature_sets": sorted(FEATURE_SETS),
    }
    identity["identity_hash"] = hashlib.sha256(canonical_bytes(identity)).hexdigest()
    return identity


def candidate_designs(dataset: str = "") -> tuple[dict[str, Any], ...]:
    """Return the declared grid without executing or ranking it."""

    return tuple(
        ExperimentalDesign(
            protocol_id=f"{dataset or 'dataset'}_h{h}_v{v}_{model}_{feature_set}",
            dataset=dataset,
            horizon=h,
            vol_mult=v,
            model=model,
            feature_set=feature_set,
            feature_cols=FEATURE_SETS[feature_set],
        ).to_dict()
        for h in HORIZONS
        for v in VOL_MULTIPLIERS
        for model in MODELS
        for feature_set in FEATURE_SETS
    )


def freeze_design(
    design: ExperimentalDesign,
    frame: pd.DataFrame,
    *,
    dataset_sha256: str,
    code_identity_hash: str,
) -> FrozenDesign:
    """Seal the configuration and temporal plan before touching the test."""

    config = design.to_training_config()
    X, _, metadata = _supervised_view(frame, config)
    positions = np.asarray(metadata["positions"])
    temporal = temporal_partition(positions, np.arange(len(X)), len(frame), config)
    payload = {
        "design": design.to_dict(),
        "temporal_plan": {
            key: value for key, value in temporal.items() if not key.endswith("_indices")
        },
        "dataset_sha256": dataset_sha256,
        "code_identity_hash": code_identity_hash,
        "instrument_identity_hash": protocol_identity()["identity_hash"],
    }
    return FrozenDesign(
        design=payload["design"],
        design_hash=content_sha256(_jsonable(design.to_dict())),
        temporal_plan=payload["temporal_plan"],
        dataset_sha256=dataset_sha256,
        code_identity_hash=code_identity_hash,
        instrument_identity_hash=payload["instrument_identity_hash"],
    )


def _supervised_view(frame: pd.DataFrame, config: TrainingConfig) -> tuple[pd.DataFrame, Any, dict[str, Any]]:
    from tradingai.research.ml_training import build_supervised

    return build_supervised(frame, config)


def validate_frozen_design(frozen: FrozenDesign, design: ExperimentalDesign) -> dict[str, Any]:
    """Check that the frozen design still matches the requested configuration."""

    expected = content_sha256(_jsonable(design.to_dict()))
    checks = {
        "design_hash_matches": expected == frozen.design_hash,
        "dataset_matches": frozen.dataset_sha256 == frozen.design.get("dataset_sha256", frozen.dataset_sha256),
        "gap_at_least_horizon": frozen.temporal_plan.get("gap", 0) >= design.horizon,
        "embargo_at_least_horizon": frozen.temporal_plan.get("embargo", 0) >= design.horizon,
        "label_purge_satisfied": bool(frozen.temporal_plan.get("label_purge_satisfied")),
        "historical_test_excluded": design.protocol_id not in HISTORICAL_EXPERIMENT_TEST,
    }
    return {
        "status": OBSERVED if all(checks.values()) else INSUFFICIENT_EVIDENCE,
        "checks": checks,
    }


def build_protocol_report(
    *,
    design: ExperimentalDesign,
    frozen: FrozenDesign,
    frame: pd.DataFrame,
    ledger_store: PredictionLedgerStore,
    training_ids: tuple[str, ...] = (),
) -> ProtocolReport:
    """Compare only executions already persisted under this frozen design."""

    validation = validate_frozen_design(frozen, design)
    warnings: list[str] = []
    if validation["status"] != OBSERVED:
        warnings.append("La configuración congelada no coincide con la solicitada.")
    if not training_ids:
        warnings.append("No hay entrenamientos ejecutados bajo este protocolo.")

    analysis: dict[str, Any] = {}
    ledger_ids: list[str] = []
    for training_id in training_ids:
        if training_id in HISTORICAL_EXPERIMENT_TEST:
            warnings.append("Se intentó reutilizar el test del EXPERIMENTO 24; se excluyó.")
            continue
        try:
            payload = ledger_store.load(training_id)
        except Exception as exc:  # noqa: BLE001 - surface missing/corrupt ledgers
            warnings.append(f"ledger no disponible para {training_id}: {type(exc).__name__}")
            continue
        content = payload["content"]
        if content.get("dataset_hash") != frozen.dataset_sha256:
            warnings.append(f"dataset distinto en {training_id}; se excluye de la comparación.")
            continue
        rows = content.get("predictions") or []
        result = analyze_predictions(rows)
        analysis[training_id] = result
        ledger_ids.append(str(content.get("ledger_id") or training_id))

    evidence: tuple[dict[str, Any], ...] = (
        {
            "conclusion": "validación de configuración congelada",
            "status": validation["status"],
            "checks": validation["checks"],
        },
        {
            "conclusion": "resultados comparables",
            "status": OBSERVED if analysis else INSUFFICIENT_EVIDENCE,
            "n_experiments": len(analysis),
        },
    )
    return ProtocolReport(
        protocol_id=design.protocol_id,
        frozen_design=frozen.to_dict(),
        decision="READY" if validation["status"] == OBSERVED else "BLOCKED",
        training_id=training_ids[0] if training_ids else None,
        training_ids=tuple(training_ids),
        prediction_ledger_id=ledger_ids[0] if ledger_ids else None,
        dataset_sha256=frozen.dataset_sha256,
        temporal=frozen.temporal_plan,
        evidence=evidence,
        warnings=tuple(warnings),
        limitations=LIMITATIONS,
    )


def comparability(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Check that two or more executions may be directly compared."""

    if len(records) < 2:
        return {
            "status": INSUFFICIENT_EVIDENCE,
            "reason": "se requieren al menos dos ejecuciones",
        }
    keys = ("dataset_sha256", "target", "features", "temporal", "model_identity_hash")
    checks: dict[str, Any] = {}
    for key in keys:
        values = [
            json.dumps(_jsonable((record.get("content") or {}).get(key)), sort_keys=True, default=str)
            for record in records
        ]
        checks[key] = len(set(values)) == 1
    code = [
        str((record.get("content") or {}).get("code_identity", {}).get("source_hash"))
        for record in records
    ]
    checks["code_identity"] = len(set(code)) == 1
    warnings = [f"diferencia en {key}" for key, ok in checks.items() if not ok]
    return {
        "status": OBSERVED if not warnings else INFERRED,
        "checks": checks,
        "warnings": warnings,
        "note": "Sin condiciones idénticas no se extraen conclusiones directas.",
    }


def protocol_root() -> Path:
    explicit = os.environ.get("TRADINGAI_PROTOCOL_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_STORE_ROOT", "data/research")).expanduser()
            / "experimental_protocol").resolve()


class ProtocolStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else protocol_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("protocol root must be a directory")

    def report_id(self, report: ProtocolReport) -> str:
        return REPORT_PREFIX + hashlib.sha256(canonical_bytes({
            "protocol_id": report.protocol_id,
            "design_hash": report.frozen_design["design_hash"],
            "identity_hash": report.analyzer_identity["identity_hash"],
        })).hexdigest()[:16]

    def _path(self, report_id: str) -> Path:
        if not re.fullmatch(r"EP-[A-Za-z0-9]{1,64}", report_id):
            raise ValueError("invalid protocol report id")
        path = (self.root / f"{report_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("protocol path escapes the store root")
        return path

    @staticmethod
    def _is_spe1(report: ProtocolReport) -> bool:
        """Case-insensitive SPE1 detection without partial/ambiguous matches."""

        frozen = report.frozen_design or {}
        kind = str(frozen.get("spec_kind") or "").casefold()
        protocol_id = str(report.protocol_id or "").casefold()
        spec_id = str(frozen.get("spec_id") or "").casefold()
        return (
            kind == SPE1_KIND.casefold()
            or protocol_id.startswith(SPE1_ID_PREFIX.casefold())
            or spec_id.startswith(SPE1_ID_PREFIX.casefold())
        )

    def save_report(self, report: ProtocolReport) -> Path:
        if self._is_spe1(report) and report.decision == "READY":
            raise ProtocolError(
                "SPE1 READY no puede persistirse vía ProtocolStore.save_report; "
                "use ml_first_experiment_specification.persist_specification"
            )
        return self._write(report)

    def _write(
        self,
        report: ProtocolReport,
        *,
        authorization: Mapping[str, Any] | None = None,
        chain_stores: Mapping[str, Any] | None = None,
        dataset_hash: str | None = None,
    ) -> Path:
        """Write boundary: SPE1 READY is verified here, immediately before write.

        Python private naming is not a security mechanism; this method enforces
        the authorization itself so no caller can bypass the SPE1 gate.
        """

        if self._is_spe1(report) and report.decision == "READY":
            # Imported lazily to avoid a module-level cycle: the specification
            # module imports ProtocolStore from this module.
            from tradingai.research import ml_first_experiment_specification as spec_core

            if not authorization or not chain_stores or not dict(chain_stores):
                raise ProtocolError(
                    "SPE1 READY requiere autorización y chain_stores reales en la escritura"
                )
            frozen = report.frozen_design or {}
            if frozen.get("spec_id") != authorization.get("spec_id"):
                raise ProtocolError("la autorización no corresponde a esta SPE1")
            if frozen.get("frozen_hash") != authorization.get("spec_frozen_hash"):
                raise ProtocolError("el frozen_hash no corresponde a la autorización")
            result = spec_core.verify_ready_authorization(
                frozen, authorization,
                chain_stores=chain_stores,
                dataset_hash=dataset_hash,
            )
            if result.get("status") != "READY":
                raise ProtocolError(
                    f"SPE1 READY no autorizado en escritura: "
                    f"{result.get('reason') or result.get('failed')}"
                )
        content = _jsonable(report.to_dict())
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(self.report_id(report))
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_protocol_",
                suffix=".json", delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(canonical_bytes(payload))
                handle.flush()
                os.fsync(handle.fileno())
            # Exclusive hard link publishes the complete file only when the
            # destination does not exist; unlike os.replace it never overwrites
            # a concurrent writer.  Windows/NTFS supports hard links.
            try:
                os.link(temp_path, path)
            except FileExistsError as exc:
                raise DuplicateProtocolError(
                    f"protocol report already exists: {path.name}"
                ) from exc
            temp_path.unlink()
            temp_path = None
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()
        return path

    def load_report(self, report_id: str) -> dict[str, Any]:
        path = self._path(report_id)
        if not path.exists():
            raise ProtocolError(f"protocol report not found: {report_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptProtocolError(f"unreadable protocol report: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptProtocolError("unsupported protocol schema")
        content = payload.get("content")
        if not isinstance(content, dict) or "frozen_design" not in content:
            raise CorruptProtocolError("missing protocol content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptProtocolError("content hash mismatch")
        return payload

    def list_reports(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[: -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{REPORT_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )
