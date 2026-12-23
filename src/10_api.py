"""Smart Livestock Monitoring API.

FastAPI backend serving machine-learning inference models for cow behaviour

classification, abnormal activity detection, rumination monitoring, and

experimental daily-summary estrus and lameness screening, as well as an

ingestion endpoint for ESP32 sensor hardware.

"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional
import urllib.request
import warnings

import joblib

import numpy as np

from fastapi import FastAPI, HTTPException, Query, Request, status, Header, Depends
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from src.database import get_db, create_access_token, decode_access_token

from fastapi.middleware.cors import CORSMiddleware

from fastapi.responses import JSONResponse, FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from src.ai.inference import get_ai_service, normalize_cow_id

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Configure structured logging

logging.basicConfig(

    level=logging.INFO,

    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",

)

logger = logging.getLogger("livestock_api")

# Suppress scikit-learn version mismatch warnings on unpickle

warnings.filterwarnings("ignore", category=UserWarning)

# ============================================================

# PROJECT PATHS

# ============================================================

ROOT = Path(__file__).resolve().parent.parent

MODELS_DIR = ROOT / "models"

OUTPUTS_DIR = ROOT / "outputs"

DATA_DIR = ROOT / "data"

FRONTEND_DIR = ROOT / "frontend"

BEHAVIOUR_PATH = MODELS_DIR / "cow_behaviour_random_forest.joblib"

ANOMALY_PATH = MODELS_DIR / "cow_activity_isolation_forest.joblib"

RUMINATION_PATH = MODELS_DIR / "rumination_classifier_bundle.joblib"

ESTRUS_PATH = MODELS_DIR / "estrus" / "oestrus_day_random_forest.joblib"

LAMENESS_PATH = MODELS_DIR / "lameness" / "lameness_day_random_forest.joblib"

STATUS_PATH = OUTPUTS_DIR / "combined_monitoring_status.json"

SENSOR_LOG_PATH = OUTPUTS_DIR / "live_sensor_readings.jsonl"

# In-memory storage for latest received hardware sensor readings

_latest_sensor_reading: Optional[Dict[str, Any]] = None

_sensor_readings_buffer: List[Dict[str, Any]] = []

MAX_SENSOR_BUFFER_SIZE = 500

# Hydrate in-memory buffer from SQLite on startup if available
try:
    _init_db = get_db()
    _db_recent = _init_db.get_recent_sensor_readings(limit=MAX_SENSOR_BUFFER_SIZE)
    if _db_recent:
        _sensor_readings_buffer.extend(_db_recent)
        _latest_sensor_reading = _db_recent[-1]
        logger.info("Hydrated %d sensor readings from persistent SQLite store into memory buffer.", len(_db_recent))
        try:
            get_ai_service().ingest_batch(_db_recent)
            logger.info("Hydrated %d sensor readings into AI inference service rolling buffers.", len(_db_recent))
        except Exception as _ai_h_exc:
            logger.debug("Could not hydrate AI service buffer: %s", _ai_h_exc)
except Exception as _hydr_exc:
    logger.debug("Could not hydrate startup buffer from DB: %s", _hydr_exc)

# Cloud Relay Configuration (syncs local ESP32 telemetry to Render)
IS_RENDER = os.environ.get("RENDER") is not None or os.environ.get("RENDER_EXTERNAL_HOSTNAME") is not None
CLOUD_API_URL = os.environ.get("GOUNANDI_CLOUD_URL", "https://gou-nandi.onrender.com").rstrip("/")
ENABLE_CLOUD_FORWARD = os.environ.get("FORWARD_TO_CLOUD", "1").lower() in ("1", "true", "yes")

def _relay_reading_to_cloud(payload_dict: Dict[str, Any]) -> None:
    """Non-blocking background sync from local environment to Render cloud backend."""
    try:
        req_data = json.dumps(payload_dict).encode("utf-8")
        req = urllib.request.Request(
            f"{CLOUD_API_URL}/sensor-data",
            data=req_data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=12.0):
            pass
    except Exception as exc:
        logger.debug("Cloud relay skipped/failed: %s", exc)

def _relay_batch_to_cloud(payloads_list: List[Dict[str, Any]]) -> None:
    """Non-blocking background sync for batch telemetry to Render cloud backend."""
    try:
        req_data = json.dumps(payloads_list).encode("utf-8")
        req = urllib.request.Request(
            f"{CLOUD_API_URL}/sensor-data/batch",
            data=req_data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=4.0):
            pass
    except Exception:
        pass

# ============================================================

# MODEL LOADING WITH DIAGNOSTICS

# ============================================================

behaviour_bundle: Optional[Dict[str, Any]] = None

behaviour_model: Any = None

behaviour_features: List[str] = []

anomaly_bundle: Optional[Dict[str, Any]] = None

anomaly_model: Any = None

anomaly_features: List[str] = []

rumination_bundle: Optional[Dict[str, Any]] = None

rumination_binary_model: Any = None

rumination_multiclass_model: Any = None

rumination_features: List[str] = []

rumination_sensor_columns: List[str] = []

rumination_statistics: List[str] = []

RUMINATION_THRESHOLD: float = 0.25

estrus_bundle: Optional[Dict[str, Any]] = None

estrus_model: Any = None

estrus_features: List[str] = []

ESTRUS_THRESHOLD: float = 0.12

lameness_bundle: Optional[Dict[str, Any]] = None

lameness_model: Any = None

lameness_features: List[str] = []

LAMENESS_THRESHOLD: float = 0.5

def load_all_models() -> Dict[str, bool]:

    """Load and validate all model bundles with diagnostics."""

    global behaviour_bundle, behaviour_model, behaviour_features

    global anomaly_bundle, anomaly_model, anomaly_features

    global rumination_bundle, rumination_binary_model, rumination_multiclass_model

    global rumination_features, rumination_sensor_columns, rumination_statistics, RUMINATION_THRESHOLD

    global estrus_bundle, estrus_model, estrus_features, ESTRUS_THRESHOLD

    global lameness_bundle, lameness_model, lameness_features, LAMENESS_THRESHOLD

    results = {}

    # 1. Behaviour Model (Required)

    if BEHAVIOUR_PATH.exists():

        try:

            behaviour_bundle = joblib.load(BEHAVIOUR_PATH)

            behaviour_model = behaviour_bundle["pipeline"]

            behaviour_features = list(behaviour_bundle["feature_columns"])

            results["behaviour"] = True

            logger.info("Loaded behaviour model (%d features)", len(behaviour_features))

        except Exception as exc:

            logger.error("Failed to load behaviour model: %s", exc)

            results["behaviour"] = False

    else:

        logger.warning("Behaviour model missing: %s", BEHAVIOUR_PATH)

        results["behaviour"] = False

    # 2. Anomaly Detection Model (Required)

    if ANOMALY_PATH.exists():

        try:

            anomaly_bundle = joblib.load(ANOMALY_PATH)

            anomaly_model = anomaly_bundle["model"]

            anomaly_features = list(anomaly_bundle["feature_columns"])

            results["anomaly"] = True

            logger.info("Loaded anomaly model (%d features)", len(anomaly_features))

        except Exception as exc:

            logger.error("Failed to load anomaly model: %s", exc)

            results["anomaly"] = False

    else:

        logger.warning("Anomaly model missing: %s", ANOMALY_PATH)

        results["anomaly"] = False

    # 3. Rumination Model Bundle (Optional/Modular)

    if RUMINATION_PATH.exists():

        try:

            rumination_bundle = joblib.load(RUMINATION_PATH)

            rumination_binary_model = rumination_bundle["binary_model"]

            rumination_multiclass_model = rumination_bundle["multiclass_model"]

            rumination_features = list(rumination_bundle["feature_columns"])

            rumination_sensor_columns = list(rumination_bundle["sensor_columns"])

            rumination_statistics = list(rumination_bundle["aggregation_statistics"])

            results["rumination"] = True

            logger.info("Loaded rumination bundle (%d sensor cols, %d features)",

                        len(rumination_sensor_columns), len(rumination_features))

        except Exception as exc:

            logger.error("Failed to load rumination bundle: %s", exc)

            results["rumination"] = False

    else:

        logger.warning("Rumination bundle missing: %s", RUMINATION_PATH)

        results["rumination"] = False

    # 4. Estrus Model (Optional/Experimental)

    if ESTRUS_PATH.exists():

        try:

            estrus_bundle = joblib.load(ESTRUS_PATH)

            estrus_model = estrus_bundle["model"]

            estrus_features = list(estrus_bundle["features"])

            ESTRUS_THRESHOLD = float(estrus_bundle.get("threshold", ESTRUS_THRESHOLD))

            results["estrus"] = True

            logger.info("Loaded estrus model (%d features, threshold=%.2f)",

                        len(estrus_features), ESTRUS_THRESHOLD)

        except Exception as exc:

            logger.error("Failed to load estrus model: %s", exc)

            results["estrus"] = False

    else:

        logger.warning("Estrus model missing: %s", ESTRUS_PATH)

        results["estrus"] = False

    # 5. Lameness Model (Optional/Experimental)

    if LAMENESS_PATH.exists():

        try:

            lameness_bundle = joblib.load(LAMENESS_PATH)

            lameness_model = lameness_bundle["model"]

            lameness_features = list(lameness_bundle["features"])

            LAMENESS_THRESHOLD = float(lameness_bundle.get("threshold", LAMENESS_THRESHOLD))

            results["lameness"] = True

            logger.info("Loaded lameness model (%d features, threshold=%.2f)",

                        len(lameness_features), LAMENESS_THRESHOLD)

        except Exception as exc:

            logger.error("Failed to load lameness model: %s", exc)

            results["lameness"] = False

    else:

        logger.warning("Lameness model missing: %s", LAMENESS_PATH)

        results["lameness"] = False

    return results

# Initial load at import/startup

_load_status = load_all_models()

# ============================================================

# FASTAPI APPLICATION SETUP

# ============================================================

app = FastAPI(

    title="Smart Livestock Monitoring API",

    description=(

        "Production-grade FastAPI backend for cow behaviour classification, "

        "abnormal activity detection, rumination classification, experimental "

        "estrus/lameness screening, and ESP32 hardware sensor ingestion."

    ),

    version="2.0.0",

)

# CORS middleware for production domains and local development
ALLOWED_ORIGINS = [
    "https://gounandi.dpdns.org",
    "http://gounandi.dpdns.org",
    "https://gou-nandi.vercel.app",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"^https?://(gounandi\.dpdns\.org|gou-nandi\.vercel\.app|.*\.vercel\.app|localhost|127\.0\.0\.1|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Log malformed JSON or schema validation failures clearly before returning HTTP 422."""
    client_host = request.client.host if request.client else "unknown"
    safe_errors = jsonable_encoder(exc.errors())
    logger.warning(
        "Validation/JSON failure on %s %s from %s: %s",
        request.method,
        request.url.path,
        client_host,
        safe_errors,
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={
            "status": "error",
            "message": "Invalid JSON or schema validation failure.",
            "detail": safe_errors,
        },
    )




