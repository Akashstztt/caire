# CAIRE Production Notes

Honest limitations and what to fix before running this at real scale.
These exist because this is the kind of thing that looks great in a
demo and bites you in production if undocumented.

## 1. Circuit breaker state is in-memory, single-replica only

`AutoHealer._breaker_state` (see `rca-engine/app/healer.py`) lives in
the Python process's memory. This is fine for `replicaCount: 1`
(the default in `helm/caire/values.yaml`), but if you scale the
RCA engine to multiple replicas, each replica has its **own** circuit
breaker state — a deployment failing 2 times against replica A and
2 times against replica B would never trip the breaker, even though
it failed 4 times total.

**Fix before scaling beyond 1 replica:** back the circuit breaker with
Redis (`INCR` + `EXPIRE` per deployment key is sufficient) or a shared
store. Until then, keep `replicaCount: 1` — webhook volume from
AlertManager for crash events is not going to be high enough to need
horizontal scaling of the RCA engine itself.

## 2. Rollback implementation does a best-effort ReplicaSet diff, not a true `kubectl rollout undo`

`KubernetesClient.rollback_deployment` finds the most recent
*previous* ReplicaSet by revision annotation and reapplies its pod
template. This matches `kubectl rollout undo` in the common case, but
edge cases exist:

- If `revisionHistoryLimit` on the Deployment is set to `0`, there is
  no previous ReplicaSet to roll back to, and rollback will fail
  (returns `False`, which correctly trips the circuit breaker).
- Rapid successive rollbacks (multiple crashes within seconds) can
  race against the ReplicaSet controller still scaling down the
  previous RS. This is mitigated by the circuit breaker, not eliminated.

**Recommendation:** keep `revisionHistoryLimit: 5` or higher (already
set in `k8s-manifests/demo-app/deployment.yaml`) on any Deployment
CAIRE manages.

## 3. Memory limit auto-increase has no upper bound

`AutoHealer._heal_oom` increases the memory limit by 50% every time it
successfully remediates an OOM. Without an upper bound, a genuinely
leaking application could have its memory limit creep upward
indefinitely across many incidents, masking a real bug instead of
surfacing it.

**Fix before production:** add a `MAX_MEMORY_LIMIT_BYTES` ceiling per
deployment (e.g. via an annotation on the Deployment) and have the
healer refuse to patch past it — escalating to a human instead.

## 4. RBAC `Role`/`RoleBinding` for remediation is scoped to one namespace

`helm/caire/templates/rbac.yaml` only grants write permissions
(`patch`, `delete`, etc.) in the `default` namespace. The `ClusterRole`
for *reading* pods/events/nodes is cluster-wide, but the *write* RBAC
is deliberately namespace-scoped, least-privilege.

**To manage additional namespaces:** duplicate the `Role` +
`RoleBinding` block in `rbac.yaml` for each additional namespace, or
convert to a `ClusterRole` + `ClusterRoleBinding` if you trust CAIRE
to remediate cluster-wide (not recommended without the safeguards in
items 1–3 above being addressed first).

## 5. GitHub/Slack calls are synchronous and block the webhook response

`app/main.py`'s `_handle_alert` calls `github_reporter` and
`slack_notifier` inline. If GitHub or Slack is slow/down, this adds
latency to the AlertManager webhook round-trip (though failures are
caught and logged, never raised — see each module's try/except).

**Fix for high-crash-volume environments:** move reporting/notification
to a background queue (e.g. a simple `ThreadPoolExecutor`, or a real
queue like Redis/RQ for multi-replica setups) so remediation speed
is never coupled to third-party API latency.
