"""
CAIRE Crash Classifier
=======================
Inspects a crashed pod's Kubernetes state + Prometheus metrics and
determines the crash type using the conditional logic described in
the CAIRE RCA design:

    OOMKilled          -> memory limit vs actual usage
    CrashLoopBackOff   -> container exit code + logs
    Evicted            -> node pressure metrics
    LivenessProbeFailed-> probe configuration / probe failure events
    ImagePullBackOff   -> image pull failures (added: very common real crash type)
    Unknown            -> fallback, always routed to human

Each classifier function returns a CrashReport dataclass so the
auto-healer and the GitHub/Slack reporters all consume one consistent
shape.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

logger = logging.getLogger("caire.classifier")


class CrashType(str, Enum):
    OOM_KILLED = "OOMKilled"
    CRASH_LOOP_BACKOFF = "CrashLoopBackOff"
    EVICTED = "Evicted"
    LIVENESS_PROBE_FAILED = "LivenessProbeFailed"
    IMAGE_PULL_BACKOFF = "ImagePullBackOff"
    UNKNOWN = "Unknown"


@dataclass
class CrashReport:
    pod_name: str
    namespace: str
    deployment: str
    crash_type: CrashType
    exit_code: Optional[int] = None
    restart_count: int = 0
    memory_limit_bytes: Optional[int] = None
    memory_usage_bytes: Optional[int] = None
    node_pressure: Optional[str] = None
    probe_failure_reason: Optional[str] = None
    raw_events: list[str] = field(default_factory=list)
    log_tail: str = ""
    detected_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        d = self.__dict__.copy()
        d["crash_type"] = self.crash_type.value
        return d


class CrashClassifier:
    """
    Classifies a crash given pod status (from `kubectl describe pod` /
    K8s API equivalent), recent events, and Prometheus metrics for the pod.
    """

    # Memory headroom threshold: if actual usage was within this fraction
    # of the limit right before the kill, we're confident it's a true OOM
    # (vs. a sudden spike not really near the limit, which we flag lower
    # confidence).
    OOM_CONFIDENCE_THRESHOLD = 0.85

    def classify(
        self,
        pod_status: dict[str, Any],
        events: list[dict[str, Any]],
        metrics: dict[str, Any],
        logs: str,
    ) -> CrashReport:
        pod_name = pod_status.get("name", "unknown-pod")
        namespace = pod_status.get("namespace", "default")
        deployment = pod_status.get("deployment", "unknown-deployment")
        restart_count = pod_status.get("restart_count", 0)

        container_status = pod_status.get("last_container_status", {})
        terminated = container_status.get("terminated", {})
        reason = terminated.get("reason") or pod_status.get("reason", "")
        exit_code = terminated.get("exitCode")

        event_messages = [e.get("message", "") for e in events]

        # --- Ordered classification checks ---
        # Order matters: more specific / higher-confidence signals first.

        if self._is_oom_killed(reason, exit_code, event_messages):
            return self._build_oom_report(
                pod_name, namespace, deployment, restart_count,
                exit_code, metrics, event_messages,
            )

        if self._is_evicted(reason, event_messages):
            return self._build_evicted_report(
                pod_name, namespace, deployment, restart_count,
                metrics, event_messages,
            )

        if self._is_image_pull_failure(reason, event_messages):
            return self._build_image_pull_report(
                pod_name, namespace, deployment, restart_count, event_messages,
            )

        if self._is_liveness_probe_failure(event_messages):
            return self._build_liveness_report(
                pod_name, namespace, deployment, restart_count,
                event_messages, logs,
            )

        if self._is_crash_loop_backoff(reason, restart_count, exit_code):
            return self._build_crashloop_report(
                pod_name, namespace, deployment, restart_count,
                exit_code, event_messages, logs,
            )

        logger.warning(
            "Could not classify crash for pod=%s ns=%s reason=%s exit_code=%s",
            pod_name, namespace, reason, exit_code,
        )
        return CrashReport(
            pod_name=pod_name,
            namespace=namespace,
            deployment=deployment,
            crash_type=CrashType.UNKNOWN,
            exit_code=exit_code,
            restart_count=restart_count,
            raw_events=event_messages,
            log_tail=logs[-2000:] if logs else "",
            confidence=0.0,
        )

    # ---------- individual detectors ----------

    @staticmethod
    def _is_oom_killed(reason: str, exit_code: Optional[int], events: list[str]) -> bool:
        if reason == "OOMKilled":
            return True
        if exit_code == 137 and any("memory" in e.lower() for e in events):
            return True
        return False

    @staticmethod
    def _is_evicted(reason: str, events: list[str]) -> bool:
        if reason == "Evicted":
            return True
        return any("evicted" in e.lower() and "node" in e.lower() for e in events)

    @staticmethod
    def _is_image_pull_failure(reason: str, events: list[str]) -> bool:
        if reason in ("ImagePullBackOff", "ErrImagePull"):
            return True
        return any("pull" in e.lower() and "image" in e.lower() for e in events)

    @staticmethod
    def _is_liveness_probe_failure(events: list[str]) -> bool:
        return any("liveness probe failed" in e.lower() for e in events)

    @staticmethod
    def _is_crash_loop_backoff(reason: str, restart_count: int, exit_code: Optional[int]) -> bool:
        if reason == "CrashLoopBackOff":
            return True
        # Heuristic fallback: multiple restarts with non-zero, non-OOM exit code
        return restart_count >= 2 and exit_code not in (None, 0, 137)

    # ---------- report builders ----------

    def _build_oom_report(
        self, pod_name, namespace, deployment, restart_count,
        exit_code, metrics, events,
    ) -> CrashReport:
        mem_limit = metrics.get("memory_limit_bytes")
        mem_usage = metrics.get("memory_usage_bytes_at_crash")
        confidence = 1.0
        if mem_limit and mem_usage:
            ratio = mem_usage / mem_limit
            confidence = min(1.0, ratio / self.OOM_CONFIDENCE_THRESHOLD)
        return CrashReport(
            pod_name=pod_name,
            namespace=namespace,
            deployment=deployment,
            crash_type=CrashType.OOM_KILLED,
            exit_code=exit_code or 137,
            restart_count=restart_count,
            memory_limit_bytes=mem_limit,
            memory_usage_bytes=mem_usage,
            raw_events=events,
            confidence=round(confidence, 2),
        )

    def _build_evicted_report(
        self, pod_name, namespace, deployment, restart_count, metrics, events,
    ) -> CrashReport:
        return CrashReport(
            pod_name=pod_name,
            namespace=namespace,
            deployment=deployment,
            crash_type=CrashType.EVICTED,
            restart_count=restart_count,
            node_pressure=metrics.get("node_pressure", "unknown"),
            raw_events=events,
            confidence=0.9,
        )

    def _build_image_pull_report(
        self, pod_name, namespace, deployment, restart_count, events,
    ) -> CrashReport:
        return CrashReport(
            pod_name=pod_name,
            namespace=namespace,
            deployment=deployment,
            crash_type=CrashType.IMAGE_PULL_BACKOFF,
            restart_count=restart_count,
            raw_events=events,
            confidence=0.95,
        )

    def _build_liveness_report(
        self, pod_name, namespace, deployment, restart_count, events, logs,
    ) -> CrashReport:
        failure_reason = next(
            (e for e in events if "liveness probe failed" in e.lower()), ""
        )
        return CrashReport(
            pod_name=pod_name,
            namespace=namespace,
            deployment=deployment,
            crash_type=CrashType.LIVENESS_PROBE_FAILED,
            restart_count=restart_count,
            probe_failure_reason=failure_reason,
            raw_events=events,
            log_tail=logs[-1000:] if logs else "",
            confidence=0.85,
        )

    def _build_crashloop_report(
        self, pod_name, namespace, deployment, restart_count,
        exit_code, events, logs,
    ) -> CrashReport:
        return CrashReport(
            pod_name=pod_name,
            namespace=namespace,
            deployment=deployment,
            crash_type=CrashType.CRASH_LOOP_BACKOFF,
            exit_code=exit_code,
            restart_count=restart_count,
            raw_events=events,
            log_tail=logs[-2000:] if logs else "",
            confidence=0.8,
        )
