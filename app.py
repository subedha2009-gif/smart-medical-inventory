"""
Smart Medical Inventory Management System with IoT and AI-Based Demand Prediction
Main Flask Application & REST API Server.
"""

import csv
import io
import os
import secrets
from datetime import date, datetime, timedelta
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple

from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from database import get_connection, transaction
from init_db import initialize_database
from ml_predictor import forecast_all_medicines, forecast_medicine_demand

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "medvault-dev-secret-change-in-prod-2026")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Ensure database schema and initial seed exist at startup
initialize_database()


# ---------------------------------------------------------------------------
# Helpers & Security Decorators
# ---------------------------------------------------------------------------

def get_settings_dict(conn=None) -> Dict[str, str]:
    """Fetch all system settings as a key-value dictionary."""
    own_conn = conn is None
    if own_conn:
        conn = get_connection()
    try:
        rows = conn.execute("SELECT setting_key, setting_value FROM system_settings").fetchall()
        return {r["setting_key"]: r["setting_value"] for r in rows}
    finally:
        if own_conn:
            conn.close()


def log_activity(conn, action: str, details: str = "", user_id: Optional[int] = None, username: Optional[str] = None) -> None:
    """Record an audit activity entry inside an open connection."""
    uid = user_id if user_id is not None else session.get("user_id")
    uname = username or session.get("username") or "System"
    conn.execute(
        "INSERT INTO activity_logs (user_id, username, action, details) VALUES (?, ?, ?, ?)",
        (uid, uname, action, details),
    )


def login_required(fn):
    """Require authenticated user session for web pages and private APIs."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required."}), 401
            return redirect(url_for("login_page", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    """Require admin role for privileged operations."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"error": "Authentication required."}), 401
        if session.get("role") != "admin":
            return jsonify({"error": "Administrator privileges required."}), 403
        return fn(*args, **kwargs)
    return wrapper


def verify_iot_api_key() -> bool:
    """Validate device API key from X-API-Key header or Bearer token."""
    provided = request.headers.get("X-API-Key", "").strip()
    if not provided:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
    if not provided and request.is_json:
        body = request.get_json(silent=True) or {}
        provided = str(body.get("api_key", "")).strip()

    settings = get_settings_dict()
    expected = settings.get("iot_api_key", "")
    return bool(expected) and secrets.compare_digest(provided, expected)


def parse_positive_int(value: Any, field_name: str, allow_zero: bool = False) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a valid integer.")
    if allow_zero and num < 0:
        raise ValueError(f"{field_name} cannot be negative.")
    if not allow_zero and num <= 0:
        raise ValueError(f"{field_name} must be greater than zero.")
    return num


def parse_non_negative_float(value: Any, field_name: str) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a valid number.")
    if num < 0:
        raise ValueError(f"{field_name} cannot be negative.")
    return round(num, 2)


def validate_dates(mfg_str: str, exp_str: str) -> Tuple[str, str]:
    try:
        mfg_dt = datetime.strptime(mfg_str, "%Y-%m-%d").date()
        exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ValueError("Manufacturing and Expiry dates must follow YYYY-MM-DD format.")
    if exp_dt <= mfg_dt:
        raise ValueError("Expiry date must be after the manufacturing date.")
    return mfg_dt.isoformat(), exp_dt.isoformat()


def classify_expiry(exp_date_str: str, warning_days: int = 30) -> Tuple[str, int]:
    """Return (status_label, days_remaining) for an expiry date."""
    exp_dt = datetime.strptime(exp_date_str, "%Y-%m-%d").date()
    days_left = (exp_dt - date.today()).days
    if days_left < 0:
        return "Expired", days_left
    if days_left <= warning_days:
        return "Near Expiry", days_left
    return "Valid", days_left


def compute_device_online_state(device_row, timeout_sec: int = 30) -> Dict[str, Any]:
    """Determine genuine ESP32 Online/Offline state from last_seen timestamp."""
    if not device_row:
        return {
            "device_id": "ESP32-STORAGE-01",
            "device_name": "Primary Medicine Storage Node",
            "status": "offline",
            "is_online": False,
            "source": "hardware",
            "ip_address": None,
            "wifi_rssi": None,
            "firmware_version": None,
            "buzzer_active": False,
            "led_active": False,
            "last_seen": None,
            "seconds_since_seen": None,
        }

    last_seen = device_row["last_seen"]
    is_online = False
    seconds_since = None
    if last_seen:
        try:
            last_dt = datetime.strptime(last_seen, "%Y-%m-%d %H:%M:%S")
            seconds_since = max(0, int((datetime.now() - last_dt).total_seconds()))
            is_online = seconds_since <= timeout_sec
        except ValueError:
            is_online = False

    return {
        "device_id": device_row["device_id"],
        "device_name": device_row["device_name"],
        "status": "online" if is_online else "offline",
        "is_online": is_online,
        "source": device_row["source"],
        "ip_address": device_row["ip_address"],
        "wifi_rssi": device_row["wifi_rssi"],
        "firmware_version": device_row["firmware_version"],
        "buzzer_active": bool(device_row["buzzer_active"]) and is_online,
        "led_active": bool(device_row["led_active"]) and is_online,
        "last_seen": last_seen,
        "seconds_since_seen": seconds_since,
    }


def fetch_inventory_rows(conn, search: str = "", category: str = "", stock_filter: str = "") -> List[Dict[str, Any]]:
    """Query medicines joined with supplier and batch-aggregated stock & expiry metrics."""
    settings = get_settings_dict(conn)
    warning_days = int(settings.get("expiry_warning_days", 30))
    today_str = date.today().isoformat()
    warn_str = (date.today() + timedelta(days=warning_days)).isoformat()

    query = """
        SELECT
            m.id, m.medicine_code, m.name, m.barcode, m.category,
            m.supplier_id, COALESCE(s.name, 'Unassigned') AS supplier_name,
            COALESCE(s.phone, '') AS supplier_phone,
            m.minimum_stock, m.purchase_price, m.selling_price,
            m.storage_temp_min, m.storage_temp_max, m.storage_humidity_max,
            m.storage_profile, m.description, m.created_at, m.updated_at,
            COALESCE(SUM(CASE WHEN b.is_active = 1 THEN b.quantity ELSE 0 END), 0) AS total_quantity,
            COALESCE(SUM(CASE WHEN b.is_active = 1 AND b.expiry_date >= ? THEN b.quantity ELSE 0 END), 0) AS usable_quantity,
            COALESCE(SUM(CASE WHEN b.is_active = 1 AND b.expiry_date < ? THEN b.quantity ELSE 0 END), 0) AS expired_quantity,
            COALESCE(SUM(CASE WHEN b.is_active = 1 AND b.expiry_date >= ? AND b.expiry_date <= ? THEN b.quantity ELSE 0 END), 0) AS near_expiry_quantity,
            COUNT(CASE WHEN b.is_active = 1 AND b.quantity > 0 THEN 1 END) AS active_batch_count,
            MIN(CASE WHEN b.is_active = 1 AND b.quantity > 0 THEN b.expiry_date END) AS nearest_expiry_date,
            (
                SELECT b2.batch_number FROM medicine_batches b2
                WHERE b2.medicine_id = m.id AND b2.is_active = 1 AND b2.quantity > 0
                ORDER BY b2.expiry_date ASC LIMIT 1
            ) AS primary_batch_number,
            (
                SELECT b2.manufacturing_date FROM medicine_batches b2
                WHERE b2.medicine_id = m.id AND b2.is_active = 1 AND b2.quantity > 0
                ORDER BY b2.expiry_date ASC LIMIT 1
            ) AS primary_mfg_date
        FROM medicines m
        LEFT JOIN suppliers s ON s.id = m.supplier_id
        LEFT JOIN medicine_batches b ON b.medicine_id = m.id
        WHERE 1 = 1
    """
    params: List[Any] = [today_str, today_str, today_str, warn_str]

    if search:
        like = f"%{search.strip()}%"
        query += " AND (m.name LIKE ? OR m.medicine_code LIKE ? OR m.barcode LIKE ? OR s.name LIKE ?)"
        params.extend([like, like, like, like])
    if category and category != "ALL":
        query += " AND m.category = ?"
        params.append(category)

    query += " GROUP BY m.id ORDER BY m.name ASC"
    rows = [dict(r) for r in conn.execute(query, params).fetchall()]

    result = []
    for row in rows:
        usable = row["usable_quantity"]
        is_low = usable <= row["minimum_stock"]
        if row["nearest_expiry_date"]:
            exp_status, days_left = classify_expiry(row["nearest_expiry_date"], warning_days)
        else:
            exp_status, days_left = "No Stock", None

        row["is_low_stock"] = is_low
        row["expiry_status"] = exp_status
        row["days_to_expiry"] = days_left

        if stock_filter == "low" and not is_low:
            continue
        if stock_filter == "expired" and row["expired_quantity"] <= 0:
            continue
        if stock_filter == "near_expiry" and row["near_expiry_quantity"] <= 0:
            continue

        result.append(row)
    return result


