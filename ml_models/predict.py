"""Inference + per-prediction explanation. Loaded once and cached by the app."""
from __future__ import annotations

import math

from ml_models.features import NUMERIC_FEATURES, VALID_LIMITS
from ml_models.train_model import load_bundle


class Predictor:
    def __init__(self, bundle: dict, version_id: int | None = None):
        if bundle.get("kind") != "classifier":
            raise ValueError("Not a classifier bundle")
        self.b = bundle
        self.version_id = version_id
        self.model = bundle["model"]
        self.enc = bundle["encoder"]
        self.labels = list(bundle["class_labels"])

    @classmethod
    def from_path(cls, path: str, version_id: int | None = None) -> "Predictor":
        return cls(load_bundle(path), version_id)

    # ---- validation: never fabricate a class for bad input ----
    def validate(self, f: dict) -> str | None:
        cat = f.get("food_category")
        if cat not in self.enc.categories:
            return f"Unknown food category '{cat}' (model knows: {', '.join(self.enc.categories)})."
        for col in NUMERIC_FEATURES:
            v = f.get(col)
            if v is None:
                return f"Missing required feature '{col}'."
            try:
                v = float(v)
            except (TypeError, ValueError):
                return f"Feature '{col}' is not numeric."
            if not math.isfinite(v):
                return f"Feature '{col}' is not finite."
            lo, hi = VALID_LIMITS[col]
            if not (lo <= v <= hi):
                return f"Feature '{col}'={v} is outside the plausible range [{lo}, {hi}]."
        return None

    def _probs(self, f: dict) -> dict:
        x = self.enc.transform_rows([f])
        p = self.model.predict_proba(x)[0]
        return dict(zip(self.labels, (float(v) for v in p)))

    @staticmethod
    def risk_from_probs(p: dict) -> float:
        return round(100.0 * (0.5 * p.get("At Risk", 0.0) + 1.0 * p.get("Spoiled", 0.0)), 1)

    def predict(self, f: dict, explain: bool = True) -> dict:
        problem = self.validate(f)
        if problem:
            return {"status": "insufficient_data", "reason": problem, "predicted_class": None,
                    "risk_score": None, "confidence": None, "probabilities": None, "factors": []}
        f = {**f, **{c: float(f[c]) for c in NUMERIC_FEATURES}}
        probs = self._probs(f)
        cls = max(probs, key=probs.get)
        out = {"status": "ok", "predicted_class": cls, "probabilities": probs,
               "risk_score": self.risk_from_probs(probs),          # separate from...
               "confidence": round(probs[cls], 4),                  # ...confidence, which is separate from...
               "confidence_note": "Uncalibrated model score, not a guarantee",
               "model_trained_at": self.b.get("trained_at"),
               "factors": self.explain(f, probs) if explain else []}
        return out

    def explain(self, f: dict, probs: dict | None = None) -> list[dict]:
        """Counterfactual explanation: how much would the risk score fall if ONE input were
        moved to the 'Fresh' reference (median of Fresh training rows; 0 h for durations)?
        This describes this model's behaviour only; it is not a causal claim about food."""
        base = self.risk_from_probs(probs or self._probs(f))
        prof = self.b.get("category_profiles", {}).get(f["food_category"], {})
        refs = {"temperature_c": prof.get("temperature_c"), "humidity_pct": prof.get("humidity_pct"),
                "storage_hours": 0.0, "hours_outside_temp_range": 0.0, "hours_outside_hum_range": 0.0}
        out = []
        for col, ref in refs.items():
            if ref is None or abs(float(f[col]) - ref) < 1e-9:
                continue
            g = dict(f)
            g[col] = ref
            delta = base - self.risk_from_probs(self._probs(g))
            out.append({"feature": col, "value": float(f[col]), "reference": round(float(ref), 2),
                        "risk_change_if_reference": round(-delta, 1), "contribution": round(delta, 1)})
        out.sort(key=lambda d: d["contribution"], reverse=True)
        return out

    def importances(self) -> dict:
        return {f: float(i) for f, i in zip(self.enc.feature_order, self.model.feature_importances_)}
