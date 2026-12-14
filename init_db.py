"""
Database initialization and sample data seeding script.
Run directly (`python init_db.py`) or import `initialize_database()`.
"""

import os
import random
from datetime import date, datetime, timedelta
from werkzeug.security import generate_password_hash

from database import get_connection, init_schema, transaction


DEFAULT_SETTINGS = [
    ("pharmacy_name", "MedVault Smart Pharmacy & Cold-Chain Lab", "Display name for pharmacy and printable reports"),
    ("storage_profile", "Room Temperature (15-25°C)", "Active storage zone profile"),
    ("temp_min", "15.0", "Minimum safe storage temperature in Celsius"),
    ("temp_max", "25.0", "Maximum safe storage temperature in Celsius"),
    ("humidity_max", "65.0", "Maximum safe relative humidity percentage"),
    ("expiry_warning_days", "30", "Days before expiry to trigger Near Expiry warning"),
    ("device_offline_timeout_sec", "30", "Seconds without ESP32 heartbeat before marking Offline"),
    ("iot_api_key", os.environ.get("IOT_DEVICE_API_KEY", "MED-IOT-ESP32-2026-SECURE"), "API key required in X-API-Key header from ESP32"),
    ("simulation_enabled", "0", "Allow manual/auto simulated sensor readings when hardware is absent"),
]


