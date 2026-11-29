"""Streamlit research dashboard for TradingAI_BTC.

Historical research only: no broker connection, no orders, no live trading.
The quantitative work is delegated to the accepted research core through
``tradingai.dashboard.service``.
"""

from __future__ import annotations

from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from tradingai.dashboard import service
from tradingai.paper.broker import PaperBroker
from tradingai.research import ml_diagnostics as md
from tradingai.research import ml_experimental_protocol as protocol_candidate_designs_module
from tradingai.research.ml_experiment_execution import ExecutionError
from tradingai.research.ml_experimental_protocol import ProtocolError
from tradingai.research.orchestrator import OrchestratorError

SECTIONS = (
    "Overview",
    "Research Lab",
    "Experiment Explorer",
    "Walk-Forward Validation",
    "Provenance & Diagnostics",
    "Research Intelligence",
    "Market Data Quality",
    "Strategy Intelligence",
    "Trade Analytics",
    "Strategy Performance & Robustness",
    "Execution Cost Stress Testing",
    "ML Training",
    "ML Diagnostics",
    "ML Prediction Evidence",
    "ML Experimental Protocol",
    "ML Experiment Execution",
    "Prediction Evidence R2",
    "Prediction Capture R3",
    "Model Provenance",
    "Temporal Diagnostics",
    "ML Verified Evaluation",
    "Statistical Reliability",
    "Feature Engineering",
    "ML Feature Diagnostics",
    "ML Feature Stability Research",
    "ML Feature Scale Normalization",
    "ML Feature Selection Research",
    "Feature Selection Evidence",
    "Partition Evidence Verification",
    "ML Feature Candidate Validation",
    "Feature Candidate Training",
    "Feature Candidate Preflight",
    "First Controlled Experiment",
    "Feature Evidence Chain",
)


# Legacy helpers retained for compatibility with earlier dashboard tests.
def load_broker(state_path: str = "data/paper_state.json") -> PaperBroker:
    return PaperBroker.load(state_path)


def equity_dataframe(broker: PaperBroker) -> pd.DataFrame:
    if not broker.trades:
        return pd.DataFrame(columns=["timestamp", "equity"])
    rows = [{"pnl": t["pnl"]} for t in broker.trades]
    df = pd.DataFrame(rows)
    df["cumulative"] = df["pnl"].cumsum()
    return df


def candlestick_figure(df: pd.DataFrame) -> go.Figure:
    fig = go.Figure(data=[go.Candlestick(
        x=df["timestamp"], open=df["open"], high=df["high"], low=df["low"], close=df["close"]
    )])
    fig.update_layout(template="plotly_dark", xaxis_rangeslider_visible=False)
    return fig


def timeline_figure(folds: list[dict]) -> go.Figure:
    fig = go.Figure()
    if not folds:
        return fig
    names = [str(f.get("fold_id", "")) for f in folds]
    categories: dict[str, list[tuple[int | None, int | None]]] = {
        "training": [],
        "gap": [],
        "warmup": [],
        "OOS": [],
    }
    for fold in folds:
        train_start = fold.get("train_start")
        train_end = fold.get("train_end")
        oos_start = fold.get("evaluation_start", fold.get("test_start"))
        oos_end = fold.get("evaluation_end", fold.get("test_end"))
        warmup_start = fold.get("warmup_start")
        categories["training"].append((train_start, train_end - 1) if train_start is not None and train_end else (None, None))
        categories["gap"].append((train_end, oos_start - 1) if train_end is not None and oos_start else (None, None))
        categories["warmup"].append((warmup_start, oos_start - 1) if warmup_start is not None and oos_start else (None, None))
        categories["OOS"].append((oos_start, oos_end - 1) if oos_start is not None and oos_end else (None, None))
    colors = {"training": "#2563eb", "gap": "#6b7280", "warmup": "#f59e0b", "OOS": "#16a34a"}
    for name, spans in categories.items():
        starts = [s for s, _ in spans if s is not None]
        lengths = [e - s + 1 for s, e in spans if s is not None and e is not None and e >= s]
        ys = [names[i] for i, (s, e) in enumerate(spans) if s is not None and e is not None and e >= s]
        fig.add_trace(
            go.Bar(
                x=lengths,
                y=ys,
                base=starts,
                orientation="h",
                name=name,
                marker_color=colors[name],
                hovertemplate=f"{name}: %{{x}} filas<br>%{{y}}<extra></extra>",
            )
        )
    fig.update_layout(barmode="stack", title="Ventanas temporales por fold", xaxis_title="Índice de fila", height=280)
    return fig


def metrics_figure(records: list[dict]) -> go.Figure:
    rows = []
    for record in records:
        content = record.get("content", {})
        metrics = content.get("metrics", {}) or {}
        rows.append(
            {
                "experiment": content.get("experiment_id"),
                "net_return": metrics.get("net_return"),
                "max_drawdown": metrics.get("max_drawdown"),
            }
        )
    df = pd.DataFrame(rows).dropna(subset=["experiment"])
    fig = go.Figure()
    if df.empty:
        return fig
    for column, name in (("net_return", "Retorno neto"), ("max_drawdown", "Drawdown máximo")):
        fig.add_trace(go.Bar(x=df["experiment"], y=df[column], name=name))
    fig.update_layout(title="Comparación de métricas", barmode="group", xaxis_title="Experimento", height=320)
    return fig


def drawdown_figure(records: list[dict]) -> go.Figure:
    rows = []
    for record in records:
        content = record.get("content", {})
        value = (content.get("metrics", {}) or {}).get("max_drawdown")
        if value is not None:
            rows.append({"experiment": content.get("experiment_id"), "max_drawdown": value})
    df = pd.DataFrame(rows)
    fig = go.Figure(go.Bar(x=df.get("experiment", []), y=df.get("max_drawdown", []), marker_color="#dc2626"))
    fig.update_layout(title="Drawdown máximo por experimento", xaxis_title="Experimento", yaxis_title="Fracción", height=300)
    return fig


def fold_distribution_figure(folds: list[dict]) -> go.Figure:
    rows = []
    for fold in folds:
        metrics = fold.get("oos_metrics", {}) or {}
        value = metrics.get("net_return")
        if value is not None:
            rows.append({"fold": fold.get("fold_id"), "net_return": value})
    df = pd.DataFrame(rows)
    fig = go.Figure(go.Box(y=df.get("net_return", []), name="OOS net_return"))
    fig.update_layout(title="Distribución de resultados OOS por fold", height=300)
    return fig


def render_overview() -> None:
    st.header("Overview")
    summaries = service.list_research_summaries()
    records = service.list_experiment_records()
    complete = [s for s in summaries if s.get("status") == "COMPLETED"]
    incomplete = [s for s in summaries if s.get("status") == "INCOMPLETE"]
    exploratory = sum(len(s.get("exploration", {}).get("research", [])) for s in summaries)
    oos = sum(len(s.get("validation", {}).get("folds", [])) for s in summaries)
    st.metric("Investigaciones", len(summaries))
    st.metric("Completadas", len(complete))
    st.metric("Incompletas", len(incomplete))
    st.metric("Experimentos", len(records))
    st.metric("Experimentos exploratorios", exploratory)
    st.metric("Folds OOS registrados", oos)
    if summaries:
        table = pd.DataFrame(
            [
                {
                    "research_id": s.get("research_id"),
                    "status": s.get("status"),
                    "config_hash": s.get("config_hash"),
                    "data_hash": s.get("data_hash"),
                    "created_at": s.get("created_at"),
                }
                for s in summaries[:10]
            ]
        )
        st.dataframe(table, use_container_width=True)
    else:
        st.info("No hay investigaciones persistidas en el store configurado.")
    st.warning(
        "Un candidato exploratorio no es una estrategia validada. Solo los resultados OOS por fold "
        "constituyen evidencia fuera de muestra; `global_candidate_validated` permanece false."
    )


def render_research_lab() -> None:
    st.header("Research Lab")
    datasets = service.list_datasets()
    if not datasets:
        st.error("No hay datasets históricos disponibles en el directorio configurado.")
        return
    with st.form("research_config"):
        research_id = st.text_input("Identificador de investigación", value="dashboard_study")
        timeframe = st.selectbox("Timeframe", datasets, index=0)
        preset = st.selectbox("Estrategia base", service.STRATEGY_PRESETS)
        threshold_low = st.number_input("Umbral bajo", value=100.0, min_value=1.0)
        threshold_high = st.number_input("Umbral alto", value=120.0, min_value=1.0)
        regimes = st.multiselect(
            "Regímenes permitidos",
            [r for r in service.REGIME_LABELS if r != "unknown"],
            default=["trend_up", "trend_down", "range"],
        )
        adx_threshold = st.number_input("ADX mínimo", value=20.0, min_value=1.0)
        atr_norm_threshold = st.number_input("ATR/close máximo", value=1.0, min_value=0.01)
        ema_span = st.number_input("EMA span", value=20, min_value=2)
        objective = st.selectbox("Objetivo de selección", ["sharpe", "profit_factor", "net_return", "win_rate"])
        min_trades = st.number_input("Operaciones mínimas", value=2, min_value=1)
        max_drawdown = st.number_input("Drawdown máximo (0 = sin límite)", value=0.0, min_value=0.0)
        max_candidates = st.number_input("Máximo de candidatos", value=4, min_value=1)
        wf_mode = st.selectbox("Modo walk-forward", ["expanding", "sliding"])
        initial_train_size = st.number_input("Train inicial", value=200, min_value=30)
        test_size = st.number_input("Tamaño OOS", value=60, min_value=10)
        step = st.number_input("Paso entre folds", value=100, min_value=10)
        gap = st.number_input("Gap", value=5, min_value=0)
        warmup_bars = st.number_input("Warmup", value=40, min_value=1)
        min_obs = st.number_input("Mínimo de observaciones por ventana", value=60, min_value=10)
        min_folds = st.number_input("Folds mínimos", value=1, min_value=1)
        submitted = st.form_submit_button("Validar y ejecutar investigación")

    if not submitted:
        st.info("La investigación no se ejecuta automáticamente. Configure y pulse el botón.")
        return

    try:
        frame = service.load_dataset(str(timeframe))
        config = service.build_research_config(
            research_id=str(research_id),
            timeframe=str(timeframe),
            strategy_preset=str(preset),
            threshold_low=float(threshold_low),
            threshold_high=float(threshold_high),
            allowed_regimes=tuple(regimes),
            adx_threshold=float(adx_threshold),
            atr_norm_threshold=float(atr_norm_threshold),
            ema_span=int(ema_span),
            objective=str(objective),
            min_trades=int(min_trades),
            max_drawdown=float(max_drawdown),
            max_candidates=int(max_candidates),
            wf_mode=str(wf_mode),
            initial_train_size=int(initial_train_size),
            test_size=int(test_size),
            step=int(step),
            gap=int(gap),
            warmup_bars=int(warmup_bars),
            min_obs_per_window=int(min_obs),
            min_folds=int(min_folds),
        )
        bounds = service.validate_research_config(frame, config)
        st.success(f"Configuración válida. Primer OOS: {bounds['first_oos_start']}.")
        with st.spinner("Ejecutando investigación..."):
            summary = service.execute_research(frame, config)
        st.session_state["research_result"] = summary
        st.json(
            {
                "status": summary.get("status"),
                "research_id": summary.get("research_id"),
                "config_hash": summary.get("config_hash"),
                "exploratory_selected_config_id": summary.get("exploratory_selected_config_id"),
                "validated_config_ids": summary.get("validated_config_ids"),
                "global_candidate_validated": summary.get("global_candidate_validated", False),
            }
        )
    except (ValueError, OrchestratorError, OSError) as exc:
        st.error(f"Investigación no completada: {exc}")


