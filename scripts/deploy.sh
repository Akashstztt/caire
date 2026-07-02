#!/usr/bin/env bash
#
# CAIRE Deployment Script
# ========================
# Bootstraps the full CAIRE stack on a Kubernetes cluster:
#   1. Creates the caire-secrets Secret (GitHub token, repo, Slack webhook)
#   2. Installs the CAIRE Helm chart (RCA engine + RBAC)
#   3. Applies the Prometheus alerting rules
#   4. Applies the AlertManager routing config
#   5. Deploys the demo-app target (optional, for testing)
#
# Usage:
#   export GITHUB_TOKEN=ghp_xxx
#   export GITHUB_REPO=myorg/myrepo
#   export SLACK_WEBHOOK_URL=https://hooks.slack.com/services/xxx
#   ./deploy.sh

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CAIRE_NAMESPACE="caire"

log() { echo "[deploy] $*"; }

require_env() {
  local var_name="$1"
  if [ -z "${!var_name:-}" ]; then
    echo "ERROR: required environment variable $var_name is not set." >&2
    exit 1
  fi
}

require_env GITHUB_TOKEN
require_env GITHUB_REPO
require_env SLACK_WEBHOOK_URL

log "Creating namespace '$CAIRE_NAMESPACE' (if it doesn't already exist)..."
kubectl create namespace "$CAIRE_NAMESPACE" --dry-run=client -o yaml | kubectl apply -f -

log "Creating/updating caire-secrets..."
kubectl create secret generic caire-secrets \
  -n "$CAIRE_NAMESPACE" \
  --from-literal=GITHUB_TOKEN="$GITHUB_TOKEN" \
  --from-literal=GITHUB_REPO="$GITHUB_REPO" \
  --from-literal=SLACK_WEBHOOK_URL="$SLACK_WEBHOOK_URL" \
  --dry-run=client -o yaml | kubectl apply -f -

log "Installing/upgrading CAIRE Helm chart..."
helm upgrade --install caire "$ROOT_DIR/helm/caire" \
  --namespace "$CAIRE_NAMESPACE" \
  --create-namespace

log "Applying Prometheus alerting rules..."
kubectl apply -f "$ROOT_DIR/k8s-manifests/prometheus/caire-alert-rules.yaml"

log "NOTE: alertmanager-config.yaml must be merged into your existing"
log "AlertManager config (it is not auto-applied, to avoid clobbering"
log "an existing config map). See k8s-manifests/prometheus/alertmanager-config.yaml"

read -r -p "Deploy the demo-app target for testing? [y/N] " deploy_demo
if [[ "$deploy_demo" =~ ^[Yy]$ ]]; then
  log "Deploying demo-app..."
  kubectl apply -f "$ROOT_DIR/k8s-manifests/demo-app/deployment.yaml"
fi

log "Done. Verify with:"
log "  kubectl get pods -n $CAIRE_NAMESPACE"
log "  kubectl logs -n $CAIRE_NAMESPACE -l app=caire-rca-engine -f"
