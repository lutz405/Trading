from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from test_ml_feature_engineering import make_frame

from tradingai.research import ml_feature_availability_verification as av
from tradingai.research import ml_feature_engineering as fe


def manifest() -> Any:
    return fe.build_manifest(fe.get_profile("baseline_r1"))


def stamps(n: int = 40) -> list[str]:
    return [
        value.isoformat()
        for value in pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC")
    ]


def declared(values: list[str]) -> dict[str, str]:
    return {name: values[index % len(values)] for index, name in enumerate(manifest().names)}


def verify(values: list[str], **kwargs: Any) -> dict[str, Any]:
    all_stamps = stamps(max(40, len(values) + 2))
    params: dict[str, Any] = {
        "timestamps": all_stamps,
        "decision_timestamps": [all_stamps[-1]] * len(all_stamps),
        "source_timestamp_semantics": "OPEN",
        "decision_instant": "OPEN",
        "manifest_available_at": declared(values),
    }
    params.update(kwargs)
    return av.verify_feature_availability(manifest(), **params)


def test_open_timestamp_semantics_documented() -> None:
    all_stamps = stamps()
    result = verify([all_stamps[-2]])
    assert result["status"] == av.VERIFIED
    feature = result["features"]["close"]
    assert feature["source_timestamp_semantics"] == "OPEN"
    assert feature["source_observation_timestamp"] == all_stamps[-2]
    assert pd.Timestamp(feature["feature_available_at"]) == pd.Timestamp(all_stamps[-1])
    assert feature["decision_timestamp"] == all_stamps[-1]


def test_close_timestamp_semantics() -> None:
    all_stamps = stamps()
    result = verify(
        [all_stamps[-2]], source_timestamp_semantics="CLOSE",
        decision_timestamps=[all_stamps[-1]] * len(all_stamps),
    )
    assert result["status"] == av.VERIFIED
    feature = result["features"]["close"]
    assert feature["feature_available_at"] == all_stamps[-2]


def test_previous_bar_not_yet_available_is_invalid() -> None:
    all_stamps = stamps()
    result = verify([all_stamps[-1]])
    assert result["status"] == av.INVALID
    assert "después de la decisión" in result["features"]["close"]["verification_reason"]


def test_unknown_semantics_is_not_verifiable() -> None:
    result = verify([stamps()[-2]], source_timestamp_semantics="SOMETIME")
    assert result["status"] == av.NOT_VERIFIABLE


def test_missing_or_partial_shift_detected() -> None:
    all_stamps = stamps()
    result = verify([all_stamps[-2], all_stamps[-1]])
    assert result["status"] == av.INVALID
    partial = result["manifest_vs_matrix"]
    assert partial["n_manifest"] == partial["n_matrix"]


def test_gaps_and_irregular_cadence() -> None:
    all_stamps = stamps()
    irregular = list(all_stamps)
    irregular[-2] = pd.Timestamp(irregular[-2]) + pd.Timedelta(seconds=35)
    irregular[-1] = (pd.Timestamp(irregular[-2]) + pd.Timedelta(minutes=1)).isoformat()
    result = av.verify_feature_availability(
        manifest(),
        timestamps=irregular, decision_timestamps=[irregular[-1]] * len(irregular),
        source_timestamp_semantics="OPEN", decision_instant="OPEN",
        manifest_available_at=declared([all_stamps[-2]]),
    )
    assert result["timestamps"]["status"] in (av.VERIFIED_WITH_WARNINGS, av.INVALID)


def test_duplicate_and_unordered_timestamps() -> None:
    all_stamps = stamps()
    duplicated = list(all_stamps)
    duplicated[-2] = duplicated[-3]
    result = av.verify_feature_availability(
        manifest(), timestamps=duplicated, decision_timestamps=[duplicated[-1]] * len(duplicated),
        source_timestamp_semantics="OPEN",
        manifest_available_at=declared([all_stamps[-2]]),
    )
    assert result["status"] == av.INVALID
    unordered = list(reversed(all_stamps))
    result = av.verify_feature_availability(
        manifest(), timestamps=unordered, decision_timestamps=[unordered[-1]] * len(unordered),
        source_timestamp_semantics="OPEN",
        manifest_available_at=declared([all_stamps[-2]]),
    )
    assert result["status"] == av.INVALID


