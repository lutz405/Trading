"""Descriptive, read-only investigation of feature stability and redundancy.

This consumer module studies the *train segment only* of an already frozen
feature profile.  It never trains a model, never reads labels or validation /
test metrics to select variables, and never persists an artifact.  Every value
is either recomputed from the persisted train-only feature slice or copied
from an existing FD1 / FS1 / FB1 / FC1 / PV1 artifact, with an explicit
provenance status.

Status vocabulary (kept separate from evidence-chain statuses):

* ``OBSERVED`` -- value directly computed from verified train-only evidence.
* ``INSUFFICIENT_EVIDENCE`` -- evidence exists but a field or sample is too
  small to support the statement.
* ``NOT_VERIFIABLE`` -- temporal isolation or provenance could not be shown.
* ``NOT_AVAILABLE`` -- the artifact or field is absent.

The three subset proposals are research hypotheses, not authorized candidates.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tradingai.research import ml_feature_candidate_validation as fcv
from tradingai.research import ml_feature_diagnostics as fd
from tradingai.research import ml_feature_engineering as fe
from tradingai.research import ml_feature_selection as fsel
from tradingai.research import ml_feature_selection_evidence as fbe
from tradingai.research import ml_partition_evidence_verification as pv
from tradingai.research import ml_training as mlt
from tradingai.research.ml_temporal_contract import content_sha256

STATUS_OBSERVED = "OBSERVED"
STATUS_INSUFFICIENT = "INSUFFICIENT_EVIDENCE"
STATUS_NOT_VERIFIABLE = "NOT_VERIFIABLE"
STATUS_NOT_AVAILABLE = "NOT_AVAILABLE"

INVESTIGATION_VERSION = "1.0.0"
DATASET_NAME = "BTC_USDT_5m.parquet"

# Documented mathematical relations between baseline_r1 features.  These are
# taken from the feature definitions in ml_feature_engineering / features and
# are used only to classify redundancy, never to delete a variable.
MATH_RELATIONS: dict[tuple[str, str], str] = {
    ("bb_mid", "sma_20"): "IDENTITY: bb_mid = sma_20 (BB middle band is the 20-bar SMA)",
    ("log_ret_1", "ret_1"): "NEAR_IDENTITY: log_ret_1 = log(1 + ret_1) on the same bar",
    ("close_open_diff", "ret_1"): "SAME_BAR: close-open and close/prev_close share close and a 1-bar window",
    ("close_open_diff", "log_ret_1"): "SAME_BAR: close-open and log(close/prev_close) share close and a 1-bar window",
    ("ema_20", "sma_20"): "SAME_WINDOW: both are 20-bar averages of close (EWMA vs simple)",
    ("macd", "macd_signal"): "DERIVED: macd_signal = EMA9(macd)",
    ("macd", "macd_hist"): "DERIVED: macd_hist = macd - macd_signal",
    ("macd_signal", "macd_hist"): "DERIVED: macd_hist = macd - macd_signal",
    ("bb_mid", "bb_upper"): "DERIVED: bb_upper = bb_mid + 2 * rolling_std(close, 20)",
    ("bb_mid", "bb_lower"): "DERIVED: bb_lower = bb_mid - 2 * rolling_std(close, 20)",
    ("bb_lower", "bb_upper"): "SAME_SOURCE: symmetric Bollinger envelope around bb_mid",
    ("vol_mean", "vol_rel"): "DERIVED: vol_rel = volume / vol_mean",
    ("vol_mean", "vol_zscore"): "DERIVED: vol_zscore = (volume - vol_mean) / rolling_std(volume, 20)",
    ("vol_rel", "vol_zscore"): "SAME_SOURCE: both normalise volume with vol_mean",
    ("vol_zscore", "vol_anomaly"): "DERIVED: vol_anomaly = indicator(|vol_zscore| > 3)",
}

# Level-like indicators whose distribution is mechanically tied to the level of
# their source series; used only to flag a *hypothesis* about drift origin.
LEVEL_FEATURES = frozenset({
    "close", "sma_20", "ema_20", "bb_upper", "bb_mid", "bb_lower",
    "macd", "macd_signal", "macd_hist", "atr_14", "adx_14", "vwap",
    "vol_mean",
})
PRICE_SOURCE = frozenset({
    "close", "sma_20", "ema_20", "bb_upper", "bb_mid", "bb_lower",
    "macd", "macd_signal", "macd_hist", "atr_14", "adx_14", "vwap",
    "high_low_range", "close_open_diff", "ret_1", "log_ret_1",
})
VOLUME_SOURCE = frozenset({
    "vol_mean", "vol_rel", "vol_zscore", "vol_anomaly", "vol_pct_change",
})

# The baseline_r1 manifest wraps build_features generically, so the informative
# family is derived from the documented formulas in features/indicators.py.
FAMILY_BY_FEATURE: dict[str, str] = {
    "close": "price_level",
    "vwap": "price_level",
    "sma_20": "price_level",
    "ema_20": "price_level",
    "bb_mid": "price_level",
    "bb_upper": "price_level",
    "bb_lower": "price_level",
    "ret_1": "return",
    "log_ret_1": "return",
    "rsi_14": "momentum_oscillator",
    "macd": "momentum_trend",
    "macd_signal": "momentum_trend",
    "macd_hist": "momentum_trend",
    "atr_14": "volatility",
    "adx_14": "trend_strength",
    "vol_mean": "volume_level",
    "vol_rel": "volume_relative",
    "vol_zscore": "volume_relative",
    "vol_anomaly": "volume_relative",
    "vol_pct_change": "volume_change",
    "high_low_range": "candle_range",
    "close_open_diff": "candle_body",
}

# Research hypotheses only.  Never promoted to FC1 candidates by this module.
PROPOSAL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "minimal": {
        "features": ["close", "ret_1", "rsi_14", "atr_14", "adx_14", "vol_rel"],
        "rationale": (
            "One representative per core family (price, return, momentum, "
            "volatility, trend, volume); no pair from the FS1 high-correlation "
            "groups is retained."
        ),
    },
    "balanced": {
        "features": [
            "close", "ret_1", "rsi_14", "macd_hist", "atr_14", "adx_14",
            "vol_rel", "vol_pct_change", "vol_zscore", "high_low_range",
        ],
        "rationale": (
            "Family balance plus the three FS1 features that carry no warning; "
            "keeps a momentum derivative, two independent volume views and a "
            "candle-structure measure without retaining a flagged pair."
        ),
    },
    "diversified": {
        "features": [
            "log_ret_1", "rsi_14", "macd_hist", "atr_14", "bb_upper",
            "adx_14", "vwap", "vol_rel", "vol_pct_change", "vol_anomaly",
            "vol_zscore", "high_low_range",
        ],
        "rationale": (
            "Maximises family coverage and keeps several volume views; one "
            "moderately correlated Bollinger/VWAP pair is retained deliberately "
            "to test whether the envelope carries complementary information."
        ),
    },
}


def _research_root(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root).expanduser().resolve()
    return fd.feature_diagnostics_root().resolve().parent


def _dataset_path(dataset_path: str | Path | None = None) -> Path:
    if dataset_path is not None:
        return Path(dataset_path).expanduser().resolve()
    return (Path(os.environ.get("TRADINGAI_DATA_DIR", "data/raw"))
            .expanduser().resolve() / DATASET_NAME)


def _only_record(store: Any) -> dict[str, Any] | None:
    ids = store.list_records()
    if len(ids) != 1:
        return None
    return store.load(ids[0])["content"]


def _status(flag: bool, reason: str) -> dict[str, Any]:
    return {"status": STATUS_OBSERVED if flag else STATUS_NOT_VERIFIABLE,
            "reason": reason if not flag else "verificado"}


def _pair_key(left: str, right: str) -> tuple[str, str]:
    ordered = sorted((left, right))
    return ordered[0], ordered[1]


def load_investigation_context(
    *,
    root: str | Path | None = None,
    dataset_path: str | Path | None = None,
    expected_dataset_hash: str | None = None,
) -> dict[str, Any]:
    """Load the persisted chain read-only and rebuild the train-only feature slice."""

    base = _research_root(root)
    artifacts = {
        "FD1": _only_record(fd.FeatureDiagnosticsStore(base / "feature_diagnostics")),
        "FS1": _only_record(fsel.FeatureSelectionStore(base / "feature_selection")),
        "FB1": _only_record(
            fbe.FeatureSelectionEvidenceStore(base / "feature_selection_evidence")
        ),
        "FC1": _only_record(
            fcv.FeatureCandidateValidationStore(base / "feature_candidate_validation")
        ),
        "PV1": _only_record(
            pv.PartitionVerificationStore(base / "partition_verification")
        ),
    }
    missing = [name for name, record in artifacts.items() if record is None]
    checks: dict[str, dict[str, Any]] = {
        name: {"status": STATUS_NOT_AVAILABLE, "reason": "artefacto ausente"}
        for name in missing
    }

    fd1 = artifacts["FD1"] or {}
    fs1 = artifacts["FS1"] or {}
    fb1 = artifacts["FB1"] or {}
    fc1 = artifacts["FC1"] or {}
    pv1 = artifacts["PV1"] or {}

    # Dataset content hash is recomputed from the protected Parquet (read only).
    path = _dataset_path(dataset_path)
    frame: pd.DataFrame | None = None
    dataset_hash = ""
    if path.exists():
        frame = pd.read_parquet(path)
        dataset_hash = mlt.dataset_sha256(frame)
    else:
        checks["dataset"] = {
            "status": STATUS_NOT_AVAILABLE, "reason": "Parquet no disponible",
        }

    if frame is not None:
        checks["dataset_hash"] = _status(
            not expected_dataset_hash or dataset_hash == expected_dataset_hash,
            "dataset content hash distinto del esperado",
        )
    artifact_hashes = {
        name: record.get("dataset_hash")
        for name, record in artifacts.items() if record is not None
    }
    known_hashes = {value for value in artifact_hashes.values() if value}
    checks["artifact_dataset_hashes"] = _status(
        bool(known_hashes) and known_hashes == {dataset_hash},
        "los artefactos no comparten el dataset hash real",
    )

    profile = str(fd1.get("profile_id") or "baseline_r1")
    manifest = fe.build_manifest(fe.get_profile(profile))
    checks["manifest"] = _status(
        fd1.get("feature_manifest_hash") == manifest.manifest_hash
        and fs1.get("feature_manifest_hash") == manifest.manifest_hash,
        "el manifiesto persistido no coincide con el perfil congelado",
    )

    # Temporal isolation: FS1 train-only proof + FB1 boundary + PV1 partition.
    if fs1:
        checks["train_partition"] = _status(
            (fs1.get("selection_period") or {}).get("partition") == "train"
            and (fs1.get("temporal_verification") or {}).get("status") == "VERIFIED"
            and fs1.get("authorized_partition") == "train",
            "FS1 no demuestra selección exclusivamente en train",
        )
    if fb1 and fs1:
        checks["temporal_boundary"] = _status(
            fb1.get("status") == "VERIFIED"
            and (fb1.get("temporal_boundaries") or {}).get("end")
            == (fs1.get("selection_period") or {}).get("end"),
            "FB1 no vincula el same train boundary de FS1",
        )
    if pv1 and fs1:
        boundaries = (pv1.get("reconstructed") or {}).get("boundaries") or {}
        checks["partition_link"] = _status(
            pv1.get("status") == "VERIFIED"
            and (fs1.get("temporal_verification") or {}).get("train_end_position")
            == boundaries.get("train_end_position"),
            "PV1 no confirma el train_end_position de FS1",
        )
    if fd1 and fb1:
        checks["diagnostics_scope"] = _status(
            (fd1.get("selection_period") or {}).get("partition") == "train"
            and (fd1.get("temporal_range") or {}).get("end")
            <= (fb1.get("temporal_boundaries") or {}).get("end", ""),
            "FD1 no está confinado al train verificado",
        )

    train_frame: pd.DataFrame | None = None
    positions: list[int] = []
    if frame is not None and pv1 is not None:
        positions = [
            int(p) for p in ((pv1.get("reconstructed") or {}).get("train_positions") or [])
        ]
        if positions:
            built = fe.build_profile_frame(frame, profile, decision_instant="CLOSE")
            # All baseline features use trailing windows / positive lags only, so
            # slicing train positions cannot import validation or test information.
            train_frame = built.frame.iloc[positions]
            checks["train_slice"] = _status(
                len(positions) == fd1.get("n_observations")
                == fc1.get("checks", {}).get("coverage", {}).get("n_total"),
                "el recuento de observaciones de train no coincide entre PV1, FD1 y FC1",
            )

    required = ("dataset_hash", "artifact_dataset_hashes", "manifest",
                "train_partition", "temporal_boundary", "partition_link",
                "diagnostics_scope", "train_slice")
    failed = [
        name for name in required
        if checks.get(name, {}).get("status") != STATUS_OBSERVED
    ]
    isolation = STATUS_OBSERVED if not failed else STATUS_NOT_VERIFIABLE
    return {
        "status": isolation,
        "isolation_status": isolation,
        "root": str(base),
        "dataset_path": str(path),
        "dataset_hash": dataset_hash,
        "profile_id": profile,
        "manifest_hash": manifest.manifest_hash,
        "artifacts": artifacts,
        "missing_artifacts": missing,
        "checks": checks,
        "failed_checks": failed,
        "positions": positions,
        "train_frame": train_frame,
        "features": sorted(fc1.get("features") or fd1.get("per_feature") or {}),
    }


def _segments(fd1: Mapping[str, Any]) -> list[dict[str, Any]]:
    return list((fd1.get("stability") or {}).get("segments") or [])


def _segment_slices(ctx: Mapping[str, Any]) -> list[tuple[int, int]]:
    return [(int(s["start"]), int(s["end"])) for s in _segments(ctx["artifacts"].get("FD1") or {})]


def _status_for_isolation(ctx: Mapping[str, Any]) -> str:
    return ctx["isolation_status"]


def feature_stability_report(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Per-feature stability report, using only train-segment evidence."""

    fd1 = ctx["artifacts"].get("FD1") or {}
    fc1 = ctx["artifacts"].get("FC1") or {}
    isolation = _status_for_isolation(ctx)
    features = ctx["features"]
    if not features or not fd1:
        return {"status": STATUS_NOT_AVAILABLE, "features": {}, "reason": "FD1 o features ausentes"}
    if isolation != STATUS_OBSERVED:
        return {
            "status": STATUS_NOT_VERIFIABLE, "features": {},
            "reason": "no se puede demostrar el aislamiento temporal",
            "failed_checks": ctx["failed_checks"],
        }

    per_feature = fd1.get("per_feature") or {}
    missing = fd1.get("missing") or {}
    quality = fd1.get("quality") or {}
    drift_changes = (fd1.get("drift") or {}).get("changes") or {}
    variation = (fd1.get("stability") or {}).get("variation") or {}
    fc_warnings = set(((fc1.get("checks") or {}).get("stability") or {}).get("features_with_warnings") or [])
    segments = _segments(fd1)
    manifest = fe.build_manifest(fe.get_profile(ctx["profile_id"]))
    definitions = {d.name: d for d in manifest.definitions}
    frame = ctx["train_frame"]
    slices = _segment_slices(ctx)

    result: dict[str, Any] = {}
    for name in features:
        stats = dict(per_feature.get(name) or {})
        coverage = stats.get("coverage")
        if coverage is None or stats.get("n_valid", 0) < 30:
            result[name] = {"status": STATUS_INSUFFICIENT, "coverage": coverage}
            continue
        changes = drift_changes.get(name) or []
        psi_values = [
            float(change.get("psi", {}).get("psi", 0.0)) for change in changes
        ]
        drift_reasons = sorted({
            str(reason) for change in changes for reason in change.get("reasons") or []
        })
        mean_deltas = [
            float(item.get("mean_delta", 0.0)) for item in variation.get(name) or []
        ]
        source = "volume" if name in VOLUME_SOURCE else "price" if name in PRICE_SOURCE else "other"
        # Mechanical coupling hypothesis: level-like indicators tracked by their source.
        coupling = STATUS_NOT_AVAILABLE
        if frame is not None and name in LEVEL_FEATURES and source != "other":
            anchor = "volume" if source == "volume" else "close"
            pairs = [
                (float(np.nanmean(np.asarray(frame[name])[a:b])),
                 float(np.nanmean(np.asarray(frame[anchor])[a:b])))
                for a, b in slices if b > a
            ]
            if len(pairs) >= 3:
                xs = np.array([p[0] for p in pairs], dtype=float)
                ys = np.array([p[1] for p in pairs], dtype=float)
                if np.nanstd(xs) > 0 and np.nanstd(ys) > 0:
                    coupling_value = float(np.corrcoef(xs, ys)[0, 1])
                    coupling = STATUS_OBSERVED if abs(coupling_value) >= 0.8 else STATUS_NOT_VERIFIABLE
                else:
                    coupling = STATUS_NOT_VERIFIABLE
        first_cov = None
        if segments:
            first_stats = (segments[0].get("features") or {}).get(name) or {}
            first_cov = first_stats.get("coverage")
        warmup = (
            "WARMUP_SENSITIVE" if first_cov is not None and coverage is not None
            and first_cov < coverage - 1e-9 else "NO_WARMUP_EFFECT_OBSERVED"
        )
        definition = definitions.get(name)
        result[name] = {
            "status": STATUS_OBSERVED,
            "coverage": coverage,
            "n_valid": stats.get("n_valid"),
            "n_missing": missing.get(name),
            "mean": stats.get("mean"),
            "median": stats.get("median"),
            "std": stats.get("std"),
            "quantiles": {
                key: stats.get(key) for key in ("p5", "p25", "p75", "p95")
            },
            "lookback": definition.lookback if definition else None,
            "category": definition.category if definition else None,
            "drift": {
                "max_psi": max(psi_values) if psi_values else None,
                "max_abs_mean_delta": max((abs(v) for v in mean_deltas), default=None),
                "reasons": drift_reasons,
                "fd1_status": (quality.get(name) or {}).get("status"),
            },
            "fc1_stability_warning": name in fc_warnings,
            "drift_origin_hypothesis": (
                "MECHANICAL_SCALE_COUPLED" if coupling == STATUS_OBSERVED
                else "UNEXPLAINED_DESCRIPTIVE_DRIFT" if drift_reasons
                else "NO_MATERIAL_DRIFT_OBSERVED"
            ),
            "drift_origin_status": coupling if drift_reasons else STATUS_OBSERVED,
            "warmup_sensitivity": warmup,
        }
    return {
        "status": STATUS_OBSERVED,
        "isolation_status": isolation,
        "n_features": len(features),
        "fd1_quality_warning_count": sum(
            1 for name in features if (quality.get(name) or {}).get("status") == "WARNING"
        ),
        "fc1_warning_count": len(fc_warnings.intersection(features)),
        "features": result,
        "note": (
            "PSI y desplazamientos son descriptivos; no invalidan una feature por sí solos. "
            "El origen mecánico del drift es una hipótesis, no una prueba."
        ),
    }


