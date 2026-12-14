# Smart Medical Inventory Management System with IoT and AI-Based Demand Prediction

A complete full-stack college engineering application built with **Python Flask**, **SQLite**, **Scikit-learn**, **HTML/CSS/JavaScript**, **USB HID Barcode Scanner support**, and **ESP32 + DHT11/DHT22 IoT telemetry**.

---

## Key Features

1. **Admin Dashboard**: Real-time KPIs (Total Medicines, Usable Stock, Low Stock, Expired Batches, Near Expiry ≤30d, Live Daily Sales, Storage Temperature, Humidity, ESP32 Online/Offline status), interactive charts, active alerts, and audit log.
2. **Medicine & Batch Management (CRUD)**: Full add/edit/delete/search with duplicate barcode prevention, negative quantity validation, supplier management, and multi-batch tracking.
3. **USB HID Barcode Scanner**: Plug-and-play keyboard-wedge scanner support with auto-focus, Enter detection, manual lookup fallback, unknown-barcode errors, and atomic Stock IN/OUT updates.
4. **Expiry Management**: Batch-wise tracking, 30-day near-expiry warnings, expired batch alerts, and strict backend prevention of selling expired stock.
5. **Low Stock Alerts**: Configurable per-medicine minimum stock levels, automatic low-stock alerts, reorder quantity & cost estimates, and quick restock.
6. **IoT ESP32 Cold-Chain & Storage Monitoring**:
   - Real hardware API (`POST /api/sensor-data` with `X-API-Key`, `GET /api/sensor-data/latest`, `GET /api/device/status`).
   - Configurable storage temperature & humidity thresholds (Room Temp `15–25°C`, Cold Chain `2–8°C`, Cool `8–15°C`, or Custom).
   - Automatic local ESP32 buzzer + LED activation via JSON response when thresholds are exceeded.
   - Strictly separated **Simulation Test Console** when physical hardware is not connected.
7. **AI Demand Prediction (Scikit-learn)**: Ridge Regression time-series forecasting with weekly seasonality, confidence score, MAE metric, reorder recommendations, and transparent labeling of sample baseline vs live sales data.
8. **Sales Management**: Multi-item POS billing, atomic FEFO stock deduction, strict stock & expiry checks, and daily/monthly sales tracking.
9. **Reports & Export**: Inventory, Expiry, Low Stock, Sales, IoT Sensor, and AI Demand reports with **CSV export** and **Print view**.
10. **Security**: Werkzeug password hashing, role-based access, device API key authentication, SQLite transactions, and input validation.

---

## Project Structure

```
smart_medical_inventory_system/
├── app.py                   # Flask server, web routes & REST APIs
├── database.py              # SQLite connection, WAL mode, schema & transactions
├── init_db.py               # Database initialization & sample dataset seeder
├── ml_predictor.py          # Scikit-learn demand forecasting module
├── requirements.txt         # Python dependencies
├── .env.example             # Optional environment variables template
├── data/                    # Auto-created SQLite database directory
├── esp32_code/
│   ├── smart_medical_iot.ino # Complete ESP32 Arduino firmware
│   └── HARDWARE_GUIDE.md     # Wiring diagram, pin table & troubleshooting
├── static/
│   ├── css/style.css        # Navy/White/Cyan medical UI theme
│   └── js/
│       ├── common.js        # Fetch helpers, toasts & live ESP32 badge
│       └── charts.js        # Zero-CDN offline-safe HTML5 Canvas charts
└── templates/               # 11 full web console pages
```

---

## Beginner Step-by-Step Installation & Run Guide (Windows)

### Step 1: Open Terminal in the Project Folder
```powershell
cd C:\Users\Subedhamurugavel\.gemini\antigravity\scratch\smart_medical_inventory_system
```

### Step 2: Create & Activate Virtual Environment (already set up if created during build)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```
*(If PowerShell blocks script execution, run `.\.venv\Scripts\python.exe` directly instead of activating.)*

### Step 3: Install Dependencies
```powershell
pip install -r requirements.txt
```

### Step 4: Initialize the SQLite Database
```powershell
python init_db.py
```

### Step 5: Run the Application
```powershell
python app.py
```
Open your browser and go to: **http://127.0.0.1:5000**

### Default Login Credentials
- **Admin:** `admin` / `Admin@123`
- **Pharmacist:** `pharmacist` / `Pharma@123`

---

## Hardware Setup
See [esp32_code/HARDWARE_GUIDE.md](esp32_code/HARDWARE_GUIDE.md) for the complete wiring diagram, pin connection table, Arduino libraries, and Wi-Fi + API key setup.
