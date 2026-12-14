"""
Comprehensive automated verification suite for the Smart Medical Inventory Management System.
Tests database initialization, authentication, Medicine CRUD, duplicate barcode prevention,
Barcode scanner lookups & updates, Expiry blocking in Sales, Low-Stock detection,
IoT API key authentication, threshold alerts, hardware/simulation separation,
Scikit-learn AI demand forecasting, and CSV report exports.
"""

import os
import tempfile
import unittest
from pathlib import Path

# Use an isolated temporary database for testing so production/demo DB stays clean
_tmp_dir = tempfile.TemporaryDirectory()
os.environ["MEDICAL_DB_PATH"] = str(Path(_tmp_dir.name) / "test_medical.db")

from app import app
from init_db import initialize_database


class SmartMedicalSystemTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialize_database()
        cls.client = app.test_client()

    @classmethod
    def tearDownClass(cls):
        _tmp_dir.cleanup()

    def login(self, username="admin", password="Admin@123"):
        return self.client.post("/login", data={"username": username, "password": password}, follow_redirects=False)

    def test_01_auth_protection_and_login(self):
        # Unauthenticated API should return 401
        resp = self.client.get("/api/dashboard/summary")
        self.assertEqual(resp.status_code, 401)

        # Invalid login rejected
        bad = self.client.post("/login", data={"username": "admin", "password": "wrong"})
        self.assertEqual(bad.status_code, 200)
        self.assertIn(b"Invalid username or password", bad.data)

        # Valid login redirects to dashboard
        ok = self.login()
        self.assertEqual(ok.status_code, 302)

    def test_02_all_11_web_pages_render(self):
        self.login()
        pages = [
            "/dashboard", "/inventory", "/scanner", "/expiry", "/low-stock",
            "/iot", "/ai-prediction", "/sales", "/reports", "/settings"
        ]
        for p in pages:
            resp = self.client.get(p)
            self.assertEqual(resp.status_code, 200, f"Page {p} failed")
        # Logout & login page check
        self.client.get("/logout")
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.login()

    def test_03_medicine_crud_and_duplicate_barcode(self):
        self.login()
        # Add valid medicine
        res = self.client.post("/api/medicines", json={
            "name": "Test Vitamin D3 60K",
            "barcode": "8909998887771",
            "category": "Supplements",
            "batch_number": "VIT-01",
            "quantity": 40,
            "minimum_stock": 15,
            "purchase_price": 45.0,
            "selling_price": 80.0,
            "manufacturing_date": "2026-01-01",
            "expiry_date": "2028-01-01",
        })
        self.assertEqual(res.status_code, 201)
        med_id = res.get_json()["medicine_id"]

        # Duplicate barcode rejected (409)
        dup = self.client.post("/api/medicines", json={
            "name": "Duplicate Test",
            "barcode": "8909998887771",
            "category": "Supplements",
            "batch_number": "VIT-02",
            "quantity": 10,
            "minimum_stock": 5,
            "purchase_price": 10.0,
            "selling_price": 20.0,
            "manufacturing_date": "2026-01-01",
            "expiry_date": "2028-01-01",
        })
        self.assertEqual(dup.status_code, 409)

        # Negative quantity rejected (400)
        neg = self.client.post("/api/medicines", json={
            "name": "Neg Qty",
            "barcode": "8909998887772",
            "category": "Supplements",
            "batch_number": "VIT-03",
            "quantity": -5,
            "minimum_stock": 5,
            "purchase_price": 10.0,
            "selling_price": 20.0,
            "manufacturing_date": "2026-01-01",
            "expiry_date": "2028-01-01",
        })
        self.assertEqual(neg.status_code, 400)

        # Edit & Delete
        upd = self.client.put(f"/api/medicines/{med_id}", json={
            "name": "Test Vitamin D3 Updated",
            "barcode": "8909998887771",
            "category": "Supplements",
            "minimum_stock": 12,
            "purchase_price": 46.0,
            "selling_price": 82.0,
        })
        self.assertEqual(upd.status_code, 200)
        dl = self.client.delete(f"/api/medicines/{med_id}")
        self.assertEqual(dl.status_code, 200)

    def test_04_barcode_scanner_and_stock_update(self):
        self.login()
        # Lookup existing barcode
        found = self.client.get("/api/barcode/8901234560011")
        self.assertEqual(found.status_code, 200)
        initial_usable = found.get_json()["medicine"]["usable_quantity"]

        # Unknown barcode error
        missing = self.client.get("/api/barcode/0000000000000")
        self.assertEqual(missing.status_code, 404)

        # Stock IN via barcode
        add_res = self.client.post("/api/barcode/stock-update", json={
            "barcode": "8901234560011",
            "action": "add",
            "quantity": 5,
        })
        self.assertEqual(add_res.status_code, 200)
        after = self.client.get("/api/barcode/8901234560011").get_json()["medicine"]["usable_quantity"]
        self.assertEqual(after, initial_usable + 5)

    def test_05_sales_blocks_expired_and_over_stock(self):
        self.login()
        meds = self.client.get("/api/medicines").get_json()["medicines"]
        povidone = next(m for m in meds if m["medicine_code"] == "MED-1010")  # Fully expired seed
        paracetamol = next(m for m in meds if m["medicine_code"] == "MED-1001")

        # Attempt to sell expired medicine -> blocked 400
        exp_sale = self.client.post("/api/sales", json={
            "customer_name": "Test Patient",
            "items": [{"medicine_id": povidone["id"], "quantity": 1}],
        })
        self.assertEqual(exp_sale.status_code, 400)
        self.assertIn("expired", exp_sale.get_json()["error"].lower())

        # Attempt to sell more than available stock -> blocked 400
        over_sale = self.client.post("/api/sales", json={
            "customer_name": "Test Patient",
            "items": [{"medicine_id": paracetamol["id"], "quantity": 99999}],
        })
        self.assertEqual(over_sale.status_code, 400)

        # Valid sale -> succeeds & deducts stock
        ok_sale = self.client.post("/api/sales", json={
            "customer_name": "John Doe",
            "items": [{"medicine_id": paracetamol["id"], "quantity": 3}],
        })
        self.assertEqual(ok_sale.status_code, 201)
        new_usable = next(
            m for m in self.client.get("/api/medicines").get_json()["medicines"] if m["id"] == paracetamol["id"]
        )["usable_quantity"]
        self.assertEqual(new_usable, paracetamol["usable_quantity"] - 3)

    def test_06_iot_security_thresholds_and_simulation_separation(self):
        self.login()
        # Device initially offline (no fabricated hardware)
        dev_init = self.client.get("/api/device/status").get_json()["device"]
        self.assertFalse(dev_init["is_online"])

        # Simulation reading must NOT mark ESP32 hardware online
        sim_res = self.client.post("/api/iot/simulate", json={"temperature": 29.5, "humidity": 60.0})
        self.assertEqual(sim_res.status_code, 201)
        self.assertTrue(sim_res.get_json()["alert"])
        dev_after_sim = self.client.get("/api/device/status").get_json()["device"]
        self.assertFalse(dev_after_sim["is_online"])

        # Unauthorized hardware POST without X-API-Key -> 401
        unauth = self.client.post("/api/sensor-data", json={"temperature": 22.0, "humidity": 50.0})
        self.assertEqual(unauth.status_code, 401)

        # Authorized hardware POST with API Key -> 201 & triggers buzzer if over threshold
        api_key = self.client.get("/api/settings").get_json()["settings"]["iot_api_key"]
        hw_res = self.client.post(
            "/api/sensor-data",
            headers={"X-API-Key": api_key},
            json={"device_id": "ESP32-STORAGE-01", "temperature": 28.4, "humidity": 58.0, "wifi_rssi": -62},
        )
        self.assertEqual(hw_res.status_code, 201)
        hw_json = hw_res.get_json()
        self.assertTrue(hw_json["buzzer"])
        self.assertEqual(hw_json["source"], "hardware")

        dev_after_hw = self.client.get("/api/device/status").get_json()["device"]
        self.assertTrue(dev_after_hw["is_online"])

    def test_07_ai_forecast_and_reports_csv(self):
        self.login()
        ai_res = self.client.get("/api/ai/forecast?horizon=14")
        self.assertEqual(ai_res.status_code, 200)
        forecasts = ai_res.get_json()["forecasts"]
        self.assertGreater(len(forecasts), 5)
        self.assertIn("suggested_reorder_qty", forecasts[0])
        self.assertIn("limitations", forecasts[0])

        for rtype in ["inventory", "expiry", "low_stock", "sales", "iot", "ai_demand"]:
            csv_resp = self.client.get(f"/api/reports/{rtype}?format=csv")
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn("text/csv", csv_resp.content_type)


if __name__ == "__main__":
    unittest.main(verbosity=2)
