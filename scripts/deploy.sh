#!/usr/bin/env bash
set -euo pipefail

NAMESPACE="seraphcordon"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

log()  { echo -e "\033[1;36m[SeraphCordon]\033[0m $*"; }
fail() { echo -e "\033[1;31m[ERROR]\033[0m $*" >&2; exit 1; }
trap 'fail "Deployment interrupted at line $LINENO"' ERR

for cmd in docker kubectl minikube openssl; do
  command -v "$cmd" >/dev/null 2>&1 || fail "Missing required tool: $cmd"
done

if ! minikube status | grep -q "Running"; then
  log "Starting Minikube with Calico CNI..."
  minikube start --driver=docker --cni=calico --cpus=4 --memory=4096
  minikube addons enable ingress
  minikube addons enable metrics-server
fi

log "Building local Docker images..."
docker build -t seraphcordon/gateway:1.0.0  "$ROOT_DIR/app/gateway"
docker build -t seraphcordon/worker:1.0.0   "$ROOT_DIR/app/worker"
docker build -t seraphcordon/prober:1.0.0   "$ROOT_DIR/app/prober"
docker build -t seraphcordon/frontend:1.0.0 "$ROOT_DIR/app/frontend"

log "Loading images into Minikube..."
for img in seraphcordon/gateway:1.0.0 seraphcordon/worker:1.0.0 seraphcordon/prober:1.0.0 seraphcordon/frontend:1.0.0; do
  minikube image load "$img"
done

mkdir -p "$ROOT_DIR/certs"
if [[ ! -f "$ROOT_DIR/certs/tls.crt" ]]; then
  log "Generating self-signed TLS certificate for seraphcordon.local..."
  openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
    -keyout "$ROOT_DIR/certs/tls.key" -out "$ROOT_DIR/certs/tls.crt" \
    -subj "/CN=seraphcordon.local/O=SeraphCordon" \
    -addext "subjectAltName=DNS:seraphcordon.local" >/dev/null 2>&1
fi

log "Applying Kubernetes namespace and TLS secret..."
kubectl apply -f "$ROOT_DIR/k8s/00-namespace.yaml"
kubectl create secret tls seraphcordon-tls \
  --cert="$ROOT_DIR/certs/tls.crt" --key="$ROOT_DIR/certs/tls.key" \
  -n "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f -

log "Applying all Kubernetes manifests..."
kubectl apply -f "$ROOT_DIR/k8s/"

log "Waiting for stateful and stateless workloads..."
kubectl rollout status statefulset/postgres -n "$NAMESPACE" --timeout=120s
kubectl rollout status statefulset/minio    -n "$NAMESPACE" --timeout=120s
kubectl rollout status deployment/redis     -n "$NAMESPACE" --timeout=120s
kubectl rollout status deployment/gateway   -n "$NAMESPACE" --timeout=120s
kubectl rollout status deployment/worker    -n "$NAMESPACE" --timeout=120s
kubectl rollout status deployment/frontend  -n "$NAMESPACE" --timeout=120s

MINIKUBE_IP=$(minikube ip)
log "Deployment complete! Access SeraphCordon at https://seraphcordon.local (Minikube IP: $MINIKUBE_IP)"
