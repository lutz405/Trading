"""Deterministic research intelligence for TradingAI_BTC.

This module turns *persisted* research results into structured questions and
testable experiment proposals.  It is deliberately rule-based: there is no
LLM, no learned model and no autonomous discovery.  Analysis, hypothesis
generation and experiment planning are separate, explicit steps.

Hard constraints enforced here:
  * only persisted evidence is used; nothing is fabricated;
  * exploratory results are never reported as OOS-validated;
  * OOS results are never reused for selection or training;
  * generating a proposal never executes research;
  * historical records are immutable.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from tradingai.research.experiment_store import canonical_bytes, content_sha256
from tradingai.research.explorer import SearchGrid, SelectionCriteria
from tradingai.research.orchestrator import ResearchConfig, _temporal_boundaries
from tradingai.research.regimes import RegimeConfig
from tradingai.research.runner import RunnerConfig
from tradingai.research.strategies import (
    Condition,
    Direction,
    ExitMatch,
    Operator,
    StrategySpec,
)
from tradingai.research.strategy_validation import WalkForwardSpec, required_warmup

SCHEMA_VERSION = 1
HYPOTHESIS_SCHEMA_VERSION = 2
ANALYZER_VERSION = "1.1.0"
RECORD_SUFFIX = ".json"
HYPOTHESIS_PREFIX = "hyp_"
DECISION_PREFIX = "dec_"

VALID_STATUSES = frozenset(
    {"PROPOSED", "APPROVED", "RUNNING", "SUPPORTED", "REJECTED", "INCONCLUSIVE"}
)

METRIC_KEYS = (
    "net_return",
    "max_drawdown",
    "sharpe",
    "profit_factor",
    "win_rate",
    "total_trades",
    "total_fees",
    "total_slippage",
)

AGG_METRICS = (
    "net_return",
    "max_drawdown",
    "sharpe",
    "profit_factor",
    "win_rate",
    "fees",
    "slippage",
    "total_trades",
)

# Umbrales técnicos y de evidencia son conceptos distintos.
# SELECTION_MIN_TRADES: mínimo para que una configuración participe en la selección.
# EVIDENCE_MIN_TRADES: mínimo para considerar suficiente la evidencia de una evaluación.
SELECTION_MIN_TRADES = 1
EVIDENCE_MIN_TRADES = 5
MIN_TRADES_RELIABLE = EVIDENCE_MIN_TRADES  # alias histórico; mismo valor, sin cambio silencioso
HIGH_DRAWDOWN = 0.25
LARGE_OOS_GAP = 0.10
HIGH_DISPERSION_RATIO = 1.0
COST_TO_RETURN_RATIO = 0.5

RULE_CONFIGURATION: dict[str, Any] = {
    "selection_min_trades": SELECTION_MIN_TRADES,
    "evidence_min_trades": EVIDENCE_MIN_TRADES,
    "high_drawdown": HIGH_DRAWDOWN,
    "large_oos_gap": LARGE_OOS_GAP,
    "high_dispersion_ratio": HIGH_DISPERSION_RATIO,
    "cost_to_return_ratio": COST_TO_RETURN_RATIO,
}

METHOD_NOTE = (
    "Análisis determinista basado solo en registros persistidos. "
    "No se calculan rentabilidades futuras, series concatenadas ni métricas "
    "que requieran datos no almacenados."
)

CAPABILITY_NOTES = (
    (
        "ExperimentStore no persiste series por operación, curvas de equity ni "
        "desglose de métricas por régimen."
    ),
    "aggregate_oos es la media de métricas por fold; no existe una serie OOS concatenada.",
    "Los candidatos exploratorios nunca se tratan como estrategias validadas.",
    "Este módulo no contiene modelos de IA ni realiza descubrimiento autónomo.",
)


class IntelligenceError(Exception):
    """Base error for the intelligence subsystem."""


class DuplicateHypothesisError(IntelligenceError):
    """Raised when a hypothesis or decision id already exists."""


class CorruptIntelligenceError(IntelligenceError):
    """Raised when a stored intelligence record fails validation."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _stable_id(prefix: str, payload: dict[str, Any]) -> str:
    return prefix + hashlib.sha256(canonical_bytes(_jsonable(payload))).hexdigest()[:12]


def _content(payload: dict[str, Any]) -> dict[str, Any]:
    return _jsonable(payload)


def analyzer_identity() -> dict[str, Any]:
    """Reproducible identity of the deterministic analyzer and its rules.

    The source hash covers this module only.  ``CODE_MODULES`` and the identity
    of persisted experiments are deliberately left untouched: this analyzer
    consumes results, it does not produce them.
    """

    source = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    identity: dict[str, Any] = {
        "analyzer_version": ANALYZER_VERSION,
        "source_sha256": source,
        "hypothesis_schema_version": HYPOTHESIS_SCHEMA_VERSION,
        "rule_configuration": dict(RULE_CONFIGURATION),
    }
    identity["identity_hash"] = hashlib.sha256(
        canonical_bytes(_jsonable(identity))
    ).hexdigest()
    return identity


def _metrics(record: dict[str, Any]) -> dict[str, Any]:
    value = (record.get("content") or {}).get("metrics")
    return value if isinstance(value, dict) else {}


def _experiment_id(record: dict[str, Any]) -> str:
    return str((record.get("content") or {}).get("experiment_id") or "desconocido")


@dataclass(frozen=True)
class EvidenceItem:
    """A single observation traceable to a persisted source."""

    source: str
    kind: str
    statement: str
    value: Any = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Issue:
    """A detected weakness, with evidence for and against it."""

    code: str
    severity: str
    observation: str
    supporting_evidence: tuple[EvidenceItem, ...] = ()
    contradicting_evidence: tuple[EvidenceItem, ...] = ()
    assumptions: tuple[str, ...] = ()
    recommendation: str = ""
    source_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Diagnosis:
    """Aggregate deterministic diagnosis over persisted research."""

    n_research: int
    n_experiments: int
    n_oos_folds: int
    n_incomplete: int
    issues: tuple[Issue, ...] = ()
    stability: dict[str, Any] = field(default_factory=dict)
    comparisons: tuple[dict[str, Any], ...] = ()
    thresholds: dict[str, Any] = field(default_factory=lambda: dict(RULE_CONFIGURATION))
    capability_notes: tuple[str, ...] = CAPABILITY_NOTES
    method_note: str = METHOD_NOTE

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Hypothesis:
    """A structured, falsifiable question derived from observed evidence."""

    hypothesis_id: str
    title: str
    research_question: str
    observation: str
    supporting_evidence: tuple[EvidenceItem, ...]
    contradicting_evidence: tuple[EvidenceItem, ...]
    assumptions: tuple[str, ...]
    uncertainty: str
    proposed_experiment: str
    parameters_to_test: tuple[str, ...]
    evaluation_criteria: tuple[str, ...]
    falsification_conditions: tuple[str, ...]
    required_data: tuple[str, ...]
    outcome_criteria: dict[str, str] = field(default_factory=dict)
    priority: str = "MEDIUM"
    status: str = "PROPOSED"
    source_issue_code: str = ""
    source_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExperimentProposal:
    """A plan expressed with the existing typed research APIs."""

    hypothesis_id: str
    research_id: str
    base_strategy: dict[str, Any]
    grid: dict[str, Any]
    runner_config: dict[str, Any]
    walk_forward: dict[str, Any]
    selection: dict[str, Any]
    temporal_constraints: dict[str, Any]
    metrics_to_evaluate: tuple[str, ...]
    max_candidates: int
    executable: bool
    validation_errors: tuple[str, ...] = ()
    config: ResearchConfig | None = None
    quality_report_ref: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        return _jsonable(payload)


