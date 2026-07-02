"""
CAIRE Prometheus Metrics Client
================================
Queries Prometheus for the metrics CAIRE's RCA engine needs at crash
time: memory usage vs limit, CPU usage, and restart count trend.
Assumes kube-state-metrics + cadvisor metrics are available (the
standard kube-prometheus-stack setup).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import requests

logger = logging.getLogger("caire.metrics_client")

REQUEST_TIMEOUT_SECONDS = 10


class PrometheusClient:
    def __init__(self, base_url: Optional[str] = None) -> None:
        self.base_url = base_url or os.environ.get(
            "PROMETHEUS_URL", "http://prometheus-server.monitoring.svc.cluster.local:9090"
        )

    def _query(self, promql: str) -> Optional[dict[str, Any]]:
        try:
            resp = requests.get(
                f"{self.base_url}/api/v1/query",
                params={"query": promql},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") != "success":
                logger.warning("Prometheus query non-success: %s", data)
                return None
            return data["data"]
        except requests.RequestException as exc:
            logger.error("Prometheus query failed (%s): %s", promql, exc)
            return None

    @staticmethod
    def _first_value(result_data: Optional[dict[str, Any]]) -> Optional[float]:
        if not result_data:
            return None
        result = result_data.get("result", [])
        if not result:
            return None
        try:
            return float(result[0]["value"][1])
        except (KeyError, IndexError, ValueError, TypeError):
            return None

    def get_pod_crash_metrics(
        self, pod_name: str, namespace: str, container: str
    ) -> dict[str, Any]:
        """
        Returns a dict with whatever metrics were available. Missing
        metrics are simply omitted (None), and the classifier degrades
        gracefully (lower confidence) when they're absent — e.g. when
        Prometheus has already scraped past the crashed pod's lifetime.
        """
        memory_usage_query = (
            f'container_memory_working_set_bytes{{pod="{pod_name}", '
            f'namespace="{namespace}", container="{container}"}}'
        )
        memory_limit_query = (
            f'kube_pod_container_resource_limits{{pod="{pod_name}", '
            f'namespace="{namespace}", container="{container}", resource="memory"}}'
        )
        cpu_usage_query = (
            f'rate(container_cpu_usage_seconds_total{{pod="{pod_name}", '
            f'namespace="{namespace}", container="{container}"}}[2m])'
        )
        restart_count_query = (
            f'kube_pod_container_status_restarts_total{{pod="{pod_name}", '
            f'namespace="{namespace}", container="{container}"}}'
        )

        memory_usage = self._first_value(self._query(memory_usage_query))
        memory_limit = self._first_value(self._query(memory_limit_query))
        cpu_usage = self._first_value(self._query(cpu_usage_query))
        restart_total = self._first_value(self._query(restart_count_query))

        return {
            "memory_usage_bytes_at_crash": int(memory_usage) if memory_usage is not None else None,
            "memory_limit_bytes": int(memory_limit) if memory_limit is not None else None,
            "cpu_usage_cores": cpu_usage,
            "restart_total": int(restart_total) if restart_total is not None else None,
        }
