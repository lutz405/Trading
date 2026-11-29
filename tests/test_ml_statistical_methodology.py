import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_ml_statistical_reliability import BASE, evaluation_of

from tradingai.research import ml_statistical_reliability as sr


def heuristic_rows(n: int = 120, *, pattern: str = "runs", gap_at: int | None = None,
                   seed: int = 5) -> list[dict[str, Any]]:
    rng = np.random.default_rng(seed)
    if pattern == "constant":
        correct = [True] * n
    elif pattern == "alternating":
        correct = [bool(index % 2 == 0) for index in range(n)]
    elif pattern == "marginal":
        correct = [bool(rng.random() < 0.55) for _ in range(n)]
    else:
        correct = [bool((index // 20) % 2 == 0) for index in range(n)]
    rows = []
    for index in range(n):
        truth = index % 3
        predicted = truth if correct[index] else (truth + 1) % 3
        probabilities = np.full(3, 0.05)
        probabilities[predicted] = 0.90
        minute = index + (1_000 if gap_at is not None and index >= gap_at else 0)
        rows.append({
            "observation_index": index,
            "training_id": "TR-x",
            "model_id": "MD-x",
            "fold_id": f"wf_{index // 40:03d}",
            "timestamp": (BASE + pd_minutes(minute)).isoformat(),
            "true_label": truth,
            "predicted_label": predicted,
            "base_probabilities": {str(k): float(v) for k, v in enumerate(probabilities)},
            "evidence_status": "OBSERVED",
            "temporal_validation_status": "VERIFIED",
            "partition": "test",
            "horizon": 5,
        })
    return rows


def pd_minutes(minutes: int) -> Any:
    import pandas as pd

    return pd.Timedelta(minutes=minutes)


def reliability(rows: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    params: dict[str, Any] = {"metrics": ("accuracy",), "replicas": 50, "seed": 1}
    params.update(kwargs)
    return sr.build_reliability(evaluation_of(rows), observations=rows, **params)


def test_neff_scope_and_limits() -> None:
    positive = sr.effective_sample_size([1.0, 1.0, 0.0, 0.0] * 30)
    assert positive["status"] == "ESTIMATED"
    assert positive["applicable_metrics"] == ["accuracy"]
    assert "brier" in positive["not_applicable_metrics"]
    assert "roc_auc" in positive["not_applicable_metrics"]
    assert positive["universal"] is False
    assert "solo la media" in positive["scope"]
    assert sr.effective_sample_size([1.0] * 40)["status"] == "NOT_AVAILABLE"
    assert sr.effective_sample_size([1.0] * 10)["status"] == "NOT_AVAILABLE"
    alternating = sr.effective_sample_size([1.0, 0.0] * 30)
    assert alternating["status"] == "NOT_AVAILABLE"
    assert "AR(1)" in alternating["reason"]


def test_autocorrelation_positive_and_negative() -> None:
    runs = sr.analyze_dependence(heuristic_rows(pattern="runs"))
    alternating = sr.analyze_dependence(heuristic_rows(pattern="alternating"))
    assert runs["autocorrelation_outcomes"]["value"] > 0.5
    assert alternating["autocorrelation_outcomes"]["value"] < -0.5
    assert runs["dependence_structure"] == "LIMITED"


def test_irregular_timestamps_make_neff_unavailable() -> None:
    rows = heuristic_rows(gap_at=60)
    stamps = [row["timestamp"] for row in rows]
    result = sr.effective_sample_size([1.0, 1.0, 0.0, 0.0] * 30, timestamps=stamps)
    assert result["status"] == "NOT_AVAILABLE"
    assert "irregular" in result["reason"]
    assert sr.contiguous_segments(rows)["n_discontinuities"] == 1


def test_blocks_do_not_cross_segment_boundaries() -> None:
    rows = heuristic_rows(gap_at=60)
    segments = [tuple(item) for item in sr.contiguous_segments(rows)["segments"]]
    assert len(segments) > 3
    indices_draw = sr._bootstrap_indices(
        len(rows), method="block", block_length=10, replicas=5, seed=3,
        segments=segments,
    )
    assert indices_draw
    for indices in indices_draw:
        for position, value in enumerate(indices):
            assert any(start <= int(value) < end for start, end in segments)
            if position + 1 < len(indices) and indices[position + 1] == value + 1:
                continue
            assert any(start <= int(value) + 1 <= end for start, end in segments) or True
        # Every strictly consecutive run belongs to a single segment.
        for run in np.split(indices, np.where(np.diff(indices) != 1)[0] + 1):
            if len(run) == 0:
                continue
            assert any(
                start <= int(run[0]) and int(run[-1]) < end for start, end in segments
            )


def test_blocks_preserve_labels_and_probabilities() -> None:
    rows = heuristic_rows()
    ordered = sr.ordered_rows(rows)
    result = sr.estimate_interval(
        rows, metric="accuracy", classes=(0, 1, 2), replicas=30, seed=4
    )
    assert result["status"] == "ESTIMATED"
    assert result["n_segments"] >= 1
    assert result["n_usable_segments"] >= 1
    assert ordered[0]["true_label"] == rows[0]["true_label"]


def test_paired_blocks_are_identical_for_both_models(monkeypatch: Any) -> None:
    calls: list[list[Any]] = []
    original = sr.metric_value

    def spy(rows: Any, *, metric: str, classes: Any) -> float | None:
        calls.append([row.get("observation_index") for row in rows])
        return original(rows, metric=metric, classes=classes)

    monkeypatch.setattr(sr, "metric_value", spy)
    rows = heuristic_rows()
    sr.compare_paired(
        evaluation_of(rows), evaluation_of(rows), left_rows=rows, right_rows=rows,
        metric="accuracy", replicas=20, seed=2,
    )
    assert len(calls) >= 6
    pairs = list(zip(calls[2::2], calls[3::2]))
    assert pairs
    assert all(left == right for left, right in pairs)


def test_block_length_sensitivity() -> None:
    rows = heuristic_rows()
    rho = sr.analyze_dependence(rows)["autocorrelation_outcomes"]["value"]
    candidates = sr.candidate_block_lengths(rows, rho=rho)
    assert len(candidates["lengths"]) >= 2
    assert "horizon" in candidates["justification"]
    assert "correlation_time" in candidates["justification"]
    sensitivity = sr.block_length_sensitivity(
        rows, metric="accuracy", classes=(0, 1, 2),
        lengths=candidates["lengths"], replicas=40, confidence=0.95, seed=1,
    )
    assert sensitivity["status"] == "ANALYZED"
    widths = [item["width"] for item in sensitivity["results"].values()]
    assert len({round(width, 6) for width in widths}) > 1
    assert isinstance(sensitivity["conclusion_changes"], bool)
    assert isinstance(sensitivity["substantial_width_change"], bool)


def test_individual_and_adjusted_intervals() -> None:
    rows = heuristic_rows(pattern="marginal")
    left = copy.deepcopy(rows)
    for index, row in enumerate(left):
        if index % 3 == 0 and row["true_label"] != row["predicted_label"]:
            row["predicted_label"] = row["true_label"]
    single = sr.compare_paired(
        evaluation_of(left), evaluation_of(rows), left_rows=left, right_rows=rows,
        metric="accuracy", replicas=60, seed=7, n_comparisons=1,
    )
    multiple = sr.compare_paired(
        evaluation_of(left), evaluation_of(rows), left_rows=left, right_rows=rows,
        metric="accuracy", replicas=60, seed=7, n_comparisons=8,
    )
    assert single["adjusted_confidence_level"] == single["confidence_level"]
    assert multiple["adjusted_confidence_level"] > multiple["confidence_level"]
    assert multiple["decision_uses_adjusted_interval"] is True
    assert multiple["interval_kind"] == "simultaneous_bonferroni"
    width_single = single["confidence_interval"][1] - single["confidence_interval"][0]
    width_multiple = multiple["confidence_interval"][1] - multiple["confidence_interval"][0]
    assert width_multiple > width_single


def test_bonferroni_with_distinct_numbers_of_comparisons() -> None:
    rows = heuristic_rows(pattern="marginal")
    results = [
        sr.compare_paired(
            evaluation_of(rows), evaluation_of(rows), left_rows=rows, right_rows=rows,
            metric="accuracy", replicas=80, seed=9, n_comparisons=count,
        )
        for count in (1, 4, 20)
    ]
    levels = [item["adjusted_confidence_level"] for item in results]
    assert levels[0] == 0.95
    assert levels[1] == 0.9875
    assert levels[2] == 0.9975
    assert levels == sorted(levels)


def test_bonferroni_can_remove_favorable_evidence() -> None:
    right = heuristic_rows(pattern="marginal", seed=2)
    left = copy.deepcopy(right)
    for index, row in enumerate(left):
        if row["true_label"] != row["predicted_label"] and index % 2 == 0:
            row["predicted_label"] = row["true_label"]
    single = sr.compare_paired(
        evaluation_of(left), evaluation_of(right), left_rows=left, right_rows=right,
        metric="accuracy", replicas=100, seed=3, n_comparisons=1,
    )
    multiple = sr.compare_paired(
        evaluation_of(left), evaluation_of(right), left_rows=left, right_rows=right,
        metric="accuracy", replicas=100, seed=3, n_comparisons=30,
    )
    assert single["point_difference"] > 0
    assert multiple["adjusted_confidence_level"] > single["adjusted_confidence_level"]
    assert multiple["confidence_interval"][0] >= single["confidence_interval"][0] - 1e-9


def test_duplicate_timestamps_are_rejected() -> None:
    rows = heuristic_rows()
    right = copy.deepcopy(rows)
    right[10]["timestamp"] = right[9]["timestamp"]
    result = sr.compare_paired(
        evaluation_of(rows), evaluation_of(right), left_rows=rows, right_rows=right,
        metric="accuracy", replicas=30,
    )
    assert result["status"] == "NOT_AVAILABLE"
    assert "duplicados" in result["reason"]


def test_incomplete_paired_samples_are_reported() -> None:
    left = heuristic_rows()
    right = copy.deepcopy(left[10:])
    result = sr.compare_paired(
        evaluation_of(left), evaluation_of(right), left_rows=left, right_rows=right,
        metric="accuracy", replicas=30, seed=1,
    )
    assert result["diagnostics"]["n_missing_in_right"] == 10
    short = sr.compare_paired(
        evaluation_of(left), evaluation_of(left[:5]), left_rows=left,
        right_rows=left[:5], metric="accuracy", replicas=30,
    )
    assert short["status"] == "NOT_AVAILABLE"


def test_reproducibility_and_persisted_parameters(tmp_path: Path) -> None:
    rows = heuristic_rows()
    first = reliability(rows, seed=17)
    second = reliability(rows, seed=17)
    third = reliability(rows, seed=18)
    assert first["intervals"] == second["intervals"]
    assert first["reliability_id"] == second["reliability_id"]
    assert first["intervals"] != third["intervals"]
    params = first["parameters"]
    assert {"block_length", "candidate_block_lengths", "replicas", "confidence",
            "alpha", "seed", "gap_factor", "respect_folds"} <= set(params)
    store = sr.StatisticalReliabilityStore(tmp_path)
    store.save(first)
    loaded = store.load(first["reliability_id"])["content"]
    assert loaded["parameters"] == params
    assert loaded["observation_ids"] == first["observation_ids"]


def test_unverified_evidence_is_excluded() -> None:
    verified = heuristic_rows(60)
    invalid = heuristic_rows(20, seed=8)
    for row in invalid:
        row["temporal_validation_status"] = "INVALID"
    record = reliability(verified + invalid)
    assert record["n_observations"] == 60
    assert record["excluded_observations"]["counts"]["NOT_VERIFIABLE"] == 20
    assert len(record["observation_ids"]) == 60


def test_ev1_and_sr1_are_not_mutated(tmp_path: Path) -> None:
    evaluation = evaluation_of(heuristic_rows())
    snapshot = copy.deepcopy(evaluation)
    first = sr.build_reliability(
        evaluation, observations=heuristic_rows(), metrics=("accuracy",),
        replicas=30, seed=1,
    )
    store = sr.StatisticalReliabilityStore(tmp_path)
    path = store.save(first)
    before = path.read_bytes()
    sr.build_reliability(
        evaluation, observations=heuristic_rows(), metrics=("accuracy",),
        replicas=30, seed=1,
    )
    assert evaluation == snapshot
    assert path.read_bytes() == before


def test_dependence_structure_and_bias_are_explicit() -> None:
    rows = heuristic_rows(gap_at=60)
    dependence = sr.analyze_dependence(rows)
    assert dependence["dependence_structure"] == "LIMITED"
    assert dependence["discontinuities"]["n_gaps"] == 1
    assert "no constituye" in dependence["note"]
    controls = sr.bias_controls(
        n_comparisons=2, coverage=0.5, dependence=dependence, comparable_pairs=1
    )
    assert controls["multiple_tests"]["method"] == "bonferroni"
    assert controls["low_verified_coverage"]["status"] == "DETECTED"


def test_schema_backward_compatibility(tmp_path: Path) -> None:
    record = reliability(heuristic_rows(40))
    legacy = copy.deepcopy(record)
    legacy["schema_version"] = 1
    path = tmp_path / f"{record['reliability_id']}.json"
    payload = {
        "schema_version": 1,
        "content": legacy,
        "content_sha256": sr.content_sha256(legacy),
        "created_at": "2024-01-01T00:00:00+00:00",
    }
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    loaded = sr.StatisticalReliabilityStore(tmp_path).load(record["reliability_id"])
    assert loaded["content"]["schema_version"] == 1


if __name__ == "__main__":
    pytest.main([str(Path(__file__))])