# ---------------------------------------------------------------------------
# Analyzer
# ---------------------------------------------------------------------------


def _counterexamples(
    records: list[dict[str, Any]],
    metric: str,
    test: Any,
    source_id: str,
    strategy_id: str | None = None,
) -> tuple[EvidenceItem, ...]:
    """Evidence from another window of the *same* strategy that questions an issue.

    Requiring the same strategy prevents unrelated configurations from being
    presented as counterevidence to a strategy-specific weakness.
    """

    found: list[EvidenceItem] = []
    for record in records:
        identifier = _experiment_id(record)
        if identifier == source_id:
            continue
        content = record.get("content") or {}
        if strategy_id and (content.get("strategy") or {}).get("id") != strategy_id:
            continue
        value = _number(_metrics(record).get(metric))
        if value is not None and test(value):
            found.append(
                EvidenceItem(
                    source=identifier,
                    kind="metric",
                    statement=(
                        f"{metric}={value:g} en otra ventana OOS de la misma estrategia persistida"
                    ),
                    value=value,
                )
            )
    return tuple(found)


def _strategy_id(record: dict[str, Any]) -> str | None:
    strategy = (record.get("content") or {}).get("strategy") or {}
    value = strategy.get("id")
    return str(value) if value else None


def _cost_counterexamples(
    records: list[dict[str, Any]],
    metric: str,
    source_id: str,
    strategy_id: str | None,
) -> tuple[EvidenceItem, ...]:
    found: list[EvidenceItem] = []
    for record in records:
        identifier = _experiment_id(record)
        if identifier == source_id:
            continue
        if strategy_id and _strategy_id(record) != strategy_id:
            continue
        cost = _number(_metrics(record).get(metric))
        net = _number(_metrics(record).get("net_return"))
        if cost is None or net is None or abs(net) <= 0:
            continue
        ratio = cost / abs(net)
        if ratio <= COST_TO_RETURN_RATIO:
            found.append(
                EvidenceItem(
                    identifier,
                    "metric",
                    f"ratio {metric}/|net_return|={ratio:.2f} en otra ventana de la misma estrategia",
                    ratio,
                )
            )
    return tuple(found)


def _experiment_issues(records: list[dict[str, Any]]) -> list[Issue]:
    issues: list[Issue] = []
    for record in records:
        identifier = _experiment_id(record)
        metrics = _metrics(record)

        trades = _number(metrics.get("total_trades"))
        if trades is not None and trades < EVIDENCE_MIN_TRADES:
            issues.append(
                Issue(
                    code="LOW_TRADE_COUNT",
                    severity="HIGH",
                    observation=(
                        f"{identifier} registra {trades:g} operaciones; por debajo del mínimo de "
                        f"evidencia ({EVIDENCE_MIN_TRADES}), esta evaluación no sostiene "
                        "conclusiones fiables por sí sola."
                    ),
                    supporting_evidence=(
                        EvidenceItem(
                            identifier,
                            "metric",
                            f"total_trades={trades:g} < evidence_min_trades={EVIDENCE_MIN_TRADES}",
                            trades,
                        ),
                    ),
                    # Contradicción válida: otra ventana OOS de la MISMA estrategia con
                    # suficiencia. Un experimento distinto no cuestiona este hallazgo.
                    contradicting_evidence=_counterexamples(
                        records,
                        "total_trades",
                        lambda v: v >= EVIDENCE_MIN_TRADES,
                        identifier,
                        _strategy_id(record),
                    ),
                    assumptions=(
                        "total_trades refleja operaciones cerradas en el periodo evaluado.",
                        "La suficiencia se juzga con evidence_min_trades, no con el mínimo técnico de selección.",
                    ),
                    recommendation=("Ampliar la ventana OOS o revisar las condiciones de entrada."),
                    source_ids=(identifier,),
                )
            )

        drawdown = _number(metrics.get("max_drawdown"))
        if drawdown is not None and abs(drawdown) > HIGH_DRAWDOWN:
            issues.append(
                Issue(
                    code="HIGH_DRAWDOWN",
                    severity="MEDIUM",
                    observation=(
                        f"{identifier} presenta max_drawdown={drawdown:g}, por encima del "
                        f"umbral de referencia {HIGH_DRAWDOWN:g}."
                    ),
                    supporting_evidence=(
                        EvidenceItem(identifier, "metric", f"max_drawdown={drawdown:g}", drawdown),
                    ),
                    contradicting_evidence=_counterexamples(
                        records,
                        "max_drawdown",
                        lambda v: abs(v) <= HIGH_DRAWDOWN,
                        identifier,
                        _strategy_id(record),
                    ),
                    assumptions=("El drawdown se mide sobre el equity del periodo evaluado.",),
                    recommendation=("Comparar configuraciones con control de drawdown antes de seleccionar."),
                    source_ids=(identifier,),
                )
            )

        net = _number(metrics.get("net_return"))
        for metric, code in (("total_fees", "FEE_SENSITIVITY"), ("total_slippage", "SLIPPAGE_SENSITIVITY")):
            cost = _number(metrics.get(metric))
            if cost is None or cost <= 0 or net is None or abs(net) <= 0:
                continue
            ratio = cost / abs(net)
            if ratio > COST_TO_RETURN_RATIO:
                issues.append(
                    Issue(
                        code=code,
                        severity="MEDIUM",
                        observation=(
                            f"{identifier}: {metric}={cost:g} frente a net_return={net:g} "
                            f"(ratio {ratio:.2f}); los costes pueden dominar el resultado."
                        ),
                        supporting_evidence=(
                            EvidenceItem(identifier, "metric", f"{metric}={cost:g}", cost),
                            EvidenceItem(identifier, "metric", f"net_return={net:g}", net),
                        ),
                        contradicting_evidence=_cost_counterexamples(
                            records, metric, identifier, _strategy_id(record)
                        ),
                        assumptions=("Ambas cifras corresponden al mismo periodo y configuración.",),
                        recommendation=("Repetir la evaluación con distintas suposiciones de coste."),
                        source_ids=(identifier,),
                    )
                )
    return issues