# ============================================================
# MULTI-FARMER AUTHENTICATION & DATA ISOLATION SCHEMAS
# ============================================================

class FarmerRegisterRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=128)
    email: str = Field(..., min_length=5, max_length=128)
    phone: str = Field(..., min_length=7, max_length=32)
    password: str = Field(..., min_length=6, max_length=128)
    confirm_password: str = Field(..., min_length=6, max_length=128)
    farm_name: str = Field(..., min_length=2, max_length=128)
    farm_location: str = Field(..., min_length=2, max_length=256)
    district: str = Field(default="Tumakuru", max_length=128)
    state: str = Field(default="Karnataka", max_length=128)
    number_of_cattle: int = Field(default=0, ge=0)

class FarmerLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=128)
    password: str = Field(..., min_length=1, max_length=128)

class FarmerProfileUpdateRequest(BaseModel):
    full_name: Optional[str] = Field(None, min_length=2, max_length=128)
    phone: Optional[str] = Field(None, min_length=7, max_length=32)
    farm_name: Optional[str] = Field(None, min_length=2, max_length=128)
    farm_location: Optional[str] = Field(None, min_length=2, max_length=256)
    district: Optional[str] = Field(None, max_length=128)
    state: Optional[str] = Field(None, max_length=128)

class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)
    confirm_password: str = Field(..., min_length=6, max_length=128)

class AddCowRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    tag: str = Field(..., min_length=1, max_length=64)
    breed: str = Field(default="Indigenous", max_length=64)
    weight_kg: float = Field(default=420.0, gt=0)
    deviceId: Optional[str] = Field(None, max_length=64)
    date_of_birth: Optional[str] = Field(default="2021-01-01")
    lactation_stage: str = Field(default="Mid-lactation", max_length=64)


def get_current_farmer_optional(authorization: Optional[str] = Header(None)) -> Optional[Dict[str, Any]]:
    """Extract authenticated farmer identity from verified JWT Bearer token if present."""
    if not authorization:
        return None
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format. Expected 'Bearer <token>'.",
        )
    token = parts[1]
    payload = decode_access_token(token)
    if not payload or not payload.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid, expired or untrusted authentication token.",
        )
    farmer_id = payload["sub"]
    db = get_db()
    farmer = db.get_farmer_profile(farmer_id)
    if not farmer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Farmer account associated with token was not found.",
        )
    farmer["is_authenticated"] = True
    return farmer


def require_current_farmer(farmer: Optional[Dict[str, Any]] = Depends(get_current_farmer_optional)) -> Dict[str, Any]:
    """Strict authentication dependency for endpoints requiring verified farmer login."""
    if not farmer or not farmer.get("is_authenticated"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required to access this resource.",
        )
    return farmer


def verify_cow_access(cow_id: str, farmer: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Verify that cattle record exists and belongs to the authenticated farmer's farm."""
    db = get_db()
    cow = db.get_cow(cow_id)
    if not cow:
        cow = next((c for c in COW_REGISTRY if c["id"] == cow_id or normalize_cow_id(c["id"]) == normalize_cow_id(cow_id)), None)
        if not cow:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Cattle '{cow_id}' was not found in the herd registry.",
            )
        cow = dict(cow)
        cow.setdefault("farmer_id", "FARM_001")

    if farmer is not None:
        authenticated_farmer_id = farmer.get("farmer_id")
        if cow.get("farmer_id") != authenticated_farmer_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: You do not have permission to view or manage cattle belonging to another farm.",
            )
    return cow

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")
    dist_assets = FRONTEND_DIR / "dist" / "assets"
    if dist_assets.exists():
        app.mount("/assets", StaticFiles(directory=str(dist_assets)), name="assets")

# ============================================================

# REQUEST SCHEMAS

# ============================================================

class SensorFeatures(BaseModel):

    model_config = ConfigDict(extra="forbid")

    features: Dict[str, float] = Field(

        ...,

        description="Feature values required by the selected model.",

    )

class RuminationSegment(BaseModel):

    model_config = ConfigDict(extra="forbid")

    readings: List[Dict[str, float]] = Field(

        ...,

        min_length=2,

        description=(

            "Sequence of sensor readings. Each reading must contain the "

            "sensor columns listed by the rumination model bundle."

        ),

    )

class ESPSensorPayload(BaseModel):

    model_config = ConfigDict(extra="forbid")

    cow_id: str = Field(

        ...,

        min_length=1,

        max_length=64,

        description="Unique identifier for the monitored animal, e.g., COW-001 or COW001.",

    )

    device_id: str = Field(

        ...,

        min_length=1,

        max_length=64,

        description="Hardware device identifier, e.g., ESP32_001.",

    )

    timestamp: str = Field(

        default="",

        description="ISO 8601 timestamp of observation, or empty string if NTP sync is pending.",

    )

    timestamp_valid: Optional[bool] = Field(

        default=None,

        description="True when microcontroller clock is NTP-synchronized; false when server fallback is used.",

    )

    timestamp_source: Optional[str] = Field(

        default=None,

        max_length=32,

        description="Clock source on collar: 'ntp', 'server_fallback', or 'uptime_fallback'.",

    )

    seq: Optional[int] = Field(

        default=None,

        ge=0,

        description="Optional monotonic packet sequence counter from ESP32.",

    )

    reading_id: Optional[str] = Field(

        default=None,

        max_length=64,

        description="Optional unique client-generated reading ID for idempotent retries.",

    )

    queued_age_ms: Optional[int] = Field(

        default=None,

        ge=0,

        le=86400000,

        description="Milliseconds elapsed between sensor acquisition and HTTP upload.",

    )

    sensors: Dict[str, float] = Field(

        ...,

        description=(

            "Raw sensor measurements from ESP32 collar sensors (accelerometer, "

            "gyroscope, magnetometer, temperature, etc.)."

        ),

    )

    @field_validator("timestamp")

    @classmethod

    def validate_iso_timestamp(cls, val: str) -> str:

        # If microcontroller hasn't synchronized NTP yet, gracefully fallback to server UTC timestamp
        if not val or not str(val).strip():
            return datetime.now(timezone.utc).isoformat()

        # Standardize 'Z' to '+00:00' for fromisoformat compatibility

        clean_val = str(val).strip().replace("Z", "+00:00")

        try:

            datetime.fromisoformat(clean_val)

        except ValueError as exc:

            # Allow ISO formats without timezone offset e.g. 2026-10-29T08:25:00
            try:
                datetime.strptime(clean_val, "%Y-%m-%dT%H:%M:%S")
            except Exception:
                raise ValueError(f"Invalid ISO 8601 timestamp: {val}") from exc

        return val

    @field_validator("sensors")

    @classmethod

    def validate_sensor_values(cls, sensors: Dict[str, float]) -> Dict[str, float]:

        if not sensors:

            raise ValueError("Sensors dictionary must not be empty.")

        for name, value in sensors.items():

            if isinstance(value, bool) or not isinstance(value, (int, float)):

                raise ValueError(f"Sensor '{name}' must have a numeric value.")

            if np.isnan(value) or np.isinf(value):

                raise ValueError(f"Sensor '{name}' contains non-finite value ({value}).")

            lower_name = name.lower()

            # Plausible physical sanity check for external DS18B20 temperature
            if "temp" in lower_name and (value < -20.0 or value > 80.0):

                raise ValueError(f"Temperature reading {value}C for '{name}' is outside physical sensor bounds (-20 to 80C).")

            # Sanity bounds for accelerometer (MPU-6050 supports up to ±16g; allow ±32g for m/s^2 edge cases)
            if "accel" in lower_name and abs(value) > 32.0:

                raise ValueError(f"Accelerometer reading {value} for '{name}' exceeds physical bounds (±32).")

            # Sanity bounds for gyroscope (MPU-6050 supports up to ±2000 deg/s)
            if "gyro" in lower_name and abs(value) > 4000.0:

                raise ValueError(f"Gyroscope reading {value} for '{name}' exceeds physical bounds (±4000).")

        return sensors

# ============================================================

# RESILIENT FEATURE VALIDATION & PREPARATION

# ============================================================

def prepare_feature_array(

    supplied: Dict[str, float],

    required: List[str],

) -> np.ndarray:

    """Validate and pack feature values into a 2D numpy array [1, N].

    Ensures zero reliance on blocked external C-extensions while strictly

    enforcing feature names, completeness, order, and finite numeric values.

    """

    required_set = set(required)

    supplied_set = set(supplied)

    missing = sorted(required_set - supplied_set)

    unexpected = sorted(supplied_set - required_set)

    if missing or unexpected:

        detail: Dict[str, Any] = {}

        if missing:

            detail["missing_features"] = missing

        if unexpected:

            detail["unexpected_features"] = unexpected

        raise HTTPException(

            status_code=422,

            detail=detail,

        )

    try:

        row_values = []

        for name in required:

            val = float(supplied[name])

            if not np.isfinite(val):

                raise HTTPException(

                    status_code=422,

                    detail=f"Feature '{name}' has non-finite value: {val}",

                )

            row_values.append(val)

        return np.asarray([row_values], dtype=np.float64)

    except HTTPException:

        raise

    except (TypeError, ValueError, KeyError) as exc:

        raise HTTPException(

            status_code=422,

            detail=f"Invalid feature values: {exc}",

        ) from exc

