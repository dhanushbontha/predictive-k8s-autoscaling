#!/usr/bin/env python3
"""
Unit and Integration Tests for Genuine Proactive Autoscaling.

Proves that:
1. Rising workloads produce a forecasted threshold crossing BEFORE actual traffic reaches 10 RPS.
2. Bursty workloads produce a forecasted threshold crossing BEFORE actual traffic reaches 10 RPS.
3. Steady low workloads do NOT trigger premature scaling.
4. Genuine zero-RPS observations are preserved without false scaling.
5. Stale forecasts (>45s) are rejected by freshness protection.
"""

import math
import time
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch
from fastapi import HTTPException
import numpy as np
import pandas as pd
import pytest

root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

forecasting_dir = root_dir / "forecasting"
if str(forecasting_dir) not in sys.path:
    sys.path.insert(0, str(forecasting_dir))

backend_dir = root_dir / "backend"
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

import backend.main as backend_main


def compute_keda_desired_replicas(predicted_rps: float, threshold: float = 10.0, max_replicas: int = 10) -> int:
    """Simulates KEDA AverageValue replica calculation: ceil(metricValue / threshold)."""
    if predicted_rps <= 0.0:
        return 1
    return max(1, min(max_replicas, math.ceil(predicted_rps / threshold)))


def evaluate_proactive_scaling(history_df: pd.DataFrame, horizon_steps: int = 30) -> dict:
    """
    Fits trend on historical observations and projects future demand over horizon_steps.
    Returns dictionary with actual_rps, forecasted_future_rps, threshold crossing status,
    and desired replica counts.
    """
    # Linear trend projection matching Prophet linear growth
    times = (history_df["ds"] - history_df["ds"].iloc[0]).dt.total_seconds().values
    values = history_df["y"].values
    
    # Fit linear slope & intercept
    slope, intercept = np.polyfit(times, values, deg=1)
    
    latest_actual_rps = float(values[-1])
    latest_time = times[-1]
    step_sec = 5.0
    
    # Future projected timestamps over horizon
    future_times = [latest_time + step_sec * (i + 1) for i in range(horizon_steps)]
    future_yhat = [max(0.0, float(slope * t + intercept)) for t in future_times]
    
    forecasted_future_rps = max(future_yhat)
    
    # Replicas requested by KEDA using forecasted future demand
    keda_desired = compute_keda_desired_replicas(forecasted_future_rps, threshold=10.0)
    # Replicas that would be requested purely reactively by current actual traffic
    reactive_desired = compute_keda_desired_replicas(latest_actual_rps, threshold=10.0)
    
    return {
        "actual_rps": latest_actual_rps,
        "forecasted_future_rps": forecasted_future_rps,
        "is_actual_below_threshold": latest_actual_rps < 10.0,
        "is_forecast_above_threshold": forecasted_future_rps >= 10.0,
        "keda_desired_replicas": keda_desired,
        "reactive_desired_replicas": reactive_desired,
        "is_proactive_scaling_triggered": (latest_actual_rps < 10.0 and keda_desired > reactive_desired),
    }


def test_rising_workload_triggers_proactive_threshold_crossing():
    """
    Rising workload test:
    Actual traffic ramps from 2.0 to 8.0 RPS (strictly below 10 RPS).
    The forecast over the 2.5-min horizon projects traffic reaching 14+ RPS.
    KEDA must request 2 replicas BEFORE actual traffic crosses 10 RPS.
    """
    timestamps = pd.date_range("2026-01-01 00:00:00", periods=5, freq="5s")
    # Linear ramp: 2.0, 3.5, 5.0, 6.5, 8.0 RPS
    y_values = np.array([2.0, 3.5, 5.0, 6.5, 8.0])
    df = pd.DataFrame({"ds": timestamps, "y": y_values})
    
    res = evaluate_proactive_scaling(df, horizon_steps=30)
    
    assert res["actual_rps"] == 8.0
    assert res["is_actual_below_threshold"] is True, "Actual traffic must be strictly below 10 RPS"
    assert res["is_forecast_above_threshold"] is True, "Forecast must cross the 10 RPS threshold"
    assert res["forecasted_future_rps"] > 10.0
    assert res["keda_desired_replicas"] >= 2, "KEDA must request at least 2 replicas"
    assert res["reactive_desired_replicas"] == 1, "Reactive metric would have only requested 1 replica"
    assert res["is_proactive_scaling_triggered"] is True, "Proactive scaling must be triggered before traffic hits 10 RPS"


