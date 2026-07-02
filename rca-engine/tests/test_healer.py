"""
Tests for AutoHealer, including the circuit breaker pattern: 3 failed
rollbacks within 5 minutes must stop auto-remediation and escalate.
Run with: pytest rca-engine/tests/test_healer.py -v
"""

import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.classifier import CrashReport, CrashType  # noqa: E402
from app.healer import (  # noqa: E402
    CIRCUIT_BREAKER_MAX_FAILURES,
    AutoHealer,
)


def make_report(crash_type=CrashType.OOM_KILLED, deployment="demo-app", namespace="default"):
    return CrashReport(
        pod_name="demo-app-abc123",
        namespace=namespace,
        deployment=deployment,
        crash_type=crash_type,
        exit_code=137,
        restart_count=2,
    )


def test_oom_heal_success_path():
    k8s = MagicMock()
    k8s.rollback_deployment.return_value = True
    k8s.get_container_memory_limit_bytes.return_value = 512 * 1024 * 1024
    k8s.patch_memory_limit.return_value = True

    healer = AutoHealer(k8s)
    result = healer.heal(make_report(CrashType.OOM_KILLED))

    assert result.success is True
    assert "rollback" in result.action_taken
    assert "memory_limit_increase" in result.action_taken
    k8s.patch_memory_limit.assert_called_once()


def test_crashloop_heal_calls_rollback_only():
    k8s = MagicMock()
    k8s.rollback_deployment.return_value = True

    healer = AutoHealer(k8s)
    result = healer.heal(make_report(CrashType.CRASH_LOOP_BACKOFF))

    assert result.success is True
    assert result.action_taken == "rollback_to_last_stable"
    k8s.patch_memory_limit.assert_not_called()


def test_liveness_probe_only_restarts_pod_no_rollback():
    k8s = MagicMock()
    k8s.delete_pod.return_value = True

    healer = AutoHealer(k8s)
    result = healer.heal(make_report(CrashType.LIVENESS_PROBE_FAILED))

    assert result.success is True
    assert result.action_taken == "restart_pod_only"
    k8s.rollback_deployment.assert_not_called()


def test_unknown_crash_type_escalates_without_action():
    k8s = MagicMock()
    healer = AutoHealer(k8s)

    result = healer.heal(make_report(CrashType.UNKNOWN))

    assert result.success is False
    assert result.action_taken == "none_unknown_crash_type"
    k8s.rollback_deployment.assert_not_called()
    k8s.delete_pod.assert_not_called()


def test_circuit_breaker_trips_after_three_failures():
    k8s = MagicMock()
    k8s.rollback_deployment.return_value = False  # every rollback fails

    healer = AutoHealer(k8s)
    report = make_report(CrashType.CRASH_LOOP_BACKOFF)

    results = [healer.heal(report) for _ in range(CIRCUIT_BREAKER_MAX_FAILURES)]
    assert all(r.success is False for r in results)
    assert all(r.circuit_breaker_tripped is False for r in results)  # breaker opens AFTER 3rd

    # The 4th attempt should find the circuit open and refuse to act
    fourth = healer.heal(report)
    assert fourth.circuit_breaker_tripped is True
    assert fourth.action_taken == "none_circuit_open"
    # rollback_deployment should NOT have been called a 4th time
    assert k8s.rollback_deployment.call_count == CIRCUIT_BREAKER_MAX_FAILURES


def test_circuit_breaker_resets_on_success():
    k8s = MagicMock()
    k8s.rollback_deployment.side_effect = [False, False, True]

    healer = AutoHealer(k8s)
    report = make_report(CrashType.CRASH_LOOP_BACKOFF)

    healer.heal(report)
    healer.heal(report)
    result = healer.heal(report)

    assert result.success is True
    assert healer.is_circuit_open(report.deployment, report.namespace) is False


def test_circuit_breaker_is_scoped_per_deployment():
    k8s = MagicMock()
    k8s.rollback_deployment.return_value = False

    healer = AutoHealer(k8s)
    report_a = make_report(CrashType.CRASH_LOOP_BACKOFF, deployment="app-a")
    report_b = make_report(CrashType.CRASH_LOOP_BACKOFF, deployment="app-b")

    for _ in range(CIRCUIT_BREAKER_MAX_FAILURES):
        healer.heal(report_a)

    assert healer.is_circuit_open("app-a", "default") is True
    assert healer.is_circuit_open("app-b", "default") is False

    # app-b should still be healable
    result_b = healer.heal(report_b)
    assert result_b.circuit_breaker_tripped is False


def test_circuit_breaker_window_expires_old_failures():
    k8s = MagicMock()
    k8s.rollback_deployment.return_value = False

    healer = AutoHealer(k8s)
    report = make_report(CrashType.CRASH_LOOP_BACKOFF)
    breaker = healer._breaker_for(report.deployment, report.namespace)

    # Simulate 2 failures far in the past (outside the 5-min window)
    old_time = time.time() - 10 * 60
    breaker.record_failure(old_time)
    breaker.record_failure(old_time)

    # A failure_count check now should prune the stale entries
    assert breaker.failure_count(time.time()) == 0
