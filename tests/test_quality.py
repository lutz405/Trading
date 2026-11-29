import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from tradingai.dashboard import service
from tradingai.data import quality as q
from tradingai.research import intelligence as intel
from tradingai.research.runner import _data_hash

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def make_df(n: int = 300, start: str = "2024-01-01T00:00:00+00:00") -> pd.DataFrame:
    close = 100.0 + np.arange(n) * 0.2
    rng = np.random.default_rng(11)
    stamps = pd.date_range(start, periods=n, freq="min", tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": stamps,
            "open": close + rng.normal(0, 0.01, n),
            "high": close + 0.3,
            "low": close - 0.3,
            "close": close,
            "volume": rng.uniform(1, 5, n),
        }
    )


def codes(report: q.DataQualityReport) -> set[str]:
    return {issue.issue_id for issue in report.issues}


def test_valid_dataset_passes_without_arbitrary_score() -> None:
    frame = make_df()
    before = frame.copy(deep=True)
    report = q.analyze_dataset(frame, dataset="BTC_USDT_1m.parquet")
    assert report.eligibility_status == "PASS"
    assert report.research_eligible is True
    assert report.issues == ()
    assert not hasattr(report, "data_quality_score")
    assert "data_quality_score" not in report.to_dict()
    pd.testing.assert_frame_equal(frame, before)


def test_duplicate_timestamps_and_conflicts_are_localized() -> None:
    frame = make_df()
    duplicated = pd.concat([frame, frame.iloc[[10]]], ignore_index=True)
    report = q.analyze_dataset(duplicated, dataset="BTC_USDT_1m.parquet")
    assert "DQ-TEMPORAL_INTEGRITY-DUPLICATE_TIMESTAMP" in codes(report)
    assert "DQ-OHLCV_INTEGRITY-EXACT_DUPLICATE" in codes(report)
    assert report.metrics["ohlcv"]["exact_duplicates"] == 1

    conflicting = frame.copy()
    conflicting.loc[12, "close"] = 999.0
    conflicted = pd.concat([frame.iloc[[12]], conflicting.iloc[[12]]], ignore_index=True)
    report2 = q.analyze_dataset(conflicted, dataset="BTC_USDT_1m.parquet")
    assert "DQ-OHLCV_INTEGRITY-CONFLICTING_DUPLICATE" in codes(report2)
    assert report2.metrics["ohlcv"]["conflicting_duplicates"] >= 1


def test_unsorted_and_invalid_timestamps() -> None:
    frame = make_df()
    shuffled = frame.copy()
    shuffled.loc[5, "timestamp"], shuffled.loc[6, "timestamp"] = (
        shuffled.loc[6, "timestamp"], shuffled.loc[5, "timestamp"]
    )
    report = q.analyze_dataset(shuffled, dataset="BTC_USDT_1m.parquet")
    assert "DQ-TEMPORAL_INTEGRITY-UNSORTED_TIMESTAMPS" in codes(report)
    assert report.metrics["temporal"]["n_invalid"] == 0

    invalid = frame.copy()
    invalid.loc[7, "timestamp"] = pd.NaT
    report2 = q.analyze_dataset(invalid, dataset="BTC_USDT_1m.parquet")
    assert "DQ-TEMPORAL_INTEGRITY-INVALID_TIMESTAMP" in codes(report2)
    assert report2.metrics["temporal"]["n_invalid"] == 1


def test_gaps_and_expected_interruptions_are_distinguished() -> None:
    frame = make_df()
    with_gap = frame.drop(index=range(50, 55)).reset_index(drop=True)
    report = q.analyze_dataset(with_gap, dataset="BTC_USDT_1m.parquet")
    gap = next(i for i in report.issues if i.issue_id.endswith("-GAP"))
    assert gap.severity == "WARNING"
    assert gap.evidence["gaps"][0]["missing_bars"] >= 5
    assert gap.evidence["gaps"][0]["start"] is not None

    config = q.DataQualityConfig(
        expected_gaps=(("2024-01-01T00:50:00+00:00", "2024-01-01T00:54:00+00:00"),)
    )
    expected = q.analyze_dataset(with_gap, dataset="BTC_USDT_1m.parquet", config=config)
    assert "DQ-TEMPORAL_INTEGRITY-EXPECTED_GAP" in codes(expected)
    assert not any(i.issue_id.endswith("-GAP") for i in expected.issues)


