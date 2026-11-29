import hashlib
from pathlib import Path
from typing import Any

import numpy as np
from streamlit.testing.v1 import AppTest

from tradingai.research import ml_feature_scale_normalization_research as sn

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
EXPECTED_DATASET_HASH = "0e09c97c8be3a3ddca840aebd9069d046b20f2741fa0d91cffe14fdfa60421eb"
PARQUETS = (
    Path("data/raw/BTC_USDT_1m.parquet"),
    Path("data/raw/BTC_USDT_5m.parquet"),
)


def _hashes() -> tuple[str, ...]:
    return tuple(hashlib.sha256(path.read_bytes()).hexdigest() for path in PARQUETS)


def test_train_only_isolation_and_dataset_identity() -> None:
    ctx = sn.load_scale_context(expected_dataset_hash=EXPECTED_DATASET_HASH)
    assert ctx["status"] == sn.STATUS_OBSERVED
    assert ctx["isolation_status"] == sn.STATUS_OBSERVED
    assert ctx["failed_checks"] == []
    assert ctx["dataset_hash"] == EXPECTED_DATASET_HASH
    frame = ctx["train_frame"]
    assert len(frame) == 4315
    boundaries = ctx["artifacts"]["PV1"]["reconstructed"]["boundaries"]
    assert max(ctx["positions"]) < boundaries["train_end_position"]
    assert all(p < boundaries["validation_start_position"] for p in ctx["positions"])


def test_failed_isolation_stops_analysis() -> None:
    bundle = sn.build_scale_normalization_investigation(
        expected_dataset_hash="f" * 64
    )
    assert bundle["status"] == sn.STATUS_NOT_VERIFIABLE
    assert "transformations" not in bundle
    empty = sn.build_scale_normalization_investigation(
        root=Path("data/research/feature_diagnostics").resolve().parent / "__absent__"
    )
    assert empty["status"] == sn.STATUS_NOT_VERIFIABLE
    assert sn.scale_comparison({"status": sn.STATUS_NOT_VERIFIABLE}) == {
        "status": sn.STATUS_NOT_VERIFIABLE, "levels": {}, "transformations": {}
    }


def test_formulas_units_dependencies_and_availability() -> None:
    inventory = sn.transformation_inventory(sn.load_scale_context())
    assert inventory["status"] == sn.STATUS_OBSERVED
    assert len(inventory["transformations"]) == 8
    for item in inventory["transformations"].values():
        assert item["status"] == sn.STATUS_OBSERVED
        assert item["formula"]
        assert item["units"] == "adimensional (ratio)"
        assert item["sources"]
        assert item["lookback"] >= 1
        assert set(item["availability"]) == {"CLOSE", "OPEN"}
        assert item["causal"] is True
        assert item["open_close_safe"] is True
        assert item["problem"] and item["preserves"] and item["loses"]
        assert item["warmup"]


def test_transformations_are_causal_without_lookahead() -> None:
    ctx = sn.load_scale_context()
    frame = ctx["train_frame"]
    k = 900
    for name in sorted(sn.TRANSFORMATIONS):
        full = sn._compute(name, frame)
        truncated = sn._compute(name, frame.iloc[:k])
        np.testing.assert_allclose(
            full.iloc[:k].to_numpy(dtype=float),
            truncated.to_numpy(dtype=float),
            equal_nan=True,
        )


def test_nan_and_infinite_handling() -> None:
    ctx = sn.load_scale_context()
    frame = ctx["train_frame"].copy()
    frame.loc[frame.index[10], "sma_20"] = np.nan
    frame.loc[frame.index[11], "ema_20"] = np.inf
    frame.loc[frame.index[12], "close"] = np.inf
    for name in sorted(sn.TRANSFORMATIONS):
        values = sn._compute(name, frame)
        assert len(values) == len(frame)
        assert not np.all(np.isfinite(values.to_numpy(dtype=float)))
    finite = sn._finite_values(sn._compute("close_rel_sma20", frame))
    assert len(finite) < len(frame)


def test_drift_classification_without_psi_only_decisions() -> None:
    comparison = sn.scale_comparison(sn.load_scale_context())
    assert comparison["status"] == sn.STATUS_OBSERVED
    assert comparison["partition"] == "train"
    classes = comparison["classifications"]
    assert sn.MIXED_DRIFT in classes
    assert sn.SCALE_DRIVEN_DRIFT in classes
    assert sum(classes.values()) == len(sn.LEVEL_FEATURES)
    assert comparison["levels"]["vol_mean"]["classification"] == sn.SCALE_DRIVEN_DRIFT
    allowed = {
        sn.SCALE_DRIVEN_DRIFT, sn.RELATIVE_BEHAVIOR_DRIFT, sn.MIXED_DRIFT,
        sn.NO_MATERIAL_DRIFT, sn.INSUFFICIENT_EVIDENCE,
    }
    assert all(item["classification"] in allowed for item in comparison["levels"].values())
    # A moderate PSI alone must not be sufficient to flag a change.
    spread = comparison["levels"]["sma_20"]["transformations"]
    ema_change = next(
        item for item in spread
        if item["transformation"] == "ema_sma_spread_rel"
    )["transformed_drift"]["changes"][0]
    assert "psi_warning" in ema_change["reasons"]
    assert ema_change["status"] == "VALID"


def test_normalized_variants_are_hypotheses() -> None:
    ctx = sn.load_scale_context()
    result = sn.normalized_proposal_variants(ctx)
    assert result["status"] == sn.STATUS_OBSERVED
    assert sorted(result["variants"]) == ["balanced", "diversified", "minimal"]
    for variant in result["variants"].values():
        assert variant["kind"] == "RESEARCH_HYPOTHESIS_NOT_AUTHORIZED_CANDIDATE"
        assert variant["coverage_status"] == sn.STATUS_OBSERVED
        assert variant["joint_coverage"] > 0.9
        assert len(variant["normalized_features"]) == len(variant["original_features"])
        assert len(set(variant["normalized_features"])) == len(variant["normalized_features"])
        assert variant["limitations"]


def test_bundle_is_deterministic() -> None:
    first = sn.build_scale_normalization_investigation(
        expected_dataset_hash=EXPECTED_DATASET_HASH
    )
    second = sn.build_scale_normalization_investigation(
        expected_dataset_hash=EXPECTED_DATASET_HASH
    )
    assert first["bundle_sha256"] == second["bundle_sha256"]
    assert first["status"] == sn.STATUS_OBSERVED


def test_training_entry_points_cannot_be_invoked(monkeypatch: Any) -> None:
    from tradingai.research import ml_training as mlt

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training called during descriptive research")

    monkeypatch.setattr(mlt, "train_with_validated_candidate", forbidden)
    monkeypatch.setattr(mlt, "_train_internal", forbidden)
    assert sn.build_scale_normalization_investigation()["status"] == sn.STATUS_OBSERVED


def test_parquet_hashes_unchanged() -> None:
    before = _hashes()
    sn.build_scale_normalization_investigation()
    assert _hashes() == before


def test_dashboard_section_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=120).run()
    at.radio[0].set_value("ML Feature Scale Normalization").run()
    assert not at.exception
    assert list(tmp_path.glob("feature_*/*.json")) == []
