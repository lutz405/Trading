"""Descriptive, read-only research on scale vs relative-behaviour drift.

This module reuses the train-only context built by
:mod:`ml_feature_stability_research`.  If that context cannot prove temporal
isolation it returns ``NOT_VERIFIABLE`` and stops without analysing anything.

It does not train, predict, persist artifacts, or authorise candidates.  A
transformation that is statistically more stable is *not* claimed to be more
predictive.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np
import pandas as pd

from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_stability_research as sr
from tradingai.research.ml_temporal_contract import content_sha256

STATUS_OBSERVED = sr.STATUS_OBSERVED
STATUS_INSUFFICIENT = sr.STATUS_INSUFFICIENT
STATUS_NOT_VERIFIABLE = sr.STATUS_NOT_VERIFIABLE
STATUS_NOT_AVAILABLE = sr.STATUS_NOT_AVAILABLE

INVESTIGATION_VERSION = "1.0.0"

SCALE_DRIVEN_DRIFT = "SCALE_DRIVEN_DRIFT"
RELATIVE_BEHAVIOR_DRIFT = "RELATIVE_BEHAVIOR_DRIFT"
MIXED_DRIFT = "MIXED_DRIFT"
NO_MATERIAL_DRIFT = "NO_MATERIAL_DRIFT_OBSERVED"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

LEVEL_FEATURES: tuple[str, ...] = (
    "close", "vwap", "sma_20", "ema_20", "bb_upper", "bb_lower",
    "bb_mid", "vol_mean",
)

# Every transformation is a deterministic element-wise function of causal,
# already-computed features.  No future row is referenced.  OPEN availability
# is inherited from the one-bar shift applied by Feature Engineering R1.
TRANSFORMATIONS: dict[str, dict[str, Any]] = {
    "close_rel_sma20": {
        "formula": "close / sma_20 - 1",
        "units": "adimensional (ratio)",
        "sources": ("close", "sma_20"),
        "level_feature": "close",
        "lookback": 20,
        "availability": ("CLOSE", "OPEN"),
        "problem": "elimina el nivel absoluto del precio frente a su media de 20 barras",
        "preserves": "desviación relativa del precio respecto a la tendencia de corto plazo",
        "loses": "nivel absoluto del precio y escala monetaria",
        "redundancy": "solapa con close_rel_ema20; no con las features de retorno",
        "requires_original": True,
        "causal": True,
        "warmup": "hereda 20 barras de sma_20; sin warmup adicional",
        "open_close_safe": True,
    },
    "close_rel_ema20": {
        "formula": "close / ema_20 - 1",
        "units": "adimensional (ratio)",
        "sources": ("close", "ema_20"),
        "level_feature": "close",
        "lookback": 20,
        "availability": ("CLOSE", "OPEN"),
        "problem": "elimina el nivel absoluto del precio frente a su EMA de 20 barras",
        "preserves": "desviación relativa respecto a una media ponderada reciente",
        "loses": "nivel absoluto del precio; distinto peso temporal que SMA",
        "redundancy": "solapa con close_rel_sma20",
        "requires_original": True,
        "causal": True,
        "warmup": "hereda 20 barras de ema_20; sin warmup adicional",
        "open_close_safe": True,
    },
    "close_rel_vwap": {
        "formula": "(close - vwap) / close",
        "units": "adimensional (ratio)",
        "sources": ("close", "vwap"),
        "level_feature": "vwap",
        "lookback": 1,
        "availability": ("CLOSE", "OPEN"),
        "problem": "mide la distancia VWAP-close relativa al precio en lugar de su diferencia monetaria",
        "preserves": "desviación del precio medio ponderado por volumen dentro de la sesión",
        "loses": "nivel absoluto de VWAP y de close",
        "redundancy": "baja con las medias móviles; VWAP es acumulativo intradía",
        "requires_original": True,
        "causal": True,
        "warmup": "sin warmup adicional; VWAP acumula solo barras pasadas de la sesión",
        "open_close_safe": True,
    },
    "bb_upper_rel_close": {
        "formula": "(bb_upper - close) / close",
        "units": "adimensional (ratio)",
        "sources": ("bb_upper", "close"),
        "level_feature": "bb_upper",
        "lookback": 20,
        "availability": ("CLOSE", "OPEN"),
        "problem": "expresa la banda superior como distancia relativa al precio",
        "preserves": "posición del precio dentro del canal de volatilidad",
        "loses": "nivel absoluto de la banda",
        "redundancy": "complementaria de bb_lower_rel_close",
        "requires_original": True,
        "causal": True,
        "warmup": "hereda 20 barras de Bollinger; sin warmup adicional",
        "open_close_safe": True,
    },
    "bb_lower_rel_close": {
        "formula": "(close - bb_lower) / close",
        "units": "adimensional (ratio)",
        "sources": ("bb_lower", "close"),
        "level_feature": "bb_lower",
        "lookback": 20,
        "availability": ("CLOSE", "OPEN"),
        "problem": "expresa la banda inferior como distancia relativa al precio",
        "preserves": "posición del precio dentro del canal de volatilidad",
        "loses": "nivel absoluto de la banda",
        "redundancy": "complementaria de bb_upper_rel_close",
        "requires_original": True,
        "causal": True,
        "warmup": "hereda 20 barras de Bollinger; sin warmup adicional",
        "open_close_safe": True,
    },
    "bb_width_rel_mid": {
        "formula": "(bb_upper - bb_lower) / bb_mid",
        "units": "adimensional (ratio)",
        "sources": ("bb_upper", "bb_lower", "bb_mid"),
        "level_feature": "bb_mid",
        "lookback": 20,
        "availability": ("CLOSE", "OPEN"),
        "problem": "mide la anchura del canal como volatilidad relativa, no monetaria",
        "preserves": "compresión/expansión de la volatilidad de Bollinger",
        "loses": "nivel absoluto de las bandas y del precio",
        "redundancy": "baja con medidas de volatilidad de retornos",
        "requires_original": True,
        "causal": True,
        "warmup": "hereda 20 barras de Bollinger; sin warmup adicional",
        "open_close_safe": True,
    },
    "ema_sma_spread_rel": {
        "formula": "(ema_20 - sma_20) / close",
        "units": "adimensional (ratio)",
        "sources": ("ema_20", "sma_20", "close"),
        "level_feature": "ema_20",
        "lookback": 20,
        "availability": ("CLOSE", "OPEN"),
        "problem": "normaliza la distancia EMA-SMA por el precio para evitar escala monetaria",
        "preserves": "desfase entre reacción rápida y lenta de la media",
        "loses": "nivel absoluto de ambas medias",
        "redundancy": "solapa parcialmente con close_rel_sma20 y close_rel_ema20",
        "requires_original": True,
        "causal": True,
        "warmup": "hereda 20 barras de ambas medias; sin warmup adicional",
        "open_close_safe": True,
    },
    "volume_rel_mean": {
        "formula": "volume / vol_mean",
        "units": "adimensional (ratio)",
        "sources": ("volume", "vol_mean"),
        "level_feature": "vol_mean",
        "lookback": 20,
        "availability": ("CLOSE", "OPEN"),
        "problem": "forma ya normalizada del volumen; se documenta en lugar de duplicarla",
        "preserves": "volumen relativo a su media histórica de 20 barras",
        "loses": "nivel absoluto del volumen",
        "redundancy": "es exactamente la feature existente vol_rel",
        "requires_original": True,
        "causal": True,
        "warmup": "hereda 20 barras de vol_mean; sin warmup adicional",
        "open_close_safe": True,
    },
}

LEVEL_FEATURES_BY_TRANSFORM: dict[str, tuple[str, ...]] = {
    "close_rel_sma20": ("close", "sma_20"),
    "close_rel_ema20": ("close", "ema_20"),
    "close_rel_vwap": ("vwap", "close"),
    "bb_upper_rel_close": ("bb_upper", "close"),
    "bb_lower_rel_close": ("bb_lower", "close"),
    "bb_width_rel_mid": ("bb_mid", "bb_upper", "bb_lower"),
    "ema_sma_spread_rel": ("ema_20", "sma_20"),
    "volume_rel_mean": ("vol_mean",),
}

PRIMARY_TRANSFORMS: dict[str, tuple[str, ...]] = {
    "close": ("close_rel_sma20", "close_rel_ema20", "close_rel_vwap"),
    "vwap": ("close_rel_vwap",),
    "sma_20": ("close_rel_sma20", "ema_sma_spread_rel"),
    "ema_20": ("close_rel_ema20", "ema_sma_spread_rel"),
    "bb_upper": ("bb_upper_rel_close", "bb_width_rel_mid"),
    "bb_lower": ("bb_lower_rel_close", "bb_width_rel_mid"),
    "bb_mid": ("bb_width_rel_mid",),
    "vol_mean": ("volume_rel_mean",),
}


def _compute(name: str, frame: pd.DataFrame) -> pd.Series:
    """Element-wise computation; no shift, no future row, no filling."""

    if name == "close_rel_sma20":
        return frame["close"] / frame["sma_20"] - 1.0
    if name == "close_rel_ema20":
        return frame["close"] / frame["ema_20"] - 1.0
    if name == "close_rel_vwap":
        return (frame["close"] - frame["vwap"]) / frame["close"]
    if name == "bb_upper_rel_close":
        return (frame["bb_upper"] - frame["close"]) / frame["close"]
    if name == "bb_lower_rel_close":
        return (frame["close"] - frame["bb_lower"]) / frame["close"]
    if name == "bb_width_rel_mid":
        return (frame["bb_upper"] - frame["bb_lower"]) / frame["bb_mid"]
    if name == "ema_sma_spread_rel":
        return (frame["ema_20"] - frame["sma_20"]) / frame["close"]
    if name == "volume_rel_mean":
        return frame["volume"] / frame["vol_mean"]
    raise KeyError(f"transformación desconocida: {name}")


def _available(name: str, frame: pd.DataFrame) -> bool:
    meta = TRANSFORMATIONS[name]
    return all(source in frame.columns for source in meta["sources"])


def _finite_values(series: pd.Series) -> np.ndarray:
    values = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    return values[np.isfinite(values)]


def _segment_stats(frame: pd.DataFrame, name: str,
                   segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, segment in enumerate(segments, start=1):
        block = frame.iloc[int(segment["start"]):int(segment["end"])][name]
        raw = pd.to_numeric(block, errors="coerce").to_numpy(dtype=float)
        valid = raw[np.isfinite(raw)]
        row: dict[str, Any] = {
            "segment": f"segment_{idx:02d}",
            "n_total": len(raw),
            "n_valid": len(valid),
            "n_nan": int(np.isnan(raw).sum()),
            "n_inf": int(np.isinf(raw).sum()),
            "coverage": len(valid) / len(raw) if len(raw) else None,
        }
        if len(valid) >= 30:
            row.update({
                "mean": float(np.mean(valid)),
                "std": float(np.std(valid, ddof=0)),
                "median": float(np.median(valid)),
                "p5": float(np.percentile(valid, 5)),
                "p95": float(np.percentile(valid, 95)),
            })
        else:
            row.update({"mean": None, "std": None, "median": None,
                        "p5": None, "p95": None})
        out.append(row)
    return out


def _drift_between(segments_stats: list[dict[str, Any]],
                   frame: pd.DataFrame, name: str, segments: list[dict[str, Any]],
                   thresholds: Mapping[str, Any]) -> dict[str, Any]:
    changes: list[dict[str, Any]] = []
    for idx in range(1, len(segments_stats)):
        base, current = segments_stats[idx - 1], segments_stats[idx]
        if base.get("mean") is None or current.get("mean") is None:
            changes.append({
                "from": base["segment"], "to": current["segment"],
                "status": STATUS_INSUFFICIENT,
            })
            continue
        base_values = _finite_values(frame.iloc[
            int(segments[idx - 1]["start"]):int(segments[idx - 1]["end"])
        ][name])
        current_values = _finite_values(frame.iloc[
            int(segments[idx]["start"]):int(segments[idx]["end"])
        ][name])
        psi = fd.population_stability_index(
            pd.Series(base_values), pd.Series(current_values),
            bins=int(thresholds.get("psi_bins", 10)),
        )
        raw_psi = psi.get("psi")
        psi_value = float(raw_psi) if raw_psi is not None else None
        normalized_shift = (
            abs(current["mean"] - base["mean"]) / base["std"]
            if base["std"] else None
        )
        dispersion_ratio = (
            current["std"] / base["std"] if base["std"] else None
        )
        reasons: list[str] = []
        psi_high = float(thresholds.get("psi_high", 0.25))
        psi_warning = float(thresholds.get("psi_warning", 0.10))
        shift_warning = float(thresholds.get("mean_shift_warning", 0.50))
        if psi_value is not None and psi_value >= psi_high:
            reasons.append("psi_high")
        elif psi_value is not None and psi_value >= psi_warning:
            reasons.append("psi_warning")
        if normalized_shift is not None and normalized_shift >= shift_warning:
            reasons.append("mean_shift_warning")
        scale_variation = (
            abs(dispersion_ratio - 1.0) if dispersion_ratio is not None else None
        )
        if scale_variation is not None and scale_variation >= shift_warning:
            reasons.append("scale_shift_warning")
        # PSI alone (moderate) is never sufficient to declare instability.
        is_warning = "psi_high" in reasons or len(reasons) >= 2
        changes.append({
            "from": base["segment"], "to": current["segment"],
            "psi": psi_value,
            "psi_status": psi.get("status"),
            "normalized_mean_shift": normalized_shift,
            "mean_delta": current["mean"] - base["mean"],
            "dispersion_ratio": dispersion_ratio,
            "scale_variation": scale_variation,
            "reasons": reasons,
            "status": "WARNING" if is_warning else "VALID",
        })
    unstable = any(
        change.get("status") == "WARNING" for change in changes
    )
    return {"changes": changes, "unstable": unstable,
            "n_insufficient": sum(
                1 for change in changes if change.get("status") == STATUS_INSUFFICIENT
            )}


def _correlation_original_transform(frame: pd.DataFrame, original: str,
                                    transformed: str,
                                    segments: list[dict[str, Any]]) -> dict[str, Any]:
    values: dict[str, float | None] = {}
    for idx, segment in enumerate(segments, start=1):
        block = frame.iloc[int(segment["start"]):int(segment["end"])][
            [original, transformed]
        ].to_numpy(dtype=float)
        valid = block[np.isfinite(block).all(axis=1)]
        if len(valid) < 30 or np.std(valid[:, 0]) == 0 or np.std(valid[:, 1]) == 0:
            values[f"segment_{idx:02d}"] = None
        else:
            values[f"segment_{idx:02d}"] = float(
                np.corrcoef(valid[:, 0], valid[:, 1])[0, 1]
            )
    usable = [value for value in values.values() if value is not None]
    spread = max(usable) - min(usable) if len(usable) == len(values) and usable else None
    return {
        "per_segment": values,
        "spread": spread,
        "relation_stable": spread is not None and spread <= 0.20,
        "status": STATUS_OBSERVED if usable else STATUS_INSUFFICIENT,
    }


def _classify(original_unstable: bool, transformed_unstable: bool,
              insufficient: bool) -> str:
    if insufficient:
        return INSUFFICIENT_EVIDENCE
    if original_unstable and transformed_unstable:
        return MIXED_DRIFT
    if original_unstable and not transformed_unstable:
        return SCALE_DRIVEN_DRIFT
    if not original_unstable and transformed_unstable:
        return RELATIVE_BEHAVIOR_DRIFT
    return NO_MATERIAL_DRIFT


def load_scale_context(*, root: Any = None, dataset_path: Any = None,
                       expected_dataset_hash: str | None = None) -> dict[str, Any]:
    """Reuse the train-only context; never continue without proven isolation."""

    ctx = sr.load_investigation_context(
        root=root, dataset_path=dataset_path,
        expected_dataset_hash=expected_dataset_hash,
    )
    if ctx["isolation_status"] != STATUS_OBSERVED:
        return {
            "status": STATUS_NOT_VERIFIABLE,
            "isolation_status": ctx["isolation_status"],
            "failed_checks": ctx["failed_checks"],
            "frame": None,
        }
    return {**ctx, "status": STATUS_OBSERVED}


def transformation_inventory(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Document formula, units, dependencies, lookback and temporal availability."""

    if ctx["status"] != STATUS_OBSERVED:
        return {"status": STATUS_NOT_VERIFIABLE, "transformations": {}}
    frame = ctx["train_frame"]
    items: dict[str, Any] = {}
    for name, meta in sorted(TRANSFORMATIONS.items()):
        available = _available(name, frame) if frame is not None else False
        items[name] = {
            "status": STATUS_OBSERVED if available else STATUS_NOT_AVAILABLE,
            **{key: value for key, value in meta.items()},
        }
    return {
        "status": STATUS_OBSERVED,
        "transformations": items,
        "note": (
            "OPEN usa los features ya desplazados una barra por Feature Engineering R1; "
            "ninguna transformación consulta la fila siguiente."
        ),
    }


