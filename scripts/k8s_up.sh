#!/usr/bin/env bash
# Bring up the local Kubernetes demo: kind cluster, the API image, the app, metrics-server (for the
# HPA) and Chaos Mesh. Needs docker (Docker Desktop or colima), kind, kubectl and helm.
#   scripts/k8s_up.sh          # create or update everything
#   scripts/k8s_down.sh        # delete the cluster
# The API key is generated here and stored ONLY in the cluster Secret (never in a file).
set -euo pipefail

CLUSTER="${CLUSTER:-vendorguard}"
IMAGE="${IMAGE:-vendorguard-ai:k8s}"
METRICS_SERVER_CHART_VERSION="${METRICS_SERVER_CHART_VERSION:-3.14.0}"
CHAOS_MESH_CHART_VERSION="${CHAOS_MESH_CHART_VERSION:-2.8.9}"
cd "$(dirname "$0")/.."

kind get clusters | grep -qx "$CLUSTER" || kind create cluster --name "$CLUSTER" --config deploy/k8s/kind-config.yaml
kubectl config use-context "kind-$CLUSTER" >/dev/null

docker build -t "$IMAGE" .
kind load docker-image "$IMAGE" --name "$CLUSTER"

kubectl apply -f deploy/k8s/base/namespace.yaml
if ! kubectl -n vendorguard get secret vendorguard-secrets >/dev/null 2>&1; then
  # The key goes through a pipe, never on a command line (a command line is visible in `ps`).
  python3 -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(32))' |
    kubectl -n vendorguard create secret generic vendorguard-secrets \
      --from-file=VG_API__AUTH_KEY=/dev/stdin
fi

helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/ >/dev/null
helm repo add chaos-mesh https://charts.chaos-mesh.org >/dev/null
helm repo update >/dev/null
helm upgrade --install metrics-server metrics-server/metrics-server -n kube-system \
  --version "$METRICS_SERVER_CHART_VERSION" --set 'args={--kubelet-insecure-tls}' --wait
helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh -n chaos-mesh --create-namespace \
  --version "$CHAOS_MESH_CHART_VERSION" \
  --set chaosDaemon.runtime=containerd --set chaosDaemon.socketPath=/run/containerd/containerd.sock \
  --wait

kubectl apply -k deploy/k8s/overlays/kind
kubectl -n vendorguard rollout status deploy/vendorguard-api --timeout=300s
kubectl -n vendorguard rollout status deploy/otel-collector --timeout=120s
echo "API: http://127.0.0.1:8080  (health: /health, ready: /ready)"
echo "Key: kubectl -n vendorguard get secret vendorguard-secrets -o jsonpath='{.data.VG_API__AUTH_KEY}' | base64 -d"
