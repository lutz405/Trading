import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import test_dashboard as dashboard_tests
from streamlit.testing.v1 import AppTest

from tradingai.backtesting.telemetry import content_sha256
from tradingai.ml.prediction_ledger import PredictionLedgerStore
from tradingai.research import ml_experimental_protocol as ep
from tradingai.research.ml_training import dataset_sha256

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def make_frame(n: int = 400, seed: int = 2) -> pd.DataFrame:
    close = 100.0 + 4.0 * np.sin(np.arange(n) / 6.0)
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01", periods=n, freq="min", tz="UTC"),
        "open": close, "high": close + 0.4 + rng.uniform(0, 0.1, n),
        "low": close - 0.4 - rng.uniform(0, 0.1, n),
        "close": close, "volume": np.linspace(1.0, 2.0, n),
    })


def design(**kwargs: Any) -> ep.ExperimentalDesign:
    defaults: dict[str, Any] = {
        "protocol_id": "BTC_USDT_5m_h5_v0p5_logistic_full",
        "dataset": "BTC_USDT_5m.parquet",
        "horizon": 5, "vol_mult": 0.5, "model": "logistic",
        "feature_set": "full", "feature_cols": ep.FEATURE_SETS["full"],
    }
    defaults.update(kwargs)
    return ep.ExperimentalDesign(**defaults)


def ledger_payload(training_id: str, dataset_hash: str) -> dict[str, Any]:
    rows = []
    rng = np.random.default_rng(5)
    for i in range(60):
        vector = rng.dirichlet([1.0, 1.0, 1.0])
        rows.append({
            "experiment_id": "EXP-new", "training_id": training_id,
            "model_id": "a" * 16, "dataset_hash": dataset_hash,
            "timestamp": f"2024-01-01T00:{i:02d}:00+00:00",
            "observation_index": i, "partition": "test", "fold_id": None,
            "true_label": int(i % 3), "predicted_label": int(np.argmax(vector)),
            "probabilities": {str(k): float(v) for k, v in enumerate(vector)},
            "prediction_status": "OBSERVED",
            "model_identity_hash": "a" * 64, "target_config_hash": "b" * 64,
            "feature_config_hash": "c" * 64,
        })
    return {
        "experiment_id": "EXP-new", "training_id": training_id,
        "model_id": "a" * 16, "dataset_hash": dataset_hash,
        "predictions": rows,
        "analyzer_identity": {"identity_hash": ep.protocol_identity()["identity_hash"]},
    }


def test_candidate_designs_cover_grid_without_execution() -> None:
    designs = ep.candidate_designs("BTC_USDT_5m.parquet")
    assert len(designs) == len(ep.HORIZONS) * len(ep.VOL_MULTIPLIERS) * len(ep.MODELS) * len(ep.FEATURE_SETS)
    assert {item["horizon"] for item in designs} == set(ep.HORIZONS)
    assert {item["vol_mult"] for item in designs} == set(ep.VOL_MULTIPLIERS)
    assert {item["model"] for item in designs} == set(ep.MODELS)
    assert {item["feature_set"] for item in designs} == set(ep.FEATURE_SETS)


def test_design_validation_and_training_config() -> None:
    cfg = design().to_training_config()
    assert cfg.target.horizon == 5
    assert cfg.target.vol_mult == 0.5
    assert cfg.model == "logistic"
    assert cfg.feature_cols == ep.FEATURE_SETS["full"]
    assert cfg.gap >= cfg.horizon and cfg.embargo >= cfg.horizon
    with pytest.raises(ValueError):
        design(gap=2)
    with pytest.raises(ValueError):
        design(feature_set="full", feature_cols=("close",))


def test_freeze_design_seals_temporal_plan() -> None:
    frame = make_frame()
    frozen = ep.freeze_design(
        design(), frame, dataset_sha256=dataset_sha256(frame), code_identity_hash="a" * 64
    )
    assert frozen.design_hash
    assert frozen.temporal_plan["gap"] >= 5
    assert frozen.temporal_plan["embargo"] >= 5
    assert frozen.temporal_plan["label_purge_satisfied"] is True
    assert "test_indices" not in frozen.temporal_plan
    before = frozen.to_dict()
    frame.loc[0, "close"] = 999.0
    assert frozen.to_dict() == before


