#!/usr/bin/env python3
"""
Unit and regression tests for automated benchmark CSV collection and
workload generator lifecycle in backend/main.py.

Verifies:
1. Starting a workload launches both Locust and collect_metrics.
2. HPA active controller produces hpa_{profile}.csv path.
3. Predictive KEDA active controller produces predictive_{profile}.csv path.
4. Stopping a workload terminates both processes.
5. Natural Locust completion cleans up the companion collector.
6. Collector startup failure is handled safely without leaving orphaned processes.
7. Overlapping workload start request returns 409 Conflict.
8. Comparison endpoint recognizes the exact filenames generated.
"""

from pathlib import Path
import sys
import time
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient
import pytest

root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

backend_dir = root_dir / "backend"
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

import backend.main as backend_main

client = TestClient(backend_main.app)


@pytest.fixture(autouse=True)
def cleanup_workload_state():
    backend_main._workload_process = None
    backend_main._collector_process = None
    backend_main._workload_meta = {
        "profile": None,
        "started_at": 0.0,
        "duration": 120,
        "user_count": 6,
        "autoscaler_type": "hpa",
        "output_file": None,
    }
    yield
    if backend_main._workload_process is not None:
        try:
            backend_main._workload_process.kill()
        except Exception:
            pass
    if backend_main._collector_process is not None:
        try:
            backend_main._collector_process.kill()
        except Exception:
            pass
    backend_main._workload_process = None
    backend_main._collector_process = None


def test_start_workload_launches_both_processes_keda(tmp_path):
    mock_loc_proc = MagicMock()
    mock_loc_proc.poll.return_value = None
    mock_loc_proc.pid = 1111

    mock_col_proc = MagicMock()
    mock_col_proc.poll.return_value = None
    mock_col_proc.pid = 2222

    with patch("backend.main.get_active_autoscaler_controller", return_value=("keda", "KEDA Predictive", {"name": "keda"}, None)):
        with patch("subprocess.Popen", side_effect=[mock_col_proc, mock_loc_proc]) as mock_popen:
            resp = client.post("/api/workload/start", json={"profile": "stable", "duration": 60, "user_count": 4, "spawn_rate": 1.0})
            assert resp.status_code == 200
            data = resp.json()
            assert data["is_running"] is True
            assert data["pid"] == 1111

            # Both collector and Locust must be called
            assert mock_popen.call_count == 2
            col_args = mock_popen.call_args_list[0][0][0]
            loc_args = mock_popen.call_args_list[1][0][0]

            assert "collect_metrics.py" in str(col_args[1])
            assert "--autoscaler-type" in col_args
            assert col_args[col_args.index("--autoscaler-type") + 1] == "predictive"
            assert "--output" in col_args
            assert "predictive_stable.csv" in col_args[col_args.index("--output") + 1]

            assert "-m" in loc_args
            assert "locust" in loc_args


def test_start_workload_launches_hpa_output_when_cpu_hpa_active():
    mock_loc_proc = MagicMock()
    mock_loc_proc.poll.return_value = None
    mock_loc_proc.pid = 3333

    mock_col_proc = MagicMock()
    mock_col_proc.poll.return_value = None
    mock_col_proc.pid = 4444

    with patch("backend.main.get_active_autoscaler_controller", return_value=("cpu-hpa", "Traditional CPU HPA", None, {"name": "target-app-hpa"})):
        with patch("subprocess.Popen", side_effect=[mock_col_proc, mock_loc_proc]) as mock_popen:
            resp = client.post("/api/workload/start", json={"profile": "bursty", "duration": 45, "user_count": 8, "spawn_rate": 2.0})
            assert resp.status_code == 200

            col_args = mock_popen.call_args_list[0][0][0]
            assert col_args[col_args.index("--autoscaler-type") + 1] == "hpa"
            assert "hpa_bursty.csv" in col_args[col_args.index("--output") + 1]


def test_stop_workload_terminates_both_processes():
    mock_loc_proc = MagicMock()
    mock_loc_proc.poll.return_value = None
    mock_col_proc = MagicMock()
    mock_col_proc.poll.return_value = None

    backend_main._workload_process = mock_loc_proc
    backend_main._collector_process = mock_col_proc
    backend_main._workload_meta["started_at"] = time.time()

    resp = client.post("/api/workload/stop")
    assert resp.status_code == 200
    assert resp.json()["is_running"] is False

    mock_loc_proc.terminate.assert_called_once()
    mock_col_proc.terminate.assert_called_once()
    assert backend_main._workload_process is None
    assert backend_main._collector_process is None


def test_locust_natural_completion_terminates_collector():
    mock_loc_proc = MagicMock()
    # Locust has finished (returncode 0)
    mock_loc_proc.poll.return_value = 0

    mock_col_proc = MagicMock()
    mock_col_proc.poll.return_value = None

    backend_main._workload_process = mock_loc_proc
    backend_main._collector_process = mock_col_proc

    resp = client.get("/api/workload/status")
    assert resp.status_code == 200
    assert resp.json()["is_running"] is False

    mock_col_proc.terminate.assert_called_once()
    assert backend_main._workload_process is None
    assert backend_main._collector_process is None


def test_collector_startup_failure_cleans_up_safely():
    with patch("subprocess.Popen", side_effect=OSError("Cannot launch collector")):
        resp = client.post("/api/workload/start", json={"profile": "gradual", "duration": 30})
        assert resp.status_code == 500
        assert "metrics collector" in resp.json()["detail"].lower()
        assert backend_main._workload_process is None
        assert backend_main._collector_process is None