def sync_inventory_alerts(conn) -> None:
    """Keep active low-stock, near-expiry, and expired alerts synchronized with DB state."""
    settings = get_settings_dict(conn)
    warning_days = int(settings.get("expiry_warning_days", 30))
    today_str = date.today().isoformat()
    warn_str = (date.today() + timedelta(days=warning_days)).isoformat()

    # Resolve previous auto inventory alerts and recreate current active ones cleanly
    conn.execute(
        """
        UPDATE alerts
        SET is_resolved = 1, resolved_at = datetime('now', 'localtime')
        WHERE is_resolved = 0 AND alert_type IN ('low_stock', 'near_expiry', 'expired')
        """
    )

    meds = fetch_inventory_rows(conn)
    for m in meds:
        if m["usable_quantity"] <= m["minimum_stock"]:
            sev = "critical" if m["usable_quantity"] == 0 else "warning"
            conn.execute(
                """
                INSERT INTO alerts (alert_type, severity, title, message, medicine_id, source)
                VALUES ('low_stock', ?, ?, ?, ?, 'inventory')
                """,
                (
                    sev,
                    f"Low Stock: {m['name']}",
                    f"Usable stock is {m['usable_quantity']} units (minimum threshold: {m['minimum_stock']}).",
                    m["id"],
                ),
            )

    # Batch-level expiry alerts
    batches = conn.execute(
        """
        SELECT b.id, b.medicine_id, b.batch_number, b.quantity, b.expiry_date, m.name
        FROM medicine_batches b
        JOIN medicines m ON m.id = b.medicine_id
        WHERE b.is_active = 1 AND b.quantity > 0 AND b.expiry_date <= ?
        """,
        (warn_str,),
    ).fetchall()

    for b in batches:
        if b["expiry_date"] < today_str:
            conn.execute(
                """
                INSERT INTO alerts (alert_type, severity, title, message, medicine_id, source)
                VALUES ('expired', 'critical', ?, ?, ?, 'expiry')
                """,
                (
                    f"Expired Batch: {b['name']}",
                    f"Batch {b['batch_number']} ({b['quantity']} units) expired on {b['expiry_date']}. Sale blocked.",
                    b["medicine_id"],
                ),
            )
        else:
            days_left = (datetime.strptime(b["expiry_date"], "%Y-%m-%d").date() - date.today()).days
            conn.execute(
                """
                INSERT INTO alerts (alert_type, severity, title, message, medicine_id, source)
                VALUES ('near_expiry', 'warning', ?, ?, ?, 'expiry')
                """,
                (
                    f"Near Expiry ({days_left}d): {b['name']}",
                    f"Batch {b['batch_number']} ({b['quantity']} units) expires on {b['expiry_date']}.",
                    b["medicine_id"],
                ),
            )


@app.context_processor
def inject_globals():
    """Expose pharmacy name and active user metadata to all Jinja templates."""
    settings = get_settings_dict()
    return {
        "pharmacy_name": settings.get("pharmacy_name", "MedVault Smart Pharmacy"),
        "current_user": {
            "id": session.get("user_id"),
            "username": session.get("username"),
            "full_name": session.get("full_name"),
            "role": session.get("role"),
        },
        "active_path": request.path,
    }


# ---------------------------------------------------------------------------
# Web Page Routes (11 Core Pages)
# ---------------------------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login_page():
    if "user_id" in session:
        return redirect(url_for("dashboard_page"))

    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        conn = get_connection()
        try:
            user = conn.execute(
                "SELECT * FROM users WHERE username = ? AND is_active = 1",
                (username,),
            ).fetchone()
            if user and check_password_hash(user["password_hash"], password):
                session["user_id"] = user["id"]
                session["username"] = user["username"]
                session["full_name"] = user["full_name"]
                session["role"] = user["role"]
                conn.execute(
                    "INSERT INTO activity_logs (user_id, username, action, details) VALUES (?, ?, 'User Login', 'Logged into web console')",
                    (user["id"], user["username"]),
                )
                conn.commit()
                next_url = request.args.get("next") or url_for("dashboard_page")
                return redirect(next_url)
            error = "Invalid username or password."
        finally:
            conn.close()

    return render_template("login.html", error=error)


@app.route("/logout")
def logout_page():
    if "user_id" in session:
        with transaction() as conn:
            log_activity(conn, "User Logout", "Signed out of web console")
    session.clear()
    flash("You have been signed out.", "info")
    return redirect(url_for("login_page"))


@app.route("/")
@app.route("/dashboard")
@login_required
def dashboard_page():
    return render_template("dashboard.html")


@app.route("/inventory")
@login_required
def inventory_page():
    return render_template("inventory.html")


@app.route("/scanner")
@login_required
def scanner_page():
    return render_template("scanner.html")


@app.route("/expiry")
@login_required
def expiry_page():
    return render_template("expiry.html")


@app.route("/low-stock")
@login_required
def low_stock_page():
    return render_template("low_stock.html")


@app.route("/iot")
@login_required
def iot_page():
    return render_template("iot.html")


@app.route("/ai-prediction")
@login_required
def ai_prediction_page():
    return render_template("ai_prediction.html")


@app.route("/sales")
@login_required
def sales_page():
    return render_template("sales.html")


@app.route("/reports")
@login_required
def reports_page():
    return render_template("reports.html")


@app.route("/settings")
@login_required
def settings_page():
    return render_template("settings.html")


# ---------------------------------------------------------------------------
# Dashboard & Alerts APIs
# ---------------------------------------------------------------------------