def predict_binary_bundle(

    bundle: Optional[Dict[str, Any]],

    model: Any,

    features: List[str],

    threshold: float,

    supplied: Dict[str, float],

    target_name: str,

    positive_label: str,

    validation_note: str,

) -> Dict[str, Any]:

    """Execute binary prediction using saved bundle, feature array, and threshold."""

    if bundle is None or model is None:

        raise HTTPException(

            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,

            detail=f"{target_name} model is unavailable on this server.",

        )

    X = prepare_feature_array(supplied, features)

    try:

        classes = list(getattr(model, "classes_", []))

        positive_index = next(

            (i for i, label in enumerate(classes) if str(label) == "1"),

            None,

        )

        probability: Optional[float] = None

        if hasattr(model, "predict_proba"):

            probabilities = model.predict_proba(X)[0]

            if positive_index is None:

                raise HTTPException(

                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

                    detail=f"{target_name} model has no positive class '1'.",

                )

            probability = float(probabilities[positive_index])

            prediction = int(probability >= threshold)

        else:

            prediction = int(model.predict(X)[0])

        return {

            "prediction": prediction,

            "label": positive_label if prediction == 1 else f"No {target_name.lower()} flag",

            "target": target_name,

            "model": "Random Forest",

            "probability_positive": round(probability, 4) if probability is not None else None,

            "decision_threshold": threshold,

            "input_feature_count": len(features),

            "interpretation": validation_note,

        }

    except HTTPException:

        raise

    except (ValueError, TypeError, IndexError) as exc:

        logger.error("%s prediction failed: %s", target_name, exc)

        raise HTTPException(

            status_code=422,

            detail=f"{target_name} prediction failed: {exc}",

        ) from exc

# ============================================================

# RUMINATION SENSOR AGGREGATION

# ============================================================

def aggregate_rumination_readings(

    readings: List[Dict[str, float]],

) -> np.ndarray:

    """Aggregate raw temporal readings into statistical feature vector.

    Calculates: mean, std, min, max, median, range, abs_diff_mean, diff_std

    for all expected sensor columns.

    """

    if rumination_bundle is None or rumination_binary_model is None:

        raise HTTPException(

            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,

            detail="Rumination model is unavailable. Restore its model bundle.",

        )

    expected = set(rumination_sensor_columns)

    column_arrays: Dict[str, List[float]] = {col: [] for col in rumination_sensor_columns}

    for index, reading in enumerate(readings):

        missing = sorted(expected - set(reading))

        unexpected = sorted(set(reading) - expected)

        if missing or unexpected:

            detail: Dict[str, Any] = {"reading_index": index}

            if missing:

                detail["missing_sensor_columns"] = missing

            if unexpected:

                detail["unexpected_sensor_columns"] = unexpected

            raise HTTPException(

                status_code=422,

                detail=detail,

            )

        for col in rumination_sensor_columns:

            try:

                val = float(reading[col])

            except (TypeError, ValueError) as exc:

                raise HTTPException(

                    status_code=422,

                    detail=f"Invalid value for column '{col}' in reading index {index}.",

                ) from exc

            if not np.isfinite(val):

                raise HTTPException(

                    status_code=422,

                    detail=f"Non-finite value for '{col}' in reading index {index}.",

                )

            column_arrays[col].append(val)

    # Compute statistical features across time dimension

    feature_dict: Dict[str, float] = {}

    for col in rumination_sensor_columns:

        arr = np.asarray(column_arrays[col], dtype=np.float64)

        diff = np.diff(arr)

        feature_dict[f"{col}__mean"] = float(np.mean(arr))

        feature_dict[f"{col}__std"] = float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0

        feature_dict[f"{col}__min"] = float(np.min(arr))

        feature_dict[f"{col}__max"] = float(np.max(arr))

        feature_dict[f"{col}__median"] = float(np.median(arr))

        feature_dict[f"{col}__range"] = float(np.max(arr) - np.min(arr))

        feature_dict[f"{col}__abs_diff_mean"] = float(np.mean(np.abs(diff))) if len(diff) > 0 else 0.0

        feature_dict[f"{col}__diff_std"] = float(np.std(diff, ddof=1)) if len(diff) > 1 else 0.0

    try:

        row_vals = [feature_dict[fname] for fname in rumination_features]

        return np.asarray([row_vals], dtype=np.float64)

    except KeyError as exc:

        raise HTTPException(

            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

            detail=f"Rumination feature configuration is inconsistent: {exc}",

        ) from exc

# ============================================================

# API ENDPOINTS

# ============================================================

@app.get("/")
def home(request: Request) -> Any:
    """Root endpoint exposing API status, endpoints, and project metadata."""
    accept = request.headers.get("accept", "")
    if accept.startswith("text/html"):
        dist_file = FRONTEND_DIR / "dist" / "index.html"
        index_file = dist_file if dist_file.exists() else FRONTEND_DIR / "pages" / "index.html"
        if not index_file.exists():
            index_file = FRONTEND_DIR / "index.html"
        if index_file.exists():
            return FileResponse(str(index_file))
    return {

        "project": "Smart Livestock Monitoring System",

        "status": "running",

        "documentation": "/docs",

        "dashboard": "/dashboard",

        "endpoints": [

            "GET  /dashboard",

            "GET  /health",

            "GET  /status",

            "GET  /ai/status",

            "GET  /ai/latest",

            "GET  /ai/history",

            "GET  /ai/behaviour",

            "GET  /ai/anomalies",

            "POST /predict/behaviour",

            "POST /detect/anomaly",

            "POST /predict/rumination",

            "POST /predict/estrus",

            "POST /predict/lameness",

            "POST /sensor-data",

            "POST /sensor-data/batch",

            "GET  /sensor-data/latest",

            "GET  /sensor-data/recent",

            "GET  /sensor-data/window-features",

        ],

        "hardware_integration": {

            "supported_device": "ESP32",

            "target_animal": "Lakshmi (COW-001)",

            "ingestion_endpoint": "POST /sensor-data",

        },

    }

@app.get("/health")
def health() -> Dict[str, Any]:
    """Health check distinguishing API availability, database availability, and model readiness."""
    db_health = get_db().check_database_health()
    ai = get_ai_service()
    ai.ensure_models_loaded()
    live_beh_loaded = ai.behaviour_pipeline is not None
    live_anom_loaded = ai.anomaly_pipeline is not None
    live_rum_loaded = ai.rumination_pipeline is not None
    live_estrus_loaded = ai.estrus_pipeline is not None
    live_lameness_loaded = ai.lameness_pipeline is not None

    beh_loaded = (behaviour_model is not None) and live_beh_loaded
    anom_loaded = (anomaly_model is not None) and live_anom_loaded
    rum_loaded = (rumination_bundle is not None) and live_rum_loaded
    estrus_loaded = (estrus_bundle is not None) and live_estrus_loaded
    lameness_loaded = (lameness_bundle is not None) and live_lameness_loaded

    required_ready = beh_loaded and anom_loaded
    all_ready = (
        required_ready
        and db_health["available"]
        and rum_loaded
        and estrus_loaded
        and lameness_loaded
    )
    health_status = "ready" if all_ready else ("degraded" if (required_ready and db_health["available"]) else "unhealthy")

    return {
        "status": "ok",
        "readiness": health_status,
        "api_online": True,
        "database_available": db_health["available"],
        "database_status": db_health["status"],
        "database_readings_count": db_health["readings_count"],
        "database_latest_received_at": db_health["latest_received_at"],
        "database_error": db_health["error"],
        "server_time_utc": datetime.now(timezone.utc).isoformat(),
        "models_ready": required_ready,
        "behaviour_model_loaded": beh_loaded,
        "anomaly_model_loaded": anom_loaded,
        "rumination_model_loaded": rum_loaded,
        "estrus_model_loaded": estrus_loaded,
        "lameness_model_loaded": lameness_loaded,
        "live_ai_models": {
            "behaviour": live_beh_loaded,
            "anomaly": live_anom_loaded,
            "rumination": live_rum_loaded,
            "estrus": live_estrus_loaded,
            "lameness": live_lameness_loaded,
        },
        "model_load_errors": dict(ai._model_load_errors),
        "behaviour_feature_count": len(behaviour_features),
        "anomaly_feature_count": len(anomaly_features),
        "rumination_feature_count": len(rumination_features),
        "rumination_sensor_column_count": len(rumination_sensor_columns),
        "estrus_feature_count": len(estrus_features),
        "lameness_feature_count": len(lameness_features),
        "estrus_threshold": ESTRUS_THRESHOLD,
        "lameness_threshold": LAMENESS_THRESHOLD,
        "rumination_threshold": RUMINATION_THRESHOLD,
        "hardware_readings_received": len(_sensor_readings_buffer),
    }

@app.get("/status")

