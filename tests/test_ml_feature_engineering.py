import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from tradingai.features.engineering import build_features
from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_training as mlt
from tradingai.research.ml_training import TargetSpec, TrainingConfig

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
BASELINE_FEATURES = (
    "close", "ret_1", "log_ret_1", "sma_20", "ema_20", "rsi_14",
    "macd", "macd_signal", "macd_hist", "atr_14", "bb_upper", "bb_mid",
    "bb_lower", "adx_14", "vwap", "vol_mean", "vol_rel", "vol_pct_change",
    "vol_zscore", "vol_anomaly", "high_low_range", "close_open_diff",
)


def make_frame(n: int = 200, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(rng.normal(0.0, 0.3, n))
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": close + rng.normal(0, 0.05, n),
        "high": close + np.abs(rng.normal(0, 0.15, n)),
        "low": close - np.abs(rng.normal(0, 0.15, n)),
        "close": close,
        "volume": rng.uniform(1.0, 5.0, n),
    })


def frame_config(profile: str | None, features: tuple[str, ...]) -> TrainingConfig:
    return TrainingConfig(
        dataset="synthetic", target=TargetSpec("direction", 5, 0.5),
        model="logistic", feature_cols=features, feature_profile=profile,
    )


def test_returns_formulas() -> None:
    result = fe.build_profile_frame(make_frame(), "momentum_r1")
    frame = result.frame
    expected = np.log(frame["close"] / frame["close"].shift(3))
    pd.testing.assert_series_equal(
        frame["log_ret_3"], expected, check_names=False, rtol=1e-10
    )
    expected_momentum = frame["close"] / frame["close"].shift(6) - 1.0
    pd.testing.assert_series_equal(
        frame["momentum_6"], expected_momentum, check_names=False, rtol=1e-10
    )
    pd.testing.assert_series_equal(
        frame["momentum_change_6"], frame["momentum_6"].diff(1),
        check_names=False, rtol=1e-10,
    )


def test_volatility_formulas() -> None:
    frame = fe.build_profile_frame(make_frame(), "volatility_r1").frame
    expected = frame["log_ret_1"].rolling(12, min_periods=12).std(ddof=0)
    pd.testing.assert_series_equal(
        frame["realized_vol_12"], expected, check_names=False, rtol=1e-10
    )
    assert frame["realized_vol_6"].isna().sum() == 6
    assert frame["realized_vol_48"].isna().sum() == 48
    assert (frame["realized_vol_12"].dropna() >= 0).all()


def test_candle_structure_formulas() -> None:
    frame = fe.build_profile_frame(make_frame(), "candle_structure_r1").frame
    body = (frame["close"] - frame["open"]).abs() / frame["close"]
    pd.testing.assert_series_equal(
        frame["candle_body_rel"], body, check_names=False, rtol=1e-10
    )
    expected_position = (frame["close"] - frame["low"]) / (frame["high"] - frame["low"])
    pd.testing.assert_series_equal(
        frame["close_position"], expected_position, check_names=False, rtol=1e-10
    )
    assert frame["candle_range"].dropna().ge(0).all()


def test_volume_formulas_and_absence() -> None:
    frame = fe.build_profile_frame(make_frame(), "volume_r1").frame
    assert "volume_trend_12" in frame.columns
    assert "volume_return_corr_12" in frame.columns
    no_volume = make_frame().drop(columns=["volume"])
    with pytest.raises(fe.IncompleteProfileError):
        fe.build_profile_frame(no_volume, "volume_r1")
    zero_volume = make_frame()
    zero_volume["volume"] = 0.0
    result = fe.build_profile_frame(zero_volume, "volume_r1")
    assert result.diagnostics["skipped_features"]


def test_trend_formulas() -> None:
    frame = fe.build_profile_frame(make_frame(), "trend_r1").frame
    expected = frame["close"] / frame["sma_20"] - 1.0
    pd.testing.assert_series_equal(
        frame["dist_to_sma_20"], expected, check_names=False, rtol=1e-10
    )
    assert "sma_slope_48" in frame.columns
    assert "trend_strength" in frame.columns
    assert np.isfinite(frame["sma_spread"].dropna().to_numpy()).all()


def test_insufficient_window_is_nan_not_estimated() -> None:
    frame = fe.build_profile_frame(make_frame(20), "volatility_r1").frame
    assert frame["realized_vol_48"].isna().all()


def test_nan_and_infinite_handling() -> None:
    frame = make_frame()
    frame.loc[10, "high"] = frame.loc[10, "low"]
    result = fe.build_profile_frame(frame, "candle_structure_r1")
    values = result.frame[list(result.manifest.names)].to_numpy(dtype=float, na_value=np.nan)
    assert not np.isinf(values).any()
    frame.loc[5, "volume"] = np.inf
    with pytest.raises(fe.FeatureEngineeringError):
        fe.build_profile_frame(frame, "baseline_r1")