def seed_database(force_reset_samples: bool = False) -> None:
    """Populate initial users, suppliers, medicines, batches, sample sales, and settings."""
    init_schema()
    today = date.today()

    with transaction() as conn:
        # 1. Settings
        for key, val, desc in DEFAULT_SETTINGS:
            conn.execute(
                """
                INSERT INTO system_settings (setting_key, setting_value, description)
                VALUES (?, ?, ?)
                ON CONFLICT(setting_key) DO NOTHING
                """,
                (key, val, desc),
            )

        # 2. Users (idempotent)
        users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if users_count == 0:
            conn.execute(
                """
                INSERT INTO users (username, full_name, email, password_hash, role)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("admin", "Dr. Priya Nair", "admin@medvault.local", generate_password_hash("Admin@123"), "admin"),
            )
            conn.execute(
                """
                INSERT INTO users (username, full_name, email, password_hash, role)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("pharmacist", "Arjun Verma", "pharmacist@medvault.local", generate_password_hash("Pharma@123"), "pharmacist"),
            )

        # 3. Default ESP32 device entry (offline until real hardware sends POST /api/sensor-data)
        conn.execute(
            """
            INSERT INTO device_status (device_id, device_name, status, source, buzzer_active, led_active)
            VALUES (?, ?, 'offline', 'hardware', 0, 0)
            ON CONFLICT(device_id) DO NOTHING
            """,
            ("ESP32-STORAGE-01", "Primary Medicine Storage Node (DHT22/DHT11)"),
        )

        # Check if medicines already exist; avoid duplicate seeding
        med_count = conn.execute("SELECT COUNT(*) FROM medicines").fetchone()[0]
        if med_count > 0 and not force_reset_samples:
            return

        # 4. Suppliers
        suppliers_data = [
            ("Cipla MedTech Distributors", "Rohan Kulkarni", "+91-9820112233", "orders@ciplamedtech.example", "Mumbai Pharma Park, MH"),
            ("Sun Pharma Logistics", "Ananya Sharma", "+91-9811445566", "supply@sunlogistics.example", "Vadodara Industrial Estate, GJ"),
            ("Apollo Cold Chain Supply", "Karthik Rajan", "+91-9840778899", "coldchain@apollosupply.example", "Chennai Bio Hub, TN"),
            ("Dr. Reddy's Healthcare", "Meera Iyer", "+91-9849223344", "dispatch@drreddys.example", "Hyderabad Genome Valley, TS"),
            ("Medline Surgical & Pharma", "Vikram Desai", "+91-9880556677", "sales@medline.example", "Bengaluru Peenya Phase 2, KA"),
        ]
        supplier_ids = {}
        for s in suppliers_data:
            conn.execute(
                """
                INSERT INTO suppliers (name, contact_person, phone, email, address)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name) DO NOTHING
                """,
                s,
            )
            row = conn.execute("SELECT id FROM suppliers WHERE name = ?", (s[0],)).fetchone()
            supplier_ids[s[0]] = row["id"]

        # 5. Medicines & Batches
        # (code, name, barcode, category, supplier, min_stock, buy, sell, t_min, t_max, h_max, profile, desc, batches[])
        # each batch: (batch_no, qty, mfg_offset_days, exp_offset_days)
        medicines_seed = [
            (
                "MED-1001", "Paracetamol 650mg (Dolo)", "8901234560011", "Analgesic",
                "Cipla MedTech Distributors", 50, 18.50, 32.00, 15.0, 25.0, 65.0, "Room Temperature (15-25°C)",
                "Antipyretic and mild analgesic tablets (15s strip).",
                [("PCM-26A", 140, -180, 365), ("PCM-25Z", 35, -350, 22)]
            ),
            (
                "MED-1002", "Amoxicillin 500mg Capsules", "8901234560028", "Antibiotic",
                "Sun Pharma Logistics", 40, 42.00, 74.00, 15.0, 25.0, 60.0, "Room Temperature (15-25°C)",
                "Broad-spectrum penicillin antibiotic capsules (10s strip).",
                [("AMX-26B", 95, -140, 290)]
            ),
            (
                "MED-1003", "Insulin Glargine 100 IU/mL", "8901234560035", "Antidiabetic (Cold Chain)",
                "Apollo Cold Chain Supply", 20, 420.00, 610.00, 2.0, 8.0, 60.0, "Cold Chain (2-8°C)",
                "Long-acting insulin analog pen; strict refrigerated storage required.",
                [("INS-26C", 14, -90, 180)]  # Low stock (14 < 20)
            ),
            (
                "MED-1004", "Azithromycin 500mg Tablets", "8901234560042", "Antibiotic",
                "Cipla MedTech Distributors", 35, 55.00, 92.00, 15.0, 25.0, 65.0, "Room Temperature (15-25°C)",
                "Macrolide antibiotic 5-tablet blister pack.",
                [("AZM-26D", 88, -120, 420)]
            ),
            (
                "MED-1005", "Metformin 500mg SR", "8901234560059", "Antidiabetic",
                "Dr. Reddy's Healthcare", 60, 22.00, 38.50, 15.0, 25.0, 65.0, "Room Temperature (15-25°C)",
                "Sustained-release oral hypoglycemic tablets.",
                [("MET-26E", 210, -160, 540)]
            ),
            (
                "MED-1006", "Atorvastatin 20mg", "8901234560066", "Cardiovascular",
                "Sun Pharma Logistics", 40, 68.00, 115.00, 15.0, 25.0, 60.0, "Room Temperature (15-25°C)",
                "Lipid-lowering statin tablets.",
                [("ATV-25X", 18, -330, 14)]  # Low stock + Near expiry (14 days)
            ),
            (
                "MED-1007", "Salbutamol Inhaler 100mcg", "8901234560073", "Respiratory",
                "Cipla MedTech Distributors", 25, 95.00, 155.00, 15.0, 30.0, 65.0, "Room Temperature (15-25°C)",
                "Metered-dose bronchodilator inhaler (200 doses).",
                [("SAL-26F", 52, -100, 310)]
            ),
            (
                "MED-1008", "Omeprazole 20mg Capsules", "8901234560080", "Gastrointestinal",
                "Dr. Reddy's Healthcare", 45, 28.00, 49.00, 15.0, 25.0, 60.0, "Room Temperature (15-25°C)",
                "Proton pump inhibitor delayed-release capsules.",
                [("OMP-25K", 12, -400, -18), ("OMP-26G", 110, -90, 400)]  # Has 1 expired batch + 1 healthy batch
            ),
            (
                "MED-1009", "Cetirizine 10mg Tablets", "8901234560097", "Antihistamine",
                "Medline Surgical & Pharma", 50, 12.00, 24.00, 15.0, 25.0, 65.0, "Room Temperature (15-25°C)",
                "Second-generation non-drowsy antihistamine.",
                [("CET-26H", 165, -130, 450)]
            ),
            (
                "MED-1010", "Povidone-Iodine Solution 100mL", "8901234560103", "Antiseptic",
                "Medline Surgical & Pharma", 30, 48.00, 85.00, 15.0, 25.0, 70.0, "Room Temperature (15-25°C)",
                "Topical broad-spectrum antiseptic solution.",
                [("PVI-25M", 11, -360, -9)]  # Fully expired + low stock
            ),
            (
                "MED-1011", "Hepatitis B Vaccine 1mL", "8901234560110", "Vaccine (Cold Chain)",
                "Apollo Cold Chain Supply", 15, 260.00, 390.00, 2.0, 8.0, 60.0, "Cold Chain (2-8°C)",
                "Recombinant Hepatitis B vaccine vial; do not freeze.",
                [("HEPB-26J", 28, -45, 210)]
            ),
            (
                "MED-1012", "ORS Electrolytes Sachet", "8901234560127", "Hydration",
                "Medline Surgical & Pharma", 80, 10.00, 21.00, 15.0, 25.0, 60.0, "Room Temperature (15-25°C)",
                "WHO formula oral rehydration salts (21.8g).",
                [("ORS-26L", 42, -200, 25)]  # Low stock (42 < 80) + Near expiry (25 days)
            ),
        ]

        med_records = {}
        for item in medicines_seed:
            (code, name, barcode, category, supp_name, min_stk, buy, sell,
             tmin, tmax, hmax, profile, desc, batches) = item
            conn.execute(
                """
                INSERT INTO medicines (
                    medicine_code, name, barcode, category, supplier_id,
                    minimum_stock, purchase_price, selling_price,
                    storage_temp_min, storage_temp_max, storage_humidity_max,
                    storage_profile, description
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code, name, barcode, category, supplier_ids[supp_name], min_stk,
                 buy, sell, tmin, tmax, hmax, profile, desc),
            )
            med_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            first_batch_id = None
            first_batch_no = None
            for b_no, qty, mfg_off, exp_off in batches:
                mfg_dt = (today + timedelta(days=mfg_off)).isoformat()
                exp_dt = (today + timedelta(days=exp_off)).isoformat()
                conn.execute(
                    """
                    INSERT INTO medicine_batches (
                        medicine_id, batch_number, quantity, manufacturing_date,
                        expiry_date, purchase_price, selling_price
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (med_id, b_no, qty, mfg_dt, exp_dt, buy, sell),
                )
                b_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                if exp_off > 0 and first_batch_id is None:
                    first_batch_id = b_id
                    first_batch_no = b_no
            med_records[code] = {
                "id": med_id,
                "name": name,
                "price": sell,
                "batch_id": first_batch_id,
                "batch_no": first_batch_no or batches[0][0],
            }

        # 6. Seed 45 days of historical sample sales (is_sample = 1) for AI demand forecasting
        rng = random.Random(42)
        admin_id = conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()["id"]
        daily_baselines = {
            "MED-1001": 12.0,  # High demand Paracetamol
            "MED-1002": 6.5,   # Amoxicillin
            "MED-1003": 2.2,   # Insulin
            "MED-1004": 5.0,   # Azithromycin
            "MED-1005": 9.5,   # Metformin
            "MED-1006": 4.2,   # Atorvastatin
            "MED-1007": 3.0,   # Salbutamol
            "MED-1008": 6.0,   # Omeprazole
            "MED-1009": 7.5,   # Cetirizine
            "MED-1011": 1.8,   # Hep B Vaccine
            "MED-1012": 8.0,   # ORS
        }

        invoice_seq = 1000
        for day_offset in range(45, 0, -1):
            sale_day = today - timedelta(days=day_offset)
            # Slight upward trend + weekday seasonality
            trend_factor = 1.0 + (45 - day_offset) * 0.006
            weekday_boost = 1.18 if sale_day.weekday() in (0, 4, 5) else 0.92
            for code, base in daily_baselines.items():
                med = med_records[code]
                qty = max(1, int(round(base * trend_factor * weekday_boost + rng.gauss(0, base * 0.22))))
                invoice_seq += 1
                inv_no = f"SMP-{sale_day.strftime('%Y%m%d')}-{invoice_seq}"
                subtotal = round(qty * med["price"], 2)
                sale_ts = f"{sale_day.isoformat()} {rng.randint(9, 20):02d}:{rng.randint(10, 55):02d}:00"
                conn.execute(
                    """
                    INSERT INTO sales (invoice_number, customer_name, total_amount, total_items, sold_by, sale_date, is_sample)
                    VALUES (?, ?, ?, ?, ?, ?, 1)
                    """,
                    (inv_no, "Historical Sample Patient", subtotal, qty, admin_id, sale_ts),
                )
                sale_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO sale_items (sale_id, medicine_id, batch_id, batch_number, quantity, unit_price, subtotal)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sale_id, med["id"], med["batch_id"], med["batch_no"], qty, med["price"], subtotal),
                )

        # 7. Initial activity log
        conn.execute(
            """
            INSERT INTO activity_logs (user_id, username, action, details)
            VALUES (?, 'admin', 'Database Initialized', 'Seeded 12 medicines, 5 suppliers, and 45-day sample sales baseline.')
            """,
            (admin_id,),
        )


def initialize_database() -> None:
    """Public entry point to ensure schema and initial records exist."""
    seed_database(force_reset_samples=False)


if __name__ == "__main__":
    initialize_database()
    conn = get_connection()
    meds = conn.execute("SELECT COUNT(*) FROM medicines").fetchone()[0]
    batches = conn.execute("SELECT COUNT(*) FROM medicine_batches").fetchone()[0]
    sales = conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0]
    conn.close()
    print(f"Database initialized successfully: {meds} medicines, {batches} batches, {sales} sample sales records.")
