# CAIRE Deployment Script (Windows PowerShell)
# ============================================

$ErrorActionPreference = "Stop"

# PowerShell 7.3+ treats any stderr output from native commands (like kubectl)
# as a terminating error when $ErrorActionPreference = "Stop". That breaks
# patterns like `kubectl get namespace foo 2>$null` (expected to fail safely
# when the namespace doesn't exist yet). Opt back into the old, pre-7.3
# behavior so only non-zero *exit codes* we explicitly check on are fatal.
if (Test-Path variable:global:PSNativeCommandUseErrorActionPreference) {
    $PSNativeCommandUseErrorActionPreference = $false
}

$RootDir = Split-Path -Parent $PSScriptRoot
$Namespace = "caire"

# --------------------------------------------------------
# Load .env into this session BEFORE anything below reads
# $env:GITHUB_TOKEN / $env:GITHUB_REPO / $env:SLACK_WEBHOOK_URL
# --------------------------------------------------------

$envFile = Join-Path $RootDir ".env"
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        if ($_ -match '^\s*([^#=]+)=(.*)$') {
            $name = $matches[1].Trim()
            $value = $matches[2].Trim()
            if ($value) { Set-Item -Path "env:$name" -Value $value }
        }
    }
}

function Log($msg) {
    Write-Host "[CAIRE] $msg" -ForegroundColor Cyan
}

# --------------------------------------------------------
# Create namespace if it doesn't exist
# --------------------------------------------------------

$nsExists = kubectl get namespace $Namespace --ignore-not-found -o name
if (-not $nsExists) {
    Log "Creating namespace '$Namespace'..."
    kubectl create namespace $Namespace
}
else {
    Log "Namespace '$Namespace' already exists."
}

# --------------------------------------------------------
# Create Secret (GitHub / Slack are OPTIONAL)
# --------------------------------------------------------

$githubToken = $env:GITHUB_TOKEN
$githubRepo  = $env:GITHUB_REPO
$slackWebhook = $env:SLACK_WEBHOOK_URL

if ($githubToken -or $githubRepo -or $slackWebhook) {

    Log "Creating/updating caire-secrets..."

    kubectl create secret generic caire-secrets `
        -n $Namespace `
        --from-literal=GITHUB_TOKEN=$githubToken `
        --from-literal=GITHUB_REPO=$githubRepo `
        --from-literal=SLACK_WEBHOOK_URL=$slackWebhook `
        --dry-run=client -o yaml | kubectl apply -f -
}
else {

    Write-Host ""
    Write-Host "No GitHub/Slack credentials found." -ForegroundColor Yellow
    Write-Host "Continuing without GitHub Issues and Slack notifications."
    Write-Host ""
}

# --------------------------------------------------------
# Deploy Helm Chart
# --------------------------------------------------------

Log "Installing CAIRE..."

helm upgrade --install caire `
    "$RootDir\helm\caire" `
    --namespace $Namespace `
    --wait

if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "Helm installation failed." -ForegroundColor Red
    exit 1
}

# --------------------------------------------------------
# Install Prometheus Rules (if CRDs exist)
# --------------------------------------------------------

kubectl get crd prometheusrules.monitoring.coreos.com > $null 2>&1

if ($LASTEXITCODE -eq 0) {

    Log "Installing Prometheus alert rules..."

    kubectl apply -f `
        "$RootDir\k8s-manifests\prometheus\caire-alert-rules.yaml"
}
else {

    Write-Host ""
    Write-Host "Prometheus Operator not found." -ForegroundColor Yellow
    Write-Host "Skipping PrometheusRule installation."
    Write-Host ""
}

# --------------------------------------------------------
# Wire AlertManager -> CAIRE webhook
# --------------------------------------------------------
# Alert rules alone don't do anything -- AlertManager has to be told to
# POST caire_managed="true" alerts to CAIRE's webhook. If a
# kube-prometheus-stack Helm release named "prometheus" is found in the
# monitoring namespace, merge our routing config into it automatically.
# Otherwise, print the manual instructions (matches deploy.sh behavior).

$prometheusRelease = helm list -n monitoring --filter "^prometheus$" -o json | ConvertFrom-Json

if ($prometheusRelease -and $prometheusRelease.Count -gt 0) {

    Log "Wiring AlertManager to CAIRE webhook (helm upgrade --reuse-values)..."

    # Helm's --set-file parser treats backslashes as escape characters,
    # which silently mangles Windows paths (C:\foo\bar -> C:foobar).
    # Convert to forward slashes, which Windows/Helm both accept fine.
    $alertmanagerConfigPath = "$RootDir\k8s-manifests\prometheus\alertmanager-config.yaml" -replace '\\', '/'

    helm upgrade prometheus prometheus-community/kube-prometheus-stack `
        --namespace monitoring `
        --reuse-values `
        --set-file alertmanager.config="$alertmanagerConfigPath"

    if ($LASTEXITCODE -eq 0) {
        Log "AlertManager wired. Waiting for it to reload..."
        kubectl rollout status statefulset/alertmanager-prometheus-kube-prometheus-alertmanager `
            -n monitoring --timeout=60s
    }
    else {
        Write-Host ""
        Write-Host "AlertManager wiring failed -- see error above." -ForegroundColor Yellow
        Write-Host "You can retry manually with:" -ForegroundColor Yellow
        Write-Host "  helm upgrade prometheus prometheus-community/kube-prometheus-stack --namespace monitoring --reuse-values --set-file alertmanager.config=k8s-manifests\prometheus\alertmanager-config.yaml"
        Write-Host ""
    }
}
else {
    Write-Host ""
    Write-Host "No 'prometheus' Helm release found in namespace 'monitoring'." -ForegroundColor Yellow
    Write-Host "NOTE: alertmanager-config.yaml must be merged into your existing"
    Write-Host "AlertManager config for CAIRE to receive any alerts (via Secret or"
    Write-Host "an existing config map). See k8s-manifests\prometheus\alertmanager-config.yaml"
    Write-Host ""
}

# --------------------------------------------------------
# Demo Application
# --------------------------------------------------------

$answer = Read-Host "Deploy demo application? (y/N)"

if ($answer -match "^[Yy]") {

    Log "Deploying demo-app..."

    kubectl apply -f `
        "$RootDir\k8s-manifests\demo-app\deployment.yaml"
}

# --------------------------------------------------------
# Wait for Pods
# --------------------------------------------------------

Write-Host ""
Log "Waiting for CAIRE pods..."
Start-Sleep 10

kubectl get pods -n $Namespace

Write-Host ""
Log "Deployment Complete"
Write-Host ""

Write-Host "Useful Commands:"
Write-Host ""
Write-Host "kubectl get pods -A"
Write-Host "kubectl get all -n caire"
Write-Host "kubectl logs -n caire -l app=caire-rca-engine -f"
Write-Host ""