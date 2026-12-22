"""CPU-only vision analysis for camera or uploaded food images."""
from __future__ import annotations

import logging
import os
import queue
import threading
from io import BytesIO
from typing import Any

import numpy as np
from PIL import Image, UnidentifiedImageError


LOGGER = logging.getLogger(__name__)
MODEL_ID = "openai/clip-vit-base-patch32"
MODEL_LOAD_TIMEOUT_SECONDS = 12.0
MODEL_INFERENCE_TIMEOUT_SECONDS = 15.0
SPOILAGE_CONFIDENCE_THRESHOLD = 0.38
FRESH_CONFIDENCE_THRESHOLD = 0.30

_PROMPTS = (
    ("fresh", "a clear photo of fresh, healthy, intact food"),
    ("spoiled", "a clear photo of spoiled, rotten, or decayed food"),
    ("mold", "a clear photo of food with visible mold or fungal growth"),
    ("pest", "a clear photo of food with visible insects or pests"),
    ("non_food", "a photo of a non-food object or a blank background"),
)

_MODEL = None
_MODEL_ERROR: str | None = None
_MODEL_READY = threading.Event()
_MODEL_LOCK = threading.Lock()
_MODEL_LOAD_STARTED = False


def _timeout_from_environment(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _load_clip_model() -> None:
    global _MODEL, _MODEL_ERROR

    try:
        import torch
        from transformers import CLIPModel, CLIPProcessor

        model = CLIPModel.from_pretrained(MODEL_ID)
        processor = CLIPProcessor.from_pretrained(MODEL_ID)
        model.to(torch.device("cpu"))
        model.eval()
        with _MODEL_LOCK:
            _MODEL = (model, processor)
            _MODEL_ERROR = None
    except Exception as exc:
        print(f"Vision model loading error: {exc}")
        LOGGER.exception("Could not load the vision model %s", MODEL_ID)
        with _MODEL_LOCK:
            _MODEL_ERROR = str(exc)
    finally:
        _MODEL_READY.set()


def _get_clip_model() -> tuple[Any, Any] | None:
    global _MODEL_LOAD_STARTED

    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        if not _MODEL_LOAD_STARTED:
            _MODEL_LOAD_STARTED = True
            thread = threading.Thread(target=_load_clip_model, daemon=True)
            thread.start()

    timeout = _timeout_from_environment(
        "VISION_MODEL_LOAD_TIMEOUT_SECONDS", MODEL_LOAD_TIMEOUT_SECONDS
    )
    if not _MODEL_READY.wait(timeout=timeout):
        LOGGER.warning(
            "Vision model loading exceeded %.1f seconds; using visual fallback.",
            timeout,
        )
        return None

    with _MODEL_LOCK:
        return _MODEL


def _run_clip_model(model_bundle: tuple[Any, Any], image: Image.Image) -> dict[str, float | str]:
    model, processor = model_bundle
    import torch

    texts = [prompt for _, prompt in _PROMPTS]
    inputs = processor(text=texts, images=image, return_tensors="pt", padding=True)
    inputs = {name: tensor.to("cpu") for name, tensor in inputs.items()}
    with torch.inference_mode():
        logits = model(**inputs).logits_per_image
        probabilities = logits.softmax(dim=1)[0].detach().cpu().tolist()

    scores = {
        label: float(probability)
        for (label, _), probability in zip(_PROMPTS, probabilities)
    }
    top_label = max(scores, key=scores.get)
    scores["top_label"] = top_label
    scores["top_probability"] = scores[top_label]
    return scores


def _predict_with_timeout(
    model_bundle: tuple[Any, Any], image: Image.Image
) -> dict[str, float | str] | None:
    result_queue: queue.Queue[dict[str, float | str] | None] = queue.Queue(maxsize=1)

    def _inference_worker() -> None:
        try:
            result_queue.put(_run_clip_model(model_bundle, image))
        except Exception as exc:
            LOGGER.warning("Vision model inference failed: %s", exc)
            result_queue.put(None)

    thread = threading.Thread(target=_inference_worker, daemon=True)
    thread.start()
    timeout = _timeout_from_environment(
        "VISION_MODEL_INFERENCE_TIMEOUT_SECONDS",
        MODEL_INFERENCE_TIMEOUT_SECONDS,
    )
    try:
        return result_queue.get(timeout=timeout)
    except queue.Empty:
        LOGGER.warning(
            "Vision model inference exceeded %.1f seconds; using visual fallback.",
            timeout,
        )
        return None


def _decode_image(image_bytes: bytes) -> tuple[Image.Image, int, int]:
    if not image_bytes:
        raise ValueError("No image data was supplied.")
    try:
        with Image.open(BytesIO(image_bytes)) as opened:
            opened.verify()
        with Image.open(BytesIO(image_bytes)) as opened:
            image = opened.convert("RGB")
            width, height = image.size
            return image.copy(), width, height
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("The uploaded file is not a readable image.") from exc


def _visual_fallback_result(
    image: Image.Image,
    width: int,
    height: int,
    reason: str,
    model_status: str,
) -> dict:
    pixels = np.asarray(image, dtype=np.float32)
    channels = pixels.reshape(-1, 3)
    maximum = channels.max(axis=1)
    minimum = channels.min(axis=1)
    brightness = channels.mean(axis=1)
    saturation = (maximum - minimum) / np.maximum(maximum, 1.0)

    dark_ratio = float(np.mean(brightness < 72.0))
    brown_ratio = float(np.mean(
        (channels[:, 0] > channels[:, 1] * 1.10)
        & (channels[:, 1] > channels[:, 2] * 1.08)
        & (channels[:, 0] > 55.0)
    ))
    gray_ratio = float(np.mean(
        (saturation < 0.12) & (brightness < 155.0)
    ))
    risk = min(
        100.0,
        70.0 * dark_ratio + 55.0 * brown_ratio + 18.0 * gray_ratio,
    )
    spoiled = risk >= 55.0
    status = "Spoiled" if spoiled else "Fresh"

    if spoiled:
        evidence = (
            "dark or discolored visual areas"
            if dark_ratio >= brown_ratio
            else "brown/decayed visual areas"
        )
        fallback_reason = (
            f"Visual fallback detected {evidence} "
            f"({risk:.1f}% spoilage risk)."
        )
    else:
        fallback_reason = (
            "Visual fallback found no strong spoilage indicators; "
            f"the image was classified Fresh ({risk:.1f}% spoilage risk)."
        )

    return {
        "status": status,
        "classification": status,
        "risk_score": round(risk, 1),
        "spoiled": spoiled,
        "abnormal_color": spoiled,
        "insect_detected": False,
        "detections": [{
            "type": "visual_fallback",
            "detail": fallback_reason,
            "confidence": round(risk / 100.0, 4),
        }],
        "reasons": [reason, fallback_reason],
        "metrics": {
            "image_width": width,
            "image_height": height,
            "model": MODEL_ID,
            "model_status": model_status,
            "top_label": "visual_fallback",
            "top_probability": round(risk / 100.0, 4),
            "spoiled_probability": round(risk / 100.0, 4),
            "mold_probability": 0.0,
            "pest_probability": 0.0,
            "fresh_probability": round((100.0 - risk) / 100.0, 4),
            "non_food_probability": 0.0,
        },
        "confidence": round(risk / 100.0, 4),
    }


def _model_result(
    scores: dict[str, float | str],
    width: int,
    height: int,
    image: Image.Image | None = None,
) -> dict:
    top_label = str(scores["top_label"])
    top_probability = float(scores["top_probability"])
    spoiled_probability = (
        float(scores["spoiled"])
        + float(scores["mold"])
        + float(scores["pest"])
    )
    risk_score = round(min(100.0, spoiled_probability * 100.0), 1)

    spoilage_labels = {"spoiled", "mold", "pest"}
    spoiled = (
        top_label in spoilage_labels
        and top_probability >= SPOILAGE_CONFIDENCE_THRESHOLD
    )
    fresh = (
        top_label == "fresh"
        and top_probability >= FRESH_CONFIDENCE_THRESHOLD
    )

    visual_fallback = None
    if top_label == "non_food" and image is not None:
        visual_fallback = _visual_fallback_result(
            image,
            width,
            height,
            "CLIP could not confidently identify food; visual second opinion applied.",
            "ready",
        )
        if visual_fallback["spoiled"]:
            spoiled = True
            status = "Spoiled"
            risk_score = max(risk_score, float(visual_fallback["risk_score"]))
            reason = (
                "CLIP was ambiguous, but visual analysis found strong spoilage evidence "
                f"({visual_fallback['risk_score']:.1f}% visual risk)."
            )
            return {
                "status": status,
                "classification": status,
                "risk_score": round(risk_score, 1),
                "spoiled": True,
                "abnormal_color": True,
                "insect_detected": False,
                "detections": [{
                    "type": "vision_model",
                    "detail": reason,
                    "confidence": round(
                        max(top_probability, visual_fallback["confidence"]), 4
                    ),
                    "label": top_label,
                }],
                "reasons": [reason, *visual_fallback["reasons"]],
                "metrics": {
                    **visual_fallback["metrics"],
                    "model": MODEL_ID,
                    "model_status": "ready",
                    "top_label": top_label,
                    "top_probability": round(top_probability, 4),
                    "spoiled_probability": round(float(scores["spoiled"]), 4),
                    "mold_probability": round(float(scores["mold"]), 4),
                    "pest_probability": round(float(scores["pest"]), 4),
                    "fresh_probability": round(float(scores["fresh"]), 4),
                    "non_food_probability": round(float(scores["non_food"]), 4),
                    "visual_risk_score": float(visual_fallback["risk_score"]),
                },
                "confidence": round(
                    max(top_probability, visual_fallback["confidence"]), 4
                ),
            }

    if spoiled:
        status = "Spoiled"
        reason = (
            f"Vision model detected {top_label} evidence "
            f"({top_probability:.0%} confidence)."
        )
    elif fresh:
        status = "Fresh"
        reason = (
            "Vision model found fresh, healthy food evidence "
            f"({top_probability:.0%} confidence)."
        )
    else:
        status = "Spoiled" if spoiled_probability >= float(scores["fresh"]) else "Fresh"
        spoiled = status == "Spoiled"
        if status == "Spoiled":
            reason = (
                "Vision model found stronger spoilage evidence than fresh evidence "
                f"({spoiled_probability:.0%} spoilage probability)."
            )
        else:
            reason = (
                "Vision model found no sufficiently strong spoilage evidence; "
                f"fresh evidence was stronger ({float(scores['fresh']):.0%})."
            )

    return {
        "status": status,
        "classification": status,
        "risk_score": risk_score if status != "Fresh" else 0.0,
        "spoiled": spoiled,
        "abnormal_color": top_label in {"spoiled", "mold"} and spoiled,
        "insect_detected": top_label == "pest" and spoiled,
        "detections": [{
            "type": "vision_model",
            "detail": reason,
            "confidence": round(top_probability, 4),
            "label": top_label,
        }],
        "reasons": [reason],
        "metrics": {
            "image_width": width,
            "image_height": height,
            "model": MODEL_ID,
            "model_status": "ready",
            "top_label": top_label,
            "top_probability": round(top_probability, 4),
            "spoiled_probability": round(float(scores["spoiled"]), 4),
            "mold_probability": round(float(scores["mold"]), 4),
            "pest_probability": round(float(scores["pest"]), 4),
            "fresh_probability": round(float(scores["fresh"]), 4),
            "non_food_probability": round(float(scores["non_food"]), 4),
        },
        "confidence": round(top_probability, 4),
    }


def analyze_image(image_bytes: bytes) -> dict:
    """Analyze an encoded food image using a pretrained CPU vision model."""
    image, width, height = _decode_image(image_bytes)
    model_bundle = _get_clip_model()
    if model_bundle is None:
        model_error = _MODEL_ERROR or "The model did not finish loading."
        return _visual_fallback_result(
            image,
            width,
            height,
            f"Vision model unavailable: {model_error}",
            "unavailable",
        )

    scores = _predict_with_timeout(model_bundle, image)
    if scores is None:
        return _visual_fallback_result(
            image,
            width,
            height,
            "Vision model inference timed out.",
            "timeout",
        )
    return _model_result(scores, width, height, image)


analyze_food_image = analyze_image
