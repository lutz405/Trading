import copy
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from test_ml_feature_candidate_training import (
    chain,
    training_config,
)

from tradingai.research import ml_first_experiment_specification as fs
from tradingai.research import ml_spe1_evaluation as se
from tradingai.research import ml_spe1_execution as sx
from tradingai.research import ml_statistical_reliability as sr
from tradingai.research.ml_experimental_protocol import (
    ProtocolReport,
    ProtocolStore,
)
from tradingai.research.ml_training import TargetSpec, TrainingConfig

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def ready(tmp_path: Path, *, instant: str = "CLOSE") -> dict[str, Any]:
    data = chain(tmp_path)
    criteria = {
        "min_coverage": 0.0, "min_segment_coverage": 0.0,
        "min_training_rows": 1, "min_partition_rows": 1,
        "min_usable_observations": 1,
    }
    from tradingai.research import ml_feature_availability_verification as avmod
    from tradingai.research import ml_feature_candidate_preflight as pfmod
    from tradingai.research import ml_feature_candidate_training as fctmod
    from tradingai.research import ml_feature_candidate_validation as fcv
    from tradingai.research import ml_feature_diagnostics as fdmod
    from tradingai.research import ml_feature_selection_evidence as fbmod
    from tradingai.research import ml_partition_evidence_verification as pvmod

    dataset_hash = data["dataset_hash"]
    diag = fdmod.build_diagnostics(
        data["built"], dataset_hash=dataset_hash,
        train_positions=list(range(len(data["built"].frame))),
    )
    fd_store = fdmod.FeatureDiagnosticsStore(tmp_path / "fd1")
    fd_store.save(diag)

    pv_content = dict(data["pv1"])
    pv_content["temporal_boundaries"] = dict(data["fb1"].get("temporal_boundaries") or {})
    pv_content["partition_id"] = data["fb1"].get("partition_id")
    pv_content["feature_manifest_hash"] = data["built"].manifest.manifest_hash
    pv_store = pvmod.PartitionVerificationStore(tmp_path / "pv1_full")
    pv_store.save(pv_content)
    new_pv_id = pv_store.list_records()[0]
    fc_content = dict(data["fc1"])
    fc_content["partition_verification_id"] = new_pv_id
    fc_content["diagnostics_id"] = diag["diagnostics_id"]
    fc_content["diagnostics_sha256"] = diag["result_sha256"]
    fc_content["thresholds"] = diag["thresholds"]
    fc_content["result_sha256"] = fctmod.content_sha256({
        key: value for key, value in fc_content.items() if key != "result_sha256"
    })
    fc_store = fcv.FeatureCandidateValidationStore(tmp_path / "fc1_full")
    fc_store.save(fc_content)

    fb_content = dict(data["fb1"])
    fb_content["reconstructed"] = dict(pv_content.get("reconstructed") or {})
    fb_content["result_sha256"] = fctmod.content_sha256({
        key: value for key, value in fb_content.items() if key != "result_sha256"
    })
    fb_store = fbmod.FeatureSelectionEvidenceStore(tmp_path / "fb1_full")
    fb_store.save(fb_content)

    cfg = TrainingConfig(
        dataset="synthetic", target=TargetSpec("direction", 5, 0.5),
        feature_cols=tuple(data["fc1"]["features"]), train_fraction=0.5,
        validation_fraction=0.2, gap=5, embargo=5, walk_forward=False,
    )
    pf1 = pfmod.run_preflight(
        data["fc1"]["validation_id"], data["clean"], cfg,
        fc1_store=fc_store, fs1_store=data["fs_store"],
        fb1_store=fb_store, pv1_store=pv_store, manifest=data["built"].manifest,
        criteria=criteria, decision_instant=instant, feature_diagnostics=diag,
    )
    pf_store = pfmod.FeatureCandidatePreflightStore(tmp_path / "pf1")
    pf_store.save(pf1)
    av2_store = avmod.FeatureAvailabilityStore(tmp_path / "av2")
    if pf1.get("availability_verification"):
        av2_store.save(pf1["availability_verification"])
    selection = fs.select_candidate(
        dataset_hash=dataset_hash, fc1_store=fc_store,
        fb1_store=fb_store, pv1_store=pv_store, pf1_store=pf_store,
        av2_store=av2_store,
    )
    info = fs.describe_dataset(data["clean"], name="synthetic_5m", file_sha256="a" * 64)
    spec = fs.build_specification(dataset=info, frame=data["clean"],
                                  candidate=selection["candidate"])
    # Bind the preflight to the frozen spec id so the chain can be linked to a
    # single SPE1 (cross-spec evidence reuse must be detectable).
    pf_bound = dict(pf1)
    pf_bound["spec_id"] = spec["spec_id"]
    pf_bound["result_sha256"] = fctmod.content_sha256({
        key: value for key, value in pf_bound.items() if key != "result_sha256"
    })
    bound_pf_store = pfmod.FeatureCandidatePreflightStore(tmp_path / "pf1_bound")
    bound_pf_store.save(pf_bound)
    return {
        **data, "pf_store": bound_pf_store, "pf1": pf_bound, "spec": spec,
        "selection": selection, "info": info, "diag": diag, "fd_store": fd_store,
        "av2_store": av2_store,
        "chain_stores": {
            "fc1_store": fc_store, "fs1_store": data["fs_store"],
            "fb1_store": fb_store, "pv1_store": pv_store,
            "fd1_store": fd_store, "pf1_store": bound_pf_store, "av2_store": av2_store,
        },
    }


