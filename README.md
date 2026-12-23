# GouNandi — Smart Livestock Health & Behaviour Monitoring System

GouNandi is an IoT and Machine Learning system for monitoring dairy cattle behaviour, activity anomalies, rumination, estrus (heat) surges, and locomotion health. It connects an ESP32 + MPU-6050 smart collar to a FastAPI backend, SQLite database, Scikit-Learn inference engine, and a React dashboard with real-time heat-activity popup notifications.

> **Disclaimer:** AI predictions are behavioural and statistical screening indicators only and are not veterinary diagnoses.

---

## Table of Contents

- [Features](#features)
- [Tech Stack](#tech-stack)
- [Architecture](#architecture)
- [Project Structure](#project-structure)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Environment Variables](#environment-variables)
- [Running the Project](#running-the-project)
- [API Endpoints](#api-endpoints)
- [Database Tables](#database-tables)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [Future Work](#future-work)
- [License](#license)

---

## Features

### Implemented
- **Dual-Core ESP32 Firmware (`v5.0`)**:
  - Core 1 samples the MPU-6050 (`0x68`) at 1 Hz into a 60-frame ring buffer.
  - Core 0 handles Wi-Fi auto-reconnect with exponential backoff, mDNS LAN discovery, UTC NTP sync, and HTTP/HTTPS retries using `X-Reading-Id` and `X-Queued-Age-Ms` headers.
- **72-Feature IMU Pipeline**: Extracts 8 statistical features across 6 raw IMU channels (`accel_x/y/z`, `gyro_x/y/z`) and 3 derived magnitude signals (`accel_magnitude`, `dynamic_acceleration`, `gyro_magnitude`).
- **5-Module AI Engine**:
  - **Behaviour Classification**: Random Forest (`grazing`, `resting`, `walking`, `head_nodding`, `active_mount`) — 92.90% test accuracy on unseen recordings.
  - **Anomaly Detection**: Isolation Forest calibrated on routine `grazing` motion.
  - **Rumination Screening**: Hardware Random Forest — 92.72% CV accuracy, 0.9576 ROC-AUC.
  - **Estrus (Heat) Surveillance**: Evaluates mounting probability and dynamic activity surges.
  - **Locomotion & Thermal Check**: Estimates gait asymmetry (1.0–5.0 score) and checks contact temperature if attached (reports `NOT_CONFIGURED` otherwise).
- **Real-Time Heat Notifications (SSE)**: Pushes immediate `alert_triggered` and `alert_resolved` events via `GET /alerts/stream` to display instant popup alerts and chimes in the dashboard.
- **Multi-Farmer Isolation**: PBKDF2-HMAC-SHA256 password hashing, HS256 JWT authentication, and per-farmer cow/telemetry access control.

### Planned
- DS18B20 temperature probe and GPIO34 battery ADC divider integration.
- ESP32 flash buffering (LittleFS/SPIFFS) for longer offline storage.
- Deep-sleep / wake-on-motion power management and LoRaWAN support.

---

## Tech Stack

- **Firmware**: C++, Arduino-ESP32, FreeRTOS, Wire (I2C)
- **Backend**: Python 3.12.10, FastAPI 0.162.0, Uvicorn 0.54.0, Pydantic 2.14.1, PyJWT 2.15.1
- **ML / Data**: Scikit-Learn 1.9.1, NumPy 2.5.4, SciPy 1.18.1, Joblib 1.6.0
- **Database**: SQLite 3 (WAL mode)
- **Frontend**: React 18.3.1, TypeScript, Vite 5.4.11, Tailwind CSS 3.4.15, Zustand 5.0.16, Recharts 3.10.1
- **Testing & Deployment**: Pytest 9.2.0, Render (`render.yaml`), Vercel (`frontend/vercel.json`)

---

## Architecture

1. **ESP32 Collar (`iot/firmware/esp32/esp32_collar.ino`)**: Reads 6-axis MPU-6050 values at 1 Hz on Core 1 and sends JSON telemetry to `POST /sensor-data` on Core 0.
2. **FastAPI Backend (`src/10_api.py`)**: Validates payloads, deduplicates retries via `reading_id`, stores records in SQLite (`data/gounandi.db`), updates the per-cow AI buffer (`src/ai/inference.py`), and broadcasts new heat/health alerts over SSE.
3. **Web Dashboard (`frontend/`)**: Polls live telemetry and health endpoints, renders waveforms and AI cards, and listens to `/alerts/stream` for instant heat popups.

---

## Project Structure

```text
livestock_ai_phase2/
├── app.py                              # FastAPI entrypoint
├── render.yaml                         # Render deployment config
├── requirements.txt                    # Python dependencies
├── pytest.ini                          # Pytest configuration
├── start_gounandi.bat                  # Windows startup script
├── data/                               # SQLite database and training datasets
├── models/
│   ├── hardware_compatible/            # Active 72-feature IMU models
│   ├── estrus/                         # Daily baseline estrus model
│   └── lameness/                       # Daily baseline lameness model
├── outputs/                            # Evaluation metrics and runtime logs
├── iot/
│   ├── firmware/esp32/esp32_collar.ino # ESP32 dual-core firmware
│   ├── sensor_configs/sensor_pins.h    # Pin definitions
│   └── simulation/esp32_collar_simulator.py # Telemetry simulator
├── src/
│   ├── 10_api.py                       # FastAPI REST & SSE server
│   ├── database.py                     # SQLite WAL manager & auth utilities
│   ├── ai/
│   │   ├── feature_extraction.py       # 72-feature extractor
│   │   ├── inference.py                # 5-module inference & SSE pub/sub
│   │   └── train_*.py                  # Model training scripts
│   └── 01..14_*.py                     # Data & training utilities
├── frontend/
│   ├── .env.example                    # Frontend env template
│   ├── .env.production                 # Production API URL
│   ├── vercel.json                     # Vercel rewrite rules
│   ├── vite.config.ts                  # Vite proxy config
│   ├── package.json
│   └── src/                            # React components, hooks, pages, services, store
├── scripts/                            # PowerShell launch & verification helpers
└── tests/                              # Automated pytest suite (74 tests)
```

---

## Prerequisites

- Python `3.12.10`
- Node.js `18+` and `npm`
- Optional for hardware: `ESP32-WROOM-32`, `MPU-6050` (`SDA -> GPIO21`, `SCL -> GPIO22`), Arduino IDE

---

## Installation

### 1. Clone Repository
```bash
git clone https://github.com/Keshav-tmk/Gou-Nandi.git
cd Gou-Nandi
```
*(If working inside the nested project directory, `cd livestock_ai_phase2`.)*

### 2. Backend Setup
Windows (PowerShell):
```powershell
py -3.12 -m venv .venv312
.\.venv312\Scripts\Activate.ps1
pip install -r requirements.txt
```

macOS / Linux:
```bash
python3.12 -m venv .venv312
source .venv312/bin/activate
pip install -r requirements.txt
```

### 3. Frontend Setup
```bash
cd frontend
npm install
cd ..
```

---

## Environment Variables

### Backend (Optional)
Defaults work out of the box. Override in your environment if needed:

```env
HOST=0.0.0.0
PORT=8000
GOUNANDI_STALE_THRESHOLD_SEC=15.0
GOUNANDI_OFFLINE_THRESHOLD_SEC=45.0
FORWARD_TO_CLOUD=1
GOUNANDI_CLOUD_URL=https://gou-nandi.onrender.com
```

### Frontend (`frontend/.env.example`)
```env
VITE_API_BASE_URL=https://gou-nandi.onrender.com
```
In local development on port `5173`, `frontend/vite.config.ts` proxies API and SSE routes to `http://127.0.0.1:8000`.

---

## Running the Project

### Quick Start (Windows)
```bat
start_gounandi.bat
```

### Manual Start
1. **Backend** (use `0.0.0.0` so LAN ESP32 devices can reach port `8000`):
   ```powershell
   .\.venv312\Scripts\python.exe -m uvicorn src.10_api:app --host 0.0.0.0 --port 8000 --reload
   ```
2. **Frontend**:
   ```bash
   cd frontend
   npm run dev
   ```
   Open `http://localhost:5173/` (API docs at `http://localhost:8000/docs`).

3. **Hardware Firmware (`iot/firmware/esp32/esp32_collar.ino`)**:
   - Set `WIFI_SSID`, `WIFI_PASSWORD`, and `#define USE_LOCAL_SERVER` (`1` for LAN, `0` for Render HTTPS).
   - Ensure Windows Firewall allows inbound TCP port `8000` on your active Wi-Fi profile.

4. **Simulator (Without Physical Hardware)**:
   ```powershell
   .\.venv312\Scripts\python.exe iot/simulation/esp32_collar_simulator.py --url http://127.0.0.1:8000 --cow-id COW-001 --mode mount --batches 5
   ```

---

## API Endpoints

- **Health & Status**: `GET /`, `GET /health`, `GET /status`
- **Telemetry**: `POST /sensor-data`, `POST /sensor-data/batch`, `GET /sensor-data/latest`, `GET /sensor-data/recent`, `GET /sensor-data/window-features`
- **Real-Time AI**: `GET /ai/status`, `GET /ai/latest`, `GET /ai/history`, `GET /ai/behaviour`, `GET /ai/anomalies`, `GET /ai/rumination`, `GET /ai/estrus`, `GET /ai/lameness`
- **Dashboard & Analytics**: `GET /dashboard/api/live`, `GET /analytics/summary`
- **Alerts & SSE**: `GET /alerts`, `GET /alerts/stream`, `POST /alerts/{alert_id}/resolve`
- **Auth & Herd**: `POST /auth/register`, `POST /auth/login`, `GET /auth/me`, `GET/POST /cows`, `POST /cows/{cow_id}/assign-collar`

---

## Database Tables

SQLite (`data/gounandi.db`) runs in WAL mode with foreign keys enabled:

- `farmers`: Farmer credentials and contact info
- `farms`: Farm metadata linked to farmers
- `cows`: Cattle profiles and assigned collar IDs
- `device_mappings`: ESP32 `device_id` to `cow_id` bindings
- `alerts`: Persisted livestock alerts and resolution timestamps
- `sensor_readings`: Time-series IMU readings with unique `reading_id` index, `collected_at`, `received_at`, and `queued_age_ms`

---

## Screenshots / Demo

Place screenshots under `docs/screenshots/` and link them here:

- Dashboard: `![Dashboard](docs/screenshots/dashboard.png)` *(Placeholder)*
- Heat Alert Popup: `![Heat Alert](docs/screenshots/heat-alert.png)` *(Placeholder)*
- Herd Analytics: `![Analytics](docs/screenshots/analytics.png)` *(Placeholder)*

---

## Testing

**Backend (`74` tests):**
```powershell
.\.venv312\Scripts\python.exe -m pytest tests/ -q
```

**Frontend type-check & build:**
```bash
cd frontend
npx tsc --noEmit
npm run build
```

---

## Troubleshooting

- **ESP32 `HTTP error: -1` (connection refused)**: Confirm FastAPI is running on `--host 0.0.0.0 --port 8000`, Windows Firewall permits port `8000`, and `LOCAL_FALLBACK_IP` matches your PC's current IPv4 if mDNS is blocked.
- **Dashboard shows `API OFFLINE`**: Check `http://127.0.0.1:8000/health` and reset the API URL in the dashboard **Settings** page if needed.
- **`Accumulating window (X/20)`**: At least 20 valid 6-axis readings are required in the rolling buffer before AI predictions populate.
- **Windows 11 DLL errors**: Use signed Python `3.12.10` in `.venv312` rather than pre-release Python `3.14`.

---

## Future Work

- Physical DS18B20 temperature probe and GPIO34 battery ADC divider integration.
- Flash-backed ring buffering (LittleFS/SPIFFS) for longer Wi-Fi outages.
- Deep-sleep power optimization and LoRaWAN gateway support.

---

## Contributing

1. Create a branch (`git checkout -b feat/your-change`).
2. Run `pytest tests/ -q` and `cd frontend && npx tsc --noEmit && npm run build`.
3. Do not commit `.db`, `.db-wal`, `.db-shm`, `.env`, or `outputs/jwt_secret.key`.

---

## License

No `LICENSE` file is currently present in this repository. All rights reserved unless a license is added.
