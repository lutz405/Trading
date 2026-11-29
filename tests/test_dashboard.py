from pathlib import Path

import numpy as np
import pandas as pd
from streamlit.testing.v1 import AppTest

from tradingai.dashboard import service
from tradingai.dashboard.app import candlestick_figure, equity_dataframe, load_broker
from tradingai.research.orchestrator import OrchestratorError

APP = Path(__file__).resolve().parents[1] / "src/tradingai/dashboard/app.py"


def make_df(n=300, offset=0.0):
    close = 100.0 + offset + np.arange(n) * 0.2
    rng = np.random.default_rng(7)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC"),
            "open": close + rng.normal(0, 0.01, n),
            "high": close + 0.3,
            "low": close - 0.3,
            "close": close,
            "volume": rng.uniform(1, 5, n),
        }
    )


def write_dataset(tmp_path, offset=0.0):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    make_df(offset=offset).to_parquet(data / "BTC_USDT_5m.parquet", index=False)
    return data


def make_config(store_root, research_id="study"):
    return service.build_research_config(
        research_id=research_id,
        timeframe="BTC_USDT_5m.parquet",
        strategy_preset="trend_long",
        threshold_low=100.0,
        threshold_high=120.0,
        allowed_regimes=("trend_up", "trend_down", "range"),
        adx_threshold=20.0,
        atr_norm_threshold=1.0,
        ema_span=20,
        objective="net_return",
        min_trades=1,
        max_drawdown=0.0,
        max_candidates=2,
        wf_mode="expanding",
        initial_train_size=160,
        test_size=40,
        step=80,
        gap=5,
        warmup_bars=30,
        min_obs_per_window=40,
        min_folds=1,
    )


def test_load_broker_empty(tmp_path):
    b = load_broker(str(tmp_path / "s.json"))
    assert b.capital == 10000.0


def test_candlestick_figure():
    df = pd.DataFrame(
        {"timestamp": pd.date_range("2024-01-01", periods=3, freq="h", tz="UTC"),
         "open": [1, 2, 3], "high": [2, 3, 4], "low": [0, 1, 2], "close": [1.5, 2.5, 3.5]}
    )
    assert candlestick_figure(df) is not None


def test_equity_dataframe_empty(tmp_path):
    assert isinstance(equity_dataframe(load_broker(str(tmp_path / "nope.json"))), pd.DataFrame)


def test_list_and_load_dataset(tmp_path, monkeypatch):
    data = write_dataset(tmp_path)
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    assert service.list_datasets() == ["BTC_USDT_5m.parquet"]
    assert len(service.load_dataset("BTC_USDT_5m.parquet")) == 300


def test_create_and_execute_synthetic_research(tmp_path, monkeypatch):
    data = write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    frame = service.load_dataset("BTC_USDT_5m.parquet")
    before = frame.copy(deep=True)
    config = make_config(store)
    bounds = service.validate_research_config(frame, config)
    assert bounds["first_oos_start"] >= bounds["discovery_end"]
    summary = service.execute_research(frame, config)
    assert summary["status"] == "COMPLETED"
    assert service.list_research_summaries()
    assert service.list_experiment_records()
    pd.testing.assert_frame_equal(frame, before)


def test_incomplete_research_is_visible(tmp_path, monkeypatch):
    data = write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    frame = service.load_dataset("BTC_USDT_5m.parquet")
    bad = make_config(store, "incomplete")
    bad = bad.__class__(
        **{**bad.__dict__, "walk_forward": bad.walk_forward.__class__(
            **{**bad.walk_forward.__dict__, "step": 10}
        )}
    )
    try:
        service.execute_research(frame, bad)
    except OrchestratorError:
        pass
    summaries = service.list_research_summaries()
    assert any(s["research_id"] == "incomplete" and s["status"] == "INCOMPLETE" for s in summaries)


def test_compare_compatible_and_incompatible(tmp_path, monkeypatch):
    first_data = write_dataset(tmp_path, 0.0)
    second_data = tmp_path / "second"
    second_data.mkdir(exist_ok=True)
    make_df(offset=500.0).to_parquet(second_data / "BTC_USDT_5m.parquet", index=False)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    service.execute_research(service.load_dataset("BTC_USDT_5m.parquet", first_data), make_config(store, "a"))
    service.execute_research(service.load_dataset("BTC_USDT_5m.parquet", second_data), make_config(store, "b"))
    records = service.list_experiment_records()
    ids = [r["content"]["experiment_id"] for r in records]
    comparisons = service.compare_records(store, ids[:2])
    assert comparisons
    assert "different period" in comparisons[0]["warnings"] or "different data hash" in comparisons[0]["warnings"]