def test_validation_detects_mismatched_design() -> None:
    frame = make_frame()
    frozen = ep.freeze_design(design(), frame, dataset_sha256=dataset_sha256(frame),
                              code_identity_hash="a" * 64)
    good = ep.validate_frozen_design(frozen, design())
    bad = ep.validate_frozen_design(frozen, design(gap=10))
    assert good["status"] == ep.OBSERVED
    assert bad["checks"]["design_hash_matches"] is False
    assert bad["status"] == ep.INSUFFICIENT_EVIDENCE


def test_historical_experiment_test_is_excluded() -> None:
    assert ep.HISTORICAL_EXPERIMENT_TEST == {
        "TR-297028914328fd6a", "TR-93e95f37458bee54", "TR-38128370cbeb8837"
    }
    frame = make_frame()
    frozen = ep.freeze_design(design(), frame, dataset_sha256=dataset_sha256(frame),
                              code_identity_hash="a" * 64)
    store = PredictionLedgerStore(Path("C:/Users/USER/AppData/Local/Temp/ep_nonexistent"))
    report = ep.build_protocol_report(
        design=design(), frozen=frozen, frame=frame, ledger_store=store,
        training_ids=tuple(ep.HISTORICAL_EXPERIMENT_TEST),
    )
    assert report.decision == "READY"
    assert any("EXPERIMENTO 24" in warning for warning in report.warnings)
    assert report.training_ids == tuple(ep.HISTORICAL_EXPERIMENT_TEST)


def test_comparability_requires_identical_conditions() -> None:
    first = {"content": {
        "dataset_sha256": "a" * 64, "target": {"horizon": 5},
        "features": ["close"], "temporal": {"gap": 5},
        "model_identity_hash": "b" * 64, "code_identity": {"source_hash": "c" * 64},
    }}
    second = copy.deepcopy(first)
    assert ep.comparability([first, second])["status"] == ep.OBSERVED
    second["content"]["features"] = ["close", "ret_1"]
    result = ep.comparability([first, second])
    assert result["status"] == ep.INFERRED
    assert any("features" in warning for warning in result["warnings"])
    assert ep.comparability([first])["status"] == ep.INSUFFICIENT_EVIDENCE


def test_persistence_integrity_and_corruption(tmp_path: Path) -> None:
    frame = make_frame()
    frozen = ep.freeze_design(design(), frame, dataset_sha256=dataset_sha256(frame),
                              code_identity_hash="a" * 64)
    report = ep.build_protocol_report(
        design=design(), frozen=frozen, frame=frame,
        ledger_store=PredictionLedgerStore(tmp_path / "ledgers"),
    )
    store = ep.ProtocolStore(tmp_path)
    path = store.save_report(report)
    with pytest.raises(ep.DuplicateProtocolError):
        store.save_report(report)
    payload = store.load_report(store.report_id(report))
    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_reports() == [store.report_id(report)]
    damaged = json.loads(path.read_text(encoding="utf-8"))
    damaged["content"]["decision"] = "ALTERED"
    path.write_text(json.dumps(damaged, sort_keys=True), encoding="utf-8")
    with pytest.raises(ep.CorruptProtocolError):
        store.load_report(store.report_id(report))


def test_identity_and_reproducibility() -> None:
    assert ep.protocol_identity() == ep.protocol_identity()
    assert len(ep.protocol_identity()["source_sha256"]) == 64
    frame = make_frame()
    frozen = ep.freeze_design(design(), frame, dataset_sha256=dataset_sha256(frame),
                              code_identity_hash="a" * 64)
    first = ep.build_protocol_report(design=design(), frozen=frozen, frame=frame,
                                     ledger_store=PredictionLedgerStore("C:/Users/USER/AppData/Local/Temp/ep_empty_a"))
    second = ep.build_protocol_report(design=design(), frozen=frozen, frame=frame,
                                      ledger_store=PredictionLedgerStore("C:/Users/USER/AppData/Local/Temp/ep_empty_b"))
    assert first.to_dict() == second.to_dict()


def test_dashboard_protocol_section_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    data = dashboard_tests.write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("ML Experimental Protocol").run()
    assert not at.exception
    assert list((store / "experimental_protocol").glob("EP-*.json")) == []
    for button in list(at.button):
        if button.label == "Revisar configuración congelada":
            button.click().run()
            break
    assert not at.exception
    assert list((store / "experimental_protocol").glob("EP-*.json"))
    assert list((store / "ml_training").glob("TR-*.json")) == []