def analyze_fold_stability(folds: list[dict[str, Any]]) -> dict[str, Any]:
    """Describe dispersion and observation count without inventing series."""

    valid = [f for f in folds if not f.get("invalid_reason")]
    invalid = [
        {"fold": f.get("fold_id"), "reason": f.get("invalid_reason")}
        for f in folds
        if f.get("invalid_reason")
    ]
    result: dict[str, Any] = {
        "n_folds": len(folds),
        "n_valid_folds": len(valid),
        "invalid_folds": invalid,
        "metrics": {},
        "method_note": (
            "Media, dispersión y número de observaciones se reportan por separado; "
            "no se construye una serie OOS concatenada."
        ),
    }
    for key in AGG_METRICS:
        values = [
            v
            for f in valid
            if (v := _number((f.get("oos_metrics") or {}).get(key))) is not None
        ]
        if not values:
            result["metrics"][key] = {"n": 0}
            continue
        mean = sum(values) / len(values)
        std = math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))
        result["metrics"][key] = {
            "n": len(values),
            "mean": mean,
            "std": std,
            "min": min(values),
            "max": max(values),
            "range": max(values) - min(values),
            "positive": sum(1 for v in values if v > 0),
            "negative": sum(1 for v in values if v < 0),
            "dispersion_ratio": std / abs(mean) if mean != 0 else None,
        }

    returns = result["metrics"].get("net_return", {})
    result["positive_folds"] = int(returns.get("positive", 0))
    result["negative_folds"] = int(returns.get("negative", 0))
    result["few_folds"] = len(valid) < 3
    ratio = returns.get("dispersion_ratio")
    result["high_dispersion"] = bool(ratio is not None and ratio >= HIGH_DISPERSION_RATIO)
    dominant = False
    if returns.get("n", 0) >= 2:
        max_value = returns["max"]
        others = [
            v
            for f in valid
            if (v := _number((f.get("oos_metrics") or {}).get("net_return"))) is not None
            and v != max_value
        ]
        dominant = bool(max_value > 0 and max_value > 2 * sum(v for v in others if v > 0))
    result["dominant_fold"] = dominant
    result["reliable"] = len(valid) >= 3 and not dominant and not result["high_dispersion"]
    return result


