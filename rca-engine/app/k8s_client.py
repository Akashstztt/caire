"""
CAIRE Kubernetes Client
=======================
Thin wrapper around the official `kubernetes` Python client that exposes
exactly what CAIRE needs:

  - read pod status / container terminated state
  - read recent Warning events for a pod
  - tail container logs
  - patch deployment resources (e.g. bump memory limit)
  - rollback a deployment (`kubectl rollout undo` equivalent)
  - delete a pod (force restart)

Runs both in-cluster (via ServiceAccount, when deployed as a Pod) and
out-of-cluster (via local kubeconfig, for local dev/testing).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from kubernetes import client, config
from kubernetes.client.rest import ApiException

logger = logging.getLogger("caire.k8s_client")


class KubernetesClient:
    def __init__(self) -> None:
        self._load_config()
        self.core_v1 = client.CoreV1Api()
        self.apps_v1 = client.AppsV1Api()

    @staticmethod
    def _load_config() -> None:
        try:
            config.load_incluster_config()
            logger.info("Loaded in-cluster Kubernetes config")
        except config.ConfigException:
            config.load_kube_config()
            logger.info("Loaded local kubeconfig")

    # ---------- reads ----------

    def get_pod_status(self, pod_name: str, namespace: str) -> dict[str, Any]:
        pod = self.core_v1.read_namespaced_pod(pod_name, namespace)
        owner_deployment = self._resolve_owning_deployment(pod)

        last_container_status: dict[str, Any] = {}
        restart_count = 0
        if pod.status.container_statuses:
            cs = pod.status.container_statuses[0]
            restart_count = cs.restart_count or 0
            if cs.last_state and cs.last_state.terminated:
                t = cs.last_state.terminated
                last_container_status = {
                    "terminated": {
                        "reason": t.reason,
                        "exitCode": t.exit_code,
                        "message": t.message,
                    }
                }
            elif cs.state and cs.state.waiting:
                last_container_status = {
                    "waiting": {"reason": cs.state.waiting.reason}
                }

        return {
            "name": pod_name,
            "namespace": namespace,
            "deployment": owner_deployment,
            "phase": pod.status.phase,
            "reason": pod.status.reason or "",
            "restart_count": restart_count,
            "last_container_status": last_container_status,
            "node_name": pod.spec.node_name,
        }

    def _resolve_owning_deployment(self, pod) -> str:
        """Pod -> ReplicaSet -> Deployment name resolution."""
        owners = pod.metadata.owner_references or []
        for owner in owners:
            if owner.kind == "ReplicaSet":
                rs_name = owner.name
                # Deployment-managed ReplicaSets are named <deployment>-<hash>
                if "-" in rs_name:
                    return rs_name.rsplit("-", 1)[0]
                return rs_name
        return pod.metadata.labels.get("app", "unknown-deployment")

    def get_recent_warning_events(
        self, pod_name: str, namespace: str, limit: int = 20
    ) -> list[dict[str, Any]]:
        field_selector = f"involvedObject.name={pod_name},type=Warning"
        events = self.core_v1.list_namespaced_event(
            namespace, field_selector=field_selector, limit=limit
        )
        return [
            {
                "reason": e.reason,
                "message": e.message,
                "count": e.count,
                "last_timestamp": str(e.last_timestamp),
            }
            for e in events.items
        ]

    def get_pod_logs(
        self, pod_name: str, namespace: str, tail_lines: int = 200, previous: bool = True
    ) -> str:
        try:
            return self.core_v1.read_namespaced_pod_log(
                pod_name, namespace, tail_lines=tail_lines, previous=previous
            )
        except ApiException as e:
            logger.warning("Could not fetch previous logs (%s), trying current", e)
            try:
                return self.core_v1.read_namespaced_pod_log(
                    pod_name, namespace, tail_lines=tail_lines, previous=False
                )
            except ApiException as e2:
                logger.error("Failed to fetch logs for %s: %s", pod_name, e2)
                return ""

    def get_node_pressure(self, node_name: Optional[str]) -> str:
        if not node_name:
            return "unknown"
        try:
            node = self.core_v1.read_node(node_name)
            pressures = [
                c.type
                for c in node.status.conditions
                if c.status == "True" and "Pressure" in c.type
            ]
            return ", ".join(pressures) if pressures else "none"
        except ApiException as e:
            logger.error("Failed to read node %s: %s", node_name, e)
            return "unknown"

    # ---------- remediation actions ----------

    def rollback_deployment(self, deployment: str, namespace: str) -> bool:
        """
        Equivalent of `kubectl rollout undo deployment/<name>`.
        Implemented via the apps/v1 rollback semantics: we read the
        previous ReplicaSet revision from the deployment's revision
        history and re-apply its pod template.
        """
        try:
            deploy = self.apps_v1.read_namespaced_deployment(deployment, namespace)
            revision = deploy.metadata.annotations.get(
                "deployment.kubernetes.io/revision"
            )
            logger.info(
                "Rolling back deployment=%s namespace=%s (current revision=%s)",
                deployment, namespace, revision,
            )

            # Find ReplicaSets owned by this deployment, sorted by revision desc
            label_selector = ",".join(
                f"{k}={v}" for k, v in (deploy.spec.selector.match_labels or {}).items()
            )
            rs_list = self.apps_v1.list_namespaced_replica_set(
                namespace, label_selector=label_selector
            )
            candidates = [
                rs for rs in rs_list.items
                if rs.metadata.annotations
                and rs.metadata.annotations.get("deployment.kubernetes.io/revision")
                != revision
            ]
            if not candidates:
                logger.warning("No previous ReplicaSet found to roll back to for %s", deployment)
                return False

            candidates.sort(
                key=lambda rs: int(
                    rs.metadata.annotations.get("deployment.kubernetes.io/revision", 0)
                ),
                reverse=True,
            )
            previous_rs = candidates[0]

            patch = {"spec": {"template": previous_rs.spec.template.to_dict()}}
            self.apps_v1.patch_namespaced_deployment(deployment, namespace, body=patch)
            logger.info("Rollback patch applied to deployment=%s", deployment)
            return True
        except ApiException as e:
            logger.error("Rollback failed for deployment=%s: %s", deployment, e)
            return False

    def patch_memory_limit(
        self, deployment: str, namespace: str, container_name: str, new_limit: str
    ) -> bool:
        try:
            patch = {
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": container_name,
                                    "resources": {"limits": {"memory": new_limit}},
                                }
                            ]
                        }
                    }
                }
            }
            self.apps_v1.patch_namespaced_deployment(deployment, namespace, body=patch)
            logger.info(
                "Patched memory limit for deployment=%s container=%s to %s",
                deployment, container_name, new_limit,
            )
            return True
        except ApiException as e:
            logger.error("Memory patch failed for deployment=%s: %s", deployment, e)
            return False

    def get_container_memory_limit_bytes(
        self, deployment: str, namespace: str, container_name: str
    ) -> Optional[int]:
        try:
            deploy = self.apps_v1.read_namespaced_deployment(deployment, namespace)
            for c in deploy.spec.template.spec.containers:
                if c.name == container_name and c.resources and c.resources.limits:
                    return _parse_memory_to_bytes(c.resources.limits.get("memory"))
        except ApiException as e:
            logger.error("Could not read memory limit for %s: %s", deployment, e)
        return None

    def delete_pod(self, pod_name: str, namespace: str) -> bool:
        try:
            self.core_v1.delete_namespaced_pod(pod_name, namespace)
            logger.info("Deleted pod=%s namespace=%s (forced restart)", pod_name, namespace)
            return True
        except ApiException as e:
            logger.error("Failed to delete pod=%s: %s", pod_name, e)
            return False


def _parse_memory_to_bytes(mem_str: Optional[str]) -> Optional[int]:
    if not mem_str:
        return None
    units = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "K": 1000, "M": 1000**2, "G": 1000**3}
    for suffix, multiplier in units.items():
        if mem_str.endswith(suffix):
            return int(float(mem_str[: -len(suffix)]) * multiplier)
    try:
        return int(mem_str)
    except ValueError:
        return None
