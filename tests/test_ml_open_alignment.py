from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from test_ml_feature_engineering import make_frame

from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_open_alignment as oa
from tradingai.research import ml_training as mlt
from tradingai.research.ml_training import TargetSpec, TrainingConfig


def manifest() -> Any:
    return fe.build_manifest(fe.get_profile("baseline_r1"))


def supervised(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series, dict[str, Any]]:
    config = TrainingConfig(
        dataset="synthetic", target=TargetSpec("direction", 5, 0.5),
        feature_cols=("close", "ret_1", "ema_20", "vol_rel"),
    )
    return mlt.build_supervised(frame, config)


def aligned(frame: pd.DataFrame) -> dict[str, Any]:
    X, y, metadata = supervised(frame)
    return oa.align_supervised_open(X, y, metadata["timestamps"], manifest())


def test_open_uses_previous_bar_not_current_close() -> None:
    frame = make_frame(160)
    X, y, metadata = supervised(frame)
    result = oa.align_supervised_open(X, y, metadata["timestamps"], manifest())
    assert result["status"] == "VERIFIED"
    assert result["shift_applied"] == 1
    X_open = result["X"].set_index("decision_timestamp")
    stamp = str(metadata["timestamps"][5])
    assert X_open.loc[stamp, "close"] == pytest.approx(X["close"].iloc[4])
    assert X_open.loc[stamp, "close"] != pytest.approx(X["close"].iloc[5])


def test_labels_and_timestamps_are_not_shifted() -> None:
    frame = make_frame(160)
    X, y, metadata = supervised(frame)
    result = oa.align_supervised_open(X, y, metadata["timestamps"], manifest())
    X_open = result["X"].set_index("decision_timestamp")
    assert result["y"].iloc[5] == y.iloc[5]
    stamp = str(metadata["timestamps"][5])
    assert stamp in X_open.index
    assert X_open.loc[stamp, "feature_available_at"] == str(metadata["timestamps"][4])
    assert result["labels_shifted"] is False


def test_no_double_shift() -> None:
    frame = make_frame(160)
    X, y, metadata = supervised(frame)
    first = oa.align_supervised_open(X, y, metadata["timestamps"], manifest())
    second = oa.align_supervised_open(
        first["X"], first["y"], first["X"]["decision_timestamp"].tolist(), manifest()
    )
    assert second["status"] == "VERIFIED"
    assert second["shift_applied"] == 0
    assert second["already_aligned"] is True
    np.testing.assert_array_equal(
        first["X"]["close"].to_numpy(), second["X"]["close"].to_numpy()
    )


def test_unknown_availability_is_not_verifiable() -> None:
    frame = make_frame(160)
    X, y, metadata = supervised(frame)
    from dataclasses import replace

    bad = replace(manifest(), definitions=(
        replace(manifest().definitions[0], availability="UNKNOWN"),
    ))
    result = oa.align_supervised_open(X, y, metadata["timestamps"], bad)
    assert result["status"] == "NOT_VERIFIABLE"


def test_regime_requires_causal_evidence() -> None:
    from dataclasses import replace

    frame = make_frame(160)
    X, y, metadata = supervised(frame)
    with_regime = replace(
        manifest(), definitions=(
            *manifest().definitions,
            replace(manifest().definitions[0], name="regime", category="regime"),
        )
    )
    X_regime = X.copy()
    X_regime["regime"] = X["close"].to_numpy()
    result = oa.align_supervised_open(X_regime, y, metadata["timestamps"], with_regime)
    assert result["availability"]["regime"]["status"] == "NOT_VERIFIABLE"


def test_future_data_does_not_change_past_features() -> None:
    frame = make_frame(200)
    cut = 120
    modified = frame.copy()
    modified.loc[modified.index >= cut, ["open", "high", "low", "close", "volume"]] = 999.0
    before = aligned(frame)
    after = aligned(modified)
    left = before["X"].set_index("decision_timestamp")["close"]
    right = after["X"].set_index("decision_timestamp")["close"]
    common = [value for value in left.index if value <= str(frame["timestamp"].iloc[cut - 1])]
    assert common
    np.testing.assert_allclose(left.loc[common].to_numpy(), right.loc[common].to_numpy())


def test_past_data_can_change_later_features() -> None:
    frame = make_frame(200)
    cut = 100
    modified = frame.copy()
    new_close = modified.loc[cut, "close"] * 3
    modified.loc[cut, "close"] = new_close
    modified.loc[cut, "open"] = new_close
    modified.loc[cut, "high"] = new_close + 0.1
    modified.loc[cut, "low"] = new_close - 0.1
    before = aligned(frame)
    after = aligned(modified)
    stamp = str(frame["timestamp"].iloc[cut + 1])
    assert stamp in before["X"]["decision_timestamp"].tolist()
    left = before["X"].set_index("decision_timestamp").loc[stamp, "ret_1"]
    right = after["X"].set_index("decision_timestamp").loc[stamp, "ret_1"]
    assert left != pytest.approx(right)


def test_derived_contract_and_identity() -> None:
    frame = make_frame(160)
    _X, _y, metadata = supervised(frame)
    policy = oa.derive_alignment_policy(manifest(), metadata["timestamps"])
    assert policy["status"] == "VERIFIED"
    assert policy["shift_bars"] == 1
    assert policy["alignment_hash"]
    assert oa.alignment_identity() == oa.alignment_identity()
    assert oa.alignment_identity()["shifts_labels"] is False


def test_cclose_semantics_unchanged() -> None:
    frame = make_frame(160)
    config = TrainingConfig(
        dataset="synthetic", target=TargetSpec("direction", 5, 0.5),
        feature_cols=("close", "ret_1", "ema_20", "vol_rel"),
    )
    X_close, _y_close, metadata = mlt.build_supervised(frame, config)
    position = int(metadata["positions"][5])
    assert X_close["close"].iloc[5] == pytest.approx(frame["close"].iloc[position])
    assert X_close["close"].iloc[5] != pytest.approx(frame["close"].iloc[position - 1])


def test_warmup_and_nan_preserved() -> None:
    frame = make_frame(160)
    result = aligned(frame)
    assert result["n_dropped"] >= 1
    assert result["X"]["close"].isna().sum() == 0


def test_no_training_or_prediction(monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("fit/predict must not run")

    monkeypatch.setattr(LogisticRegression, "fit", forbidden)
    monkeypatch.setattr(LogisticRegression, "predict", forbidden)
    assert aligned(make_frame(160))["status"] == "VERIFIED"


def test_input_not_mutated() -> None:
    frame = make_frame(160)
    snapshot = frame.copy()
    aligned(frame)
    assert frame.equals(snapshot)


def test_invalid_instant_rejected_by_preflight(tmp_path: Path) -> None:
    from test_ml_feature_candidate_training import chain, training_config

    from tradingai.research import ml_feature_candidate_preflight as pfp

    data = chain(tmp_path)
    result = pfp.run_preflight(
        data["fc1"]["validation_id"], data["clean"], training_config(data),
        fc1_store=data["fc_store"], fs1_store=data["fs_store"],
        fb1_store=data["fb_store"], pv1_store=data["pv_store"],
        manifest=data["built"].manifest, decision_instant="SOMETIME",
    )
    assert result["status"] == "NOT_VERIFIABLE"
