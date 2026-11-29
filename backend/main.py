#!/usr/bin/env python3
"""
FastAPI Backend for Predictive Kubernetes Autoscaling.

Integrates live Prometheus metrics with Prophet load forecasting to serve
accurate, forward-looking workload projections for Kubernetes HPA and KEDA.
"""

import asyncio
import logging
import math
import os
import threading
import time
from contextlib import asynccontextmanager
import io
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
import zipfile

import numpy as np
import pandas as pd
import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from prometheus_client import CONTENT_TYPE_LATEST, Gauge, generate_latest

# Base repository directory
_file_dir = Path(__file__).resolve().parent
if (_file_dir / "experiments").is_dir() or _file_dir.name == "app":
    BASE_DIR = _file_dir
elif (_file_dir.parent / "experiments").is_dir():
    BASE_DIR = _file_dir.parent
else:
    BASE_DIR = _file_dir.parent

EXPERIMENTS_DIR = Path(os.getenv("EXPERIMENTS_DIR", str(BASE_DIR / "experiments")))


def get_experiments_dir(source: str = "results") -> Path:
    """Returns the resolved experiments directory path based on source selection."""
    if source.lower() == "historical":
        exp_dir = EXPERIMENTS_DIR
    else:
        exp_dir = EXPERIMENTS_DIR / "results"
    try:
        exp_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        logger.warning(f"Could not create experiments directory {exp_dir}: {e}")
    return exp_dir

# Set up logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("backend")
# Suppress cmdstanpy / prophet chatty log messages
logging.getLogger("cmdstanpy").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Configuration & Environment Variables
# ---------------------------------------------------------------------------

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "").strip().rstrip("/")
# e.g., "http://prometheus-kube-prometheus-prometheus.monitoring.svc.cluster.local:9090"

def get_prometheus_url() -> str:
    """Returns configured or auto-detected Prometheus base URL (supports local port-forwarding)."""
    env_url = os.getenv("PROMETHEUS_URL", PROMETHEUS_URL).strip().rstrip("/")
    if env_url:
        return env_url
    for candidate in ("http://127.0.0.1:9090", "http://localhost:9090"):
        try:
            r = requests.get(f"{candidate}/api/v1/query", params={"query": "up"}, timeout=0.5)
            if r.status_code == 200:
                return candidate
        except Exception:
            pass
    return ""

# Target PromQL query: computes request rate over 1 minute specifically for /api/work
TARGET_SERVICE_NAME = os.getenv("TARGET_SERVICE_NAME", "target-app-service")
DEFAULT_QUERY = (
    f'sum(rate(http_requests_total{{job="{TARGET_SERVICE_NAME}", handler="/api/work"}}[1m]))'
)
PROMETHEUS_QUERY = os.getenv("PROMETHEUS_QUERY", DEFAULT_QUERY)

# History window and sampling interval for Prometheus query_range
HISTORY_WINDOW_SECONDS = int(os.getenv("HISTORY_WINDOW_SECONDS", "300"))  # 5 minutes history
QUERY_STEP = os.getenv("QUERY_STEP", "5s")
PROMETHEUS_TIMEOUT_SECONDS = float(os.getenv("PROMETHEUS_TIMEOUT_SECONDS", "8.0"))

# Forecasting configuration (2.5-minute forecast horizon at 5s step = 30 steps)
FORECAST_HORIZON_STEPS = int(os.getenv("FORECAST_HORIZON_STEPS", "30"))  # 30 steps * 5s = 150s (2.5 minutes)
MIN_OBSERVATIONS_FOR_FIT = int(os.getenv("MIN_OBSERVATIONS_FOR_FIT", "5"))
FORECAST_CACHE_TTL_SECONDS = int(os.getenv("FORECAST_CACHE_TTL_SECONDS", "30"))  # Cache for 30s
RANDOM_SEED = int(os.getenv("FORECAST_SEED", "42"))

DEFAULT_PREDICTION_HORIZON_STEPS = int(os.getenv("PREDICTION_HORIZON_STEPS", "30"))

# Automatic prediction refresh configuration
REFRESH_INTERVAL_SECONDS = float(os.getenv("REFRESH_INTERVAL_SECONDS", "15.0"))
ENABLE_AUTO_REFRESH = os.getenv("ENABLE_AUTO_REFRESH", "true").lower() in ("true", "1", "yes")
AUTO_REFRESH_HORIZON_STEPS = int(os.getenv("AUTO_REFRESH_HORIZON_STEPS", str(DEFAULT_PREDICTION_HORIZON_STEPS)))
AUTO_REFRESH_AGGREGATION = os.getenv("AUTO_REFRESH_AGGREGATION", "max")

# Global reference for the background refresh task
_refresh_task: Optional[asyncio.Task] = None

# Thread synchronization lock for Prophet model fitting and gauge updates
_forecast_lock = threading.RLock()

# Last forecast error message (thread-safe)
_last_forecast_error: Optional[str] = None
_last_forecast_error_lock = threading.Lock()

_last_fitting_timestamp: Optional[float] = None
_last_observation_count: int = 0
_is_fitting: bool = False
_state_lock = threading.Lock()


def set_last_forecast_error(err: Optional[str]):
    global _last_forecast_error
    with _last_forecast_error_lock:
        _last_forecast_error = err


def get_last_forecast_error() -> Optional[str]:
    with _last_forecast_error_lock:
        return _last_forecast_error


def set_last_fitting_timestamp(ts: Optional[float]):
    global _last_fitting_timestamp
    with _state_lock:
        _last_fitting_timestamp = ts


def get_last_fitting_timestamp() -> Optional[float]:
    with _state_lock:
        return _last_fitting_timestamp


def set_last_observation_count(cnt: int):
    global _last_observation_count
    with _state_lock:
        _last_observation_count = cnt


def get_last_observation_count() -> int:
    with _state_lock:
        return _last_observation_count


def set_is_fitting(flag: bool):
    global _is_fitting
    with _state_lock:
        _is_fitting = flag


def get_is_fitting() -> bool:
    with _state_lock:
        return _is_fitting


