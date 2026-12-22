from io import BytesIO
from datetime import timedelta

import cv2
import numpy as np
import pytest

from app import create_app
from config import TestConfig
from database.models import SpoilagePrediction, User, utcnow
from extensions import db
from modules import analytics, monitoring, vision_check
from modules.vision_check import analyze_image


@pytest.fixture()
def app(tmp_path):
    class Cfg(TestConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'vision.db'}"
        UPLOAD_DIR = tmp_path / "raw"
        PROCESSED_DIR = tmp_path / "processed"
        MODEL_DIR = tmp_path / "models"
        QR_DIR = tmp_path / "qr"
        REPORT_DIR = tmp_path / "reports"

    application = create_app(Cfg)
    yield application


@pytest.fixture()
def client(app):
    test_client = app.test_client()
    test_client.post("/register", data={
        "username": "vision-user",
        "email": "vision@example.com",
        "password": "Passw0rdX",
        "confirm": "Passw0rdX",
    })
    return test_client


def _png_bytes(image):
    success, encoded = cv2.imencode(".png", image)
    assert success
    return encoded.tobytes()


def _scores(top_label, probability=0.80):
    scores = {
        "fresh": 0.05,
        "spoiled": 0.05,
        "mold": 0.05,
        "pest": 0.05,
        "non_food": 0.05,
    }
    scores[top_label] = probability
    scores["top_label"] = top_label
    scores["top_probability"] = probability
    return scores


def _mock_model(monkeypatch, top_label, probability=0.80):
    monkeypatch.setattr(vision_check, "_get_clip_model", lambda: (object(), object()))
    monkeypatch.setattr(
        vision_check,
        "_predict_with_timeout",
        lambda model, image: _scores(top_label, probability),
    )


def test_visual_check_uses_model_for_spoilage(monkeypatch):
    _mock_model(monkeypatch, "spoiled")
    image = np.full((300, 300, 3), 210, dtype=np.uint8)
    result = analyze_image(_png_bytes(image))
    assert result["status"] == "Spoiled"
    assert result["abnormal_color"] is True


def test_visual_check_uses_model_for_fresh_food(monkeypatch):
    _mock_model(monkeypatch, "fresh")
    image = np.full((480, 640, 3), 235, dtype=np.uint8)
    cv2.circle(image, (320, 260), 135, (35, 150, 70), -1)
    cv2.circle(image, (320, 135), 10, (30, 30, 30), -1)
    result = analyze_image(_png_bytes(image))
    assert result["status"] == "Fresh"
    assert result["abnormal_color"] is False
    assert result["insect_detected"] is False


def test_visual_check_uses_model_for_pests(monkeypatch):
    _mock_model(monkeypatch, "pest")
    image = np.full((300, 300, 3), 220, dtype=np.uint8)
    cv2.circle(image, (150, 150), 12, (25, 25, 25), -1)
    result = analyze_image(_png_bytes(image))
    assert result["status"] == "Spoiled"
    assert result["insect_detected"] is True


def test_visual_check_uses_visual_second_opinion_for_ambiguous_model(monkeypatch):
    _mock_model(monkeypatch, "non_food", probability=0.90)
    image = np.full((300, 300, 3), 55, dtype=np.uint8)
    cv2.circle(image, (150, 150), 100, (95, 45, 20), -1)
    result = analyze_image(_png_bytes(image))
    assert result["status"] == "Spoiled"
    assert result["metrics"]["top_label"] == "non_food"
    assert result["metrics"]["visual_risk_score"] >= 55.0


def test_visual_check_uses_visual_fallback_when_model_is_unavailable(monkeypatch):
    monkeypatch.setattr(vision_check, "_get_clip_model", lambda: None)
    result = analyze_image(_png_bytes(np.full((100, 100, 3), 220, dtype=np.uint8)))
    assert result["status"] == "Fresh"
    assert result["classification"] == "Fresh"
    assert result["spoiled"] is False
    assert result["risk_score"] >= 0.0
    assert result["reasons"]
    assert result["metrics"]["model_status"] == "unavailable"


def test_visual_check_preserves_result_contract_and_alias(monkeypatch):
    _mock_model(monkeypatch, "fresh")
    result = analyze_image(_png_bytes(np.full((100, 100, 3), 220, dtype=np.uint8)))
    assert set(result) == {
        "status",
        "classification",
        "risk_score",
        "spoiled",
        "abnormal_color",
        "insect_detected",
        "detections",
        "reasons",
        "metrics",
        "confidence",
    }
    assert vision_check.analyze_food_image is analyze_image


def test_visual_check_rejects_invalid_image():
    try:
        analyze_image(b"not an image")
    except ValueError as exc:
        assert "readable image" in str(exc)
    else:
        raise AssertionError("invalid image should raise ValueError")


def test_camera_check_endpoint_returns_standalone_prediction(client, app, monkeypatch):
    monkeypatch.setattr(vision_check, "_get_clip_model", lambda: None)
    page = client.get("/camera-check")
    assert page.status_code == 200
    assert b"cameraVideo" in page.data
    assert b"imageFile" in page.data

    image = np.full((100, 100, 3), 220, dtype=np.uint8)
    response = client.post(
        "/camera-check",
        data={"image": (BytesIO(_png_bytes(image)), "check.png"), "input_method": "upload"},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    assert response.get_json()["status"] == "Fresh"
    with app.app_context():
        assert SpoilagePrediction.query.count() == 0

        owner_id = User.query.one().workspace_owner_id
        now = utcnow()
        db.session.add(SpoilagePrediction(
            owner_id=owner_id,
            predicted_at=now,
            status="ok",
            predicted_class="Fresh",
            risk_score=99.123,
            confidence=0.8765,
            source_refs_json=SpoilagePrediction.dumps({"source": "camera_check"}),
        ))
        db.session.commit()

        assert analytics.spoilage_trend(
            owner_id, now - timedelta(days=1), now + timedelta(days=1)
        )["labels"] == []
        assert not [
            event for event in monitoring.timeline(
                owner_id, since=now - timedelta(days=1), limit=300
            ) if event["kind"] == "prediction"
        ]

    assert b"99.123" not in client.get("/").data
    assert b"99.123" not in client.get("/predictions/history").data
