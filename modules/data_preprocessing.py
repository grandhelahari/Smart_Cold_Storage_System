"""Reproducible preprocessing + data-quality engine (pure pandas/numpy, no Flask/DB).

Design rules from the spec:
* nothing is silently dropped: every excluded row gets a reason in the audit trail
* outliers are FLAGGED, never deleted (they may be genuine unsafe-storage events)
* original values are preserved when units are converted
* category/label inconsistencies go through a controlled mapping table; unmapped
  values are reported as invalid instead of creating new categories
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ml_models.features import NUMERIC_FEATURES, PREPROCESSING_VERSION, VALID_LIMITS
from modules.reference_data import CATEGORY_ALIASES, CLASSES, LABEL_ALIASES

REQUIRED_COLUMNS = ["food_category", "temperature_c", "humidity_pct", "storage_hours",
                    "hours_outside_temp_range", "hours_outside_hum_range", "label"]
COLUMN_ALIASES = {
    "category": "food_category", "food": "food_category", "food_type": "food_category",
    "temperature": "temperature_c", "temp": "temperature_c", "temp_c": "temperature_c",
    "humidity": "humidity_pct", "rh": "humidity_pct", "humidity_percent": "humidity_pct",
    "storage_duration_hours": "storage_hours", "hours_stored": "storage_hours",
    "time_above_range_hours": "hours_outside_temp_range",
    "status": "label", "spoilage_label": "label", "class": "label",
    "shelf_life_days": "remaining_shelf_life_days",
}
DEFAULT_CONFIG = {
    "duplicate_keys": None,          # None = all retained columns except bookkeeping
    "outlier_method": "iqr",         # documented: Tukey fences, k = 1.5 per numeric column
    "iqr_k": 1.5,
    "allowed_categories": None,      # None = categories that the controlled mapping knows
    "category_mapping": {},          # extra user-supplied mappings (lower-case -> canonical)
    "gap_factor": 3.0,               # a gap > factor x median interval = "missing window"
}


def _norm_cols(df: pd.DataFrame, report: dict) -> pd.DataFrame:
    renamed = {}
    new_cols = []
    for c in df.columns:
        base = str(c).strip().lower().replace(" ", "_")
        canon = COLUMN_ALIASES.get(base, base)
        if canon != c:
            renamed[str(c)] = canon
        new_cols.append(canon)
    df = df.copy()
    df.columns = new_cols
    if df.columns.duplicated().any():
        dup = df.columns[df.columns.duplicated()].tolist()
        report["warnings"].append(f"Duplicate column names after normalisation, keeping first: {dup}")
        df = df.loc[:, ~df.columns.duplicated()]
    report["columns_renamed"] = renamed
    return df


def run_pipeline(raw: pd.DataFrame, config: dict | None = None) -> tuple[pd.DataFrame, dict]:
    """Returns (clean_df, report). clean_df has the REQUIRED_COLUMNS (+ optional
    timestamp / remaining_shelf_life_days / room_id), `temperature_original`,
    `temperature_unit_original`, `outlier_flag` and `outlier_columns`."""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    report: dict = {
        "pipeline_version": PREPROCESSING_VERSION, "config": {k: v for k, v in cfg.items()},
        "rows_in": int(len(raw)), "warnings": [], "excluded": [], "errors": [],
    }
    if raw is None or len(raw) == 0:
        report["errors"].append("Dataset is empty.")
        report["rows_out"] = 0
        return pd.DataFrame(columns=REQUIRED_COLUMNS), report

    df = _norm_cols(raw, report)
    df["_src_row"] = np.arange(2, len(df) + 2)     # CSV line number (header = line 1)

    missing_cols = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    report["missing_required_columns"] = missing_cols
    if missing_cols:
        report["errors"].append(f"Missing required columns: {missing_cols}")
        report["rows_out"] = 0
        return pd.DataFrame(columns=REQUIRED_COLUMNS), report

    excluded: list[dict] = []

    def drop(mask: pd.Series, reason: str):
        nonlocal df
        if mask.any():
            for _, r in df[mask].iterrows():
                excluded.append({"source_row": int(r["_src_row"]), "reason": reason})
            df = df[~mask]

    # ---- categorical text clean-up through controlled mapping tables ----
    cat_map = {**CATEGORY_ALIASES, **{str(k).lower(): v for k, v in cfg["category_mapping"].items()}}
    df["food_category"] = df["food_category"].astype(str).str.strip()
    raw_cat = df["food_category"].copy()
    df["food_category"] = raw_cat.str.lower().map(cat_map)
    # canonical names written in their canonical form are also accepted
    canon = {v.lower(): v for v in cat_map.values()}
    df["food_category"] = df["food_category"].fillna(raw_cat.str.lower().map(canon))
    unmapped_cat = df["food_category"].isna()
    report["unmapped_categories"] = sorted(raw_cat[unmapped_cat].unique().tolist())
    if cfg["allowed_categories"]:
        allowed = set(cfg["allowed_categories"])
        not_allowed = df["food_category"].notna() & ~df["food_category"].isin(allowed)
        report["categories_not_allowed"] = sorted(df.loc[not_allowed, "food_category"].unique().tolist())
        unmapped_cat = unmapped_cat | not_allowed
    report["category_relabelled"] = int((raw_cat.str.lower() != df["food_category"].str.lower()).fillna(False).sum())
    drop(unmapped_cat, "unknown_or_unmapped_category")

    raw_lab = df["label"].astype(str).str.strip().str.lower()
    df["label"] = raw_lab.map(LABEL_ALIASES)
    bad_label = df["label"].isna()
    report["invalid_labels"] = sorted(raw_lab[bad_label].unique().tolist())
    drop(bad_label, "invalid_label")

    # ---- numeric coercion / missing ----
    num_cols = [c for c in NUMERIC_FEATURES if c in df.columns]
    missing_by_col = {}
    for c in num_cols:
        before_na = df[c].isna()
        df[c] = pd.to_numeric(df[c], errors="coerce")
        non_numeric = df[c].isna() & ~before_na
        missing_by_col[c] = int(df[c].isna().sum())
        if non_numeric.any():
            report["warnings"].append(f"{int(non_numeric.sum())} non-numeric value(s) in '{c}' treated as missing")
    report["missing_values_by_column"] = missing_by_col
    drop(df[num_cols].isna().any(axis=1), "missing_required_value")

    # ---- unit standardisation (preserve originals) ----
    df["temperature_original"] = df["temperature_c"]
    unit_col = None
    for cand in ("temperature_unit", "temp_unit", "unit"):
        if cand in df.columns:
            unit_col = cand
            break
    if unit_col:
        u = df[unit_col].astype(str).str.strip().str.upper().str[0]
        df["temperature_unit_original"] = u.where(u.isin(["C", "F", "K"]), "C")
        bad_unit = ~u.isin(["C", "F", "K"])
        if bad_unit.any():
            report["warnings"].append(f"{int(bad_unit.sum())} row(s) had an unrecognised temperature unit; assumed C")
        f_mask = df["temperature_unit_original"] == "F"
        k_mask = df["temperature_unit_original"] == "K"
        df.loc[f_mask, "temperature_c"] = (df.loc[f_mask, "temperature_original"] - 32) * 5.0 / 9.0
        df.loc[k_mask, "temperature_c"] = df.loc[k_mask, "temperature_original"] - 273.15
        report["unit_conversions"] = {"F_to_C": int(f_mask.sum()), "K_to_C": int(k_mask.sum())}
    else:
        df["temperature_unit_original"] = "C"
        report["unit_conversions"] = {"F_to_C": 0, "K_to_C": 0}
        report["warnings"].append("No temperature unit column; all temperatures assumed to be Celsius.")

    # ---- impossible values ----
    for c, (lo, hi) in VALID_LIMITS.items():
        if c in df.columns:
            drop((df[c] < lo) | (df[c] > hi), f"impossible_value:{c}")

    # ---- timestamps / time series ----
    ts_report = {"present": False}
    if "timestamp" in df.columns:
        ts_report["present"] = True
        parsed = pd.to_datetime(df["timestamp"], errors="coerce", utc=False)
        ts_report["unparseable"] = int(parsed.isna().sum())
        df["timestamp"] = parsed
        drop(df["timestamp"].isna(), "invalid_timestamp")
        df = df.sort_values("timestamp", kind="mergesort")
        ts_report["sorted_chronologically"] = True
        grp = ["room_id"] if "room_id" in df.columns else []
        dup_ts = df.duplicated(subset=grp + ["timestamp"], keep=False)
        ts_report["duplicate_timestamps"] = int(dup_ts.sum())
        gaps, irregular = [], 0
        groups = df.groupby(grp) if grp else [("all", df)]
        for key, g in groups:
            diffs = g["timestamp"].diff().dropna()
            diffs = diffs[diffs > pd.Timedelta(0)]
            if len(diffs) < 3:
                continue
            med = diffs.median()
            irregular += int((diffs != med).sum())
            big = diffs[diffs > med * cfg["gap_factor"]]
            for idx, d in big.items():
                gaps.append({"group": str(key), "gap_after": str(g.loc[idx, "timestamp"] - d),
                             "gap_length": str(d), "typical_interval": str(med)})
        ts_report["irregular_intervals"] = irregular
        ts_report["missing_windows"] = gaps[:50]
        ts_report["missing_window_count"] = len(gaps)
    report["time_series"] = ts_report

    # ---- duplicates (audit kept) ----
    keys = cfg["duplicate_keys"] or [c for c in df.columns
                                    if not c.startswith("_") and c not in ("temperature_original",)]
    keys = [k for k in keys if k in df.columns]
    dup_mask = df.duplicated(subset=keys, keep="first")
    report["duplicate_keys_used"] = keys
    drop(dup_mask, "duplicate_record")

    # ---- outlier flagging (documented method, no deletion) ----
    df["outlier_flag"] = False
    df["outlier_columns"] = ""
    outlier_summary = {}
    if cfg["outlier_method"] == "iqr" and len(df) >= 8:
        k = float(cfg["iqr_k"])
        for c in num_cols:
            q1, q3 = df[c].quantile(0.25), df[c].quantile(0.75)
            iqr = q3 - q1
            if iqr == 0:
                outlier_summary[c] = {"count": 0, "lower_fence": float(q1), "upper_fence": float(q3)}
                continue
            lo, hi = q1 - k * iqr, q3 + k * iqr
            m = (df[c] < lo) | (df[c] > hi)
            df.loc[m, "outlier_flag"] = True
            df.loc[m, "outlier_columns"] = df.loc[m, "outlier_columns"] + c + ";"
            outlier_summary[c] = {"count": int(m.sum()), "lower_fence": float(lo), "upper_fence": float(hi)}
    report["outliers"] = {"method": f"Tukey IQR fences (k={cfg['iqr_k']}); flagged for review, NOT removed",
                          "by_column": outlier_summary, "rows_flagged": int(df["outlier_flag"].sum())}

    # ---- final shaping ----
    keep = REQUIRED_COLUMNS + [c for c in ("timestamp", "room_id", "remaining_shelf_life_days",
                                           "temperature_original", "temperature_unit_original",
                                           "outlier_flag", "outlier_columns", "_src_row") if c in df.columns]
    df = df[keep].reset_index(drop=True)
    reasons: dict[str, int] = {}
    for e in excluded:
        reasons[e["reason"]] = reasons.get(e["reason"], 0) + 1
    report["excluded_by_reason"] = reasons
    report["excluded"] = excluded[:200]
    report["excluded_total"] = len(excluded)
    report["rows_out"] = int(len(df))
    report["duplicates_removed"] = reasons.get("duplicate_record", 0)
    counts = df["label"].value_counts().reindex(CLASSES, fill_value=0)
    report["class_distribution"] = {k: int(v) for k, v in counts.items()}
    nz = counts[counts > 0]
    report["imbalance_ratio"] = float(nz.max() / nz.min()) if len(nz) else None
    report["retention_pct"] = round(100.0 * len(df) / max(1, report["rows_in"]), 1)
    return df, report


def aggregate_readings(df: pd.DataFrame, freq: str = "D",
                       value_cols=("temperature_c", "humidity_pct")) -> pd.DataFrame:
    """Hourly ('h') / daily ('D') aggregation. Returns a NEW frame; originals untouched."""
    if "timestamp" not in df.columns or df.empty:
        return pd.DataFrame()
    d = df.copy()
    d["timestamp"] = pd.to_datetime(d["timestamp"])
    keys = [pd.Grouper(key="timestamp", freq=freq)]
    if "room_id" in d.columns:
        keys.insert(0, "room_id")
    out = d.groupby(keys)[list(value_cols)].agg(["mean", "min", "max", "count"])
    out.columns = [f"{a}_{b}" for a, b in out.columns]
    return out.reset_index()
