import copy
from pathlib import Path
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest
from test_ml_feature_candidate_preflight import preflight
from test_ml_feature_candidate_training import chain

from tradingai.research import ml_experimental_protocol as protocol_core
from tradingai.research import ml_first_experiment_specification as spec
from tradingai.research import ml_training as mlt
from tradingai.research.ml_experimental_protocol import ProtocolStore

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def prepared(tmp_path: Path) -> dict[str, Any]:
    data = chain(tmp_path)
    pf1 = preflight(data)
    pf_store = spec_first_preflight_store(tmp_path)
    pf_store.save(pf1)
    return {
        **data,
        "pf1": pf1,
        "pf_store": pf_store,
        "dataset_hash": mlt.dataset_sha256(data["clean"]),
    }


def spec_first_preflight_store(tmp_path: Path) -> Any:
    from tradingai.research.ml_feature_candidate_preflight import FeatureCandidatePreflightStore

    return FeatureCandidatePreflightStore(tmp_path / "pf1")


def stores(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "fc1_store": data["fc_store"], "fb1_store": data["fb_store"],
        "pv1_store": data["pv_store"], "pf1_store": data["pf_store"],
    }


def test_dataset_description(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    info = spec.describe_dataset(
        data["clean"], name="synthetic_5m", file_sha256="a" * 64
    )
    assert info["n_rows"] == len(data["clean"])
    assert info["dataset_hash"] == data["dataset_hash"]
    assert info["cadence_seconds"] == 60.0
    assert info["timestamp_semantics"] == "OPEN"
    assert info["integrity"]["status"] in ("VERIFIED", "INSUFFICIENT_EVIDENCE")
    assert info["integrity"]["monotonic"] is True


def test_candidate_selection_full_evidence(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    selected = spec.select_candidate(dataset_hash=data["dataset_hash"], **stores(data))
    assert selected["status"] == "VERIFIED"
    assert selected["candidate"]["fc1_id"] == data["fc1"]["validation_id"]
    assert selected["candidate"]["pf1_id"] == data["pf1"]["preflight_id"]
    assert selected["candidate"]["decision_instant"] == "CLOSE"


def test_candidate_selection_blocked_without_pf1(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    from tradingai.research.ml_feature_candidate_preflight import FeatureCandidatePreflightStore

    selected = spec.select_candidate(
        dataset_hash=data["dataset_hash"], **{
            **stores(data),
            "pf1_store": FeatureCandidatePreflightStore(tmp_path / "empty_pf"),
        }
    )
    assert selected["status"] == "BLOCKED"


def test_dataset_not_silently_substituted(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    selected = spec.select_candidate(dataset_hash="f" * 64, **stores(data))
    assert selected["status"] == "BLOCKED"


def test_frozen_spec_has_two_arms_and_shared_config(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    selected = spec.select_candidate(dataset_hash=data["dataset_hash"], **stores(data))
    info = spec.describe_dataset(data["clean"], name="synthetic_5m", file_sha256="a" * 64)
    frozen = spec.build_specification(
        dataset=info, frame=data["clean"], candidate=selected["candidate"]
    )
    assert set(frozen["arms"]) == {"baseline", "candidate"}
    assert frozen["arms"]["baseline"]["design"]["model"] == "baseline"
    assert frozen["arms"]["candidate"]["design"]["model"] == "logistic"
    assert frozen["arms"]["baseline"]["design"]["feature_cols"] == \
        frozen["arms"]["candidate"]["design"]["feature_cols"]
    assert frozen["arms"]["baseline"]["design"]["target"]["horizon"] == \
        frozen["arms"]["candidate"]["design"]["target"]["horizon"]
    assert frozen["shared_configuration"]["gap"] >= frozen["shared_configuration"]["horizon"]
    assert frozen["hypothesis"]["falsifiable"] is True
    assert set(frozen["decision_criteria"]) == {
        "POSITIVE_EVIDENCE", "NEGATIVE_EVIDENCE", "INCONCLUSIVE", "INVALID_EXPERIMENT",
    }
    assert frozen["spec_id"].startswith("SPE1-")
    assert frozen["frozen_hash"]


def test_spec_is_deterministic_and_immutable(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    selected = spec.select_candidate(dataset_hash=data["dataset_hash"], **stores(data))
    info = spec.describe_dataset(data["clean"], name="synthetic_5m", file_sha256="a" * 64)
    first = spec.build_specification(dataset=info, frame=data["clean"],
                                     candidate=selected["candidate"])
    second = spec.build_specification(dataset=info, frame=data["clean"],
                                      candidate=selected["candidate"])
    assert first["spec_id"] == second["spec_id"]
    assert first["frozen_hash"] == second["frozen_hash"]
    snapshot = copy.deepcopy(first)
    mutated = data["clean"].copy()
    for column in ("open", "high", "low", "close"):
        mutated.loc[0, column] = mutated.loc[0, column] * 2
    third = spec.build_specification(dataset=info, frame=mutated,
                                     candidate=selected["candidate"])
    assert third["frozen_hash"] == first["frozen_hash"]
    assert first == snapshot


def test_persist_via_existing_protocol_store(tmp_path: Path) -> None:
    data = prepared(tmp_path)
    selected = spec.select_candidate(dataset_hash=data["dataset_hash"], **stores(data))
    info = spec.describe_dataset(data["clean"], name="synthetic_5m", file_sha256="a" * 64)
    frozen = spec.build_specification(dataset=info, frame=data["clean"],
                                      candidate=selected["candidate"])
    store = ProtocolStore(tmp_path / "protocol")
    path = spec.persist_specification(frozen, store)
    assert path.stem in store.list_reports()
    listed = spec.list_frozen_specifications(store)
    assert listed[0]["spec_id"] == frozen["spec_id"]
    assert listed[0]["decision"] == "BLOCKED"
    with pytest.raises(protocol_core.DuplicateProtocolError):
        spec.persist_specification(frozen, store)


def test_no_training_or_prediction_and_no_campaign_reuse(tmp_path: Path, monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    import tradingai.research.ml_experiment_execution as execution
    from tradingai.ml.calibration import Calibrator

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training or prediction must not run")

    for method in ("fit", "predict", "predict_proba"):
        monkeypatch.setattr(LogisticRegression, method, forbidden)
    monkeypatch.setattr(Calibrator, "fit", forbidden)
    monkeypatch.setattr(mlt, "_train_internal", forbidden)
    monkeypatch.setattr(execution, "execute_design", forbidden)
    data = prepared(tmp_path)
    selected = spec.select_candidate(dataset_hash=data["dataset_hash"], **stores(data))
    info = spec.describe_dataset(data["clean"], name="synthetic_5m", file_sha256="a" * 64)
    frozen = spec.build_specification(dataset=info, frame=data["clean"],
                                      candidate=selected["candidate"])
    spec.persist_specification(frozen, ProtocolStore(tmp_path / "protocol"))
    assert "EXP27" not in str(frozen)
    assert list((tmp_path / "ml_training").glob("TR-*.json")) == []
    assert list((tmp_path / "prediction_ledger").glob("PL-*.json")) == []
    assert list((tmp_path / "experiment_execution").glob("EX-*.json")) == []


def test_legacy_protocol_reports_still_readable(tmp_path: Path) -> None:
    prepared(tmp_path)
    store = ProtocolStore(tmp_path / "legacy")
    report = spec.build_protocol_report({"spec_id": "SPE1-x", "frozen_hash": "a" * 64},
                                        decision="BLOCKED")
    store.save_report(report)
    assert spec.list_frozen_specifications(store) == []
    assert store.load_report(store.list_reports()[0])["content"]["decision"] == "BLOCKED"


def test_dashboard_is_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("First Controlled Experiment").run()
    assert not at.exception
    assert list((tmp_path / "experimental_protocol").glob("EP-*.json")) == []
    assert list((tmp_path / "ml_training").glob("TR-*.json")) == []


def test_identity_is_stable() -> None:
    assert spec.spec_identity() == spec.spec_identity()
    assert spec.spec_identity()["executes_training"] is False