def mutate(field: str, value: Any, spec: dict[str, Any]) -> dict[str, Any]:
    altered = copy.deepcopy(spec)
    altered[field] = value
    return altered


def test_persist_real_spe1_in_official_store(tmp_path: Path) -> None:
    data = ready(tmp_path)
    root = tmp_path / "protocol"
    path = fs.persist_specification(data["spec"], ProtocolStore(root))
    assert path.parent.name == "protocol"
    assert (path.parent / path.name).exists()
    assert path.stem in ProtocolStore(root).list_reports()


def test_retrieve_and_verify_identity(tmp_path: Path) -> None:
    data = ready(tmp_path)
    store = ProtocolStore(tmp_path / "protocol")
    path = fs.persist_specification(data["spec"], store)
    loaded, verification = fs.load_verified_spec(store, path.stem, frame=data["clean"])
    assert verification["status"] == "VERIFIED"
    assert loaded["spec_id"] == data["spec"]["spec_id"]


def test_alter_each_digest_component_is_invalid(tmp_path: Path) -> None:
    data = ready(tmp_path)
    changes = (
        ("dataset", {**data["spec"]["dataset"], "n_rows": 1}),
        ("candidate", {**data["spec"]["candidate"], "fc1_id": "FC1-altered"}),
        ("hypothesis", {**data["spec"]["hypothesis"], "falsifiable": False}),
        ("decision_criteria", {}),
        ("metrics", []),
        ("statistical_parameters", {**data["spec"]["statistical_parameters"], "seed": 7}),
        ("code_identity", {"source_hash": "b" * 64}),
        ("limitations", ("altered",)),
        ("shared_configuration", {"seed": 7}),
    )
    for field, value in changes:
        verification = fs.verify_frozen_spec(mutate(field, value, data["spec"]))
        assert verification["status"] == "INVALID", field


def test_alter_arm_hashes_is_invalid(tmp_path: Path) -> None:
    data = ready(tmp_path)
    altered = copy.deepcopy(data["spec"])
    altered["arms"]["candidate"]["design_hash"] = "a" * 64
    assert fs.verify_frozen_spec(altered)["status"] == "INVALID"
    altered = copy.deepcopy(data["spec"])
    altered["arms"]["baseline"]["design"]["walk_forward"] = True
    assert fs.verify_frozen_spec(altered)["status"] == "INVALID"


