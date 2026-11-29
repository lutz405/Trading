import copy
import json
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from test_ml_feature_engineering import make_frame

from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_engineering as fe


def built(profile: str = "baseline_r1", n: int = 200) -> fe.FeatureEngineeringResult:
    return fe.build_profile_frame(make_frame(n), profile)


def diagnostics(profile: str = "momentum_r1", **kwargs: Any) -> dict[str, Any]:
    return fd.build_diagnostics(built(profile), dataset_hash="d" * 64, **kwargs)


def test_descriptive_formulas() -> None:
    series = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0, np.nan, np.inf])
    result = fd.describe_feature(series)
    assert result["n_total"] == 7
    assert result["n_valid"] == 5
    assert result["n_nan"] == 1
    assert result["n_inf"] == 1
    assert result["coverage"] == pytest.approx(5 / 7)
    assert result["mean"] == pytest.approx(3.0)
    assert result["std"] == pytest.approx(np.sqrt(2.0))
    assert result["median"] == pytest.approx(3.0)
    assert result["variance"] == pytest.approx(2.0)
    assert result["n_unique"] == 5
    assert result["p5"] == pytest.approx(1.2)
    assert result["p95"] == pytest.approx(4.8)
    assert result["status"] == fd.INSUFFICIENT_DATA


def test_nan_and_infinite_are_not_replaced() -> None:
    frame = make_frame(60)
    frame.loc[3, "close"] = np.nan
    frame.loc[4, "close"] = np.inf
    with pytest.raises(fe.FeatureEngineeringError):
        fe.build_profile_frame(frame, "baseline_r1")
    series = pd.Series([1.0, np.nan, np.inf, 2.0])
    result = fd.describe_feature(series)
    assert result["n_nan"] == 1
    assert result["n_inf"] == 1
    assert result["n_valid"] == 2


def test_constant_column() -> None:
    result = fd.describe_feature(pd.Series([1.0] * 40))
    assert result["near_zero_variance"] is True
    assert result["status"] == fd.WARNING
    assert result["variance"] == 0.0


def test_correlations_with_missing_data() -> None:
    frame = pd.DataFrame({
        "left": [1.0, 2.0, 3.0, np.nan, 5.0, 6.0],
        "right": [1.0, 4.0, 9.0, 16.0, 25.0, np.nan],
        "flat": [1.0] * 6,
    })
    result = fd.correlation_diagnostics(frame, ["left", "right", "flat"])
    pair = next(item for item in result["pairs"] if {item["left"], item["right"]} == {"left", "right"})
    assert pair["n_valid"] == 4
    assert pair["pearson"] is not None
    flat_pair = next(item for item in result["pairs"] if "flat" in (item["left"], item["right"]))
    if flat_pair["left"] != flat_pair["right"]:
        assert flat_pair["status"] == fd.INSUFFICIENT_DATA


def test_strictly_chronological_segmentation() -> None:
    stamps = pd.date_range("2024-01-01", periods=40, freq="min", tz="UTC")
    result = fd.chronological_segments(stamps, n_segments=4)
    assert result["status"] == fd.VALID
    segments = result["segments"]
    assert [item["label"] for item in segments] == [
        "segment_01", "segment_02", "segment_03", "segment_04",
    ]
    for before, after in pairwise(segments):
        assert before["end"] == after["start"]
        assert before["start"] < before["end"]
    shuffled = list(stamps)
    shuffled[3], shuffled[4] = shuffled[4], shuffled[3]
    assert fd.chronological_segments(shuffled)["status"] == fd.NOT_VERIFIABLE
    duplicated = list(stamps)
    duplicated[5] = duplicated[4]
    assert fd.chronological_segments(duplicated)["status"] == fd.NOT_VERIFIABLE


def test_deterministic_diagnostics() -> None:
    first = diagnostics()
    second = diagnostics()
    assert first["diagnostics_id"] == second["diagnostics_id"]
    assert first["result_sha256"] == second["result_sha256"]
    assert first["per_feature"] == second["per_feature"]
    assert first["drift"] == second["drift"]


def test_psi_identical_distributions() -> None:
    rng = np.random.default_rng(1)
    series = pd.Series(rng.normal(0, 1, 400))
    result = fd.population_stability_index(series, series.copy())
    assert result["status"] == fd.VALID
    assert result["psi"] == pytest.approx(0.0, abs=1e-9)


