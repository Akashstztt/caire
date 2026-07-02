"""
End-to-end integration test for the CAIRE webhook pipeline:

    AlertManager payload -> classify -> heal -> GitHub issue -> Slack

All external systems (Kubernetes API, Prometheus, GitHub, Slack) are
mocked, but the *real* classifier, healer, and Flask routing code run
exactly as they would in production. This validates the wiring in
app/main.py end-to-end, not just each module in isolation.

Run with: pytest rca-engine/tests/test_integration.py -v
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


ALERTMANAGER_OOM_PAYLOAD = {
    "alerts": [
        {
            "status": "firing",
            "labels": {
                "alertname": "CairePodOOMKilled",
                "pod": "demo-app-7d8f9c-xyz12",
                "namespace": "default",
                "container": "app",
            },
            "annotations": {
                "summary": "Pod demo-app-7d8f9c-xyz12 was OOMKilled",
            },
        }
    ]
}

ALERTMANAGER_NO_POD_LABEL_PAYLOAD = {
    "alerts": [
        {
            "status": "firing",
            "labels": {"alertname": "SomeUnrelatedAlert"},
            "annotations": {},
        }
    ]
}

ALERTMANAGER_RESOLVED_PAYLOAD = {
    "alerts": [
        {
            "status": "resolved",
            "labels": {"pod": "demo-app-1", "namespace": "default"},
        }
    ]
}


@pytest.fixture
def app_client():
    """
    Builds the Flask test client with all external dependencies
    patched at the point main.py imports/instantiates them, BEFORE
    main is imported, so the module-level singletons in main.py are
    the mocks.
    """
    from kubernetes.config import ConfigException

    with patch("app.k8s_client.config.load_incluster_config", side_effect=ConfigException("no in-cluster config")), \
         patch("app.k8s_client.config.load_kube_config"), \
         patch("app.k8s_client.client.CoreV1Api"), \
         patch("app.k8s_client.client.AppsV1Api"):

        import importlib

        import app.main as main_module
        importlib.reload(main_module)

        # Replace the live K8s/Prometheus calls with deterministic fakes
        main_module.k8s_client.get_pod_status = MagicMock(return_value={
            "name": "demo-app-7d8f9c-xyz12",
            "namespace": "default",
            "deployment": "demo-app",
            "reason": "OOMKilled",
            "restart_count": 2,
            "last_container_status": {
                "terminated": {"reason": "OOMKilled", "exitCode": 137}
            },
            "node_name": "node-1",
        })
        main_module.k8s_client.get_recent_warning_events = MagicMock(return_value=[
            {"message": "Container app was OOM killed"}
        ])
        main_module.k8s_client.get_pod_logs = MagicMock(return_value="memory exhausted")
        main_module.k8s_client.get_node_pressure = MagicMock(return_value="none")
        main_module.k8s_client.rollback_deployment = MagicMock(return_value=True)
        main_module.k8s_client.get_container_memory_limit_bytes = MagicMock(
            return_value=512 * 1024 * 1024
        )
        main_module.k8s_client.patch_memory_limit = MagicMock(return_value=True)
        main_module.k8s_client.delete_pod = MagicMock(return_value=True)

        main_module.prom_client.get_pod_crash_metrics = MagicMock(return_value={
            "memory_usage_bytes_at_crash": 510 * 1024 * 1024,
            "memory_limit_bytes": 512 * 1024 * 1024,
            "cpu_usage_cores": 0.1,
            "restart_total": 2,
        })

        main_module.github_reporter.create_incident_issue = MagicMock(
            return_value="https://github.com/your-org/repo/issues/42"
        )
        main_module.slack_notifier.notify = MagicMock(return_value=True)

        with main_module.app.test_client() as client:
            yield client, main_module


def test_healthz(app_client):
    client, _ = app_client
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


def test_full_pipeline_oom_alert(app_client):
    client, main_module = app_client

    resp = client.post("/webhook/alertmanager", json=ALERTMANAGER_OOM_PAYLOAD)

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "processed"
    assert body["count"] == 1

    # Verify the full chain was actually invoked
    main_module.k8s_client.get_pod_status.assert_called_once()
    main_module.k8s_client.rollback_deployment.assert_called_once()
    main_module.k8s_client.patch_memory_limit.assert_called_once()
    main_module.github_reporter.create_incident_issue.assert_called_once()
    main_module.slack_notifier.notify.assert_called_once()


def test_ignores_resolved_alerts(app_client):
    client, main_module = app_client

    resp = client.post("/webhook/alertmanager", json=ALERTMANAGER_RESOLVED_PAYLOAD)

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["count"] == 0
    main_module.k8s_client.get_pod_status.assert_not_called()


def test_skips_alert_without_pod_label(app_client):
    client, main_module = app_client

    resp = client.post("/webhook/alertmanager", json=ALERTMANAGER_NO_POD_LABEL_PAYLOAD)

    assert resp.status_code == 200
    main_module.k8s_client.get_pod_status.assert_not_called()


def test_empty_payload_is_ignored(app_client):
    client, _ = app_client
    resp = client.post("/webhook/alertmanager", json={"alerts": []})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ignored"