@app.route("/api/dashboard/summary")
@login_required
def api_dashboard_summary():
    conn = get_connection()
    try:
        settings = get_settings_dict(conn)
        warning_days = int(settings.get("expiry_warning_days", 30))
        timeout_sec = int(settings.get("device_offline_timeout_sec", 30))
        today_str = date.today().isoformat()

        meds = fetch_inventory_rows(conn)
        total_medicines = len(meds)
        total_stock = sum(m["usable_quantity"] for m in meds)
        low_stock_count = sum(1 for m in meds if m["is_low_stock"])

        expired_batches_count = conn.execute(
            "SELECT COUNT(*) FROM medicine_batches WHERE is_active = 1 AND quantity > 0 AND expiry_date < ?",
            (today_str,),
        ).fetchone()[0]
        warn_str = (date.today() + timedelta(days=warning_days)).isoformat()
        near_expiry_batches_count = conn.execute(
            "SELECT COUNT(*) FROM medicine_batches WHERE is_active = 1 AND quantity > 0 AND expiry_date >= ? AND expiry_date <= ?",
            (today_str, warn_str),
        ).fetchone()[0]

        daily_sales_row = conn.execute(
            """
            SELECT COALESCE(SUM(total_amount), 0) AS revenue,
                   COALESCE(SUM(total_items), 0) AS units,
                   COUNT(*) AS tx_count
            FROM sales
            WHERE substr(sale_date, 1, 10) = ? AND is_sample = 0
            """,
            (today_str,),
        ).fetchone()

        # 7-day sales chart (shows both live & sample clearly, preferring live if available)
        sales_chart_rows = conn.execute(
            """
            SELECT substr(sale_date, 1, 10) AS day_str,
                   COALESCE(SUM(CASE WHEN is_sample = 0 THEN total_amount ELSE 0 END), 0) AS live_revenue,
                   COALESCE(SUM(CASE WHEN is_sample = 1 THEN total_amount ELSE 0 END), 0) AS sample_revenue,
                   COALESCE(SUM(total_items), 0) AS total_units
            FROM sales
            WHERE substr(sale_date, 1, 10) >= date('now', 'localtime', '-6 days')
            GROUP BY substr(sale_date, 1, 10)
            ORDER BY day_str ASC
            """
        ).fetchall()

        # Category breakdown for chart
        cat_totals: Dict[str, int] = {}
        for m in meds:
            cat_totals[m["category"]] = cat_totals.get(m["category"], 0) + m["usable_quantity"]

        # Hardware vs Simulated latest readings (strictly separated)
        hw_latest = conn.execute(
            "SELECT * FROM sensor_readings WHERE source = 'hardware' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        sim_latest = conn.execute(
            "SELECT * FROM sensor_readings WHERE source = 'simulation' ORDER BY id DESC LIMIT 1"
        ).fetchone()

        device_row = conn.execute("SELECT * FROM device_status WHERE device_id = 'ESP32-STORAGE-01'").fetchone()
        device_state = compute_device_online_state(device_row, timeout_sec=timeout_sec)

        activities = [
            dict(r)
            for r in conn.execute(
                "SELECT id, username, action, details, created_at FROM activity_logs ORDER BY id DESC LIMIT 10"
            ).fetchall()
        ]
        active_alerts = [
            dict(r)
            for r in conn.execute(
                "SELECT id, alert_type, severity, title, message, source, created_at FROM alerts WHERE is_resolved = 0 ORDER BY id DESC LIMIT 10"
            ).fetchall()
        ]

        return jsonify({
            "kpis": {
                "total_medicines": total_medicines,
                "total_stock": total_stock,
                "low_stock_medicines": low_stock_count,
                "expired_batches": expired_batches_count,
                "near_expiry_batches": near_expiry_batches_count,
                "daily_sales_revenue": round(float(daily_sales_row["revenue"]), 2),
                "daily_sales_units": int(daily_sales_row["units"]),
                "daily_sales_count": int(daily_sales_row["tx_count"]),
            },
            "iot": {
                "device": device_state,
                "hardware_latest": dict(hw_latest) if hw_latest else None,
                "simulation_latest": dict(sim_latest) if sim_latest else None,
                "thresholds": {
                    "storage_profile": settings.get("storage_profile", "Room Temperature (15-25°C)"),
                    "temp_min": float(settings.get("temp_min", 15.0)),
                    "temp_max": float(settings.get("temp_max", 25.0)),
                    "humidity_max": float(settings.get("humidity_max", 65.0)),
                },
            },
            "charts": {
                "sales_7d": [dict(r) for r in sales_chart_rows],
                "categories": [{"category": k, "stock": v} for k, v in cat_totals.items()],
            },
            "recent_activity": activities,
            "active_alerts": active_alerts,
        })
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Medicine Inventory & Suppliers CRUD APIs
# ---------------------------------------------------------------------------

