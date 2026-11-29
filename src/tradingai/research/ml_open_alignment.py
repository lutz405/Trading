"""Explicit OPEN decision-time alignment for validated feature candidates.

CLOSE features include the current bar, whose close is known at the bar close.
For an OPEN decision on bar i, only information available at or before the
opening of bar i may be used.  This module shifts the *features only*, keeps
the original decision timestamps and labels untouched, and derives per-feature
availability from the manifest and the observed bar cadence.  It never trains
or predicts.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from tradingai.research.ml_feature_engineering import content_sha256
from tradingai.research.ml_temporal_contract import (
    NOT_VERIFIABLE,
    VERIFIED,
    infer_bar_duration,
)

ALIGNMENT_VERSION = "1.0.0"
SHIFT_BARS = 1


class OpenAlignmentError(Exception):
    """Base error for OPEN alignment."""


def alignment_identity() -> dict[str, Any]:
    identity: dict[str, Any] = {
        "alignment_version": ALIGNMENT_VERSION,
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "decision_instant": "OPEN",
        "shift_bars": SHIFT_BARS,
        "shifts_features_only": True,
        "shifts_labels": False,
        "requires_manifest_provenance": True,
    }
    identity["identity_hash"] = hashlib.sha256(
        content_sha256(identity).encode()
    ).hexdigest()
    return identity


def derive_alignment_policy(
    manifest: Any,
    timestamps: Sequence[Any],
) -> dict[str, Any]:
    """Derive the alignment from manifest lookbacks and observed cadence."""

    duration = infer_bar_duration([str(value) for value in timestamps])
    if duration is None or duration <= pd.Timedelta(0):
        return {
            "status": NOT_VERIFIABLE,
            "reason": "cadencia de barras no inferible",
            "features": {},
        }
    features: dict[str, Any] = {}
    for definition in manifest.definitions:
        lookback = int(definition.lookback)
        if definition.availability != "CLOSE" or lookback < 1:
            features[definition.name] = {
                "status": NOT_VERIFIABLE,
                "reason": "disponibilidad de la feature no demostrable",
                "lookback": lookback,
            }
            continue
        # Documented indicators include the current bar.  Their close becomes
        # knowable at the next bar boundary, i.e. exactly one bar after the
        # observation timestamp used to compute them.
        features[definition.name] = {
            "status": VERIFIED,
            "lookback": lookback,
            "shift_bars": SHIFT_BARS,
            "available_at_rule": "observation_timestamp + 1 barra",
            "note": "La fila i usa la barra i-1; la decisión OPEN ocurre en i.",
        }
    policy: dict[str, Any] = {
        "status": VERIFIED if features and all(
            item["status"] == VERIFIED for item in features.values()
        ) else NOT_VERIFIABLE,
        "decision_instant": "OPEN",
        "shift_bars": SHIFT_BARS,
        "bar_duration_seconds": float(duration.total_seconds()),
        "features": features,
        "identity": alignment_identity(),
    }
    policy["alignment_hash"] = content_sha256({
        "features": features, "shift_bars": SHIFT_BARS,
        "bar_duration_seconds": policy["bar_duration_seconds"],
        "manifest_hash": getattr(manifest, "manifest_hash", None),
    })
    return policy


def align_supervised_open(
    X: pd.DataFrame,
    y: pd.Series,
    timestamps: Sequence[Any],
    manifest: Any,
    *,
    regime_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Shift features one bar without moving labels or decision timestamps."""

    if len(X) != len(y) or len(X) != len(timestamps):
        raise OpenAlignmentError("X, y y timestamps desalineados")
    policy = derive_alignment_policy(manifest, timestamps)
    if policy["status"] != VERIFIED:
        return {
            "status": NOT_VERIFIABLE,
            "reason": policy.get("reason", "política de alineación no verificable"),
            "policy": policy,
            "X": X.iloc[0:0].copy(), "y": y.iloc[0:0].copy(),
            "n_shifted": 0, "n_dropped": len(X),
            "availability": {},
        }
    manifest_names = set(manifest.names)
    names = [column for column in X.columns if column in manifest_names]
    already_aligned = "feature_available_at" in X.columns
    shift = 0 if already_aligned else SHIFT_BARS
    shifted = X[names].shift(shift) if shift else X[names].copy()
    # Preserve non-feature columns (e.g. auxiliaries) without shifting.
    for column in X.columns:
        if column not in names:
            shifted[column] = X[column].to_numpy()
    shifted["decision_timestamp"] = [str(value) for value in timestamps]
    if already_aligned:
        shifted["feature_available_at"] = X["feature_available_at"].to_numpy()
    else:
        shifted["feature_available_at"] = [
            str(timestamps[index - shift]) if index >= shift else None
            for index in range(len(X))
        ]
    usable = shifted[names].notna().all(axis=1)
    X_open = shifted.loc[usable].copy()
    y_open = y.loc[usable].copy()

    availability: dict[str, Any] = {}
    row_index = len(timestamps) - 1
    for name in names:
        item = policy["features"][name]
        decision = pd.Timestamp(str(timestamps[row_index])) if timestamps else None
        available = (
            pd.Timestamp(str(timestamps[row_index - shift]))
            if row_index >= shift else None
        )
        if available is not None and decision is not None and available > decision:
            item = dict(item, status=NOT_VERIFIABLE, reason="disponible después de la decisión")
        availability[name] = {
            "status": item["status"],
            "lookback": item["lookback"],
            "last_observation_index": max(
                0, row_index - int(item["lookback"]) + 1 - shift
            ),
            "available_at": available.isoformat() if available is not None else None,
            "decision_timestamp": decision.isoformat() if decision is not None else None,
            "reason": item.get("reason"),
        }
        if available is None or decision is None:
            availability[name]["status"] = NOT_VERIFIABLE
            availability[name]["reason"] = "sin timestamp de disponibilidad demostrable"

    regime_features = [
        definition.name for definition in manifest.definitions
        if definition.name == "regime" or definition.category == "regime"
    ]
    if regime_features and regime_evidence is None:
        for name in regime_features:
            if name in availability:
                availability[name] = {
                    **availability[name], "status": NOT_VERIFIABLE,
                    "reason": "régimen sin fuente ni disponibilidad verificable",
                }

    statuses = {item["status"] for item in availability.values()}
    final = (
        NOT_VERIFIABLE if NOT_VERIFIABLE in statuses else VERIFIED
    )
    return {
        "status": final,
        "policy": policy,
        "availability": availability,
        "X": X_open,
        "y": y_open,
        "n_shifted": len(X_open),
        "n_dropped": len(X) - len(X_open),
        "shift_applied": shift,
        "already_aligned": already_aligned,
        "decision_instant": "OPEN",
        "labels_shifted": False,
        "note": (
            "Solo se desplazan las features; etiquetas y timestamps de decisión "
            "permanecen en su fila original."
        ),
    }
