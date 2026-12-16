<#
.SYNOPSIS
    Create the 1-control-plane + 3-worker kind cluster, load the workload Docker
    image, install metrics-server with --kubelet-insecure-tls, and verify readiness.
#>
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$KindConfig = Join-Path $PSScriptRoot "kind-config.yaml"
$KindNodeImage = "mirror.gcr.io/kindest/node:v1.32.2"
$ImageName = "placement-workload:v1"
$Namespace = "placement-workloads"

Write-Host "==> 1. Ensuring workload Docker image ($ImageName) is built..."
docker build -t $ImageName (Join-Path $RepoRoot "docker")

Write-Host "==> 2. Creating kind cluster (1 control-plane + 3 workers, image=$KindNodeImage)..."
$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$existing = (kind get clusters 2>$null)
$ErrorActionPreference = $prevPref
if ($existing -contains "kind") {
    Write-Host "    Cluster 'kind' already exists; reusing it."
} else {
    kind create cluster --config $KindConfig --image $KindNodeImage --wait 120s
    if ($LASTEXITCODE -ne 0) { throw "kind create cluster failed" }
}

Write-Host "==> 3. Loading $ImageName into kind cluster nodes..."
kind load docker-image $ImageName --name kind

Write-Host "==> 4. Installing metrics-server with --kubelet-insecure-tls..."
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml

# Patch metrics-server for kind (self-signed kubelet certs + faster 15s metric resolution)
$PatchFile = Join-Path $PSScriptRoot "metrics-server-patch.json"
kubectl -n kube-system patch deployment metrics-server --type=json --patch-file $PatchFile

Write-Host "==> 5. Waiting for metrics-server rollout..."
kubectl -n kube-system rollout status deployment/metrics-server --timeout=180s

Write-Host "==> 6. Creating workload namespace '$Namespace'..."
kubectl create namespace $Namespace --dry-run=client -o yaml | kubectl apply -f -

Write-Host "==> 7. Waiting for kubectl top nodes to report metrics..."
$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
for ($i = 0; $i -lt 30; $i++) {
    $out = kubectl top nodes 2>$null
    if ($LASTEXITCODE -eq 0 -and $out) {
        Write-Host $out
        break
    }
    Start-Sleep -Seconds 5
}
$ErrorActionPreference = $prevPref

Write-Host "==> Cluster ready! Nodes:"
kubectl get nodes -o wide