def render_experiment_explorer() -> None:
    st.header("Experiment Explorer")
    records = service.list_experiment_records()
    frame = service.experiments_frame(records)
    if frame.empty:
        st.info("No hay experimentos persistidos.")
        return
    st.dataframe(frame, use_container_width=True)
    st.caption(
        "El retorno neto no ordena ni recomienda estrategias. Revise drawdown, costes, trades y hash de datos."
    )
    st.plotly_chart(metrics_figure(records), use_container_width=True)
    st.plotly_chart(drawdown_figure(records), use_container_width=True)
    selected = st.multiselect("Comparar experimentos", options=list(frame["experiment_id"].dropna()))
    if len(selected) >= 2 and st.button("Comparar", key="compare_experiments"):
        for comparison in service.compare_records(service.store_root(), selected):
            st.write(f"**{comparison['a']} vs {comparison['b']}**")
            st.write("Advertencias:", ", ".join(comparison["warnings"]) or "ninguna")
            st.json(comparison["metrics"])
    identity = service.provenance_view(service.store_root())
    st.caption(f"Identidad de código actual: {identity['code_identity_hash']}")


def render_walkforward() -> None:
    st.header("Walk-Forward Validation")
    summaries = service.list_research_summaries()
    if not summaries:
        st.info("No hay investigaciones con resultados walk-forward.")
        return
    options = [s.get("research_id") for s in summaries]
    selected = st.selectbox("Investigación", options=[o for o in options if o])
    view = service.walkforward_view(service.store_root(), str(selected))
    st.metric("Folds", len(view["folds"]))
    st.metric("Folds inválidos", len(view["invalid_folds"]))
    st.write(f"global_candidate_validated = `{view['global_candidate_validated']}`")
    st.warning("El candidato exploratorio global no equivale a una estrategia validada.")
    if view["folds"]:
        st.plotly_chart(timeline_figure(view["folds"]), use_container_width=True)
        fold_rows = [
            {
                "fold": f.get("fold_id"),
                "train": [f.get("train_start"), f.get("train_end")],
                "warmup": [f.get("warmup_start"), f.get("evaluation_start")],
                "OOS": [f.get("evaluation_start"), f.get("evaluation_end")],
                "config_id": f.get("selected_config_id"),
                "net_return": (f.get("oos_metrics") or {}).get("net_return"),
                "invalid": f.get("invalid_reason"),
            }
            for f in view["folds"]
        ]
        st.dataframe(pd.DataFrame(fold_rows), use_container_width=True)
        st.plotly_chart(fold_distribution_figure(view["folds"]), use_container_width=True)
    st.json(view["aggregate_oos"])


def render_provenance() -> None:
    st.header("Provenance & Diagnostics")
    summaries = service.list_research_summaries()
    options = ["— ninguna —"] + [s.get("research_id") for s in summaries if s.get("research_id")]
    selected = st.selectbox("Investigación (opcional)", options)
    research_id = None if selected == "— ninguna —" else str(selected)
    view = service.provenance_view(service.store_root(), research_id)
    keys = (
        "package_version",
        "source_hash",
        "code_identity_hash",
        "git_head",
        "git_dirty",
        "source_scope",
        "data_hash",
        "context_hash",
        "config_hash",
    )
    st.json({k: view.get(k) for k in keys})
    st.caption(view["coverage_note"])
    if str(view.get("git_head")) == "NO_DISPONIBLE":
        st.warning("Git no disponible: HEAD y dirty se muestran como NO_DISPONIBLE, sin valores inventados.")


def _evidence_lines(items: list[dict]) -> None:
    if not items:
        st.caption("Sin evidencia registrada; la hipótesis no está confirmada.")
        return
    for item in items:
        st.write(f"- `{item.get('kind')}` · {item.get('source')}: {item.get('statement')}")


def render_intelligence() -> None:
    st.header("Research Intelligence")
    st.caption(
        "Análisis determinista de resultados persistidos. Sin modelos de IA, sin descubrimiento "
        "autónomo y sin ejecución automática de investigaciones."
    )
    root = service.store_root()
    if st.button("Analizar investigaciones persistidas", key="intel_analyze"):
        with st.spinner("Analizando registros persistidos..."):
            st.session_state["intel_diagnosis"] = service.analyze_intelligence(root)
    diagnosis = st.session_state.get("intel_diagnosis")
    if diagnosis is None:
        st.info("Pulse «Analizar investigaciones persistidas» para generar el diagnóstico.")
        return

    st.metric("Investigaciones", diagnosis["n_research"])
    st.metric("Experimentos", diagnosis["n_experiments"])
    st.metric("Folds OOS", diagnosis["n_oos_folds"])
    st.metric("Incompletas", diagnosis["n_incomplete"])
    thresholds = diagnosis.get("thresholds") or {}
    st.metric("Mínimo técnico de selección", thresholds.get("selection_min_trades"))
    st.metric("Mínimo de evidencia", thresholds.get("evidence_min_trades"))
    st.caption(
        "selection_min_trades es el mínimo para participar en la selección; "
        "evidence_min_trades es el mínimo para considerar suficiente la evidencia. "
        "Son conceptos distintos."
    )
    identity = service.analyzer_identity_view()
    st.caption(
        f"Analizador {identity['analyzer_version']} · esquema de hipótesis "
        f"{identity['hypothesis_schema_version']} · identity_hash {identity['identity_hash'][:12]}"
    )
    st.caption(diagnosis["method_note"])

    st.subheader("Problemas detectados")
    if not diagnosis["issues"]:
        st.info("No se detectaron problemas con la evidencia disponible.")
    for issue in diagnosis["issues"]:
        with st.expander(f"[{issue['severity']}] {issue['code']}"):
            st.write(issue["observation"])
            st.write("Evidencia a favor:")
            _evidence_lines([e.to_dict() if hasattr(e, "to_dict") else e for e in issue["supporting_evidence"]])
            st.write("Evidencia en contra:")
            _evidence_lines(
                [e.to_dict() if hasattr(e, "to_dict") else e for e in issue["contradicting_evidence"]]
            )
            st.write(f"Supuestos: {', '.join(issue['assumptions'])}")
            st.write(f"Recomendación: {issue['recommendation']}")

    st.subheader("Comparaciones relevantes")
    for comparison in diagnosis["comparisons"]:
        st.write(
            f"**{comparison['a']} vs {comparison['b']}** — "
            f"comparables: {comparison['comparable']} — "
            f"advertencias: {', '.join(comparison['warnings']) or 'ninguna'}"
        )
        st.caption(comparison["note"])

    st.subheader("Hipótesis propuestas")
    if st.button("Generar hipótesis y propuestas", key="intel_generate"):
        generated = service.generate_intelligence_hypotheses(root)
        st.success(f"{len(generated)} hipótesis generadas a partir de evidencia persistida.")
    hypotheses = service.list_intelligence_hypotheses(root)
    datasets = service.list_datasets()
    dataset = st.selectbox("Dataset histórico para las propuestas", datasets, key="intel_dataset")
    frame = service.load_dataset(str(dataset)) if dataset else None
    timeframe = str(dataset) if dataset else "1h"
    n_rows = len(frame) if frame is not None else None
    quality_payload = service.quality_for_frame(frame, root) if frame is not None else None
    quality_content = (quality_payload or {}).get("content") or {}
    st.caption(
        f"Calidad del dataset: {quality_content.get('eligibility_status', 'SIN_VALIDAR')}. "
        "Las propuestas ejecutables requieren un informe de calidad vigente del mismo dataset."
    )

    for hypothesis in hypotheses:
        identifier = str(hypothesis["hypothesis_id"])
        with st.expander(f"{identifier} — {hypothesis['title']}"):
            st.write("**Pregunta:**", hypothesis["research_question"])
            st.write("**Observación:**", hypothesis["observation"])
            st.write("**Evidencia a favor:**")
            _evidence_lines(hypothesis["supporting_evidence"])
            st.write("**Evidencia en contra:**")
            _evidence_lines(hypothesis["contradicting_evidence"])
            st.write("**Supuestos:**", ", ".join(hypothesis["assumptions"]))
            st.write("**Incertidumbre:**", hypothesis["uncertainty"])
            st.write("**Criterios:**", ", ".join(hypothesis["evaluation_criteria"]))
            st.write("**Refutación:**", " ".join(hypothesis["falsification_conditions"]))
            st.write("**Criterios de decisión:**")
            outcomes = hypothesis.get("outcome_criteria") or {}
            for status in ("SUPPORTED", "REJECTED", "INCONCLUSIVE"):
                st.write(
                    f"- {status}: {outcomes.get(status, 'no disponible en hipótesis histórica')}"
                )
            st.write(
                f"**Prioridad:** {hypothesis['priority']} · "
                f"**Estado:** {hypothesis['current_status']} · "
                f"**Decisions:** {hypothesis['decision_count']}"
            )
            st.warning("Hipótesis propuesta, no descubrimiento demostrado.")

            if st.button("Aprobar propuesta", key=f"intel_approve_{identifier}"):
                service.approve_hypothesis(
                    identifier, "Aprobación explícita desde el dashboard", root
                )
                st.rerun()

            if st.button("Generar configuración experimental", key=f"intel_plan_{identifier}"):
                if frame is None:
                    st.error("No hay dataset histórico disponible para validar la propuesta.")
                else:
                    st.session_state[f"intel_proposal_{identifier}"] = service.build_hypothesis_proposal(
                        identifier, n_rows=n_rows, timeframe=timeframe, root=root, frame=frame
                    )
            proposal = st.session_state.get(f"intel_proposal_{identifier}")
            if proposal:
                st.json(
                    {
                        "research_id": proposal["research_id"],
                        "executable": proposal["executable"],
                        "validation_errors": proposal["validation_errors"],
                        "max_candidates": proposal["max_candidates"],
                        "metrics_to_evaluate": proposal["metrics_to_evaluate"],
                    }
                )
                confirmed = st.checkbox(
                    "Confirmo explícitamente iniciar esta investigación histórica",
                    key=f"intel_confirm_{identifier}",
                )
                if st.button("Iniciar investigación", key=f"intel_run_{identifier}"):
                    if not confirmed:
                        st.error("Se requiere confirmación explícita antes de ejecutar.")
                    elif frame is None or not proposal["executable"]:
                        st.error("La propuesta no es ejecutable con los datos disponibles.")
                    else:
                        summary = service.execute_planned_research(
                            identifier,
                            frame=frame,
                            n_rows=n_rows,
                            timeframe=timeframe,
                            confirm=True,
                            root=root,
                        )
                        st.json(
                            {
                                "status": summary.get("status"),
                                "research_id": summary.get("research_id"),
                                "global_candidate_validated": summary.get("global_candidate_validated"),
                            }
                        )

    st.subheader("Historial de hipótesis y conclusiones")
    history = service.intelligence_history(root)
    if history:
        st.json(
            [
                {
                    "decision_id": item["decision_id"],
                    "hypothesis_id": item["content"]["hypothesis_id"],
                    "status": item["content"]["status"],
                    "rationale": item["content"]["rationale"],
                    "created_at": item.get("created_at"),
                }
                for item in history
            ]
        )
    else:
        st.caption("Sin decisiones registradas todavía.")


