"""Persistent, content-addressed storage for research experiments.

Records are JSON files with a canonical content payload, its SHA-256 and a
separate creation timestamp.  The timestamp is metadata and never enters the
content hash, so serialization is reproducible.  Raw signal data is *not*
stored: it is a derived artefact that can be regenerated from the recorded
configuration and the referenced input data hash.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .regimes import RegimeConfig
from .runner import ExperimentResult

SCHEMA_VERSION = 1
RECORD_SUFFIX = ".json"
_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HASH_FIELDS = ("config_hash", "data_hash")
REQUIRED_CONTENT = (
    "experiment_id",
    "config_hash",
    "data_hash",
    "code_version",
    "timeframe",
    "period_start",
    "period_end",
    "strategy",
    "regime_config",
    "metrics",
    "non_finite_metrics",
)
COMPARISON_KEYS = (
    "net_return",
    "max_drawdown",
    "sharpe",
    "profit_factor",
    "total_trades",
    "win_rate",
    "fees",
    "slippage",
)


class ExperimentStoreError(Exception):
    """Base error for the experiment store."""


class DuplicateExperimentError(ExperimentStoreError):
    """An experiment with this id is already registered."""


class CorruptExperimentError(ExperimentStoreError):
    """A stored record failed integrity or schema validation."""


def canonical_bytes(payload: Any) -> bytes:
    """Canonical UTF-8 JSON used for every content hash and file write."""

    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return text.encode("utf-8")


def content_sha256(content: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(content)).hexdigest()


def _as_plain(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value


class ExperimentStore:
    """Filesystem store rooted at ``root``; no external database required."""

    def __init__(self, root: str | Path = "data/experiments") -> None:
        path = Path(root).expanduser().resolve()
        if path.exists() and not path.is_dir():
            raise ValueError("store root must be a directory")
        self.root = path

    def _path(self, experiment_id: str) -> Path:
        if not isinstance(experiment_id, str) or not _ID_PATTERN.fullmatch(experiment_id):
            raise ValueError("invalid experiment id")
        path = (self.root / f"{experiment_id}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("experiment path escapes the store root")
        return path

    def _build_content(
        self,
        result: ExperimentResult,
        regime_config: RegimeConfig,
        runner_config: Any | None,
    ) -> dict[str, Any]:
        if not isinstance(result, ExperimentResult):
            raise TypeError("result must be an ExperimentResult")
        if not isinstance(regime_config, RegimeConfig):
            raise TypeError("regime_config must be a RegimeConfig")
        content = {
            "experiment_id": result.experiment_id,
            "config_hash": result.config_hash,
            "data_hash": result.data_hash,
            "code_version": result.code_version,
            "timeframe": result.timeframe,
            "period_start": result.period_start,
            "period_end": result.period_end,
            "strategy": _as_plain(result.strategy),
            "regime_config": asdict(regime_config),
            "runner_config": _as_plain(runner_config) if runner_config is not None else None,
            "metrics": dict(result.metrics),
            "non_finite_metrics": list(result.non_finite_metrics),
            "walk_forward": _as_plain(result.walk_forward),
        }
        for field in REQUIRED_CONTENT:
            if field not in content or content[field] is None:
                raise ExperimentStoreError(f"incomplete result: missing {field}")
        for field in _HASH_FIELDS:
            value = content[field]
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ExperimentStoreError(f"invalid {field}")
        return content

    def save(
        self,
        result: ExperimentResult,
        regime_config: RegimeConfig,
        runner_config: Any | None = None,
    ) -> Path:
        """Persist ``result`` atomically; never overwrite an existing record."""

        content = self._build_content(result, regime_config, runner_config)
        path = self._path(result.experiment_id)
        if path.exists():
            raise DuplicateExperimentError(f"experiment already exists: {result.experiment_id}")

        self.root.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self.root, prefix=".tmp_", suffix=RECORD_SUFFIX, delete=False
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(canonical_bytes(payload))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink()
        return path

    def load(self, experiment_id: str) -> dict[str, Any]:
        """Load and validate one record by id."""

        path = self._path(experiment_id)
        if not path.exists():
            raise ExperimentStoreError(f"experiment not found: {experiment_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CorruptExperimentError(f"unreadable record: {experiment_id}") from exc
        self._validate(payload, experiment_id)
        return payload

    def _validate(self, payload: Any, experiment_id: str) -> None:
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptExperimentError("unsupported record schema")
        content = payload.get("content")
        if not isinstance(content, dict):
            raise CorruptExperimentError("missing content")
        for field in REQUIRED_CONTENT:
            if field not in content or content[field] is None:
                raise CorruptExperimentError(f"missing content field: {field}")
        if content["experiment_id"] != experiment_id:
            raise CorruptExperimentError("experiment id mismatch")
        if not isinstance(content["metrics"], dict):
            raise CorruptExperimentError("invalid metrics")
        if not isinstance(content["regime_config"], dict):
            raise CorruptExperimentError("invalid regime_config")
        for field in _HASH_FIELDS:
            value = content[field]
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise CorruptExperimentError(f"invalid {field}")
        stored_hash = payload.get("content_sha256")
        if not isinstance(stored_hash, str) or stored_hash != content_sha256(content):
            raise CorruptExperimentError("content hash mismatch")

    def list_experiments(self) -> list[str]:
        """Return sorted ids of complete record files in the store."""

        if not self.root.exists():
            return []
        return sorted(
            path.name[: -len(RECORD_SUFFIX)]
            for path in self.root.iterdir()
            if path.is_file()
            and path.name.endswith(RECORD_SUFFIX)
            and not path.name.startswith(".tmp_")
            and _ID_PATTERN.fullmatch(path.name[: -len(RECORD_SUFFIX)])
        )

    def find_by_config_hash(self, config_hash: str) -> list[dict[str, Any]]:
        """Return all records whose canonical config hash matches."""

        if not isinstance(config_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", config_hash):
            raise ValueError("invalid config hash")
        return [
            self.load(experiment_id)
            for experiment_id in self.list_experiments()
            if self.load(experiment_id)["content"]["config_hash"] == config_hash
        ]

    @staticmethod
    def _metric(content: dict[str, Any], key: str) -> Any:
        metrics = content["metrics"]
        if key in metrics:
            return metrics[key]
        if key == "fees":
            return metrics.get("total_fees")
        if key == "slippage":
            return metrics.get("total_slippage")
        return None

    def compare(self, experiment_id_a: str, experiment_id_b: str) -> dict[str, Any]:
        """Compare two records, flagging non-comparable contexts explicitly."""

        a = self.load(experiment_id_a)["content"]
        b = self.load(experiment_id_b)["content"]
        warnings: list[str] = []
        if a["timeframe"] != b["timeframe"]:
            warnings.append("different timeframe")
        if a["period_start"] != b["period_start"] or a["period_end"] != b["period_end"]:
            warnings.append("different period")
        if a["data_hash"] != b["data_hash"]:
            warnings.append("different data hash")
        if a["config_hash"] != b["config_hash"]:
            warnings.append("different config hash")

        rows: dict[str, dict[str, Any]] = {}
        for key in COMPARISON_KEYS:
            value_a = self._metric(a, key)
            value_b = self._metric(b, key)
            delta = None
            if isinstance(value_a, (int, float)) and isinstance(value_b, (int, float)):
                delta = value_b - value_a
            rows[key] = {"a": value_a, "b": value_b, "delta": delta}

        return {
            "a": experiment_id_a,
            "b": experiment_id_b,
            "comparable": not warnings,
            "warnings": warnings,
            "timeframes": {"a": a["timeframe"], "b": b["timeframe"]},
            "periods": {
                "a": [a["period_start"], a["period_end"]],
                "b": [b["period_start"], b["period_end"]],
            },
            "data_hashes": {"a": a["data_hash"], "b": b["data_hash"]},
            "config_hashes": {"a": a["config_hash"], "b": b["config_hash"]},
            "metrics": rows,
        }
