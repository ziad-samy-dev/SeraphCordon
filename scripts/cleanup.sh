#!/usr/bin/env bash
set -euo pipefail

echo "Deleting SeraphCordon Kubernetes namespace and all resources..."
kubectl delete namespace seraphcordon --ignore-not-found
echo "Cleanup complete."