def signal_counts_figure(counts: dict[str, int]) -> go.Figure:
    names = list(counts)
    values = [counts[name] for name in names]
    fig = go.Figure(go.Bar(x=names, y=values, marker_color="#2563eb"))
    fig.update_layout(
        title="Frecuencia de señales recalculadas por barra",
        xaxis_title="Señal", yaxis_title="Barras", height=300,
    )
    return fig


def pnl_distribution_figure(trades: list[dict]) -> go.Figure:
    rows = [
        (str(trade.get("trade_id")), float(trade["net_pnl"]))
        for trade in trades
        if isinstance(trade.get("net_pnl"), (int, float))
    ]
    fig = go.Figure(go.Bar(
        x=[name for name, _ in rows], y=[value for _, value in rows],
        marker_color=["#16a34a" if value > 0 else "#dc2626" for _, value in rows],
    ))
    fig.update_layout(
        title="PnL neto por operación (registros reales)",
        xaxis_title="Operación", yaxis_title="PnL neto", height=320,
    )
    return fig


def degradation_figure(scenarios: list[dict], by_scenario: dict) -> go.Figure:
    labels: list[str] = []
    values: list[float] = []
    for scenario in scenarios:
        aggregate = (by_scenario.get(scenario["scenario_id"]) or {}).get("degradation") or {}
        value = aggregate.get("value")
        if isinstance(value, (int, float)):
            labels.append(str(scenario["label"]))
            values.append(float(value))
    fig = go.Figure(go.Bar(x=labels, y=values, marker_color="#dc2626"))
    fig.update_layout(
        title="Degradación respecto al escenario base (simulación)",
        xaxis_title="Escenario", yaxis_title="Fracción", height=300,
    )
    return fig


ML_FEATURE_OPTIONS = (
    "close", "ret_1", "log_ret_1", "sma_20", "ema_20", "rsi_14", "macd", "macd_signal",
    "macd_hist", "atr_14", "bb_upper", "bb_mid", "bb_lower", "adx_14", "vwap",
    "vol_mean", "vol_rel", "vol_pct_change", "vol_zscore", "vol_anomaly",
    "high_low_range", "close_open_diff",
)


def target_distribution_figure(shares: dict[str, float]) -> go.Figure:
    names = sorted(shares)
    labels = {"0": "down", "1": "sideways", "2": "up"}
    fig = go.Figure(go.Bar(
        x=[labels.get(name, name) for name in names],
        y=[shares[name] for name in names],
        marker_color="#2563eb",
    ))
    fig.update_layout(
        title="Distribución de etiquetas (histórico persistido)",
        xaxis_title="Clase", yaxis_title="Fracción", height=300,
    )
    return fig


def confidence_distribution_figure(values: list[float]) -> go.Figure:
    fig = go.Figure(go.Histogram(x=values, nbinsx=20, marker_color="#2563eb"))
    fig.update_layout(
        title="Distribución de confianza (probabilidad máxima)",
        xaxis_title="Confianza", yaxis_title="Predicciones", height=300,
    )
    return fig