def test_psi_different_distributions() -> None:
    rng = np.random.default_rng(2)
    base = pd.Series(rng.normal(0, 1, 400))
    current = pd.Series(rng.normal(5, 1, 400))
    result = fd.population_stability_index(base, current)
    assert result["status"] == fd.VALID
    assert result["psi"] > 0.25
    constant = fd.population_stability_index(pd.Series([1.0] * 50), pd.Series([2.0] * 50))
    assert constant["status"] == fd.NOT_AVAILABLE


def test_insufficient_samples_are_explicit() -> None:
    tiny = fd.describe_feature(pd.Series([1.0, 2.0]))
    assert tiny["status"] == fd.INSUFFICIENT_DATA
    psi = fd.population_stability_index(pd.Series([1.0] * 5), pd.Series([2.0] * 5))
    assert psi["status"] == fd.INSUFFICIENT_DATA
    segments = fd.chronological_segments(
        pd.date_range("2024-01-01", periods=5, freq="min", tz="UTC"), n_segments=4
    )
    assert segments["status"] == fd.INSUFFICIENT_DATA


def test_regime_requires_verifiable_provenance() -> None:
    result = built("baseline_r1")
    frame = result.frame
    labels = pd.Series(["range"] * len(frame), index=frame.index)
    available = {int(position): frame["timestamp"].iloc[position] for position in frame.index}
    missing_source = fd.regime_diagnostics(frame, result.manifest.names,
                                           regime_labels=labels,
                                           regime_available_at=available)
    assert missing_source["status"] == fd.NOT_VERIFIABLE
    future = {
        int(position): str(pd.Timestamp(str(value)) + pd.Timedelta(minutes=5))
        for position, value in enumerate(frame["timestamp"])
    }
    future_label = fd.regime_diagnostics(
        frame, result.manifest.names, regime_labels=labels,
        regime_available_at=future, regime_source_identity="src",
    )
    assert future_label["status"] == fd.NOT_VERIFIABLE
    open_same_bar = fd.regime_diagnostics(
        frame, result.manifest.names, regime_labels=labels,
        regime_available_at=available, regime_source_identity="src",
        decision_instant="OPEN",
    )
    assert open_same_bar["status"] == fd.NOT_VERIFIABLE
    valid = fd.regime_diagnostics(
        frame, result.manifest.names, regime_labels=labels,
        regime_available_at=available, regime_source_identity="src",
    )
    assert valid["status"] == fd.VALID
    assert "range" in valid["by_regime"]


def test_hash_reproducibility() -> None:
    record = diagnostics()
    rest = {key: value for key, value in record.items() if key != "result_sha256"}
    assert record["result_sha256"] == fd.content_sha256(rest)


def test_persistence_without_overwrite(tmp_path: Path) -> None:
    record = diagnostics()
    store = fd.FeatureDiagnosticsStore(tmp_path)
    path = store.save(record)
    assert store.list_records() == [record["diagnostics_id"]]
    with pytest.raises(fd.DuplicateDiagnosticsError):
        store.save(record)
    assert not list(tmp_path.glob(".tmp_fd1_*"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["n_observations"] = -1
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(fd.CorruptDiagnosticsError):
        store.load(record["diagnostics_id"])


def test_input_frame_is_not_mutated() -> None:
    frame = make_frame()
    snapshot = copy.deepcopy(frame)
    fe.build_profile_frame(frame, "combined_r1")
    fd.build_diagnostics(built("combined_r1"))
    pd.testing.assert_frame_equal(frame, snapshot)


def test_no_training_or_prediction(monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training must not run")

    monkeypatch.setattr(LogisticRegression, "fit", forbidden)
    monkeypatch.setattr(LogisticRegression, "predict", forbidden)
    record = diagnostics()
    assert record["diagnostics_id"].startswith("FD1-")


def test_all_seven_profiles_are_supported() -> None:
    assert set(fe.PROFILES) == {
        "baseline_r1", "momentum_r1", "volatility_r1", "candle_structure_r1",
        "volume_r1", "trend_r1", "combined_r1",
    }
    for profile in fe.PROFILES:
        record = fd.build_diagnostics(built(profile, 120), profile_id=profile)
        assert record["profile_id"] == profile
        assert record["quality"]
        assert record["stability"]["status"] == fd.VALID
        assert record["drift"]["status"] == fd.VALID


def test_identity_is_stable() -> None:
    assert fd.feature_diagnostics_identity() == fd.feature_diagnostics_identity()