def test_ohlcv_integrity_produces_critical_evidence() -> None:
    frame = make_df()
    bad = frame.copy()
    bad.loc[0, "high"] = -1.0
    bad.loc[1, "volume"] = -5.0
    bad.loc[2, "close"] = np.nan
    bad.loc[3, "low"] = np.inf
    bad.loc[4, "open"] = bad.loc[4, "high"] + 10
    report = q.analyze_dataset(bad, dataset="BTC_USDT_1m.parquet")
    assert report.eligibility_status == "BLOCKED"
    assert report.research_eligible is False
    for code in (
        "DQ-OHLCV_INTEGRITY-NON_POSITIVE_PRICE",
        "DQ-OHLCV_INTEGRITY-NEGATIVE_VOLUME",
        "DQ-OHLCV_INTEGRITY-NON_FINITE",
        "DQ-OHLCV_INTEGRITY-HIGH_BELOW_LOW",
        "DQ-OHLCV_INTEGRITY-OUT_OF_RANGE",
    ):
        assert code in codes(report)
    non_finite = next(i for i in report.issues if i.issue_id.endswith("-NON_FINITE"))
    assert any("index" in loc and "timestamp" in loc for loc in non_finite.evidence["locations"])
    assert report.blocking_reasons


def test_statistical_anomalies_are_warnings_not_corruption() -> None:
    frame = make_df()
    extreme = frame.copy()
    extreme.loc[20, ["high", "close"]] = extreme.loc[20, ["high", "close"]] * 4
    extreme.loc[21, "volume"] = extreme.loc[21, "volume"] * 50
    report = q.analyze_dataset(
        extreme, dataset="BTC_USDT_1m.parquet",
        config=q.DataQualityConfig(volume_mad_threshold=5.0),
    )
    assert "DQ-STATISTICAL-EXTREME_RETURN" in codes(report)
    assert "DQ-STATISTICAL-VOLUME_ANOMALY" in codes(report)
    assert not any(i.severity == "CRITICAL" for i in report.issues)
    assert report.eligibility_status == "PASS_WITH_WARNINGS"


def test_cross_timeframe_alignment_and_mismatch_magnitude() -> None:
    low = make_df(300)
    high = (
        low.set_index("timestamp")
        .resample("5min", label="left", closed="left")
        .agg(
            open=("open", "first"), high=("high", "max"), low=("low", "min"),
            close=("close", "last"), volume=("volume", "sum"),
        )
        .dropna()
        .reset_index()
    )
    aligned = q.analyze_dataset(
        low, dataset="BTC_USDT_1m.parquet", comparison=(low, "1m", high, "5m")
    )
    assert aligned.metrics["cross_timeframe"]["misaligned_high_timestamps"] == 0
    assert aligned.metrics["cross_timeframe"]["matched_bars"] == 60
    assert not any(i.category == "CROSS_TIMEFRAME" for i in aligned.issues)

    wrong = high.copy()
    wrong.loc[3, "volume"] = wrong.loc[3, "volume"] * 3
    wrong.loc[4, "close"] = wrong.loc[4, "close"] * 1.5
    report = q.analyze_dataset(
        low, dataset="BTC_USDT_1m.parquet", comparison=(low, "1m", wrong, "5m")
    )
    assert "DQ-CROSS_TIMEFRAME-VOLUME_MISMATCH" in codes(report)
    assert "DQ-CROSS_TIMEFRAME-OHLC_MISMATCH" in codes(report)
    mismatch = next(i for i in report.issues if i.issue_id.endswith("-OHLC_MISMATCH"))
    assert mismatch.evidence["samples"][0]["relative_diff"] > 0
    assert mismatch.evidence["samples"][0]["timestamp"] is not None


def test_reproducibility_and_dataset_hash_compatibility() -> None:
    frame = make_df()
    first = q.analyze_dataset(frame, dataset="BTC_USDT_1m.parquet")
    second = q.analyze_dataset(frame, dataset="BTC_USDT_1m.parquet")
    assert first.to_dict() == second.to_dict()
    assert q.dataset_sha256(frame) == _data_hash(frame)
    identity = q.validator_identity()
    assert identity == q.validator_identity()
    assert len(identity["source_sha256"]) == 64
    assert identity["configuration"]["gap_ratio_warning"] == 1.5


def test_policy_high_is_configurable_and_warnings_do_not_block() -> None:
    frame = make_df(240)
    conflicting = frame.copy()
    conflicting.loc[10, "open"] = frame.loc[10, "open"] + 0.01
    conflicted = pd.concat([frame.iloc[[10]], conflicting.iloc[[10]]], ignore_index=True)
    default = q.analyze_dataset(conflicted, dataset="BTC_USDT_1m.parquet")
    assert default.eligibility_status == "BLOCKED"
    permissive = q.analyze_dataset(
        conflicted, dataset="BTC_USDT_1m.parquet",
        config=q.DataQualityConfig(block_on_high=False),
    )
    assert permissive.eligibility_status == "PASS_WITH_WARNINGS"
    assert permissive.research_eligible is True
    gap = make_df().drop(index=range(10, 15)).reset_index(drop=True)
    warned = q.analyze_dataset(gap, dataset="BTC_USDT_1m.parquet")
    assert warned.eligibility_status == "PASS_WITH_WARNINGS"
    assert warned.research_eligible is True