def test_unknown_field_and_frozen_hash_tampering(tmp_path: Path) -> None:
    data = ready(tmp_path)
    altered = dict(data["spec"], injected="x")
    assert fs.verify_frozen_spec(altered)["status"] == "INVALID"
    altered = dict(data["spec"], frozen_hash="b" * 64)
    assert fs.verify_frozen_spec(altered)["status"] == "INVALID"


def test_selection_ignores_test_rows(tmp_path: Path) -> None:
    from tradingai.research.ml_feature_candidate_preflight import train_selection_evidence

    data = ready(tmp_path)
    X, _y, _meta = __import__("tradingai.research.ml_training", fromlist=["build_supervised"]) \
        .build_supervised(data["clean"], training_config(data))
    train = list(data["spec"]["arms"]["baseline"]["indices"]["train_indices"])
    test = list(data["spec"]["arms"]["baseline"]["indices"]["test_indices"])
    original = train_selection_evidence(
        X, train_indices=train, features=tuple(data["selection"]["candidate"]["features"]),
        dataset_hash=data["dataset_hash"], manifest_hash="m", candidate_id="FC1-x",
    )
    modified = X.copy()
    modified.iloc[test] = np.nan
    changed = train_selection_evidence(
        modified, train_indices=train,
        features=tuple(data["selection"]["candidate"]["features"]),
        dataset_hash=data["dataset_hash"], manifest_hash="m", candidate_id="FC1-x",
    )
    assert changed["selection_sha256"] == original["selection_sha256"]
    assert changed["test_consulted"] is False


def test_train_coverage_change_changes_selection_evidence(tmp_path: Path) -> None:
    from tradingai.research.ml_feature_candidate_preflight import train_selection_evidence

    data = ready(tmp_path)
    X, _y, _meta = __import__("tradingai.research.ml_training", fromlist=["build_supervised"]) \
        .build_supervised(data["clean"], training_config(data))
    train = list(data["spec"]["arms"]["baseline"]["indices"]["train_indices"])
    features = tuple(data["selection"]["candidate"]["features"])
    before = train_selection_evidence(
        X, train_indices=train, features=features, dataset_hash="d",
        manifest_hash="m", candidate_id="c",
    )
    modified = X.copy()
    modified.iloc[train[:40], 0] = np.nan
    after = train_selection_evidence(
        modified, train_indices=train, features=features, dataset_hash="d",
        manifest_hash="m", candidate_id="c",
    )
    assert after["selection_sha256"] != before["selection_sha256"]


def test_both_arms_share_exact_indices(tmp_path: Path) -> None:
    data = ready(tmp_path)
    arms = data["spec"]["arms"]
    assert arms["baseline"]["indices"] == arms["candidate"]["indices"]
    assert set(arms["baseline"]["indices"]) == {
        "train_indices", "validation_indices", "test_indices"
    }
    assert all(arms["baseline"]["indices"][key] for key in arms["baseline"]["indices"])


def test_execution_plan_requires_validated_candidate(tmp_path: Path, monkeypatch: Any) -> None:
    import tradingai.research.ml_training as mlt

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training must not run")

    monkeypatch.setattr(mlt, "train_with_validated_candidate", forbidden)
    data = ready(tmp_path)
    store = ProtocolStore(tmp_path / "protocol")
    path = fs.persist_specification(data["spec"], store)
    loaded, _ = fs.load_verified_spec(store, path.stem)

    def plan() -> dict[str, Any]:
        return sx.validate_execution_readiness(
            loaded, frame=data["clean"],
            **data["chain_stores"],
        )

    assert plan()["status"] == fs.GATE_BLOCKED
    auth = fs.authorize_ready_spec(
        loaded, chain_stores=data["chain_stores"],
        dataset_hash=data["dataset_hash"],
    )
    assert auth["status"] == fs.GATE_READY
    ready_spec = auth["spec"]
    assert ready_spec["execution_gate"] == fs.GATE_READY
    with pytest.raises(sx.SPE1ExecutionError):
        sx.execute_arm({"status": fs.GATE_BLOCKED}, frame=data["clean"],
                       arm="candidate", confirm=True, stores={})


