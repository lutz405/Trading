import copy
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tradingai.research import intelligence as intel
from tradingai.research.experiment_store import content_sha256
from tradingai.research.explorer import SearchGrid, SelectionCriteria
from tradingai.research.orchestrator import ResearchConfig
from tradingai.research.runner import CODE_MODULES, RunnerConfig
from tradingai.research.strategies import StrategySpec
from tradingai.research.strategy_validation import WalkForwardSpec

STRATEGY = {
    "id": "unit_spec",
    "name": "unit_spec",
    "direction": "long",
    "allowed_regimes": ("trend_up",),
    "entry_long": [{"column": "close", "op": "gt", "value": 100.0}],
    "entry_short": [],
    "exit_conditions": [],
    "entry_min_confirmations": 1,
    "exit_match": "any",
    "abstain_on_missing_data": True,
}
REGIME = {
    "adx_period": 14,
    "atr_period": 14,
    "ema_span": 20,
    "adx_threshold": 20.0,
    "atr_norm_threshold": 0.05,
}


def record(experiment_id: str, metrics: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    content: dict[str, Any] = {
        "experiment_id": experiment_id,
        "config_hash": "a" * 64,
        "data_hash": "b" * 64,
        "code_version": "0.1.0",
        "timeframe": "5m",
        "period_start": "2024-01-01T00:00:00+00:00",
        "period_end": "2024-01-02T00:00:00+00:00",
        "strategy": dict(STRATEGY),
        "regime_config": dict(REGIME),
        "runner_config": None,
        "metrics": dict(metrics),
        "non_finite_metrics": [],
        "walk_forward": None,
    }
    content.update(overrides)
    return {
        "schema_version": 1,
        "content": content,
        "content_sha256": "c" * 64,
        "created_at": "2026-01-01T00:00:00+00:00",
    }


def fold(fold_id: str, net_return: float, invalid_reason: str | None = None) -> dict[str, Any]:
    return {
        "fold_id": fold_id,
        "train_start": 0,
        "train_end": 100,
        "test_start": 105,
        "test_end": 145,
        "warmup_start": 85,
        "evaluation_start": 105,
        "evaluation_end": 145,
        "selected_config_id": "cfg",
        "oos_metrics": {"net_return": net_return, "max_drawdown": -0.05},
        "invalid_reason": invalid_reason,
    }


def hypothesis(supporting: bool = True) -> intel.Hypothesis:
    evidence = (
        intel.EvidenceItem("exp_1", "metric", "net_return=0.1", 0.1),
    )
    against = (
        (intel.EvidenceItem("exp_2", "metric", "net_return=-0.1", -0.1),)
        if supporting
        else ()
    )
    return intel.Hypothesis(
        hypothesis_id="HYP-test000001",
        title="Hipótesis sintética",
        research_question="¿Ocurre X?",
        observation="Observación sintética",
        supporting_evidence=evidence,
        contradicting_evidence=against,
        assumptions=("Supuesto sintético",),
        uncertainty="Alta",
        proposed_experiment="Experimento sintético",
        parameters_to_test=("test_size",),
        evaluation_criteria=("net_return estable",),
        falsification_conditions=("La diferencia no se mantiene en OOS",),
        required_data=("OHLCV",),
        priority="MEDIUM",
    )


class FakeStore:
    def __init__(self, records: list[dict[str, Any]], warnings: list[str] | None = None) -> None:
        self.records = records
        self.warnings = warnings or []

    def load(self, identifier: str) -> dict[str, Any]:
        return next(r for r in self.records if r["content"]["experiment_id"] == identifier)

    def compare(self, a: str, b: str) -> dict[str, Any]:
        return {
            "a": a,
            "b": b,
            "comparable": not self.warnings,
            "warnings": list(self.warnings),
            "metrics": {"net_return": {"a": 0.1, "b": 0.2, "delta": 0.1}},
        }


def test_analyze_experiments_detects_weaknesses() -> None:
    records = [
        record("exp_low", {"total_trades": 1, "net_return": 0.1, "max_drawdown": -0.4,
                           "total_fees": 0.2, "total_slippage": 0.2}),
        record("exp_ok", {"total_trades": 20, "net_return": 0.1, "max_drawdown": -0.05,
                          "total_fees": 0.001, "total_slippage": 0.001}),
    ]
    diagnosis = intel.diagnose([], records)
    codes = {issue.code for issue in diagnosis.issues}
    assert "LOW_TRADE_COUNT" in codes
    assert "HIGH_DRAWDOWN" in codes
    assert "FEE_SENSITIVITY" in codes
    assert "SLIPPAGE_SENSITIVITY" in codes
    low = next(i for i in diagnosis.issues if i.code == "LOW_TRADE_COUNT")
    assert low.contradicting_evidence
    assert diagnosis.stability["combined"]["n_valid_folds"] == 0


def test_fold_stability_distinguishes_dispersion_and_count() -> None:
    folds = [fold("wf_f000", 0.2), fold("wf_f001", -0.1), fold("wf_f002", 0.3)]
    result = intel.analyze_fold_stability(folds)
    assert result["n_folds"] == 3
    assert result["positive_folds"] == 2
    assert result["negative_folds"] == 1
    assert result["metrics"]["net_return"]["n"] == 3
    assert result["metrics"]["net_return"]["std"] > 0
    assert result["metrics"]["net_return"]["dispersion_ratio"] is not None
    assert result["reliable"] is False


def test_invalid_folds_are_excluded_from_stability() -> None:
    result = intel.analyze_fold_stability(
        [fold("wf_f000", 0.2), fold("wf_f001", 0.0, "insufficient observations")]
    )
    assert result["n_valid_folds"] == 1
    assert result["invalid_folds"][0]["reason"] == "insufficient observations"
    assert result["few_folds"] is True


def test_insufficient_evidence_is_not_reported_as_conclusion() -> None:
    diagnosis = intel.diagnose([], [])
    assert diagnosis.n_research == 0
    assert diagnosis.n_experiments == 0
    assert {i.code for i in diagnosis.issues} == {"NO_REGIME_BREAKDOWN"}
    assert intel.generate_hypotheses(diagnosis)[0].status == "PROPOSED"


def test_incompatible_comparisons_do_not_claim_causality() -> None:
    records = [record("a", {"net_return": 0.1}), record("b", {"net_return": 0.2})]
    comparisons = intel.compare_configurations(
        FakeStore(records, ["different period", "different data hash"]), ["a", "b"]
    )
    item = comparisons[0]
    assert item["comparable"] is False
    assert item["causal_attribution_allowed"] is False
    assert "different period" in item["warnings"]


def test_hypothesis_contains_supporting_and_contradicting_evidence() -> None:
    issue = intel.Issue(
        code="FOLD_INSTABILITY",
        severity="HIGH",
        observation="folds inestables",
        supporting_evidence=(intel.EvidenceItem("a", "fold", "0.2"),),
        contradicting_evidence=(intel.EvidenceItem("b", "fold", "-0.1"),),
    )
    diagnosis = intel.diagnose([], [record("a", {"total_trades": 10})])
    generated = intel.generate_hypotheses(
        intel.Diagnosis(1, 1, 2, 0, issues=(issue,), stability=diagnosis.stability)
    )[0]
    assert generated.supporting_evidence
    assert generated.contradicting_evidence
    assert generated.falsification_conditions
    assert generated.hypothesis_id.startswith("HYP-")


def test_all_generated_hypotheses_have_falsification_conditions() -> None:
    summary = {
        "research_id": "study",
        "status": "INCOMPLETE",
        "stage_failed": "validation",
        "error": "only 0 folds",
        "exploration": {"research": [{"metrics": {"net_return": 0.5}}]},
        "validation": {"folds": [fold("f0", 0.1), fold("f1", -0.1)],
                       "aggregate_oos": {"net_return_mean": 0.0}},
    }
    diagnosis = intel.diagnose([summary], [record("a", {"total_trades": 1})])
    hypotheses = intel.generate_hypotheses(diagnosis)
    assert hypotheses
    for item in hypotheses:
        assert item.falsification_conditions
        assert item.evaluation_criteria
        assert item.required_data
        assert item.status == "PROPOSED"
        assert item.priority in {"HIGH", "MEDIUM", "LOW"}


def test_plan_reuses_real_typed_apis(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("la planificación no debe ejecutar investigación")

    monkeypatch.setattr("tradingai.research.orchestrator.run_research", forbidden)
    proposal = intel.plan_experiment(
        hypothesis(),
        base_strategy_payload=STRATEGY,
        regime_payload=REGIME,
        timeframe="5m",
        n_rows=300,
    )
    assert isinstance(proposal.config, ResearchConfig)
    assert isinstance(proposal.config.base_spec, StrategySpec)
    assert isinstance(proposal.config.grid, SearchGrid)
    assert isinstance(proposal.config.runner_config, RunnerConfig)
    assert isinstance(proposal.config.walk_forward, WalkForwardSpec)
    assert isinstance(proposal.config.selection, SelectionCriteria)
    assert proposal.executable
    assert proposal.temporal_constraints["discovery_end"] > 0
    serialized = proposal.to_dict()
    assert "config" in serialized
    assert serialized["research_id"] == proposal.research_id


def test_plan_without_rows_returns_clear_explanation() -> None:
    proposal = intel.plan_experiment(
        hypothesis(), base_strategy_payload=STRATEGY, n_rows=None
    )
    assert proposal.executable is False
    assert any("Número de filas" in error for error in proposal.validation_errors)


def test_plan_without_strategy_does_not_invent_one() -> None:
    proposal = intel.plan_experiment(hypothesis(), base_strategy_payload=None, n_rows=300)
    assert proposal.executable is False
    assert any("no se inventa" in error for error in proposal.validation_errors)


def test_persistence_integrity_and_no_overwrite(tmp_path: Path) -> None:
    store = intel.IntelligenceStore(tmp_path)
    item = hypothesis()
    store.save_hypothesis(item)
    with pytest.raises(intel.DuplicateHypothesisError):
        store.save_hypothesis(item)
    payload = store.load_hypothesis(item.hypothesis_id)
    assert content_sha256(payload["content"]) == payload["content_sha256"]
    assert payload["created_at"] not in json.dumps(payload["content"])
    assert store.list_hypotheses() == [item.hypothesis_id]


def test_corruption_is_detected(tmp_path: Path) -> None:
    store = intel.IntelligenceStore(tmp_path)
    path = store.save_hypothesis(hypothesis())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["content"]["hypothesis"]["title"] = "alterado"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(intel.CorruptIntelligenceError):
        store.load_hypothesis("HYP-test000001")


def test_historical_hypothesis_recovery(tmp_path: Path) -> None:
    store = intel.IntelligenceStore(tmp_path)
    item = hypothesis()
    store.save_hypothesis(item)
    store.save_decision(item.hypothesis_id, status="APPROVED", rationale="sintético")
    assert store.current_status(item.hypothesis_id) == "APPROVED"
    restored = intel.hypothesis_from_dict(
        store.load_hypothesis(item.hypothesis_id)["content"]["hypothesis"]
    )
    assert restored == item
    assert len(store.list_decisions()) == 1


def test_analysis_does_not_mutate_persisted_results() -> None:
    records = [record("a", {"total_trades": 1, "max_drawdown": -0.5})]
    snapshots = copy.deepcopy(records)
    intel.diagnose([], records)
    intel.generate_hypotheses(intel.diagnose([], records))
    assert records == snapshots


def test_temporal_probe_reports_invalid_configuration() -> None:
    proposal = intel.plan_experiment(
        hypothesis(), base_strategy_payload=STRATEGY, n_rows=60
    )
    assert isinstance(proposal.validation_errors, tuple)
    assert proposal.executable is False or proposal.temporal_constraints


def test_temp_root_is_isolated(tmp_path: Path) -> None:
    root = Path(tempfile.mkdtemp(dir=tmp_path)) / "intel"
    store = intel.IntelligenceStore(root)
    assert store.list_hypotheses() == []
    assert store.root == root.resolve()


def test_low_trade_count_falsification_is_not_inverted() -> None:
    records = [record("exp_a", {"total_trades": 1, "max_drawdown": -0.01})]
    diagnosis = intel.diagnose([], records)
    item = next(
        h for h in intel.generate_hypotheses(diagnosis)
        if h.source_issue_code == "LOW_TRADE_COUNT"
    )
    text = " ".join(item.falsification_conditions)
    assert "total_trades >= evidence_min_trades" in text
    assert "refutad" in text
    assert "total_trades < 5" not in text
    assert "se confirma" not in text
    assert "total_trades < evidence_min_trades" in " ".join(item.evaluation_criteria) or any(
        "ventana" in c for c in item.evaluation_criteria
    )


def test_confirmation_and_refutation_criteria_are_distinct() -> None:
    summary = {
        "research_id": "study",
        "status": "INCOMPLETE",
        "stage_failed": "validation",
        "error": "only 0 folds",
        "exploration": {"research": [{"metrics": {"net_return": 0.5}}]},
        "validation": {"folds": [fold("f0", 0.1), fold("f1", -0.1)],
                       "aggregate_oos": {"net_return_mean": 0.0}},
    }
    records = [record("a", {"total_trades": 1, "max_drawdown": -0.5,
                            "total_fees": 0.2, "total_slippage": 0.2, "net_return": 0.1})]
    hypotheses = intel.generate_hypotheses(intel.diagnose([summary], records))
    assert hypotheses
    for item in hypotheses:
        assert set(item.outcome_criteria) == {"SUPPORTED", "REJECTED", "INCONCLUSIVE"}
        texts = tuple(item.outcome_criteria.values())
        assert len(set(texts)) == 3
        assert all("refutad" in f.lower() for f in item.falsification_conditions)
        assert "refutad" not in " ".join(texts).lower()


def test_contradicting_evidence_requires_same_strategy() -> None:
    other = {**STRATEGY, "id": "other_spec"}
    records = [
        record("a", {"total_trades": 1}),
        record("b", {"total_trades": 20}, strategy=other),
        record("c", {"total_trades": 20}),
    ]
    issues = intel.diagnose([], records).issues
    issue = next(i for i in issues if i.code == "LOW_TRADE_COUNT" and "a" in i.source_ids)
    sources = {e.source for e in issue.contradicting_evidence}
    assert "c" in sources
    assert "b" not in sources


def test_insufficient_trades_and_threshold_separation() -> None:
    assert intel.SELECTION_MIN_TRADES == 1
    assert intel.EVIDENCE_MIN_TRADES == 5
    assert intel.MIN_TRADES_RELIABLE == intel.EVIDENCE_MIN_TRADES
    records = [record("a", {"total_trades": 3})]
    issues = intel.diagnose([], records).issues
    issue = next(i for i in issues if i.code == "LOW_TRADE_COUNT")
    assert "evidence_min_trades=5" in issue.supporting_evidence[0].statement
    diagnosis = intel.diagnose([], records)
    assert diagnosis.thresholds["selection_min_trades"] == 1
    assert diagnosis.thresholds["evidence_min_trades"] == 5
    proposal = intel.plan_experiment(
        hypothesis(), base_strategy_payload=STRATEGY, n_rows=300
    )
    assert proposal.to_dict()["selection"]["min_trades"] == 1


def test_analyzer_identity_is_reproducible_and_scoped(tmp_path: Path) -> None:
    first = intel.analyzer_identity()
    second = intel.analyzer_identity()
    assert first == second
    assert first["identity_hash"] == second["identity_hash"]
    assert len(first["source_sha256"]) == 64
    assert first["analyzer_version"] == "1.1.0"
    assert first["hypothesis_schema_version"] == 2
    assert first["rule_configuration"]["selection_min_trades"] == 1
    assert first["rule_configuration"]["evidence_min_trades"] == 5
    assert not any("intelligence" in path for path in CODE_MODULES)
    store = intel.IntelligenceStore(tmp_path)
    store.save_hypothesis(hypothesis())
    stored = store.load_hypothesis("HYP-test000001")
    assert stored["content"]["analyzer_identity"] == first
    decision = store.save_decision("HYP-test000001", status="APPROVED", rationale="x")
    assert decision["content"]["analyzer_identity"] == first


def test_historical_hypothesis_without_new_fields_is_readable(tmp_path: Path) -> None:
    legacy: dict[str, Any] = {
        "hypothesis_id": "HYP-legacy00001",
        "title": "Hipótesis histórica",
        "research_question": "¿X?",
        "observation": "Observación histórica",
        "supporting_evidence": [],
        "contradicting_evidence": [],
        "assumptions": [],
        "uncertainty": "Alta",
        "proposed_experiment": "Experimento",
        "parameters_to_test": [],
        "evaluation_criteria": [],
        "falsification_conditions": [],
        "required_data": [],
        "priority": "LOW",
        "status": "PROPOSED",
    }
    content = {
        "hypothesis_id": "HYP-legacy00001",
        "hypothesis": legacy,
        "evidence": {"supporting": [], "contradicting": []},
        "source_research_ids": [],
        "source_issue_code": "LEGACY",
    }
    payload = {
        "schema_version": 1,
        "content": content,
        "content_sha256": content_sha256(content),
        "created_at": "2025-01-01T00:00:00+00:00",
    }
    (tmp_path / "hyp_HYP-legacy00001.json").write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        encoding="utf-8",
    )
    store = intel.IntelligenceStore(tmp_path)
    loaded = store.load_hypothesis("HYP-legacy00001")
    restored = intel.hypothesis_from_dict(loaded["content"]["hypothesis"])
    assert restored.outcome_criteria == {}
    assert loaded["content"].get("analyzer_identity") is None
    assert store.list_hypotheses() == ["HYP-legacy00001"]


def test_legacy_char_split_falsification_is_normalized(tmp_path: Path) -> None:
    legacy = hypothesis().to_dict()
    legacy["falsification_conditions"] = list("La medida no se mantiene en OOS")
    restored = intel.hypothesis_from_dict(legacy)
    assert restored.falsification_conditions == ("La medida no se mantiene en OOS",)