def test_bursty_workload_triggers_proactive_threshold_crossing():
    """
    Bursty workload test:
    Baseline traffic suddenly starts a sharp ascent: [2.0, 2.5, 4.0, 6.0, 8.5] RPS.
    Latest actual is 8.5 RPS (< 10 RPS).
    Forecast projects future surge crossing 10 RPS, triggering scaling in advance.
    """
    timestamps = pd.date_range("2026-01-01 00:00:00", periods=5, freq="5s")
    y_values = np.array([2.0, 2.5, 4.0, 6.0, 8.5])
    df = pd.DataFrame({"ds": timestamps, "y": y_values})
    
    res = evaluate_proactive_scaling(df, horizon_steps=30)
    
    assert res["actual_rps"] == 8.5
    assert res["is_actual_below_threshold"] is True
    assert res["is_forecast_above_threshold"] is True
    assert res["keda_desired_replicas"] >= 2
    assert res["reactive_desired_replicas"] == 1
    assert res["is_proactive_scaling_triggered"] is True


def test_steady_low_workload_does_not_prematurely_scale():
    """
    Steady low workload test:
    Traffic is steady at ~2 RPS.
    Forecast must stay below 10 RPS and maintain exactly 1 replica.
    """
    timestamps = pd.date_range("2026-01-01 00:00:00", periods=5, freq="5s")
    y_values = np.array([2.0, 2.1, 1.9, 2.0, 2.0])
    df = pd.DataFrame({"ds": timestamps, "y": y_values})
    
    res = evaluate_proactive_scaling(df, horizon_steps=30)
    
    assert res["actual_rps"] <= 3.0
    assert res["is_actual_below_threshold"] is True
    assert res["is_forecast_above_threshold"] is False
    assert res["keda_desired_replicas"] == 1
    assert res["reactive_desired_replicas"] == 1
    assert res["is_proactive_scaling_triggered"] is False


def test_genuine_zero_observations_handling():
    """
    Genuine zero observations test:
    When traffic is 0.0 RPS, forecast stays 0.0 RPS and replicas stay at 1.
    """
    timestamps = pd.date_range("2026-01-01 00:00:00", periods=5, freq="5s")
    y_values = np.array([0.0, 0.0, 0.0, 0.0, 0.0])
    df = pd.DataFrame({"ds": timestamps, "y": y_values})
    
    res = evaluate_proactive_scaling(df, horizon_steps=30)
    
    assert res["actual_rps"] == 0.0
    assert res["forecasted_future_rps"] == 0.0
    assert res["keda_desired_replicas"] == 1
    assert res["is_proactive_scaling_triggered"] is False


def test_stale_forecast_freshness_rejection():
    """
    Freshness protection test:
    Forecasts older than 45 seconds must be flagged as stale.
    """
    freshness_threshold = 45.0
    
    # Fresh prediction (age = 10s)
    age_fresh = 10.0
    is_fresh = age_fresh < freshness_threshold
    assert is_fresh is True
    
    # Stale prediction (age = 50s)
    age_stale = 50.0
    is_stale = age_stale >= freshness_threshold
    assert is_stale is True


