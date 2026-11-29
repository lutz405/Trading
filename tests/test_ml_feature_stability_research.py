import hashlib
from pathlib import Path
from typing import Any

from streamlit.testing.v1 import AppTest

from tradingai.research import ml_feature_stability_research as sr

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"
EXPECTED_DATASET_HASH = "0e09c97c8be3a3ddca840aebd9069d046b20f2741fa0d91cffe14fdfa60421eb"
PARQUETS = (
    Path("data/raw/BTC_USDT_1m.parquet"),
    Path("data/raw/BTC_USDT_5m.parquet"),
)


def _hashes() -> tuple[str, ...]:
    return tuple(hashlib.sha256(path.read_bytes()).hexdigest() for path in PARQUETS)


def test_real_identifiers_and_isolation_observed() -> None:
    ctx = sr.load_investigation_context(expected_dataset_hash=EXPECTED_DATASET_HASH)
    assert ctx["isolation_status"] == sr.STATUS_OBSERVED
    assert ctx["failed_checks"] == []
    assert ctx["missing_artifacts"] == []
    assert ctx["dataset_hash"] == EXPECTED_DATASET_HASH
    assert ctx["artifacts"]["FD1"]["diagnostics_id"] == "FD1-326a60d88a3a052f"
    assert ctx["artifacts"]["FS1"]["selection_id"] == "FS1-04782ee445ca9df4"
    assert ctx["artifacts"]["FB1"]["binding_id"] == "FB1-8ee44b584f6536c3"
    assert ctx["artifacts"]["FC1"]["validation_id"] == "FC1-c4082e5e620490d2"
    assert ctx["artifacts"]["PV1"]["verification_id"] == "PV1-2c6a548953fd98bf"


def test_train_only_slice_never_includes_validation_or_test() -> None:
    ctx = sr.load_investigation_context()
    positions = ctx["positions"]
    pv1 = ctx["artifacts"]["PV1"]
    boundaries = pv1["reconstructed"]["boundaries"]
    assert len(positions) == ctx["artifacts"]["FD1"]["n_observations"] == 4315
    assert min(positions) >= 0
    assert max(positions) < boundaries["train_end_position"]
    assert all(position < boundaries["validation_start_position"] for position in positions)
    assert ctx["train_frame"] is not None
    assert len(ctx["train_frame"]) == len(positions)


def test_stability_report_covers_all_features_and_statuses() -> None:
    report = sr.feature_stability_report(sr.load_investigation_context())
    assert report["status"] == sr.STATUS_OBSERVED
    assert report["n_features"] == 22
    assert len(report["features"]) == 22
    assert all(item["status"] == sr.STATUS_OBSERVED for item in report["features"].values())
    assert report["fd1_quality_warning_count"] == 18
    assert report["fc1_warning_count"] == 19
    sample = report["features"]["rsi_14"]
    assert sample["coverage"] > 0
    assert sample["quantiles"]["p95"] >= sample["quantiles"]["p5"]
    assert sample["drift_origin_status"] in (
        sr.STATUS_OBSERVED, sr.STATUS_NOT_VERIFIABLE, sr.STATUS_NOT_AVAILABLE
    )


def test_redundancy_matrix_classification() -> None:
    matrix = sr.redundancy_matrix(sr.load_investigation_context())
    assert matrix["status"] == sr.STATUS_OBSERVED
    assert matrix["n_flagged_ordered_pairs"] == 48
    assert matrix["n_unique_pairs"] == 24
    assert sum(matrix["classifications"].values()) == 24
    for pair in matrix["pairs"]:
        assert pair["left"] < pair["right"]
        assert pair["pearson"] >= 0.95
        assert pair["status"] in (
            sr.STATUS_OBSERVED, sr.STATUS_INSUFFICIENT, sr.STATUS_NOT_AVAILABLE
        )


def test_indicator_groupings_include_fs1_groups() -> None:
    groups = sr.indicator_groupings(sr.load_investigation_context())["groups"]
    ids = {group["group_id"] for group in groups}
    assert {"RG-01", "RG-02"}.issubset(ids)
    assert any(group["group_id"].startswith("FAMILY-") for group in groups)
    assert all(group["status"] == sr.STATUS_OBSERVED for group in groups)


def test_three_proposals_are_research_hypotheses() -> None:
    proposals = sr.subset_proposals(sr.load_investigation_context())
    assert proposals["status"] == sr.STATUS_OBSERVED
    assert sorted(proposals["proposals"]) == ["balanced", "diversified", "minimal"]
    assert len(proposals["current_features"]) == 22
    for proposal in proposals["proposals"].values():
        assert proposal["kind"] == "RESEARCH_HYPOTHESIS_NOT_AUTHORIZED_CANDIDATE"
        assert proposal["coverage"]["status"] == sr.STATUS_OBSERVED
        assert proposal["coverage"]["joint_coverage"] > 0.9
        assert proposal["excluded"]
        assert proposal["information_loss_risks"]
        assert proposal["limitations"]
    assert proposals["proposals"]["minimal"]["internal_flagged_pairs"] == []


def test_coverage_comparison_is_train_only() -> None:
    comparison = sr.coverage_warning_comparison(sr.load_investigation_context())
    assert comparison["status"] == sr.STATUS_OBSERVED
    assert comparison["partition"] == "train"
    assert next(row["set"] for row in comparison["rows"]) == "current_FC1"
    assert len(comparison["rows"]) == 4


def test_bundle_is_deterministic() -> None:
    first = sr.build_stability_investigation(expected_dataset_hash=EXPECTED_DATASET_HASH)
    second = sr.build_stability_investigation(expected_dataset_hash=EXPECTED_DATASET_HASH)
    assert first["bundle_sha256"] == second["bundle_sha256"]
    assert first["status"] == sr.STATUS_OBSERVED


def test_wrong_dataset_hash_is_not_verifiable() -> None:
    bundle = sr.build_stability_investigation(expected_dataset_hash="f" * 64)
    assert bundle["status"] == sr.STATUS_NOT_VERIFIABLE
    assert bundle["stability_report"]["status"] == sr.STATUS_NOT_VERIFIABLE
    assert bundle["redundancy_matrix"]["status"] == sr.STATUS_NOT_VERIFIABLE
    assert bundle["subset_proposals"]["status"] == sr.STATUS_NOT_VERIFIABLE


def test_missing_artifacts_are_not_available(tmp_path: Path) -> None:
    bundle = sr.build_stability_investigation(root=tmp_path)
    assert len(bundle["missing_artifacts"]) == 5
    assert bundle["status"] == sr.STATUS_NOT_VERIFIABLE
    assert bundle["redundancy_matrix"]["status"] == sr.STATUS_NOT_AVAILABLE
    assert bundle["indicator_groupings"]["status"] == sr.STATUS_NOT_AVAILABLE


def test_no_training_entry_points_are_called(
    monkeypatch: Any,
) -> None:
    from tradingai.research import ml_training as mlt

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training entry point called during descriptive research")

    monkeypatch.setattr(mlt, "train_with_validated_candidate", forbidden)
    monkeypatch.setattr(mlt, "_train_internal", forbidden)
    bundle = sr.build_stability_investigation()
    assert bundle["status"] == sr.STATUS_OBSERVED


def test_parquet_files_unchanged() -> None:
    before = _hashes()
    sr.build_stability_investigation()
    assert _hashes() == before


def test_dashboard_section_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=120).run()
    at.radio[0].set_value("ML Feature Stability Research").run()
    assert not at.exception
    assert list(tmp_path.glob("feature_*/*.json")) == []