def get_model_status() -> str:
    """
    Returns human-readable model status:
    - 'Training/Fitting' if Prophet is currently fitting.
    - 'Forecasting' if recent forecast is fresh (<45s) and valid.
    - 'Waiting for data' if insufficient observations or awaiting traffic.
    - 'Error' if an unexpected failure occurred.
    """
    if get_is_fitting():
        return "Training/Fitting"
    err = get_last_forecast_error()
    last_pred_ts = PREDICTION_TIMESTAMP_GAUGE._value.get()
    now = time.time()
    if last_pred_ts > 0 and (now - last_pred_ts) < 45.0 and not err:
        return "Forecasting"
    if err:
        err_lower = err.lower()
        if (
            "insufficient" in err_lower
            or "waiting for sufficient" in err_lower
            or "at least 5" in err_lower
            or "no observations" in err_lower
        ):
            return "Waiting for data"
        return "Error"
    if last_pred_ts == 0 or (now - last_pred_ts) >= 45.0:
        return "Waiting for data"
    return "Waiting for data"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manages application startup and clean shutdown of background tasks."""
    start_prediction_refresh_loop()
    try:
        yield
    finally:
        await stop_prediction_refresh_loop()


app = FastAPI(
    title="Predictive Kubernetes Autoscaling API",
    description="Live Prometheus metrics integration with Prophet load forecasting.",
    version="1.2.0",
    lifespan=lifespan,
)

# Enable CORS for local and web-based dashboard development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Prometheus Metric Gauges for Autoscaling & Monitoring
# ---------------------------------------------------------------------------

PREDICTED_LOAD_GAUGE = Gauge(
    "predicted_http_work_rps",
    "Latest predicted workload in requests per second for target application.",
)
PREDICTION_PROVENANCE_GAUGE = Gauge(
    "prediction_provenance",
    "Source of prediction: 1 for live_prometheus, 0 for inactive/none.",
)
PREDICTION_TIMESTAMP_GAUGE = Gauge(
    "prediction_timestamp_seconds",
    "Unix epoch timestamp when the prediction was last successfully refreshed.",
)

# Safely initialize gauges with zero before the first forecast
PREDICTED_LOAD_GAUGE.set(0.0)
PREDICTION_PROVENANCE_GAUGE.set(0.0)
PREDICTION_TIMESTAMP_GAUGE.set(0.0)


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    prometheus_configured: bool
    prometheus_connected: bool = False
    auto_refresh_enabled: bool = True
    refresh_interval_seconds: float = 15.0
    background_task_running: bool = False
    last_prediction_timestamp: Optional[float] = None
    prediction_age_seconds: Optional[float] = None
    is_fresh: bool = False
    last_forecast_error: Optional[str] = None
    last_fitting_timestamp: Optional[float] = None
    valid_historical_observations: int = 0
    model_status: str = "Waiting for data"
    prediction_source: str = "Live Prophet only"


class HistoricalItem(BaseModel):
    ds: str = Field(..., description="Observation timestamp")
    actual_rps: float = Field(..., ge=0.0, description="Observed RPS")


class ForecastItem(BaseModel):
    ds: str = Field(..., description="Forecast timestamp (ISO/UTC)")
    yhat: float = Field(..., ge=0.0, description="Predicted request rate (RPS)")
    yhat_lower: Optional[float] = Field(None, ge=0.0, description="Lower prediction bound (RPS)")
    yhat_upper: Optional[float] = Field(None, ge=0.0, description="Upper prediction bound (RPS)")


class ForecastResponse(BaseModel):
    provenance: str = Field(..., description="'live_prometheus' or 'none'")
    source_detail: str
    total_points: int
    data: List[ForecastItem]
    history: List[HistoricalItem] = Field(default_factory=list)
    generated_at_epoch: float
    horizon_steps: int = 15
    last_fitting_timestamp: Optional[float] = None
    valid_historical_observations: int = 0
    model_status: str = "Waiting for data"
    prediction_source: str = "Live Prophet only"


class ObservedMetrics(BaseModel):
    timestamp_utc: str
    epoch_timestamp: float
    collection_status: str
    http_work_rps: float
    http_rps: Optional[float] = None
    cpu_usage_cores: Optional[float] = None
    pod_count: Optional[int] = None
    hpa_current_replicas: Optional[int] = None
    hpa_desired_replicas: Optional[int] = None


class ForecastSummary(BaseModel):
    ds: str
    yhat: float
    yhat_lower: Optional[float] = None
    yhat_upper: Optional[float] = None
    provenance: str


class MetricsResponse(BaseModel):
    status: str
    observed: Optional[ObservedMetrics] = Field(
        None, description="Latest observed measurement (from live Prometheus or historical experiment)."
    )
    forecast: Optional[ForecastSummary] = Field(
        None, description="Latest predicted value from live Prophet model."
    )
    provenance: str = Field(..., description="Source of metrics: 'live_prometheus' or 'none'")
    note: str
    last_fitting_timestamp: Optional[float] = None
    valid_historical_observations: int = 0
    model_status: str = "Waiting for data"
    prediction_source: str = "Live Prophet only"


class PredictedLoadResponse(BaseModel):
    metric_name: str
    unit: str
    predicted_load: float = Field(..., ge=0.0, description="Predicted workload demand (RPS)")
    target_timestamp: str
    horizon_steps: int
    calculation_method: str
    provenance: str = Field(..., description="'live_prometheus' or 'none'")
    keda_integration_status: str = Field(
        default="ready_for_keda_external_scaler",
        description="States readiness for KEDA external metric consumption; not yet active KEDA scaler.",
    )


# ---------------------------------------------------------------------------
# Global In-Memory Forecast Cache
# ---------------------------------------------------------------------------

class ForecastCache:
    """In-memory cache for Prophet forecast dataframe to prevent redundant model fitting."""
    def __init__(self):
        self.df: Optional[pd.DataFrame] = None
        self.history_df: Optional[pd.DataFrame] = None
        self.timestamp: float = 0.0
        self.provenance: str = "none"
        self.source_detail: str = ""

    def is_valid(self, ttl_seconds: int) -> bool:
        return self.df is not None and (time.time() - self.timestamp) < ttl_seconds

    def update(
        self,
        df: pd.DataFrame,
        provenance: str,
        source_detail: str,
        history_df: Optional[pd.DataFrame] = None,
    ):
        self.df = df
        self.history_df = history_df
        self.timestamp = time.time()
        self.provenance = provenance
        self.source_detail = source_detail

    def clear(self):
        self.df = None
        self.history_df = None
        self.timestamp = 0.0
        self.provenance = "none"
        self.source_detail = ""


forecast_cache = ForecastCache()


# ---------------------------------------------------------------------------
# Prometheus Client & Parser
# ---------------------------------------------------------------------------

def fetch_prometheus_range_metrics(
    prometheus_url: str,
    query: str,
    start_time: float,
    end_time: float,
    step: str = "5s",
    timeout: float = 8.0,
) -> List[Tuple[float, float]]:
    """
    Executes a range query against the Prometheus HTTP API.
    Returns a list of (epoch_timestamp, float_value) tuples.
    """
    endpoint = f"{prometheus_url}/api/v1/query_range"
    params = {
        "query": query,
        "start": f"{start_time:.3f}",
        "end": f"{end_time:.3f}",
        "step": step,
    }
    try:
        response = requests.get(endpoint, params=params, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except requests.exceptions.RequestException as e:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to query Prometheus at '{endpoint}': {str(e)}",
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=502,
            detail=f"Prometheus returned malformed JSON: {str(e)}",
        ) from e

    if payload.get("status") != "success":
        error_msg = payload.get("error", "Unknown Prometheus query error")
        raise HTTPException(
            status_code=502, detail=f"Prometheus query failed: {error_msg}"
        )

    data = payload.get("data", {})
    results = data.get("result", [])
    if not results:
        # Distinguish genuine zero traffic from missing data:
        # If target-app is UP in Prometheus, this is genuine 0 RPS (no HTTP work traffic yet).
        # We preserve regular observations so Prophet can fit without waiting or failing.
        try:
            up_resp = requests.get(
                f"{prometheus_url}/api/v1/query",
                params={"query": 'up{job="target-app-service"}'},
                timeout=timeout,
            )
            if up_resp.status_code == 200:
                up_results = up_resp.json().get("data", {}).get("result", [])
                is_up = any(float(item.get("value", [0, 0])[1]) == 1.0 for item in up_results)
                if is_up:
                    step_sec = 5.0
                    if step.endswith("s"):
                        try:
                            step_sec = float(step[:-1])
                        except ValueError:
                            step_sec = 5.0
                    zero_pairs = []
                    curr_ts = start_time
                    while curr_ts <= end_time:
                        zero_pairs.append((round(curr_ts, 3), 0.0))
                        curr_ts += step_sec
                    return zero_pairs
        except Exception:
            pass
        return []

    # Target app aggregate query produces a single series
    series = results[0]
    values = series.get("values", [])

    clean_pairs = []
    for point in values:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            continue
        raw_ts, raw_val = point
        try:
            ts = float(raw_ts)
            val = float(raw_val)
            if math.isfinite(val) and math.isfinite(ts):
                clean_pairs.append((ts, max(0.0, val)))
        except (ValueError, TypeError):
            continue

    return clean_pairs


def to_utc_iso(dt_val) -> str:
    """Converts a timestamp or datetime-like value into an ISO-8601 string with explicit UTC offset."""
    if dt_val is None:
        return ""
    if isinstance(dt_val, (int, float)):
        return pd.to_datetime(float(dt_val), unit="s", utc=True).isoformat()
    ts = pd.to_datetime(dt_val)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC").isoformat()
    return ts.tz_convert("UTC").isoformat()


def parse_prometheus_to_prophet_dataframe(
    points: List[Tuple[float, float]],
    min_observations: int = 5,
) -> pd.DataFrame:
    """
    Converts list of (timestamp, value) pairs into Prophet DataFrame ['ds', 'y'].
    Preserves all valid observations including genuine zero-RPS samples without
    artificial leading-zero trimming. Validates chronological ordering and count.
    """
    valid_points = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            continue
        raw_ts, raw_val = point
        try:
            ts = float(raw_ts)
            val = float(raw_val)
            if math.isfinite(ts) and math.isfinite(val):
                valid_points.append((ts, max(0.0, val)))
        except (ValueError, TypeError):
            continue

    set_last_observation_count(len(valid_points))
    if len(valid_points) < min_observations:
        raise HTTPException(
            status_code=422,
            detail=(
                "Waiting for sufficient live Prometheus observations to fit Prophet. "
                f"Insufficient Prometheus observations: found {len(valid_points)}, "
                f"at least {min_observations} required to fit Prophet."
            ),
        )

    df = pd.DataFrame(valid_points, columns=["epoch", "y"])
    # Convert epoch seconds to UTC datetime, then make timezone-naive for Prophet
    df["ds"] = pd.to_datetime(df["epoch"], unit="s", utc=True).dt.tz_localize(None)
    df = df[["ds", "y"]].sort_values(by="ds").reset_index(drop=True)

    # Deduplicate timestamps if any exist
    if df["ds"].duplicated().any():
        df = df.groupby("ds", as_index=False)["y"].mean()

    return df


# ---------------------------------------------------------------------------
# Prophet Model Training & Forecasting
# ---------------------------------------------------------------------------

def fit_prophet_and_forecast(
    df: pd.DataFrame,
    horizon_steps: int = 15,
    freq: str = "5s",
    seed: int = 42,
) -> pd.DataFrame:
    """
    Fits Prophet time-series model on input DataFrame and returns projected horizon.
    Clamps predictions to >= 0.0.
    """
    set_is_fitting(True)
    try:
        try:
            from prophet import Prophet
        except ImportError as e:
            raise HTTPException(
                status_code=500, detail=f"Prophet library not installed on backend: {str(e)}"
            ) from e

        np.random.seed(seed)
        prior_scale = float(os.getenv("FORECAST_CHANGEPOINT_PRIOR_SCALE", "0.3"))
        model = Prophet(
            growth="linear",
            yearly_seasonality=False,
            weekly_seasonality=False,
            daily_seasonality=False,
            changepoint_prior_scale=prior_scale,
            changepoint_range=0.95,
            interval_width=0.95,
        )

        try:
            model.fit(df)
            future = model.make_future_dataframe(periods=horizon_steps, freq=freq, include_history=True)
            fcst = model.predict(future)
        except Exception as e:
            logger.error(f"Prophet fitting/prediction failed: {e}")
            raise HTTPException(
                status_code=500, detail=f"Prophet model fitting error: {str(e)}"
            ) from e

        out_df = fcst[["ds", "yhat", "yhat_lower", "yhat_upper"]].copy()
        out_df["yhat"] = out_df["yhat"].clip(lower=0.0)
        out_df["yhat_lower"] = out_df["yhat_lower"].clip(lower=0.0)
        out_df["yhat_upper"] = out_df["yhat_upper"].clip(lower=0.0)

        set_last_fitting_timestamp(time.time())
        set_last_observation_count(len(df))
        return out_df.reset_index(drop=True)
    finally:
        set_is_fitting(False)


# ---------------------------------------------------------------------------
# Core Forecasting Orchestrator
# ---------------------------------------------------------------------------

def get_or_generate_forecast(force_refresh: bool = False) -> Tuple[pd.DataFrame, str, str]:
    """
    Returns (forecast_dataframe, provenance, source_detail).
    Checks cache first unless force_refresh is True.
    Exclusively fits Prophet on live Prometheus observations.
    """
    ttl = int(os.getenv("FORECAST_CACHE_TTL_SECONDS", str(FORECAST_CACHE_TTL_SECONDS)))
    if not force_refresh and forecast_cache.is_valid(ttl):
        logger.debug("Returning cached Prophet forecast.")
        return forecast_cache.df, forecast_cache.provenance, forecast_cache.source_detail

    with _forecast_lock:
        # Re-check cache inside lock to serialize concurrent callers safely
        if not force_refresh and forecast_cache.is_valid(ttl):
            logger.debug("Returning freshly updated cached Prophet forecast.")
            return forecast_cache.df, forecast_cache.provenance, forecast_cache.source_detail

        # Prevent duplicate fit if another thread completed a refresh very recently (< 1.0s)
        if force_refresh and forecast_cache.df is not None and (time.time() - forecast_cache.timestamp) < 1.0:
            logger.debug("Reusing forecast refreshed less than 1s ago.")
            return forecast_cache.df, forecast_cache.provenance, forecast_cache.source_detail

        prom_url = get_prometheus_url()
        prom_query = os.getenv("PROMETHEUS_QUERY", PROMETHEUS_QUERY)
        history_sec = int(os.getenv("HISTORY_WINDOW_SECONDS", str(HISTORY_WINDOW_SECONDS)))
        step = os.getenv("QUERY_STEP", QUERY_STEP)
        horizon = int(os.getenv("FORECAST_HORIZON_STEPS", str(FORECAST_HORIZON_STEPS)))
        seed = int(os.getenv("FORECAST_SEED", str(RANDOM_SEED)))

        # Attempt live Prometheus path if URL configured
        if prom_url:
            logger.info(f"Retrieving live metrics from Prometheus ({prom_url})...")
            end_time = time.time()
            start_time = end_time - history_sec
            try:
                points = fetch_prometheus_range_metrics(
                    prometheus_url=prom_url,
                    query=prom_query,
                    start_time=start_time,
                    end_time=end_time,
                    step=step,
                    timeout=float(os.getenv("PROMETHEUS_TIMEOUT_SECONDS", str(PROMETHEUS_TIMEOUT_SECONDS))),
                )
                df_in = parse_prometheus_to_prophet_dataframe(
                    points, min_observations=int(os.getenv("MIN_OBSERVATIONS_FOR_FIT", str(MIN_OBSERVATIONS_FOR_FIT)))
                )
                logger.info(f"Fitting Prophet model on {len(df_in)} live Prometheus observations...")
                fcst_df = fit_prophet_and_forecast(df_in, horizon_steps=horizon, freq=step, seed=seed)
                provenance = "live_prometheus"
                detail = f"Prometheus query on '{prom_query}' over {history_sec}s window"
                forecast_cache.update(fcst_df, provenance, detail, history_df=df_in)
                set_last_forecast_error(None)
                return fcst_df, provenance, detail
            except HTTPException as e:
                set_last_forecast_error(e.detail)
                if force_refresh:
                    forecast_cache.clear()
                logger.warning(f"Live Prometheus forecasting failed: {e.detail}")
                raise e
            except Exception as e:
                err_msg = str(e)
                set_last_forecast_error(err_msg)
                if force_refresh:
                    forecast_cache.clear()
                logger.warning(f"Live Prometheus forecasting failed with error: {err_msg}")
                raise HTTPException(status_code=500, detail=f"Forecasting error: {err_msg}") from e

        # No Prometheus URL configured
        err_detail = "Prometheus is not configured (PROMETHEUS_URL empty). Live Prometheus observations are required to fit Prophet."
        set_last_forecast_error(err_detail)
        if force_refresh:
            forecast_cache.clear()
        raise HTTPException(
            status_code=503,
            detail=err_detail,
        )


# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------

@app.get("/health", response_model=HealthResponse)
def get_health():
    """Health check endpoint indicating whether the backend API is operational."""
    prom_url = get_prometheus_url()
    prom_connected = False
    if prom_url:
        try:
            r = requests.get(f"{prom_url}/api/v1/query", params={"query": "up"}, timeout=2.0)
            prom_connected = (r.status_code == 200)
        except Exception:
            prom_connected = False

    auto_enabled = os.getenv("ENABLE_AUTO_REFRESH", str(ENABLE_AUTO_REFRESH)).lower() in ("true", "1", "yes")
    refresh_sec = float(os.getenv("REFRESH_INTERVAL_SECONDS", str(REFRESH_INTERVAL_SECONDS)))
    task_running = _refresh_task is not None and not _refresh_task.done()

    last_ts = PREDICTION_TIMESTAMP_GAUGE._value.get()
    now = time.time()
    age = max(0.0, round(now - last_ts, 1)) if last_ts > 0 else None
    is_fresh = bool(age is not None and age < 45.0)

    last_fit_ts = get_last_fitting_timestamp()
    obs_cnt = get_last_observation_count()
    model_stat = get_model_status()

    return HealthResponse(
        status="ok",
        service="predictive-k8s-autoscaling-backend",
        version="1.2.0",
        prometheus_configured=bool(prom_url),
        prometheus_connected=prom_connected,
        auto_refresh_enabled=auto_enabled,
        refresh_interval_seconds=refresh_sec,
        background_task_running=task_running,
        last_prediction_timestamp=round(last_ts, 2) if last_ts > 0 else None,
        prediction_age_seconds=age,
        is_fresh=is_fresh,
        last_forecast_error=get_last_forecast_error(),
        last_fitting_timestamp=round(last_fit_ts, 2) if last_fit_ts else None,
        valid_historical_observations=obs_cnt,
        model_status=model_stat,
        prediction_source="Live Prophet only",
    )


@app.get("/api/forecast", response_model=ForecastResponse)
def get_forecast(
    limit: Optional[int] = Query(None, ge=1, le=1000, description="Limit returned forecast points"),
    force_refresh: bool = Query(False, description="Force re-querying Prometheus and fitting a new Prophet model"),
):
    """
    Returns the Prophet workload forecast.
    Provenance indicates 'live_prometheus' or 'none'.
    """
    fcst_df, provenance, source_detail = get_or_generate_forecast(force_refresh=force_refresh)

    if limit is not None:
        fcst_df = fcst_df.tail(limit)

    items = []
    for _, row in fcst_df.iterrows():
        items.append(
            ForecastItem(
                ds=to_utc_iso(row["ds"]),
                yhat=round(float(row["yhat"]), 4),
                yhat_lower=round(float(row["yhat_lower"]), 4) if pd.notnull(row.get("yhat_lower")) else None,
                yhat_upper=round(float(row["yhat_upper"]), 4) if pd.notnull(row.get("yhat_upper")) else None,
            )
        )

    history_items = []
    if forecast_cache.history_df is not None:
        for _, h_row in forecast_cache.history_df.tail(limit or 50).iterrows():
            history_items.append(
                HistoricalItem(
                    ds=to_utc_iso(h_row["ds"]),
                    actual_rps=round(max(0.0, float(h_row["y"])), 4),
                )
            )

    last_fit_ts = get_last_fitting_timestamp()
    obs_cnt = get_last_observation_count()
    model_stat = get_model_status()

    return ForecastResponse(
        provenance=provenance,
        source_detail=source_detail,
        total_points=len(items),
        data=items,
        history=history_items,
        generated_at_epoch=round(forecast_cache.timestamp, 3),
        horizon_steps=len(items),
        last_fitting_timestamp=round(last_fit_ts, 2) if last_fit_ts else None,
        valid_historical_observations=obs_cnt,
        model_status=model_stat,
        prediction_source="Live Prophet only",
    )


@app.get("/api/metrics", response_model=MetricsResponse)
def get_metrics():
    """
    Returns the latest observed request-rate measurement and forecast summary.
    """
    observed_obj: Optional[ObservedMetrics] = None
    forecast_obj: Optional[ForecastSummary] = None
    provenance = "none"

    # Attempt latest observed metric
    prom_url = get_prometheus_url()
    prom_query = os.getenv("PROMETHEUS_QUERY", PROMETHEUS_QUERY)

    if prom_url:
        try:
            # Query instant vector for latest observed rate
            endpoint = f"{prom_url}/api/v1/query"
            resp = requests.get(endpoint, params={"query": prom_query}, timeout=5.0)
            if resp.status_code == 200:
                res_json = resp.json()
                results = res_json.get("data", {}).get("result", [])
                if results and "value" in results[0]:
                    raw_epoch, raw_val = results[0]["value"]
                    observed_obj = ObservedMetrics(
                        timestamp_utc=pd.to_datetime(float(raw_epoch), unit="s", utc=True).isoformat(),
                        epoch_timestamp=float(raw_epoch),
                        collection_status="ok",
                        http_work_rps=round(max(0.0, float(raw_val)), 4),
                    )
                    provenance = "live_prometheus"
                else:
                    observed_obj = ObservedMetrics(
                        timestamp_utc=pd.to_datetime(time.time(), unit="s", utc=True).isoformat(),
                        epoch_timestamp=time.time(),
                        collection_status="idle",
                        http_work_rps=0.0,
                    )
                    provenance = "live_prometheus"
        except Exception as e:
            logger.warning(f"Failed to query instant metric from Prometheus: {e}")

    # Load latest forecast prediction only if valid, cached, and fresh (<45s)
    try:
        fcst_df, fcst_prov, _ = get_or_generate_forecast(force_refresh=False)
        last_pred_ts = PREDICTION_TIMESTAMP_GAUGE._value.get()
        cache_ts = forecast_cache.timestamp
        if last_pred_ts > 0:
            is_pred_fresh = (time.time() - last_pred_ts) < 45.0
        elif cache_ts > 0:
            is_pred_fresh = (time.time() - cache_ts) < 45.0
        else:
            is_pred_fresh = False

        if is_pred_fresh and fcst_df is not None and not fcst_df.empty:
            latest_f = fcst_df.iloc[-1]
            forecast_obj = ForecastSummary(
                ds=to_utc_iso(latest_f["ds"]),
                yhat=round(float(latest_f["yhat"]), 4),
                yhat_lower=round(float(latest_f["yhat_lower"]), 4) if pd.notnull(latest_f.get("yhat_lower")) else None,
                yhat_upper=round(float(latest_f["yhat_upper"]), 4) if pd.notnull(latest_f.get("yhat_upper")) else None,
                provenance=fcst_prov,
            )
        else:
            forecast_obj = None
    except Exception as e:
        logger.warning(f"Forecast unavailable for /api/metrics: {e}")
        forecast_obj = None

    if observed_obj is None and forecast_obj is None:
        if not prom_url:
            raise HTTPException(
                status_code=503,
                detail="Neither observed telemetry nor forecast projections could be retrieved.",
            )
        observed_obj = ObservedMetrics(
            timestamp_utc=pd.to_datetime(time.time(), unit="s", utc=True).isoformat(),
            epoch_timestamp=time.time(),
            collection_status="idle",
            http_work_rps=0.0,
        )
        provenance = "live_prometheus" if prom_url else "none"

    last_fit_ts = get_last_fitting_timestamp()
    obs_cnt = get_last_observation_count()
    model_stat = get_model_status()

    return MetricsResponse(
        status="ok",
        observed=observed_obj,
        forecast=forecast_obj,
        provenance=provenance,
        note="Live telemetry from Prometheus.",
        last_fitting_timestamp=round(last_fit_ts, 2) if last_fit_ts else None,
        valid_historical_observations=obs_cnt,
        model_status=model_stat,
        prediction_source="Live Prophet only",
    )


# ---------------------------------------------------------------------------
# Prediction Calculation & Background Refresh Functions
# ---------------------------------------------------------------------------

def refresh_prediction(
    horizon_steps: int = DEFAULT_PREDICTION_HORIZON_STEPS,
    aggregation: str = "point",
    force_refresh: bool = True,
) -> Tuple[float, str, str, str, int]:
    """
    Computes predicted load for the given horizon and updates Prometheus gauges.
    Returns (predicted_val, provenance, target_timestamp, calc_method, available_steps).
    Preserves the last valid forecast and timestamp on transient failures so KEDA
    can rely on the 45s freshness gate instead of receiving false zero predictions.
    Synchronized with _forecast_lock to ensure atomic gauge updates.
    """
    with _forecast_lock:
        try:
            fcst_df, provenance, _ = get_or_generate_forecast(force_refresh=force_refresh)
            set_last_forecast_error(None)
        except HTTPException as e:
            set_last_forecast_error(e.detail)
            logger.warning(f"Forecast refresh failed (HTTP {e.status_code}); preserving last valid forecast: {e.detail}")
            raise
        except Exception as e:
            set_last_forecast_error(str(e))
            logger.error(f"Forecast refresh failed unexpectedly; preserving last valid forecast: {e}")
            raise

        if len(fcst_df) == 0:
            err_msg = "Forecast series contains no predictions."
            set_last_forecast_error(err_msg)
            logger.warning(f"Forecast refresh rejected; preserving last valid forecast: {err_msg}")
            raise HTTPException(status_code=422, detail=err_msg)

        # Identify boundary between historical observations and strictly future projected steps
        last_hist_ds = None
        if forecast_cache.history_df is not None and not forecast_cache.history_df.empty:
            last_hist_ds = forecast_cache.history_df["ds"].max()
        elif len(fcst_df) > horizon_steps:
            last_hist_ds = fcst_df.iloc[-horizon_steps - 1]["ds"]

        if last_hist_ds is not None:
            ds_series = pd.to_datetime(fcst_df["ds"], utc=True)
            hist_cutoff = pd.to_datetime(last_hist_ds, utc=True)
            future_df = fcst_df[ds_series > hist_cutoff]
        else:
            future_df = fcst_df.tail(min(horizon_steps, len(fcst_df)))

        if future_df.empty:
            err_msg = "Forecast series contains no future predictions beyond historical observations."
            set_last_forecast_error(err_msg)
            logger.warning(f"Forecast refresh rejected; preserving last valid forecast: {err_msg}")
            raise HTTPException(status_code=422, detail=err_msg)

        available_steps = min(horizon_steps, len(future_df))
        window_df = future_df.head(available_steps).copy()

        # Filter out any invalid, NaN, or infinite predictions
        finite_mask = np.isfinite(window_df["yhat"].astype(float))
        valid_window_df = window_df[finite_mask]
        if valid_window_df.empty:
            err_msg = "Forecast future window contains only invalid or non-finite predictions."
            set_last_forecast_error(err_msg)
            logger.warning(f"Forecast refresh rejected; preserving last valid forecast: {err_msg}")
            raise HTTPException(status_code=422, detail=err_msg)

        # Proactive scaling: evaluate forecasted future demand over the lookahead horizon
        # to trigger scaling early enough before traffic exceeds the 10 RPS-per-pod threshold
        if aggregation == "mean":
            predicted_val = float(valid_window_df["yhat"].mean())
            target_timestamp = to_utc_iso(valid_window_df.iloc[-1]["ds"])
            calc_method = f"mean predicted load over next {len(valid_window_df)} forecast steps"
        elif aggregation == "point":
            target_row = valid_window_df.iloc[-1]
            predicted_val = float(target_row["yhat"])
            target_timestamp = to_utc_iso(target_row["ds"])
            calc_method = f"point prediction at horizon step {len(valid_window_df)}"
        else:  # "max" or proactive autoscaling default
            predicted_val = float(valid_window_df["yhat"].max())
            peak_row = valid_window_df.loc[valid_window_df["yhat"].idxmax()]
            target_timestamp = to_utc_iso(peak_row["ds"])
            calc_method = f"maximum predicted load over next {len(valid_window_df)} forecast steps (proactive lookahead)"

        if not math.isfinite(predicted_val):
            err_msg = f"Aggregated predicted value is not finite: {predicted_val}"
            set_last_forecast_error(err_msg)
            logger.warning(f"Forecast refresh rejected; preserving last valid forecast: {err_msg}")
            raise HTTPException(status_code=422, detail=err_msg)

        predicted_val = max(0.0, round(predicted_val, 4))
        now_epoch = time.time() if force_refresh else (forecast_cache.timestamp if forecast_cache.timestamp > 0 else time.time())

        # Update Prometheus gauges with the latest forecast, provenance, and freshness timestamp
        PREDICTED_LOAD_GAUGE.set(predicted_val)
        provenance_val = 1.0 if provenance == "live_prometheus" else 0.0
        PREDICTION_PROVENANCE_GAUGE.set(provenance_val)
        PREDICTION_TIMESTAMP_GAUGE.set(now_epoch)

        return predicted_val, provenance, target_timestamp, calc_method, available_steps


async def background_prediction_refresh_loop():
    """
    Periodically invokes the forecasting pipeline in a background worker to update
    predicted_http_work_rps and prediction_provenance Prometheus gauges.
    Survives transient errors without crashing.
    """
    interval = float(os.getenv("REFRESH_INTERVAL_SECONDS", str(REFRESH_INTERVAL_SECONDS)))
    horizon = int(os.getenv("AUTO_REFRESH_HORIZON_STEPS", str(AUTO_REFRESH_HORIZON_STEPS)))
    agg = os.getenv("AUTO_REFRESH_AGGREGATION", AUTO_REFRESH_AGGREGATION)
    logger.info(
        f"Starting background prediction refresh loop: interval={interval}s, "
        f"horizon={horizon}, aggregation={agg}"
    )

    while True:
        try:
            # Execute synchronous Prometheus queries and Prophet fitting in a thread pool
            predicted_val, provenance, _, _, _ = await asyncio.to_thread(
                refresh_prediction,
                horizon_steps=horizon,
                aggregation=agg,
                force_refresh=True,
            )
            logger.info(
                f"Background refresh successful: predicted_load={predicted_val} RPS, "
                f"provenance={provenance}"
            )
        except asyncio.CancelledError:
            logger.info("Background prediction refresh loop cancelled.")
            break
        except HTTPException as e:
            logger.warning(f"Background prediction refresh encountered HTTP error: {e.detail}")
        except Exception as e:
            logger.warning(f"Background prediction refresh error: {e}")

        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            logger.info("Background prediction refresh loop cancelled during sleep.")
            break


def start_prediction_refresh_loop() -> Optional[asyncio.Task]:
    """Starts the background prediction refresh loop task if not already running."""
    global _refresh_task
    auto_enabled = os.getenv("ENABLE_AUTO_REFRESH", str(ENABLE_AUTO_REFRESH)).lower() in ("true", "1", "yes")
    if not auto_enabled:
        logger.info("Background prediction refresh loop disabled (ENABLE_AUTO_REFRESH=false).")
        return None

    if _refresh_task is not None and not _refresh_task.done():
        logger.debug("Background prediction refresh loop is already active.")
        return _refresh_task

    try:
        loop = asyncio.get_running_loop()
        _refresh_task = loop.create_task(background_prediction_refresh_loop())
        logger.info("Background prediction refresh task spawned.")
        return _refresh_task
    except RuntimeError as e:
        logger.warning(f"Could not start background prediction refresh loop (no running event loop): {e}")
        return None


async def stop_prediction_refresh_loop():
    """Cancels and cleanly awaits the background prediction refresh task."""
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        logger.info("Stopping background prediction refresh task...")
        _refresh_task.cancel()
        try:
            await _refresh_task
        except asyncio.CancelledError:
            pass
        logger.info("Background prediction refresh task stopped.")
    _refresh_task = None


@app.get("/api/predicted-load", response_model=PredictedLoadResponse)
def get_predicted_load(
    horizon_steps: int = Query(
        DEFAULT_PREDICTION_HORIZON_STEPS,
        ge=1,
        le=50,
        description="Number of steps ahead in the forecast to retrieve for autoscaling decision",
    ),
    aggregation: str = Query(
        "point",
        pattern="^(point|mean|max)$",
        description="Aggregation method: 'point' (horizon step), 'mean' (window average), or 'max' (window peak)",
    ),
    force_refresh: bool = Query(False, description="Force refreshing the model prediction"),
):
    """
    Returns a numeric, non-negative predicted load value suitable for consumption
    by a future KEDA external metric scaler.

    Provenance specifies whether the prediction was generated from 'live_prometheus'
    or 'none'.
    """
    predicted_val, provenance, target_timestamp, calc_method, available_steps = refresh_prediction(
        horizon_steps=horizon_steps,
        aggregation=aggregation,
        force_refresh=force_refresh,
    )

    return PredictedLoadResponse(
        metric_name="predicted_http_work_rps",
        unit="requests_per_second",
        predicted_load=predicted_val,
        target_timestamp=target_timestamp,
        horizon_steps=available_steps,
        calculation_method=calc_method,
        provenance=provenance,
        keda_integration_status="ready_for_keda_external_scaler",
    )


@app.get("/metrics")
def get_prometheus_metrics():
    """
    Exposes the most recently calculated Prometheus metrics and Gauges
    for Prometheus scraping and KEDA predictive autoscaling.

    Does not independently fit Prophet or query Prometheus; returns current state instantly.
    """
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------------------------------------------------------------------------
# Extended Models for Dashboard & Cluster Monitoring
# ---------------------------------------------------------------------------

class PodInfo(BaseModel):
    name: str
    phase: str
    ready: bool
    restarts: int = 0
    cpu_cores: Optional[float] = None
    memory_mb: Optional[float] = None


class KubernetesStatusResponse(BaseModel):
    deployment_name: str = "target-app"
    namespace: str = "default"
    current_replicas: int = 1
    desired_replicas: int = 1
    available_replicas: int = 1
    max_replicas: int = 10
    min_replicas: int = 1
    running_pods: int = 1
    pending_pods: int = 0
    failed_pods: int = 0
    cpu_usage_cores: float = 0.0
    memory_working_set_mb: float = 0.0
    collection_status: str = "ok"
    provenance: str = "none"
    cluster_connected: bool = True
    pods: List[PodInfo] = Field(default_factory=list)


class HpaCondition(BaseModel):
    type: str
    status: str
    reason: Optional[str] = None
    message: Optional[str] = None
    last_transition_time: Optional[str] = None


class HpaScalingEvent(BaseModel):
    timestamp: Optional[str] = None
    type: str = "Normal"
    reason: str
    message: str
    object: Optional[str] = None


class CpuHpaConfig(BaseModel):
    name: str = "target-app-hpa"
    namespace: str = "default"
    target_deployment: str = "target-app"
    min_replicas: int = 1
    max_replicas: int = 10
    target_cpu_utilization_percent: int = 50
    scale_up_stabilization_seconds: int = 0
    scale_down_stabilization_seconds: int = 15
    scale_up_policies: List[Dict[str, Any]] = Field(default_factory=list)
    scale_down_policies: List[Dict[str, Any]] = Field(default_factory=list)


class CpuHpaStatusResponse(BaseModel):
    is_applied: bool
    is_active_controller: bool
    active_controller: str = "none"
    active_controller_name: str
    hpa_name: str = "target-app-hpa"
    target_deployment: str = "target-app"
    current_cpu_utilization_percent: Optional[float] = None
    target_cpu_utilization_percent: int = 50
    current_replicas: int = 1
    desired_replicas: int = 1
    min_replicas: int = 1
    max_replicas: int = 10
    raw_cpu_cores: Optional[float] = None
    cpu_usage_millicores: Optional[float] = None
    cpu_request_millicores: Optional[float] = None
    conditions: List[HpaCondition] = Field(default_factory=list)
    scaling_events: List[HpaScalingEvent] = Field(default_factory=list)
    last_fitting_timestamp: Optional[float] = None
    valid_historical_observations: int = 0
    model_status: str = "Waiting for data"
    prediction_source: str = "Live Prophet only"
    config: CpuHpaConfig


class AutoscalingStatusResponse(BaseModel):
    scaledobject_name: str = "target-app-predictive-scaledobject"
    hpa_name: str = "keda-hpa-target-app-predictive-scaledobject"
    target_deployment: str = "target-app"
    min_replicas: int = 1
    max_replicas: int = 10
    polling_interval_seconds: int = 5
    cooldown_period_seconds: int = 30
    metric_name: str = "predicted_http_work_rps"
    metric_threshold: float = 10.0
    query: str = "max(predicted_http_work_rps) and (max(prediction_timestamp_seconds) > 0) and ((time() - max(prediction_timestamp_seconds)) < 45)"
    current_predicted_load: float = 0.0
    current_provenance: str = "live_prometheus"
    last_prediction_timestamp: float = 0.0
    prediction_age_seconds: float = 0.0
    is_fresh: bool = False
    freshness_threshold_seconds: float = 45.0
    fallback_configured: bool = True
    fallback_threshold: int = 3
    fallback_replicas: int = 2
    fallback_active: bool = False
    scaledobject_state: str = "Active"
    ready_status: bool = True
    active_status: bool = True
    forecast_status: str = "waiting_for_data"
    forecast_error: Optional[str] = None
    last_scale_event: Optional[str] = None
    active_controller: str = "keda"
    active_controller_name: str = "KEDA Predictive Autoscaler (target-app-predictive-scaledobject)"
    scaledobject_present: bool = False
    conditions: List[HpaCondition] = Field(default_factory=list)
    scaling_events: List[HpaScalingEvent] = Field(default_factory=list)
    last_fitting_timestamp: Optional[float] = None
    valid_historical_observations: int = 0
    model_status: str = "Waiting for data"
    prediction_source: str = "Live Prophet only"
    cpu_utilization_percent: Optional[float] = None
    cpu_usage_millicores: Optional[float] = None
    cpu_request_millicores: Optional[float] = None
    actual_rps: float = 0.0
    forecasted_future_rps: float = 0.0
    forecast_timestamp: Optional[float] = None
    hpa_desired_replicas: int = 1
    ready_replicas: int = 1
    current_replicas: int = 1


class WorkloadStartRequest(BaseModel):
    profile: str = Field(..., description="Workload profile: stable, gradual, bursty, periodic, noisy")
    duration: int = Field(120, ge=10, le=600, description="Duration in seconds")
    user_count: int = Field(6, ge=1, le=50, description="Target user concurrency")
    spawn_rate: int = Field(2, ge=1, le=10, description="Users spawned per second")


class WorkloadStatusResponse(BaseModel):
    is_running: bool
    active_profile: Optional[str] = None
    pid: Optional[int] = None
    started_at_epoch: Optional[float] = None
    elapsed_seconds: float = 0.0
    duration_seconds: Optional[int] = None
    user_count: Optional[int] = None
    target_url: str = "http://127.0.0.1:8000"
    target_host: Optional[str] = None


class ProfileMetrics(BaseModel):
    profile: str
    total_samples: int
    duration_seconds: float
    p50_latency_ms: float
    p95_latency_ms: float
    p99_latency_ms: float
    avg_cpu_cores: float
    max_cpu_cores: float
    avg_cpu_percent: Optional[float] = None
    avg_memory_mb: float
    avg_replicas: float
    max_replicas: float
    min_replicas: float
    scaling_delay_seconds: Optional[float] = None
    slo_violations_count: int = 0
    slo_violation_duration_seconds: float = 0.0
    total_core_seconds: float = 0.0
    error_count: int = 0
    error_rate_pct: float = 0.0
    mae: Optional[float] = None
    rmse: Optional[float] = None
    has_data: bool = True


class ProfileComparison(BaseModel):
    profile: str
    description: str
    hpa: Optional[ProfileMetrics] = None
    predictive: Optional[ProfileMetrics] = None
    comparison_summary: Optional[Dict[str, Any]] = None


class ExperimentComparisonResponse(BaseModel):
    available_profiles: List[str]
    comparisons: Dict[str, ProfileComparison]


# ---------------------------------------------------------------------------
# Global Workload Generator & Collector State
# ---------------------------------------------------------------------------

_workload_process: Optional[subprocess.Popen] = None
_collector_process: Optional[subprocess.Popen] = None
_workload_meta: Dict[str, Any] = {
    "profile": None,
    "started_at": 0.0,
    "duration": 120,
    "user_count": 6,
    "autoscaler_type": "hpa",
    "output_file": None,
    "is_running": False,
}
_workload_lock = threading.Lock()
_workload_log_files: List[Any] = []


# ---------------------------------------------------------------------------
# Dynamic Kubernetes & KEDA Status Helpers
# ---------------------------------------------------------------------------

def get_scaledobject_manifest_config() -> Dict[str, Any]:
    manifest_path = BASE_DIR / "kubernetes" / "target-app-predictive-scaledobject.yaml"
    cfg = {
        "name": "target-app-predictive-scaledobject",
        "hpa_name": "keda-hpa-target-app-predictive-scaledobject",
        "query": "max(predicted_http_work_rps) and (max(prediction_timestamp_seconds) > 0) and ((time() - max(prediction_timestamp_seconds)) < 45)",
        "threshold": 10.0,
        "min_replicas": 1,
        "max_replicas": 10,
        "polling_interval": 5,
        "cooldown_period": 30,
        "fallback_threshold": 3,
        "fallback_replicas": 2,
    }
    if manifest_path.is_file():
        try:
            import yaml
            doc = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            if doc and isinstance(doc, dict):
                spec = doc.get("spec", {})
                cfg["name"] = doc.get("metadata", {}).get("name", cfg["name"])
                cfg["min_replicas"] = spec.get("minReplicaCount", cfg["min_replicas"])
                cfg["max_replicas"] = spec.get("maxReplicaCount", cfg["max_replicas"])
                cfg["polling_interval"] = spec.get("pollingInterval", cfg["polling_interval"])
                cfg["cooldown_period"] = spec.get("cooldownPeriod", cfg["cooldown_period"])
                fb = spec.get("fallback", {})
                cfg["fallback_threshold"] = fb.get("failureThreshold", cfg["fallback_threshold"])
                cfg["fallback_replicas"] = fb.get("replicas", cfg["fallback_replicas"])
                triggers = spec.get("triggers", [])
                if triggers and isinstance(triggers[0], dict):
                    meta = triggers[0].get("metadata", {})
                    if "query" in meta:
                        cfg["query"] = meta["query"]
                    if "threshold" in meta:
                        cfg["threshold"] = float(meta["threshold"])
        except Exception as e:
            logger.warning(f"Error reading ScaledObject manifest: {e}")
    return cfg


def get_keda_scaledobject_live_status():
    try:
        res = subprocess.run(
            ["kubectl", "get", "scaledobject", "target-app-predictive-scaledobject", "-o", "json"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if res.returncode == 0:
            import json
            data = json.loads(res.stdout)
            status = data.get("status", {})
            conds = {c.get("type"): (c.get("status") == "True") for c in status.get("conditions", [])}
            return {
                "ready": conds.get("Ready", True),
                "active": conds.get("Active", True),
                "fallback": conds.get("Fallback", False),
                "hpa_name": status.get("hpaName", "keda-hpa-target-app-predictive-scaledobject"),
                "failures": status.get("health", {}).get("s0-prometheus", {}).get("numberOfFailures", 0),
            }
    except Exception:
        pass
    return None


def get_cpu_hpa_manifest_config() -> CpuHpaConfig:
    """Parses traditional CPU HPA configuration from kubernetes/target-app-hpa.yaml."""
    manifest_path = BASE_DIR / "kubernetes" / "target-app-hpa.yaml"
    for cand in [
        manifest_path,
        Path("/app/kubernetes/target-app-hpa.yaml"),
        Path("kubernetes/target-app-hpa.yaml"),
        Path(__file__).parent / "kubernetes" / "target-app-hpa.yaml",
        Path(__file__).parent.parent / "kubernetes" / "target-app-hpa.yaml",
    ]:
        if cand.is_file():
            manifest_path = cand
            break
    cfg = CpuHpaConfig()
    if manifest_path.is_file():
        try:
            import yaml
            doc = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            if doc and isinstance(doc, dict):
                spec = doc.get("spec", {})
                cfg.name = doc.get("metadata", {}).get("name", cfg.name)
                cfg.target_deployment = spec.get("scaleTargetRef", {}).get("name", cfg.target_deployment)
                cfg.min_replicas = int(spec.get("minReplicas", cfg.min_replicas))
                cfg.max_replicas = int(spec.get("maxReplicas", cfg.max_replicas))
                metrics = spec.get("metrics", [])
                if metrics and isinstance(metrics[0], dict):
                    res = metrics[0].get("resource", {})
                    cfg.target_cpu_utilization_percent = int(res.get("target", {}).get("averageUtilization", cfg.target_cpu_utilization_percent))
                behavior = spec.get("behavior", {})
                scale_up = behavior.get("scaleUp", {})
                cfg.scale_up_stabilization_seconds = int(scale_up.get("stabilizationWindowSeconds", cfg.scale_up_stabilization_seconds))
                cfg.scale_up_policies = scale_up.get("policies", [])
                scale_down = behavior.get("scaleDown", {})
                cfg.scale_down_stabilization_seconds = int(scale_down.get("stabilizationWindowSeconds", cfg.scale_down_stabilization_seconds))
                cfg.scale_down_policies = scale_down.get("policies", [])
        except Exception as e:
            logger.warning(f"Error reading CPU HPA manifest: {e}")
    return cfg


def get_kubernetes_scaling_events(object_filter: str = "") -> List[HpaScalingEvent]:
    """Retrieves actual Kubernetes scaling and metric events from the cluster."""
    events = []
    try:
        res = subprocess.run(
            ["kubectl", "get", "events", "-n", "default", "-o", "json"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if res.returncode == 0:
            import json
            data = json.loads(res.stdout)
            for item in data.get("items", []):
                obj = item.get("involvedObject", {})
                name = obj.get("name", "")
                kind = obj.get("kind", "")
                if object_filter:
                    if object_filter.lower() not in name.lower() and object_filter.lower() not in kind.lower():
                        continue
                ts = item.get("lastTimestamp") or item.get("eventTime") or item.get("firstTimestamp")
                events.append(
                    HpaScalingEvent(
                        timestamp=ts,
                        type=item.get("type", "Normal"),
                        reason=item.get("reason", "Unknown"),
                        message=item.get("message", ""),
                        object=f"{kind}/{name}",
                    )
                )
    except Exception:
        pass
    return events[:15]


def get_active_autoscaler_controller() -> Tuple[str, str, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    Determines which autoscaler controller currently governs Deployment/target-app.
    Queries live Kubernetes HPA state via kubectl or Prometheus kube-state-metrics.
    Returns: (controller_key, controller_name, keda_hpa_json, cpu_hpa_json)
    """
    keda_hpa = None
    cpu_hpa = None

    # 1. Attempt live query via kubectl (when run with cluster credentials or in tests)
    try:
        res = subprocess.run(
            ["kubectl", "get", "hpa", "-n", "default", "-o", "json"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if res.returncode == 0:
            import json
            data = json.loads(res.stdout)
            for item in data.get("items", []):
                hpa_name = item.get("metadata", {}).get("name", "")
                target_ref = item.get("spec", {}).get("scaleTargetRef", {}).get("name", "")
                if target_ref == "target-app":
                    if "keda" in hpa_name.lower():
                        keda_hpa = item
                    elif "target-app-hpa" in hpa_name.lower():
                        cpu_hpa = item
    except Exception:
        pass

    # 2. If not detected via kubectl (e.g. running inside container without kubectl binary or RBAC),
    # query Prometheus kube-state-metrics for real-time HPA presence
    if keda_hpa is None and cpu_hpa is None:
        prom_url = get_prometheus_url()
        if prom_url:
            try:
                r = requests.get(
                    f"{prom_url}/api/v1/query",
                    params={"query": 'kube_horizontalpodautoscaler_info{scaletargetref_name="target-app"}'},
                    timeout=3.0,
                )
                if r.status_code == 200:
                    results = r.json().get("data", {}).get("result", [])
                    for res_item in results:
                        metric = res_item.get("metric", {})
                        hpa_name = metric.get("horizontalpodautoscaler", "")
                        if "keda" in hpa_name.lower():
                            keda_hpa = {"metadata": {"name": hpa_name}, "spec": {"scaleTargetRef": {"name": "target-app"}}, "source": "prometheus"}
                        elif "target-app-hpa" in hpa_name.lower():
                            cpu_hpa = {"metadata": {"name": hpa_name}, "spec": {"scaleTargetRef": {"name": "target-app"}}, "source": "prometheus"}
            except Exception as e:
                logger.warning(f"Failed to query Prometheus for HPA info: {e}")

    if keda_hpa and cpu_hpa:
        return "conflict", "Dual Controller Conflict (both KEDA and CPU HPA targeting target-app)", keda_hpa, cpu_hpa
    elif keda_hpa:
        return "keda", "KEDA Predictive Autoscaler (keda-hpa-target-app-predictive-scaledobject)", keda_hpa, cpu_hpa
    elif cpu_hpa:
        return "cpu-hpa", "Traditional CPU HPA (target-app-hpa)", keda_hpa, cpu_hpa
    return "none", "No Active Autoscaler (Neither KEDA nor CPU HPA detected in cluster)", None, None


# ---------------------------------------------------------------------------
# Dashboard API Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/kubernetes/status", response_model=KubernetesStatusResponse)
def get_kubernetes_status():
    """
    Returns deployment and pod health metrics for target-app.
    Queries live Prometheus if configured, or falls back to latest observed telemetry.
    """
    prom_url = get_prometheus_url()
    deployment_name = os.getenv("TARGET_DEPLOYMENT_NAME", "target-app")
    
    current_reps = 1
    desired_reps = 1
    avail_reps = 1
    max_reps = 5
    min_reps = 1
    cpu_cores = 0.0
    mem_mb = 0.0
    collection_status = "ok"
    provenance = "none"

    if prom_url:
        try:
            queries = {
                "deployment_replicas": f'kube_deployment_status_replicas{{deployment="{deployment_name}"}}',
                "available_replicas": f'kube_deployment_status_replicas_available{{deployment="{deployment_name}"}}',
                "hpa_current": f'max(kube_horizontalpodautoscaler_status_current_replicas{{horizontalpodautoscaler=~".*{deployment_name}.*"}})',
                "hpa_desired": f'max(kube_horizontalpodautoscaler_status_desired_replicas{{horizontalpodautoscaler=~".*{deployment_name}.*"}})',
                "hpa_max": f'max(kube_horizontalpodautoscaler_spec_max_replicas{{horizontalpodautoscaler=~".*{deployment_name}.*"}})',
                "hpa_min": f'max(kube_horizontalpodautoscaler_spec_min_replicas{{horizontalpodautoscaler=~".*{deployment_name}.*"}})',
                "cpu": f'sum(rate(container_cpu_usage_seconds_total{{pod=~"{deployment_name}.*"}}[1m]))',
                "memory": f'sum(container_memory_working_set_bytes{{pod=~"{deployment_name}.*"}})',
            }
            results = {}
            for k, q in queries.items():
                try:
                    resp = requests.get(f"{prom_url}/api/v1/query", params={"query": q}, timeout=3.0)
                    if resp.status_code == 200:
                        data = resp.json().get("data", {}).get("result", [])
                        if data and "value" in data[0]:
                            results[k] = float(data[0]["value"][1])
                except Exception:
                    pass

            if "hpa_max" in results:
                max_reps = int(results["hpa_max"])
            if "hpa_min" in results:
                min_reps = int(results["hpa_min"])

            if "deployment_replicas" in results:
                current_reps = int(results["deployment_replicas"])
                provenance = "live_prometheus"
            elif "hpa_current" in results:
                current_reps = int(results["hpa_current"])
                provenance = "live_prometheus"

            if "hpa_desired" in results:
                desired_reps = int(results["hpa_desired"])
            else:
                desired_reps = current_reps

            if "available_replicas" in results:
                avail_reps = int(results["available_replicas"])
            else:
                avail_reps = current_reps

            if "cpu" in results:
                cpu_cores = round(results["cpu"], 4)
            if "memory" in results:
                mem_mb = round(results["memory"] / (1024 * 1024), 2)

        except Exception as e:
            logger.warning(f"Failed to query Prometheus for kubernetes status: {e}")

    # Build pod objects
    pods = []
    # Attempt to query live pods via kubectl if available
    try:
        k_res = subprocess.run(
            ["kubectl", "get", "pods", "-l", f"app={deployment_name}", "-o", "json"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if k_res.returncode == 0:
            import json
            k_data = json.loads(k_res.stdout)
            items = k_data.get("items", [])
            pod_count = max(1, len(items))
            for item in items:
                p_name = item["metadata"]["name"]
                p_phase = item["status"].get("phase", "Running")
                p_cs = item["status"].get("containerStatuses", [{}])
                p_ready = p_cs[0].get("ready", True) if p_cs else True
                p_restarts = p_cs[0].get("restartCount", 0) if p_cs else 0
                pods.append(
                    PodInfo(
                        name=p_name,
                        phase=p_phase,
                        ready=p_ready,
                        restarts=p_restarts,
                        cpu_cores=round(cpu_cores / pod_count, 4) if cpu_cores else 0.0,
                        memory_mb=round(mem_mb / pod_count, 2) if mem_mb else 0.0,
                    )
                )
    except Exception:
        pass

    if not pods:
        for i in range(max(1, current_reps)):
            pods.append(
                PodInfo(
                    name=f"{deployment_name}-{i+1}",
                    phase="Running",
                    ready=True,
                    restarts=0,
                    cpu_cores=round(cpu_cores / max(1, current_reps), 4) if cpu_cores else 0.0,
                    memory_mb=round(mem_mb / max(1, current_reps), 2) if mem_mb else 0.0,
                )
            )

    cluster_conn = (provenance == "live_prometheus" or bool(pods and pods[0].name != f"{deployment_name}-1"))

    return KubernetesStatusResponse(
        deployment_name=deployment_name,
        namespace="default",
        current_replicas=current_reps,
        desired_replicas=desired_reps,
        available_replicas=avail_reps,
        max_replicas=max_reps,
        min_replicas=min_reps,
        running_pods=current_reps,
        pending_pods=max(0, desired_reps - current_reps),
        failed_pods=0,
        cpu_usage_cores=cpu_cores,
        memory_working_set_mb=mem_mb,
        collection_status=collection_status,
        provenance=provenance,
        cluster_connected=cluster_conn,
        pods=pods,
    )


@app.get("/api/autoscaling/status", response_model=AutoscalingStatusResponse)
def get_autoscaling_status():
    """
    Returns real-time status of KEDA predictive autoscaling and HPA.
    Exposes metric thresholds, freshness age, fallback state, and scaling decision events.
    """
    manifest_cfg = get_scaledobject_manifest_config()
    live_keda = get_keda_scaledobject_live_status()

    last_ts = PREDICTION_TIMESTAMP_GAUGE._value.get()
    current_load = PREDICTED_LOAD_GAUGE._value.get()
    prov_val = PREDICTION_PROVENANCE_GAUGE._value.get()
    current_prov = "live_prometheus" if prov_val == 1.0 else "none"

    current_error = get_last_forecast_error()
    is_insufficient = current_error is not None and (
        "insufficient" in current_error.lower()
        or "waiting for sufficient" in current_error.lower()
        or "at least 5" in current_error.lower()
    )

    # If backend gauges are at 0 and NO forecast error has occurred, try reading from Prometheus or forecast_cache
    prom_url = get_prometheus_url()
    if last_ts == 0.0 and not current_error and prom_url:
        try:
            r = requests.get(f"{prom_url}/api/v1/query", params={"query": "max(prediction_timestamp_seconds)"}, timeout=2.0)
            if r.status_code == 200:
                res = r.json().get("data", {}).get("result", [])
                if res and "value" in res[0]:
                    last_ts = float(res[0]["value"][1])
            r2 = requests.get(f"{prom_url}/api/v1/query", params={"query": "max(predicted_http_work_rps)"}, timeout=2.0)
            if r2.status_code == 200:
                res2 = r2.json().get("data", {}).get("result", [])
                if res2 and "value" in res2[0]:
                    current_load = float(res2[0]["value"][1])
                    current_prov = "live_prometheus"
        except Exception:
            pass

    if last_ts == 0.0 and forecast_cache.timestamp > 0 and forecast_cache.df is not None and not forecast_cache.df.empty:
        last_ts = forecast_cache.timestamp
        current_load = max(0.0, round(float(forecast_cache.df.iloc[-1]["yhat"]), 4))
        current_prov = forecast_cache.provenance

    now = time.time()
    age = max(0.0, round(now - last_ts, 1)) if last_ts > 0 else 9999.0

    # Determine forecast freshness / availability status consistently
    if current_error or is_insufficient:
        err_lower = (current_error or "").lower()
        if "insufficient" in err_lower or "at least 5" in err_lower or last_ts == 0.0:
            fcst_status = "waiting_for_data"
        else:
            fcst_status = "error"
        is_fresh = False
        current_load = 0.0
    elif last_ts == 0.0:
        fcst_status = "waiting_for_data"
        is_fresh = False
        current_load = 0.0
    elif age >= 45.0:
        fcst_status = "stale"
        is_fresh = False
    else:
        fcst_status = "fresh"
        is_fresh = True

    ctrl_key, ctrl_name, keda_hpa, cpu_hpa = get_active_autoscaler_controller()
    scaledobject_present = (live_keda is not None or keda_hpa is not None)

    # Determine KEDA status conditions
    if live_keda:
        ready_status = live_keda["ready"]
        active_status = live_keda["active"]
        fallback_active = live_keda["fallback"]
        hpa_name = live_keda["hpa_name"]
        if fallback_active:
            state = "Fallback"
        elif active_status and is_fresh:
            state = "Active"
        elif not ready_status:
            state = "Not Ready"
        else:
            state = "Inactive"
    elif keda_hpa is not None:
        ready_status = True
        active_status = is_fresh
        fallback_active = False
        state = "Active" if is_fresh else "Inactive"
        hpa_name = manifest_cfg.get("hpa_name", "keda-hpa-target-app-predictive-scaledobject")
    else:
        # No KEDA ScaledObject or KEDA HPA exists in Kubernetes
        ready_status = False
        active_status = False
        fallback_active = False
        state = "Standby" if ctrl_key == "cpu-hpa" else "Inactive"
        hpa_name = manifest_cfg.get("hpa_name", "keda-hpa-target-app-predictive-scaledobject")

    threshold = manifest_cfg.get("threshold", 10.0)
    calculated_desired = max(1, min(manifest_cfg.get("max_replicas", 10), math.ceil(current_load / threshold)))

    keda_conditions = []
    if keda_hpa:
        for c in keda_hpa.get("status", {}).get("conditions", []):
            keda_conditions.append(
                HpaCondition(
                    type=c.get("type", ""),
                    status=c.get("status", "Unknown"),
                    reason=c.get("reason"),
                    message=c.get("message"),
                    last_transition_time=c.get("lastTransitionTime"),
                )
            )

    keda_events = get_kubernetes_scaling_events(object_filter="scaledobject")
    if not keda_events:
        keda_events = get_kubernetes_scaling_events(object_filter="keda")

    last_fit_ts = get_last_fitting_timestamp()
    obs_cnt = get_last_observation_count()
    model_stat = get_model_status()

    target_dep = os.getenv("TARGET_DEPLOYMENT_NAME", "target-app")
    prom_url = get_prometheus_url()
    cpu_util_pct = None
    cpu_millis = None

    curr_dep_reps = 1
    if live_keda and "current_replicas" in live_keda:
        curr_dep_reps = max(1, live_keda["current_replicas"])
    elif keda_hpa and "status" in keda_hpa:
        curr_dep_reps = max(1, keda_hpa.get("status", {}).get("currentReplicas", 1))

    if prom_url:
        try:
            r_rep = requests.get(
                f"{prom_url}/api/v1/query",
                params={"query": f'max(kube_deployment_status_replicas{{deployment="{target_dep}"}})'},
                timeout=2.0
            )
            if r_rep.status_code == 200:
                d_rep = r_rep.json().get("data", {}).get("result", [])
                if d_rep and "value" in d_rep[0]:
                    curr_dep_reps = max(1, int(float(d_rep[0]["value"][1])))

            r_cpu = requests.get(
                f"{prom_url}/api/v1/query",
                params={"query": f'sum(rate(container_cpu_usage_seconds_total{{pod=~"{target_dep}.*"}}[1m]))'},
                timeout=2.0
            )
            if r_cpu.status_code == 200:
                d_cpu = r_cpu.json().get("data", {}).get("result", [])
                if d_cpu and "value" in d_cpu[0]:
                    live_cores = float(d_cpu[0]["value"][1])
                    cpu_millis = round(live_cores * 1000.0, 1)
                    total_req_cores = curr_dep_reps * 0.1
                    if total_req_cores > 0:
                        cpu_util_pct = round((live_cores / total_req_cores) * 100.0, 1)
        except Exception as e:
            logger.warning(f"Error querying Prometheus for KEDA CPU monitoring: {e}")

    cpu_req_millis = round(curr_dep_reps * 100.0, 1)

    actual_rps = 0.0
    ready_reps = curr_dep_reps
    desired_hpa_reps = calculated_desired
    if prom_url:
        try:
            r_act = requests.get(
                f"{prom_url}/api/v1/query",
                params={"query": 'sum(rate(http_requests_total{job="target-app-service", handler="/api/work"}[1m]))'},
                timeout=2.0
            )
            if r_act.status_code == 200:
                d_act = r_act.json().get("data", {}).get("result", [])
                if d_act and "value" in d_act[0]:
                    actual_rps = round(max(0.0, float(d_act[0]["value"][1])), 2)

            r_ready = requests.get(
                f"{prom_url}/api/v1/query",
                params={"query": f'max(kube_deployment_status_replicas_ready{{deployment="{target_dep}"}})'},
                timeout=2.0
            )
            if r_ready.status_code == 200:
                d_ready = r_ready.json().get("data", {}).get("result", [])
                if d_ready and "value" in d_ready[0]:
                    ready_reps = int(float(d_ready[0]["value"][1]))

            r_des = requests.get(
                f"{prom_url}/api/v1/query",
                params={"query": f'max(kube_horizontalpodautoscaler_status_desired_replicas{{horizontalpodautoscaler=~".*keda.*"}})'},
                timeout=2.0
            )
            if r_des.status_code == 200:
                d_des = r_des.json().get("data", {}).get("result", [])
                if d_des and "value" in d_des[0]:
                    desired_hpa_reps = int(float(d_des[0]["value"][1]))
        except Exception as e:
            logger.warning(f"Error querying Prometheus for sequence metrics: {e}")

    return AutoscalingStatusResponse(
        scaledobject_name=manifest_cfg.get("name", "target-app-predictive-scaledobject"),
        hpa_name=hpa_name,
        target_deployment=os.getenv("TARGET_DEPLOYMENT_NAME", "target-app"),
        min_replicas=manifest_cfg.get("min_replicas", 1),
        max_replicas=manifest_cfg.get("max_replicas", 10),
        polling_interval_seconds=manifest_cfg.get("polling_interval", 5),
        cooldown_period_seconds=manifest_cfg.get("cooldown_period", 30),
        metric_name="predicted_http_work_rps",
        metric_threshold=threshold,
        query=manifest_cfg.get("query", "max(predicted_http_work_rps) and (max(prediction_timestamp_seconds) > 0) and ((time() - max(prediction_timestamp_seconds)) < 45)"),
        current_predicted_load=round(current_load, 2),
        current_provenance=current_prov,
        last_prediction_timestamp=round(last_ts, 2),
        prediction_age_seconds=age,
        is_fresh=is_fresh,
        freshness_threshold_seconds=45.0,
        fallback_configured=True,
        fallback_threshold=manifest_cfg.get("fallback_threshold", 3),
        fallback_replicas=manifest_cfg.get("fallback_replicas", 2),
        fallback_active=fallback_active,
        scaledobject_state=state,
        ready_status=ready_status,
        active_status=active_status,
        forecast_status=fcst_status,
        forecast_error=current_error,
        last_scale_event=f"Evaluated {current_load:.1f} RPS -> desired: {calculated_desired} replica(s)",
        active_controller=ctrl_key,
        active_controller_name=ctrl_name,
        scaledobject_present=scaledobject_present,
        conditions=keda_conditions,
        scaling_events=keda_events,
        last_fitting_timestamp=round(last_fit_ts, 2) if last_fit_ts else None,
        valid_historical_observations=obs_cnt,
        model_status=model_stat,
        prediction_source="Live Prophet only",
        cpu_utilization_percent=cpu_util_pct,
        cpu_usage_millicores=cpu_millis,
        cpu_request_millicores=cpu_req_millis,
        actual_rps=actual_rps,
        forecasted_future_rps=round(current_load, 2),
        forecast_timestamp=round(last_ts, 2) if last_ts > 0 else None,
        hpa_desired_replicas=desired_hpa_reps,
        ready_replicas=ready_reps,
        current_replicas=curr_dep_reps,
    )


@app.get("/api/autoscaling/sequence")
def get_autoscaling_sequence():
    """
    Exposes actual RPS, forecasted future RPS, forecast timestamp,
    HPA desired replicas, and ready replicas to verify proactive scaling sequences.
    """
    status = get_autoscaling_status()
    return {
        "actual_rps": status.actual_rps,
        "forecasted_future_rps": status.forecasted_future_rps,
        "forecast_timestamp": status.forecast_timestamp,
        "hpa_desired_replicas": status.hpa_desired_replicas,
        "ready_replicas": status.ready_replicas,
        "current_replicas": status.current_replicas,
        "scaling_threshold_per_pod": status.metric_threshold,
        "is_proactive": (status.forecasted_future_rps > status.actual_rps),
        "is_scaling_requested": (status.hpa_desired_replicas > 1),
    }


@app.get("/api/hpa/status", response_model=CpuHpaStatusResponse)
def get_cpu_hpa_status():
    """
    Returns real-time status of the traditional Kubernetes CPU-Based HPA.
    Distinguishes whether it is currently active or in standby relative to KEDA.
    Reads actual HPA currentMetrics resource CPU averageUtilization, desired replicas,
    current replicas, and HPA conditions directly from the Kubernetes HPA.
    Does not independently calculate a supposedly equivalent value from summed container CPU usage.
    """
    config = get_cpu_hpa_manifest_config()
    ctrl_key, ctrl_name, keda_hpa, cpu_hpa = get_active_autoscaler_controller()

    is_applied = cpu_hpa is not None
    is_active_ctrl = (ctrl_key == "cpu-hpa")

    curr_reps = 1
    desired_reps = 1
    cpu_util_pct: Optional[float] = None
    raw_cpu_cores: Optional[float] = None
    conditions: List[HpaCondition] = []

    has_kubectl_status = False
    # 1. Parse live status from kubectl output if available
    if cpu_hpa and "status" in cpu_hpa and isinstance(cpu_hpa.get("status"), dict) and cpu_hpa["status"]:
        status = cpu_hpa.get("status", {})
        curr_reps = status.get("currentReplicas", 1)
        desired_reps = status.get("desiredReplicas", curr_reps)
        has_kubectl_status = True
        raw_conds = status.get("conditions", [])
        for c in raw_conds:
            conditions.append(
                HpaCondition(
                    type=c.get("type", ""),
                    status=c.get("status", "Unknown"),
                    reason=c.get("reason"),
                    message=c.get("message"),
                    last_transition_time=c.get("lastTransitionTime"),
                )
            )
        for m in status.get("currentMetrics", []):
            if m.get("type") == "Resource" and m.get("resource", {}).get("name") == "cpu":
                cur_res = m.get("resource", {}).get("current", {})
                if "averageUtilization" in cur_res and cur_res["averageUtilization"] is not None:
                    cpu_util_pct = float(cur_res["averageUtilization"])

    # 2. Query in-cluster Prometheus telemetry for HPA currentMetrics, replicas, and conditions
    prom_url = get_prometheus_url()
    if prom_url:
        try:
            if is_applied:
                # Obtain the actual HPA currentMetrics resource CPU averageUtilization from Prometheus telemetry
                if cpu_util_pct is None:
                    r_hpa_util = requests.get(
                        f"{prom_url}/api/v1/query",
                        params={"query": 'kube_horizontalpodautoscaler_status_target_metric{namespace="default", horizontalpodautoscaler="target-app-hpa", metric_name="cpu", metric_target_type="utilization"}'},
                        timeout=2.0
                    )
                    if r_hpa_util.status_code == 200:
                        res_util = r_hpa_util.json().get("data", {}).get("result", [])
                        if res_util and "value" in res_util[0]:
                            cpu_util_pct = float(res_util[0]["value"][1])

                # Query Prometheus for live HPA max & min replica bounds
                try:
                    r_max = requests.get(
                        f"{prom_url}/api/v1/query",
                        params={"query": 'max(kube_horizontalpodautoscaler_spec_max_replicas{namespace="default", horizontalpodautoscaler="target-app-hpa"})'},
                        timeout=2.0
                    )
                    if r_max.status_code == 200:
                        res_max = r_max.json().get("data", {}).get("result", [])
                        if res_max and "value" in res_max[0]:
                            config.max_replicas = int(float(res_max[0]["value"][1]))

                    r_min = requests.get(
                        f"{prom_url}/api/v1/query",
                        params={"query": 'max(kube_horizontalpodautoscaler_spec_min_replicas{namespace="default", horizontalpodautoscaler="target-app-hpa"})'},
                        timeout=2.0
                    )
                    if r_min.status_code == 200:
                        res_min = r_min.json().get("data", {}).get("result", [])
                        if res_min and "value" in res_min[0]:
                            config.min_replicas = int(float(res_min[0]["value"][1]))
                except Exception:
                    pass

                if not has_kubectl_status:
                    # Query Prometheus for live HPA current replicas from the same HPA and namespace
                    r_cr = requests.get(
                        f"{prom_url}/api/v1/query",
                        params={"query": 'max(kube_horizontalpodautoscaler_status_current_replicas{namespace="default", horizontalpodautoscaler="target-app-hpa"})'},
                        timeout=2.0
                    )
                    if r_cr.status_code == 200:
                        res_cr = r_cr.json().get("data", {}).get("result", [])
                        if res_cr and "value" in res_cr[0]:
                            curr_reps = max(1, int(float(res_cr[0]["value"][1])))

                    # Query Prometheus for live HPA desired replicas from the same HPA and namespace
                    r_dr = requests.get(
                        f"{prom_url}/api/v1/query",
                        params={"query": 'max(kube_horizontalpodautoscaler_status_desired_replicas{namespace="default", horizontalpodautoscaler="target-app-hpa"})'},
                        timeout=2.0
                    )
                    if r_dr.status_code == 200:
                        res_dr = r_dr.json().get("data", {}).get("result", [])
                        if res_dr and "value" in res_dr[0]:
                            desired_reps = max(1, int(float(res_dr[0]["value"][1])))

                    # Query live HPA conditions from Prometheus if not populated
                    if not conditions:
                        r_cond = requests.get(
                            f"{prom_url}/api/v1/query",
                            params={"query": 'kube_horizontalpodautoscaler_status_condition{namespace="default", horizontalpodautoscaler="target-app-hpa", status="true"}'},
                            timeout=2.0
                        )
                        if r_cond.status_code == 200:
                            active_conds = {
                                item.get("metric", {}).get("condition"): (float(item.get("value", [0, 0])[1]) == 1.0)
                                for item in r_cond.json().get("data", {}).get("result", [])
                            }
                            is_able = active_conds.get("AbleToScale", True)
                            is_scaling = active_conds.get("ScalingActive", True)
                            is_limited = active_conds.get("ScalingLimited", False)
                            conditions = [
                                HpaCondition(
                                    type="AbleToScale",
                                    status="True" if is_able else "False",
                                    reason="ReadyForNewScale" if is_able else "ScalingDisabled",
                                    message="recommended size matches current size" if is_able else "the HPA controller was unable to scale",
                                ),
                                HpaCondition(
                                    type="ScalingActive",
                                    status="True" if is_scaling else "False",
                                    reason="ValidMetricFound" if is_scaling else "FailedGetResourceMetric",
                                    message="the HPA was able to successfully calculate a replica count from cpu resource" if is_scaling else "the HPA was unable to compute the replica count",
                                ),
                                HpaCondition(
                                    type="ScalingLimited",
                                    status="True" if is_limited else "False",
                                    reason="TooManyReplicas" if is_limited else "DesiredWithinRange",
                                    message="the desired count is within the acceptable range" if not is_limited else "the desired replica count is capped",
                                ),
                            ]

            # Keep raw Prometheus container CPU usage available separately for diagnostics
            r_raw = requests.get(
                f"{prom_url}/api/v1/query",
                params={"query": 'sum(rate(container_cpu_usage_seconds_total{namespace="default", pod=~"target-app.*"}[1m]))'},
                timeout=2.0
            )
            if r_raw.status_code == 200:
                res_raw = r_raw.json().get("data", {}).get("result", [])
                if res_raw and "value" in res_raw[0]:
                    raw_cpu_cores = round(float(res_raw[0]["value"][1]), 4)

        except Exception as e:
            logger.warning(f"Error querying Prometheus for CPU HPA metrics: {e}")

    # Fallback conditions if not already constructed
    if not conditions:
        conditions = [
            HpaCondition(
                type="AbleToScale",
                status="True" if is_applied else "False",
                reason="ReadyForNewScale" if is_applied else "ControllerStandby",
                message="HPA is active and ready to scale" if is_applied else "target-app-hpa is not applied in cluster.",
            ),
            HpaCondition(
                type="ScalingActive",
                status="True" if is_applied else "False",
                reason="ValidMetricFound" if is_applied else "ControllerStandby",
                message="CPU utilization metric monitoring active" if is_applied else "Standby: target-app-hpa not active in cluster",
            ),
            HpaCondition(
                type="ScalingLimited",
                status="False",
                reason="DesiredWithinRange",
                message="The desired replica count is within configured min/max boundaries",
            ),
        ]

    scaling_events = get_kubernetes_scaling_events(object_filter="target-app")

    cpu_usage_millis = round(raw_cpu_cores * 1000.0, 1) if raw_cpu_cores is not None else None
    cpu_req_millis = round(curr_reps * 100.0, 1)

    return CpuHpaStatusResponse(
        is_applied=is_applied,
        is_active_controller=is_active_ctrl,
        active_controller=ctrl_key,
        active_controller_name=ctrl_name,
        hpa_name=config.name,
        target_deployment=config.target_deployment,
        current_cpu_utilization_percent=cpu_util_pct,
        target_cpu_utilization_percent=config.target_cpu_utilization_percent,
        current_replicas=curr_reps,
        desired_replicas=desired_reps,
        min_replicas=config.min_replicas,
        max_replicas=config.max_replicas,
        raw_cpu_cores=raw_cpu_cores,
        cpu_usage_millicores=cpu_usage_millis,
        cpu_request_millicores=cpu_req_millis,
        conditions=conditions,
        scaling_events=scaling_events,
        config=config,
    )


PROFILES_METADATA = {
    "stable": "Steady user concurrency throughout the run (baseline capacity test)",
    "periodic": "Alternates cyclically between low-load and high-load phases (diurnal cycle simulation)",
    "gradual": "Steps up concurrency linearly in discrete temporal stages (multi-stage scale-up test)",
    "bursty": "Short, high-intensity traffic surges separated by low-load valleys (reaction speed test)",
    "noisy": "Pseudo-random bounded user count variations (realistic chaotic production traffic)",
}


def _analyze_csv_dataset(csv_path: Path, profile_name: str) -> Optional[ProfileMetrics]:
    if not csv_path.is_file():
        return None
    try:
        import sys
        exp_dir = BASE_DIR / "experiments"
        if str(exp_dir) not in sys.path:
            sys.path.insert(0, str(exp_dir))
        from analyze_scaling import analyze_scaling_delay
        from evaluate_slo import evaluate_slo

        df = pd.read_csv(csv_path)
        if df.empty or len(df) < 2:
            return None

        epochs = pd.to_numeric(df["epoch_timestamp"], errors="coerce").dropna()
        duration = float(epochs.max() - epochs.min()) if len(epochs) > 1 else 0.0

        p50 = float(pd.to_numeric(df.get("latency_p50_seconds", 0), errors="coerce").fillna(0).mean() * 1000)
        p95 = float(pd.to_numeric(df.get("latency_p95_seconds", 0), errors="coerce").fillna(0).max() * 1000)
        p99 = float(pd.to_numeric(df.get("latency_p99_seconds", 0), errors="coerce").fillna(0).max() * 1000)

        cpus = pd.to_numeric(df.get("cpu_usage_cores", 0), errors="coerce").fillna(0)
        mems = pd.to_numeric(df.get("memory_working_set_mb", 0), errors="coerce").fillna(0)
        pods = pd.to_numeric(df.get("pod_count", 1), errors="coerce").fillna(1)

        avg_cpu = float(cpus.mean())
        max_cpu = float(cpus.max())
        avg_mem = float(mems.mean())
        avg_pods = float(pods.mean())
        max_pods = float(pods.max())
        min_pods = float(pods.min())

        core_seconds = float(cpus.sum() * (duration / max(1, len(df))))

        delay_info = analyze_scaling_delay(str(csv_path))
        scaling_delay = delay_info.get("pod_scaleup_delay_seconds")

        slo_info = evaluate_slo(str(csv_path))
        slo_count = int(slo_info.get("latency_violations_count", 0))
        slo_dur = float(slo_info.get("latency_violation_duration_seconds", 0.0))

        # Error count and rate
        err_rps = pd.to_numeric(df.get("http_error_rps", 0), errors="coerce").fillna(0)
        work_rps = pd.to_numeric(df.get("http_work_rps", 0), errors="coerce").fillna(0)
        total_errs = int(err_rps.sum())
        err_rate = float((err_rps.sum() / max(1e-3, err_rps.sum() + work_rps.sum())) * 100.0)

        # Average CPU utilization percentage based on 100m (0.1 core) request per pod
        avg_cpu_percent = round((avg_cpu / max(0.01, avg_pods * 0.1)) * 100.0, 1)

        # Calculate authentic MAE and RMSE from held-out test evaluation if forecast file exists
        mae_val = None
        rmse_val = None
        fcst_path = BASE_DIR / "backend" / "data" / f"forecast_{profile_name}.csv"
        if not fcst_path.is_file():
            fcst_path = BASE_DIR / "forecasting" / f"forecast_{profile_name}.csv"
        if fcst_path.is_file() and "http_work_rps" in df.columns:
            try:
                from forecasting.evaluate_forecast import evaluate_forecast_performance, align_actual_and_predicted
                test_df = df.copy()
                test_df["ds"] = pd.to_datetime(test_df["timestamp_utc"]).dt.tz_localize(None)
                test_df["y"] = test_df["http_work_rps"].fillna(0)
                fcst_df = pd.read_csv(fcst_path)
                fcst_df["ds"] = pd.to_datetime(fcst_df["ds"]).dt.tz_localize(None)
                aligned = align_actual_and_predicted(test_df, fcst_df)
                clean = aligned.dropna(subset=["y", "yhat"])
                if len(clean) > 0:
                    eval_res = evaluate_forecast_performance(clean["y"].values, clean["yhat"].values)
                    mae_val = round(eval_res["mae"], 2)
                    rmse_val = round(eval_res["rmse"], 2)
            except Exception as e:
                logger.warning(f"Error computing MAE/RMSE for {profile_name}: {e}")

        return ProfileMetrics(
            profile=profile_name,
            total_samples=len(df),
            duration_seconds=round(duration, 1),
            p50_latency_ms=round(p50, 1),
            p95_latency_ms=round(p95, 1),
            p99_latency_ms=round(p99, 1),
            avg_cpu_cores=round(avg_cpu, 4),
            max_cpu_cores=round(max_cpu, 4),
            avg_cpu_percent=avg_cpu_percent,
            avg_memory_mb=round(avg_mem, 1),
            avg_replicas=round(avg_pods, 2),
            max_replicas=round(max_pods, 1),
            min_replicas=round(min_pods, 1),
            scaling_delay_seconds=round(scaling_delay, 1) if scaling_delay is not None else None,
            slo_violations_count=slo_count,
            slo_violation_duration_seconds=round(slo_dur, 1),
            total_core_seconds=round(core_seconds, 1),
            error_count=total_errs,
            error_rate_pct=round(err_rate, 2),
            mae=mae_val,
            rmse=rmse_val,
            has_data=True,
        )
    except Exception as e:
        logger.warning(f"Could not analyze CSV dataset {csv_path}: {e}")
        return None


@app.get("/api/experiments/comparison", response_model=ExperimentComparisonResponse)
def get_experiment_comparison(
    source: str = Query("results", description="Dataset source directory: 'results' (default: experiments/results) or 'historical' (experiments/)")
):
    """
    Returns authentic side-by-side performance metrics for HPA vs Predictive KEDA
    across all five experimental workload profiles.
    By default queries clean experiments/results/ directory to start with a clean research comparison.
    """
    exp_dir = get_experiments_dir(source)

    comparisons = {}

    for profile, desc in PROFILES_METADATA.items():
        hpa_csv = exp_dir / f"hpa_{profile}.csv"
        pred_csv = exp_dir / f"predictive_{profile}.csv"
        if not pred_csv.exists():
            pred_csv = exp_dir / f"keda_{profile}.csv"

        hpa_metrics = _analyze_csv_dataset(hpa_csv, profile)
        pred_metrics = _analyze_csv_dataset(pred_csv, profile)

        summary = None
        if hpa_metrics and pred_metrics:
            latency_improv = ((hpa_metrics.p95_latency_ms - pred_metrics.p95_latency_ms) / max(1e-3, hpa_metrics.p95_latency_ms)) * 100.0
            summary = {
                "p95_latency_improvement_pct": round(latency_improv, 1),
                "slo_violations_reduced": hpa_metrics.slo_violations_count - pred_metrics.slo_violations_count,
            }

        comparisons[profile] = ProfileComparison(
            profile=profile,
            description=desc,
            hpa=hpa_metrics,
            predictive=pred_metrics,
            comparison_summary=summary,
        )

    return ExperimentComparisonResponse(
        available_profiles=list(PROFILES_METADATA.keys()),
        comparisons=comparisons,
    )


@app.get("/api/experiments/download/{autoscaler}/{profile}")
def download_experiment_csv(
    autoscaler: str,
    profile: str,
    source: str = Query("results", description="Dataset source directory: 'results' (default: experiments/results) or 'historical' (experiments/)"),
):
    """
    Downloads an individual genuine experiment dataset as CSV.
    Preserves all original measurement headers, timestamps, and metric values without modification.
    Rejects requests when no genuine experiment data has been collected.
    """
    allowed_autoscalers = {"hpa", "predictive", "keda"}
    allowed_profiles = set(PROFILES_METADATA.keys())

    auto_lower = autoscaler.lower()
    prof_lower = profile.lower()

    if auto_lower not in allowed_autoscalers:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid autoscaler '{autoscaler}'. Must be 'hpa' or 'predictive'.",
        )
    if prof_lower not in allowed_profiles:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid workload profile '{profile}'. Allowed profiles: {', '.join(sorted(allowed_profiles))}.",
        )

    exp_dir = get_experiments_dir(source)

    candidates = []
    if auto_lower == "hpa":
        candidates.append(exp_dir / f"hpa_{prof_lower}.csv")
    else:
        candidates.append(exp_dir / f"predictive_{prof_lower}.csv")
        candidates.append(exp_dir / f"keda_{prof_lower}.csv")

    target_file = None
    for c in candidates:
        if c.is_file() and c.stat().st_size > 0:
            target_file = c
            break

    if target_file is None:
        autoscaler_label = "CPU HPA" if auto_lower == "hpa" else "Predictive KEDA"
        raise HTTPException(
            status_code=404,
            detail=f"No completed experiment results available for {autoscaler_label} on '{prof_lower}' workload profile. Run an experiment to collect genuine results.",
        )

    download_filename = target_file.name
    return FileResponse(
        path=str(target_file),
        filename=download_filename,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{download_filename}"'},
    )


@app.get("/api/experiments/download-all")
def download_all_experiments_zip(
    source: str = Query("results", description="Dataset source directory: 'results' (default: experiments/results) or 'historical' (experiments/)"),
):
    """
    Downloads all completed genuine experiment CSV files as a zip archive.
    Preserves original timestamps and measurements. Does not generate mock or empty data.
    """
    exp_dir = get_experiments_dir(source)

    if not exp_dir.is_dir():
        raise HTTPException(
            status_code=404,
            detail="Experiments directory does not exist or has no results.",
        )

    csv_files = []
    for p in exp_dir.glob("*.csv"):
        if (p.name.startswith("hpa_") or p.name.startswith("predictive_") or p.name.startswith("keda_")) and p.stat().st_size > 0:
            csv_files.append(p)

    if not csv_files:
        raise HTTPException(
            status_code=404,
            detail="No completed experiment results available to download. Run an experiment first to collect genuine research data.",
        )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(csv_files):
            zf.write(f, arcname=f.name)
    buf.seek(0)

    zip_filename = f"all_completed_experiments_{source}_{int(time.time())}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{zip_filename}"'},
    )


@app.get("/api/experiments/files")
def list_experiment_files(
    source: str = Query("results", description="Dataset source directory: 'results' (default: experiments/results) or 'historical' (experiments/)"),
):
    """
    Returns the collection status of genuine experiment CSV files across all workload profiles.
    Used by the dashboard to show downloadable datasets and indicate awaiting states.
    """
    exp_dir = get_experiments_dir(source)

    profiles_status = {}
    total_completed = 0

    for profile in PROFILES_METADATA.keys():
        hpa_file = exp_dir / f"hpa_{profile}.csv"
        pred_file = exp_dir / f"predictive_{profile}.csv"
        if not (pred_file.is_file() and pred_file.stat().st_size > 0):
            pred_file = exp_dir / f"keda_{profile}.csv"

        has_hpa = hpa_file.is_file() and hpa_file.stat().st_size > 0
        has_pred = pred_file.is_file() and pred_file.stat().st_size > 0

        hpa_bytes = hpa_file.stat().st_size if has_hpa else 0
        pred_bytes = pred_file.stat().st_size if has_pred else 0

        if has_hpa:
            total_completed += 1
        if has_pred:
            total_completed += 1

        profiles_status[profile] = {
            "hpa": has_hpa,
            "hpa_filename": hpa_file.name if has_hpa else None,
            "hpa_size_bytes": hpa_bytes,
            "predictive": has_pred,
            "predictive_filename": pred_file.name if has_pred else None,
            "predictive_size_bytes": pred_bytes,
        }

    return {
        "source": source,
        "directory": str(exp_dir.name),
        "total_completed": total_completed,
        "profiles": profiles_status,
    }


def _terminate_process_tree(proc: Optional[subprocess.Popen], name: str, timeout: float = 3.0):
    """Gracefully terminates a subprocess with SIGTERM, falling back to SIGKILL on timeout."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            logger.info(f"Terminating {name} (PID {proc.pid}) gracefully...")
            proc.terminate()
            if hasattr(proc, "wait"):
                try:
                    proc.wait(timeout=timeout)
                except Exception:
                    logger.warning(f"Process {name} did not exit within {timeout}s; force-killing...")
                    if hasattr(proc, "kill"):
                        proc.kill()
                        try:
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
        exit_code = proc.poll()
        logger.info(f"{name} exited with code {exit_code}")
    except Exception as e:
        logger.warning(f"Error terminating {name}: {e}")


def _cleanup_workload_internal(reason: str = "finished"):
    """
    Centralized, thread-safe workload cleanup helper.
    Ensures both Locust and collector processes are joined, log files closed,
    and state transitions to idle.
    """
    global _workload_process, _collector_process, _workload_meta, _workload_log_files
    with _workload_lock:
        loc_proc = _workload_process
        col_proc = _collector_process
        _workload_process = None
        _collector_process = None
        log_files = list(_workload_log_files)
        _workload_log_files = []

    if loc_proc is not None:
        _terminate_process_tree(loc_proc, "Locust workload", timeout=3.0)

    if col_proc is not None:
        _terminate_process_tree(col_proc, "Companion metrics collector", timeout=5.0)

    for f in log_files:
        try:
            f.close()
        except Exception:
            pass

    with _workload_lock:
        _workload_meta["is_running"] = False
    logger.info(f"Workload cleanup completed (reason: {reason}). Workload state is now idle.")


def _workload_watchdog(duration: float, grace_period: float = 5.0):
    """
    Independent background watchdog thread.
    Monitors process exit and enforces configured duration as a hard upper bound
    without requiring frontend HTTP polling.
    """
    start_time = time.time()
    hard_timeout = start_time + duration + grace_period

    while True:
        with _workload_lock:
            loc_proc = _workload_process
            col_proc = _collector_process

        if loc_proc is None and col_proc is None:
            break

        now = time.time()
        loc_done = (loc_proc is not None and loc_proc.poll() is not None)
        timeout_reached = (now >= hard_timeout)

        if loc_done:
            logger.info(f"Workload watchdog: Locust completed naturally after {now - start_time:.1f}s.")
            _cleanup_workload_internal(reason="natural_completion")
            break
        elif timeout_reached:
            logger.warning(
                f"Workload watchdog: Hard upper bound reached ({now - start_time:.1f}s >= {duration}s + {grace_period}s). "
                "Enforcing automatic termination and collector CSV flush..."
            )
            _cleanup_workload_internal(reason="hard_timeout")
            break

        time.sleep(0.5)


@app.get("/api/workload/status", response_model=WorkloadStatusResponse)
def get_workload_status():
    """Returns live execution state of the background Locust workload runner."""
    global _workload_process, _collector_process, _workload_meta
    with _workload_lock:
        loc_proc = _workload_process
        col_proc = _collector_process
        meta = dict(_workload_meta)

    is_running = False
    pid = None
    elapsed = 0.0

    if loc_proc is not None:
        poll_res = loc_proc.poll()
        now = time.time()
        started_at = meta.get("started_at", now)
        duration = float(meta.get("duration", 120))
        elapsed = round(max(0.0, now - started_at), 1)

        if poll_res is not None:
            _cleanup_workload_internal(reason="natural_completion_poll")
            elapsed = 0.0
            is_running = False
            pid = None
        elif elapsed >= duration + 5.0:
            logger.warning(f"Workload exceeded hard upper bound on status check ({elapsed}s >= {duration}s + 5.0s). Cleaning up.")
            _cleanup_workload_internal(reason="hard_timeout_poll")
            elapsed = 0.0
            is_running = False
            pid = None
        else:
            is_running = True
            pid = loc_proc.pid
    elif col_proc is not None:
        _cleanup_workload_internal(reason="orphaned_collector")
        is_running = False
        pid = None

    target_url = os.getenv("TARGET_APP_URL")
    if not target_url:
        if os.getenv("KUBERNETES_SERVICE_HOST"):
            target_url = "http://target-app-service.default.svc.cluster.local:8000"
        else:
            target_url = "http://127.0.0.1:8000"

    return WorkloadStatusResponse(
        is_running=is_running,
        active_profile=meta.get("profile") if is_running else None,
        pid=pid,
        started_at_epoch=meta.get("started_at") if is_running else None,
        elapsed_seconds=elapsed,
        duration_seconds=int(round(float(meta["duration"]))) if meta.get("duration") is not None else None,
        user_count=meta.get("user_count"),
        target_url=target_url,
        target_host=target_url,
    )


@app.post("/api/workload/start", response_model=WorkloadStatusResponse)
def start_workload(req: WorkloadStartRequest):
    """
    Securely starts a controlled Locust workload test for one of the 5 predefined profiles
    and automatically starts collect_metrics.py to capture synchronized benchmark metrics.
    Does not allow arbitrary command execution.
    """
    global _workload_process, _collector_process, _workload_meta, _workload_log_files

    allowed_profiles = ["stable", "gradual", "bursty", "periodic", "noisy"]
    profile_lower = req.profile.lower()
    if profile_lower not in allowed_profiles:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid profile '{req.profile}'. Allowed: {', '.join(allowed_profiles)}",
        )

    # Check for active running workload under lock
    with _workload_lock:
        if _workload_process is not None and _workload_process.poll() is None:
            raise HTTPException(
                status_code=409,
                detail="A workload test is already running. Stop it before starting a new one.",
            )
        if _collector_process is not None and _collector_process.poll() is None:
            raise HTTPException(
                status_code=409,
                detail="A metrics collection process is already active. Stop it before starting a new one.",
            )

    experiments_dir = BASE_DIR / "experiments"
    locustfile = experiments_dir / "locustfile.py"
    if not locustfile.is_file():
        raise HTTPException(status_code=500, detail="locustfile.py not found in experiments directory.")

    collector_script = experiments_dir / "collect_metrics.py"
    if not collector_script.is_file():
        raise HTTPException(status_code=500, detail="collect_metrics.py not found in experiments directory.")

    target_url = os.getenv("TARGET_APP_URL")
    if not target_url:
        if os.getenv("KUBERNETES_SERVICE_HOST"):
            target_url = "http://target-app-service.default.svc.cluster.local:8000"
        else:
            target_url = "http://127.0.0.1:8000"

    # Determine active autoscaler controlling target-app
    # CPU HPA -> 'hpa', Predictive KEDA -> 'predictive'
    ctrl_key, ctrl_name, keda_hpa, cpu_hpa = get_active_autoscaler_controller()
    if ctrl_key == "cpu-hpa" or (cpu_hpa is not None and keda_hpa is None):
        autoscaler_type = "hpa"
    else:
        # Default or active KEDA
        autoscaler_type = "predictive"

    results_dir = get_experiments_dir("results")
    output_csv = results_dir / f"{autoscaler_type}_{profile_lower}.csv"

    # Backup existing historical CSV if present before new run
    if output_csv.exists() and output_csv.stat().st_size > 0:
        backup_csv = results_dir / f"{autoscaler_type}_{profile_lower}_backup_{int(time.time())}.csv"
        try:
            import shutil
            shutil.copy2(output_csv, backup_csv)
            logger.info(f"Preserved prior experiment dataset at {backup_csv}")
        except Exception as e:
            logger.warning(f"Could not backup prior CSV {output_csv}: {e}")

    prom_url = get_prometheus_url() or "http://127.0.0.1:9090"
    collector_cmd = [
        sys.executable,
        str(collector_script),
        "--autoscaler-type", autoscaler_type,
        "--profile", profile_lower,
        "--output", str(output_csv),
        "--prometheus-url", prom_url,
        "--interval", "2.0",
        "--duration", str(float(req.duration) + 15.0),  # Allow buffer for full rampdown capture
        "--pod-prefix", "target-app",
        "--deployment-name", "target-app",
        "--service-name", os.getenv("TARGET_SERVICE_NAME", "target-app-service"),
        "--namespace", os.getenv("TARGET_NAMESPACE", "default"),
    ]

    env = os.environ.copy()
    env["WORKLOAD_PROFILE"] = profile_lower
    env["EXPERIMENT_DURATION"] = str(req.duration)
    env["USER_COUNT"] = str(req.user_count)
    env["SPAWN_RATE"] = str(req.spawn_rate)
    env["TARGET_APP_URL"] = target_url
    env["TARGET_BASE_URL"] = target_url

    locust_cmd = [
        sys.executable,
        "-m", "locust",
        "-f", str(locustfile),
        "--headless",
        "-u", str(req.user_count),
        "-r", str(req.spawn_rate),
        "--run-time", f"{req.duration}s",
        "--host", target_url,
    ]

    # 1. Start collect_metrics.py first so early baseline/ramp samples are captured
    try:
        col_log_path = results_dir / f"collector_{profile_lower}.log"
        col_log_file = open(col_log_path, "a", encoding="utf-8")
        with _workload_lock:
            _workload_log_files.append(col_log_file)
        col_proc = subprocess.Popen(
            collector_cmd,
            stdout=col_log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
        with _workload_lock:
            _collector_process = col_proc
        logger.info(f"Started metrics collector '{autoscaler_type}_{profile_lower}' (PID {col_proc.pid}) -> {output_csv}")
    except Exception as e:
        logger.error(f"Failed to start collect_metrics process: {e}")
        with _workload_lock:
            _collector_process = None
        raise HTTPException(status_code=500, detail=f"Failed to start metrics collector: {e}") from e

    # 2. Start Locust process
    try:
        loc_log_path = results_dir / f"locust_{profile_lower}.log"
        loc_log_file = open(loc_log_path, "a", encoding="utf-8")
        with _workload_lock:
            _workload_log_files.append(loc_log_file)
        loc_proc = subprocess.Popen(
            locust_cmd,
            stdout=loc_log_file,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
        )
        with _workload_lock:
            _workload_process = loc_proc
            _workload_meta = {
                "profile": profile_lower,
                "started_at": time.time(),
                "duration": req.duration,
                "user_count": req.user_count,
                "autoscaler_type": autoscaler_type,
                "output_file": str(output_csv),
                "is_running": True,
            }
        logger.info(f"Started workload test '{profile_lower}' (PID {loc_proc.pid}) for {req.duration}s")
    except Exception as e:
        logger.error(f"Failed to launch locust workload process: {e}")
        _cleanup_workload_internal(reason="locust_launch_failed")
        raise HTTPException(status_code=500, detail=f"Failed to start workload process: {e}") from e

    # 3. Start background watchdog monitor
    watchdog = threading.Thread(
        target=_workload_watchdog,
        args=(float(req.duration), 5.0),
        daemon=True,
        name=f"workload-watchdog-{profile_lower}",
    )
    watchdog.start()

    return get_workload_status()


@app.post("/api/workload/stop", response_model=WorkloadStatusResponse)
def stop_workload():
    """Cleanly terminates both the active Locust workload runner and metrics collector."""
    _cleanup_workload_internal(reason="manual_stop")
    return get_workload_status()


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run("backend.main:app", host="0.0.0.0", port=port, reload=True)