def monitoring_status() -> Dict[str, Any]:

    """Return consolidated monitoring status and hardware connectivity."""

    status_data: Dict[str, Any] = {}

    if STATUS_PATH.exists():

        try:

            with STATUS_PATH.open("r", encoding="utf-8") as f:

                status_data = json.load(f)

        except Exception as exc:

            logger.warning("Could not parse status file: %s", exc)

    # Attach live runtime diagnostics and hardware telemetry state

    stale_thresh = float(os.environ.get("GOUNANDI_STALE_THRESHOLD_SEC", "15.0"))
    offline_thresh = float(os.environ.get("GOUNANDI_OFFLINE_THRESHOLD_SEC", "45.0"))

    status_data["api_runtime"] = {

        "server_status": "online",

        "timestamp_utc": datetime.now(timezone.utc).isoformat(),

        "hardware_connection": (
            "receiving_data" if (
                _latest_sensor_reading is not None and (
                    datetime.now(timezone.utc) - datetime.fromisoformat(
                        _latest_sensor_reading.get("received_at", datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
                    )
                ).total_seconds() <= offline_thresh
            ) else ("offline" if _latest_sensor_reading is not None else "waiting_for_sensor_data")
        ),
        "hardware_status": (
            "online" if (
                _latest_sensor_reading is not None and (
                    datetime.now(timezone.utc) - datetime.fromisoformat(
                        _latest_sensor_reading.get("received_at", datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
                    )
                ).total_seconds() <= stale_thresh
            ) else ("stale" if (
                _latest_sensor_reading is not None and (
                    datetime.now(timezone.utc) - datetime.fromisoformat(
                        _latest_sensor_reading.get("received_at", datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
                    )
                ).total_seconds() <= offline_thresh
            ) else ("offline" if _latest_sensor_reading is not None else "waiting_for_sensor_data"))
        ),
        "seconds_since_last_reading": (
            round(max(0.0, (
                datetime.now(timezone.utc) - datetime.fromisoformat(
                    _latest_sensor_reading.get("received_at", datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
                )
            ).total_seconds()), 2)
            if _latest_sensor_reading and _latest_sensor_reading.get("received_at") else None
        ),
        "is_stale": (
            (
                datetime.now(timezone.utc) - datetime.fromisoformat(
                    _latest_sensor_reading.get("received_at", datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
                )
            ).total_seconds() > stale_thresh
            if _latest_sensor_reading and _latest_sensor_reading.get("received_at") else False
        ),

        "latest_sensor_timestamp": (

            _latest_sensor_reading.get("timestamp") if _latest_sensor_reading else None

        ),

        "buffered_readings_count": len(_sensor_readings_buffer),

        "models_loaded": (lambda _ai: {
            "behaviour": (behaviour_model is not None) and (_ai.behaviour_pipeline is not None),
            "anomaly": (anomaly_model is not None) and (_ai.anomaly_pipeline is not None),
            "rumination": (rumination_bundle is not None) and (_ai.rumination_pipeline is not None),
            "estrus": (estrus_bundle is not None) and (_ai.estrus_pipeline is not None),
            "lameness": (lameness_bundle is not None) and (_ai.lameness_pipeline is not None),
        })(get_ai_service()),

    }

    return status_data

@app.post("/predict/behaviour")

def predict_behaviour(request: SensorFeatures) -> Dict[str, Any]:

    """Predict cow behaviour class from sensor features."""

    if behaviour_model is None:

        raise HTTPException(

            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,

            detail="Behaviour model is unavailable on this server.",

        )

    X = prepare_feature_array(request.features, behaviour_features)

    try:

        prediction = behaviour_model.predict(X)[0]

        result: Dict[str, Any] = {

            "predicted_behaviour": str(prediction),

            "model": "Random Forest",

            "input_feature_count": len(behaviour_features),

            "interpretation": (

                "Predicted behaviour class from supplied sensor features. "

                "This is not a veterinary diagnosis."

            ),

        }

        if hasattr(behaviour_model, "predict_proba"):

            probabilities = behaviour_model.predict_proba(X)[0]

            result["class_probabilities"] = {

                str(label): round(float(prob), 4)

                for label, prob in zip(behaviour_model.classes_, probabilities)

            }

        return result

    except (ValueError, TypeError) as exc:

        logger.error("Behaviour inference error: %s", exc)

        raise HTTPException(

            status_code=422,

            detail=f"Behaviour prediction failed: {exc}",

        ) from exc

@app.post("/detect/anomaly")

def detect_anomaly(request: SensorFeatures) -> Dict[str, Any]:

    """Detect abnormal activity from sensor features."""

    if anomaly_model is None:

        raise HTTPException(

            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,

            detail="Anomaly detection model is unavailable on this server.",

        )

    X = prepare_feature_array(request.features, anomaly_features)

    try:

        prediction = int(anomaly_model.predict(X)[0])

        score = float(anomaly_model.decision_function(X)[0])

        is_anomaly = (prediction == -1)

        interpretation = (

            "Unusual sensor pattern detected. Review the observation and "

            "its context. This does not prove illness."

            if is_anomaly

            else

            "Not flagged as unusual relative to the model reference data. "

            "This does not guarantee the animal is healthy."

        )

        return {

            "anomaly_detected": is_anomaly,

            "model": "Isolation Forest",

            "input_feature_count": len(anomaly_features),

            "decision_score": round(score, 6),

            "interpretation": interpretation,

        }

    except (ValueError, TypeError) as exc:

        logger.error("Anomaly detection error: %s", exc)

        raise HTTPException(

            status_code=422,

            detail=f"Anomaly detection failed: {exc}",

        ) from exc

@app.post("/predict/rumination")

def predict_rumination(request: RuminationSegment) -> Dict[str, Any]:

    """Predict rumination occurrence and behaviour from raw sensor sequence."""

    X = aggregate_rumination_readings(request.readings)

    try:

        probabilities = None

        rumination_probability = None

        if hasattr(rumination_binary_model, "predict_proba"):

            probabilities = rumination_binary_model.predict_proba(X)[0]

            class_indices = {

                int(label): index

                for index, label in enumerate(rumination_binary_model.classes_)

            }

            if 1 not in class_indices:

                raise HTTPException(

                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,

                    detail="Rumination model lacks positive class index '1'.",

                )

            rumination_probability = float(probabilities[class_indices[1]])

            binary_prediction = int(rumination_probability >= RUMINATION_THRESHOLD)

        else:

            binary_prediction = int(rumination_binary_model.predict(X)[0])

        binary_classes = rumination_bundle.get("binary_classes", {}) if rumination_bundle else {}

        binary_label = binary_classes.get(binary_prediction, str(binary_prediction))

        multiclass_prediction = str(rumination_multiclass_model.predict(X)[0])

        result: Dict[str, Any] = {

            "rumination_detected": binary_prediction == 1,

            "rumination_class": binary_label,

            "predicted_behaviour": multiclass_prediction,

            "model": "Random Forest",

            "input_reading_count": len(request.readings),

            "aggregated_feature_count": len(rumination_features),

            "interpretation": (

                "Classification of the supplied sensor segment. "

                "This research prototype is not a veterinary diagnosis."

            ),

            "validation_note": (

                "Evaluated using a random segment-level holdout from a public "

                "dataset; not validated on animal-held-out or real-farm data."

            ),

        }

        if probabilities is not None:

            result["rumination_probabilities"] = {

                binary_classes.get(int(label), str(label)): round(float(prob), 4)

                for label, prob in zip(rumination_binary_model.classes_, probabilities)

            }

            result["rumination_threshold"] = RUMINATION_THRESHOLD

            result["rumination_probability"] = round(rumination_probability, 4)

        if hasattr(rumination_multiclass_model, "predict_proba"):

            behaviour_probabilities = rumination_multiclass_model.predict_proba(X)[0]

            result["behaviour_probabilities"] = {

                str(label): round(float(prob), 4)

                for label, prob in zip(

                    rumination_multiclass_model.classes_,

                    behaviour_probabilities,

                )

            }

        return result

    except HTTPException:

        raise

    except (ValueError, TypeError) as exc:

        logger.error("Rumination prediction error: %s", exc)

        raise HTTPException(

            status_code=422,

            detail=f"Rumination prediction failed: {exc}",

        ) from exc

@app.post("/predict/estrus")

def predict_estrus(request: SensorFeatures) -> Dict[str, Any]:

    """Experimental daily-summary prediction of estrus / heat activity."""

    return predict_binary_bundle(

        bundle=estrus_bundle,

        model=estrus_model,

        features=estrus_features,

        threshold=ESTRUS_THRESHOLD,

        supplied=request.features,

        target_name="Estrus",

        positive_label="Possible estrus/heat",

        validation_note=(

            "Experimental daily-summary prediction. It is a screening signal, "

            "not confirmation of heat or a veterinary diagnosis. Features must "

            "be calculated using the same definitions and time windows as training."

        ),

    )

@app.post("/predict/lameness")

def predict_lameness(request: SensorFeatures) -> Dict[str, Any]:

    """Experimental daily-summary prediction of lameness risk."""

    return predict_binary_bundle(

        bundle=lameness_bundle,

        model=lameness_model,

        features=lameness_features,

        threshold=LAMENESS_THRESHOLD,

        supplied=request.features,

        target_name="Lameness",

        positive_label="Possible lameness",

        validation_note=(

            "Experimental daily-summary prediction only; not a veterinary "

            "diagnosis. The current saved evaluation detected no positive "

            "lameness cases at its 0.5 threshold, so this endpoint must not be "

            "relied on to rule lameness in or out."

        ),

    )

# ============================================================

# ESP32 HARDWARE SENSOR INGESTION ENDPOINT

# ============================================================

def calculate_live_window_features(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Calculate descriptive movement features from buffered ESP32 readings.

    These summaries are not behaviour classifications. Only pass them to a
    saved model after confirming that its training features and units match.
    """
    required = ("accel_x", "accel_y", "accel_z", "gyro_x", "gyro_y", "gyro_z")
    acceleration_magnitudes: List[float] = []
    gyroscope_magnitudes: List[float] = []

    for record in records:
        sensors = record.get("sensors", {})
        if any(name not in sensors for name in required):
            continue
        try:
            ax, ay, az = (float(sensors[name]) for name in required[:3])
            gx, gy, gz = (float(sensors[name]) for name in required[3:])
        except (TypeError, ValueError):
            continue

        values = (ax, ay, az, gx, gy, gz)
        if not all(np.isfinite(value) for value in values):
            continue

        acceleration_magnitudes.append(float(np.sqrt(ax * ax + ay * ay + az * az)))
        gyroscope_magnitudes.append(float(np.sqrt(gx * gx + gy * gy + gz * gz)))

    if not acceleration_magnitudes:
        return {
            "reading_count": 0,
            "message": "No valid readings with all six accelerometer and gyroscope fields were found.",
        }

    acceleration = np.asarray(acceleration_magnitudes, dtype=np.float64)
    gyroscope = np.asarray(gyroscope_magnitudes, dtype=np.float64)
    return {
        "reading_count": int(len(acceleration)),
        "acceleration_magnitude_mean_g": round(float(np.mean(acceleration)), 4),
        "acceleration_magnitude_min_g": round(float(np.min(acceleration)), 4),
        "acceleration_magnitude_max_g": round(float(np.max(acceleration)), 4),
        "acceleration_magnitude_std_g": round(float(np.std(acceleration)), 4),
        "dynamic_acceleration_mean_g": round(float(np.mean(np.abs(acceleration - 1.0))), 4),
        "gyroscope_magnitude_mean_dps": round(float(np.mean(gyroscope)), 4),
        "gyroscope_magnitude_min_dps": round(float(np.min(gyroscope)), 4),
        "gyroscope_magnitude_max_dps": round(float(np.max(gyroscope)), 4),
        "gyroscope_magnitude_std_dps": round(float(np.std(gyroscope)), 4),
        "interpretation": (
            "Descriptive sensor statistics only. These values do not by themselves "
            "identify a specific cow behaviour or diagnose illness."
        ),
    }


@app.get("/sensor-data/latest")
@app.get("/telemetry/latest")
def latest_sensor_data(
    cow_id: Optional[str] = Query(default=None, min_length=1, max_length=64),
) -> Dict[str, Any]:
    """Return the latest ESP32 reading, querying in-memory buffer with persistent SQLite fallback."""
    target_norm = normalize_cow_id(cow_id) if cow_id else None
    ai = get_ai_service()
    db = get_db()
    latest = None

    if target_norm:
        latest = ai._cow_latest_reading.get(cow_id) or ai._cow_latest_reading.get(target_norm)
        if not latest:
            for rec in reversed(_sensor_readings_buffer):
                if rec.get("cow_id") == cow_id or normalize_cow_id(rec.get("cow_id")) == target_norm:
                    latest = rec
                    break
        if not latest:
            latest = db.get_latest_sensor_reading(cow_id=target_norm)
        if latest is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No ESP32 sensor readings have been received for cow {cow_id}.",
            )
        return {"status": "success", "cow_id": cow_id, "reading": latest}

    if _latest_sensor_reading is not None:
        latest = _latest_sensor_reading
    else:
        latest = db.get_latest_sensor_reading()

    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No ESP32 sensor readings have been received.",
        )
    return {"status": "success", "reading": latest}


@app.get("/sensor-data/recent")
@app.get("/telemetry/recent")
def recent_sensor_data(
    limit: int = Query(default=20, ge=1, le=500),
    cow_id: Optional[str] = Query(default=None, min_length=1, max_length=64),
) -> Dict[str, Any]:
    """Return recent sensor readings, querying persistent database with in-memory buffer fallback."""
    db = get_db()
    target_norm = normalize_cow_id(cow_id) if cow_id else None

    # 1. Query persistent SQLite database first
    db_readings = db.get_recent_sensor_readings(cow_id=target_norm, limit=limit)
    if db_readings:
        return {
            "status": "success",
            "count": len(db_readings),
            "limit": limit,
            "cow_id_filter": cow_id,
            "readings": db_readings,
            "source": "database",
        }

    # 2. Fallback to in-memory buffer if database is empty
    records = _sensor_readings_buffer
    if target_norm is not None:
        matched = [
            record for record in records
            if record.get("cow_id") == cow_id or normalize_cow_id(record.get("cow_id")) == target_norm
        ]
        records = matched
    selected = records[-limit:]
    return {
        "status": "success",
        "count": len(selected),
        "limit": limit,
        "cow_id_filter": cow_id,
        "readings": selected,
        "source": "in_memory_buffer",
    }


@app.get("/sensor-data/window-features")
def live_sensor_window_features(
    window_size: int = Query(default=20, ge=2, le=500),
    cow_id: Optional[str] = Query(default=None, min_length=1, max_length=64),
) -> Dict[str, Any]:
    """Calculate descriptive features from the most recent buffered sensor window."""
    records = _sensor_readings_buffer
    if cow_id is not None:
        target_norm = normalize_cow_id(cow_id)
        matched = [
            record for record in records
            if record.get("cow_id") == cow_id or normalize_cow_id(record.get("cow_id")) == target_norm
        ]
        records = matched
    if not records:
        db = get_db()
        records = db.get_recent_sensor_readings(cow_id=cow_id, limit=window_size)
    selected = records[-window_size:]
    if not selected:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No buffered sensor readings are available for the requested filter.",
        )
    return {
        "status": "success",
        "cow_id_filter": cow_id,
        "requested_window_size": window_size,
        "features": calculate_live_window_features(selected),
    }


def _ingest_single_sensor_reading(
    payload: ESPSensorPayload,
    relay_cloud: bool = True,
    hdr_reading_id: Optional[str] = None,
    hdr_queued_age_ms: Optional[str] = None,
    hdr_ts_valid: Optional[str] = None,
    hdr_ts_source: Optional[str] = None,
    hdr_seq: Optional[str] = None,
    evaluate_alerts: bool = True,
) -> Tuple[Dict[str, Any], int]:
    """Core validated sensor ingestion pipeline shared by single and batch endpoints."""
    global _latest_sensor_reading, _sensor_readings_buffer

    received_dt = datetime.now(timezone.utc)
    received_time = received_dt.isoformat()

    db = get_db()
    raw_cow = (payload.cow_id or "").strip()
    norm_cow = normalize_cow_id(raw_cow) if raw_cow else None
    dev_map = db.get_device_mapping(payload.device_id) if payload.device_id else None

    if dev_map and dev_map.get("cow_id") and (not norm_cow or norm_cow == "COW-001"):
        target_cow_id = dev_map["cow_id"]
        farmer_id = dev_map.get("farmer_id")
    elif norm_cow:
        target_cow_id = norm_cow
        cow_record = db.get_cow(target_cow_id)
        farmer_id = cow_record.get("farmer_id") if cow_record else (dev_map.get("farmer_id") if dev_map else None)
    else:
        target_cow_id = "COW-001"
        farmer_id = None

    if payload.timestamp_valid is not None:
        ts_valid = payload.timestamp_valid
    elif hdr_ts_valid is not None:
        ts_valid = hdr_ts_valid.strip().lower() in ("1", "true", "yes")
    else:
        ts_valid = True

    ts_source = payload.timestamp_source or hdr_ts_source or ("ntp" if ts_valid else "monotonic_uptime")
    seq_val = payload.seq if payload.seq is not None else (int(hdr_seq) if hdr_seq and hdr_seq.isdigit() else None)
    reading_id = payload.reading_id or (hdr_reading_id.strip() if hdr_reading_id and hdr_reading_id.strip() else None)

    queued_age_ms = payload.queued_age_ms if payload.queued_age_ms is not None else (
        int(hdr_queued_age_ms) if hdr_queued_age_ms and hdr_queued_age_ms.isdigit() else 0
    )
    queued_age_ms = max(0, min(86400000, queued_age_ms))
    collected_dt = received_dt - timedelta(milliseconds=queued_age_ms)
    collected_at = collected_dt.isoformat()

    effective_timestamp = payload.timestamp if ts_valid else collected_at

    record = {
        "received_at": received_time,
        "collected_at": collected_at,
        "reading_id": reading_id,
        "cow_id": target_cow_id,
        "device_id": payload.device_id,
        "farmer_id": farmer_id,
        "timestamp": effective_timestamp,
        "device_timestamp": payload.timestamp,
        "timestamp_valid": ts_valid,
        "timestamp_source": ts_source,
        "queued_age_ms": queued_age_ms,
        "seq": seq_val,
        "sensors": payload.sensors,
        "sensor_count": len(payload.sensors),
    }

    # 1. Persist reading to SQLite database FIRST with reading_id idempotency
    try:
        db_res = db.insert_sensor_reading_idempotent(
            cow_id=target_cow_id,
            device_id=payload.device_id,
            farmer_id=farmer_id,
            timestamp=effective_timestamp,
            received_at=received_time,
            sensors=payload.sensors,
            reading_id=reading_id,
            collected_at=collected_at,
            timestamp_valid=ts_valid,
            timestamp_source=ts_source,
            queued_age_ms=queued_age_ms,
        )
    except Exception as db_exc:
        logger.error(
            "Database persistence failed for cow=%s device=%s reading_id=%s: %s",
            target_cow_id,
            payload.device_id,
            reading_id,
            db_exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Database storage failure: sensor reading could not be persisted ({db_exc}).",
        ) from db_exc

    db_row_id = db_res["id"]
    is_duplicate = bool(db_res.get("duplicate"))
    if is_duplicate:
        logger.info(
            "Idempotent retry ignored row=%s cow=%s device=%s reading_id=%s",
            db_row_id,
            target_cow_id,
            payload.device_id,
            reading_id,
        )
        return {
            "status": "success",
            "message": "Duplicate reading already recorded (idempotent retry).",
            "duplicate_ignored": True,
            "db_row_id": db_row_id,
            "reading_id": reading_id,
            "cow_id": target_cow_id,
            "device_id": payload.device_id,
            "collected_at": collected_at,
            "received_at": received_time,
            "timestamp_valid": ts_valid,
            "sensor_count": len(payload.sensors),
        }, status.HTTP_200_OK

    # 2. Store reading in memory buffer (only overwrite _latest_sensor_reading if not older than current)
    record["id"] = db_row_id
    should_update_latest = _latest_sensor_reading is None
    if not should_update_latest:
        try:
            prev_dt = datetime.fromisoformat(
                str(_latest_sensor_reading.get("collected_at") or _latest_sensor_reading.get("received_at")).replace("Z", "+00:00")
            )
            should_update_latest = collected_dt >= prev_dt
        except Exception:
            should_update_latest = True
    if should_update_latest:
        _latest_sensor_reading = record
    _sensor_readings_buffer.append(record)
    if len(_sensor_readings_buffer) > MAX_SENSOR_BUFFER_SIZE:
        _sensor_readings_buffer.pop(0)

    # 3. Persist reading to append-only JSONL audit log (non-fatal)
    try:
        OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
        with SENSOR_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as exc:
        logger.warning("Failed to append sensor reading to JSONL log: %s", exc)

    # 4. Ingest into real-time AI service buffer and immediately evaluate alerts (isolated so AI errors never break ingestion)
    try:
        ai_svc = get_ai_service()
        ai_svc.ingest_reading(record)
        if evaluate_alerts:
            ai_svc.evaluate_cow_alerts(target_cow_id)
    except Exception as ai_exc:
        logger.warning("AI buffer ingestion error for cow=%s (DB row %s saved): %s",
                       target_cow_id, db_row_id, ai_exc)

    # 5. Mirror to cloud if running locally and cloud relay is enabled
    if relay_cloud and not IS_RENDER and ENABLE_CLOUD_FORWARD:
        threading.Thread(
            target=_relay_reading_to_cloud,
            args=({
                "cow_id": target_cow_id,
                "device_id": payload.device_id,
                "timestamp": effective_timestamp,
                "sensors": payload.sensors,
            },),
            daemon=True,
        ).start()

    logger.info(
        "Ingested ESP32 packet row=%s id=%s cow=%s (raw=%s) device=%s seq=%s age=%dms sensors=%d ts_valid=%s(%s)",
        db_row_id,
        reading_id or "-",
        target_cow_id,
        payload.cow_id,
        payload.device_id,
        seq_val,
        queued_age_ms,
        len(payload.sensors),
        ts_valid,
        ts_source,
    )

    return {
        "status": "success",
        "message": "Sensor reading recorded and persisted successfully.",
        "duplicate_ignored": False,
        "db_row_id": db_row_id,
        "reading_id": reading_id,
        "cow_id": target_cow_id,
        "raw_cow_id": payload.cow_id,
        "device_id": payload.device_id,
        "collected_at": collected_at,
        "received_at": received_time,
        "queued_age_ms": queued_age_ms,
        "timestamp_valid": ts_valid,
        "sensor_count": len(payload.sensors),
    }, status.HTTP_201_CREATED


@app.post("/sensor-data", status_code=status.HTTP_201_CREATED)
def ingest_sensor_data(
    payload: ESPSensorPayload,
    response: Response,
    relay_cloud: bool = True,
    x_reading_id: Optional[str] = Header(default=None),
    x_queued_age_ms: Optional[str] = Header(default=None),
    x_timestamp_valid: Optional[str] = Header(default=None),
    x_timestamp_source: Optional[str] = Header(default=None),
    x_device_seq: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Ingest genuine sensor readings from ESP32 collar hardware with idempotency support."""
    body, code = _ingest_single_sensor_reading(
        payload=payload,
        relay_cloud=relay_cloud,
        hdr_reading_id=x_reading_id if isinstance(x_reading_id, str) else None,
        hdr_queued_age_ms=x_queued_age_ms if isinstance(x_queued_age_ms, str) else None,
        hdr_ts_valid=x_timestamp_valid if isinstance(x_timestamp_valid, str) else None,
        hdr_ts_source=x_timestamp_source if isinstance(x_timestamp_source, str) else None,
        hdr_seq=x_device_seq if isinstance(x_device_seq, str) else None,
    )
    response.status_code = code
    return body


# ============================================================
# WEB DASHBOARD & ADVANCED AI INFERENCE ENDPOINTS
# ============================================================

@app.get("/dashboard/api/live")
def dashboard_api_live(
    cow_id: Optional[str] = Query(default=None, min_length=1, max_length=64),
    farmer: Optional[Dict[str, Any]] = Depends(get_current_farmer_optional),
) -> Dict[str, Any]:
    """Consolidated real-time state for dashboard with strict multi-farmer access control."""
    ai = get_ai_service()
    db = get_db()

    if farmer is not None:
        if cow_id:
            # Verify authenticated farmer actually owns this requested cow (returns 403/404 otherwise)
            cow_meta = verify_cow_access(cow_id, farmer)
            target_cow = cow_meta.get("cow_id") or cow_meta.get("id") or cow_id
        else:
            farmer_cows = db.get_farmer_cows(farmer["farmer_id"])
            target_cow = farmer_cows[0]["cow_id"] if farmer_cows else "COW-001"
    else:
        target_cow = cow_id or "COW-001"

    norm_cow = normalize_cow_id(target_cow)
    return ai.get_live_dashboard_payload(cow_id=norm_cow)


@app.get("/dashboard")
def dashboard() -> FileResponse:
    """Serve the interactive real-time web dashboard."""
    index_file = FRONTEND_DIR / "pages" / "index.html"
    if not index_file.exists():
        index_file = FRONTEND_DIR / "dist" / "index.html"
    if not index_file.exists():
        index_file = FRONTEND_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dashboard index.html not found.",
        )
    return FileResponse(str(index_file))


@app.get("/app")
def react_app() -> FileResponse:
    """Serve the SmartLivestock Dairy Farm React 18 / TypeScript application."""
    dist_file = FRONTEND_DIR / "dist" / "index.html"
    index_file = dist_file if dist_file.exists() else FRONTEND_DIR / "index.html"
    if not index_file.exists():
        index_file = FRONTEND_DIR / "pages" / "index.html"
    return FileResponse(str(index_file))


@app.post("/sensor-data/batch", status_code=status.HTTP_201_CREATED)
def ingest_sensor_data_batch(payloads: List[ESPSensorPayload]) -> Dict[str, Any]:
    """Ingest a batch of high-frequency sensor readings from ESP32 collar hardware."""
    if not payloads:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Batch readings list cannot be empty.",
        )
    count = 0
    touched_cows = set()
    for item in payloads:
        _ingest_single_sensor_reading(item, relay_cloud=False, evaluate_alerts=False)
        touched_cows.add(normalize_cow_id(item.cow_id))
        count += 1

    try:
        ai_svc = get_ai_service()
        for cid in touched_cows:
            ai_svc.evaluate_cow_alerts(cid, min_interval_sec=0.0)
    except Exception as batch_ai_exc:
        logger.warning("Post-batch AI alert evaluation failed: %s", batch_ai_exc)

    if not IS_RENDER and ENABLE_CLOUD_FORWARD:
        threading.Thread(
            target=_relay_batch_to_cloud,
            args=([
                {
                    "cow_id": p.cow_id,
                    "device_id": p.device_id,
                    "timestamp": p.timestamp,
                    "sensors": p.sensors,
                }
                for p in payloads
            ],),
            daemon=True,
        ).start()

    return {
        "status": "success",
        "message": f"Successfully ingested {count} sensor readings.",
        "count": count,
    }


@app.get("/ai/status")
def ai_status() -> Dict[str, Any]:
    """Return operational readiness and model diagnostics of the real-time AI layer."""
    ai = get_ai_service()
    ai.ensure_models_loaded()
    return {
        "status": "online",
        "behaviour_model": {
            "version": ai.behaviour_model_version,
            "loaded": ai.behaviour_pipeline is not None,
            "error": ai._model_load_errors.get("behaviour"),
            "classes": ai.behaviour_classes,
            "input_features": 72,
            "sensor_channels": ["accel_x", "accel_y", "accel_z", "gyro_x", "gyro_y", "gyro_z"],
        },
        "anomaly_model": {
            "version": ai.anomaly_model_version,
            "loaded": ai.anomaly_pipeline is not None,
            "input_features": 72,
        },
        "rumination_model": {
            "version": ai.rumination_model_version,
            "loaded": ai.rumination_pipeline is not None,
            "input_features": 72,
            "decision_threshold": ai.rumination_threshold,
        },
        "estrus_model": {
            "version": ai.estrus_model_version,
            "loaded": ai.estrus_pipeline is not None,
            "threshold": ai.estrus_threshold,
        },
        "lameness_model": {
            "version": ai.lameness_model_version,
            "loaded": ai.lameness_pipeline is not None,
            "threshold": ai.lameness_threshold,
        },
        "active_cows": ai.get_active_cows(),
        "min_window_samples": ai.min_window_samples,
    }


@app.get("/ai/latest")
def ai_latest(
    cow_id: str = Query(default="COW-001", min_length=1, max_length=64),
    window_size: int = Query(default=20, ge=10, le=200),
) -> Dict[str, Any]:
    """Run real-time inference on the latest rolling window for the specified cow."""
    ai = get_ai_service()
    return ai.run_inference_for_cow(cow_id=cow_id, window_size=window_size)


@app.get("/ai/history")
def ai_history(
    cow_id: str = Query(default="COW-001", min_length=1, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
) -> Dict[str, Any]:
    """Retrieve time-stamped prediction history for the specified cow."""
    ai = get_ai_service()
    history = ai.get_prediction_history(cow_id=cow_id, limit=limit)
    return {
        "status": "success",
        "cow_id": cow_id,
        "count": len(history),
        "limit": limit,
        "history": history,
    }


@app.get("/ai/behaviour")
def ai_behaviour(
    cow_id: str = Query(default="COW-001", min_length=1, max_length=64),
) -> Dict[str, Any]:
    """Retrieve the current behaviour classification for the specified cow."""
    ai = get_ai_service()
    res = ai.run_inference_for_cow(cow_id=cow_id)
    return {
        "cow_id": cow_id,
        "timestamp": res.get("timestamp"),
        "behaviour": res.get("behaviour"),
        "data_quality": res.get("data_quality"),
    }


@app.get("/ai/anomalies")
def ai_anomalies(
    cow_id: str = Query(default="COW-001", min_length=1, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
) -> Dict[str, Any]:
    """Retrieve current anomaly status and historical anomaly events for the cow."""
    ai = get_ai_service()
    res = ai.run_inference_for_cow(cow_id=cow_id)
    history = ai.get_prediction_history(cow_id=cow_id, limit=limit)
    anomalies = [h for h in history if h.get("anomaly", {}).get("detected") is True]
    return {
        "cow_id": cow_id,
        "current_anomaly": res.get("anomaly"),
        "recent_anomaly_count": len(anomalies),
        "history_limit": limit,
        "recent_anomalies": anomalies,
    }


@app.get("/ai/rumination")
def ai_rumination(
    cow_id: str = Query(default="COW-001", min_length=1, max_length=64),
) -> Dict[str, Any]:
    """Retrieve the current rumination prediction and chewing metrics for the cow."""
    ai = get_ai_service()
    res = ai.run_inference_for_cow(cow_id=cow_id)
    return {
        "cow_id": cow_id,
        "timestamp": res.get("timestamp"),
        "rumination": res.get("rumination"),
        "data_quality": res.get("data_quality"),
    }


@app.get("/ai/estrus")
def ai_estrus(
    cow_id: str = Query(default="COW-001", min_length=1, max_length=64),
) -> Dict[str, Any]:
    """Retrieve the current estrus heat screening assessment for the cow."""
    ai = get_ai_service()
    res = ai.run_inference_for_cow(cow_id=cow_id)
    return {
        "cow_id": cow_id,
        "timestamp": res.get("timestamp"),
        "estrus": res.get("estrus"),
        "data_quality": res.get("data_quality"),
    }


@app.get("/ai/lameness")
def ai_lameness(
    cow_id: str = Query(default="COW-001", min_length=1, max_length=64),
) -> Dict[str, Any]:
    """Retrieve the current lameness locomotion and thermal health status for the cow."""
    ai = get_ai_service()
    res = ai.run_inference_for_cow(cow_id=cow_id)
    return {
        "cow_id": cow_id,
        "timestamp": res.get("timestamp"),
        "lameness": res.get("lameness"),
        "data_quality": res.get("data_quality"),
    }



# ============================================================
# COW REGISTRY & MULTI-FARMER DATA ISOLATION ENDPOINTS
# ============================================================

# ============================================================
# FARMER AUTHENTICATION & PROFILE ENDPOINTS
# ============================================================

@app.options("/auth/{path:path}")
def auth_options_preflight(path: str) -> Response:
    """Preflight handler ensuring OPTIONS /auth/* returns HTTP 200 without 405."""
    return Response(status_code=status.HTTP_200_OK)


@app.post("/auth/register", status_code=status.HTTP_201_CREATED)
def register_farmer(payload: FarmerRegisterRequest) -> Dict[str, Any]:
    """Register a new dairy farmer account and associated farm profile."""
    if payload.password != payload.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password and Confirm Password do not match.",
        )
    if len(payload.password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 6 characters long.",
        )

    db = get_db()
    try:
        farmer_data = db.register_farmer(
            full_name=payload.full_name,
            email=payload.email,
            phone=payload.phone,
            password=payload.password,
            farm_name=payload.farm_name,
            farm_location=payload.farm_location,
            district=payload.district,
            state=payload.state,
            number_of_cattle=payload.number_of_cattle,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))

    farmer_id = farmer_data["farmer_id"]
    farm_id = farmer_data["farm"]["farm_id"]
    token = create_access_token(farmer_id, farmer_data["email"], farm_id)

    profile = db.get_farmer_profile(farmer_id)
    return {
        "status": "success",
        "message": f"Welcome to GouNandi, {payload.full_name}! Registration successful.",
        "access_token": token,
        "token_type": "bearer",
        "farmer": profile,
    }


@app.post("/auth/login")
def login_farmer(payload: FarmerLoginRequest) -> Dict[str, Any]:
    """Authenticate dairy farmer and issue JWT bearer token."""
    db = get_db()
    farmer = db.authenticate_farmer(payload.email, payload.password)
    if not farmer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email address or password.",
        )

    farmer_id = farmer["farmer_id"]
    farm_id = farmer["farm"]["farm_id"]
    token = create_access_token(farmer_id, farmer["email"], farm_id)

    profile = db.get_farmer_profile(farmer_id)
    return {
        "status": "success",
        "message": f"Welcome back, {farmer['full_name']}!",
        "access_token": token,
        "token_type": "bearer",
        "farmer": profile,
    }


@app.get("/auth/me")
def get_current_user_profile(
    farmer: Dict[str, Any] = Depends(require_current_farmer),
) -> Dict[str, Any]:
    """Retrieve full profile of the authenticated dairy farmer."""
    return {
        "status": "success",
        "farmer": farmer,
    }


@app.put("/auth/profile")
def update_profile(
    payload: FarmerProfileUpdateRequest,
    farmer: Dict[str, Any] = Depends(require_current_farmer),
) -> Dict[str, Any]:
    """Update authenticated farmer's personal or farm profile."""
    db = get_db()
    updated = db.update_farmer_profile(
        farmer_id=farmer["farmer_id"],
        full_name=payload.full_name,
        phone=payload.phone,
        farm_name=payload.farm_name,
        farm_location=payload.farm_location,
        district=payload.district,
        state=payload.state,
    )
    return {
        "status": "success",
        "message": "Profile updated successfully.",
        "farmer": updated,
    }


@app.put("/auth/change-password")
def change_user_password(
    payload: ChangePasswordRequest,
    farmer: Dict[str, Any] = Depends(require_current_farmer),
) -> Dict[str, Any]:
    """Change authenticated farmer's password."""
    if payload.new_password != payload.confirm_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password and confirmation do not match.",
        )
    if len(payload.new_password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be at least 6 characters long.",
        )

    db = get_db()
    success = db.change_password(farmer["farmer_id"], payload.current_password, payload.new_password)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect.",
        )
    return {
        "status": "success",
        "message": "Password updated successfully.",
    }


@app.post("/auth/logout")
def logout_farmer() -> Dict[str, Any]:
    """Log out farmer and clear authentication session."""
    return {
        "status": "success",
        "message": "Logged out successfully.",
    }


# ============================================================
# CATTLE REGISTRY & DATA ISOLATION ENDPOINTS
# ============================================================

COW_REGISTRY = [
    {
        "id": "COW-001",
        "name": "Lakshmi",
        "tag": "TAG-101",
        "breed": "Gir",
        "deviceId": "ESP32_001",
        "date_of_birth": "2021-03-15",
        "lactation_stage": "Mid-lactation",
        "weight_kg": 420.0,
        "farmer_id": "FARM_001",
    },
    {
        "id": "COW-002",
        "name": "Ganga",
        "tag": "TAG-102",
        "breed": "Sahiwal",
        "deviceId": "ESP32_002",
        "date_of_birth": "2020-08-10",
        "lactation_stage": "Early-lactation",
        "weight_kg": 450.0,
        "farmer_id": "FARM_001",
    },
    {
        "id": "COW-003",
        "name": "Nandi",
        "tag": "TAG-103",
        "breed": "Red Sindhi",
        "deviceId": "ESP32_003",
        "date_of_birth": "2022-01-20",
        "lactation_stage": "Late-lactation",
        "weight_kg": 395.0,
        "farmer_id": "FARM_001",
    },
    {
        "id": "COW-004",
        "name": "Parvati",
        "tag": "TAG-104",
        "breed": "Tharparkar",
        "deviceId": "ESP32_004",
        "date_of_birth": "2019-11-05",
        "lactation_stage": "Dry",
        "weight_kg": 465.0,
        "farmer_id": "FARM_002",
    },
    {
        "id": "COW-005",
        "name": "Kamadhenu",
        "tag": "TAG-105",
        "breed": "Kankrej",
        "deviceId": "ESP32_005",
        "date_of_birth": "2021-06-18",
        "lactation_stage": "Mid-lactation",
        "weight_kg": 435.0,
        "farmer_id": "FARM_002",
    },
    {
        "id": "COW-006",
        "name": "Surabhi",
        "tag": "TAG-106",
        "breed": "Ongole",
        "deviceId": "ESP32_006",
        "date_of_birth": "2020-04-22",
        "lactation_stage": "Mid-lactation",
        "weight_kg": 480.0,
        "farmer_id": "FARM_002",
    },
    {
        "id": "COW-007",
        "name": "Kalyani",
        "tag": "TAG-107",
        "breed": "Rathi",
        "deviceId": "ESP32_007",
        "date_of_birth": "2022-05-12",
        "lactation_stage": "Early-lactation",
        "weight_kg": 410.0,
        "farmer_id": "FARM_DEMO",
    },
    {
        "id": "COW-008",
        "name": "Gauri",
        "tag": "TAG-108",
        "breed": "Krishna Valley",
        "deviceId": "ESP32_008",
        "date_of_birth": "2021-09-30",
        "lactation_stage": "Mid-lactation",
        "weight_kg": 440.0,
        "farmer_id": "FARM_DEMO",
    },
]


@app.get("/cows")
def list_cows(
    farmer: Optional[Dict[str, Any]] = Depends(get_current_farmer_optional),
) -> Dict[str, Any]:
    """Retrieve cows with strict farmer data isolation when authenticated."""
    ai = get_ai_service()
    db = get_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    cows_out = []

    if farmer is not None:
        cows_list = db.get_farmer_cows(farmer["farmer_id"])
    else:
        cows_list = COW_REGISTRY

    for cow in cows_list:
        cow_id = cow.get("cow_id") or cow.get("id")
        freshness = ai.get_cow_freshness(cow_id)
        hw_status = freshness["status"]
        readings = ai.get_cow_readings(cow_id, limit=1)
        latest_r = readings[0] if readings else None

        beh_label = None
        if latest_r:
            pred_history = ai.get_prediction_history(cow_id, limit=1)
            if pred_history and pred_history[0].get("behaviour"):
                beh_label = pred_history[0]["behaviour"].get("label")

        cow_alerts = [
            a for a in ai.get_all_active_alerts()
            if a.get("cow_id") == cow_id or a.get("cow_id") == normalize_cow_id(cow_id)
        ]

        cows_out.append({
            "id": cow_id,
            "cow_id": cow_id,
            "name": cow.get("name"),
            "tag": cow.get("tag"),
            "breed": cow.get("breed"),
            "deviceId": cow.get("deviceId") or cow.get("device_id"),
            "date_of_birth": cow.get("date_of_birth"),
            "lactation_stage": cow.get("lactation_stage"),
            "weight_kg": cow.get("weight_kg"),
            "farmer_id": cow.get("farmer_id"),
            "farm_id": cow.get("farm_id"),
            "status": hw_status,
            "has_live_telemetry": bool(latest_r),
            "last_received_at": freshness.get("last_received_at"),
            "seconds_since_last_reading": freshness.get("seconds_since_last_reading"),
            "total_readings": freshness.get("total_readings", 0),
            "latest_behaviour": beh_label,
            "alerts_count": len(cow_alerts),
            "is_stale": freshness.get("is_stale", False),
        })

    return {
        "status": "success",
        "count": len(cows_out),
        "timestamp": now_iso,
        "cows": cows_out,
    }


@app.post("/cows", status_code=status.HTTP_201_CREATED)
def register_new_cow(
    payload: AddCowRequest,
    farmer: Dict[str, Any] = Depends(require_current_farmer),
) -> Dict[str, Any]:
    """Register a new cow under the authenticated farmer's farm profile."""
    db = get_db()
    try:
        new_cow = db.add_cow(
            farmer_id=farmer["farmer_id"],
            name=payload.name,
            tag=payload.tag,
            breed=payload.breed,
            device_id=payload.deviceId,
            date_of_birth=payload.date_of_birth,
            lactation_stage=payload.lactation_stage,
            weight_kg=payload.weight_kg,
        )
        return {
            "status": "success",
            "message": f"Livestock animal '{payload.name}' registered successfully.",
            "cow": {
                **new_cow,
                "id": new_cow.get("cow_id"),
                "status": "waiting_for_sensor_data",
                "has_live_telemetry": False,
                "alerts_count": 0,
            },
        }
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.get("/cows/{cow_id}")
def get_cow_detail(
    cow_id: str,
    farmer: Optional[Dict[str, Any]] = Depends(get_current_farmer_optional),
) -> Dict[str, Any]:
    """Retrieve detailed profile, live telemetry, and recent history for a specific cow."""
    ai = get_ai_service()
    cow_meta = verify_cow_access(cow_id, farmer)
    norm_id = normalize_cow_id(cow_id)

    freshness = ai.get_cow_freshness(cow_id)
    recent_readings = ai.get_cow_readings(cow_id, limit=15)
    live_payload = ai.get_live_dashboard_payload(cow_id)
    pred_history = ai.get_prediction_history(cow_id, limit=10)
    alerts = [a for a in ai.get_all_active_alerts() if a.get("cow_id") == norm_id or a.get("cow_id") == cow_id]

    profile_out = {
        **cow_meta,
        "id": cow_meta.get("cow_id") or cow_meta.get("id"),
        "deviceId": cow_meta.get("deviceId") or cow_meta.get("device_id"),
    }

    return {
        "status": "success",
        "profile": profile_out,
        "freshness": freshness,
        "latest_telemetry": live_payload.get("sensor"),
        "recent_readings": recent_readings,
        "window": live_payload.get("window"),
        "ai": live_payload.get("ai"),
        "alerts": alerts,
        "prediction_history": pred_history,
    }


@app.post("/cows/{cow_id}/assign-collar")
def assign_collar_to_cow(
    cow_id: str,
    device_id: str = Query(default="ESP32_001", min_length=1, max_length=64),
    farmer: Optional[Dict[str, Any]] = Depends(get_current_farmer_optional),
) -> Dict[str, Any]:
    """Pair a hardware collar to a specific cow profile."""
    norm_cow = normalize_cow_id(cow_id)
    db = get_db()
    if farmer is not None:
        verify_cow_access(norm_cow, farmer)
    success = db.assign_device_to_cow(device_id, norm_cow)
    if not success:
        raise HTTPException(status_code=404, detail=f"Cow {norm_cow} not found.")
    return {
        "status": "success",
        "message": f"Collar {device_id} successfully assigned to {norm_cow}.",
        "cow_id": norm_cow,
        "device_id": device_id,
    }


@app.get("/alerts")
def get_herd_alerts(
    farmer: Optional[Dict[str, Any]] = Depends(get_current_farmer_optional),
) -> Dict[str, Any]:
    """Retrieve current active and recent livestock health alerts with farmer filtering."""
    ai = get_ai_service()
    db = get_db()
    all_alerts = ai.get_all_active_alerts()

    if farmer is not None:
        farmer_cows = {c["cow_id"] for c in db.get_farmer_cows(farmer["farmer_id"])}
        filtered = [
            a for a in all_alerts
            if a.get("cow_id") in farmer_cows or normalize_cow_id(a.get("cow_id", "")) in [normalize_cow_id(c) for c in farmer_cows]
        ]
    else:
        filtered = all_alerts

    return {
        "status": "success",
        "total": len(filtered),
        "active": filtered,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/alerts/stream")
async def stream_herd_alerts(
    request: Request,
    token: Optional[str] = Query(default=None),
) -> StreamingResponse:
    """Server-Sent Events (SSE) stream pushing real-time heat and health alerts immediately."""
    ai = get_ai_service()
    db = get_db()

    # Resolve optional JWT from query parameter (EventSource limitation) or Bearer header
    jwt_token = token
    if not jwt_token:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            jwt_token = auth_header[7:].strip()

    allowed_cows: Optional[set] = None
    if jwt_token:
        payload = decode_access_token(jwt_token)
        if payload and payload.get("sub"):
            farmer = db.get_farmer_by_id(payload["sub"])
            if farmer:
                allowed_cows = {
                    normalize_cow_id(c["cow_id"])
                    for c in db.get_farmer_cows(farmer["farmer_id"])
                }

    def _is_allowed(alert_obj: Dict[str, Any]) -> bool:
        if allowed_cows is None:
            return True
        cow_id = alert_obj.get("cow_id")
        if not cow_id:
            return True
        return normalize_cow_id(str(cow_id)) in allowed_cows

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    ai.subscribe_alerts(loop, queue)

    async def event_generator():
        try:
            initial = [a for a in ai.get_all_active_alerts() if _is_allowed(a)]
            yield f"event: init\ndata: {json.dumps({'active': initial})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    event_name = msg.get("event", "alert")
                    alert_obj = msg.get("alert", {})
                    if event_name == "alert_resolved" or _is_allowed(alert_obj):
                        yield f"event: {event_name}\ndata: {json.dumps(alert_obj)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            ai.unsubscribe_alerts(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/alerts/{alert_id}/resolve")
def resolve_herd_alert(
    alert_id: str,
    farmer: Optional[Dict[str, Any]] = Depends(get_current_farmer_optional),
) -> Dict[str, Any]:
    """Resolve/acknowledge an alert by ID with ownership check."""
    ai = get_ai_service()
    db = get_db()

    if farmer is not None:
        active_alerts = ai.get_all_active_alerts()
        match_alert = next((a for a in active_alerts if a.get("id") == alert_id or a.get("alert_id") == alert_id), None)
        if match_alert:
            cow_id = match_alert.get("cow_id")
            if cow_id:
                verify_cow_access(cow_id, farmer)

    success = ai.resolve_alert(alert_id)
    return {
        "status": "success" if success else "not_found",
        "alert_id": alert_id,
        "resolved": success,
        "message": "Alert resolved" if success else "Alert not found or already cleared",
    }


@app.get("/analytics/summary")
def get_analytics_summary(
    farmer: Optional[Dict[str, Any]] = Depends(get_current_farmer_optional),
) -> Dict[str, Any]:
    """Provide dynamic herd-wide aggregate analytics and circadian patterns for the farmer's herd."""
    ai = get_ai_service()
    db = get_db()
    now_iso = datetime.now(timezone.utc).isoformat()

    if farmer is not None:
        cows_list = db.get_farmer_cows(farmer["farmer_id"])
    else:
        cows_list = COW_REGISTRY

    farmer_cow_ids = {c.get("cow_id") or c.get("id") for c in cows_list}
    all_alerts = [
        a for a in ai.get_all_active_alerts()
        if a.get("cow_id") in farmer_cow_ids or normalize_cow_id(a.get("cow_id", "")) in [normalize_cow_id(c) for c in farmer_cow_ids]
    ]

    active_cows = [
        c for c in ai.get_active_cows()
        if c in farmer_cow_ids or normalize_cow_id(c) in [normalize_cow_id(x) for x in farmer_cow_ids]
    ]

    # Real-time behavioural activity counts from recent inference history
    beh_counts: Dict[str, int] = {
        "grazing": 0,
        "resting": 0,
        "walking": 0,
        "ruminating": 0,
    }
    total_preds = 0

    for cow in cows_list:
        cid = cow.get("cow_id") or cow.get("id")
        history = ai.get_prediction_history(cid, limit=50)
        for h in history:
            b = h.get("behaviour")
            if b and b.get("label"):
                lbl = b["label"].lower().replace(" ", "_")
                if lbl in beh_counts:
                    beh_counts[lbl] += 1
                elif "mount" in lbl:
                    beh_counts["walking"] = beh_counts.get("walking", 0) + 1
                else:
                    beh_counts[lbl] = beh_counts.get(lbl, 0) + 1
                total_preds += 1

    # If farmer's cows have no prediction history yet, aggregate from overall AI history
    if total_preds == 0:
        for cid in list(ai._cow_prediction_history.keys()):
            history = ai.get_prediction_history(cid, limit=50)
            for h in history:
                b = h.get("behaviour")
                if b and b.get("label"):
                    lbl = b["label"].lower().replace(" ", "_")
                    if lbl in beh_counts:
                        beh_counts[lbl] += 1
                    elif "mount" in lbl:
                        beh_counts["walking"] = beh_counts.get("walking", 0) + 1
                    else:
                        beh_counts[lbl] = beh_counts.get(lbl, 0) + 1
                    total_preds += 1

    # Dynamic daily behaviour distribution percentages
    BEH_PALETTE = {
        "Grazing": "#2E7D32",
        "Resting": "#7B1FA2",
        "Walking": "#1976D2",
        "Ruminating": "#66BB6A",
    }
    if total_preds > 0:
        raw_total = sum(beh_counts.values()) or 1
        pct_grazing = round((beh_counts.get("grazing", 0) / raw_total) * 100)
        pct_resting = round((beh_counts.get("resting", 0) / raw_total) * 100)
        pct_walking = round((beh_counts.get("walking", 0) / raw_total) * 100)
        pct_ruminating = max(0, 100 - (pct_grazing + pct_resting + pct_walking))
    else:
        # Initial distribution
        pct_grazing = 46
        pct_resting = 34
        pct_walking = 12
        pct_ruminating = 8

    dist_list = [
        {"name": "Grazing", "value": pct_grazing, "color": BEH_PALETTE["Grazing"]},
        {"name": "Resting", "value": pct_resting, "color": BEH_PALETTE["Resting"]},
        {"name": "Walking", "value": pct_walking, "color": BEH_PALETTE["Walking"]},
        {"name": "Ruminating", "value": pct_ruminating, "color": BEH_PALETTE["Ruminating"]},
    ]
    dominant = max(dist_list, key=lambda x: x["value"])

    # Dynamic 24-hour circadian rhythm modulated by real activity levels
    walk_bias = min(20, int((pct_walking / 100.0) * 15))
    graz_bias = min(15, int((pct_grazing / 100.0) * 10))
    rhythm = [
        {"hour": "00:00", "grazing": max(2, 8 + graz_bias // 2), "resting": min(90, 78 - walk_bias), "walking": max(1, 4 + walk_bias // 3)},
        {"hour": "04:00", "grazing": max(15, 35 + graz_bias), "resting": max(30, 50 - graz_bias), "walking": max(5, 15 + walk_bias // 2)},
        {"hour": "08:00", "grazing": min(85, 72 + graz_bias), "resting": max(5, 12 - walk_bias // 2), "walking": max(10, 16 + walk_bias)},
        {"hour": "12:00", "grazing": max(10, 25 + graz_bias // 2), "resting": min(80, 65 - walk_bias // 2), "walking": max(5, 10 + walk_bias // 2)},
        {"hour": "16:00", "grazing": min(85, 68 + graz_bias), "resting": max(8, 15 - walk_bias // 2), "walking": max(10, 17 + walk_bias)},
        {"hour": "20:00", "grazing": max(5, 14 + graz_bias // 3), "resting": min(85, 76 - walk_bias), "walking": max(3, 10 + walk_bias // 3)},
    ]

    total_cows_count = len(cows_list)
    healthy_count = max(0, total_cows_count - len(all_alerts))

    return {
        "status": "success",
        "timestamp": now_iso,
        "farmer_id": farmer.get("farmer_id") if farmer else None,
        "herd": {
            "total_cows": total_cows_count,
            "telemetry_active_cows": len(active_cows),
            "healthy_cows": healthy_count,
            "attention_cows": len(set(a.get("cow_id") for a in all_alerts)),
            "active_alerts_count": len(all_alerts),
        },
        "behaviour_distribution": dist_list,
        "dominant_behaviour": {
            "name": dominant["name"],
            "percentage": dominant["value"],
        },
        "circadian_rhythm": rhythm,
        "total_inferences_recorded": total_preds,
    }
