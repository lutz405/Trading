"""Frozen paired evaluation for the SPE1 experiment (prepared, never run here)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tradingai.research import ml_statistical_reliability as sr


class SPE1EvaluationError(Exception):
    """Base error for SPE1 paired evaluation."""


def evaluation_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "evaluation_version": "1.0.0",
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "metric": "balanced_accuracy",
        "direction": "candidate_minus_baseline",
        "bootstrap": "paired_temporal_blocks",
        "invoked_in_this_implementation": False,
    }
    identity["identity_hash"] = hashlib.sha256(
        sr.content_sha256(identity).encode()
    ).hexdigest()
    return identity


def validate_statistical_parameters(
    spec: Mapping[str, Any],
) -> dict[str, Any]:
    params = dict(spec.get("statistical_parameters") or {})
    expected = {
        "primary_metric": "balanced_accuracy",
        "block_policy": "temporal_segments",
        "multiple_comparison_correction": "bonferroni",
    }
    mismatches = {
        key: (params.get(key), value)
        for key, value in expected.items() if params.get(key) != value
    }
    missing = [
        key for key in ("alpha", "seed", "min_paired_observations", "min_joint_coverage")
        if key not in params
    ]
    return {
        "status": "VALID" if not mismatches and not missing else "INVALID",
        "mismatches": mismatches, "missing": missing,
        "parameters": params,
    }


def evaluate_spe1_pair(
    *,
    baseline_rows: Sequence[Mapping[str, Any]],
    candidate_rows: Sequence[Mapping[str, Any]],
    baseline_evaluation: Mapping[str, Any],
    candidate_evaluation: Mapping[str, Any],
    spec: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare balanced accuracy on identical test observations.

    This consumes the existing paired block bootstrap; it does not fit models
    and is not invoked by the readiness implementation.
    """

    if spec.get("execution_gate") != "EXECUTION_COMPLETED":
        raise SPE1EvaluationError("SPE1 execution has not been recorded as completed")
    params_check = validate_statistical_parameters(spec)
    if params_check["status"] != "VALID":
        raise SPE1EvaluationError(f"frozen statistical parameters invalid: {params_check}")
    params = params_check["parameters"]
    result = sr.compare_paired(
        candidate_evaluation, baseline_evaluation,
        left_rows=candidate_rows, right_rows=baseline_rows,
        metric=str(params["primary_metric"]),
        alpha=float(params["alpha"]), seed=int(params["seed"]),
        n_comparisons=1,
    )
    diagnostics = result.get("diagnostics") or {}
    if int(diagnostics.get("n_missing_in_left") or 0) or int(
        diagnostics.get("n_missing_in_right") or 0
    ):
        result["status"] = "NOT_AVAILABLE"
        result["reason"] = "paired observations are missing"
    return {
        "status": result.get("status"),
        "metric": str(params["primary_metric"]),
        "direction": "candidate_minus_baseline",
        "comparison": result,
        "identity": evaluation_identity(),
        "note": (
            "Resultado descriptivo de evidencia estadística; no implica rentabilidad."
        ),
    }