def test_regime_requires_causal_provenance() -> None:
    from dataclasses import replace

    base = manifest().definitions[0]
    with_regime = fe.FeatureManifest(
        feature_set="regime", version="1",
        definitions=(replace(base, name="regime", category="regime"),),
        code_identity_hash="c", manifest_hash="m",
    )
    all_stamps = stamps()
    result = av.verify_feature_availability(
        with_regime, timestamps=all_stamps, decision_timestamps=[all_stamps[-1]] * len(all_stamps),
        source_timestamp_semantics="OPEN", decision_instant="OPEN",
        manifest_available_at={"regime": all_stamps[-2]},
    )
    assert result["status"] == av.NOT_VERIFIABLE
    assert result["features"]["regime"]["availability_status"] == av.NOT_VERIFIABLE


def test_manifest_matrix_inconsistency_is_not_verifiable() -> None:
    all_stamps = stamps()
    result = av.verify_feature_availability(
        manifest(), timestamps=all_stamps, decision_timestamps=[all_stamps[-1]] * len(all_stamps),
        source_timestamp_semantics="OPEN",
        manifest_available_at={"close": all_stamps[-2]},
    )
    assert result["manifest_vs_matrix"]["status"] == av.NOT_VERIFIABLE


def test_close_historical_behaviour() -> None:
    frame = make_frame(120)
    all_stamps = [value.isoformat() for value in frame["timestamp"]]
    result = av.verify_feature_availability(
        manifest(), timestamps=all_stamps, decision_timestamps=[all_stamps[-1]] * len(all_stamps),
        source_timestamp_semantics="CLOSE", decision_instant="CLOSE",
        manifest_available_at=declared([all_stamps[-1]]),
    )
    assert result["status"] == av.VERIFIED
    assert result["features"]["close"]["feature_available_at"] == all_stamps[-1]


def test_future_data_does_not_affect_past_availability() -> None:
    from tradingai.research import ml_open_alignment as oa
    from tradingai.research import ml_training as mlt
    from tradingai.research.ml_training import TargetSpec, TrainingConfig

    frame = make_frame(200)
    config = TrainingConfig(
        dataset="synthetic", target=TargetSpec("direction", 5, 0.5),
        feature_cols=("close", "ret_1"),
    )
    X, y, metadata = mlt.build_supervised(frame, config)
    before = oa.align_supervised_open(X, y, metadata["timestamps"], manifest())
    modified = frame.copy()
    modified.loc[modified.index >= 120, ["open", "high", "low", "close", "volume"]] = 500.0
    X2, y2, metadata2 = mlt.build_supervised(modified, config)
    after = oa.align_supervised_open(X2, y2, metadata2["timestamps"], manifest())
    left = before["X"].set_index("decision_timestamp")["close"]
    right = after["X"].set_index("decision_timestamp")["close"]
    past = [value for value in left.index if value <= str(frame["timestamp"].iloc[119])]
    assert past
    pd.testing.assert_series_equal(left.loc[past], right.loc[past], check_names=False)


def test_determinism_and_hash(tmp_path: Path) -> None:
    first = av.finalize_result(verify([stamps()[-2]]))
    second = av.finalize_result(verify([stamps()[-2]]))
    assert first["verification_id"] == second["verification_id"]
    assert first["result_sha256"] == second["result_sha256"]
    rest = {key: value for key, value in first.items() if key != "result_sha256"}
    assert first["result_sha256"] == av.content_sha256(rest)
    store = av.FeatureAvailabilityStore(tmp_path)
    store.save(first)
    assert store.list_records() == [first["verification_id"]]
    with pytest.raises(av.DuplicateAvailabilityError):
        store.save(first)


def test_no_training_or_prediction(monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("fit/predict must not run")

    monkeypatch.setattr(LogisticRegression, "fit", forbidden)
    monkeypatch.setattr(LogisticRegression, "predict", forbidden)
    assert verify([stamps()[-2]])["status"] == av.VERIFIED


def test_identity_is_stable() -> None:
    assert av.availability_identity() == av.availability_identity()