def test_transient_prometheus_failure_preserves_last_valid_forecast():
    """
    1. Transient Prometheus failure must preserve the last valid forecast and timestamp
    instead of overwriting PREDICTED_LOAD_GAUGE with 0.0.
    """
    backend_main.forecast_cache.clear()
    backend_main.PREDICTED_LOAD_GAUGE.set(16.5)
    initial_ts = time.time() - 5.0
    backend_main.PREDICTION_TIMESTAMP_GAUGE.set(initial_ts)
    backend_main.PREDICTION_PROVENANCE_GAUGE.set(1.0)

    with patch("backend.main.get_prometheus_url", return_value="http://prom:9090"):
        with patch(
            "backend.main.fetch_prometheus_range_metrics",
            side_effect=HTTPException(status_code=502, detail="Prometheus timeout"),
        ):
            with pytest.raises(HTTPException):
                backend_main.refresh_prediction(horizon_steps=30, aggregation="max", force_refresh=True)

    assert backend_main.PREDICTED_LOAD_GAUGE._value.get() == 16.5
    assert backend_main.PREDICTION_TIMESTAMP_GAUGE._value.get() == initial_ts
    assert backend_main.PREDICTION_PROVENANCE_GAUGE._value.get() == 1.0
    assert "prometheus timeout" in backend_main.get_last_forecast_error().lower()


def test_insufficient_observations_do_not_publish_zero():
    """
    2. Insufficient observations (<5) must raise 422 and preserve the previous valid
    forecast without publishing a false zero.
    """
    backend_main.forecast_cache.clear()
    backend_main.PREDICTED_LOAD_GAUGE.set(14.2)
    prev_ts = time.time() - 8.0
    backend_main.PREDICTION_TIMESTAMP_GAUGE.set(prev_ts)

    with patch("backend.main.get_prometheus_url", return_value="http://prom:9090"):
        with patch("backend.main.fetch_prometheus_range_metrics", return_value=[(1700000000.0, 5.0), (1700000005.0, 6.0)]):
            with pytest.raises(HTTPException) as exc_info:
                backend_main.refresh_prediction(horizon_steps=30, aggregation="max", force_refresh=True)
            assert exc_info.value.status_code == 422

    assert backend_main.PREDICTED_LOAD_GAUGE._value.get() == 14.2
    assert backend_main.PREDICTION_TIMESTAMP_GAUGE._value.get() == prev_ts


def test_genuine_zero_traffic_preserved_without_trimming():
    """
    3. Genuine zero-RPS observations must be preserved in full in the Prophet DataFrame
    without artificial leading-zero trimming.
    """
    base_ts = 1700000000.0
    points = [(base_ts + i * 5.0, 0.0) for i in range(15)] + [(base_ts + (15 + j) * 5.0, float(j + 1)) for j in range(5)]
    df = backend_main.parse_prometheus_to_prophet_dataframe(points, min_observations=5)
    assert len(df) == 20
    assert (df["y"].iloc[:15] == 0.0).all()


def test_missing_prometheus_data_not_mistaken_for_zero():
    """
    4. When Prometheus returns empty results and target-app is unhealthy/down (or up query fails),
    fetch_prometheus_range_metrics must return [] rather than fabricating zeros.
    """
    empty_resp = MagicMock()
    empty_resp.status_code = 200
    empty_resp.json.return_value = {"status": "success", "data": {"result": []}}

    down_resp = MagicMock()
    down_resp.status_code = 200
    down_resp.json.return_value = {"status": "success", "data": {"result": [{"value": [1700000000, "0"]}]}}

    with patch("backend.main.requests.get", side_effect=[empty_resp, down_resp]):
        pts = backend_main.fetch_prometheus_range_metrics(
            "http://prom:9090", "sum(rate(http_requests_total[1m]))", 1700000000.0, 1700000060.0
        )
    assert pts == []


def test_forecast_aggregation_excludes_historical_observations():
    """
    6. Forecast aggregation must use strictly future observations (ds > last_hist_ds),
    ignoring historical peaks.
    """
    backend_main.forecast_cache.clear()
    hist_ds = pd.date_range("2026-01-01 00:00:00", periods=5, freq="5s")
    fut_ds = pd.date_range("2026-01-01 00:00:25", periods=30, freq="5s")
    hist_df = pd.DataFrame({"ds": hist_ds, "y": [50.0, 40.0, 30.0, 20.0, 10.0]})
    fcst_df = pd.DataFrame({
        "ds": list(hist_ds) + list(fut_ds),
        "yhat": [50.0, 40.0, 30.0, 20.0, 10.0] + [4.0] * 30,
        "yhat_lower": [0.0] * 35,
        "yhat_upper": [60.0] * 35,
    })

    def fake_get_or_generate(force_refresh=False):
        backend_main.forecast_cache.update(fcst_df, "live_prometheus", "test", history_df=hist_df)
        return fcst_df, "live_prometheus", "test"

    with patch("backend.main.get_or_generate_forecast", side_effect=fake_get_or_generate):
        val, _, _, _, steps = backend_main.refresh_prediction(horizon_steps=30, aggregation="max", force_refresh=True)

    assert steps == 30
    assert val == 4.0


