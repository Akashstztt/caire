"""
Tests for CrashClassifier covering all 6 crash types mentioned in the
CAIRE design doc, plus the Unknown fallback.
Run with: pytest rca-engine/tests/test_classifier.py -v
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.classifier import CrashClassifier, CrashType  # noqa: E402


def make_pod_status(reason="", exit_code=None, restart_count=0, deployment="demo-app"):
    return {
        "name": "demo-app-abc123",
        "namespace": "default",
        "deployment": deployment,
        "reason": reason,
        "restart_count": restart_count,
        "last_container_status": {
            "terminated": {"reason": reason, "exitCode": exit_code}
        },
    }


def test_oom_killed_detection():
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="OOMKilled", exit_code=137, restart_count=3)
    metrics = {"memory_limit_bytes": 512 * 1024**2, "memory_usage_bytes_at_crash": 510 * 1024**2}

    report = classifier.classify(pod_status, events=[], metrics=metrics, logs="")

    assert report.crash_type == CrashType.OOM_KILLED
    assert report.exit_code == 137
    assert report.confidence > 0.9


def test_crash_loop_backoff_detection():
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="CrashLoopBackOff", exit_code=1, restart_count=5)

    report = classifier.classify(pod_status, events=[], metrics={}, logs="panic: nil pointer")

    assert report.crash_type == CrashType.CRASH_LOOP_BACKOFF
    assert "panic" in report.log_tail


def test_crash_loop_backoff_heuristic_fallback():
    """Even without an explicit 'CrashLoopBackOff' reason, repeated
    non-zero, non-OOM exits should be classified as CrashLoopBackOff."""
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="Error", exit_code=2, restart_count=4)

    report = classifier.classify(pod_status, events=[], metrics={}, logs="")

    assert report.crash_type == CrashType.CRASH_LOOP_BACKOFF


def test_evicted_detection():
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="Evicted", restart_count=0)
    metrics = {"node_pressure": "MemoryPressure"}

    report = classifier.classify(pod_status, events=[], metrics=metrics, logs="")

    assert report.crash_type == CrashType.EVICTED
    assert report.node_pressure == "MemoryPressure"


def test_liveness_probe_failure_detection():
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="", restart_count=1)
    events = [{"message": "Liveness probe failed: HTTP probe failed with statuscode: 503"}]

    report = classifier.classify(pod_status, events=events, metrics={}, logs="")

    assert report.crash_type == CrashType.LIVENESS_PROBE_FAILED
    assert "503" in report.probe_failure_reason


def test_image_pull_backoff_detection():
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="ImagePullBackOff", restart_count=0)

    report = classifier.classify(pod_status, events=[], metrics={}, logs="")

    assert report.crash_type == CrashType.IMAGE_PULL_BACKOFF


def test_image_pull_backoff_heuristic_fallback():
    """Even without an explicit 'ImagePullBackOff'/'ErrImagePull' reason,
    a Warning event mentioning a failed image pull should still be
    classified as ImagePullBackOff (mirrors the CrashLoopBackOff
    heuristic fallback test above)."""
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="", restart_count=0)
    events = [{"message": "Failed to pull image \"demo-app:bad-tag\": rpc error"}]

    report = classifier.classify(pod_status, events=events, metrics={}, logs="")

    assert report.crash_type == CrashType.IMAGE_PULL_BACKOFF


def test_unknown_fallback():
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="SomeWeirdReason", exit_code=0, restart_count=0)

    report = classifier.classify(pod_status, events=[], metrics={}, logs="")

    assert report.crash_type == CrashType.UNKNOWN
    assert report.confidence == 0.0


def test_oom_takes_priority_over_crashloop_heuristic():
    """A pod with high restart count AND exit code 137 should be OOM,
    not CrashLoopBackOff, since 137/OOM is excluded from the heuristic."""
    classifier = CrashClassifier()
    pod_status = make_pod_status(reason="OOMKilled", exit_code=137, restart_count=6)
    events = [{"message": "Container demo-app was OOM killed, memory limit exceeded"}]

    report = classifier.classify(pod_status, events=events, metrics={}, logs="")

    assert report.crash_type == CrashType.OOM_KILLED
