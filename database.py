"""
Database configuration, connection management, and schema initialization
for the Smart Medical Inventory Management System.
"""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DEFAULT_DB_PATH = DATA_DIR / "medical_inventory.db"


def get_db_path() -> Path:
    """Return the configured SQLite database file path."""
    env_path = os.environ.get("MEDICAL_DB_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_DB_PATH


def get_connection() -> sqlite3.Connection:
    """Create a configured SQLite connection with foreign keys and Row factory."""
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def transaction():
    """Context manager providing an atomic SQLite transaction."""
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    full_name TEXT NOT NULL,
    email TEXT,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin' CHECK (role IN ('admin', 'pharmacist', 'staff')),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    contact_person TEXT,
    phone TEXT,
    email TEXT,
    address TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS medicines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    medicine_code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    barcode TEXT UNIQUE NOT NULL,
    category TEXT NOT NULL,
    supplier_id INTEGER REFERENCES suppliers(id) ON DELETE SET NULL,
    minimum_stock INTEGER NOT NULL DEFAULT 20 CHECK (minimum_stock >= 0),
    purchase_price REAL NOT NULL DEFAULT 0.0 CHECK (purchase_price >= 0),
    selling_price REAL NOT NULL DEFAULT 0.0 CHECK (selling_price >= 0),
    storage_temp_min REAL NOT NULL DEFAULT 2.0,
    storage_temp_max REAL NOT NULL DEFAULT 25.0,
    storage_humidity_max REAL NOT NULL DEFAULT 65.0,
    storage_profile TEXT NOT NULL DEFAULT 'Room Temperature (15-25°C)',
    description TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS medicine_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    medicine_id INTEGER NOT NULL REFERENCES medicines(id) ON DELETE CASCADE,
    batch_number TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 0 CHECK (quantity >= 0),
    manufacturing_date TEXT NOT NULL,
    expiry_date TEXT NOT NULL,
    purchase_price REAL NOT NULL DEFAULT 0.0 CHECK (purchase_price >= 0),
    selling_price REAL NOT NULL DEFAULT 0.0 CHECK (selling_price >= 0),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (medicine_id, batch_number)
);

CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT UNIQUE NOT NULL,
    customer_name TEXT NOT NULL DEFAULT 'Walk-in Patient',
    total_amount REAL NOT NULL DEFAULT 0.0 CHECK (total_amount >= 0),
    total_items INTEGER NOT NULL DEFAULT 0 CHECK (total_items >= 0),
    sold_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    sale_date TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    is_sample INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sale_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    medicine_id INTEGER NOT NULL REFERENCES medicines(id) ON DELETE RESTRICT,
    batch_id INTEGER REFERENCES medicine_batches(id) ON DELETE SET NULL,
    batch_number TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price REAL NOT NULL CHECK (unit_price >= 0),
    subtotal REAL NOT NULL CHECK (subtotal >= 0)
);

CREATE TABLE IF NOT EXISTS sensor_readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL DEFAULT 'ESP32-STORAGE-01',
    temperature REAL NOT NULL,
    humidity REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'hardware' CHECK (source IN ('hardware', 'simulation')),
    temp_alert INTEGER NOT NULL DEFAULT 0,
    humidity_alert INTEGER NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS device_status (
    device_id TEXT PRIMARY KEY,
    device_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'offline',
    source TEXT NOT NULL DEFAULT 'hardware' CHECK (source IN ('hardware', 'simulation')),
    ip_address TEXT,
    wifi_rssi INTEGER,
    firmware_version TEXT,
    buzzer_active INTEGER NOT NULL DEFAULT 0,
    led_active INTEGER NOT NULL DEFAULT 0,
    last_seen TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_type TEXT NOT NULL CHECK (
        alert_type IN ('low_stock', 'near_expiry', 'expired', 'temperature', 'humidity', 'device_offline')
    ),
    severity TEXT NOT NULL DEFAULT 'warning' CHECK (severity IN ('critical', 'warning', 'info')),
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    medicine_id INTEGER REFERENCES medicines(id) ON DELETE CASCADE,
    device_id TEXT,
    source TEXT NOT NULL DEFAULT 'system',
    is_resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS system_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL,
    description TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS activity_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    username TEXT NOT NULL DEFAULT 'System',
    action TEXT NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_medicines_barcode ON medicines(barcode);
CREATE INDEX IF NOT EXISTS idx_batches_expiry ON medicine_batches(expiry_date);
CREATE INDEX IF NOT EXISTS idx_batches_medicine ON medicine_batches(medicine_id);
CREATE INDEX IF NOT EXISTS idx_sales_date ON sales(sale_date);
CREATE INDEX IF NOT EXISTS idx_sensor_recorded ON sensor_readings(recorded_at);
CREATE INDEX IF NOT EXISTS idx_sensor_source ON sensor_readings(source);
CREATE INDEX IF NOT EXISTS idx_alerts_resolved ON alerts(is_resolved);
"""


def init_schema() -> None:
    """Create all database tables and indexes if they do not already exist."""
    conn = get_connection()
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()
