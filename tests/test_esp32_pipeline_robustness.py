"""Robustness verification tests for ESP32 -> FastAPI -> SQLite -> AI Buffer pipeline."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

api_module = importlib.import_module("src.10_api")
app = api_module.app
client = TestClient(app)


def test_health_reports_database_availability():
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["api_online"] is True
    assert data["database_available"] is True
    assert data["database_status"] == "ok"
    assert isinstance(data["database_readings_count"], int)


def test_esp32_cow001_and_ntp_fallback_ingestion_and_db_storage():
    from src.database import get_db

    db = get_db()
    db.assign_device_to_cow("ESP32_001", "COW-001")

    payload = {
        "cow_id": "COW001",
        "device_id": "ESP32_001",
        "timestamp": "",
        "timestamp_valid": False,
        "timestamp_source": "server_fallback",
        "seq": 101,
        "sensors": {
            "accel_x": 0.756,
            "accel_y": -0.573,
            "accel_z": 0.301,
            "gyro_x": 14.3,
            "gyro_y": 61.9,
            "gyro_z": -26.8,
        },
    }
    resp = client.post("/sensor-data", json=payload)
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "success"
    assert data["cow_id"] == "COW-001"
    assert data["timestamp_valid"] is False
    assert isinstance(data["db_row_id"], int)

    latest = db.get_latest_sensor_reading("COW-001")
    assert latest is not None
    assert latest["id"] == data["db_row_id"]
    assert latest["device_id"] == "ESP32_001"
    assert latest["sensors"]["accel_x"] == 0.756
    assert latest["sensors"]["gyro_z"] == -26.8


def test_esp32_header_timestamp_fallback_and_db_storage():
    from src.database import get_db

    db = get_db()
    db.assign_device_to_cow("ESP32_001", "COW-001")

    payload = {
        "cow_id": "COW001",
        "device_id": "ESP32_001",
        "timestamp": "2026-01-01T00:01:05+05:30",
        "sensors": {
            "accel_x": 0.42,
            "accel_y": -0.31,
            "accel_z": 0.85,
            "gyro_x": 4.2,
            "gyro_y": -1.5,
            "gyro_z": 0.8,
        },
    }
    resp = client.post(
        "/sensor-data",
        json=payload,
        headers={
            "X-Timestamp-Valid": "false",
            "X-Timestamp-Source": "uptime_fallback",
            "X-Device-Seq": "77",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["timestamp_valid"] is False
    latest = db.get_latest_sensor_reading("COW-001")
    assert latest is not None
    assert latest["id"] == data["db_row_id"]
    # Server replaced fallback 2026-01-01 date with current server UTC timestamp
    assert not latest["timestamp"].startswith("2026-01-01")


def test_malformed_json_returns_422_without_crash():
    resp = client.post(
        "/sensor-data",
        content="{broken json payload",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    data = resp.json()
    assert data["status"] == "error"
    assert "detail" in data


def test_collar_reassignment_and_restore():
    from src.database import get_db

    db = get_db()
    try:
        assign_resp = client.post("/cows/COW-004/assign-collar?device_id=ESP32_001")
        assert assign_resp.status_code == 200

        payload = {
            "cow_id": "COW001",
            "device_id": "ESP32_001",
            "timestamp": "2026-11-26T07:30:00+05:30",
            "timestamp_valid": True,
            "timestamp_source": "ntp",
            "sensors": {
                "accel_x": 0.12,
                "accel_y": -0.34,
                "accel_z": 0.91,
                "gyro_x": 1.1,
                "gyro_y": 2.2,
                "gyro_z": -0.5,
            },
        }
        resp = client.post("/sensor-data", json=payload)
        assert resp.status_code == 201
        assert resp.json()["cow_id"] == "COW-004"
    finally:
        db.assign_device_to_cow("ESP32_001", "COW-001")


def test_idempotent_reading_id_prevents_duplicate_rows():
    import secrets
    from src.database import get_db

    db = get_db()
    db.assign_device_to_cow("ESP32_001", "COW-001")
    rid = f"ESP32_001-TEST-{secrets.token_hex(4)}"

    payload = {
        "cow_id": "COW001",
        "device_id": "ESP32_001",
        "timestamp": "2026-11-26T08:30:00Z",
        "sensors": {
            "accel_x": 0.51,
            "accel_y": -0.22,
            "accel_z": 0.81,
            "gyro_x": 3.5,
            "gyro_y": -1.2,
            "gyro_z": 0.9,
        },
    }
    headers = {
        "X-Reading-Id": rid,
        "X-Timestamp-Valid": "true",
        "X-Timestamp-Source": "ntp",
        "X-Queued-Age-Ms": "0",
    }

    r1 = client.post("/sensor-data", json=payload, headers=headers)
    assert r1.status_code == 201
    d1 = r1.json()
    assert d1["duplicate_ignored"] is False
    row_id = d1["db_row_id"]

    # Retry identical packet -> must return 200 and same db_row_id without duplicating row
    r2 = client.post("/sensor-data", json=payload, headers=headers)
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["duplicate_ignored"] is True
    assert d2["db_row_id"] == row_id


def test_delayed_queued_reading_preserves_order_over_newer_live_reading():
    import secrets
    from src.database import get_db

    db = get_db()
    cow = "COW-DELAYED-ORDER"

    # 1. Newer live reading arrives first (queued_age_ms = 0)
    live_id = f"ESP32-LIVE-{secrets.token_hex(4)}"
    r_live = client.post(
        "/sensor-data",
        json={
            "cow_id": cow,
            "device_id": "ESP32-ORDER",
            "timestamp": "1970-01-01T00:02:00Z",
            "sensors": {"accel_x": 0.99, "accel_y": 0.01, "accel_z": 0.02, "gyro_x": 1.0, "gyro_y": 1.0, "gyro_z": 1.0},
        },
        headers={"X-Reading-Id": live_id, "X-Timestamp-Valid": "false", "X-Queued-Age-Ms": "0"},
    )
    assert r_live.status_code == 201

    # 2. Older queued reading (collected 30s earlier) arrives AFTER the live reading
    old_id = f"ESP32-OLD-{secrets.token_hex(4)}"
    r_old = client.post(
        "/sensor-data",
        json={
            "cow_id": cow,
            "device_id": "ESP32-ORDER",
            "timestamp": "1970-01-01T00:01:30Z",
            "sensors": {"accel_x": -0.77, "accel_y": 0.11, "accel_z": 0.22, "gyro_x": 2.0, "gyro_y": 2.0, "gyro_z": 2.0},
        },
        headers={"X-Reading-Id": old_id, "X-Timestamp-Valid": "false", "X-Queued-Age-Ms": "30000"},
    )
    assert r_old.status_code == 201
    assert r_old.json()["queued_age_ms"] == 30000

    # Latest reading must still be the NEWER live frame (0.99), NOT the delayed old frame (-0.77)
    latest = db.get_latest_sensor_reading(cow)
    assert latest is not None
    assert latest["sensors"]["accel_x"] == 0.99


def test_live_behaviour_model_self_heals_and_health_reports_missing_models() -> None:
    """Verify missing live behaviour model self-heals on demand and /health never masks unload failures."""
    from pathlib import Path
    from src.ai.inference import AIInferenceService, HARDWARE_BEHAVIOUR_PATH

    service = AIInferenceService()
    assert service.behaviour_pipeline is not None

    # Simulate transient startup failure where behaviour pipeline failed to load
    service.behaviour_pipeline = None
    service.behaviour_model_version = "unavailable"
    service._model_load_errors["behaviour"] = "simulated transient failure"
    service._last_reload_attempt = 0.0

    service.ensure_models_loaded(cooldown_sec=0.0)
    assert service.behaviour_pipeline is not None
    assert service.behaviour_model_version != "unavailable"
    assert "behaviour" not in service._model_load_errors

    # Verify /health reflects degraded/unhealthy state when live behaviour model cannot load
    api = importlib.import_module("src.10_api")
    ai = api.get_ai_service()
    orig_path = ai.behaviour_model_path
    orig_pipe = ai.behaviour_pipeline
    orig_ver = ai.behaviour_model_version
    try:
        ai.behaviour_model_path = Path("__missing_behaviour_model__.joblib")
        ai.behaviour_pipeline = None
        ai.behaviour_model_version = "unavailable"
        ai._last_reload_attempt = 0.0

        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["behaviour_model_loaded"] is False
        assert body["models_ready"] is False
        assert body["live_ai_models"]["behaviour"] is False
        assert "behaviour" in body["model_load_errors"]
    finally:
        ai.behaviour_model_path = orig_path
        ai.behaviour_pipeline = orig_pipe
        ai.behaviour_model_version = orig_ver
        ai._model_load_errors.pop("behaviour", None)
        if orig_path == HARDWARE_BEHAVIOUR_PATH and ai.behaviour_pipeline is None:
            ai._last_reload_attempt = 0.0
            ai.ensure_models_loaded(cooldown_sec=0.0)


def test_realtime_heat_alert_pubsub_and_ingest_evaluation() -> None:
    """Verify high-activity heat motion evaluates immediately on ingest and pushes to SSE subscribers."""
    import asyncio
    import math
    import secrets

    ai = api_module.get_ai_service()
    cow = f"COW-HEAT-{secrets.token_hex(3).upper()}"

    async def _exercise_pubsub() -> None:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue(maxsize=20)
        ai.subscribe_alerts(loop, q)
        try:
            # Feed 22 high-dynamic-acceleration frames (>0.6 surge) so Module 4 estrus screener triggers immediately
            for idx in range(22):
                sign = 1.0 if idx % 2 == 0 else -1.0
                ai.ingest_reading({
                    "cow_id": cow,
                    "device_id": "ESP32-HEAT",
                    "reading_id": f"HEAT-{cow}-{idx}-{secrets.token_hex(3)}",
                    "timestamp": f"2026-11-29T15:00:{idx:02d}+00:00",
                    "sensors": {
                        "accel_x": round(sign * 1.4, 3),
                        "accel_y": round(-sign * 0.9, 3),
                        "accel_z": round(1.0 + sign * 0.8 * math.cos(idx), 3),
                        "gyro_x": round(sign * 95.0, 2),
                        "gyro_y": round(-sign * 110.0, 2),
                        "gyro_z": round(sign * 75.0, 2),
                    },
                })

            alerts = ai.evaluate_cow_alerts(cow, min_interval_sec=0.0)
            heat_alerts = [a for a in alerts if a.get("type") == "estrus_surge"]
            assert len(heat_alerts) == 1
            heat_id = heat_alerts[0]["id"]

            await asyncio.sleep(0.05)
            received = []
            while not q.empty():
                received.append(q.get_nowait())
            assert any(
                evt.get("event") == "alert_triggered"
                and evt.get("alert", {}).get("id") == heat_id
                and evt.get("alert", {}).get("type") == "estrus_surge"
                for evt in received
            )

            assert ai.resolve_alert(heat_id) is True
            await asyncio.sleep(0.05)
            resolved_evts = []
            while not q.empty():
                resolved_evts.append(q.get_nowait())
            assert any(
                evt.get("event") == "alert_resolved"
                and evt.get("alert", {}).get("id") == heat_id
                for evt in resolved_evts
            )
        finally:
            ai.unsubscribe_alerts(q)

    asyncio.run(_exercise_pubsub())
