#!/usr/bin/env bash
#
# CAIRE Crash Simulation Suite
# =============================
# Triggers the 3 crash scenarios described in the CAIRE design doc
# against the demo-app deployment, so you can watch the full pipeline
# (Prometheus -> AlertManager -> CAIRE -> GitHub/Slack) react in real
# time on a real cluster.
#
# Usage:
#   ./simulate_crashes.sh oom
#   ./simulate_crashes.sh crashloop
#   ./simulate_crashes.sh bad-image
#   ./simulate_crashes.sh random-delete
#   ./simulate_crashes.sh all          # runs all of the above, sequentially
#
# Prerequisites:
#   - kubectl configured against the target cluster
#   - demo-app deployed (see k8s-manifests/demo-app/deployment.yaml)

set -euo pipefail

NAMESPACE="${CAIRE_DEMO_NAMESPACE:-default}"
DEPLOYMENT="demo-app"

log() { echo "[simulate] $*"; }

wait_for_pod_ready() {
  log "Waiting for $DEPLOYMENT to report Ready..."
  kubectl rollout status "deployment/$DEPLOYMENT" -n "$NAMESPACE" --timeout=120s
}

get_pod_name() {
  kubectl get pods -n "$NAMESPACE" -l app="$DEPLOYMENT" \
    -o jsonpath='{.items[0].metadata.name}'
}

simulate_oom() {
  log "=== Simulating OOMKilled ==="
  wait_for_pod_ready
  pod=$(get_pod_name)
  log "Target pod: $pod"
  log "Calling /simulate/oom to allocate memory until the cgroup limit kills it..."
  kubectl exec -n "$NAMESPACE" "$pod" -- \
    python -c "
import requests
try:
    requests.post('http://localhost:5000/simulate/oom', timeout=2)
except Exception:
    pass
" || true
  log "Memory allocation triggered. Watch: kubectl get pods -n $NAMESPACE -w"
  log "Expect: pod restarts with reason=OOMKilled within ~5-15s depending on alloc rate."
}

simulate_crashloop() {
  log "=== Simulating CrashLoopBackOff ==="
  wait_for_pod_ready
  pod=$(get_pod_name)
  log "Target pod: $pod"
  log "Calling /simulate/crash to exit(1) immediately..."
  kubectl exec -n "$NAMESPACE" "$pod" -- \
    python -c "
import requests
try:
    requests.post('http://localhost:5000/simulate/crash', timeout=2)
except Exception:
    pass
" || true
  log "Pod will exit(1) and Kubernetes will begin backing off restarts."
  log "Expect: reason=CrashLoopBackOff after 2-3 restart attempts."
}

simulate_bad_image() {
  log "=== Simulating ImagePullBackOff (invalid image deployment) ==="
  log "Patching $DEPLOYMENT with a deliberately nonexistent image tag..."
  kubectl set image "deployment/$DEPLOYMENT" \
    app="your-registry/caire-demo-app:this-tag-does-not-exist" \
    -n "$NAMESPACE"
  log "Expect: new pod stuck in ImagePullBackOff / ErrImagePull."
  log "CAIRE should detect this and roll back to the last good image automatically."
}

simulate_random_delete() {
  log "=== Simulating random pod deletion (kubectl delete pod) ==="
  wait_for_pod_ready
  pod=$(get_pod_name)
  log "Deleting pod: $pod"
  kubectl delete pod "$pod" -n "$NAMESPACE"
  log "Kubernetes will reschedule a replacement pod via the ReplicaSet."
  log "This exercises the baseline reschedule path (no CAIRE action expected;"
  log "useful as a control to confirm CAIRE does NOT over-react to normal restarts)."
}

case "${1:-}" in
  oom) simulate_oom ;;
  crashloop) simulate_crashloop ;;
  bad-image) simulate_bad_image ;;
  random-delete) simulate_random_delete ;;
  all)
    simulate_oom
    sleep 20
    simulate_crashloop
    sleep 20
    simulate_bad_image
    sleep 20
    simulate_random_delete
    ;;
  *)
    echo "Usage: $0 {oom|crashloop|bad-image|random-delete|all}"
    exit 1
    ;;
esac