def test_timestamp_validation() -> None:
    duplicated = make_frame()
    duplicated.loc[5, "timestamp"] = duplicated.loc[4, "timestamp"]
    with pytest.raises(fe.FeatureEngineeringError, match="duplicate"):
        fe.build_profile_frame(duplicated, "baseline_r1")
    unordered = make_frame()
    unordered = unordered.iloc[::-1].reset_index(drop=True)
    with pytest.raises(fe.FeatureEngineeringError, match="ordered"):
        fe.build_profile_frame(unordered, "baseline_r1")


def test_future_data_cannot_change_past_features() -> None:
    original = make_frame(220)
    before = fe.build_profile_frame(original, "combined_r1")
    mutated = original.copy()
    cut = 120
    mutated.loc[mutated.index >= cut, ["open", "high", "low", "close", "volume"]] = 999.0
    after = fe.build_profile_frame(mutated, "combined_r1")
    features = [name for name in before.manifest.names if name in before.frame.columns]
    pd.testing.assert_frame_equal(
        before.frame.loc[: cut - 1, features],
        after.frame.loc[: cut - 1, features],
        check_names=False, check_dtype=False,
    )


def test_open_close_availability() -> None:
    frame = make_frame()
    close_result = fe.build_profile_frame(frame, "momentum_r1", decision_instant="CLOSE")
    open_result = fe.build_profile_frame(frame, "momentum_r1", decision_instant="OPEN")
    assert close_result.availability["features"]["log_ret_3"]["status"] == "VERIFIED"
    assert open_result.availability["features"]["log_ret_3"]["status"] == "NOT_VERIFIABLE"
    pd.testing.assert_series_equal(
        open_result.frame["log_ret_3"],
        close_result.frame["log_ret_3"].shift(1),
        check_names=False,
    )


def test_temporal_contract_validation_is_consumer_side() -> None:
    manifest = fe.build_manifest(fe.get_profile("baseline_r1"))
    valid = fe.validate_with_temporal_contract(
        manifest, {"temporal_validation_status": "VERIFIED",
                   "feature_provenance_status": "VERIFIED"}
    )
    assert valid["status"] == "VERIFIED"
    invalid = fe.validate_with_temporal_contract(
        manifest, {"temporal_validation_status": "INVALID"}
    )
    assert invalid["status"] == "INVALID"


def test_manifest_stability_and_deterministic_reconstruction() -> None:
    first = fe.build_profile_frame(make_frame(), "combined_r1")
    second = fe.build_profile_frame(make_frame(), "combined_r1")
    assert first.manifest.manifest_hash == second.manifest.manifest_hash
    assert first.manifest.code_identity_hash == second.manifest.code_identity_hash
    pd.testing.assert_frame_equal(first.frame, second.frame)
    assert len({fe.build_manifest(fe.get_profile(name)).manifest_hash
                for name in fe.PROFILES}) == len(fe.PROFILES)


def test_baseline_compatibility() -> None:
    frame = make_frame()
    result = fe.build_profile_frame(frame, "baseline_r1")
    expected = build_features(frame)
    pd.testing.assert_frame_equal(
        result.frame[list(BASELINE_FEATURES)], expected[list(BASELINE_FEATURES)],
        check_dtype=False,
    )
    assert result.diagnostics["index_preserved"] is True
    assert result.diagnostics["timestamps_preserved"] is True


def test_input_frame_is_not_mutated() -> None:
    frame = make_frame()
    snapshot = copy.deepcopy(frame)
    fe.build_profile_frame(frame, "combined_r1")
    pd.testing.assert_frame_equal(frame, snapshot)


def test_optional_training_integration_without_fitting() -> None:
    frame = make_frame()
    legacy = frame_config(None, ("close", "ret_1"))
    profile_config = frame_config("momentum_r1", ("close", "log_ret_3", "momentum_6"))
    legacy_hashes = mlt.derivation_hashes(legacy)
    profile_hashes = mlt.derivation_hashes(profile_config)
    expected_legacy = mlt.content_sha256(["close", "ret_1"])
    assert legacy_hashes["feature_config_hash"] == expected_legacy
    assert profile_hashes["feature_config_hash"] == \
        fe.build_manifest(fe.get_profile("momentum_r1")).manifest_hash
    assert "feature_profile" not in legacy.to_dict()
    assert profile_config.to_dict()["feature_profile"] == "momentum_r1"
    X, y, _ = mlt.build_supervised(frame, profile_config)
    assert {"close", "log_ret_3", "momentum_6"} <= set(X.columns)
    assert len(X) == len(y)


def test_manifest_persistence(tmp_path: Path) -> None:
    manifest = fe.build_manifest(fe.get_profile("baseline_r1"))
    store = fe.FeatureManifestStore(tmp_path)
    path = store.save(manifest)
    assert len(store.list_manifests()) == 1
    with pytest.raises(fe.DuplicateManifestError):
        store.save(manifest)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["version"] = "altered"
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with pytest.raises(fe.CorruptManifestError):
        store.load(path.stem)


def test_dashboard_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Feature Engineering").run()
    assert not at.exception
    assert list((tmp_path / "feature_manifests").glob("FM1-*.json")) == []