def test_streamlit_overview_and_no_auto_run(tmp_path, monkeypatch):
    data = write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    assert not at.exception
    assert len(at.metric) >= 5
    assert list(store.glob("*.rjson")) == []
    at.radio[0].set_value("Overview").run()
    assert not at.exception
    assert any("candidato exploratorio" in w.value.lower() for w in at.warning)


def test_streamlit_walkforward_distinguishes_candidates(tmp_path, monkeypatch):
    data = write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    service.execute_research(service.load_dataset("BTC_USDT_5m.parquet", data), make_config(store))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Walk-Forward Validation").run()
    assert not at.exception
    assert any("no equivale a una estrategia validada" in w.value for w in at.warning)


def test_streamlit_provenance_incomplete(monkeypatch, tmp_path):
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    monkeypatch.setattr(
        service,
        "provenance_view",
        lambda root, research_id=None: {
            "package_version": "0.1.0",
            "source_hash": "abc",
            "code_identity_hash": "def",
            "git_head": "NO_DISPONIBLE",
            "git_dirty": "NO_DISPONIBLE",
            "source_scope": "CODE_MODULES",
            "data_hash": None,
            "context_hash": None,
            "config_hash": None,
            "coverage_note": "alcance limitado",
        },
    )
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Provenance & Diagnostics").run()
    assert not at.exception
    assert any("NO_DISPONIBLE" in w.value for w in at.warning)


def test_streamlit_error_handling(tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(empty))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(tmp_path / "research"))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Research Lab").run()
    assert not at.exception
    assert any("No hay datasets" in e.value for e in at.error)


def _click_label(at, label):
    for button in at.button:
        if button.label == label:
            button.click().run()
            return
    raise AssertionError(f"botón no encontrado: {label}")


def test_intelligence_section_does_not_run_research_on_open(tmp_path, monkeypatch):
    data = write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Research Intelligence").run()
    assert not at.exception
    assert list(store.glob("*.rjson")) == []
    assert any("Análisis determinista" in c.value for c in at.caption)


def test_intelligence_analysis_and_generation_do_not_execute(tmp_path, monkeypatch):
    data = write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    monkeypatch.setenv("TRADINGAI_INTELLIGENCE_ROOT", str(tmp_path / "intelligence"))
    service.execute_research(service.load_dataset("BTC_USDT_5m.parquet", data), make_config(store))
    before = sorted(p.name for p in store.glob("*.rjson"))

    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Research Intelligence").run()
    _click_label(at, "Analizar investigaciones persistidas")
    assert not at.exception
    assert len(at.metric) >= 4
    _click_label(at, "Generar hipótesis y propuestas")
    assert not at.exception
    assert sorted(p.name for p in store.glob("*.rjson")) == before
    intelligence_dir = store / "intelligence"
    assert (intelligence_dir / "hyp").exists() is False
    assert list(intelligence_dir.glob("hyp_*.json"))


def test_intelligence_requires_explicit_confirmation(tmp_path, monkeypatch):
    data = write_dataset(tmp_path)
    store = tmp_path / "research"
    monkeypatch.setenv("TRADINGAI_DATA_DIR", str(data))
    monkeypatch.setenv("TRADINGAI_STORE_ROOT", str(store))
    monkeypatch.setenv("TRADINGAI_INTELLIGENCE_ROOT", str(tmp_path / "intelligence"))
    service.execute_research(service.load_dataset("BTC_USDT_5m.parquet", data), make_config(store))
    service.analyze_quality_dataset("BTC_USDT_5m.parquet", store)
    before = sorted(p.name for p in store.glob("*.rjson"))

    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.radio[0].set_value("Research Intelligence").run()
    _click_label(at, "Analizar investigaciones persistidas")
    _click_label(at, "Generar hipótesis y propuestas")
    _click_label(at, "Generar configuración experimental")
    assert sorted(p.name for p in store.glob("*.rjson")) == before
    assert not at.exception

    _click_label(at, "Iniciar investigación")
    assert sorted(p.name for p in store.glob("*.rjson")) == before
    assert any("confirmación explícita" in e.value for e in at.error)

    at.checkbox[0].check().run()
    _click_label(at, "Iniciar investigación")
    assert not at.exception
    assert len(list(store.glob("*.rjson"))) > len(before)