def test_overlapping_workload_rejected_with_409():
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    backend_main._workload_process = mock_proc

    resp = client.post("/api/workload/start", json={"profile": "stable", "duration": 30})
    assert resp.status_code == 409
    assert "already running" in resp.json()["detail"].lower()


def test_comparison_endpoint_reads_exact_hpa_and_predictive_filenames(tmp_path):
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)

    header = "timestamp_utc,epoch_timestamp,collection_status,cpu_usage_cores,memory_working_set_bytes,memory_working_set_mb,pod_count,deployment_replicas,deployment_available_replicas,hpa_current_replicas,hpa_desired_replicas,http_requests_total,http_requests_work_total,http_rps,http_work_rps,http_error_rps,latency_p50_seconds,latency_p95_seconds,latency_p99_seconds\n"
    r1 = "2026-01-01T00:00:00Z,1700000000,ok,0.5,100000000,95.3,1,1,1,1,1,100,100,10.0,10.0,0.0,0.05,0.12,0.18\n"
    r2 = "2026-01-01T00:00:05Z,1700000005,ok,0.5,100000000,95.3,1,1,1,1,1,150,150,10.0,10.0,0.0,0.05,0.12,0.18\n"

    hpa_csv = results_dir / "hpa_stable.csv"
    hpa_csv.write_text(header + r1 + r2)

    pred_csv = results_dir / "predictive_stable.csv"
    pred_csv.write_text(header + r1 + r2)

    with patch("backend.main.get_experiments_dir", return_value=results_dir):
        resp = client.get("/api/experiments/comparison?source=results")
        assert resp.status_code == 200
        data = resp.json()
        assert "stable" in data["comparisons"]
        stable_comp = data["comparisons"]["stable"]
        assert stable_comp["hpa"] is not None
        assert stable_comp["predictive"] is not None
        assert stable_comp["comparison_summary"] is not None


def test_watchdog_automatic_cleanup_without_status_polling():
    """
    Regression test: Watchdog thread automatically cleans up Locust and collector
    when Locust completes, without requiring ANY client polling of /api/workload/status.
    """
    mock_loc_proc = MagicMock()
    mock_loc_proc.poll.return_value = 0  # Finished naturally

    mock_col_proc = MagicMock()
    mock_col_proc.poll.return_value = None

    backend_main._workload_process = mock_loc_proc
    backend_main._collector_process = mock_col_proc
    backend_main._workload_meta["started_at"] = time.time()
    backend_main._workload_meta["duration"] = 10
    backend_main._workload_meta["is_running"] = True

    # Start the watchdog thread directly with short grace period
    watchdog = backend_main.threading.Thread(
        target=backend_main._workload_watchdog,
        args=(10, 0.2),
        daemon=True,
    )
    watchdog.start()
    watchdog.join(timeout=3.0)

    # Verify both processes were cleaned up without any GET /api/workload/status calls
    assert backend_main._workload_process is None
    assert backend_main._collector_process is None
    mock_col_proc.terminate.assert_called_once()

    # Now verify GET returns idle state
    resp = client.get("/api/workload/status")
    assert resp.status_code == 200
    assert resp.json()["is_running"] is False
    assert resp.json()["active_profile"] is None


def test_watchdog_hard_upper_bound_enforcement_when_locust_hangs():
    """
    Regression test: When Locust hangs or does not exit within configured duration,
    the watchdog enforces the hard upper bound (duration + grace_period), terminates
    Locust and the collector, and transitions the state to idle.
    """
    mock_loc_proc = MagicMock()
    mock_loc_proc.poll.return_value = None  # Stuck/hanging process

    mock_col_proc = MagicMock()
    mock_col_proc.poll.return_value = None

    backend_main._workload_process = mock_loc_proc
    backend_main._collector_process = mock_col_proc
    # Workload configured for 0.1s + 0.1s grace period
    backend_main._workload_meta["started_at"] = time.time()
    backend_main._workload_meta["duration"] = 0.1
    backend_main._workload_meta["is_running"] = True

    watchdog = backend_main.threading.Thread(
        target=backend_main._workload_watchdog,
        args=(0.1, 0.1),
        daemon=True,
    )
    watchdog.start()
    watchdog.join(timeout=3.0)

    # Watchdog must have terminated the stuck Locust and collector
    assert mock_loc_proc.terminate.called
    assert mock_col_proc.terminate.called
    assert backend_main._workload_process is None
    assert backend_main._collector_process is None

    # Status must be idle
    resp = client.get("/api/workload/status")
    assert resp.status_code == 200
    assert resp.json()["is_running"] is False


def test_status_endpoint_enforces_hard_upper_bound_on_overdue_workload():
    """
    Regression test: When /api/workload/status is polled for a workload that has
    exceeded duration + grace_period, it immediately forces cleanup instead of
    displaying '188s / 180s Active Execution'.
    """
    mock_loc_proc = MagicMock()
    mock_loc_proc.poll.return_value = None  # Hanging process
    mock_loc_proc.pid = 9999

    mock_col_proc = MagicMock()
    mock_col_proc.poll.return_value = None

    backend_main._workload_process = mock_loc_proc
    backend_main._collector_process = mock_col_proc
    # Started 190s ago with duration 180s (10s overdue)
    backend_main._workload_meta["started_at"] = time.time() - 190.0
    backend_main._workload_meta["duration"] = 180
    backend_main._workload_meta["is_running"] = True

    resp = client.get("/api/workload/status")
    assert resp.status_code == 200
    data = resp.json()

    # Must transition to idle, not stay active
    assert data["is_running"] is False
    assert data["active_profile"] is None
    assert mock_loc_proc.terminate.called
    assert mock_col_proc.terminate.called
    assert backend_main._workload_process is None
    assert backend_main._collector_process is None