def scale_comparison(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Compare each original level feature against its relative transformations."""

    if ctx["status"] != STATUS_OBSERVED:
        return {"status": STATUS_NOT_VERIFIABLE, "levels": {}, "transformations": {}}
    frame = ctx["train_frame"]
    fd1 = ctx["artifacts"]["FD1"]
    segments = list((fd1.get("stability") or {}).get("segments") or [])
    thresholds = fd1.get("thresholds") or fd.DEFAULT_THRESHOLDS
    available_transforms = [
        name for name in sorted(TRANSFORMATIONS) if _available(name, frame)
    ]

    augmented = frame.assign(**{
        name: _compute(name, frame) for name in available_transforms
    })

    computed: dict[str, dict[str, Any]] = {}
    for name in available_transforms:
        original = TRANSFORMATIONS[name]["level_feature"]
        stats = _segment_stats(augmented, name, segments)
        drift = _drift_between(stats, augmented, name, segments, thresholds)
        computed[name] = {
            "status": STATUS_OBSERVED,
            "formula": TRANSFORMATIONS[name]["formula"],
            "units": TRANSFORMATIONS[name]["units"],
            "level_feature": original,
            "segments": stats,
            "drift": drift,
        }

    levels: dict[str, Any] = {}
    for level in LEVEL_FEATURES:
        if level not in frame.columns:
            levels[level] = {"status": STATUS_NOT_AVAILABLE}
            continue
        original_stats = _segment_stats(augmented, level, segments)
        original_drift = _drift_between(
            original_stats, augmented, level, segments, thresholds
        )
        related = [name for name in available_transforms
                   if level in LEVEL_FEATURES_BY_TRANSFORM[name]]
        details: list[dict[str, Any]] = []
        for transform in related:
            correlation = _correlation_original_transform(
                augmented, level, transform, segments
            )
            details.append({
                "transformation": transform,
                "formula": TRANSFORMATIONS[transform]["formula"],
                "transformed_drift": computed[transform]["drift"],
                "original_transformed_correlation": correlation,
            })
        insufficient = (
            original_drift["n_insufficient"] > 0
            or any(item["transformed_drift"]["n_insufficient"] > 0 for item in details)
            or not details
        )
        classes = [
            _classify(original_drift["unstable"],
                      item["transformed_drift"]["unstable"], insufficient)
            for item in details
        ]
        if insufficient:
            classification = INSUFFICIENT_EVIDENCE
        elif SCALE_DRIVEN_DRIFT in classes and MIXED_DRIFT not in classes \
                and RELATIVE_BEHAVIOR_DRIFT not in classes:
            classification = SCALE_DRIVEN_DRIFT
        elif RELATIVE_BEHAVIOR_DRIFT in classes and SCALE_DRIVEN_DRIFT not in classes:
            classification = RELATIVE_BEHAVIOR_DRIFT
        elif MIXED_DRIFT in classes:
            classification = MIXED_DRIFT
        else:
            classification = NO_MATERIAL_DRIFT
        levels[level] = {
            "status": STATUS_OBSERVED,
            "classification": classification,
            "original_segments": original_stats,
            "original_drift": original_drift,
            "transformations": details,
            "fd1_drift_reasons": sorted({
                str(reason)
                for change in (fd1.get("drift") or {}).get("changes", {}).get(level, [])
                for reason in change.get("reasons") or []
            }),
        }
    return {
        "status": STATUS_OBSERVED,
        "isolation_status": ctx["isolation_status"],
        "n_observations": len(frame),
        "partition": "train",
        "levels": levels,
        "transformations": computed,
        "classifications": {
            name: sum(1 for item in levels.values()
                      if item.get("classification") == name)
            for name in sorted({item.get("classification") for item in levels.values()})
        },
        "note": "PSI es descriptivo y nunca se usa como único criterio de aceptación.",
    }


def transform_evaluation(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Per-transformation documentation of scope, losses and causality."""

    if ctx["status"] != STATUS_OBSERVED:
        return {"status": STATUS_NOT_VERIFIABLE, "evaluations": {}}
    comparison = scale_comparison(ctx)
    evaluations: dict[str, Any] = {}
    for name, meta in sorted(TRANSFORMATIONS.items()):
        entry = dict(meta)
        entry["status"] = (
            STATUS_OBSERVED if name in comparison["transformations"]
            else STATUS_NOT_AVAILABLE
        )
        entry["causal_check"] = (
            "element-wise sobre features calculadas con ventanas trails; "
            "sin shift hacia adelante"
        )
        evaluations[name] = entry
    return {"status": STATUS_OBSERVED, "evaluations": evaluations}


def normalized_proposal_variants(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Normalized variants of the I61 hypotheses; never authorised candidates."""

    if ctx["status"] != STATUS_OBSERVED:
        return {"status": STATUS_NOT_VERIFIABLE, "variants": {}}
    frame = ctx["train_frame"]
    base = sr.subset_proposals(ctx)
    if base["status"] != STATUS_OBSERVED:
        return {"status": base["status"], "variants": {}}
    augmented = frame.assign(**{
        name: _compute(name, frame)
        for name in sorted(TRANSFORMATIONS) if _available(name, frame)
    })
    variants: dict[str, Any] = {}
    for set_name, proposal in sorted(base["proposals"].items()):
        features = sorted(proposal["features"])
        replacements: dict[str, str] = {}
        used: set[str] = set()
        for feature in features:
            if feature not in PRIMARY_TRANSFORMS:
                continue
            for transform in PRIMARY_TRANSFORMS[feature]:
                if transform not in used and _available(transform, frame):
                    replacements[feature] = transform
                    used.add(transform)
                    break
        normalized = sorted(
            replacements.get(feature, feature) for feature in features
        )
        if len(normalized) != len(set(normalized)):
            variants[set_name] = {
                "status": STATUS_INSUFFICIENT,
                "reason": "la sustitución generó columnas duplicadas",
            }
            continue
        block = augmented[normalized].to_numpy(dtype=float)
        usable = int(np.isfinite(block).all(axis=1).sum())
        variants[set_name] = {
            "status": STATUS_OBSERVED,
            "kind": "RESEARCH_HYPOTHESIS_NOT_AUTHORIZED_CANDIDATE",
            "original_features": features,
            "normalized_features": normalized,
            "replacements": dict(sorted(replacements.items())),
            "unreplaced_level_features": [
                feature for feature in features
                if feature in LEVEL_FEATURES and feature not in replacements
            ],
            "joint_coverage": usable / len(block) if usable >= 30 else None,
            "coverage_status": STATUS_OBSERVED if usable >= 30 else STATUS_INSUFFICIENT,
            "n_usable": usable,
            "n_total": len(block),
            "limitations": [
                "No se evalúa capacidad predictiva; requiere experimento independiente.",
                "La normalización conserva relaciones pero pierde nivel absoluto.",
                "No modifica perfiles congelados ni candidatos autorizados.",
            ],
        }
    return {
        "status": STATUS_OBSERVED,
        "isolation_status": ctx["isolation_status"],
        "variants": variants,
    }


def build_scale_normalization_investigation(
    *, root: Any = None, dataset_path: Any = None,
    expected_dataset_hash: str | None = None,
) -> dict[str, Any]:
    """Full deterministic, read-only deliverable bundle."""

    ctx = load_scale_context(
        root=root, dataset_path=dataset_path,
        expected_dataset_hash=expected_dataset_hash,
    )
    if ctx["status"] != STATUS_OBSERVED:
        return {
            "status": STATUS_NOT_VERIFIABLE,
            "isolation_status": ctx["isolation_status"],
            "failed_checks": ctx["failed_checks"],
            "reason": "aislamiento temporal no demostrado; análisis detenido",
        }
    bundle: dict[str, Any] = {
        "status": STATUS_OBSERVED,
        "investigation_version": INVESTIGATION_VERSION,
        "isolation_status": ctx["isolation_status"],
        "dataset_hash": ctx["dataset_hash"],
        "manifest_hash": ctx["manifest_hash"],
        "n_observations": len(ctx["train_frame"]),
        "partition": "train",
        "transformation_inventory": transformation_inventory(ctx),
        "scale_comparison": scale_comparison(ctx),
        "transform_evaluation": transform_evaluation(ctx),
        "normalized_variants": normalized_proposal_variants(ctx),
        "limitations": [
            "Solo segmento de entrenamiento; sin etiquetas ni métricas de validación/test.",
            "Una feature más estable estadísticamente no es necesariamente más predictiva.",
            "PSI y desplazamientos son descriptivos, no pruebas de significancia.",
            "Las transformaciones no sustituyen perfiles ni autorizan candidatos.",
        ],
        "open_questions": [
            "¿La normalización reduce la inestabilidad fuera del segmento de entrenamiento?",
            "¿La pérdida del nivel absoluto afecta a la capacidad predictiva?",
            "¿Las variantes normalizadas conservan señal en un experimento ciego?",
        ],
    }
    bundle["bundle_sha256"] = content_sha256({
        key: value for key, value in bundle.items() if key != "bundle_sha256"
    })
    return bundle


def scale_normalization_summary(*, root: Any = None,
                                dataset_path: Any = None) -> dict[str, Any]:
    """Compact read-only summary for the dashboard."""

    bundle = build_scale_normalization_investigation(
        root=root, dataset_path=dataset_path
    )
    if bundle["status"] != STATUS_OBSERVED:
        return {"status": bundle["status"], "classifications": {},
                "rows": [], "variants": {}}
    comparison = bundle["scale_comparison"]
    return {
        "status": bundle["status"],
        "isolation_status": bundle["isolation_status"],
        "n_observations": bundle["n_observations"],
        "classifications": comparison["classifications"],
        "rows": [
            {"feature": name, "classification": item.get("classification")}
            for name, item in sorted(comparison["levels"].items())
        ],
        "variants": {
            name: {
                "n_features": len(variant.get("normalized_features") or []),
                "joint_coverage": variant.get("joint_coverage"),
            }
            for name, variant in sorted(
                bundle["normalized_variants"]["variants"].items()
            )
        },
        "bundle_sha256": bundle["bundle_sha256"],
    }
