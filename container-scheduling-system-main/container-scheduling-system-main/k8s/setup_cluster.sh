#!/usr/bin/env bash
# Linux/WSL2 equivalent of k8s/setup_cluster.ps1
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KIND_NODE_IMAGE="mirror.gcr.io/kindest/node:v1.32.2"
IMAGE_NAME="placement-workload:v1"
NAMESPACE="placement-workloads"

echo "==> 1. Building workload Docker image ($IMAGE_NAME)..."
docker build -t "$IMAGE_NAME" "$REPO_ROOT/docker"

echo "==> 2. Creating kind cluster (1 control-plane + 3 workers, image=$KIND_NODE_IMAGE)..."
if kind get clusters | grep -qx "kind"; then
  echo "    Cluster 'kind' already exists; reusing it."
else
  kind create cluster --config "$REPO_ROOT/k8s/kind-config.yaml" --image "$KIND_NODE_IMAGE" --wait 120s
fi

echo "==> 3. Loading $IMAGE_NAME into kind cluster..."
kind load docker-image "$IMAGE_NAME" --name kind

echo "==> 4. Installing metrics-server with --kubelet-insecure-tls..."
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
kubectl -n kube-system patch deployment metrics-server --type=json --patch-file "$REPO_ROOT/k8s/metrics-server-patch.json"

echo "==> 5. Waiting for metrics-server rollout..."
kubectl -n kube-system rollout status deployment/metrics-server --timeout=180s

echo "==> 6. Creating namespace '$NAMESPACE'..."
kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f -

echo "==> 7. Waiting for kubectl top nodes..."
for _ in $(seq 1 24); do
  if kubectl top nodes 2>/dev/null; then
    break
  fi
  sleep 5
done
kubectl get nodes -o wide