def test_plan_uses_validated_candidate_and_rejects_walk_forward(tmp_path: Path) -> None:
    data = ready(tmp_path)
    ready_spec = fs.authorize_ready_spec(
        data["spec"], chain_stores=data["chain_stores"],
        dataset_hash=data["dataset_hash"],
    )["spec"]
    plan = sx.validate_execution_readiness(
        ready_spec, frame=data["clean"], **data["chain_stores"],
    )
    assert plan["status"] == fs.GATE_READY
    assert plan["entry_point"] == "train_with_validated_candidate"
    assert plan["candidate_id"] == data["selection"]["candidate"]["fc1_id"]
    altered = copy.deepcopy(ready_spec)
    altered["arms"]["candidate"]["design"]["walk_forward"] = True
    assert fs.verify_frozen_spec(altered)["status"] == "INVALID"


def _paired_rows(n: int, offset: int = 0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stamps = [
        (pd.Timestamp("2024-01-01", tz="UTC") + pd.Timedelta(minutes=i)).isoformat()
        for i in range(n)
    ]
    rng = np.random.default_rng(4)
    rows = []
    for index, stamp in enumerate(stamps):
        truth = index % 3
        proba = rng.dirichlet([2.0, 1.0, 1.0])
        rows.append({
            "timestamp": stamp, "observation_index": index,
            "true_label": truth, "predicted_label": int(np.argmax(proba)),
            "base_probabilities": {str(k): float(v) for k, v in enumerate(proba)},
            "evidence_status": "OBSERVED", "horizon": 5,
            "partition": "test", "fold_id": None,
        })
    evaluation = {
        "dataset_hash": "d" * 64, "target_hash": "t" * 64, "horizon": 5,
        "classes": [0, 1, 2], "partition": "test", "period": [],
        "inclusion_criteria": {"temporal_status": "VERIFIED"},
    }
    return rows, evaluation


def test_paired_comparison_uses_same_timestamps(tmp_path: Path) -> None:
    data = ready(tmp_path)
    rows, evaluation = _paired_rows(100)
    spec = dict(data["spec"])
    spec["execution_gate"] = fs.GATE_EXECUTION_COMPLETED
    result = se.evaluate_spe1_pair(
        baseline_rows=rows, candidate_rows=rows,
        baseline_evaluation=evaluation, candidate_evaluation=evaluation, spec=spec,
    )
    assert result["metric"] == "balanced_accuracy"
    assert result["comparison"]["status"] in ("NO_CLEAR_DIFFERENCE", "NOT_AVAILABLE")
    assert result["comparison"]["diagnostics"]["n_missing_in_left"] == 0


def test_duplicate_timestamps_rejected(tmp_path: Path) -> None:
    data = ready(tmp_path)
    baseline, _ = _paired_rows(100)
    candidate = copy.deepcopy(baseline)
    candidate[1]["timestamp"] = candidate[0]["timestamp"]
    _, evaluation = _paired_rows(100)
    spec = dict(data["spec"], execution_gate=fs.GATE_EXECUTION_COMPLETED)
    result = se.evaluate_spe1_pair(
        baseline_rows=baseline, candidate_rows=candidate,
        baseline_evaluation=evaluation, candidate_evaluation=evaluation, spec=spec,
    )
    assert result["comparison"]["status"] == "NOT_AVAILABLE"
    assert "duplicados" in result["comparison"]["reason"]


def test_blocks_do_not_cross_discontinuities() -> None:
    segments = [(0, 10), (20, 30)]
    indices = sr._bootstrap_indices(
        20, method="block", block_length=5, replicas=20, seed=1, segments=segments
    )
    assert indices
    allowed = set(range(10)) | set(range(20, 30))
    assert all(int(value) in allowed for draw in indices for value in draw)


def test_blocked_spec_never_authorizes_execution(tmp_path: Path) -> None:
    data = ready(tmp_path)
    assert fs.execution_authorization(data["spec"])["status"] == fs.GATE_BLOCKED
    assert fs.execution_authorization(
        dict(data["spec"], execution_gate=fs.GATE_INVALID)
    )["status"] == fs.GATE_INVALID
    assert fs.execution_authorization(
        dict(data["spec"], execution_gate=fs.GATE_EXECUTION_COMPLETED)
    )["status"] == fs.GATE_EXECUTION_COMPLETED


def test_post_freeze_change_invalidates_authorization(tmp_path: Path) -> None:
    data = ready(tmp_path)
    ready_spec = fs.authorize_ready_spec(
        data["spec"], chain_stores=data["chain_stores"],
        dataset_hash=data["dataset_hash"],
    )["spec"]
    altered = dict(ready_spec, candidate={**ready_spec["candidate"], "pf1_id": "PF1-x"})
    assert fs.execution_authorization(altered)["status"] == fs.GATE_INVALID


def test_independent_av2_verification(tmp_path: Path) -> None:
    from tradingai.research.ml_feature_availability_verification import FeatureAvailabilityStore

    data = ready(tmp_path, instant="OPEN")
    store = FeatureAvailabilityStore(tmp_path / "av2")
    av2 = dict(data["pf1"]["availability_verification"])
    kwargs = {
        "dataset_hash": data["dataset_hash"],
        "fc1_store": data["fc_store"], "fb1_store": data["fb_store"],
        "pv1_store": data["pv_store"], "pf1_store": data["pf_store"],
        "av2_store": store,
    }
    assert fs.select_candidate(**kwargs)["status"] == "VERIFIED"
    bad = dict(av2, dataset_hash="b" * 64)
    bad_store = FeatureAvailabilityStore(tmp_path / "av2_bad")
    bad_store.save(bad)
    assert fs.select_candidate(**{**kwargs, "av2_store": bad_store})["status"] == "BLOCKED"


def test_historical_protocol_reports_readable(tmp_path: Path) -> None:
    store = ProtocolStore(tmp_path / "legacy")
    legacy = ProtocolReport(
        protocol_id="LEGACY-x", frozen_design={"design_hash": "a" * 64},
        decision="READY", training_id="TR-x", dataset_sha256="d" * 64,
        temporal={}, evidence=(), warnings=(), limitations=(),
    )
    store.save_report(legacy)
    assert fs.list_frozen_specifications(store) == []
    assert store.load_report(store.list_reports()[0])["content"]["decision"] == "READY"


def test_dashboard_has_no_execution_action(tmp_path: Path, monkeypatch: Any) -> None:
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("First Controlled Experiment").run()
    assert not at.exception
    assert not any("Ejecutar" in str(button.label) for button in at.button)
    assert list((tmp_path / "experimental_protocol").glob("EP-*.json")) == []


def test_no_training_during_construction_and_validation(tmp_path: Path, monkeypatch: Any) -> None:
    from sklearn.linear_model import LogisticRegression

    import tradingai.research.ml_experiment_execution as execution
    import tradingai.research.ml_training as mlt

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("training must not run")

    for method in ("fit", "predict", "predict_proba"):
        monkeypatch.setattr(LogisticRegression, method, forbidden)
    monkeypatch.setattr(mlt, "_train_internal", forbidden)
    monkeypatch.setattr(execution, "execute_design", forbidden)
    data = ready(tmp_path)
    assert fs.verify_frozen_spec(data["spec"])["status"] == "VERIFIED"
    assert fs.execution_authorization(data["spec"])["status"] == fs.GATE_BLOCKED
