from __future__ import annotations

from typing import Any

import pandas as pd

from .dataset import build_dataset


def _validate_timestamps(df: pd.DataFrame) -> None:
    if "timestamp" not in df.columns:
        raise ValueError("missing timestamp column")
    ts = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    if ts.isna().any():
        raise ValueError("invalid timestamps")
    if ts.duplicated().any():
        raise ValueError("duplicate timestamps")
    if not ts.is_monotonic_increasing:
        raise ValueError("timestamps not sorted")


def _validate_walk_forward(gap: int, horizon: int) -> None:
    """Fail closed: a gap shorter than the label horizon leaks future labels."""

    if not isinstance(horizon, int) or horizon < 1:
        raise ValueError("horizon must be a positive integer")
    if not isinstance(gap, int) or gap < horizon:
        raise ValueError("gap must be greater than or equal to the label horizon")


def run_walk_forward(
    df,
    feature_cols,
    horizon,
    train_fn,
    eval_fn,
    train_window=200,
    test_window=50,
    step=50,
    gap=5,
    vol_mult=0.5,
    on_fold=None,
):
    """Chronological walk-forward with explicit label-window accounting.

    ``train_df`` ends at row ``start + train_window - 1``; its last label uses
    the close at ``start + train_window - 1 + horizon``.  ``test_df`` starts at
    ``start + train_window + gap``, so the validation requires ``gap >= horizon``.
    ``label_end_position`` is reported for auditability.  ``vol_mult`` is passed
    to the label constructor so folds match the configured target exactly.
    """

    _validate_timestamps(df)
    _validate_walk_forward(gap, horizon)
    results: list[dict[str, Any]] = []
    n = len(df)
    start = 0
    while start + train_window + gap + test_window <= n:
        train_end = start + train_window - 1
        test_start = start + train_window + gap
        test_end = test_start + test_window - 1
        train_label_end = train_end + horizon
        if train_label_end >= test_start:
            raise ValueError(
                f"label leakage: train label end {train_label_end} overlaps test start {test_start}"
            )
        train_df = df.iloc[start : start + train_window].copy()
        test_df = df.iloc[test_start : test_start + test_window].copy()
        Xtr, ytr = build_dataset(train_df, feature_cols, horizon=horizon, vol_mult=vol_mult)
        Xte, yte = build_dataset(test_df, feature_cols, horizon=horizon, vol_mult=vol_mult)
        base = {
            "window": len(results),
            "train_start": start,
            "train_end": train_end,
            "test_start": test_start,
            "test_end": test_end,
            "gap": gap,
            "horizon": horizon,
            "vol_mult": vol_mult,
            "train_label_end_position": train_label_end,
        }
        if len(Xtr) == 0 or len(Xte) == 0:
            results.append({**base, "status": "insufficient data", "metrics": None})
            start += step
            continue
        if len(set(ytr.tolist())) < 2 or len(set(yte.tolist())) < 1:
            results.append({**base, "status": "insufficient classes", "metrics": None})
            start += step
            continue
        model = train_fn(Xtr, ytr)
        metrics = eval_fn(model, Xte, yte)
        if on_fold is not None:
            callback_base = dict(base)
            callback_base["test_timestamps"] = (
                test_df.loc[Xte.index, "timestamp"].astype(str).tolist()
                if "timestamp" in test_df.columns else None
            )
            callback_base["test_observation_indices"] = Xte.index.tolist()
            on_fold(callback_base, Xte, yte, model, metrics)
        results.append({
            **base,
            "status": "ok",
            "metrics": metrics,
            "train_size": len(Xtr),
            "test_size": len(Xte),
        })
        start += step

    valid = [
        r for r in results
        if r["status"] == "ok"
        and isinstance(r.get("metrics"), dict)
        and all(
            isinstance(r["metrics"].get(key), (int, float))
            and pd.notna(r["metrics"][key])
            for key in ("accuracy", "precision", "recall", "f1")
        )
    ]
    agg: dict[str, Any] = {}
    if valid:
        for key in ("accuracy", "precision", "recall", "f1"):
            agg[key] = sum(r["metrics"][key] for r in valid) / len(valid)
        agg["total_trades_windows"] = len(valid)
    return results, agg