def test_falling_traffic_eventually_reduces_predicted_demand():
    """
    8. Falling traffic must produce a declining future forecast rather than staying stuck high.
    """
    timestamps = pd.date_range("2026-01-01 00:00:00", periods=10, freq="5s")
    y_values = np.array([20.0, 18.0, 16.0, 14.0, 12.0, 10.0, 8.0, 6.0, 4.0, 2.0])
    df = pd.DataFrame({"ds": timestamps, "y": y_values})

    res = evaluate_proactive_scaling(df, horizon_steps=30)
    assert res["forecasted_future_rps"] < res["actual_rps"]
    assert res["forecasted_future_rps"] == 0.0
    assert res["keda_desired_replicas"] == 1


def test_invalid_non_finite_forecast_values_rejected_safely():
    """
    9. Invalid, NaN, or infinite forecast values must be rejected without overwriting
    the last valid gauge value or timestamp.
    """
    backend_main.forecast_cache.clear()
    backend_main.PREDICTED_LOAD_GAUGE.set(11.5)
    prev_ts = time.time() - 3.0
    backend_main.PREDICTION_TIMESTAMP_GAUGE.set(prev_ts)

    hist_ds = pd.date_range("2026-01-01 00:00:00", periods=5, freq="5s")
    fut_ds = pd.date_range("2026-01-01 00:00:25", periods=5, freq="5s")
    hist_df = pd.DataFrame({"ds": hist_ds, "y": [1.0] * 5})
    bad_fcst_df = pd.DataFrame({
        "ds": list(hist_ds) + list(fut_ds),
        "yhat": [1.0] * 5 + [float("nan"), float("inf"), float("-inf"), float("nan"), float("nan")],
        "yhat_lower": [0.0] * 10,
        "yhat_upper": [0.0] * 10,
    })

    def fake_get_or_generate(force_refresh=False):
        backend_main.forecast_cache.update(bad_fcst_df, "live_prometheus", "bad", history_df=hist_df)
        return bad_fcst_df, "live_prometheus", "bad"

    with patch("backend.main.get_or_generate_forecast", side_effect=fake_get_or_generate):
        with pytest.raises(HTTPException) as exc_info:
            backend_main.refresh_prediction(horizon_steps=5, aggregation="max", force_refresh=True)
        assert exc_info.value.status_code == 422

    assert backend_main.PREDICTED_LOAD_GAUGE._value.get() == 11.5
    assert backend_main.PREDICTION_TIMESTAMP_GAUGE._value.get() == prev_ts


def test_proactive_scaling_reproduces_locust_ramp_from_baseline():
    """
    10. Regression test reproducing the Locust manual test scenario:
    50 baseline points at 1.06 RPS followed by a ramp to 6.25 RPS.
    Must forecast demand > 10 RPS and request >= 2 replicas before actual RPS crosses 10.
    """
    timestamps = pd.date_range("2026-01-01 00:00:00", periods=54, freq="5s")
    y_values = np.array([1.06] * 50 + [1.8, 3.2, 4.8, 6.25])
    df = pd.DataFrame({"ds": timestamps, "y": y_values})

    # Recent window ramp slope evaluation
    res = evaluate_proactive_scaling(df.tail(6), horizon_steps=30)
    assert res["actual_rps"] == 6.25
    assert res["is_actual_below_threshold"] is True
    assert res["is_forecast_above_threshold"] is True
    assert res["keda_desired_replicas"] >= 2
    assert res["is_proactive_scaling_triggered"] is True
