"""
AI Demand Prediction Module using Scikit-learn.
Provides explainable daily medicine demand forecasting, confidence estimation,
and reorder quantity suggestions while clearly labeling sample vs live sales data.
"""

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

import numpy as np
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error

from database import get_connection


def _build_features(day_indices: np.ndarray, dates_list: List[date]) -> np.ndarray:
    """Create interpretable time-series features: linear trend + weekday/weekend & cyclical week."""
    dow = np.array([d.weekday() for d in dates_list], dtype=float)
    sin_w = np.sin(2.0 * np.pi * dow / 7.0)
    cos_w = np.cos(2.0 * np.pi * dow / 7.0)
    is_peak_day = np.array([1.0 if d.weekday() in (0, 4, 5) else 0.0 for d in dates_list])
    return np.column_stack([day_indices, sin_w, cos_w, is_peak_day])


def forecast_medicine_demand(medicine_id: int, horizon_days: int = 14) -> Dict[str, Any]:
    """
    Forecast daily and cumulative demand for a specific medicine over `horizon_days`.
    Uses Scikit-learn Ridge Regression on historical daily sales with honest
    fallback to weighted moving average when history is sparse.
    """
    horizon_days = max(7, min(int(horizon_days), 60))
    today = date.today()

    conn = get_connection()
    try:
        med = conn.execute(
            """
            SELECT m.id, m.medicine_code, m.name, m.category, m.minimum_stock,
                   COALESCE(SUM(CASE WHEN b.expiry_date >= date('now', 'localtime') THEN b.quantity ELSE 0 END), 0) AS usable_stock,
                   COALESCE(SUM(b.quantity), 0) AS total_stock
            FROM medicines m
            LEFT JOIN medicine_batches b ON b.medicine_id = m.id AND b.is_active = 1
            WHERE m.id = ?
            GROUP BY m.id
            """,
            (medicine_id,),
        ).fetchone()

        if not med:
            raise ValueError(f"Medicine ID {medicine_id} not found.")

        rows = conn.execute(
            """
            SELECT substr(s.sale_date, 1, 10) AS day_str,
                   SUM(si.quantity) AS total_qty,
                   SUM(CASE WHEN s.is_sample = 1 THEN si.quantity ELSE 0 END) AS sample_qty,
                   SUM(CASE WHEN s.is_sample = 0 THEN si.quantity ELSE 0 END) AS live_qty
            FROM sale_items si
            JOIN sales s ON s.id = si.sale_id
            WHERE si.medicine_id = ?
            GROUP BY substr(s.sale_date, 1, 10)
            ORDER BY day_str ASC
            """,
            (medicine_id,),
        ).fetchall()
    finally:
        conn.close()

    daily_map: Dict[str, int] = {}
    sample_total = 0
    live_total = 0
    for r in rows:
        daily_map[r["day_str"]] = int(r["total_qty"])
        sample_total += int(r["sample_qty"] or 0)
        live_total += int(r["live_qty"] or 0)

    if live_total > 0 and sample_total > 0:
        data_origin = "Mixed (Sample Baseline + Live Sales)"
        is_sample_based = True
    elif sample_total > 0:
        data_origin = "Sample Historical Dataset (Seeded)"
        is_sample_based = True
    elif live_total > 0:
        data_origin = "Live Recorded Sales Only"
        is_sample_based = False
    else:
        data_origin = "No Sales History"
        is_sample_based = False

    # Build continuous daily window (last 45 days or from earliest record up to today)
    if daily_map:
        earliest = datetime.strptime(min(daily_map.keys()), "%Y-%m-%d").date()
        start_date = max(earliest, today - timedelta(days=45))
    else:
        start_date = today - timedelta(days=14)

    num_days = max(1, (today - start_date).days + 1)
    hist_dates = [start_date + timedelta(days=i) for i in range(num_days)]
    hist_values = [float(daily_map.get(d.isoformat(), 0)) for d in hist_dates]

    active_sale_days = sum(1 for v in hist_values if v > 0)
    future_dates = [today + timedelta(days=i + 1) for i in range(horizon_days)]

    if active_sale_days >= 7:
        x_hist_idx = np.arange(len(hist_dates), dtype=float)
        x_hist = _build_features(x_hist_idx, hist_dates)
        y_hist = np.array(hist_values, dtype=float)

        model = Ridge(alpha=2.0)
        model.fit(x_hist, y_hist)

        y_pred_hist = np.clip(model.predict(x_hist), 0.0, None)
        mae = float(mean_absolute_error(y_hist, y_pred_hist))
        residuals = y_hist - y_pred_hist
        std_err = float(np.std(residuals)) if len(residuals) > 1 else 1.0

        x_fut_idx = np.arange(len(hist_dates), len(hist_dates) + horizon_days, dtype=float)
        x_fut = _build_features(x_fut_idx, future_dates)
        y_fut = np.clip(model.predict(x_fut), 0.0, None)

        slope = float(model.coef_[0])
        method_used = "Scikit-learn Ridge Regression (Trend + Weekly Seasonality)"

        mean_y = max(float(np.mean(y_hist)), 0.1)
        rel_err = mae / mean_y
        if active_sale_days >= 21 and rel_err < 0.35:
            confidence_label = "High"
            confidence_score = min(92, max(72, int(round((1.0 - rel_err) * 100))))
        elif active_sale_days >= 10:
            confidence_label = "Moderate"
            confidence_score = min(74, max(50, int(round((1.0 - min(rel_err, 0.6)) * 85))))
        else:
            confidence_label = "Low"
            confidence_score = 45
    elif active_sale_days >= 1:
        non_zero = [v for v in hist_values if v > 0]
        avg_daily = float(np.mean(non_zero))
        y_fut = np.full(horizon_days, avg_daily, dtype=float)
        mae = float(np.std(non_zero)) if len(non_zero) > 1 else avg_daily * 0.3
        std_err = mae
        slope = 0.0
        method_used = "Simple Moving Average Fallback (Insufficient Days for Regression)"
        confidence_label = "Low"
        confidence_score = 35
    else:
        y_fut = np.zeros(horizon_days, dtype=float)
        mae = 0.0
        std_err = 0.0
        slope = 0.0
        method_used = "No Historical Sales Available"
        confidence_label = "None"
        confidence_score = 0

    forecast_values = [round(float(v), 2) for v in y_fut]
    upper_band = [round(float(v + 1.28 * std_err), 2) for v in y_fut]
    lower_band = [round(max(0.0, float(v - 1.28 * std_err)), 2) for v in y_fut]

    predicted_total = int(round(sum(forecast_values)))
    avg_daily_pred = round(sum(forecast_values) / horizon_days, 2)
    usable_stock = int(med["usable_stock"])
    min_stock = int(med["minimum_stock"])
    safety_buffer = max(int(round(min_stock * 0.5)), int(round(1.28 * std_err * np.sqrt(horizon_days))))
    target_stock = predicted_total + safety_buffer
    suggested_reorder = max(0, target_stock - usable_stock)

    if slope > 0.05:
        trend_direction = "Increasing"
    elif slope < -0.05:
        trend_direction = "Decreasing"
    else:
        trend_direction = "Stable"

    limitations = [
        "Forecast is computed purely from historical daily dispense counts and day-of-week patterns.",
        "External factors such as seasonal disease outbreaks, doctor prescription shifts, or public holidays are not modeled.",
    ]
    if is_sample_based:
        limitations.insert(
            0,
            f"IMPORTANT: Includes seeded sample sales data ({sample_total} sample units vs {live_total} live units) for academic demonstration.",
        )
    if active_sale_days < 14:
        limitations.append("Fewer than 14 active sales days recorded; accuracy improves as more real transactions accumulate.")

    return {
        "medicine_id": med["id"],
        "medicine_code": med["medicine_code"],
        "medicine_name": med["name"],
        "category": med["category"],
        "usable_stock": usable_stock,
        "minimum_stock": min_stock,
        "horizon_days": horizon_days,
        "method": method_used,
        "data_origin": data_origin,
        "is_sample_based": is_sample_based,
        "sample_units": sample_total,
        "live_units": live_total,
        "active_sale_days": active_sale_days,
        "avg_daily_forecast": avg_daily_pred,
        "predicted_total_demand": predicted_total,
        "safety_buffer": safety_buffer,
        "suggested_reorder_qty": suggested_reorder,
        "trend": trend_direction,
        "mae_units_per_day": round(mae, 2),
        "confidence_label": confidence_label,
        "confidence_score": confidence_score,
        "limitations": limitations,
        "history": {
            "dates": [d.isoformat() for d in hist_dates],
            "quantities": [round(v, 2) for v in hist_values],
        },
        "forecast": {
            "dates": [d.isoformat() for d in future_dates],
            "quantities": forecast_values,
            "upper": upper_band,
            "lower": lower_band,
        },
    }


def forecast_all_medicines(horizon_days: int = 14) -> List[Dict[str, Any]]:
    """Generate summary AI forecasts and reorder suggestions for all medicines."""
    conn = get_connection()
    try:
        med_ids = [r["id"] for r in conn.execute("SELECT id FROM medicines ORDER BY name ASC").fetchall()]
    finally:
        conn.close()

    results = []
    for mid in med_ids:
        res = forecast_medicine_demand(mid, horizon_days=horizon_days)
        results.append(res)
    results.sort(key=lambda x: x["suggested_reorder_qty"], reverse=True)
    return results
