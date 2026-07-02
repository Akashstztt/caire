# CAIRE Crash Simulation Suite (Windows PowerShell)
# =====================================================
# Equivalent of tests/simulate_crashes.sh for Windows users.
#
# Usage:
#   .\tests\simulate_crashes.ps1 oom
#   .\tests\simulate_crashes.ps1 crashloop
#   .\tests\simulate_crashes.ps1 bad-image
#   .\tests\simulate_crashes.ps1 random-delete
#   .\tests\simulate_crashes.ps1 all

param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("oom", "crashloop", "bad-image", "random-delete", "all")]
    [string]$Scenario
)

$ErrorActionPreference = "Stop"

# See scripts/deploy.ps1 for why this is needed: PS 7.3+ turns native-command
# stderr output into a terminating error under $ErrorActionPreference="Stop",
# which breaks the `... 2>$null` calls below (the simulated crash legitimately
# prints to stderr as the pod dies mid-request -- that's expected, not fatal).
if (Test-Path variable:global:PSNativeCommandUseErrorActionPreference) {
    $PSNativeCommandUseErrorActionPreference = $false
}
$Namespace = if ($env:CAIRE_DEMO_NAMESPACE) { $env:CAIRE_DEMO_NAMESPACE } else { "default" }
$Deployment = "demo-app"

function Log($msg) {
    Write-Host "[simulate] $msg"
}

function Wait-ForPodReady {
    Log "Waiting for $Deployment to report Ready..."
    kubectl rollout status "deployment/$Deployment" -n $Namespace --timeout=120s
}

function Get-PodName {
    return (kubectl get pods -n $Namespace -l app=$Deployment -o jsonpath='{.items[0].metadata.name}')
}

function Invoke-ExpectedCrashRequest($pod, $path) {
    # The pod is expected to die mid-request here (that's the whole point
    # of the simulation), so kubectl exec will report a broken connection
    # (e.g. "http2: client connection lost" or a Python traceback relayed
    # from inside the container). That is success, not failure -- swallow
    # it instead of surfacing a NativeCommandError.
    try {
        kubectl exec -n $Namespace $pod -- python -c "import requests; requests.post('http://localhost:5000$path', timeout=2)" 2>&1 | Out-Null
    }
    catch {
        # Expected: connection was lost because the pod crashed on purpose.
    }
}

function Simulate-Oom {
    Log "=== Simulating OOMKilled ==="
    Wait-ForPodReady
    $pod = Get-PodName
    Log "Target pod: $pod"
    Log "Calling /simulate/oom to allocate memory until the cgroup limit kills it..."
    Invoke-ExpectedCrashRequest -pod $pod -path "/simulate/oom"
    Log "Memory allocation triggered. Watch: kubectl get pods -n $Namespace -w"
    Log "Expect: pod restarts with reason=OOMKilled within ~5-15s depending on alloc rate."
}

function Simulate-Crashloop {
    Log "=== Simulating CrashLoopBackOff ==="
    Wait-ForPodReady
    $pod = Get-PodName
    Log "Target pod: $pod"
    Log "Calling /simulate/crash to exit(1) immediately..."
    Invoke-ExpectedCrashRequest -pod $pod -path "/simulate/crash"
    Log "Pod will exit(1) and Kubernetes will begin backing off restarts."
    Log "Expect: reason=CrashLoopBackOff after 2-3 restart attempts."
}

function Simulate-BadImage {
    Log "=== Simulating ImagePullBackOff (invalid image deployment) ==="
    Log "Patching $Deployment with a deliberately nonexistent image tag..."
    kubectl set image "deployment/$Deployment" app="caire-demo-app:this-tag-does-not-exist" -n $Namespace
    Log "Expect: new pod stuck in ImagePullBackOff / ErrImagePull."
    Log "CAIRE should detect this and roll back to the last good image automatically."
}

function Simulate-RandomDelete {
    Log "=== Simulating random pod deletion (kubectl delete pod) ==="
    Wait-ForPodReady
    $pod = Get-PodName
    Log "Deleting pod: $pod"
    kubectl delete pod $pod -n $Namespace
    Log "Kubernetes will reschedule a replacement pod via the ReplicaSet."
    Log "This is a control case -- CAIRE should NOT over-react to a normal restart."
}

switch ($Scenario) {
    "oom"           { Simulate-Oom }
    "crashloop"     { Simulate-Crashloop }
    "bad-image"     { Simulate-BadImage }
    "random-delete" { Simulate-RandomDelete }
    "all" {
        Simulate-Oom
        Start-Sleep -Seconds 20
        Simulate-Crashloop
        Start-Sleep -Seconds 20
        Simulate-BadImage
        Start-Sleep -Seconds 20
        Simulate-RandomDelete
    }
}
