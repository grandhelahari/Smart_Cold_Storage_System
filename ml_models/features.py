"""Shared feature definition used by BOTH training and prediction (one pipeline)."""
from __future__ import annotations

import numpy as np

NUMERIC_FEATURES = ["temperature_c", "humidity_pct", "storage_hours",
                    "hours_outside_temp_range", "hours_outside_hum_range"]
PREPROCESSING_VERSION = "pp-1.0"

# Hard physical plausibility limits used for validation (not safe ranges)
VALID_LIMITS = {
    "temperature_c": (-40.0, 60.0),
    "humidity_pct": (0.0, 100.0),
    "storage_hours": (0.0, 24 * 365),
    "hours_outside_temp_range": (0.0, 24 * 365),
    "hours_outside_hum_range": (0.0, 24 * 365),
}


class FeatureEncoder:
    """One-hot category + numeric columns in a fixed, saved order.
    No scaling: Random Forest is scale-invariant. Scaling (when a baseline needs it)
    lives inside that baseline's own sklearn Pipeline and is fitted on training data only."""

    def __init__(self, categories: list[str] | None = None):
        self.categories = list(categories or [])
        self.version = PREPROCESSING_VERSION

    @property
    def feature_order(self) -> list[str]:
        return NUMERIC_FEATURES + [f"category={c}" for c in self.categories]

    def fit(self, categories):
        self.categories = sorted(set(categories))
        return self

    def transform_rows(self, rows: list[dict]) -> np.ndarray:
        out = np.zeros((len(rows), len(self.feature_order)), dtype=float)
        for i, r in enumerate(rows):
            for j, col in enumerate(NUMERIC_FEATURES):
                out[i, j] = float(r[col])
            cat = r["food_category"]
            if cat in self.categories:
                out[i, len(NUMERIC_FEATURES) + self.categories.index(cat)] = 1.0
        return out

    def transform_df(self, df) -> np.ndarray:
        return self.transform_rows(df[["food_category"] + NUMERIC_FEATURES].to_dict("records"))