def _per_segment_pearson(ctx: Mapping[str, Any], left: str, right: str) -> dict[str, Any]:
    frame = ctx["train_frame"]
    if frame is None:
        return {"status": STATUS_NOT_AVAILABLE, "values": {}}
    values: dict[str, float | None] = {}
    for idx, (start, end) in enumerate(_segment_slices(ctx), start=1):
        block = frame.iloc[start:end][[left, right]].to_numpy(dtype=float)
        valid = block[np.isfinite(block).all(axis=1)]
        if len(valid) < 30 or np.nanstd(valid[:, 0]) == 0 or np.nanstd(valid[:, 1]) == 0:
            values[f"segment_{idx:02d}"] = None
        else:
            values[f"segment_{idx:02d}"] = float(np.corrcoef(valid[:, 0], valid[:, 1])[0, 1])
    usable = [abs(value) for value in values.values() if value is not None]
    if not usable or len(usable) < len(values):
        status = STATUS_INSUFFICIENT
    elif sum(1 for value in usable if value < 0.80) >= 2:
        status = STATUS_OBSERVED
    else:
        status = STATUS_OBSERVED
    return {"status": status, "values": values}


def redundancy_matrix(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Classify the 48 flagged ordered pairs from FD1, train segment only."""

    fd1 = ctx["artifacts"].get("FD1") or {}
    isolation = _status_for_isolation(ctx)
    flagged = (fd1.get("redundancy") or {}).get("flagged_pairs") or []
    if not flagged:
        return {"status": STATUS_NOT_AVAILABLE, "pairs": []}
    if isolation != STATUS_OBSERVED:
        return {
            "status": STATUS_NOT_VERIFIABLE, "pairs": [],
            "reason": "no se puede demostrar el aislamiento temporal",
        }
    fs1 = ctx["artifacts"].get("FS1") or {}
    groups = (fs1.get("redundancy_groups") or {}).get("groups") or []
    group_of = {
        feature: group.get("group_id")
        for group in groups for feature in group.get("features") or []
    }
    coverage = fd1.get("coverage") or {}

    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for pair in flagged:
        key = _pair_key(str(pair.get("left")), str(pair.get("right")))
        unique.setdefault(key, pair)

    pairs: list[dict[str, Any]] = []
    for key in sorted(unique):
        left, right = key
        pair = unique[key]
        relation = MATH_RELATIONS.get(key)
        if (relation is None and FAMILY_BY_FEATURE.get(left)
                == FAMILY_BY_FEATURE.get(right)):
            relation = (
                f"EXPECTED_FAMILY_RELATION: ambas en la familia "
                f"'{FAMILY_BY_FEATURE.get(left)}' y derivadas de la misma fuente"
            )
        if relation is None:
            relation = "STATISTICAL_ONLY: sin relación matemática documentada"
        segment_corr = _per_segment_pearson(ctx, left, right)
        values = [value for value in segment_corr["values"].values() if value is not None]
        segment_dependent = len(values) >= 2 and sum(1 for v in values if abs(v) < 0.80) >= 2
        covered = [
            abs(float(coverage.get(left, 0.0)) - float(coverage.get(right, 0.0)))
        ]
        classification = (
            "MATHEMATICAL" if MATH_RELATIONS.get(key)
            and pair.get("pearson", 0) >= 0.999
            else "MATHEMATICAL_DERIVATION" if MATH_RELATIONS.get(key)
            else "EXPECTED_SOURCE_RELATION" if "EXPECTED_FAMILY_RELATION" in relation
            else "TEMPORAL_ACCIDENTAL" if segment_dependent
            else "STATISTICAL_REDUNDANCY"
        )
        pairs.append({
            "left": left,
            "right": right,
            "pearson": pair.get("pearson"),
            "spearman": pair.get("spearman"),
            "n_valid": pair.get("n_valid"),
            "relation": relation,
            "classification": classification,
            "fd1_group": group_of.get(left) or group_of.get(right),
            "coverage_delta": covered[0],
            "per_segment_pearson": segment_corr,
            "segment_dependent": segment_dependent,
            "possible_complementary_information": bool(
                segment_dependent or covered[0] > 0.01
            ),
            "status": segment_corr["status"],
        })
    return {
        "status": STATUS_OBSERVED,
        "isolation_status": isolation,
        "n_flagged_ordered_pairs": len(flagged),
        "n_unique_pairs": len(pairs),
        "classifications": {
            name: sum(1 for pair in pairs if pair["classification"] == name)
            for name in sorted({pair["classification"] for pair in pairs})
        },
        "pairs": pairs,
        "note": (
            "Redundancia matemática no implica eliminación; pares con información "
            "complementaria posible requieren experimentación independiente."
        ),
    }


def indicator_groupings(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Justified groups combining FS1 statistical groups and documented families."""

    fs1 = ctx["artifacts"].get("FS1") or {}
    fd1 = ctx["artifacts"].get("FD1") or {}
    if not fs1:
        return {"status": STATUS_NOT_AVAILABLE, "groups": []}
    if _status_for_isolation(ctx) != STATUS_OBSERVED:
        return {"status": STATUS_NOT_VERIFIABLE, "groups": []}
    families: dict[str, list[str]] = {}
    for name, family in FAMILY_BY_FEATURE.items():
        families.setdefault(family, []).append(name)
    groups = []
    for source in (fs1.get("redundancy_groups") or {}).get("groups") or []:
        members = sorted(source.get("features") or [])
        relation_notes = [
            MATH_RELATIONS[_pair_key(a, b)]
            for i, a in enumerate(members) for b in members[i + 1:]
            if _pair_key(a, b) in MATH_RELATIONS
        ]
        groups.append({
            "group_id": source.get("group_id"),
            "features": members,
            "n_pairs": len(source.get("pairs") or []),
            "basis": "union_find_on_pairwise_correlations@0.98 (FS1)",
            "documented_relations": sorted(set(relation_notes)),
            "warning_members": [
                name for name in members
                if (fd1.get("quality", {}).get(name) or {}).get("status") == "WARNING"
            ],
            "status": STATUS_OBSERVED,
        })
    for family, names in sorted(families.items()):
        if len(names) > 1 and not any(
            set(names).issubset(set(group["features"])) for group in groups
        ):
            groups.append({
                "group_id": f"FAMILY-{family}",
                "features": sorted(names),
                "n_pairs": None,
                "basis": "documented family in frozen feature manifest",
                "documented_relations": [],
                "warning_members": [
                    name for name in sorted(names)
                    if (fd1.get("quality", {}).get(name) or {}).get("status") == "WARNING"
                ],
                "status": STATUS_OBSERVED,
            })
    return {
        "status": STATUS_OBSERVED,
        "isolation_status": _status_for_isolation(ctx),
        "groups": groups,
        "note": "Los grupos organizan propuestas; no eliminan features automáticamente.",
    }


def _joint_coverage(ctx: Mapping[str, Any], features: list[str]) -> dict[str, Any]:
    frame = ctx["train_frame"]
    if frame is None:
        return {"status": STATUS_NOT_AVAILABLE, "joint_coverage": None}
    if not features or any(name not in frame.columns for name in features):
        return {"status": STATUS_INSUFFICIENT, "joint_coverage": None}
    block = frame[features].to_numpy(dtype=float)
    usable_rows = int(np.isfinite(block).all(axis=1).sum())
    if usable_rows < 30:
        return {"status": STATUS_INSUFFICIENT, "joint_coverage": None}
    return {
        "status": STATUS_OBSERVED,
        "joint_coverage": usable_rows / len(block),
        "n_usable": usable_rows,
        "n_total": len(block),
    }


def subset_proposals(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Three documented research hypotheses; not authorized candidates."""

    if _status_for_isolation(ctx) != STATUS_OBSERVED:
        return {"status": STATUS_NOT_VERIFIABLE, "proposals": {}}
    fd1 = ctx["artifacts"].get("FD1") or {}
    fc1 = ctx["artifacts"].get("FC1") or {}
    quality = fd1.get("quality") or {}
    fc_warnings = set(((fc1.get("checks") or {}).get("stability") or {}).get("features_with_warnings") or [])
    current = sorted(ctx["features"])
    all_flagged = {
        _pair_key(str(p.get("left")), str(p.get("right")))
        for p in (fd1.get("redundancy") or {}).get("flagged_pairs") or []
    }
    manifest = fe.build_manifest(fe.get_profile(ctx["profile_id"]))
    definitions = {d.name: d for d in manifest.definitions}

    proposals: dict[str, Any] = {}
    for name, spec in PROPOSAL_DEFINITIONS.items():
        features = sorted(spec["features"])
        unknown = [f for f in features if f not in current]
        if unknown:
            proposals[name] = {
                "status": STATUS_INSUFFICIENT, "reason": f"features no disponibles: {unknown}",
            }
            continue
        internal = [
            {"left": a, "right": b}
            for i, a in enumerate(features) for b in features[i + 1:]
            if _pair_key(a, b) in all_flagged
        ]
        excluded = [f for f in current if f not in features]
        dependencies = []
        for feature in features:
            deps = sorted(
                other for other in features
                if _pair_key(feature, other) in MATH_RELATIONS
            )
            definition = definitions.get(feature)
            dependencies.append({
                "feature": feature,
                "lookback": definition.lookback if definition else None,
                "formula": definition.formula if definition else None,
                "related_included_features": deps,
            })
        proposals[name] = {
            "status": STATUS_OBSERVED,
            "kind": "RESEARCH_HYPOTHESIS_NOT_AUTHORIZED_CANDIDATE",
            "features": features,
            "excluded": excluded,
            "rationale": spec["rationale"],
            "justification": [
                {
                    "feature": feature,
                    "reason": (
                        "sin advertencia FD1/FC1" if feature not in quality.get(feature, {})
                        and feature not in fc_warnings
                        else "representante de familia con advertencia heredada documentada"
                    ),
                    "inherited_fd1_warning": (quality.get(feature) or {}).get("status") == "WARNING",
                    "inherited_fc1_warning": feature in fc_warnings,
                }
                for feature in features
            ],
            "coverage": _joint_coverage(ctx, features),
            "per_feature_coverage": {
                f: (fd1.get("coverage") or {}).get(f) for f in features
            },
            "warning_counts": {
                "fd1": sum(1 for f in features if (quality.get(f) or {}).get("status") == "WARNING"),
                "fc1": len(fc_warnings.intersection(features)),
            },
            "internal_flagged_pairs": internal,
            "mathematical_dependencies": dependencies,
            "information_loss_risks": [
                {
                    "excluded": feature,
                    "possible_replacement": sorted(
                        other for other in features
                        if _pair_key(feature, other) in MATH_RELATIONS
                    ),
                    "note": (
                        "relación matemática documentada" if any(
                            _pair_key(feature, other) in MATH_RELATIONS for other in features
                        ) else "sin relación matemática documentada; pérdida de información no cuantificada"
                    ),
                }
                for feature in excluded
            ],
            "limitations": [
                "No se evalúa capacidad predictiva; requiere experimento independiente.",
                "La cobertura conjunta se calcula solo sobre el segmento de entrenamiento.",
                "Las advertencias se heredan de FD1/FC1 y no implican inutilidad.",
            ],
        }
    return {
        "status": STATUS_OBSERVED,
        "isolation_status": _status_for_isolation(ctx),
        "current_features": current,
        "current_warning_counts": {
            "fd1": sum(1 for f in current if (quality.get(f) or {}).get("status") == "WARNING"),
            "fc1": len(fc_warnings.intersection(current)),
        },
        "proposals": proposals,
    }


def coverage_warning_comparison(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Compare current candidate and proposals on train coverage and warnings."""

    proposals = subset_proposals(ctx)
    if proposals["status"] != STATUS_OBSERVED:
        return {"status": proposals["status"], "rows": []}
    fc1 = ctx["artifacts"].get("FC1") or {}
    current_cov = ((fc1.get("checks") or {}).get("coverage") or {}).get("joint_coverage")
    rows = [{
        "set": "current_FC1",
        "n_features": len(proposals["current_features"]),
        "joint_coverage": current_cov,
        "coverage_status": STATUS_OBSERVED if current_cov is not None else STATUS_NOT_AVAILABLE,
        "warning_counts": proposals["current_warning_counts"],
    }]
    for name, proposal in sorted(proposals["proposals"].items()):
        coverage = proposal.get("coverage") or {}
        rows.append({
            "set": name,
            "n_features": len(proposal.get("features") or []),
            "joint_coverage": coverage.get("joint_coverage"),
            "coverage_status": coverage.get("status", STATUS_NOT_AVAILABLE),
            "warning_counts": proposal.get("warning_counts", {}),
        })
    return {
        "status": STATUS_OBSERVED,
        "partition": "train",
        "rows": rows,
        "note": "La cobertura conjunta corriente proviene de FC1; las propuestas se recalculan sobre train.",
    }


def limitations_and_questions(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Explicit limits and questions that require a future independent experiment."""

    fd1 = ctx["artifacts"].get("FD1") or {}
    return {
        "status": STATUS_OBSERVED,
        "limitations": [
            *list(fd1.get("limitations") or []),
            "Solo se analiza el segmento de entrenamiento; no se consultan etiquetas ni métricas de validación/test.",
            "Los PSI y desplazamientos son descriptivos, no pruebas de significancia.",
            "El origen mecánico del drift es una hipótesis derivada de fórmulas y acoplamiento de escala.",
            "La cobertura conjunta no se puede inferir de coberturas marginales sin el frame de train.",
            "Las propuestas no han sido sometidas a experimento independiente y no son candidatos autorizados.",
        ],
        "questions": [
            "¿La eliminación de RG-01 preserva señal en un experimento ciego e independiente?",
            "¿ret_1 y log_ret_1 aportan información distinta pese a su near-identidad matemática?",
            "¿El drift de los indicadores de nivel desaparece al normalizar por la escala de su fuente?",
            "¿Las features sin advertencia (vol_pct_change, vol_rel, vol_zscore) son estables fuera de train?",
            "¿La sensibilidad al calentamiento afecta a los primeros segmentos de forma material?",
        ],
        "isolation_status": _status_for_isolation(ctx),
    }


def build_stability_investigation(
    *,
    root: str | Path | None = None,
    dataset_path: str | Path | None = None,
    expected_dataset_hash: str | None = None,
) -> dict[str, Any]:
    """Full reproducible, read-only deliverable bundle."""

    ctx = load_investigation_context(
        root=root, dataset_path=dataset_path,
        expected_dataset_hash=expected_dataset_hash,
    )
    # Persisted chain identity is included so results can be tied to exact artifacts.
    identity = {
        name: (record or {}).get("result_sha256")
        for name, record in ctx["artifacts"].items()
    }
    bundle = {
        "status": ctx["status"],
        "investigation_version": INVESTIGATION_VERSION,
        "isolation_status": ctx["isolation_status"],
        "failed_checks": ctx["failed_checks"],
        "missing_artifacts": ctx["missing_artifacts"],
        "dataset_hash": ctx["dataset_hash"],
        "profile_id": ctx["profile_id"],
        "manifest_hash": ctx["manifest_hash"],
        "artifact_identity": identity,
        "checks": ctx["checks"],
        "stability_report": feature_stability_report(ctx),
        "redundancy_matrix": redundancy_matrix(ctx),
        "indicator_groupings": indicator_groupings(ctx),
        "subset_proposals": subset_proposals(ctx),
        "coverage_warning_comparison": coverage_warning_comparison(ctx),
        "limitations_and_questions": limitations_and_questions(ctx),
        "note": (
            "Módulo descriptivo de solo lectura: no entrena, no predice, no persiste "
            "artefactos y no modifica la cadena de evidencia."
        ),
    }
    bundle["bundle_sha256"] = content_sha256({
        key: value for key, value in bundle.items() if key != "bundle_sha256"
    })
    return bundle


def investigation_summary(*, root: str | Path | None = None,
                          dataset_path: str | Path | None = None) -> dict[str, Any]:
    """Compact read-only summary suitable for a dashboard caption/table."""

    bundle = build_stability_investigation(root=root, dataset_path=dataset_path)
    rows = bundle["coverage_warning_comparison"]["rows"]
    return {
        "status": bundle["status"],
        "isolation_status": bundle["isolation_status"],
        "dataset_hash": bundle["dataset_hash"],
        "n_features": len(bundle["subset_proposals"].get("current_features") or []),
        "n_unique_redundant_pairs": bundle["redundancy_matrix"].get("n_unique_pairs"),
        "classifications": bundle["redundancy_matrix"].get("classifications", {}),
        "proposal_names": sorted(bundle["subset_proposals"].get("proposals") or {}),
        "coverage_rows": rows,
        "limitations": bundle["limitations_and_questions"].get("limitations", []),
        "bundle_sha256": bundle["bundle_sha256"],
    }
