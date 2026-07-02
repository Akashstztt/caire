"""
CAIRE Webhook Server
=====================
Receives AlertManager webhook payloads, runs the full pipeline:

    AlertManager -> classify -> heal -> report (GitHub) -> notify (Slack)

Designed to be deployed as a Kubernetes Deployment behind a ClusterIP
Service, with AlertManager's `webhook_configs` pointing at
`http://caire-rca-engine.caire.svc.cluster.local:8080/webhook/alertmanager`.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from flask import Flask, jsonify, request

from .classifier import CrashClassifier
from .github_reporter import GitHubReporter
from .healer import AutoHealer
from .k8s_client import KubernetesClient
from .metrics_client import PrometheusClient
from .slack_notifier import SlackNotifier

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("caire.webhook")

app = Flask(__name__)

# --- Singletons, initialized once per process ---
k8s_client = KubernetesClient()
prom_client = PrometheusClient()
classifier = CrashClassifier()
healer = AutoHealer(k8s_client)
github_reporter = GitHubReporter()
slack_notifier = SlackNotifier()

CONTAINER_NAME = os.environ.get("CAIRE_TARGET_CONTAINER", "app")


@app.route("/healthz", methods=["GET"])
def healthz() -> Any:
    return jsonify({"status": "ok"}), 200


@app.route("/webhook/alertmanager", methods=["POST"])
def alertmanager_webhook() -> Any:
    payload = request.get_json(silent=True) or {}
    alerts = payload.get("alerts", [])

    if not alerts:
        logger.info("Webhook received with no alerts; ignoring.")
        return jsonify({"status": "ignored", "reason": "no_alerts"}), 200

    results = []
    for alert in alerts:
        if alert.get("status") != "firing":
            continue
        try:
            result = _handle_alert(alert)
            results.append(result)
        except Exception:
            logger.exception("Failed to process alert: %s", alert)

    return jsonify({"status": "processed", "count": len(results)}), 200


def _handle_alert(alert: dict[str, Any]) -> dict[str, Any]:
    pipeline_start = time.monotonic()

    labels = alert.get("labels", {})
    pod_name = labels.get("pod") or labels.get("pod_name")
    namespace = labels.get("namespace", "default")

    if not pod_name:
        logger.warning("Alert missing pod label, cannot process: %s", labels)
        return {"status": "skipped", "reason": "missing_pod_label"}

    logger.info("Handling crash alert for pod=%s namespace=%s", pod_name, namespace)

    # 1. Detect — gather pod state, events, logs, metrics
    pod_status = k8s_client.get_pod_status(pod_name, namespace)
    events = k8s_client.get_recent_warning_events(pod_name, namespace)
    logs = k8s_client.get_pod_logs(pod_name, namespace)

    metrics = prom_client.get_pod_crash_metrics(
        pod_name=pod_name,
        namespace=namespace,
        container=CONTAINER_NAME,
    )
    node_pressure = k8s_client.get_node_pressure(pod_status.get("node_name"))
    metrics["node_pressure"] = node_pressure

    # 2. Classify (RCA)
    report = classifier.classify(
        pod_status=pod_status,
        events=events,
        metrics=metrics,
        logs=logs,
    )
    logger.info(
        "Classified pod=%s as crash_type=%s confidence=%.0f%%",
        pod_name, report.crash_type.value, report.confidence * 100,
    )

    # 3. Heal
    result = healer.heal(report, container_name=CONTAINER_NAME)

    # 4. Report (GitHub) + Notify (Slack) — best-effort, never block on these
    timestamp = report.detected_at
    issue_url = github_reporter.create_incident_issue(result, timestamp)
    slack_notifier.notify(result, issue_url=issue_url)

    total_duration = time.monotonic() - pipeline_start
    logger.info(
        "Pipeline complete for pod=%s in %.1fs (success=%s, action=%s)",
        pod_name, total_duration, result.success, result.action_taken,
    )

    return {
        "status": "processed",
        "pod": pod_name,
        "crash_type": report.crash_type.value,
        "action_taken": result.action_taken,
        "success": result.success,
        "circuit_breaker_tripped": result.circuit_breaker_tripped,
        "total_duration_seconds": round(total_duration, 2),
        "github_issue": issue_url,
    }


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