def render_model_provenance() -> None:
    st.header("Model Provenance")
    st.caption(
        "Procedencia verificable de modelos y calibradores persistidos. Solo lectura: "
        "no entrena, no recalibra ni ejecuta experimentos."
    )
    view = service.model_provenance_view()
    st.metric("Modelos", len(view["models"]))
    st.metric("Calibradores", len(view["calibrators"]))
    st.metric("Estado", view["verification"]["status"])
    st.json(view["verification"])
    if view["models"]:
        st.dataframe(pd.DataFrame([
            {
                "model_id": item["model_id"],
                "training_id": item["training_id"],
                "model_type": item["model_type"],
                "fold": item.get("fold_id"),
                "partition": item["training_partition"],
                "artifact_sha256": item["model_artifact_sha256"][:16],
                "code_identity_hash": item["code_identity_hash"][:16],
            }
            for item in view["models"]
        ]), use_container_width=True)
    if view["calibrators"]:
        st.dataframe(pd.DataFrame([
            {
                "calibrator_id": item["calibrator_id"],
                "model_id": item["model_id"],
                "method": item["calibrator_method"],
                "fit_partition": item["fit_partition"],
                "artifact_sha256": item["calibrator_artifact_sha256"][:16],
                "fold": item.get("fold_id"),
            }
            for item in view["calibrators"]
        ]), use_container_width=True)
    st.json(view["linked"])
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['provenance_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_temporal_diagnostics() -> None:
    st.header("Temporal Diagnostics")
    st.caption(
        "Diagnóstico temporal R2 de predicciones ML. Solo lectura: no deriva contratos, "
        "no entrena, no recalibra y no genera evidencia nueva."
    )
    view = service.temporal_diagnostics_view()
    st.json(view["status_counts"])
    if view["contracts"]:
        st.dataframe(pd.DataFrame([
            {
                "contract_id": item["decision_contract_id"],
                "instant": item["decision_instant"],
                "status": item["temporal_validation_status"],
                "feature_status": item["feature_provenance_status"],
                "fold": item.get("fold_id"),
                "observation": item["observation_timestamp"],
                "decision": item["decision_timestamp"],
                "feature_available": item.get("feature_available_at"),
                "regime_available": item.get("regime_available_at"),
                "target_available": item.get("target_available_at"),
                "rejections": "; ".join(item.get("rejection_reasons", [])),
            }
            for item in view["contracts"]
        ]), use_container_width=True)
    if view["captures"]:
        st.dataframe(pd.DataFrame(view["captures"]), use_container_width=True)
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['contract_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_verified_evaluation() -> None:
    st.header("ML Verified Prediction Evaluation")
    st.caption(
        "Evaluación estadística de evidencia R3 verificada. Solo lectura: no entrena, "
        "no genera predicciones, no recalibra ni modifica stores históricos."
    )
    view = service.verified_evaluation_view()
    evaluations = view["evaluations"]
    if not evaluations:
        st.info("No hay capturas R3 disponibles para evaluar.")
    else:
        options = [str(item.get("training_id")) for item in evaluations]
        selected = st.selectbox("Training ID", options, key="verified_evaluation_training")
        record = next(
            item for item in evaluations if str(item.get("training_id")) == selected
        )
        evidence = record["evidence"]
        st.metric("Estado", "VERIFICADO" if evidence["status"] else "SIN EVIDENCIA")
        st.metric("Cobertura verificada", f"{evidence['coverage']:.3f}")
        st.metric("VERIFY", evidence["counts"].get("VERIFIED", 0))
        st.metric("INVALID", evidence["counts"].get("INVALID", 0))
        st.metric("NOT_VERIFIABLE", evidence["counts"].get("NOT_VERIFIABLE", 0))
        st.metric("INSUFFICIENT", evidence["counts"].get("INSUFFICIENT_EVIDENCE", 0))
        st.json(record["metrics"]["classification"])
        st.json(record["calibration"])
        st.json(record["stability"]["folds"])
        regimes = [
            item for item in record["stability"]["segments"].values()
            if item["dimension"] == "regime"
        ]
        if regimes:
            st.dataframe(pd.DataFrame(regimes), use_container_width=True)
        st.dataframe(pd.DataFrame(record["evidence"]["excluded"]), use_container_width=True)
        st.json(view["comparability"])
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['evaluation_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_statistical_reliability() -> None:
    st.header("Statistical Reliability")
    st.caption(
        "Inferencia estadística sobre evaluaciones EV1. Solo lectura: no entrena, "
        "no predice ni modifica evidencias; no muestra rankings sin evidencia suficiente."
    )
    view = service.statistical_reliability_view()
    records = view["records"]
    if not records:
        st.info("No hay evaluaciones EV1 disponibles para analizar.")
    else:
        options = list(range(len(records)))
        selected = st.selectbox("Evaluación", options, key="reliability_record")
        record = records[selected]
        st.metric("Observaciones verificadas", record["n_observations"])
        neff = record.get("effective_sample_size") or {}
        st.metric(
            "Tamaño efectivo (solo accuracy)",
            str(neff.get("effective_n") or neff.get("status") or "NO_DISPONIBLE"),
        )
        st.metric("Cobertura VERIFIED", f"{record['verified_coverage']:.3f}")
        sensitivity = record.get("block_length_sensitivity") or {}
        st.metric("Conclusión cambia con bloque", str(sensitivity.get("conclusion_changes")))
        if sensitivity.get("conclusion_changes"):
            st.warning(
                "La conclusión cambia con longitudes de bloque justificadas: "
                "no se interpreta como evidencia robusta."
            )
        st.json({
            "metodo": record["method"],
            "parametros": record["parameters"],
            "longitudes_candidatas": (record.get("block_length_sensitivity") or {}).get("results"),
        })
        st.json(record["intervals"])
        st.json(record["iid_diagnostic"])
        st.json(record["block_length_sensitivity"])
        st.json(record["dependence"])
        st.json(record["comparisons"])
        st.json(record["bias_controls"])
    if view["comparisons"]:
        st.dataframe(pd.DataFrame(view["comparisons"]), use_container_width=True)
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['reliability_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_feature_engineering() -> None:
    st.header("Feature Engineering")
    st.caption(
        "Catálogo de features causales y perfiles versionados. Solo lectura: no entrena, "
        "no predice y no persiste manifiestos."
    )
    datasets = list(service.list_datasets())
    selected_dataset = st.selectbox(
        "Dataset (opcional, solo diagnóstico)", ("", *datasets),
        key="feature_engineering_dataset",
    ) if datasets else ""
    profiles = service.feature_engineering_view(selected_dataset or None)
    profile_names = [item["profile"] for item in profiles["profiles"]]
    selected_profile = st.selectbox("Perfil", profile_names, key="feature_profile_select")
    if selected_dataset:
        view = service.feature_engineering_view(selected_dataset, profile=selected_profile)
    else:
        view = profiles
    st.metric("Features registradas", len(view["catalog"]))
    st.metric("Perfiles", len(view["profiles"]))
    st.dataframe(pd.DataFrame(view["profiles"])[
        ["profile", "version", "n_features", "manifest_hash"]
    ], use_container_width=True)
    current = next(
        item for item in view["profiles"] if item["profile"] == selected_profile
    )
    st.dataframe(pd.DataFrame([
        {
            "name": item["name"], "category": item["category"],
            "lookback": item["lookback"], "availability": item["availability"],
            "source_columns": ", ".join(item["source_columns"]),
            "formula": item["formula"], "version": item["version"],
        }
        for item in view["catalog"] if item["name"] in current["features"]
    ]), use_container_width=True)
    st.json(view["diagnostics"])
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['feature_engineering_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_ml_feature_diagnostics() -> None:
    st.header("ML Feature Diagnostics")
    st.caption(
        "Diagnóstico descriptivo de cobertura, varianza, redundancia, estabilidad y drift. "
        "Solo lectura: no entrena, no predice ni persiste resultados."
    )
    datasets = list(service.list_datasets())
    selected_dataset = st.selectbox(
        "Dataset (opcional)", ("", *datasets), key="feature_diagnostics_dataset"
    ) if datasets else ""
    profiles = service.feature_engineering_profiles()
    selected_profile = st.selectbox("Perfil", profiles, key="feature_diagnostics_profile")
    view = service.feature_diagnostics_view(selected_dataset or None, profile=selected_profile)
    current = view["current"]
    if current.get("status") in (None, "VALID") and "quality" in current:
        st.metric("Observaciones", current["n_observations"])
        st.dataframe(pd.DataFrame([
            {"feature": name, **{key: stats.get(key) for key in
                                 ("n_valid", "n_nan", "n_inf", "coverage", "mean", "std",
                                  "near_zero_variance", "status")}}
            for name, stats in current["per_feature"].items()
        ]), use_container_width=True)
        st.json({
            "zero_variance": [
                name for name, stats in current["per_feature"].items()
                if stats.get("near_zero_variance")
            ],
            "quality": current["quality"],
        })
        st.dataframe(pd.DataFrame(current["redundancy"].get("flagged_pairs", [])),
                     use_container_width=True)
        st.dataframe(pd.DataFrame([
            {
                "segment": segment["label"],
                "start": segment["start_timestamp"],
                "end": segment["end_timestamp"],
                "n": segment["n_observations"],
            }
            for segment in current["stability"].get("segments", [])
        ]), use_container_width=True)
        st.json(current["drift"])
        st.json(current["regime"])
    else:
        st.info(current.get("reason", "Sin diagnósticos disponibles."))
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['diagnostics_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_feature_stability_research() -> None:
    st.header("ML Feature Stability Research")
    st.caption(
        "Investigación descriptiva de estabilidad y redundancia sobre el segmento de "
        "entrenamiento. Solo lectura: no entrena, no predice, no persiste artefactos "
        "y no selecciona con datos de validación o test."
    )
    view = service.feature_stability_research_view()
    summary = view["current"]
    st.metric("Estado de aislamiento", summary.get("isolation_status", "NOT_AVAILABLE"))
    st.metric("Features analizadas", summary.get("n_features", 0))
    st.metric("Pares redundantes únicos", summary.get("n_unique_redundant_pairs", 0))
    st.json(summary.get("classifications", {}))
    st.dataframe(
        pd.DataFrame(summary.get("coverage_rows", [])),
        use_container_width=True,
    )
    st.caption(
        "Propuestas (hipótesis, no candidatos autorizados): "
        + ", ".join(summary.get("proposal_names", []))
    )
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Investigación {identity['investigation_version']} · "
        f"bundle_sha256 {summary.get('bundle_sha256', '')[:12]}"
    )


def render_feature_scale_normalization() -> None:
    st.header("ML Feature Scale Normalization")
    st.caption(
        "Investigación descriptiva de escala vs. comportamiento relativo sobre las "
        "4315 observaciones de entrenamiento. Solo lectura: no entrena, no predice, "
        "no consulta validación/test y no autoriza candidatos."
    )
    view = service.feature_scale_normalization_view()
    summary = view["current"]
    st.metric("Estado", summary.get("status", "NOT_AVAILABLE"))
    st.metric("Observaciones train", summary.get("n_observations", 0))
    st.json(summary.get("classifications", {}))
    st.dataframe(pd.DataFrame(summary.get("rows", [])), use_container_width=True)
    st.json(summary.get("variants", {}))
    for item in view["limitations"]:
        st.caption(item)
    st.caption(f"bundle_sha256 {summary.get('bundle_sha256', '')[:12]}")


def render_feature_selection_research() -> None:
    st.header("ML Feature Selection Research")
    st.caption(
        "Propuestas transparentes de subconjuntos basadas solo en evidencia de entrenamiento. "
        "Solo lectura: no entrena, no predice y no selecciona con datos de test."
    )
    datasets = list(service.list_datasets())
    selected_dataset = st.selectbox(
        "Dataset (opcional)", ("", *datasets), key="feature_selection_dataset"
    ) if datasets else ""
    profiles = service.feature_engineering_profiles()
    selected_profile = st.selectbox("Perfil", profiles, key="feature_selection_profile")
    view = service.feature_selection_view(selected_dataset or None, profile=selected_profile)
    current = view["current"]
    st.json(current.get("temporal_verification", current))
    if current.get("candidates") is not None and current.get("eligibility"):
        st.dataframe(pd.DataFrame([
            {
                "feature": name,
                "status": item["status"],
                "family": item.get("family"),
                "coverage": item.get("coverage"),
                "warnings": ", ".join(item.get("warnings", [])),
            }
            for name, item in current["eligibility"]["features"].items()
        ]), use_container_width=True)
        st.dataframe(pd.DataFrame(current["redundancy_groups"].get("groups", [])),
                     use_container_width=True)
        st.dataframe(pd.DataFrame([
            {
                "name": item["name"], "n_features": item["n_features"],
                "source": item["source"], "rationale": item["rationale"],
                "missing_evidence": ", ".join(item.get("missing_evidence", [])),
            }
            for item in current["candidates"]
        ]), use_container_width=True)
        st.json(current["explanations"])
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['selection_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_feature_selection_evidence() -> None:
    st.header("Feature Selection Evidence")
    st.caption(
        "Vinculación verificable entre selecciones y evidencia real de partición. "
        "Solo lectura: no entrena, no predice y no fabrica evidencia retroactiva."
    )
    datasets = list(service.list_datasets())
    selected_dataset = st.selectbox(
        "Dataset (opcional)", ("", *datasets), key="selection_evidence_dataset"
    ) if datasets else ""
    profiles = service.feature_engineering_profiles()
    selected_profile = st.selectbox("Perfil", profiles, key="selection_evidence_profile")
    view = service.feature_selection_evidence_view(
        selected_dataset or None, profile=selected_profile
    )
    current = view["current"]
    st.metric("Estado", current.get("status", "NOT_VERIFIABLE"))
    st.json({
        "dataset_identity": current.get("dataset_identity"),
        "partition_id": current.get("partition_id"),
        "temporal_boundaries": current.get("temporal_boundaries"),
    })
    st.json(current.get("checks", {}))
    st.json(current.get("reasons", []))
    if view["stored"]:
        st.dataframe(pd.DataFrame([
            {
                "binding_id": item["binding_id"], "status": item["status"],
                "selection_id": item.get("selection_id"),
                "partition_id": item.get("partition_id"),
            }
            for item in view["stored"]
        ]), use_container_width=True)
    if view["legacy_selections"]:
        st.dataframe(pd.DataFrame(view["legacy_selections"]), use_container_width=True)
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['binding_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_partition_evidence_verification() -> None:
    st.header("Partition Evidence Verification")
    st.caption(
        "Reconstrucción independiente de la partición con el componente real. "
        "Solo lectura: no entrena, no predice y no persiste resultados."
    )
    datasets = list(service.list_datasets())
    selected_dataset = st.selectbox(
        "Dataset (opcional)", ("", *datasets), key="partition_verification_dataset"
    ) if datasets else ""
    view = service.partition_verification_view(selected_dataset or None)
    current = view["current"]
    st.metric("Estado", current.get("status", "NOT_VERIFIABLE"))
    st.json(current.get("checks", {}))
    st.json(current.get("reasons", []))
    st.json(current.get("reconstructed", {}))
    if view["stored"]:
        st.dataframe(pd.DataFrame([
            {
                "verification_id": item["verification_id"],
                "status": item["status"],
                "dataset_hash": str(item.get("dataset_hash"))[:16],
            }
            for item in view["stored"]
        ]), use_container_width=True)
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['verification_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_feature_candidate_validation() -> None:
    st.header("ML Feature Candidate Validation")
    st.caption(
        "Validación estructural, temporal y descriptiva de candidatos FS1. "
        "Solo lectura: no entrena, no predice ni mide capacidad predictiva."
    )
    datasets = list(service.list_datasets())
    selected_dataset = st.selectbox(
        "Dataset (opcional)", ("", *datasets), key="candidate_validation_dataset"
    ) if datasets else ""
    profiles = service.feature_engineering_profiles()
    selected_profile = st.selectbox(
        "Perfil", profiles, key="candidate_validation_profile"
    )
    view = service.feature_candidate_validation_view(
        selected_dataset or None, profile=selected_profile
    )
    validations = view["current"].get("validations") or []
    if validations:
        st.dataframe(pd.DataFrame([
            {
                "candidate": item["validation_id"],
                "status": item["status"],
                "n_features": len(item["features"]),
                "joint_coverage": item["checks"]["coverage"].get("joint_coverage"),
                "families": item["checks"]["redundancy"].get("n_families"),
                "warnings": len(item["warnings"]),
            }
            for item in validations
        ]), use_container_width=True)
        st.json(view["current"].get("comparison", {}))
        selected = st.selectbox(
            "Candidato", [item["validation_id"] for item in validations],
            key="candidate_validation_selected",
        )
        detail = next(item for item in validations if item["validation_id"] == selected)
        st.json(detail["checks"])
        st.json(detail["warnings"])
    else:
        st.info(view["current"].get("reason", "Sin candidatos validados."))
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['validation_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_feature_candidate_training() -> None:
    st.header("Feature Candidate Training")
    st.caption(
        "Resolución fail-closed de candidatos FC1 para entrenamientos futuros. "
        "Solo lectura: no entrena, no ejecuta experimentos ni genera predicciones."
    )
    view = service.feature_candidate_training_view()
    st.dataframe(pd.DataFrame(view["candidates"]), use_container_width=True)
    st.dataframe(pd.DataFrame(view["trainings"]), use_container_width=True)
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['integration_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_feature_candidate_preflight() -> None:
    st.header("Feature Candidate Preflight")
    st.caption(
        "Preparación real de datos sin entrenamiento. "
        "Solo lectura: no ejecuta fit, predict, calibración ni generación de predicciones."
    )
    datasets = list(service.list_datasets())
    selected_dataset = st.selectbox(
        "Dataset (opcional)", ("", *datasets), key="preflight_dataset"
    ) if datasets else ""
    fc1_store = service.candidate_validation_core.FeatureCandidateValidationStore(
        service.store_root() / "feature_candidate_validation"
    )
    candidate_ids = fc1_store.list_records()
    selected_id = st.selectbox(
        "Candidato FC1", ("", *candidate_ids), key="preflight_candidate"
    ) if candidate_ids else ""
    decision_instant = st.selectbox(
        "Instante de decisión", ("CLOSE", "OPEN"), key="preflight_decision_instant"
    )
    view = service.feature_candidate_preflight_view(
        selected_id or None, selected_dataset or None,
        decision_instant=decision_instant,
    )
    current = view["current"]
    st.metric("Estado", current.get("status", "NOT_VERIFIABLE"))
    st.metric("Instante", current.get("decision_instant", "CLOSE"))
    st.json(current.get("checks", {}).get("alignment", {}))
    st.json(current.get("checks", {}).get("temporal_contract", {}))
    st.json(current.get("availability_verification", {}))
    st.json(current.get("checks", {}))
    st.json(current.get("warnings", []))
    st.json({
        "candidate": current.get("candidate"),
        "dataset_hash": current.get("dataset_hash"),
        "feature_manifest_hash": current.get("feature_manifest_hash"),
        "feature_set_hash": current.get("feature_set_hash"),
    })
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['preflight_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_first_controlled_experiment() -> None:
    st.header("First Controlled Experiment")
    st.caption(
        "Especificación congelada previa al primer entrenamiento controlado. "
        "Solo lectura: no entrena, no predice y no reutiliza la campaña A/B/C."
    )
    datasets = list(service.list_datasets())
    selected_dataset = st.selectbox(
        "Dataset (opcional)", ("", *datasets), key="first_experiment_dataset"
    ) if datasets else ""
    view = service.first_experiment_spec_view(selected_dataset or None)
    current = view["current"]
    st.metric("Estado", str(current.get("status", "BLOCKED")))
    if current.get("frozen_hash"):
        st.metric("Spec ID", current.get("spec_id"))
        st.json(current.get("hypothesis", {}))
        st.json(current.get("candidate", {}))
        st.json(current.get("arms", {}))
        st.json(current.get("decision_criteria", {}))
        st.json(current.get("shared_configuration", {}))
    else:
        st.info(current.get("reason", "Especificación no disponible."))
        st.json(current.get("dataset", {}))
    st.dataframe(pd.DataFrame(view["frozen"]), use_container_width=True)
    if selected_dataset:
        readiness = service.spe1_execution_readiness_view(selected_dataset)
        st.metric("Compuerta de ejecución", readiness.get("status", "BLOCKED"))
        st.json(readiness.get("plan", {}))
    for item in view["limitations"]:
        st.caption(item)
    identity = view["identity"]
    st.caption(
        f"Productor {identity['spec_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_feature_evidence_chain() -> None:
    st.header("Feature Evidence Chain")
    st.caption(
        "Verificación de la cadena persistida FD1→FS1→FB1→PV1→FC1→PF1→AV2. "
        "Solo lectura: no reconstruye evidencia ausente ni cambia elegibilidad."
    )
    fc1_store = service.candidate_validation_core.FeatureCandidateValidationStore(
        service.store_root() / "feature_candidate_validation"
    )
    ids = fc1_store.list_records()
    selected = st.selectbox("FC1", ids, key="evidence_chain_fc1") if ids else None
    view = service.feature_evidence_chain_view(selected)
    st.metric("Estado", view.get("status", "NOT_VERIFIABLE"))
    st.json(view.get("links", {}))
    st.json(view.get("failed", []))
    st.json(view.get("reason"))
    for item in view.get("limitations", ()):
        st.caption(item)
    identity = view.get("identity")
    if identity:
        st.caption(
            f"Cadena {identity['chain_version']} · "
            f"identity_hash {identity['identity_hash'][:12]}"
        )


def render_prediction_capture_r3() -> None:
    st.header("Prediction Capture R3")
    st.caption(
        "Captura de evidencia en el instante de predicción. Solo lectura y adaptación: "
        "no entrena, no recalibra ni ejecuta experimentos."
    )
    r2_store = service.prediction_ledger_r2_store()
    ids = r2_store.list_trainings()
    if not ids:
        st.info("No hay ledgers R2 disponibles para adaptar a R3.")
        return
    training_id = st.selectbox("Entrenamiento", ids, key="r3_training")
    if st.button("Adaptar y analizar captura R3", key="r3_analyze"):
        try:
            content = service.capture_from_r2(training_id)
            analysis = service.analyze_capture_r3(training_id)
            st.session_state["r3_report"] = {"content": content, "analysis": analysis}
        except Exception as exc:  # noqa: BLE001 - surface R3 failures in the UI
            st.error(f"Captura R3 no completada: {exc}")
    report_value: Any = st.session_state.get("r3_report")
    if isinstance(report_value, dict):
        content = report_value["content"]
        analysis = report_value["analysis"]
        calibrated = [
            row for row in content["predictions"]
            if row.get("calibration_status") == "OBSERVED"
        ]
        regimes = [
            row for row in content["predictions"]
            if row.get("regime_source") != "NOT_AVAILABLE"
        ]
        st.metric("Estado de captura", content.get("capture_id") or "—")
        st.metric("Predicciones", content.get("n_predictions"))
        st.metric("Calibradas", len(calibrated))
        st.metric("Con régimen causal", len(regimes))
        st.json({
            "status": analysis.get("status"),
            "n": analysis.get("n"),
            "classification": analysis.get("classification"),
            "probability_quality": analysis.get("probability_quality"),
            "errors_by_fold": (analysis.get("errors") or {}).get("by_fold"),
            "regime_evidence": (analysis.get("errors") or {}).get("regime_evidence"),
        })
        st.dataframe(pd.DataFrame([
            {
                "timestamp": row.get("timestamp"),
                "observation_index": row.get("observation_index"),
                "partition": row.get("partition"),
                "fold": row.get("fold_id"),
                "true": row.get("true_label"),
                "pred": row.get("predicted_label"),
                "base_probabilities": row.get("base_probabilities"),
                "calibrated_probabilities": row.get("calibrated_probabilities"),
                "calibration_status": row.get("calibration_status"),
                "regime": row.get("regime_label"),
                "regime_source": row.get("regime_source"),
                "regime_available_at": row.get("regime_available_at"),
                "evidence_status": row.get("evidence_status"),
            }
            for row in content["predictions"][:500]
        ]), use_container_width=True)
        st.warning(
            "Los registros adaptados desde R1/R2 no contienen probabilidades calibradas por "
            "observación ni régimen causal: aparecen NOT_AVAILABLE y no se reconstruyen."
        )
    identity = service.capture_identity_view()
    st.caption(
        f"Capturador {identity['capture_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_prediction_evidence_r2() -> None:
    st.header("Prediction Evidence R2")
    st.caption(
        "Trazabilidad de probabilidades base frente a calibradas, errores por clase y "
        "atribución por régimen causal. Solo lectura: no entrena ni recalibra."
    )
    r1_ids = [
        str(item["content"]["training_id"]) for item in service.list_prediction_ledgers()
    ]
    if not r1_ids:
        st.info("No hay ledgers R1 disponibles para migrar a R2.")
        return
    training_id = st.selectbox("Entrenamiento", r1_ids, key="r2_training")
    if st.button("Analizar evidencia R2", key="r2_analyze"):
        try:
            migrated = service.migrate_r1_ledger(training_id)
            analysis = service.analyze_r2_ledger(training_id)
            st.session_state["r2_report"] = {
                "migrated": migrated, "analysis": analysis,
            }
        except Exception as exc:  # noqa: BLE001 - surface R2 failures in the UI
            st.error(f"Análisis R2 no completado: {exc}")
    report_value: Any = st.session_state.get("r2_report")
    if isinstance(report_value, dict):
        analysis = report_value.get("analysis")
        if not analysis:
            st.warning("No hay análisis R2 disponible.")
        else:
            st.metric("Estado", analysis.get("status"))
            st.metric("Observaciones", analysis.get("n"))
            st.json(analysis.get("classification"))
            probability_quality = analysis.get("probability_quality") or {}
            st.json({
                "base": probability_quality.get("base"),
                "calibrated": probability_quality.get("calibrated"),
                "comparison": probability_quality.get("comparison"),
            })
            errors = analysis.get("errors") or {}
            st.json({
                "status": errors.get("status"),
                "n_errors": errors.get("n_errors"),
                "error_rate": errors.get("error_rate"),
                "errors_by_true_class": errors.get("errors_by_true_class"),
                "by_partition": errors.get("by_partition"),
                "by_fold": errors.get("by_fold"),
                "by_regime": errors.get("by_regime"),
                "regime_evidence": errors.get("regime_evidence"),
            })
            for limitation in analysis.get("limitations", ()):
                st.caption(limitation)

    st.subheader("Predicciones R2")
    st.dataframe(pd.DataFrame([
        {
            "timestamp": row.get("timestamp"),
            "observation_index": row.get("observation_index"),
            "partition": row.get("partition"),
            "fold": row.get("fold_id"),
            "true": row.get("true_label"),
            "pred": row.get("predicted_label"),
            "base_probabilities": row.get("base_probabilities"),
            "calibrated_probabilities": row.get("calibrated_probabilities"),
            "calibration_status": row.get("calibration_status"),
            "regime": row.get("regime_label"),
            "regime_source": row.get("regime_source"),
        }
        for row in (report_value.get("migrated", {}).get("predictions", [])
                    if isinstance(report_value, dict) else [])
    ]), use_container_width=True)
    st.warning(
        "Los ledgers R1 no contienen probabilidades calibradas por observación ni régimen "
        "causal: ambos se muestran NOT_AVAILABLE y no se reconstruyen."
    )
    identity = service.prediction_evidence_r2_identity_view()
    st.caption(
        f"Ledger {identity['ledger']['ledger_version']} · "
        f"analizador {identity['analysis']['analyzer_version']} · "
        f"identity_hash {identity['analysis']['identity_hash'][:12]}"
    )


def render_experiment_execution() -> None:
    st.header("ML Experiment Execution")
    st.caption(
        "Ejecución controlada de la campaña inicial de tres experimentos. La visualización nunca "
        "entrena: cada ejecución requiere confirmación explícita y usa un diseño congelado."
    )
    datasets = service.list_datasets()
    if not datasets:
        st.error("No hay datasets históricos disponibles.")
        return
    dataset = st.selectbox("Dataset", datasets, key="exec_dataset")
    campaign = service.initial_campaign_view(str(dataset))
    st.subheader("Campaña inicial (3 experimentos)")
    st.dataframe(pd.DataFrame(campaign)[
        ["protocol_id", "horizon", "vol_mult", "model", "feature_set", "gap", "embargo"]
    ], use_container_width=True)

    ids = [str(item["protocol_id"]) for item in campaign]
    protocol_id = st.selectbox("Diseño congelado", ids, key="exec_protocol")
    selected = next(item for item in campaign if item["protocol_id"] == protocol_id)
    st.json(selected)
    st.caption(
        "Mismo dataset, target, particiones, gap, embargo y walk-forward para los tres; "
        "el experimento C difiere solo en la ausencia de ema_20."
    )
    confirmed = st.checkbox(
        "Confirmo explícitamente ejecutar este diseño congelado", key="exec_confirm"
    )
    if st.button("Ejecutar experimento", key="exec_run"):
        if not confirmed:
            st.error("Se requiere confirmación explícita antes de ejecutar.")
        else:
            try:
                report = service.execute_campaign_design(
                    protocol_id, dataset=str(dataset),
                    horizon=int(selected["horizon"]), vol_mult=float(selected["vol_mult"]),
                    model=str(selected["model"]), feature_set=str(selected["feature_set"]),
                    confirm=True,
                )
                st.session_state["exec_report"] = report
            except ExecutionError as exc:
                st.error(str(exc))
    report_value: Any = st.session_state.get("exec_report")
    if isinstance(report_value, dict):
        st.metric("Estado", report_value["status"])
        st.metric("Training ID", report_value.get("training_id") or "—")
        st.metric("Ledger ID", report_value.get("prediction_ledger_id") or "—")
        st.json({
            "metrics": report_value["metrics"],
            "evidence": report_value["evidence"],
            "warnings": report_value["warnings"],
            "error": report_value.get("error"),
        })

    st.subheader("Informes de ejecución persistidos")
    reports = service.list_execution_reports()
    if reports:
        st.dataframe(pd.DataFrame([
            {
                "report_id": rid,
                "protocol_id": item["content"]["protocol_id"],
                "status": item["content"]["status"],
                "created_at": item.get("created_at"),
            }
            for rid, item in zip(service.execution_store().list_reports(), reports)
        ]), use_container_width=True)
    else:
        st.caption("Sin ejecuciones persistidas.")
    identity = service.execution_identity_view()
    st.caption(
        f"Motor {identity['execution_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_experimental_protocol() -> None:
    st.header("ML Experimental Protocol")
    st.caption(
        "Diseño inmutable de experimentos ML sobre datos históricos. La visualización no entrena "
        "modelos; la ejecución requiere una acción explícita en ML Training y nunca reutiliza "
        "el test del EXPERIMENTO 24 para seleccionar."
    )
    datasets = service.list_datasets()
    if not datasets:
        st.error("No hay datasets históricos disponibles.")
        return
    dataset = st.selectbox("Dataset", datasets, key="ep_dataset")
    st.subheader("Diseños candidatos (no ejecutados automáticamente)")
    designs = protocol_candidate_designs_module.candidate_designs(str(dataset))
    st.dataframe(pd.DataFrame(designs)[
        ["protocol_id", "horizon", "vol_mult", "model", "feature_set", "gap", "embargo"]
    ], use_container_width=True)

    st.subheader("Revisar un diseño")
    ids = [str(item["protocol_id"]) for item in designs]
    protocol_id = st.selectbox("Protocolo", ids, key="ep_protocol_id")
    horizon = st.number_input("Horizonte", value=5, min_value=1, key="ep_horizon")
    vol_mult = st.number_input("vol_mult", value=0.5, min_value=0.01, key="ep_vol")
    model = st.selectbox("Modelo", ("baseline", "logistic", "random_forest"), key="ep_model")
    feature_set = st.selectbox(
        "Conjunto de features", ("full", "without_close", "without_ema_20"), key="ep_features"
    )
    training_ids = st.multiselect(
        "Entrenamientos ya ejecutados bajo este diseño",
        [str(item["content"]["training_id"]) for item in service.list_ml_trainings()],
        key="ep_trainings",
    )
    if st.button("Revisar configuración congelada", key="ep_review"):
        try:
            report = service.build_protocol_report_view(
                protocol_id, dataset=str(dataset), horizon=int(horizon),
                vol_mult=float(vol_mult), model=str(model), feature_set=str(feature_set),
                training_ids=tuple(training_ids),
            )
            st.session_state["ep_report"] = report
        except ProtocolError as exc:
            st.error(str(exc))
    report_value: Any = st.session_state.get("ep_report")
    if isinstance(report_value, dict):
        report = report_value
        st.metric("Decisión", report["decision"])
        st.json(report["frozen_design"])
        st.json(report["evidence"])
        st.json(report["temporal"])
        for warning in report["warnings"]:
            st.warning(warning)

    st.subheader("Informes de protocolo persistidos")
    reports = service.list_protocol_reports()
    if reports:
        st.dataframe(pd.DataFrame([
            {
                "report_id": item["content"].get("report_id", rid),
                "protocol_id": item["content"]["protocol_id"],
                "decision": item["content"]["decision"],
                "created_at": item.get("created_at"),
            }
            for rid, item in zip(service.protocol_store().list_reports(), reports)
        ]), use_container_width=True)
    else:
        st.caption("Sin informes de protocolo persistidos.")
    identity = service.protocol_identity_view()
    st.caption(
        f"Protocolo {identity['protocol_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_prediction_evidence() -> None:
    st.header("ML Prediction Evidence")
    st.caption(
        "Predicciones individuales persistidas. Solo lectura: abrir esta sección no entrena "
        "modelos ni modifica los registros históricos."
    )
    ledgers = service.list_prediction_ledgers()
    if not ledgers:
        st.info("No hay ledgers de predicción persistidos. Los entrenamientos futuros los generarán.")
        return
    training_ids = [str(item["content"].get("training_id")) for item in ledgers]
    training_id = st.selectbox("Entrenamiento", training_ids, key="ple_training")
    ledger = next(item["content"] for item in ledgers
                  if str(item["content"].get("training_id")) == training_id)
    rows = ledger.get("predictions") or []
    partitions = ["todas"] + sorted({str(row.get("partition")) for row in rows})
    folds = ["todos"] + sorted({str(row["fold_id"]) for row in rows if row.get("fold_id")})
    partition = st.selectbox("Partición", partitions, key="ple_partition")
    fold = st.selectbox("Fold", folds, key="ple_fold")

    filtered = [
        row for row in rows
        if (partition == "todas" or row.get("partition") == partition)
        and (fold == "todos" or row.get("fold_id") == fold)
    ]
    st.metric("Predicciones", len(filtered))
    st.metric("Totales en ledger", ledger.get("n_predictions") or len(rows))

    if st.button("Analizar predicciones filtradas", key="ple_analyze"):
        st.session_state["ple_report"] = service.analyze_prediction_evidence(
            training_id,
            partition=None if partition == "todas" else partition,
            fold_id=None if fold == "todos" else fold,
        )
    report = st.session_state.get("ple_report")
    if report:
        analysis = report["analysis"]
        st.json({"status": analysis.get("status"), "n": analysis.get("n"),
                 "reason": analysis.get("reason")})
        if analysis.get("status") == "OBSERVED":
            st.json({
                "overall": analysis["overall"],
                "by_partition": analysis["by_partition"],
                "by_fold": analysis["by_fold"],
                "by_regime": analysis["by_regime"],
            })
            st.dataframe(pd.DataFrame(analysis["confusion_matrix"]), use_container_width=True)
            confidence = [
                max((row.get("probabilities") or {}).values())
                for row in filtered if (row.get("probabilities") or {})
            ]
            if confidence:
                st.plotly_chart(confidence_distribution_figure(confidence),
                                use_container_width=True)
        else:
            st.warning(analysis.get("reason", "evidencia insuficiente"))

    st.subheader("Predicciones individuales")
    st.dataframe(pd.DataFrame([
        {
            "timestamp": row.get("timestamp"),
            "observation_index": row.get("observation_index"),
            "partition": row.get("partition"),
            "fold": row.get("fold_id"),
            "true": row.get("true_label"),
            "pred": row.get("predicted_label"),
            "status": row.get("prediction_status"),
        }
        for row in filtered
    ]), use_container_width=True)

    st.subheader("Advertencias")
    st.warning(
        "Los folds pueden solaparse y pertenecer al mismo periodo; no se tratan como "
        "observaciones independientes. Las métricas por régimen requieren un régimen causal "
        "asociado por observation_index."
    )
    identity = service.prediction_evidence_identity_view()
    st.caption(
        f"Ledger {identity['ledger']['ledger_version']} · "
        f"analizador {identity['analysis']['analyzer_version']} · "
        f"identity_hash {identity['analysis']['identity_hash'][:12]}"
    )


def render_ml_diagnostics() -> None:
    st.header("ML Diagnostics")
    st.caption(
        "Diagnóstico de por qué los modelos actuales no muestran capacidad predictiva suficiente. "
        "No entrena modelos, no selecciona hiperparámetros y no reutiliza el test histórico para elegir."
    )
    if st.button("Diagnosticar entrenamientos persistidos", key="mldiag_analyze"):
        try:
            with st.spinner("Auditing targets, features, ventanas y regímenes..."):
                st.session_state["mldiag_report"] = service.analyze_ml_diagnostics()
        except md.DiagnosticsError as exc:
            st.error(str(exc))
    report = st.session_state.get("mldiag_report")
    if report is None:
        st.info("Pulse «Diagnosticar entrenamientos persistidos» para generar el informe.")
        return

    st.metric("Entrenamientos", len(report["training_ids"]))
    st.metric("Dataset", report["dataset"])
    st.metric("Hipótesis", len(report["hypotheses"]))
    for warning in report["warnings"]:
        st.warning(warning)

    st.subheader("Auditoría del experimento")
    st.json(report["comparability"])

    st.subheader("Target")
    st.plotly_chart(
        target_distribution_figure(report["target_diagnostics"]["class_shares"]),
        use_container_width=True,
    )
    st.json({
        "n_labeled": report["target_diagnostics"]["n_labeled"],
        "class_changes": report["target_diagnostics"]["class_changes"],
        "class_change_rate": report["target_diagnostics"]["class_change_rate"],
        "future_return": report["target_diagnostics"]["future_return"],
        "volatility": report["target_diagnostics"]["volatility"],
        "windows": report["target_diagnostics"]["windows"],
    })

    st.subheader("Features")
    st.json({
        "basis": report["feature_diagnostics"]["basis"],
        "n_basis": report["feature_diagnostics"]["n_basis"],
        "redundant_pairs": report["feature_diagnostics"]["redundant_pairs"],
    })
    st.dataframe(
        pd.DataFrame([
            {
                "feature": name,
                "n": info["n"],
                "mean": info["summary"].get("mean"),
                "std": info["summary"].get("std"),
                "extremes": info["extreme_values"],
                "mutual_information": info["discriminative_power"].get("mutual_information"),
                "definition": info["definition"],
            }
            for name, info in report["feature_diagnostics"]["distributions"].items()
        ]),
        use_container_width=True,
    )

    st.subheader("Resultados por ventana")
    st.json(report["temporal_diagnostics"]["by_model"])

    st.subheader("Regímenes")
    st.json(report["regime_diagnostics"])

    st.subheader("Modelos")
    st.json(report["model_diagnostics"]["by_model"])

    st.subheader("Targets alternativos (protocolo propuesto)")
    st.json(report["alternative_targets"])

    st.subheader("Hipótesis de investigación futura")
    for hypothesis in report["hypotheses"]:
        with st.expander(f"{hypothesis['hypothesis_id']} — {hypothesis['title']}"):
            st.write(hypothesis["observation"])
            st.write("Evidencia:", ", ".join(hypothesis["evidence"]))
            st.write("Experimento propuesto:", hypothesis["proposed_experiment"])
            st.write("Refutación:", hypothesis["falsification_condition"])
            st.caption(hypothesis["status"])

    st.subheader("Conclusiones y límites")
    st.json(report["conclusions"])
    for item in report["limitations"]:
        st.caption(item)
    identity = service.ml_diagnostics_identity_view()
    st.caption(
        f"Analizador {identity['analyzer_version']} · "
        f"identity_hash {identity['identity_hash'][:12]} · informe {report.get('report_id')}"
    )


def render_ml_training() -> None:
    st.header("ML Training")
    st.caption(
        "Entrenamiento histórico reproducible con separación temporal estricta. "
        "No ejecuta operaciones, no conecta brokers y no presenta métricas de clasificación "
        "como evidencia de rentabilidad."
    )
    datasets = service.list_datasets()
    if not datasets:
        st.error("No hay datasets históricos disponibles.")
        return
    dataset = st.selectbox("Dataset", datasets, key="ml_dataset")
    target_kind = st.selectbox("Objetivo", ("direction", "return"), key="ml_target")
    horizon = st.number_input("Horizonte (barras)", value=5, min_value=1, key="ml_horizon")
    model_kind = st.selectbox("Modelo", ("baseline", "logistic", "random_forest"), key="ml_model")
    features = st.multiselect(
        "Features", ML_FEATURE_OPTIONS,
        default=["close", "ret_1", "ema_20", "vol_rel", "atr_14"], key="ml_features",
    )
    train_fraction = st.number_input(
        "Fracción train", value=0.5, min_value=0.1, max_value=0.8, key="ml_train_fraction"
    )
    val_fraction = st.number_input(
        "Fracción validación", value=0.2, min_value=0.1, max_value=0.4, key="ml_val_fraction"
    )
    gap = st.number_input("Gap", value=int(horizon), min_value=1, key="ml_gap")
    embargo = st.number_input("Embargo", value=int(horizon), min_value=0, key="ml_embargo")
    walk_forward = st.checkbox("Incluir walk-forward", value=True, key="ml_wf")
    capture_r3 = st.checkbox(
        "Capturar evidencia R3 por observación (calibrada y régimen causal)",
        value=False, key="ml_capture_r3",
    )
    decision_instant = st.selectbox(
        "Instante de decisión", ("close", "open"), key="ml_decision_instant"
    )
    capture_provenance = st.checkbox(
        "Persistir procedencia de modelos y calibradores", value=False, key="ml_provenance"
    )
    enforce_temporal = st.checkbox(
        "Aplicar contrato temporal R2 (rechaza evidencia no verificada)",
        value=False, key="ml_enforce_temporal",
    )
    capture_temporal = st.checkbox(
        "Persistir contratos temporales derivados", value=False, key="ml_capture_temporal",
    )
    profile_options = ("(ninguno)", *sorted(service.feature_engineering_profiles()))
    selected_profile = st.selectbox(
        "Perfil de features (opcional)", profile_options, key="ml_feature_profile"
    )
    confirmed = st.checkbox(
        "Confirmo explícitamente iniciar un entrenamiento histórico", key="ml_confirm"
    )
    if st.button("Iniciar entrenamiento", key="ml_run"):
        if not confirmed:
            st.error("Se requiere confirmación explícita antes de entrenar.")
        elif not features:
            st.error("Seleccione al menos una feature.")
        else:
            try:
                result = service.run_ml_training(
                    str(dataset),
                    target_kind=str(target_kind), horizon=int(horizon),
                    model_kind=str(model_kind), feature_cols=tuple(features),
                    train_fraction=float(train_fraction),
                    validation_fraction=float(val_fraction),
                    gap=int(gap), embargo=int(embargo), walk_forward=bool(walk_forward),
                    confirm=True, capture_r3=bool(capture_r3),
                    decision_instant=str(decision_instant),
                    capture_provenance=bool(capture_provenance),
                    enforce_temporal=bool(enforce_temporal),
                    capture_temporal=bool(capture_temporal),
                    feature_profile=(
                        None if selected_profile == "(ninguno)" else str(selected_profile)
                    ),
                )
                st.session_state["ml_report"] = result
            except Exception as exc:  # noqa: BLE001 - surface training failures in UI
                st.error(f"Entrenamiento no completado: {exc}")

    report = st.session_state.get("ml_report")
    if report:
        st.metric("Training ID", report["training_id"])
        st.metric("Observaciones", report["n_rows"])
        st.metric("Test n", len(report["temporal"]["test_indices"]))
        st.metric("Captura R3", report.get("r3_capture_id") or "NO_DISPONIBLE")
        st.metric("Hash calibrador verificado", str(report.get("calibrator_hash_verified")))
        st.metric("Contrato temporal R2", str(report.get("temporal_enforcement", False)))
        st.json(report.get("temporal_status_counts", {}))
        st.json({
            "target": report["target"],
            "temporal": report["temporal"],
            "metrics": report["metrics"],
            "calibration": report["calibration"],
        })
        st.dataframe(
            pd.DataFrame(report["walk_forward"]["folds"]), use_container_width=True
        )
        for warning in report["warnings"]:
            st.warning(warning)

    st.subheader("Entrenamientos anteriores")
    trainings = service.list_ml_trainings()
    if not trainings:
        st.caption("Sin entrenamientos persistidos.")
    else:
        r3_ids = set(service.capture_store_r3().list_trainings())
        st.dataframe(
            pd.DataFrame([
                {
                    "training_id": item["content"]["training_id"],
                    "model": item["content"]["config"]["model"],
                    "target": item["content"]["config"]["target"]["kind"],
                    "n_rows": item["content"]["n_rows"],
                    "r3_capture": (
                        "DISPONIBLE"
                        if item["content"]["training_id"] in r3_ids
                        else "NO_DISPONIBLE"
                    ),
                    "created_at": item.get("created_at"),
                }
                for item in trainings
            ]),
            use_container_width=True,
        )
    identity = service.ml_training_identity_view()
    st.caption(
        f"Analizador {identity['analyzer_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_cost_stress() -> None:
    st.header("Execution Cost Stress Testing")
    st.caption(
        "Simulación analítica de costes sobre ledgers persistidos. No ejecuta operaciones, "
        "no modifica resultados históricos y no conecta brokers."
    )
    if st.button("Analizar escenarios de coste", key="cost_stress_analyze"):
        with st.spinner("Recalculando escenarios a partir de precios de referencia..."):
            st.session_state["cost_stress_report"] = service.analyze_cost_stress()
    report = st.session_state.get("cost_stress_report")
    if report is None:
        st.info("Pulse «Analizar escenarios de coste» para generar el informe.")
        return

    st.metric("Operaciones", report["n_trades"])
    st.metric("Reconstruidas", report["n_simulated"])
    st.metric("Escenarios", len(report["scenarios"]))
    for warning in report["warnings"]:
        st.warning(warning)

    rows = []
    for scenario in report["scenarios"]:
        metrics = report["by_scenario"][scenario["scenario_id"]]
        rows.append({
            "escenario": scenario["label"],
            "categoría": scenario["category"],
            "estado": metrics["status"],
            "n": metrics["n"],
            "net_pnl": metrics["net_pnl"]["value"],
            "expectancy": metrics["expectancy"]["mean"],
            "profit_factor": metrics["profit_factor"],
            "win_rate": metrics["win_rate"],
            "degradación": metrics["degradation"]["value"],
            "cambios_de_signo": report["sign_flips"][scenario["scenario_id"]]["count"],
        })
    st.subheader("Escenarios")
    st.dataframe(pd.DataFrame(rows), use_container_width=True)
    st.plotly_chart(
        degradation_figure(report["scenarios"], report["by_scenario"]),
        use_container_width=True,
    )

    st.subheader("Punto de equilibrio")
    st.json(report["break_even"])

    st.subheader("Sensibilidad LONG/SHORT y por régimen de entrada")
    st.json({"long_short": report["long_short"], "by_entry_regime": report["by_entry_regime"]})

    st.subheader("Resultados por fold OOS")
    st.caption("PnL simulado por escenario; no se equipara al net_return observado del fold.")
    st.dataframe(pd.DataFrame(report["fold_results"]), use_container_width=True)

    st.subheader("Supuestos, definiciones y límites")
    for item in report["assumptions"]:
        st.caption(f"Supuesto: {item}")
    st.json(report["definitions"])
    for item in report["limitations"]:
        st.caption(item)
    identity = service.cost_stress_identity_view()
    st.caption(
        f"Analizador {identity['analyzer_version']} · "
        f"identity_hash {identity['identity_hash'][:12]} · informe {report.get('report_id')}"
    )


def render_performance() -> None:
    st.header("Strategy Performance & Robustness")
    st.caption(
        "Análisis cuantitativo sobre Trade Ledgers y folds OOS persistidos. "
        "No selecciona configuraciones, no usa entrenamiento como OOS y no emite rankings universales."
    )
    if st.button("Analizar rendimiento y robustez", key="performance_analyze"):
        with st.spinner("Agregando operaciones y validando ventanas OOS..."):
            st.session_state["performance_report"] = service.analyze_strategy_performance()
    report = st.session_state.get("performance_report")
    if report is None:
        st.info("Pulse «Analizar rendimiento y robustez» para generar el informe.")
        return

    confidence = report["confidence"]
    st.metric("Nivel de evidencia", confidence["status"])
    st.metric("Operaciones", confidence["n_trades"])
    st.metric("Folds OOS", confidence["n_folds"])
    st.metric("Ventanas independientes", confidence["n_independent_windows"])
    st.caption(confidence["note"])

    for warning in report["warnings"]:
        st.warning(warning)

    st.subheader("Resumen de rendimiento")
    st.json({
        key: report["performance"][key]
        for key in (
            "gross_pnl", "net_pnl", "expectancy", "profit_factor", "win_rate",
            "fees", "slippage", "duration", "mae", "mfe", "concentration", "trade_dependence",
        )
    })
    contributions = report["performance"].get("contribution") or []
    if contributions:
        st.plotly_chart(pnl_distribution_figure(contributions), use_container_width=True)

    st.subheader("Definiciones y tratamiento de ausentes")
    st.json(report["definitions"])

    st.subheader("Rendimiento por régimen")
    st.caption(
        "by_entry_regime es atribución causal; by_exit_regime es descriptivo; "
        "intermediate_regimes solo registra presencia, sin atribuir PnL."
    )
    st.json(report["regime_performance"])

    st.subheader("Robustez y consistencia OOS")
    st.json({
        "oos_consistency": report["robustness"]["oos_consistency"],
        "independent_windows": report["robustness"]["independent_windows"],
        "cost_sensitivity": report["robustness"]["cost_sensitivity"],
        "long_short_stability": report["robustness"]["long_short_stability"],
        "regime_dependence": report["robustness"]["regime_dependence"],
        "temporal_dependence": report["robustness"]["temporal_dependence"],
        "trade_sensitivity": report["robustness"]["trade_sensitivity"],
        "block_bootstrap": report["robustness"]["block_bootstrap"],
    })
    st.dataframe(pd.DataFrame(report["robustness"]["fold_details"]), use_container_width=True)

    st.subheader("Condiciones de refutación y límites")
    for item in report["falsification_conditions"]:
        st.write(f"- {item}")
    for item in report["limitations"]:
        st.caption(item)
    identity = service.performance_identity_view()
    st.caption(
        f"Analizador {identity['analyzer_version']} · "
        f"identity_hash {identity['identity_hash'][:12]} · informe {report.get('report_id')}"
    )


def render_trade_analytics() -> None:
    st.header("Trade Analytics")
    st.caption(
        "Telemetría real de BacktestEngine. Eventos observados, cálculos derivados y "
        "datos no disponibles se presentan por separado. Sin trading real."
    )
    ledgers = service.list_trade_ledgers()
    if not ledgers:
        st.info("No hay telemetría persistida. Ejecute una investigación para generarla.")
        return
    options = [str(item["content"]["experiment_id"]) for item in ledgers]
    selected = st.selectbox("Experimento", options, key="trade_experiment")
    if st.button("Analizar operaciones", key="trade_analyze"):
        st.session_state["trade_report"] = service.analyze_trade_analytics(selected)
    report = st.session_state.get("trade_report")
    if report is None or report.get("experiment_id") != selected:
        st.info("Pulse «Analizar operaciones» para generar el informe.")
        return

    st.metric("Operaciones", report["n_trades"])
    st.metric("Eventos", report["n_events"])
    st.metric("Confianza", report["confidence"]["status"])
    st.caption(report["confidence"]["note"])

    st.subheader("Operaciones")
    ledger = next(
        (item for item in ledgers if item["content"]["experiment_id"] == selected), ledgers[0]
    )
    trades = list(ledger["content"]["trades"])
    st.dataframe(pd.DataFrame(trades), use_container_width=True)
    if trades:
        st.plotly_chart(pnl_distribution_figure(trades), use_container_width=True)

    st.subheader("PnL, costes y duración")
    st.caption(report["pnl_summary"].get("cost_note", ""))
    st.json({
        "pnl": report["pnl_summary"],
        "explicit_costs_recorded": report["cost_analysis"],
        "duration": report["duration"],
        "distribution": report["distribution"],
        "concentration": report["concentration"],
    })

    st.subheader("Position analytics (MAE/MFE y riesgo)")
    st.json(report["position_analytics"])
    for trade in trades[:5]:
        st.caption(
            f"{trade.get('trade_id')}: MAE={trade.get('maer')} MFE={trade.get('mfer')} "
            f"riesgo_inicial={trade.get('initial_risk')} "
            f"resultado/riesgo={trade.get('risk_to_result')}"
        )

    st.subheader("Resultados por dirección, motivo y régimen")
    st.json({
        "by_direction": report["by_direction"],
        "by_exit_reason": report["by_exit_reason"],
        "by_entry_regime": report["by_entry_regime"],
        "by_exit_regime": report["by_exit_regime"],
    })

    st.subheader("Timeline de eventos")
    st.dataframe(pd.DataFrame(report["timeline"]), use_container_width=True)

    identity = service.trade_analytics_identity_view()
    st.caption(
        f"Analizador {identity['analyzer_version']} · "
        f"identity_hash {identity['identity_hash'][:12]}"
    )


def render_strategy_intelligence() -> None:
    st.header("Strategy Intelligence")
    st.caption(
        "Perfilaje y análisis de comportamiento de estrategias con evidencia persistida. "
        "No selecciona configuraciones, no usa OOS como entrenamiento y no introduce modelos de IA."
    )
    datasets = ["— sin dataset —", *service.list_datasets()]
    dataset = st.selectbox(
        "Dataset para recalcular señales", datasets,
        index=1 if len(datasets) > 1 else 0, key="strategy_dataset",
    )
    selected = None if dataset == "— sin dataset —" else str(dataset)
    if st.button("Analizar estrategias persistidas", key="strategy_analyze"):
        with st.spinner("Analizando perfiles, comportamiento y sensibilidad..."):
            st.session_state["strategy_report"] = service.analyze_strategy_intelligence(selected)
    report = st.session_state.get("strategy_report")
    if report is None:
        st.info("Pulse «Analizar estrategias persistidas» para generar el informe.")
        return

    st.metric("Estrategia", report["strategy_id"])
    st.metric("Versión (config_hash)", report["strategy_profile"]["strategy_version"])
    st.metric("Observed", sum(1 for e in report["evidence"] if e["status"] == "OBSERVED"))
    st.metric("No disponible", sum(1 for e in report["evidence"] if e["status"] == "NOT_AVAILABLE"))
    st.caption(report["uncertainty"])

    st.subheader("Perfil")
    profile = report["strategy_profile"]
    st.write(
        f" Dirección: {profile['direction']} · regímenes permitidos: "
        f"{', '.join(profile['allowed_regimes'])}"
    )
    st.write("Indicadores utilizados:", ", ".join(profile["indicators"]) or "ninguno declarado")
    st.write("Umbrales:", profile["thresholds"])
    st.json({
        "warmup_bars": profile["warmup_bars"],
        "executed_trades": profile["executed_trades"],
        "trade_duration": profile["trade_duration"],
    })

    st.subheader("Comportamiento observado")
    behavior = report["behavior_analysis"]
    signal_counts = behavior["signal_counts"]
    if signal_counts["status"] == "OBSERVED":
        st.plotly_chart(signal_counts_figure(signal_counts["value"]["counts"]), use_container_width=True)
        st.json(signal_counts["value"])
    else:
        st.info(signal_counts["reason"])
    st.json({
        "entry_conditions_met": behavior["entry_conditions_met"],
        "exit_conditions_met": behavior["exit_conditions_met"],
        "signals_vs_trades": behavior["signals_vs_trades"],
        "rejected_or_unexecuted": behavior["rejected_or_unexecuted"],
    })

    st.subheader("Sensibilidad de parámetros (exploración/OOS separados)")
    sensitivity = report["parameter_sensitivity"]
    st.json({
        "observations": sensitivity["observations"],
        "compatible_pairs": sensitivity["compatible_pairs"],
        "excluded_pairs": len(sensitivity["excluded_pairs"]),
        "influential_parameters": sensitivity["influential_parameters"],
        "stable_parameters": sensitivity["stable_parameters"],
        "abrupt_changes": sensitivity["abrupt_changes"],
        "interactions": sensitivity["interactions"],
        "robust_regions": sensitivity["robust_regions"],
    })
    for warning in sensitivity["warnings"]:
        st.caption(warning)

    st.subheader("Comportamiento por régimen")
    regime = report["regime_analysis"]
    st.json({
        "available": regime["available"],
        "signal_counts_by_regime": regime["signal_counts_by_regime"],
        "performance_by_regime": regime["performance_by_regime"],
        "exposure_by_regime": regime["exposure_by_regime"],
    })
    for item in regime["proposed_instrumentation"]:
        st.caption(f"Instrumentación propuesta: {item}")

    st.subheader("Comparación de estrategias")
    for pair in report["strategy_comparison"]["pairs"]:
        st.write(
            f"**{pair['a']} vs {pair['b']}** — comparable: {pair['comparable']} — "
            f"advertencias: {', '.join(pair['warnings']) or 'ninguna'}"
        )
    st.caption("Sin ranking universal; net_return no decide por sí solo.")

    st.subheader("Robustez, recomendaciones y límites")
    st.json(report["robustness_assessment"])
    for item in report["recommendations"]:
        st.write(f"- {item}")
    for item in report["limitations"]:
        st.caption(item)
    identity = service.strategy_identity_view()
    st.caption(
        f"Analizador {identity['analyzer_version']} · "
        f"identity_hash {identity['identity_hash'][:12]} · "
        f"informe {report.get('report_id')}"
    )


def render_quality() -> None:
    st.header("Market Data Quality")
    st.caption(
        "Validación no destructiva: detecta y documenta incidencias sin limpiar, eliminar "
        "ni corregir registros. Las anomalías estadísticas son señales, no corrupción automática."
    )
    datasets = service.list_datasets()
    if not datasets:
        st.error("No hay datasets históricos disponibles en el directorio configurado.")
        return
    dataset = st.selectbox("Dataset histórico", datasets, key="quality_dataset")
    if st.button("Analizar calidad del dataset", key="quality_analyze"):
        with st.spinner("Analizando integridad temporal, OHLCV y estadística..."):
            st.session_state["quality_report"] = service.analyze_quality_dataset(dataset)
    report = st.session_state.get("quality_report")
    if report is None or report.get("dataset") != dataset:
        st.info("Pulse «Analizar calidad del dataset» para generar el informe.")
        return

    status = report["eligibility_status"]
    st.metric("Estado", status)
    st.metric("Apto para investigación", "SÍ" if report["research_eligible"] else "NO")
    st.metric("Registros", report["n_rows"])
    st.write(f"Periodo: {report['period_start']} — {report['period_end']}")
    st.caption(f"Dataset: `{dataset}` · timeframe: {report['timeframe']}")

    severity_counts = report["metrics"]["severity_counts"]
    for severity, count in severity_counts.items():
        st.metric(severity, count)
    for reason in report["blocking_reasons"]:
        st.error(f"Bloqueo: {reason}")
    if status == "PASS_WITH_WARNINGS":
        st.warning("Existen advertencias o HIGH no bloqueantes; revisar antes de concluir.")
    elif status == "PASS":
        st.success("Sin incidencias bloqueantes ni advertencias.")

    issues = report["issues"]
    for category, label in (
        ("TEMPORAL_INTEGRITY", "Huecos e integridad temporal"),
        ("OHLCV_INTEGRITY", "Problemas OHLCV"),
        ("STATISTICAL", "Anomalías estadísticas"),
        ("CROSS_TIMEFRAME", "Consistencia 1m/5m"),
    ):
        st.subheader(label)
        selected = [issue for issue in issues if issue["category"] == category]
        if not selected:
            st.caption("Sin incidencias registradas.")
            continue
        for issue in selected:
            with st.expander(f"[{issue['severity']}] {issue['issue_id']}"):
                st.write(issue["description"])
                st.write("Impacto potencial:", issue["potential_impact"])
                st.write("Recomendación:", issue["recommendation"])
                st.json(issue["evidence"])

    temporal = report["metrics"].get("temporal", {})
    if temporal.get("expected_interval_seconds"):
        st.caption(
            f"Intervalo esperado: {temporal['expected_interval_seconds']} s · "
            f"huecos: {temporal.get('n_gaps', 0)} · "
            f"esperados: {temporal.get('n_expected_gaps', 0)} · "
            f"cobertura: {temporal.get('coverage_ratio')}"
        )
    cross = report["metrics"].get("cross_timeframe", {})
    if cross:
        st.caption(
            f"Velas 1m/5m coincidentes: {cross.get('matched_bars')} de "
            f"{cross.get('high_bars')} · incompletas: {cross.get('incomplete_bars')}"
        )
    identity = report["validator_identity"]
    st.json(
        {
            "dataset_sha256": report["dataset_sha256"],
            "validator_version": identity["validator_version"],
            "source_sha256": identity["source_sha256"],
            "configuration_sha256": identity["configuration_sha256"],
            "identity_hash": identity["identity_hash"],
            "report_id": report.get("report_id"),
        }
    )


def main() -> None:
    st.set_page_config(page_title="TradingAI Research", layout="wide")
    st.title("TradingAI_BTC — Research Dashboard")
    st.caption("Investigación histórica. Sin broker, órdenes reales ni trading en vivo.")
    section = st.sidebar.radio("Sección", SECTIONS, key="research_section")
    if section == "Overview":
        render_overview()
    elif section == "Research Lab":
        render_research_lab()
    elif section == "Experiment Explorer":
        render_experiment_explorer()
    elif section == "Walk-Forward Validation":
        render_walkforward()
    elif section == "Provenance & Diagnostics":
        render_provenance()
    elif section == "Research Intelligence":
        render_intelligence()
    elif section == "Market Data Quality":
        render_quality()
    elif section == "Strategy Intelligence":
        render_strategy_intelligence()
    elif section == "Trade Analytics":
        render_trade_analytics()
    elif section == "Strategy Performance & Robustness":
        render_performance()
    elif section == "Execution Cost Stress Testing":
        render_cost_stress()
    elif section == "ML Training":
        render_ml_training()
    elif section == "ML Diagnostics":
        render_ml_diagnostics()
    elif section == "ML Prediction Evidence":
        render_prediction_evidence()
    elif section == "ML Experimental Protocol":
        render_experimental_protocol()
    elif section == "ML Experiment Execution":
        render_experiment_execution()
    elif section == "Prediction Evidence R2":
        render_prediction_evidence_r2()
    elif section == "Prediction Capture R3":
        render_prediction_capture_r3()
    elif section == "Model Provenance":
        render_model_provenance()
    elif section == "Temporal Diagnostics":
        render_temporal_diagnostics()
    elif section == "ML Verified Evaluation":
        render_verified_evaluation()
    elif section == "Statistical Reliability":
        render_statistical_reliability()
    elif section == "Feature Engineering":
        render_feature_engineering()
    elif section == "ML Feature Diagnostics":
        render_ml_feature_diagnostics()
    elif section == "ML Feature Stability Research":
        render_feature_stability_research()
    elif section == "ML Feature Scale Normalization":
        render_feature_scale_normalization()
    elif section == "ML Feature Selection Research":
        render_feature_selection_research()
    elif section == "Feature Selection Evidence":
        render_feature_selection_evidence()
    elif section == "Partition Evidence Verification":
        render_partition_evidence_verification()
    elif section == "ML Feature Candidate Validation":
        render_feature_candidate_validation()
    elif section == "Feature Candidate Training":
        render_feature_candidate_training()
    elif section == "Feature Candidate Preflight":
        render_feature_candidate_preflight()
    elif section == "First Controlled Experiment":
        render_first_controlled_experiment()
    elif section == "Feature Evidence Chain":
        render_feature_evidence_chain()


if __name__ == "__main__":
    main()