@app.route("/api/suppliers", methods=["GET", "POST"])
@login_required
def api_suppliers():
    if request.method == "GET":
        conn = get_connection()
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM suppliers ORDER BY name ASC").fetchall()]
            return jsonify({"suppliers": rows})
        finally:
            conn.close()

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return jsonify({"error": "Supplier name is required."}), 400

    try:
        with transaction() as conn:
            existing = conn.execute("SELECT id FROM suppliers WHERE LOWER(name) = LOWER(?)", (name,)).fetchone()
            if existing:
                return jsonify({"error": "A supplier with this name already exists."}), 409
            conn.execute(
                "INSERT INTO suppliers (name, contact_person, phone, email, address) VALUES (?, ?, ?, ?, ?)",
                (
                    name,
                    str(data.get("contact_person", "")).strip(),
                    str(data.get("phone", "")).strip(),
                    str(data.get("email", "")).strip(),
                    str(data.get("address", "")).strip(),
                ),
            )
            new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            log_activity(conn, "Supplier Added", f"Added supplier {name}")
            row = dict(conn.execute("SELECT * FROM suppliers WHERE id = ?", (new_id,)).fetchone())
        return jsonify({"supplier": row, "message": "Supplier added successfully."}), 201
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/medicines", methods=["GET", "POST"])
@login_required
def api_medicines():
    if request.method == "GET":
        search = request.args.get("search", "").strip()
        category = request.args.get("category", "ALL").strip()
        stock_filter = request.args.get("filter", "").strip()
        conn = get_connection()
        try:
            meds = fetch_inventory_rows(conn, search=search, category=category, stock_filter=stock_filter)
            cats = [r["category"] for r in conn.execute("SELECT DISTINCT category FROM medicines ORDER BY category").fetchall()]
            return jsonify({"medicines": meds, "categories": cats})
        finally:
            conn.close()

    data = request.get_json(silent=True) or {}
    try:
        name = str(data.get("name", "")).strip()
        barcode = str(data.get("barcode", "")).strip()
        category = str(data.get("category", "")).strip()
        batch_number = str(data.get("batch_number", "")).strip()
        medicine_code = str(data.get("medicine_code", "")).strip()
        if not name or not barcode or not category or not batch_number:
            raise ValueError("Medicine Name, Barcode, Category, and Batch Number are required.")

        qty = parse_positive_int(data.get("quantity"), "Quantity", allow_zero=True)
        min_stock = parse_positive_int(data.get("minimum_stock", 20), "Minimum Stock", allow_zero=True)
        purchase_price = parse_non_negative_float(data.get("purchase_price", 0), "Purchase Price")
        selling_price = parse_non_negative_float(data.get("selling_price", 0), "Selling Price")
        mfg_date, exp_date = validate_dates(data.get("manufacturing_date"), data.get("expiry_date"))

        temp_min = float(data.get("storage_temp_min", 15.0))
        temp_max = float(data.get("storage_temp_max", 25.0))
        if temp_max <= temp_min:
            raise ValueError("Storage max temperature must exceed min temperature.")
        hum_max = float(data.get("storage_humidity_max", 65.0))
        storage_profile = str(data.get("storage_profile", f"Custom ({temp_min}-{temp_max}°C)")).strip()

        supplier_id = data.get("supplier_id")
        if supplier_id in ("", None):
            supplier_id = None
        else:
            supplier_id = int(supplier_id)

        with transaction() as conn:
            dup_bc = conn.execute("SELECT id, name FROM medicines WHERE barcode = ?", (barcode,)).fetchone()
            if dup_bc:
                return jsonify({"error": f"Duplicate barcode! '{barcode}' is already assigned to {dup_bc['name']}."}), 409

            if not medicine_code:
                max_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1001 FROM medicines").fetchone()[0]
                medicine_code = f"MED-{max_id}"

            dup_code = conn.execute("SELECT id FROM medicines WHERE medicine_code = ?", (medicine_code,)).fetchone()
            if dup_code:
                return jsonify({"error": f"Medicine ID '{medicine_code}' already exists."}), 409

            conn.execute(
                """
                INSERT INTO medicines (
                    medicine_code, name, barcode, category, supplier_id,
                    minimum_stock, purchase_price, selling_price,
                    storage_temp_min, storage_temp_max, storage_humidity_max,
                    storage_profile, description
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    medicine_code, name, barcode, category, supplier_id,
                    min_stock, purchase_price, selling_price,
                    temp_min, temp_max, hum_max, storage_profile,
                    str(data.get("description", "")).strip(),
                ),
            )
            med_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                """
                INSERT INTO medicine_batches (
                    medicine_id, batch_number, quantity, manufacturing_date,
                    expiry_date, purchase_price, selling_price
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (med_id, batch_number, qty, mfg_date, exp_date, purchase_price, selling_price),
            )
            sync_inventory_alerts(conn)
            log_activity(conn, "Medicine Added", f"Added {name} ({medicine_code}), Batch {batch_number}, Qty {qty}")

        return jsonify({"message": f"Medicine '{name}' added successfully.", "medicine_id": med_id}), 201
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    except Exception as exc:
        return jsonify({"error": f"Database error: {exc}"}), 500


@app.route("/api/medicines/<int:med_id>", methods=["GET", "PUT", "DELETE"])
@login_required
def api_medicine_detail(med_id: int):
    if request.method == "GET":
        conn = get_connection()
        try:
            meds = [m for m in fetch_inventory_rows(conn) if m["id"] == med_id]
            if not meds:
                return jsonify({"error": "Medicine not found."}), 404
            batches = [
                dict(b)
                for b in conn.execute(
                    "SELECT * FROM medicine_batches WHERE medicine_id = ? AND is_active = 1 ORDER BY expiry_date ASC",
                    (med_id,),
                ).fetchall()
            ]
            settings = get_settings_dict(conn)
            warning_days = int(settings.get("expiry_warning_days", 30))
            for b in batches:
                status, days_left = classify_expiry(b["expiry_date"], warning_days)
                b["expiry_status"] = status
                b["days_to_expiry"] = days_left
            return jsonify({"medicine": meds[0], "batches": batches})
        finally:
            conn.close()

    if request.method == "PUT":
        data = request.get_json(silent=True) or {}
        try:
            name = str(data.get("name", "")).strip()
            barcode = str(data.get("barcode", "")).strip()
            category = str(data.get("category", "")).strip()
            if not name or not barcode or not category:
                raise ValueError("Medicine Name, Barcode, and Category are required.")

            min_stock = parse_positive_int(data.get("minimum_stock", 20), "Minimum Stock", allow_zero=True)
            purchase_price = parse_non_negative_float(data.get("purchase_price", 0), "Purchase Price")
            selling_price = parse_non_negative_float(data.get("selling_price", 0), "Selling Price")
            temp_min = float(data.get("storage_temp_min", 15.0))
            temp_max = float(data.get("storage_temp_max", 25.0))
            if temp_max <= temp_min:
                raise ValueError("Storage max temperature must exceed min temperature.")
            hum_max = float(data.get("storage_humidity_max", 65.0))
            storage_profile = str(data.get("storage_profile", f"Custom ({temp_min}-{temp_max}°C)")).strip()
            supplier_id = int(data["supplier_id"]) if data.get("supplier_id") not in ("", None) else None

            with transaction() as conn:
                existing = conn.execute("SELECT id FROM medicines WHERE id = ?", (med_id,)).fetchone()
                if not existing:
                    return jsonify({"error": "Medicine not found."}), 404
                dup = conn.execute(
                    "SELECT id, name FROM medicines WHERE barcode = ? AND id != ?",
                    (barcode, med_id),
                ).fetchone()
                if dup:
                    return jsonify({"error": f"Duplicate barcode! '{barcode}' is already used by {dup['name']}."}), 409

                conn.execute(
                    """
                    UPDATE medicines
                    SET name = ?, barcode = ?, category = ?, supplier_id = ?,
                        minimum_stock = ?, purchase_price = ?, selling_price = ?,
                        storage_temp_min = ?, storage_temp_max = ?, storage_humidity_max = ?,
                        storage_profile = ?, description = ?, updated_at = datetime('now', 'localtime')
                    WHERE id = ?
                    """,
                    (
                        name, barcode, category, supplier_id,
                        min_stock, purchase_price, selling_price,
                        temp_min, temp_max, hum_max, storage_profile,
                        str(data.get("description", "")).strip(), med_id,
                    ),
                )

                # Optionally update primary batch quantity/dates if supplied from unified edit modal
                if data.get("batch_number") and data.get("manufacturing_date") and data.get("expiry_date") and data.get("quantity") is not None:
                    qty = parse_positive_int(data.get("quantity"), "Quantity", allow_zero=True)
                    mfg_date, exp_date = validate_dates(data.get("manufacturing_date"), data.get("expiry_date"))
                    b_no = str(data.get("batch_number")).strip()
                    first_batch = conn.execute(
                        "SELECT id FROM medicine_batches WHERE medicine_id = ? AND is_active = 1 ORDER BY expiry_date ASC LIMIT 1",
                        (med_id,),
                    ).fetchone()
                    if first_batch:
                        conn.execute(
                            """
                            UPDATE medicine_batches
                            SET batch_number = ?, quantity = ?, manufacturing_date = ?, expiry_date = ?,
                                purchase_price = ?, selling_price = ?
                            WHERE id = ?
                            """,
                            (b_no, qty, mfg_date, exp_date, purchase_price, selling_price, first_batch["id"]),
                        )

                sync_inventory_alerts(conn)
                log_activity(conn, "Medicine Updated", f"Updated {name} (ID #{med_id})")
            return jsonify({"message": f"Medicine '{name}' updated successfully."})
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    # DELETE
    with transaction() as conn:
        med = conn.execute("SELECT name FROM medicines WHERE id = ?", (med_id,)).fetchone()
        if not med:
            return jsonify({"error": "Medicine not found."}), 404
        sales_ref = conn.execute("SELECT COUNT(*) FROM sale_items WHERE medicine_id = ?", (med_id,)).fetchone()[0]
        if sales_ref > 0:
            return jsonify({
                "error": f"Cannot delete '{med['name']}' because it is linked to {sales_ref} recorded sales items. Set batch quantities to 0 instead."
            }), 409
        conn.execute("DELETE FROM medicines WHERE id = ?", (med_id,))
        log_activity(conn, "Medicine Deleted", f"Deleted {med['name']} (ID #{med_id})")
    return jsonify({"message": f"Medicine '{med['name']}' deleted."})


@app.route("/api/medicines/<int:med_id>/batches", methods=["POST"])
@login_required
def api_add_batch(med_id: int):
    data = request.get_json(silent=True) or {}
    try:
        b_no = str(data.get("batch_number", "")).strip()
        if not b_no:
            raise ValueError("Batch Number is required.")
        qty = parse_positive_int(data.get("quantity"), "Quantity", allow_zero=False)
        mfg_date, exp_date = validate_dates(data.get("manufacturing_date"), data.get("expiry_date"))

        with transaction() as conn:
            med = conn.execute("SELECT * FROM medicines WHERE id = ?", (med_id,)).fetchone()
            if not med:
                return jsonify({"error": "Medicine not found."}), 404
            dup = conn.execute(
                "SELECT id FROM medicine_batches WHERE medicine_id = ? AND batch_number = ?",
                (med_id, b_no),
            ).fetchone()
            if dup:
                return jsonify({"error": f"Batch '{b_no}' already exists for this medicine."}), 409

            buy = parse_non_negative_float(data.get("purchase_price", med["purchase_price"]), "Purchase Price")
            sell = parse_non_negative_float(data.get("selling_price", med["selling_price"]), "Selling Price")
            conn.execute(
                """
                INSERT INTO medicine_batches (
                    medicine_id, batch_number, quantity, manufacturing_date, expiry_date, purchase_price, selling_price
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (med_id, b_no, qty, mfg_date, exp_date, buy, sell),
            )
            sync_inventory_alerts(conn)
            log_activity(conn, "Batch Added", f"Added batch {b_no} (+{qty}) to {med['name']}")
        return jsonify({"message": f"Batch {b_no} added successfully."}), 201
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400


@app.route("/api/batches/<int:batch_id>", methods=["PUT", "DELETE"])
@login_required
def api_batch_modify(batch_id: int):
    if request.method == "DELETE":
        with transaction() as conn:
            batch = conn.execute(
                "SELECT b.*, m.name FROM medicine_batches b JOIN medicines m ON m.id = b.medicine_id WHERE b.id = ?",
                (batch_id,),
            ).fetchone()
            if not batch:
                return jsonify({"error": "Batch not found."}), 404
            conn.execute("UPDATE medicine_batches SET is_active = 0, quantity = 0 WHERE id = ?", (batch_id,))
            sync_inventory_alerts(conn)
            log_activity(conn, "Batch Retired", f"Retired batch {batch['batch_number']} of {batch['name']}")
        return jsonify({"message": f"Batch {batch['batch_number']} retired."})

    data = request.get_json(silent=True) or {}
    try:
        qty = parse_positive_int(data.get("quantity"), "Quantity", allow_zero=True)
        with transaction() as conn:
            batch = conn.execute(
                "SELECT b.*, m.name FROM medicine_batches b JOIN medicines m ON m.id = b.medicine_id WHERE b.id = ?",
                (batch_id,),
            ).fetchone()
            if not batch:
                return jsonify({"error": "Batch not found."}), 404
            conn.execute("UPDATE medicine_batches SET quantity = ? WHERE id = ?", (qty, batch_id))
            sync_inventory_alerts(conn)
            log_activity(conn, "Batch Stock Adjusted", f"Set batch {batch['batch_number']} of {batch['name']} to {qty}")
        return jsonify({"message": "Batch quantity updated."})
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400


# ---------------------------------------------------------------------------
# Barcode Scanner APIs (USB HID Wedge + Manual Entry)
# ---------------------------------------------------------------------------

@app.route("/api/barcode/<path:barcode>")
@login_required
def api_barcode_lookup(barcode: str):
    code = barcode.strip()
    if not code:
        return jsonify({"error": "Barcode value is empty."}), 400
    conn = get_connection()
    try:
        med = conn.execute("SELECT id FROM medicines WHERE barcode = ?", (code,)).fetchone()
        if not med:
            return jsonify({"error": f"Unknown barcode '{code}'. No matching medicine in database."}), 404

        med_info = [m for m in fetch_inventory_rows(conn) if m["id"] == med["id"]][0]
        batches = [
            dict(b)
            for b in conn.execute(
                "SELECT * FROM medicine_batches WHERE medicine_id = ? AND is_active = 1 ORDER BY expiry_date ASC",
                (med["id"],),
            ).fetchall()
        ]
        settings = get_settings_dict(conn)
        warning_days = int(settings.get("expiry_warning_days", 30))
        for b in batches:
            status, days_left = classify_expiry(b["expiry_date"], warning_days)
            b["expiry_status"] = status
            b["days_to_expiry"] = days_left

        return jsonify({"medicine": med_info, "batches": batches})
    finally:
        conn.close()


@app.route("/api/barcode/stock-update", methods=["POST"])
@login_required
def api_barcode_stock_update():
    data = request.get_json(silent=True) or {}
    barcode = str(data.get("barcode", "")).strip()
    action = str(data.get("action", "add")).strip().lower()
    batch_id = data.get("batch_id")

    if action not in ("add", "deduct"):
        return jsonify({"error": "Action must be 'add' or 'deduct'."}), 400

    try:
        qty = parse_positive_int(data.get("quantity"), "Quantity", allow_zero=False)
        with transaction() as conn:
            med = conn.execute("SELECT * FROM medicines WHERE barcode = ?", (barcode,)).fetchone()
            if not med:
                return jsonify({"error": f"Unknown barcode '{barcode}'."}), 404

            today_str = date.today().isoformat()
            if action == "add":
                if batch_id:
                    batch = conn.execute(
                        "SELECT * FROM medicine_batches WHERE id = ? AND medicine_id = ? AND is_active = 1",
                        (int(batch_id), med["id"]),
                    ).fetchone()
                else:
                    batch = conn.execute(
                        "SELECT * FROM medicine_batches WHERE medicine_id = ? AND is_active = 1 AND expiry_date >= ? ORDER BY expiry_date DESC LIMIT 1",
                        (med["id"], today_str),
                    ).fetchone()
                if not batch:
                    return jsonify({"error": "No valid non-expired batch found. Add a new batch in Inventory."}), 400
                conn.execute("UPDATE medicine_batches SET quantity = quantity + ? WHERE id = ?", (qty, batch["id"]))
                msg = f"Added {qty} units to {med['name']} (Batch {batch['batch_number']})."
                log_activity(conn, "Barcode Stock In", msg)
            else:
                # Deduct using FEFO across non-expired batches
                usable_batches = conn.execute(
                    "SELECT * FROM medicine_batches WHERE medicine_id = ? AND is_active = 1 AND quantity > 0 AND expiry_date >= ? ORDER BY expiry_date ASC",
                    (med["id"], today_str),
                ).fetchall()
                total_usable = sum(b["quantity"] for b in usable_batches)
                if total_usable < qty:
                    return jsonify({
                        "error": f"Insufficient non-expired stock for {med['name']}. Available usable stock: {total_usable}."
                    }), 400
                remaining = qty
                for b in usable_batches:
                    if remaining <= 0:
                        break
                    take = min(remaining, b["quantity"])
                    conn.execute("UPDATE medicine_batches SET quantity = quantity - ? WHERE id = ?", (take, b["id"]))
                    remaining -= take
                msg = f"Deducted {qty} units from {med['name']} via barcode scan."
                log_activity(conn, "Barcode Stock Out", msg)

            sync_inventory_alerts(conn)
        return jsonify({"message": msg})
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400


# ---------------------------------------------------------------------------
# Expiry & Low Stock APIs
# ---------------------------------------------------------------------------

@app.route("/api/expiry")
@login_required
def api_expiry():
    conn = get_connection()
    try:
        settings = get_settings_dict(conn)
        warning_days = int(settings.get("expiry_warning_days", 30))
        rows = conn.execute(
            """
            SELECT b.id AS batch_id, b.batch_number, b.quantity, b.manufacturing_date, b.expiry_date,
                   b.purchase_price, b.selling_price,
                   m.id AS medicine_id, m.medicine_code, m.name AS medicine_name, m.barcode, m.category,
                   COALESCE(s.name, 'Unassigned') AS supplier_name
            FROM medicine_batches b
            JOIN medicines m ON m.id = b.medicine_id
            LEFT JOIN suppliers s ON s.id = m.supplier_id
            WHERE b.is_active = 1 AND b.quantity > 0
            ORDER BY b.expiry_date ASC
            """
        ).fetchall()

        expired, near_expiry, valid = [], [], []
        for r in rows:
            item = dict(r)
            status, days_left = classify_expiry(item["expiry_date"], warning_days)
            item["expiry_status"] = status
            item["days_remaining"] = days_left
            item["stock_value"] = round(item["quantity"] * item["purchase_price"], 2)
            if status == "Expired":
                expired.append(item)
            elif status == "Near Expiry":
                near_expiry.append(item)
            else:
                valid.append(item)

        return jsonify({
            "warning_days": warning_days,
            "summary": {
                "expired_batches": len(expired),
                "expired_units": sum(x["quantity"] for x in expired),
                "near_expiry_batches": len(near_expiry),
                "near_expiry_units": sum(x["quantity"] for x in near_expiry),
                "valid_batches": len(valid),
            },
            "expired": expired,
            "near_expiry": near_expiry,
            "valid": valid,
        })
    finally:
        conn.close()


@app.route("/api/low-stock")
@login_required
def api_low_stock():
    conn = get_connection()
    try:
        low_meds = fetch_inventory_rows(conn, stock_filter="low")
        for m in low_meds:
            deficit = max(0, m["minimum_stock"] - m["usable_quantity"])
            # Recommend at least 2x minimum_stock minus current usable stock
            m["deficit"] = deficit
            m["suggested_reorder"] = max(deficit + m["minimum_stock"], 10)
            m["estimated_cost"] = round(m["suggested_reorder"] * m["purchase_price"], 2)
        return jsonify({
            "low_stock_medicines": low_meds,
            "count": len(low_meds),
            "total_estimated_reorder_cost": round(sum(m["estimated_cost"] for m in low_meds), 2),
        })
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# IoT ESP32 APIs (Hardware + Clearly Separated Simulation)
# ---------------------------------------------------------------------------

def _process_sensor_reading(conn, device_id: str, temp: float, humidity: float, source: str, ip_addr: Optional[str], rssi: Optional[int], fw: Optional[str]) -> Dict[str, Any]:
    settings = get_settings_dict(conn)
    t_min = float(settings.get("temp_min", 15.0))
    t_max = float(settings.get("temp_max", 25.0))
    h_max = float(settings.get("humidity_max", 65.0))

    temp_alert = temp < t_min or temp > t_max
    hum_alert = humidity > h_max
    any_alert = temp_alert or hum_alert

    # Check per-medicine storage threshold violations in active inventory
    violated = conn.execute(
        """
        SELECT m.name, m.storage_temp_min, m.storage_temp_max, m.storage_humidity_max
        FROM medicines m
        JOIN medicine_batches b ON b.medicine_id = m.id
        WHERE b.is_active = 1 AND b.quantity > 0
          AND (? < m.storage_temp_min OR ? > m.storage_temp_max OR ? > m.storage_humidity_max)
        GROUP BY m.id
        """,
        (temp, temp, humidity),
    ).fetchall()
    violated_names = [v["name"] for v in violated]

    conn.execute(
        """
        INSERT INTO sensor_readings (device_id, temperature, humidity, source, temp_alert, humidity_alert)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (device_id, round(temp, 2), round(humidity, 2), source, int(temp_alert), int(hum_alert)),
    )
    reading_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Only update real hardware device_status when source == 'hardware'
    if source == "hardware":
        conn.execute(
            """
            INSERT INTO device_status (
                device_id, device_name, status, source, ip_address, wifi_rssi,
                firmware_version, buzzer_active, led_active, last_seen, updated_at
            ) VALUES (?, 'Primary Medicine Storage Node', 'online', 'hardware', ?, ?, ?, ?, ?, datetime('now', 'localtime'), datetime('now', 'localtime'))
            ON CONFLICT(device_id) DO UPDATE SET
                status = 'online',
                source = 'hardware',
                ip_address = COALESCE(excluded.ip_address, device_status.ip_address),
                wifi_rssi = COALESCE(excluded.wifi_rssi, device_status.wifi_rssi),
                firmware_version = COALESCE(excluded.firmware_version, device_status.firmware_version),
                buzzer_active = excluded.buzzer_active,
                led_active = excluded.led_active,
                last_seen = datetime('now', 'localtime'),
                updated_at = datetime('now', 'localtime')
            """,
            (device_id, ip_addr, rssi, fw, int(any_alert), int(any_alert)),
        )

    if any_alert:
        prefix = "[SIMULATION] " if source == "simulation" else ""
        reasons = []
        if temp_alert:
            reasons.append(f"Temp {temp:.1f}°C outside [{t_min:.1f}, {t_max:.1f}]°C")
        if hum_alert:
            reasons.append(f"Humidity {humidity:.1f}% > {h_max:.1f}%")
        alert_type = "temperature" if temp_alert else "humidity"
        conn.execute(
            """
            INSERT INTO alerts (alert_type, severity, title, message, device_id, source)
            VALUES (?, 'critical', ?, ?, ?, ?)
            """,
            (
                alert_type,
                f"{prefix}Storage Environment Alert ({device_id})",
                "; ".join(reasons) + (f" | Affected medicines: {', '.join(violated_names[:4])}" if violated_names else ""),
                device_id,
                source,
            ),
        )

    return {
        "status": "ok",
        "reading_id": reading_id,
        "device_id": device_id,
        "source": source,
        "temperature": round(temp, 2),
        "humidity": round(humidity, 2),
        "temp_min": t_min,
        "temp_max": t_max,
        "humidity_max": h_max,
        "temp_alert": temp_alert,
        "humidity_alert": hum_alert,
        "alert": any_alert,
        "buzzer": any_alert,
        "led": any_alert,
        "violated_medicines": violated_names,
        "message": "Threshold exceeded! Activate buzzer." if any_alert else "Storage conditions within configured limits.",
    }


@app.route("/api/sensor-data", methods=["POST"])
def api_sensor_data_post():
    """
    ESP32 hardware endpoint (protected by X-API-Key).
    Expects JSON: {"device_id": "ESP32-STORAGE-01", "temperature": 23.4, "humidity": 52.0}
    """
    if not verify_iot_api_key():
        return jsonify({"error": "Unauthorized device. Missing or invalid X-API-Key."}), 401

    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Invalid JSON payload."}), 400

    try:
        temp = float(data["temperature"])
        humidity = float(data["humidity"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Fields 'temperature' and 'humidity' must be valid numbers."}), 400

    if not (-40.0 <= temp <= 85.0) or not (0.0 <= humidity <= 100.0):
        return jsonify({"error": "Sensor reading out of physical DHT11/DHT22 bounds."}), 400

    device_id = str(data.get("device_id", "ESP32-STORAGE-01")).strip()[:40] or "ESP32-STORAGE-01"
    source = "simulation" if str(data.get("source", "hardware")).lower() == "simulation" else "hardware"
    ip_addr = str(data.get("ip_address") or request.remote_addr or "")[:45]
    rssi = int(data["wifi_rssi"]) if data.get("wifi_rssi") is not None else None
    fw = str(data.get("firmware_version", ""))[:32] or None

    with transaction() as conn:
        result = _process_sensor_reading(conn, device_id, temp, humidity, source, ip_addr, rssi, fw)
    return jsonify(result), 201


@app.route("/api/iot/simulate", methods=["POST"])
@login_required
def api_iot_simulate():
    """Authenticated web UI simulation endpoint (never marks hardware ESP32 online)."""
    data = request.get_json(silent=True) or {}
    try:
        temp = float(data.get("temperature", 22.5))
        humidity = float(data.get("humidity", 54.0))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid simulated temperature or humidity."}), 400

    if not (-40.0 <= temp <= 85.0) or not (0.0 <= humidity <= 100.0):
        return jsonify({"error": "Simulated values must stay within -40..85°C and 0..100%."}), 400

    with transaction() as conn:
        result = _process_sensor_reading(conn, "SIMULATED-NODE", temp, humidity, "simulation", None, None, None)
        log_activity(conn, "IoT Simulation Reading", f"Simulated {temp:.1f}°C, {humidity:.1f}% RH")
    return jsonify(result), 201


@app.route("/api/sensor-data/latest")
@login_required
def api_sensor_data_latest():
    conn = get_connection()
    try:
        settings = get_settings_dict(conn)
        hw = conn.execute("SELECT * FROM sensor_readings WHERE source = 'hardware' ORDER BY id DESC LIMIT 1").fetchone()
        sim = conn.execute("SELECT * FROM sensor_readings WHERE source = 'simulation' ORDER BY id DESC LIMIT 1").fetchone()
        return jsonify({
            "hardware_latest": dict(hw) if hw else None,
            "simulation_latest": dict(sim) if sim else None,
            "thresholds": {
                "storage_profile": settings.get("storage_profile", "Room Temperature (15-25°C)"),
                "temp_min": float(settings.get("temp_min", 15.0)),
                "temp_max": float(settings.get("temp_max", 25.0)),
                "humidity_max": float(settings.get("humidity_max", 65.0)),
            },
        })
    finally:
        conn.close()


@app.route("/api/sensor-data/history")
@login_required
def api_sensor_data_history():
    source = request.args.get("source", "hardware")
    limit = min(int(request.args.get("limit", 40)), 200)
    conn = get_connection()
    try:
        if source in ("hardware", "simulation"):
            rows = conn.execute(
                "SELECT * FROM sensor_readings WHERE source = ? ORDER BY id DESC LIMIT ?",
                (source, limit),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM sensor_readings ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        items = [dict(r) for r in reversed(rows)]
        return jsonify({"readings": items, "source": source})
    finally:
        conn.close()


@app.route("/api/device/status")
@login_required
def api_device_status():
    conn = get_connection()
    try:
        settings = get_settings_dict(conn)
        timeout_sec = int(settings.get("device_offline_timeout_sec", 30))
        row = conn.execute("SELECT * FROM device_status WHERE device_id = 'ESP32-STORAGE-01'").fetchone()
        return jsonify({
            "device": compute_device_online_state(row, timeout_sec=timeout_sec),
            "offline_timeout_sec": timeout_sec,
        })
    finally:
        conn.close()


@app.route("/api/iot/thresholds", methods=["POST"])
@login_required
def api_iot_thresholds():
    data = request.get_json(silent=True) or {}
    try:
        t_min = float(data["temp_min"])
        t_max = float(data["temp_max"])
        h_max = float(data["humidity_max"])
        profile = str(data.get("storage_profile", f"Custom ({t_min:.1f}-{t_max:.1f}°C)")).strip()
        if t_max <= t_min:
            return jsonify({"error": "Maximum temperature must be higher than minimum temperature."}), 400
        if not (10.0 <= h_max <= 100.0):
            return jsonify({"error": "Maximum humidity must be between 10% and 100%."}), 400

        with transaction() as conn:
            for k, v in [("storage_profile", profile), ("temp_min", f"{t_min:.1f}"), ("temp_max", f"{t_max:.1f}"), ("humidity_max", f"{h_max:.1f}")]:
                conn.execute(
                    "UPDATE system_settings SET setting_value = ?, updated_at = datetime('now', 'localtime') WHERE setting_key = ?",
                    (v, k),
                )
            log_activity(conn, "IoT Thresholds Updated", f"Profile '{profile}': {t_min}°C–{t_max}°C, Max RH {h_max}%")
        return jsonify({"message": "Storage temperature and humidity thresholds updated."})
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Provide numeric temp_min, temp_max, and humidity_max values."}), 400


# ---------------------------------------------------------------------------
# AI Demand Prediction APIs
# ---------------------------------------------------------------------------

@app.route("/api/ai/forecast")
@login_required
def api_ai_forecast_all():
    horizon = int(request.args.get("horizon", 14))
    forecasts = forecast_all_medicines(horizon_days=horizon)
    return jsonify({"horizon_days": horizon, "forecasts": forecasts})


@app.route("/api/ai/forecast/<int:med_id>")
@login_required
def api_ai_forecast_one(med_id: int):
    horizon = int(request.args.get("horizon", 14))
    try:
        result = forecast_medicine_demand(med_id, horizon_days=horizon)
        return jsonify(result)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 404


# ---------------------------------------------------------------------------
# Sales Management APIs (with strict expiry & stock transaction protection)
# ---------------------------------------------------------------------------

@app.route("/api/sales", methods=["GET", "POST"])
@login_required
def api_sales():
    if request.method == "GET":
        include_sample = request.args.get("include_sample", "0") == "1"
        conn = get_connection()
        try:
            where_clause = "" if include_sample else "WHERE s.is_sample = 0"
            sales_rows = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT s.*, u.username AS sold_by_username,
                           GROUP_CONCAT(m.name || ' ×' || si.quantity, ', ') AS items_summary
                    FROM sales s
                    LEFT JOIN users u ON u.id = s.sold_by
                    LEFT JOIN sale_items si ON si.sale_id = s.id
                    LEFT JOIN medicines m ON m.id = si.medicine_id
                    {where_clause}
                    GROUP BY s.id
                    ORDER BY s.id DESC
                    LIMIT 100
                    """
                ).fetchall()
            ]
            today_str = date.today().isoformat()
            month_prefix = today_str[:7]
            daily_totals = conn.execute(
                "SELECT COALESCE(SUM(total_amount), 0) AS rev, COALESCE(SUM(total_items), 0) AS units, COUNT(*) AS cnt FROM sales WHERE substr(sale_date, 1, 10) = ? AND is_sample = 0",
                (today_str,),
            ).fetchone()
            monthly_totals = conn.execute(
                "SELECT COALESCE(SUM(total_amount), 0) AS rev, COALESCE(SUM(total_items), 0) AS units, COUNT(*) AS cnt FROM sales WHERE substr(sale_date, 1, 7) = ? AND is_sample = 0",
                (month_prefix,),
            ).fetchone()
            return jsonify({
                "sales": sales_rows,
                "daily_summary": dict(daily_totals),
                "monthly_summary": dict(monthly_totals),
            })
        finally:
            conn.close()

    data = request.get_json(silent=True) or {}
    customer_name = str(data.get("customer_name", "Walk-in Patient")).strip() or "Walk-in Patient"
    items = data.get("items") or []
    if not isinstance(items, list) or len(items) == 0:
        return jsonify({"error": "Add at least one medicine item to record a sale."}), 400

    try:
        with transaction() as conn:
            today_str = date.today().isoformat()
            invoice_no = f"INV-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.randbelow(900) + 100}"
            conn.execute(
                """
                INSERT INTO sales (invoice_number, customer_name, total_amount, total_items, sold_by, is_sample)
                VALUES (?, ?, 0, 0, ?, 0)
                """,
                (invoice_no, customer_name, session.get("user_id")),
            )
            sale_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            grand_total = 0.0
            total_units = 0

            for entry in items:
                med_id = int(entry["medicine_id"])
                qty_req = parse_positive_int(entry["quantity"], "Sale quantity", allow_zero=False)

                med = conn.execute("SELECT * FROM medicines WHERE id = ?", (med_id,)).fetchone()
                if not med:
                    raise ValueError(f"Medicine ID {med_id} does not exist.")

                # Check non-expired batches only (strictly prevent expired sales!)
                usable_batches = conn.execute(
                    """
                    SELECT * FROM medicine_batches
                    WHERE medicine_id = ? AND is_active = 1 AND quantity > 0 AND expiry_date >= ?
                    ORDER BY expiry_date ASC
                    """,
                    (med_id, today_str),
                ).fetchall()

                available_usable = sum(b["quantity"] for b in usable_batches)
                if available_usable == 0:
                    expired_qty = conn.execute(
                        "SELECT COALESCE(SUM(quantity), 0) FROM medicine_batches WHERE medicine_id = ? AND is_active = 1 AND expiry_date < ?",
                        (med_id, today_str),
                    ).fetchone()[0]
                    if expired_qty > 0:
                        raise ValueError(f"SALE BLOCKED: '{med['name']}' only has expired stock ({expired_qty} units) and cannot be sold!")
                    raise ValueError(f"'{med['name']}' is out of stock.")

                if qty_req > available_usable:
                    raise ValueError(f"Cannot sell {qty_req} units of '{med['name']}'. Only {available_usable} non-expired units available.")

                remaining = qty_req
                for b in usable_batches:
                    if remaining <= 0:
                        break
                    take = min(remaining, b["quantity"])
                    unit_price = float(b["selling_price"] or med["selling_price"])
                    subtotal = round(take * unit_price, 2)
                    conn.execute("UPDATE medicine_batches SET quantity = quantity - ? WHERE id = ?", (take, b["id"]))
                    conn.execute(
                        """
                        INSERT INTO sale_items (sale_id, medicine_id, batch_id, batch_number, quantity, unit_price, subtotal)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (sale_id, med_id, b["id"], b["batch_number"], take, unit_price, subtotal),
                    )
                    grand_total += subtotal
                    total_units += take
                    remaining -= take

            conn.execute(
                "UPDATE sales SET total_amount = ?, total_items = ? WHERE id = ?",
                (round(grand_total, 2), total_units, sale_id),
            )
            sync_inventory_alerts(conn)
            log_activity(conn, "Sale Recorded", f"Invoice {invoice_no}: {total_units} items, ₹{grand_total:.2f}")

        return jsonify({
            "message": f"Sale {invoice_no} recorded successfully.",
            "invoice_number": invoice_no,
            "total_amount": round(grand_total, 2),
            "total_items": total_units,
        }), 201
    except (ValueError, KeyError, TypeError) as ve:
        return jsonify({"error": str(ve)}), 400


# ---------------------------------------------------------------------------
# Reports & CSV Export APIs
# ---------------------------------------------------------------------------

def _build_report_data(report_type: str) -> Tuple[str, List[str], List[List[Any]]]:
    conn = get_connection()
    try:
        if report_type == "inventory":
            meds = fetch_inventory_rows(conn)
            headers = ["Medicine ID", "Name", "Barcode", "Category", "Supplier", "Batch", "Usable Stock", "Expired Stock", "Min Stock", "Buy Price", "Sell Price", "Nearest Expiry", "Storage Profile"]
            rows = [
                [m["medicine_code"], m["name"], m["barcode"], m["category"], m["supplier_name"], m["primary_batch_number"] or "-",
                 m["usable_quantity"], m["expired_quantity"], m["minimum_stock"], m["purchase_price"], m["selling_price"],
                 m["nearest_expiry_date"] or "-", m["storage_profile"]]
                for m in meds
            ]
            return "Inventory Report", headers, rows

        if report_type == "expiry":
            settings = get_settings_dict(conn)
            warn_days = int(settings.get("expiry_warning_days", 30))
            batches = conn.execute(
                """
                SELECT m.medicine_code, m.name, b.batch_number, b.quantity, b.manufacturing_date, b.expiry_date, m.purchase_price
                FROM medicine_batches b JOIN medicines m ON m.id = b.medicine_id
                WHERE b.is_active = 1 AND b.quantity > 0 ORDER BY b.expiry_date ASC
                """
            ).fetchall()
            headers = ["Medicine ID", "Medicine Name", "Batch Number", "Quantity", "Mfg Date", "Expiry Date", "Status", "Days Remaining", "Stock Value"]
            rows = []
            for b in batches:
                st, dl = classify_expiry(b["expiry_date"], warn_days)
                rows.append([b["medicine_code"], b["name"], b["batch_number"], b["quantity"], b["manufacturing_date"], b["expiry_date"], st, dl, round(b["quantity"] * b["purchase_price"], 2)])
            return "Expiry Management Report", headers, rows

        if report_type == "low_stock":
            meds = fetch_inventory_rows(conn, stock_filter="low")
            headers = ["Medicine ID", "Medicine Name", "Category", "Supplier", "Supplier Phone", "Usable Stock", "Min Stock", "Suggested Reorder", "Est. Cost"]
            rows = []
            for m in meds:
                sug = max((m["minimum_stock"] - m["usable_quantity"]) + m["minimum_stock"], 10)
                rows.append([m["medicine_code"], m["name"], m["category"], m["supplier_name"], m["supplier_phone"], m["usable_quantity"], m["minimum_stock"], sug, round(sug * m["purchase_price"], 2)])
            return "Low Stock Reorder Report", headers, rows

        if report_type == "sales":
            sales = conn.execute(
                """
                SELECT s.invoice_number, s.sale_date, s.customer_name, s.total_items, s.total_amount,
                       CASE WHEN s.is_sample = 1 THEN 'Sample' ELSE 'Live' END AS record_type,
                       GROUP_CONCAT(m.name || ' x' || si.quantity, '; ') AS items
                FROM sales s
                LEFT JOIN sale_items si ON si.sale_id = s.id
                LEFT JOIN medicines m ON m.id = si.medicine_id
                GROUP BY s.id ORDER BY s.sale_date DESC LIMIT 200
                """
            ).fetchall()
            headers = ["Invoice #", "Sale Date", "Customer", "Total Items", "Total Amount", "Record Type", "Items"]
            rows = [[s["invoice_number"], s["sale_date"], s["customer_name"], s["total_items"], s["total_amount"], s["record_type"], s["items"] or ""] for s in sales]
            return "Sales Transaction Report", headers, rows

        if report_type == "iot":
            readings = conn.execute(
                "SELECT id, device_id, temperature, humidity, source, temp_alert, humidity_alert, recorded_at FROM sensor_readings ORDER BY id DESC LIMIT 200"
            ).fetchall()
            headers = ["Reading ID", "Device ID", "Temperature (°C)", "Humidity (%)", "Source", "Temp Alert", "Humidity Alert", "Recorded At"]
            rows = [[r["id"], r["device_id"], r["temperature"], r["humidity"], r["source"].upper(), "YES" if r["temp_alert"] else "NO", "YES" if r["humidity_alert"] else "NO", r["recorded_at"]] for r in readings]
            return "IoT Environment Sensor Report", headers, rows

        if report_type == "ai_demand":
            forecasts = forecast_all_medicines(horizon_days=14)
            headers = ["Medicine ID", "Medicine Name", "Usable Stock", "Min Stock", "14-Day Forecast", "Avg Daily", "Suggested Reorder", "Trend", "Confidence", "Data Origin"]
            rows = [
                [f["medicine_code"], f["medicine_name"], f["usable_stock"], f["minimum_stock"], f["predicted_total_demand"],
                 f["avg_daily_forecast"], f["suggested_reorder_qty"], f["trend"], f"{f['confidence_label']} ({f['confidence_score']}%)", f["data_origin"]]
                for f in forecasts
            ]
            return "AI 14-Day Demand Forecast Report", headers, rows

        raise ValueError("Unsupported report type.")
    finally:
        conn.close()


@app.route("/api/reports/<report_type>")
@login_required
def api_reports(report_type: str):
    try:
        title, headers, rows = _build_report_data(report_type)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 404

    if request.args.get("format") == "csv":
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
        csv_bytes = output.getvalue().encode("utf-8-sig")
        filename = f"{report_type}_report_{date.today().isoformat()}.csv"
        return Response(
            csv_bytes,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    return jsonify({"title": title, "headers": headers, "rows": rows, "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})


# ---------------------------------------------------------------------------
# Settings & Alerts Management APIs
# ---------------------------------------------------------------------------

@app.route("/api/alerts/<int:alert_id>/resolve", methods=["POST"])
@login_required
def api_resolve_alert(alert_id: int):
    with transaction() as conn:
        conn.execute(
            "UPDATE alerts SET is_resolved = 1, resolved_at = datetime('now', 'localtime') WHERE id = ?",
            (alert_id,),
        )
    return jsonify({"message": "Alert marked as resolved."})


@app.route("/api/settings", methods=["GET", "POST"])
@login_required
def api_settings():
    if request.method == "GET":
        settings = get_settings_dict()
        # Mask API key for non-admin users; show masked/revealable only to admin
        api_key = settings.get("iot_api_key", "")
        masked = api_key[:6] + "•" * max(4, len(api_key) - 10) + api_key[-4:] if len(api_key) > 10 else "••••••••"
        return jsonify({
            "settings": {
                "pharmacy_name": settings.get("pharmacy_name", ""),
                "storage_profile": settings.get("storage_profile", "Room Temperature (15-25°C)"),
                "temp_min": float(settings.get("temp_min", 15.0)),
                "temp_max": float(settings.get("temp_max", 25.0)),
                "humidity_max": float(settings.get("humidity_max", 65.0)),
                "expiry_warning_days": int(settings.get("expiry_warning_days", 30)),
                "device_offline_timeout_sec": int(settings.get("device_offline_timeout_sec", 30)),
                "iot_api_key_masked": masked,
                "iot_api_key": api_key if session.get("role") == "admin" else None,
            },
            "is_admin": session.get("role") == "admin",
        })

    data = request.get_json(silent=True) or {}
    try:
        pharmacy_name = str(data.get("pharmacy_name", "")).strip() or "MedVault Smart Pharmacy"
        t_min = float(data.get("temp_min", 15.0))
        t_max = float(data.get("temp_max", 25.0))
        h_max = float(data.get("humidity_max", 65.0))
        warn_days = parse_positive_int(data.get("expiry_warning_days", 30), "Expiry Warning Days", allow_zero=False)
        timeout_sec = parse_positive_int(data.get("device_offline_timeout_sec", 30), "Offline Timeout", allow_zero=False)
        profile = str(data.get("storage_profile", f"Custom ({t_min:.1f}-{t_max:.1f}°C)")).strip()

        if t_max <= t_min:
            raise ValueError("Max temperature must be greater than min temperature.")

        with transaction() as conn:
            updates = [
                ("pharmacy_name", pharmacy_name),
                ("storage_profile", profile),
                ("temp_min", f"{t_min:.1f}"),
                ("temp_max", f"{t_max:.1f}"),
                ("humidity_max", f"{h_max:.1f}"),
                ("expiry_warning_days", str(warn_days)),
                ("device_offline_timeout_sec", str(timeout_sec)),
            ]
            for k, v in updates:
                conn.execute(
                    "UPDATE system_settings SET setting_value = ?, updated_at = datetime('now', 'localtime') WHERE setting_key = ?",
                    (v, k),
                )
            sync_inventory_alerts(conn)
            log_activity(conn, "Settings Updated", "Updated pharmacy & threshold settings")
        return jsonify({"message": "System settings saved successfully."})
    except (ValueError, TypeError) as ve:
        return jsonify({"error": str(ve)}), 400


@app.route("/api/settings/regenerate-api-key", methods=["POST"])
@admin_required
def api_regenerate_key():
    new_key = "MED-IOT-" + secrets.token_hex(12).upper()
    with transaction() as conn:
        conn.execute(
            "UPDATE system_settings SET setting_value = ?, updated_at = datetime('now', 'localtime') WHERE setting_key = 'iot_api_key'",
            (new_key,),
        )
        log_activity(conn, "API Key Rotated", "Regenerated ESP32 device API key")
    return jsonify({"iot_api_key": new_key, "message": "New ESP32 API key generated. Update your ESP32 firmware before reconnecting."})


@app.route("/api/settings/clear-simulated-iot", methods=["POST"])
@login_required
def api_clear_simulated_iot():
    with transaction() as conn:
        conn.execute("DELETE FROM sensor_readings WHERE source = 'simulation'")
        conn.execute("DELETE FROM alerts WHERE source = 'simulation'")
        log_activity(conn, "Cleared Simulated IoT Data", "Removed all simulated sensor readings and simulation alerts")
    return jsonify({"message": "All simulated sensor readings cleared. Hardware records untouched."})


@app.route("/api/settings/password", methods=["POST"])
@login_required
def api_change_password():
    data = request.get_json(silent=True) or {}
    current_pw = data.get("current_password", "")
    new_pw = data.get("new_password", "")
    if len(new_pw) < 6:
        return jsonify({"error": "New password must be at least 6 characters."}), 400

    with transaction() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if not user or not check_password_hash(user["password_hash"], current_pw):
            return jsonify({"error": "Current password is incorrect."}), 400
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(new_pw), user["id"]))
        log_activity(conn, "Password Changed", "User updated account password")
    return jsonify({"message": "Password updated successfully."})


# ---------------------------------------------------------------------------
# Initial Alert Sync & App Entrypoint
# ---------------------------------------------------------------------------

with transaction() as _init_conn:
    sync_inventory_alerts(_init_conn)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    # host='0.0.0.0' allows local Wi-Fi ESP32 devices to reach the Flask server!
    app.run(host="0.0.0.0", port=port, debug=False)