def test_persistence_integrity_and_corruption(tmp_path: Path) -> None:
    report = q.analyze_dataset(make_df(), dataset="BTC_USDT_1m.parquet")
    store = q.QualityStore(tmp_path)
    path = store.save_report(report)
    with pytest.raises(q.DuplicateQualityError):
        store.save_report(report)
    payload = store.load_report(store.report_id(report))
    from tradingai.research.experiment_store import content_sha256

    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_reports() == [store.report_id(report)]
    assert store.find_by_dataset(report.dataset_sha256) is not None
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["eligibility_status"] = "BLOCKED"
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(q.CorruptQualityError):
        store.load_report(store.report_id(report))


def test_no_mutation_and_independent_report(tmp_path: Path) -> None:
    frame = make_df()
    snapshot = copy.deepcopy(frame)
    report = q.analyze_dataset(frame, dataset="BTC_USDT_1m.parquet")
    q.QualityStore(tmp_path).save_report(report)
    pd.testing.assert_frame_equal(frame, snapshot)
    assert "timestamp" in frame.columns


# ---- Research Intelligence gate ----

STRATEGY = {
    "id": "quality_spec",
    "name": "quality_spec",
    "direction": "long",
    "allowed_regimes": ("trend_up",),
    "entry_long": [{"column": "close", "op": "gt", "value": 100.0}],
    "entry_short": [],
    "exit_conditions": [],
    "entry_min_confirmations": 1,
    "exit_match": "any",
    "abstain_on_missing_data": True,
}


def hypothesis() -> intel.Hypothesis:
    return intel.hypothesis_from_dict({
        "hypothesis_id": "HYP-quality0001",
        "title": "Calidad",
        "research_question": "¿Es apto?",
        "observation": "Evidencia",
        "supporting_evidence": [],
        "contradicting_evidence": [],
        "assumptions": [],
        "uncertainty": "Media",
        "proposed_experiment": "Repetir",
        "parameters_to_test": [],
        "evaluation_criteria": [],
        "falsification_conditions": [],
        "required_data": [],
        "priority": "MEDIUM",
    })


def plan(frame: pd.DataFrame, report: dict[str, Any] | None, hash_value: str | None) -> Any:
    return intel.plan_experiment(
        hypothesis(), base_strategy_payload=STRATEGY, timeframe="BTC_USDT_1m.parquet",
        n_rows=len(frame), quality_report=report, dataset_sha256=hash_value,
    )


def test_quality_gate_blocks_and_tracks_report() -> None:
    frame = make_df()
    report = q.analyze_dataset(frame, dataset="BTC_USDT_1m.parquet").to_dict()
    eligible = plan(frame, report, q.dataset_sha256(frame))
    assert eligible.executable
    assert eligible.quality_report_ref["eligibility_status"] == "PASS"
    assert eligible.quality_report_ref["dataset_sha256"] == q.dataset_sha256(frame)

    bad = frame.copy()
    bad.loc[3, "high"] = -1
    blocked = plan(bad, q.analyze_dataset(bad, dataset="BTC_USDT_1m.parquet").to_dict(),
                   q.dataset_sha256(bad))
    assert not blocked.executable
    assert any("BLOCKED" in error for error in blocked.validation_errors)

    stale = plan(frame, report, "f" * 64)
    assert not stale.executable
    assert any("cambi" in error for error in stale.validation_errors)

    unvalidated = plan(frame, None, q.dataset_sha256(frame))
    assert not unvalidated.executable
    assert any("nueva validación" in error for error in unvalidated.validation_errors)


def test_service_and_dashboard_quality_integration(tmp_path: Path, monkeypatch: Any) -> None:
    data = tmp_path / "data"
    data.mkdir()
    make_df(300).to_parquet(data / "BTC_USDT_1m.parquet", index=False)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    frame = service.load_dataset("BTC_USDT_1m.parquet", data)
    assert service.quality_for_frame(frame, store) is None
    report = service.analyze_quality_dataset("BTC_USDT_1m.parquet", store)
    assert report["eligibility_status"] == "PASS"
    assert list((store / "quality").glob("QR-*.json"))
    assert service.quality_for_frame(frame, store) is not None

    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Market Data Quality").run()
    assert not at.exception
    assert list((store / "quality").glob("QR-*.json"))
    for button in list(at.button):
        if button.label == "Analizar calidad del dataset":
            button.click().run()
            break
    assert not at.exception
    assert any(m.label == "Estado" for m in at.metric)
    assert any("identity_hash" in json.dumps(item.value) for item in at.json)
