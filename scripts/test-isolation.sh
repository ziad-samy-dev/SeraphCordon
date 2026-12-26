#!/usr/bin/env bash
set -euo pipefail

NAMESPACE="seraphcordon"
echo "=== Zero-Trust NetworkPolicy Verification (Calico) ==="
echo "Simulating compromised Frontend pod (label: app=frontend)..."

kubectl run zero-trust-probe \
  --rm -i --restart=Never \
  -n "$NAMESPACE" \
  --image=busybox:1.36 \
  --image-pull-policy=IfNotPresent \
  --labels="app=frontend" \
  -- sh -c '
    echo -n "[TEST 1] Frontend -> Gateway:8000 (SHOULD ALLOW): "
    nc -zw 3 gateway 8000 && echo "ALLOWED (OK)" || echo "BLOCKED (FAIL)"

    echo -n "[TEST 2] Frontend -> PostgreSQL:5432 (SHOULD BLOCK): "
    nc -zw 3 postgres 5432 && echo "ALLOWED (FAIL)" || echo "BLOCKED BY CALICO (OK)"

    echo -n "[TEST 3] Frontend -> Redis:6379 (SHOULD BLOCK): "
    nc -zw 3 redis 6379 && echo "ALLOWED (FAIL)" || echo "BLOCKED BY CALICO (OK)"

    echo -n "[TEST 4] Frontend -> MinIO:9000 (SHOULD BLOCK): "
    nc -zw 3 minio 9000 && echo "ALLOWED (FAIL)" || echo "BLOCKED BY CALICO (OK)"
  '
