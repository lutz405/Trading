"""Unified quantitative research orchestrator.

It coordinates the existing data validation, exploration, runner, store and
walk-forward validation modules.  No research logic is reimplemented here: the
orchestrator sequences them, records stage completion and persists a verifiable
research summary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from tradingai.data.validation import validate_ohlcv

from .experiment_store import ExperimentStore, canonical_bytes, content_sha256
from .explorer import SearchGrid, SelectionCriteria, explore, split_periods
from .runner import RunnerConfig, _code_version, _data_hash, code_identity, code_identity_hash
from .strategies import StrategySpec
from .strategy_validation import (
    WalkForwardSpec,
    _iter_folds,
    load_validation,
    validate_strategy_walk_forward,
)

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SUMMARY_SUFFIX = ".rjson"


class OrchestratorError(Exception):
    """A research stage failed; partial results were persisted."""


class ResearchNotFoundError(Exception):
    """The requested research summary does not exist."""


@dataclass(frozen=True)
class ResearchConfig:
    research_id: str
    base_spec: StrategySpec
    grid: SearchGrid
    runner_config: RunnerConfig
    walk_forward: WalkForwardSpec
    selection: SelectionCriteria = field(default_factory=SelectionCriteria)
    max_candidates: int = 16
    timeframe: str = "1h"
    store_root: str | Path = "data/research"

    def __post_init__(self) -> None:
        if not isinstance(self.research_id, str) or not _ID_PATTERN.fullmatch(self.research_id):
            raise ValueError("invalid research_id")
        if not self.timeframe:
            raise ValueError("timeframe must be non-empty")
        if not isinstance(self.max_candidates, int) or isinstance(self.max_candidates, bool) or self.max_candidates < 1:
            raise ValueError("max_candidates must be a positive integer")
        if not isinstance(self.runner_config, RunnerConfig) or not isinstance(self.walk_forward, WalkForwardSpec):
            raise TypeError("runner_config and walk_forward must be typed configs")


def _jsonable(value: Any) -> Any:
    """Convert dataclass output into JSON-safe structures (tuple keys included)."""

    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def _research_config_hash(config: ResearchConfig) -> str:
    payload = _jsonable(asdict(config))
    payload.pop("store_root", None)
    payload["code_identity_hash"] = code_identity_hash()
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def _temporal_boundaries(config: ResearchConfig, n_rows: int) -> dict[str, Any]:
    """Validate deterministic discovery/training/warmup/OOS boundaries."""

    wf = config.walk_forward
    discovery_end = int(wf.initial_train_size)
    if discovery_end < 1 or discovery_end >= n_rows:
        raise ValueError(f"invalid discovery_end={discovery_end} for {n_rows} rows")

    required_step = int(wf.test_size) + int(wf.warmup_bars)
    if wf.step < required_step:
        raise ValueError(
            f"walk_forward step={wf.step} below {required_step}; "
            "warmup would reuse an earlier OOS window"
        )

    probe = pd.DataFrame(index=range(discovery_end))
    split = split_periods(probe, 0.5, 0.25, int(wf.gap))
    min_rows = int(config.runner_config.min_rows)
    lengths = {
        "research": len(split.research),
        "validation": len(split.validation),
        "final": len(split.final),
    }
    short = [name for name, length in lengths.items() if length < min_rows]
    if short:
        raise ValueError(f"insufficient discovery segments: {short}")

    wf_probe = replace(wf, initial_train_size=discovery_end, validation_id="boundarycheck")
    folds = _iter_folds(n_rows, wf_probe)
    if len(folds) < int(wf.min_folds):
        raise ValueError(f"only {len(folds)} folds, minimum is {wf.min_folds}")
    overlapping = [f.fold_id for f in folds if f.test_start < discovery_end]
    if overlapping:
        raise ValueError(f"OOS folds overlap discovery: {overlapping}")

    return {
        "discovery_end": discovery_end,
        "discovery_ranges": {
            "research": [0, split.research_end - 1],
            "validation": [split.validation_start, split.validation_end - 1],
            "final": [split.final_start, discovery_end - 1],
        },
        "min_rows": min_rows,
        "first_oos_start": folds[0].test_start,
        "oos_ranges": [[f.test_start, f.test_end - 1] for f in folds],
        "warmup_ranges": [
            [max(0, f.test_start - int(wf.warmup_bars)), f.test_start - 1] for f in folds
        ],
        "required_step": required_step,
    }


def _summary_path(root: Path, research_id: str) -> Path:
    if not isinstance(research_id, str) or not _ID_PATTERN.fullmatch(research_id):
        raise ValueError("invalid research_id")
    path = (root / f"{research_id}{_SUMMARY_SUFFIX}").resolve()
    if path.parent != root:
        raise ValueError("summary path escapes store root")
    return path


def _write_summary(root: Path, research_id: str, payload: dict[str, Any]) -> Path:
    path = _summary_path(root, research_id)
    if path.exists():
        raise OrchestratorError(f"research already exists: {research_id}")
    root.mkdir(parents=True, exist_ok=True)
    body = dict(payload)
    body["content_sha256"] = content_sha256(body)
    body["created_at"] = datetime.now(UTC).isoformat()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=root, prefix=".tmp_research_", suffix=_SUMMARY_SUFFIX, delete=False
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(canonical_bytes(body))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
    return path


def load_research(store_root: str | Path, research_id: str) -> dict[str, Any]:
    """Load and integrity-check a persisted research summary."""

    root = Path(store_root).expanduser().resolve()
    path = _summary_path(root, research_id)
    if not path.exists():
        raise ResearchNotFoundError(f"research not found: {research_id}")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OrchestratorError("unreadable research summary") from exc
    digest = body.get("content_sha256")
    content = {k: v for k, v in body.items() if k not in ("content_sha256", "created_at")}
    if not isinstance(digest, str) or digest != content_sha256(content):
        raise OrchestratorError("research summary hash mismatch")
    return body


def _build_report(
    store: ExperimentStore,
    config: ResearchConfig,
    exploration: Any,
    validation: Any,
) -> dict[str, Any]:
    comparison: dict[str, Any] | None = None
    for fold in validation.folds:
        if fold.invalid_reason is None and fold.training_experiment_id and fold.oos_experiment_id:
            comparison = store.compare(fold.training_experiment_id, fold.oos_experiment_id)
            break
    validated_config_ids = sorted(
        {
            f.selected_config_id
            for f in validation.folds
            if f.invalid_reason is None and f.oos_experiment_id is not None and f.selected_config_id
        }
    )
    exploratory_id = exploration.selected_config_id
    return {
        "research_id": config.research_id,
        "exploratory_selected_config_id": exploratory_id,
        "validated_config_ids": validated_config_ids,
        "global_candidate_validated": False,
        "id_relationship": {
            "exploratory_id": exploratory_id,
            "fold_validated_ids": validated_config_ids,
            "overlap": [c for c in validated_config_ids if c == exploratory_id],
            "meaning": "equal ids indicate configuration coincidence, not global OOS validation",
        },
        "candidates": [c.config_id for c in exploration.candidates],
        "research_experiments": [
            {
                "config_id": s["config_id"],
                "experiment_id": s["experiment_id"],
                "metrics": s["metrics"],
            }
            for s in exploration.research
        ],
        "validation_experiments": [
            {
                "config_id": s["config_id"],
                "experiment_id": s["experiment_id"],
                "metrics": s["metrics"],
            }
            for s in exploration.validation
        ],
        "validation_folds": [
            {
                "fold_id": f.fold_id,
                "warmup_start": f.warmup_start,
                "evaluation_start": f.evaluation_start,
                "evaluation_end": f.evaluation_end,
                "selected_config_id": f.selected_config_id,
                "oos_metrics": f.oos_metrics,
                "invalid_reason": f.invalid_reason,
            }
            for f in validation.folds
        ],
        "aggregate_oos": validation.aggregate_oos,
        "store_comparison": comparison,
        "note": "selection uses explicit criteria; net_return alone is never the sole quality criterion",
    }


def run_research(df: pd.DataFrame, config: ResearchConfig) -> dict[str, Any]:
    """Run the full research flow and persist a verifiable summary.

    On failure a partial summary with the completed stages and the failing
    stage is written, and ``OrchestratorError`` is raised.  The research is
    never reported as complete if any stage failed.
    """

    stages: list[str] = []
    current_stage = "initialization"
    exploration: Any = None
    validation: Any = None
    store: ExperimentStore | None = None
    data: pd.DataFrame | None = None
    boundaries: dict[str, Any] | None = None
    error: str | None = None
    status = "INCOMPLETE"

    try:
        current_stage = "data_validation"
        data = validate_ohlcv(df)
        minimum = max(config.runner_config.min_rows, config.walk_forward.warmup_bars) + 1
        if len(data) < minimum:
            raise ValueError(f"insufficient rows: {len(data)} < {minimum}")
        stages.append("data_validation")

        current_stage = "temporal_validation"
        boundaries = _temporal_boundaries(config, len(data))
        stages.append("temporal_validation")

        current_stage = "store_initialization"
        store = ExperimentStore(config.store_root)
        stages.append("store_initialization")

        current_stage = "exploration"
        runner_config = replace(
            config.runner_config,
            timeframe=config.timeframe,
            experiment_id=f"{config.research_id}_runner",
        )
        discovery = data.iloc[: boundaries["discovery_end"]]
        exploration = explore(
            discovery,
            config.base_spec,
            config.grid,
            runner_config,
            store,
            research_fraction=0.5,
            validation_fraction=0.25,
            gap=config.walk_forward.gap,
            max_candidates=config.max_candidates,
            criteria=config.selection,
            id_prefix=f"{config.research_id}_explore",
        )
        stages.append("exploration")

        current_stage = "validation"
        validation_config = replace(
            config.walk_forward,
            validation_id=f"{config.research_id}_wf",
            initial_train_size=boundaries["discovery_end"],
            max_candidates=config.max_candidates,
        )
        validation = validate_strategy_walk_forward(
            data,
            config.base_spec,
            config.grid,
            runner_config,
            store,
            validation_config,
        )
        stages.append("validation")

        current_stage = "report"
        report = _build_report(store, config, exploration, validation)
        stages.append("report")
        status = "COMPLETED"
    except Exception as exc:  # noqa: BLE001 - partial results are preserved deliberately
        error = str(exc)

    warnings: list[str] = []
    if exploration is not None:
        warnings.extend(str(w) for w in exploration.warnings)
    if validation is not None:
        warnings.extend(str(w) for w in validation.warnings)
    warnings.append("partial results are never presented as a completed investigation")
    warnings.append("global exploratory candidate is not presented as OOS-validated")
    warnings.append("explorer final experiment is internal exploration evidence, not validation")

    experiments = sorted(
        experiment_id
        for experiment_id in (store.list_experiments() if store is not None else [])
        if experiment_id.startswith(config.research_id)
    )
    validated_ids = sorted(
        {
            f.selected_config_id
            for f in (validation.folds if validation is not None else ())
            if f.invalid_reason is None and f.oos_experiment_id is not None and f.selected_config_id
        }
    )
    exploratory_id = exploration.selected_config_id if exploration is not None else None
    payload: dict[str, Any] = {
        "schema_version": 1,
        "research_id": config.research_id,
        "status": status,
        "config_hash": _research_config_hash(config),
        "data_hash": _data_hash(data) if data is not None else None,
        "code_version": _code_version(),
        "code_identity": code_identity(),
        "temporal_separation": boundaries,
        "config": {k: str(v) if k == "store_root" else _jsonable(v) for k, v in asdict(config).items()},
        "strategies": {
            "base_id": config.base_spec.id,
            "base_spec": _jsonable(asdict(config.base_spec)),
            "grid": _jsonable(asdict(config.grid)),
            "regime_config": asdict(config.runner_config.regime_config),
        },
        "stages_completed": stages,
        "stage_failed": None if status == "COMPLETED" else current_stage,
        "error": error,
        "candidates": [_jsonable(asdict(c)) for c in exploration.candidates] if exploration is not None else [],
        "exploratory_selected_config_id": exploratory_id,
        "validated_config_ids": validated_ids,
        "global_candidate_validated": False,
        "exploration": {
            "research": exploration.research if exploration is not None else (),
            "validation": exploration.validation if exploration is not None else (),
            "exploration_internal_final_experiment_id": (
                exploration.final_experiment_id if exploration is not None else None
            ),
        },
        "validation": {
            "summary_path": validation.summary_path if validation is not None else None,
            "summary_hash": None,
            "folds": [asdict(f) for f in validation.folds] if validation is not None else [],
            "aggregate_oos": validation.aggregate_oos if validation is not None else {},
        },
        "report": report if status == "COMPLETED" else None,
        "experiments": experiments,
        "warnings": warnings,
    }
    if validation is not None and store is not None:
        try:
            stored_validation = load_validation(store, validation.validation_id)
            payload["validation"]["summary_hash"] = stored_validation.get("content_sha256")
        except Exception:  # noqa: BLE001 - validation summary is auxiliary evidence
            payload["warnings"].append("validation summary could not be reloaded")

    root = Path(config.store_root).expanduser().resolve()
    _write_summary(root, config.research_id, payload)
    if status != "COMPLETED":
        raise OrchestratorError(f"stage {current_stage} failed: {error}")
    return payload
