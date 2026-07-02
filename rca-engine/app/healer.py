"""
CAIRE Auto-Healer
=================
Executes remediation actions based on the classified crash type, and
enforces a circuit breaker: if 3 rollbacks fail for the same deployment
within a 5-minute window, CAIRE stops auto-healing that deployment and
escalates to a human instead of looping forever.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

from .classifier import CrashReport, CrashType
from .k8s_client import KubernetesClient

logger = logging.getLogger("caire.healer")

CIRCUIT_BREAKER_WINDOW_SECONDS = 5 * 60
CIRCUIT_BREAKER_MAX_FAILURES = 3
MEMORY_BUMP_FACTOR = 1.5


@dataclass
class RemediationResult:
    crash_report: CrashReport
    action_taken: str
    success: bool
    duration_seconds: float
    circuit_breaker_tripped: bool = False
    detail: str = ""


@dataclass
class _DeploymentFailureWindow:
    failures: list[float] = field(default_factory=list)

    def record_failure(self, now: float) -> None:
        self.failures.append(now)
        self._prune(now)

    def _prune(self, now: float) -> None:
        cutoff = now - CIRCUIT_BREAKER_WINDOW_SECONDS
        self.failures = [t for t in self.failures if t >= cutoff]

    def failure_count(self, now: float) -> int:
        self._prune(now)
        return len(self.failures)

    def reset(self) -> None:
        self.failures.clear()


class AutoHealer:
    """
    One AutoHealer instance is shared across all webhook invocations in the
    running process, so the circuit breaker state (in-memory) persists
    across crashes for the lifetime of the RCA engine pod.

    For multi-replica RCA-engine deployments this state should be backed
    by Redis instead of memory — see docs/PRODUCTION_NOTES.md.
    """

    def __init__(self, k8s_client: KubernetesClient) -> None:
        self.k8s = k8s_client
        self._breaker_state: dict[str, _DeploymentFailureWindow] = {}

    def _breaker_for(self, deployment: str, namespace: str) -> _DeploymentFailureWindow:
        key = f"{namespace}/{deployment}"
        if key not in self._breaker_state:
            self._breaker_state[key] = _DeploymentFailureWindow()
        return self._breaker_state[key]

    def is_circuit_open(self, deployment: str, namespace: str) -> bool:
        breaker = self._breaker_for(deployment, namespace)
        return breaker.failure_count(time.time()) >= CIRCUIT_BREAKER_MAX_FAILURES

    def reset_circuit(self, deployment: str, namespace: str) -> None:
        self._breaker_for(deployment, namespace).reset()

    def heal(self, report: CrashReport, container_name: str = "app") -> RemediationResult:
        start = time.monotonic()

        if self.is_circuit_open(report.deployment, report.namespace):
            logger.error(
                "Circuit breaker OPEN for deployment=%s namespace=%s — "
                "escalating to human, no further auto-remediation",
                report.deployment, report.namespace,
            )
            return RemediationResult(
                crash_report=report,
                action_taken="none_circuit_open",
                success=False,
                duration_seconds=time.monotonic() - start,
                circuit_breaker_tripped=True,
                detail=(
                    f"3+ rollback failures within "
                    f"{CIRCUIT_BREAKER_WINDOW_SECONDS // 60} minutes. "
                    "Manual intervention required."
                ),
            )

        try:
            if report.crash_type == CrashType.OOM_KILLED:
                return self._heal_oom(report, container_name, start)
            elif report.crash_type == CrashType.CRASH_LOOP_BACKOFF:
                return self._heal_crashloop(report, start)
            elif report.crash_type == CrashType.LIVENESS_PROBE_FAILED:
                return self._heal_liveness(report, start)
            elif report.crash_type == CrashType.EVICTED:
                return self._heal_evicted(report, start)
            elif report.crash_type == CrashType.IMAGE_PULL_BACKOFF:
                return self._heal_image_pull(report, start)
            else:
                logger.warning(
                    "Unknown crash type for pod=%s — escalating to human",
                    report.pod_name,
                )
                return RemediationResult(
                    crash_report=report,
                    action_taken="none_unknown_crash_type",
                    success=False,
                    duration_seconds=time.monotonic() - start,
                    detail="Crash type could not be classified with sufficient confidence.",
                )
        except Exception as exc:  # noqa: BLE001 — we want to always return a result
            logger.exception("Unhandled error during remediation")
            self._breaker_for(report.deployment, report.namespace).record_failure(time.time())
            return RemediationResult(
                crash_report=report,
                action_taken="error",
                success=False,
                duration_seconds=time.monotonic() - start,
                detail=f"Remediation raised an exception: {exc}",
            )

    # ---------- per-crash-type remediation ----------

    def _heal_oom(self, report: CrashReport, container_name: str, start: float) -> RemediationResult:
        rolled_back = self.k8s.rollback_deployment(report.deployment, report.namespace)

        current_limit = self.k8s.get_container_memory_limit_bytes(
            report.deployment, report.namespace, container_name
        )
        new_limit_str = None
        if current_limit:
            new_limit_bytes = int(current_limit * MEMORY_BUMP_FACTOR)
            new_limit_str = f"{new_limit_bytes // (1024 * 1024)}Mi"
            patched = self.k8s.patch_memory_limit(
                report.deployment, report.namespace, container_name, new_limit_str
            )
        else:
            patched = False

        success = rolled_back and patched
        if not success:
            self._breaker_for(report.deployment, report.namespace).record_failure(time.time())
        else:
            self.reset_circuit(report.deployment, report.namespace)

        return RemediationResult(
            crash_report=report,
            action_taken=f"rollback + memory_limit_increase({new_limit_str or 'n/a'})",
            success=success,
            duration_seconds=time.monotonic() - start,
            detail=(
                f"Rolled back deployment and increased memory limit by "
                f"{int((MEMORY_BUMP_FACTOR - 1) * 100)}% to {new_limit_str}."
                if success else "Rollback or memory patch failed."
            ),
        )

    def _heal_crashloop(self, report: CrashReport, start: float) -> RemediationResult:
        success = self.k8s.rollback_deployment(report.deployment, report.namespace)
        if not success:
            self._breaker_for(report.deployment, report.namespace).record_failure(time.time())
        else:
            self.reset_circuit(report.deployment, report.namespace)
        return RemediationResult(
            crash_report=report,
            action_taken="rollback_to_last_stable",
            success=success,
            duration_seconds=time.monotonic() - start,
            detail="Rolled back to last stable ReplicaSet revision."
            if success else "Rollback failed — no previous stable revision found.",
        )

    def _heal_liveness(self, report: CrashReport, start: float) -> RemediationResult:
        success = self.k8s.delete_pod(report.pod_name, report.namespace)
        return RemediationResult(
            crash_report=report,
            action_taken="restart_pod_only",
            success=success,
            duration_seconds=time.monotonic() - start,
            detail="Pod deleted; ReplicaSet will reschedule it. No rollback performed."
            if success else "Pod deletion failed.",
        )

    def _heal_evicted(self, report: CrashReport, start: float) -> RemediationResult:
        # Eviction is node-level — restarting the pod just lets the
        # scheduler place it on a healthier node. No deployment rollback.
        success = self.k8s.delete_pod(report.pod_name, report.namespace)
        return RemediationResult(
            crash_report=report,
            action_taken="restart_pod_reschedule",
            success=success,
            duration_seconds=time.monotonic() - start,
            detail=f"Node pressure was '{report.node_pressure}'. Pod restarted for rescheduling."
            if success else "Pod deletion failed.",
        )

    def _heal_image_pull(self, report: CrashReport, start: float) -> RemediationResult:
        # Bad image tag — rolling back is the only safe automated move.
        success = self.k8s.rollback_deployment(report.deployment, report.namespace)
        if not success:
            self._breaker_for(report.deployment, report.namespace).record_failure(time.time())
        else:
            self.reset_circuit(report.deployment, report.namespace)
        return RemediationResult(
            crash_report=report,
            action_taken="rollback_bad_image",
            success=success,
            duration_seconds=time.monotonic() - start,
            detail="Rolled back deployment to revert a bad image reference."
            if success else "Rollback failed.",
        )