def _contains_regime_breakdown(value: Any) -> bool:
    markers = ("by_regime", "regime_metrics", "regime_breakdown", "metrics_by_regime")
    if isinstance(value, dict):
        return any(k in markers for k in value) or any(_contains_regime_breakdown(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_regime_breakdown(v) for v in value)
    return False


def analyze_regime_evidence(
    summaries: list[dict[str, Any]],
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    available = _contains_regime_breakdown(summaries) or _contains_regime_breakdown(records)
    return {
        "available": available,
        "proposal_needed": not available,
        "note": (
            "Existen métricas desglosadas por régimen."
            if available
            else "No existen métricas desglosadas por régimen en los registros persistidos; "
            "no se fabrican. Se propone un experimento para obtenerlas."
        ),
    }


def compare_configurations(
    store: Any,
    experiment_ids: list[str],
) -> list[dict[str, Any]]:
    """Compare compatible experiments using the real ExperimentStore warnings."""

    records = {identifier: store.load(identifier) for identifier in experiment_ids}
    fields = ("strategy", "regime_config", "runner_config", "timeframe")
    comparisons: list[dict[str, Any]] = []
    for index, first in enumerate(experiment_ids):
        for second in experiment_ids[index + 1 :]:
            comparison = store.compare(first, second)
            first_content = records[first].get("content") or {}
            second_content = records[second].get("content") or {}
            changed = [
                name
                for name in fields
                if canonical_bytes(_jsonable(first_content.get(name)))
                != canonical_bytes(_jsonable(second_content.get(name)))
            ]
            comparable = bool(comparison.get("comparable"))
            comparisons.append(
                {
                    "a": first,
                    "b": second,
                    "comparable": comparable,
                    "warnings": list(comparison.get("warnings") or []),
                    "changed_fields": changed,
                    "metric_deltas": comparison.get("metrics") or {},
                    "causal_attribution_allowed": comparable and len(changed) == 1,
                    "note": (
                        "No se atribuye causalidad: existen incompatibilidades o varios campos cambiados."
                        if not (comparable and len(changed) == 1)
                        else "Un único campo comparable cambió; sigue siendo una observación, no una prueba causal."
                    ),
                }
            )
    return comparisons


def _stability_issues(
    summary: dict[str, Any],
    stability: dict[str, Any],
    records: list[dict[str, Any]],
) -> list[Issue]:
    issues: list[Issue] = []
    research_id = str(summary.get("research_id") or "desconocida")
    evidence = (
        EvidenceItem(research_id, "fold", f"{stability['n_valid_folds']} folds OOS válidos"),
    )
    if stability["few_folds"]:
        issues.append(
            Issue(
                code="FEW_FOLDS",
                severity="MEDIUM",
                observation=(
                    f"{research_id} dispone de {stability['n_valid_folds']} folds OOS válidos; "
                    "los resultados dependen de pocas observaciones."
                ),
                supporting_evidence=evidence,
                contradicting_evidence=(),
                assumptions=("Cada fold válido corresponde a una ventana OOS distinta.",),
                recommendation=("Ampliar el número de folds antes de sacar conclusiones."),
                source_ids=(research_id,),
            )
        )
    if stability["high_dispersion"] or (stability["positive_folds"] > 0 and stability["negative_folds"] > 0):
        returns = stability["metrics"].get("net_return", {})
        issues.append(
            Issue(
                code="FOLD_INSTABILITY",
                severity="HIGH",
                observation=(
                    f"{research_id}: {stability['positive_folds']} folds positivos y "
                    f"{stability['negative_folds']} negativos; "
                    f"std={returns.get('std')} sobre {returns.get('n')} observaciones."
                ),
                supporting_evidence=(
                    EvidenceItem(
                        research_id,
                        "fold_distribution",
                        f"net_return mean={returns.get('mean')}, std={returns.get('std')}",
                        returns.get("std"),
                    ),
                ),
                contradicting_evidence=tuple(
                    EvidenceItem(
                        _experiment_id(r),
                        "metric",
                        f"net_return={value:g} en otro experimento",
                        value,
                    )
                    for r in records
                    if (value := _number(_metrics(r).get("net_return"))) is not None and value > 0
                )[:4],
                assumptions=("Las ventanas OOS son independientes y comparables.",),
                recommendation=("Controlar régimen y costes en nuevas ventanas OOS independientes."),
                source_ids=(research_id,),
            )
        )
    if stability["dominant_fold"]:
        issues.append(
            Issue(
                code="DOMINANT_FOLD",
                severity="MEDIUM",
                observation=(
                    f"{research_id}: un fold domina el resultado agregado; el promedio no es representativo."
                ),
                supporting_evidence=evidence,
                contradicting_evidence=(),
                assumptions=("La contribución se mide sobre net_return por fold.",),
                recommendation=("Informar mediana y rango junto a la media en futuras evaluaciones."),
                source_ids=(research_id,),
            )
        )

    exploratory = ((summary.get("exploration") or {}).get("research") or [])
    exploratory_returns = [
        value
        for item in exploratory
        if (value := _number((item.get("metrics") or {}).get("net_return"))) is not None
    ]
    oos_mean = _number(((summary.get("validation") or {}).get("aggregate_oos") or {}).get("net_return_mean"))
    if exploratory_returns and oos_mean is not None:
        local_mean = sum(exploratory_returns) / len(exploratory_returns)
        if abs(local_mean - oos_mean) > LARGE_OOS_GAP:
            issues.append(
                Issue(
                    code="EXPLORATORY_OOS_GAP",
                    severity="HIGH",
                    observation=(
                        f"{research_id}: media exploratoria {local_mean:g} frente a media OOS "
                        f"{oos_mean:g}; la selección pudo ajustarse al segmento de descubrimiento."
                    ),
                    supporting_evidence=(
                        EvidenceItem(research_id, "exploratory", f"media exploratoria={local_mean:g}", local_mean),
                        EvidenceItem(research_id, "oos", f"media OOS={oos_mean:g}", oos_mean),
                    ),
                    contradicting_evidence=(),
                    assumptions=("Ambas medias usan net_return sobre periodos distintos.",),
                    recommendation=("Nueva selección con criterios explícitos y OOS no reutilizado."),
                    source_ids=(research_id,),
                )
            )
    return issues


def diagnose(
    summaries: list[dict[str, Any]],
    records: list[dict[str, Any]],
    comparisons: tuple[dict[str, Any], ...] = (),
) -> Diagnosis:
    """Run all deterministic analyzers over persisted summaries and experiments."""

    issues = list(_experiment_issues(records))
    by_research: dict[str, Any] = {}
    all_folds: list[dict[str, Any]] = []
    for summary in summaries:
        folds = list((summary.get("validation") or {}).get("folds") or [])
        all_folds.extend(folds)
        stability = analyze_fold_stability(folds)
        by_research[str(summary.get("research_id") or "desconocida")] = stability
        issues.extend(_stability_issues(summary, stability, records))
        if summary.get("status") == "INCOMPLETE":
            issues.append(
                Issue(
                    code="INCOMPLETE_RESEARCH",
                    severity="MEDIUM",
                    observation=(
                        f"{summary.get('research_id')} quedó incompleta en "
                        f"{summary.get('stage_failed')}: {summary.get('error')}"
                    ),
                    supporting_evidence=(
                        EvidenceItem(
                            str(summary.get("research_id")),
                            "status",
                            f"status=INCOMPLETE, stage_failed={summary.get('stage_failed')}",
                        ),
                    ),
                    contradicting_evidence=(),
                    assumptions=("El resumen incompleto se conservó con su estado original.",),
                    recommendation=("Corregir la configuración temporal y repetir la investigación."),
                    source_ids=(str(summary.get("research_id")),),
                )
            )

    regime = analyze_regime_evidence(summaries, records)
    if regime["proposal_needed"]:
        issues.append(
            Issue(
                code="NO_REGIME_BREAKDOWN",
                severity="MEDIUM",
                observation=regime["note"],
                supporting_evidence=(
                    EvidenceItem("store", "capability_gap", "sin métricas por régimen en registros persistidos"),
                ),
                contradicting_evidence=(),
                assumptions=("La ausencia en el store implica ausencia de evidencia disponible.",),
                recommendation=("Proponer una investigación que registre resultados por régimen."),
                source_ids=("store",),
            )
        )

    return Diagnosis(
        n_research=len(summaries),
        n_experiments=len(records),
        n_oos_folds=len(all_folds),
        n_incomplete=sum(1 for s in summaries if s.get("status") == "INCOMPLETE"),
        issues=tuple(issues),
        stability={
            "combined": analyze_fold_stability(all_folds),
            "by_research": by_research,
            "regimes": regime,
        },
        comparisons=tuple(comparisons),
        thresholds=dict(RULE_CONFIGURATION),
    )


# ---------------------------------------------------------------------------
# Hypothesis engine
# ---------------------------------------------------------------------------

_TEMPLATES: dict[str, dict[str, Any]] = {
    "LOW_TRADE_COUNT": {
        "title": "La escasez de operaciones es una limitación persistente de la estrategia",
        "question": "¿Se mantiene la insuficiencia de operaciones en ventanas OOS independientes?",
        "experiment": (
            "Repetir la evaluación en una ventana OOS independiente con periodo, datos y "
            "costes comparables."
        ),
        "parameters": ("test_size", "step", "entry_min_confirmations"),
        "criteria": (
            "total_trades por ventana OOS",
            "comparabilidad de periodo, datos y costes",
            "número de ventanas independientes",
        ),
        "falsification": (
            "Una ventana OOS independiente de la misma estrategia alcanza total_trades >= "
            "evidence_min_trades con periodo y costes comparables; la insuficiencia persistente "
            "queda refutada."
        ),
        "required": ("OHLCV histórico", "ventanas OOS no utilizadas en selección"),
        "outcomes": {
            "SUPPORTED": (
                "Varias ventanas OOS independientes de la misma estrategia presentan "
                "total_trades < evidence_min_trades y la comparación sigue sin concluir."
            ),
            "REJECTED": (
                "Una ventana OOS comparable alcanza total_trades >= evidence_min_trades y "
                "permite comparar métricas con suficiencia."
            ),
            "INCONCLUSIVE": (
                "Solo hay una ventana disponible o la ventana adicional no es comparable "
                "por periodo, datos o costes."
            ),
        },
    },
    "HIGH_DRAWDOWN": {
        "title": "El drawdown elevado es una propiedad persistente de la configuración",
        "question": "¿Se mantiene el drawdown por encima del umbral en ventanas OOS independientes?",
        "experiment": "Comparar la misma estrategia con control de drawdown en la selección.",
        "parameters": ("max_drawdown", "allowed_regimes", "exit_conditions"),
        "criteria": ("max_drawdown por fold", "net_return y Sharpe por fold"),
        "falsification": (
            "El drawdown cae por debajo de high_drawdown en una ventana OOS comparable sin "
            "empeorar el resto de métricas; la persistencia queda refutada."
        ),
        "required": ("OHLCV histórico", "métricas OOS por fold"),
        "outcomes": {
            "SUPPORTED": "El drawdown supera el umbral en varias ventanas OOS independientes.",
            "REJECTED": "El drawdown se mantiene por debajo del umbral en una ventana OOS comparable.",
            "INCONCLUSIVE": "No hay ventanas OOS comparables o faltan métricas de drawdown.",
        },
    },
    "FEE_SENSITIVITY": {
        "title": "Los costes dominan de forma persistente el resultado neto",
        "question": "¿Se mantiene la sensibilidad a comisiones fuera de la muestra?",
        "experiment": "Evaluar la misma estrategia con distintos niveles de comisión.",
        "parameters": ("fee", "slippage", "step"),
        "criteria": ("ratio total_fees/|net_return| < cost_to_return_ratio", "estabilidad entre folds"),
        "falsification": (
            "El ratio total_fees/|net_return| cae por debajo del umbral en una ventana OOS "
            "comparable; la sensibilidad persistente a comisiones queda refutada."
        ),
        "required": ("configuración de costes persistida", "ventanas OOS independientes"),
        "outcomes": {
            "SUPPORTED": "El ratio supera el umbral en varias ventanas OOS independientes.",
            "REJECTED": "El ratio se mantiene bajo en una ventana OOS comparable.",
            "INCONCLUSIVE": "Falta net_return finito o una ventana OOS comparable.",
        },
    },
    "SLIPPAGE_SENSITIVITY": {
        "title": "El slippage domina de forma persistente el resultado neto",
        "question": "¿Persiste el efecto del slippage fuera de la muestra?",
        "experiment": "Repetir la evaluación variando slippage con el resto de parámetros fijos.",
        "parameters": ("slippage", "step", "test_size"),
        "criteria": (
            "ratio total_slippage/|net_return| < cost_to_return_ratio",
            "consistencia entre folds",
        ),
        "falsification": (
            "El ratio total_slippage/|net_return| cae por debajo del umbral en una ventana OOS "
            "comparable; la sensibilidad persistente queda refutada."
        ),
        "required": ("configuración de slippage persistida", "ventanas OOS independientes"),
        "outcomes": {
            "SUPPORTED": "El ratio supera el umbral en varias ventanas OOS independientes.",
            "REJECTED": "El ratio se mantiene bajo en una ventana OOS comparable.",
            "INCONCLUSIVE": "Falta net_return finito o una ventana OOS comparable.",
        },
    },
    "FOLD_INSTABILITY": {
        "title": "El resultado OOS depende del periodo evaluado",
        "question": "¿Es estable el resultado entre ventanas OOS independientes?",
        "experiment": (
            "Comparar el comportamiento controlando periodo y costes, con desglose por régimen "
            "cuando los datos lo permitan."
        ),
        "parameters": ("allowed_regimes", "initial_train_size", "test_size", "gap"),
        "criteria": ("dispersion_ratio < high_dispersion_ratio", "signo por fold documentado"),
        "falsification": (
            "Las diferencias entre folds desaparecen en ventanas OOS independientes y la "
            "dispersión cae por debajo de high_dispersion_ratio; la dependencia del periodo "
            "queda refutada."
        ),
        "required": ("ventanas OOS múltiples", "métricas por fold", "régimen por barra"),
        "outcomes": {
            "SUPPORTED": (
                "La dispersión se mantiene por encima del umbral y el signo cambia entre "
                "ventanas OOS independientes."
            ),
            "REJECTED": (
                "La dispersión cae por debajo del umbral y el signo se mantiene en ventanas "
                "OOS independientes."
            ),
            "INCONCLUSIVE": "No hay suficientes folds independientes o los periodos no son comparables.",
        },
    },
    "FEW_FOLDS": {
        "title": "El resultado agregado depende de demasiados pocos folds",
        "question": "¿Se mantiene el resultado al añadir ventanas OOS independientes?",
        "experiment": "Ampliar el número de folds respetando gap, warmup y separación temporal.",
        "parameters": ("initial_train_size", "test_size", "step", "min_folds"),
        "criteria": ("número de folds independientes", "signo y dispersión del agregado"),
        "falsification": (
            "Al añadir folds OOS independientes, el agregado conserva su signo y la dispersión "
            "no crece; la dependencia de pocos folds queda refutada."
        ),
        "required": ("historial suficiente", "restricciones temporales verificadas"),
        "outcomes": {
            "SUPPORTED": "El agregado cambia de signo o la dispersión crece al añadir folds.",
            "REJECTED": "El agregado conserva signo y dispersión al añadir folds independientes.",
            "INCONCLUSIVE": "No existen folds adicionales comparables o las ventanas se solapan.",
        },
    },
    "DOMINANT_FOLD": {
        "title": "El promedio está sesgado por un único fold",
        "question": "¿Es representativo el resultado una vez excluido el fold dominante?",
        "experiment": "Recalcular agregados informando media, rango y contribución por fold.",
        "parameters": ("test_size", "step", "min_folds"),
        "criteria": ("contribución máxima < 2x la suma de las restantes", "rango reportado"),
        "falsification": (
            "La contribución se reparte entre folds en OOS independiente y el agregado no "
            "cambia al excluir el mayor; el sesgo de dominancia queda refutado."
        ),
        "required": ("métricas por fold", "ventanas OOS independientes"),
        "outcomes": {
            "SUPPORTED": "Un fold sigue dominando el agregado en ventanas independientes.",
            "REJECTED": "La contribución se reparte y el agregado es estable sin el fold mayor.",
            "INCONCLUSIVE": "No hay métricas por fold o no hay ventanas comparables.",
        },
    },
    "EXPLORATORY_OOS_GAP": {
        "title": "La selección exploratoria está ajustada al segmento de descubrimiento",
        "question": "¿Se sostiene la mejora exploratoria fuera del segmento de selección?",
        "experiment": (
            "Seleccionar con criterios explícitos en el descubrimiento y evaluar una sola vez "
            "en OOS nuevo."
        ),
        "parameters": ("research_fraction", "criteria", "max_candidates"),
        "criteria": ("diferencia exploratoria-OOS <= large_oos_gap", "global_candidate_validated=false"),
        "falsification": (
            "La brecha desaparece en un segmento OOS nuevo no usado en selección; el "
            "sobreajuste al descubrimiento queda refutado."
        ),
        "required": ("segmentos separados", "resultados OOS no reutilizados"),
        "outcomes": {
            "SUPPORTED": "La brecha se mantiene en un segmento OOS nuevo no usado en selección.",
            "REJECTED": "La brecha desaparece en ese segmento OOS nuevo.",
            "INCONCLUSIVE": "No existe un segmento OOS nuevo comparable.",
        },
    },
    "INCOMPLETE_RESEARCH": {
        "title": "La investigación incompleta se debe a restricciones temporales",
        "question": "¿Es ejecutable la configuración tras corregir la causa registrada?",
        "experiment": "Validar la configuración temporal antes de repetir la investigación.",
        "parameters": ("initial_train_size", "step", "gap", "warmup_bars"),
        "criteria": ("step >= test_size + warmup_bars", "estado COMPLETED"),
        "falsification": (
            "La configuración corregida completa todas las etapas; el origen temporal de la "
            "falla queda refutado."
        ),
        "required": ("resumen INCOMPLETE persistido", "número de filas del dataset"),
        "outcomes": {
            "SUPPORTED": "La configuración corregida vuelve a fallar en la misma etapa temporal.",
            "REJECTED": "La configuración corregida alcanza estado COMPLETED.",
            "INCONCLUSIVE": "No se dispone del número de filas o del error original.",
        },
    },
    "NO_REGIME_BREAKDOWN": {
        "title": "El comportamiento depende del régimen de mercado",
        "question": "¿Existen diferencias de rendimiento entre regímenes?",
        "experiment": (
            "Obtener evidencia desglosada por régimen controlando periodo y costes; no se "
            "afirma diferencia alguna hasta disponer de esa evidencia."
        ),
        "parameters": ("allowed_regimes", "adx_threshold", "atr_norm_threshold", "ema_span"),
        "criteria": ("métricas por régimen con n >= evidence_min_trades", "ventanas OOS independientes"),
        "falsification": (
            "Con métricas desglosadas en ventanas OOS independientes, las diferencias entre "
            "regímenes no se mantienen; la hipótesis queda refutada."
        ),
        "required": ("detección de regímenes por barra", "métricas desglosadas por régimen"),
        "outcomes": {
            "SUPPORTED": "Las diferencias por régimen se mantienen en ventanas OOS independientes.",
            "REJECTED": "Las diferencias no se mantienen con evidencia desglosada disponible.",
            "INCONCLUSIVE": "No existen métricas desglosadas por régimen; no se fabrican.",
        },
    },
}


def _normalize_conditions(values: Any) -> tuple[str, ...]:
    """Repair legacy char-split conditions without altering stored artifacts."""

    items = list(values or ())
    if items and all(isinstance(item, str) and len(item) == 1 for item in items):
        return ("".join(items),)
    return tuple(str(item) for item in items)


def _merge_evidence(issues: list[Issue], field_name: str, limit: int) -> tuple[EvidenceItem, ...]:
    collected: list[EvidenceItem] = []
    seen: set[tuple[str, str]] = set()
    for issue in issues:
        for item in getattr(issue, field_name):
            key = (item.source, item.statement)
            if key in seen:
                continue
            seen.add(key)
            collected.append(item)
            if len(collected) >= limit:
                return tuple(collected)
    return tuple(collected)


def generate_hypotheses(diagnosis: Diagnosis) -> tuple[Hypothesis, ...]:
    """Create structured hypotheses strictly from diagnosed evidence.

    Repeated instances of the same weakness are merged into one hypothesis so
    that evidence is aggregated instead of duplicated.
    """

    folds = diagnosis.stability.get("combined", {}).get("n_valid_folds", 0)
    grouped: dict[str, list[Issue]] = {}
    for issue in diagnosis.issues:
        if issue.code in _TEMPLATES:
            grouped.setdefault(issue.code, []).append(issue)

    hypotheses: list[Hypothesis] = []
    for code, group in grouped.items():
        template = _TEMPLATES[code]
        representative = group[0]
        severity_order = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
        priority = max((i.severity for i in group), key=lambda s: severity_order.get(s, 0))
        source_ids = tuple(dict.fromkeys(sid for i in group for sid in i.source_ids))
        supporting = _merge_evidence(group, "supporting_evidence", 8)
        contradicting = _merge_evidence(group, "contradicting_evidence", 4)
        observation = representative.observation
        if len(group) > 1:
            observation += f" Patrón repetido en {len(group)} registros persistidos."

        assumptions = tuple(dict.fromkeys(a for i in group for a in i.assumptions))
        uncertainty = (
            f"{priority}: basado en {len(group)} hallazgos y {len(supporting)} observaciones "
            f"sobre {folds} folds OOS agregados. "
            + (
                "Existe evidencia contraria registrada; la hipótesis no está confirmada."
                if contradicting
                else "No hay evidencia contraria disponible; eso no confirma la hipótesis."
            )
        )
        hypothesis = Hypothesis(
            hypothesis_id="",
            title=str(template["title"]),
            research_question=str(template["question"]),
            observation=observation,
            supporting_evidence=supporting,
            contradicting_evidence=contradicting,
            assumptions=assumptions,
            uncertainty=uncertainty,
            proposed_experiment=str(template["experiment"]),
            parameters_to_test=tuple(template["parameters"]),
            evaluation_criteria=tuple(template["criteria"]),
            falsification_conditions=_normalize_conditions(template["falsification"]),
            required_data=tuple(template["required"]),
            outcome_criteria=dict(template["outcomes"]),
            priority=priority,
            status="PROPOSED",
            source_issue_code=code,
            source_ids=source_ids,
        )
        object.__setattr__(
            hypothesis,
            "hypothesis_id",
            _stable_id(
                "HYP-",
                {
                    "code": code,
                    "title": hypothesis.title,
                    "source_ids": _jsonable(source_ids),
                },
            ),
        )
        hypotheses.append(hypothesis)
    return tuple(hypotheses)


def hypothesis_from_dict(payload: dict[str, Any]) -> Hypothesis:
    """Rebuild a Hypothesis from its persisted plain representation."""

    def evidence(key: str) -> tuple[EvidenceItem, ...]:
        return tuple(
            EvidenceItem(
                source=str(item["source"]),
                kind=str(item["kind"]),
                statement=str(item["statement"]),
                value=item.get("value"),
            )
            for item in payload.get(key) or ()
        )

    return Hypothesis(
        hypothesis_id=str(payload["hypothesis_id"]),
        title=str(payload["title"]),
        research_question=str(payload["research_question"]),
        observation=str(payload["observation"]),
        supporting_evidence=evidence("supporting_evidence"),
        contradicting_evidence=evidence("contradicting_evidence"),
        assumptions=tuple(payload.get("assumptions") or ()),
        uncertainty=str(payload.get("uncertainty") or ""),
        proposed_experiment=str(payload.get("proposed_experiment") or ""),
        parameters_to_test=tuple(payload.get("parameters_to_test") or ()),
        evaluation_criteria=tuple(payload.get("evaluation_criteria") or ()),
        falsification_conditions=_normalize_conditions(payload.get("falsification_conditions")),
        required_data=tuple(payload.get("required_data") or ()),
        outcome_criteria=dict(payload.get("outcome_criteria") or {}),
        priority=str(payload.get("priority") or "MEDIUM"),
        status=str(payload.get("status") or "PROPOSED"),
        source_issue_code=str(payload.get("source_issue_code") or ""),
        source_ids=tuple(payload.get("source_ids") or ()),
    )


# ---------------------------------------------------------------------------
# Experiment planner
# ---------------------------------------------------------------------------


def strategy_spec_from_payload(payload: dict[str, Any]) -> StrategySpec:
    """Rebuild a real StrategySpec from a persisted strategy payload."""

    def conditions(key: str) -> tuple[Condition, ...]:
        return tuple(
            Condition(column=str(c["column"]), op=cast(Operator, str(c["op"])), value=c["value"])
            for c in payload.get(key) or ()
        )

    return StrategySpec(
        id=str(payload["id"]),
        name=str(payload.get("name") or payload["id"]),
        direction=cast(Direction, str(payload.get("direction") or "long")),
        allowed_regimes=tuple(payload.get("allowed_regimes") or ()),
        entry_long=conditions("entry_long"),
        entry_short=conditions("entry_short"),
        exit_conditions=conditions("exit_conditions"),
        entry_min_confirmations=int(payload.get("entry_min_confirmations", 1)),
        exit_match=cast(ExitMatch, str(payload.get("exit_match") or "any")),
        abstain_on_missing_data=bool(payload.get("abstain_on_missing_data", True)),
    )


def regime_config_from_payload(payload: dict[str, Any]) -> RegimeConfig:
    keys = (
        "adx_period",
        "atr_period",
        "ema_span",
        "adx_threshold",
        "atr_norm_threshold",
        "high_vol_over_trend",
    )
    values = {key: payload[key] for key in keys if key in payload}
    return RegimeConfig(**values)


def propose_grid(spec: StrategySpec) -> SearchGrid:
    """Propose variations of observed parameters; these are candidates, not results."""

    values: dict[tuple[str, str], tuple[float | str, ...]] = {}
    for condition in (*spec.entry_long, *spec.entry_short):
        if isinstance(condition.value, (int, float)) and not isinstance(condition.value, bool):
            base = float(condition.value)
            values[(condition.column, condition.op)] = (base * 0.9, base, base * 1.1)
    return SearchGrid(
        condition_values=values,
        allowed_regimes=(spec.allowed_regimes,) if spec.allowed_regimes else (),
    )


def _walkforward_sizes(n_rows: int | None) -> tuple[int, int, int, int, int, int, int]:
    """Propose fold sizing that fits the available historical rows."""

    if not isinstance(n_rows, int) or isinstance(n_rows, bool) or n_rows <= 0:
        return 200, 60, 100, 40, 60, 3, 30
    if n_rows >= 220:
        train = min(200, max(160, int(n_rows * 0.45)))
        runner_min_rows = 30
    else:
        train = max(40, int(n_rows * 0.5))
        runner_min_rows = max(2, train // 6)
    test = max(20, min(60, n_rows // 6))
    warmup = max(10, min(40, n_rows // 15))
    step = test + warmup
    min_obs = max(10, min(60, train // 3))
    return train, test, step, warmup, min_obs, 3, runner_min_rows


def _quality_gate(
    quality_report: dict[str, Any] | None,
    dataset_hash: str | None,
    errors: list[str],
) -> dict[str, Any] | None:
    """Block execution for non-eligible or stale datasets; return a trace ref."""

    if quality_report is None:
        if dataset_hash:
            errors.append(
                "El dataset no tiene un informe de calidad vigente; se requiere nueva validación."
            )
        return None
    content = quality_report.get("content")
    payload = content if isinstance(content, dict) else quality_report
    status = str(payload.get("eligibility_status") or "UNKNOWN")
    report_hash = str(payload.get("dataset_sha256") or "")
    validator = payload.get("validator_identity") or {}
    reference = {
        "report_id": payload.get("report_id") or quality_report.get("report_id"),
        "dataset_sha256": report_hash,
        "eligibility_status": status,
        "validator_identity_hash": validator.get("identity_hash")
        if isinstance(validator, dict)
        else None,
    }
    if status == "BLOCKED":
        reasons = "; ".join(str(r) for r in (payload.get("blocking_reasons") or [])[:3])
        errors.append(f"Dataset BLOCKED por calidad de datos: {reasons or 'sin detalle'}")
    elif status not in {"PASS", "PASS_WITH_WARNINGS"}:
        errors.append(f"Estado de calidad no apto para investigación: {status}")
    if dataset_hash and report_hash and dataset_hash != report_hash:
        errors.append("El dataset cambió desde el informe de calidad; se requiere nueva validación.")
    return reference


def plan_experiment(
    hypothesis: Hypothesis,
    *,
    base_strategy_payload: dict[str, Any] | None,
    regime_payload: dict[str, Any] | None = None,
    timeframe: str = "1h",
    n_rows: int | None = None,
    store_root: str | Path = "data/research",
    max_candidates: int = 8,
    quality_report: dict[str, Any] | None = None,
    dataset_sha256: str | None = None,
) -> ExperimentProposal:
    """Convert a hypothesis into a validated proposal using existing APIs.

    This function never calls run_research or explore; it only builds and
    validates typed configurations.
    """

    research_id = f"hyp_{hypothesis.hypothesis_id.lower().replace('-', '_')}"
    errors: list[str] = []

    if not base_strategy_payload:
        errors.append("No hay estrategia base persistida en la evidencia; no se inventa una.")
        spec = None
    else:
        try:
            spec = strategy_spec_from_payload(base_strategy_payload)
        except (KeyError, TypeError, ValueError) as exc:
            errors.append(f"estrategia base no reconstruible: {exc}")
            spec = None

    regime = None
    if regime_payload:
        try:
            regime = regime_config_from_payload(regime_payload)
        except (TypeError, ValueError) as exc:
            errors.append(f"configuración de régimen no reconstruible: {exc}")
            regime = RegimeConfig()
    if regime is None:
        regime = RegimeConfig()

    grid = propose_grid(spec) if spec is not None else SearchGrid()
    # SELECTION_MIN_TRADES is the technical floor allowing a configuration to
    # participate; EVIDENCE_MIN_TRADES is a separate sufficiency threshold used
    # by the analyzer. They must not be conflated.
    selection = SelectionCriteria(
        min_trades=SELECTION_MIN_TRADES,
        max_drawdown=HIGH_DRAWDOWN,
        objective="sharpe",
    )
    train, test_base, step_base, warmup_base, min_obs_base, min_folds, runner_min_rows = _walkforward_sizes(
        n_rows
    )
    try:
        required = required_warmup(spec, regime) if spec is not None else 0
    except (ValueError, TypeError):
        required = warmup_base
    warmup = max(warmup_base, int(required))
    test = max(test_base, warmup + 2)
    step = max(step_base, test + warmup)
    min_obs = min(test, max(min_obs_base, warmup + 1))
    walk_forward = WalkForwardSpec(
        validation_id=f"{research_id}_wf",
        mode="expanding",
        initial_train_size=train,
        train_window=train,
        test_size=test,
        step=step,
        gap=5,
        warmup_bars=warmup,
        min_obs_per_window=min_obs,
        min_folds=min_folds,
        max_candidates=max_candidates,
        criteria=selection,
    )
    runner_config = RunnerConfig(
        experiment_id=f"{research_id}_runner",
        timeframe=timeframe or "1h",
        min_rows=runner_min_rows,
        regime_config=regime,
    )
    config = None
    bounds: dict[str, Any] = {}
    if spec is not None:
        config = ResearchConfig(
            research_id=research_id,
            base_spec=spec,
            grid=grid,
            runner_config=runner_config,
            walk_forward=walk_forward,
            selection=selection,
            max_candidates=max_candidates,
            timeframe=timeframe or "1h",
            store_root=str(store_root),
        )
        if not isinstance(n_rows, int) or isinstance(n_rows, bool) or n_rows <= 0:
            errors.append("Número de filas del dataset no disponible; no se puede validar la temporalidad.")
        else:
            try:
                probe = replace(config, walk_forward=replace(walk_forward, min_folds=1))
                feasible = len(_temporal_boundaries(probe, n_rows).get("oos_ranges") or [])
                if feasible and feasible < min_folds:
                    walk_forward = replace(walk_forward, min_folds=feasible)
                    config = replace(config, walk_forward=walk_forward)
                bounds = _temporal_boundaries(config, n_rows)
            except (ValueError, TypeError) as exc:
                errors.append(str(exc))

    quality_ref = _quality_gate(quality_report, dataset_sha256, errors)

    return ExperimentProposal(
        hypothesis_id=hypothesis.hypothesis_id,
        research_id=research_id,
        base_strategy=_jsonable(asdict(spec)) if spec is not None else {},
        grid=_jsonable(asdict(grid)),
        runner_config=_jsonable(asdict(runner_config)),
        walk_forward=_jsonable(asdict(walk_forward)),
        selection=_jsonable(asdict(selection)),
        temporal_constraints=bounds,
        metrics_to_evaluate=METRIC_KEYS,
        max_candidates=max_candidates,
        executable=bool(config is not None and not errors),
        validation_errors=tuple(errors),
        config=config,
        quality_report_ref=quality_ref,
    )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

_INTEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def intelligence_root() -> Path:
    return Path(
        os.environ.get("TRADINGAI_INTELLIGENCE_ROOT", "data/intelligence")
    ).expanduser().resolve()


class IntelligenceStore:
    """Immutable, versioned storage for hypotheses, evidence and decisions."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root is not None else intelligence_root()
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("intelligence root must be a directory")

    def _path(self, identifier: str, prefix: str) -> Path:
        if not isinstance(identifier, str) or not _INTEL_ID_PATTERN.fullmatch(identifier):
            raise ValueError("invalid intelligence id")
        path = (self.root / f"{prefix}{identifier}{RECORD_SUFFIX}").resolve()
        if path.parent != self.root:
            raise ValueError("intelligence path escapes the store root")
        return path

    @staticmethod
    def _write(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise DuplicateHypothesisError(f"intelligence record already exists: {path.name}")
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".tmp_intel_", suffix=".json", delete=False
            ) as handle:
                temp_path = Path(handle.name)
                handle.write(canonical_bytes(payload))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()

    def save_hypothesis(
        self,
        hypothesis: Hypothesis,
        *,
        proposal: dict[str, Any] | None = None,
        conclusion: dict[str, Any] | None = None,
    ) -> Path:
        if hypothesis.status not in VALID_STATUSES:
            raise ValueError(f"invalid hypothesis status: {hypothesis.status}")
        content = _content(
            {
                "hypothesis_id": hypothesis.hypothesis_id,
                "hypothesis": hypothesis.to_dict(),
                "evidence": {
                    "supporting": _jsonable([e.to_dict() for e in hypothesis.supporting_evidence]),
                    "contradicting": _jsonable(
                        [e.to_dict() for e in hypothesis.contradicting_evidence]
                    ),
                },
                "source_research_ids": _jsonable(hypothesis.source_ids),
                "source_issue_code": hypothesis.source_issue_code,
                "hypothesis_schema_version": HYPOTHESIS_SCHEMA_VERSION,
                "analyzer_identity": analyzer_identity(),
                "proposal": _jsonable(proposal) if proposal else None,
                "conclusion": _jsonable(conclusion) if conclusion else None,
            }
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        path = self._path(hypothesis.hypothesis_id, HYPOTHESIS_PREFIX)
        self._write(path, payload)
        return path

    def load_hypothesis(self, hypothesis_id: str) -> dict[str, Any]:
        path = self._path(hypothesis_id, HYPOTHESIS_PREFIX)
        if not path.exists():
            raise IntelligenceError(f"hypothesis not found: {hypothesis_id}")
        return self._load(path)

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CorruptIntelligenceError(f"unreadable intelligence record: {path.name}") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise CorruptIntelligenceError("unsupported intelligence schema")
        content = payload.get("content")
        if not isinstance(content, dict):
            raise CorruptIntelligenceError("missing content")
        if content_sha256(content) != payload.get("content_sha256"):
            raise CorruptIntelligenceError("content hash mismatch")
        return payload

    def list_hypotheses(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            p.name[len(HYPOTHESIS_PREFIX) : -len(RECORD_SUFFIX)]
            for p in self.root.glob(f"{HYPOTHESIS_PREFIX}*{RECORD_SUFFIX}")
            if not p.name.startswith(".tmp_")
        )

    def save_decision(
        self,
        hypothesis_id: str,
        *,
        status: str,
        rationale: str,
        conclusion: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status}")
        content = _content(
            {
                "hypothesis_id": hypothesis_id,
                "status": status,
                "rationale": rationale,
                "hypothesis_schema_version": HYPOTHESIS_SCHEMA_VERSION,
                "analyzer_identity": analyzer_identity(),
                "conclusion": _jsonable(conclusion) if conclusion else None,
            }
        )
        decision_id = _stable_id(
            "DEC-",
            {
                "hypothesis_id": hypothesis_id,
                "status": status,
                "rationale": rationale,
                "content_sha256": content_sha256(content),
            },
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "content": content,
            "content_sha256": content_sha256(content),
            "created_at": datetime.now(UTC).isoformat(),
        }
        self._write(self._path(decision_id, DECISION_PREFIX), payload)
        return payload

    def load_decisions(self, hypothesis_id: str) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        decisions: list[dict[str, Any]] = []
        for path in sorted(self.root.glob(f"{DECISION_PREFIX}*{RECORD_SUFFIX}")):
            payload = self._load(path)
            if (payload.get("content") or {}).get("hypothesis_id") == hypothesis_id:
                decisions.append(payload)
        return decisions

    def list_decisions(self) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        return [
            {"decision_id": p.name, **self._load(p)}
            for p in sorted(self.root.glob(f"{DECISION_PREFIX}*{RECORD_SUFFIX}"))
        ]

    def current_status(self, hypothesis_id: str) -> str:
        decisions = self.load_decisions(hypothesis_id)
        if decisions:
            return str(decisions[-1]["content"]["status"])
        hypothesis = self.load_hypothesis(hypothesis_id)
        return str(hypothesis["content"]["hypothesis"]["status"])
