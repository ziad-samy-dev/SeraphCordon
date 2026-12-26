# SeraphCordon

**Zero-Trust, Rate-Limited Cloud-Native Telemetry & Incident Vault on Kubernetes**

SeraphCordon is an end-to-end cloud-native platform that continuously monitors service endpoints, protects APIs with a **Redis-backed distributed rate limiter**, processes telemetry asynchronously via a **queue/worker architecture**, stores forensic incident snapshots in **S3-compatible object storage (MinIO)**, and serves them exclusively through **HMAC-signed temporary URLs** with a **PostgreSQL audit trail** — all isolated inside Kubernetes using **Calico Zero-Trust NetworkPolicies**.

---

## Architecture

~~~mermaid
flowchart LR
    User[Client / Engineer] -->|HTTPS TLS| Ingress[Nginx Ingress Controller]
    Ingress -->|/| Frontend[Frontend Dashboard Nginx :8080]
    Ingress -->|/api/*| Gateway[FastAPI Gateway x2+ HPA :8000]

    CronProbe[K8s CronJob: Synthetic Prober] -->|POST /api/events| Gateway
    Gateway -->|Rate Limit + Queue| Redis[(Redis :6379)]
    Gateway -->|Read/Audit| PG[(PostgreSQL StatefulSet :5432)]
    Gateway -->|Stream Snapshot| MinIO[(MinIO S3 StatefulSet :9000)]

    Redis -->|BRPOP| Worker[Async Python Worker]
    Worker -->|Store Metrics| PG
    Worker -->|Upload Incident JSON| MinIO

    CronClean[K8s CronJob: Retention Cleaner] -->|Prune >24h| PG
~~~

---

## Core Engineering Highlights

- **Distributed Rate Limiting & Multi-Pod Load Balancing:** Redis atomic time-bucket counters enforce a cluster-wide `30 req / 60s` limit across horizontally scaled Gateway pods (`X-Pod-Name`, `429 Too Many Requests`).
- **Event-Driven Async Processing:** The Gateway decouples ingestion from database/storage writes using a Redis queue (`LPUSH` / `BRPOP`) and a graceful `SIGTERM`-aware Python worker.
- **S3 Incident Vault & Audit Trail:** Failed health checks generate diagnostic JSON snapshots stored in a persistent **MinIO StatefulSet** (`PVC`), accessible only via **HMAC-SHA256 time-limited (5m TTL)** proxy links logged in PostgreSQL.
- **Zero-Trust Networking (Calico CNI):** `default-deny-all` ingress/egress policy in the `seraphcordon` namespace with explicit least-privilege allowlists (e.g., compromised frontend pods are blocked at L3/L4 from reaching PostgreSQL, Redis, or MinIO).
- **Zero-Downtime Rolling Updates:** `maxUnavailable: 0`, `readinessProbe`, and a `preStop: sleep 5` lifecycle hook eliminate connection drops during live `kubectl rollout restart` (verified `0` dropped requests).
- **Container Hardening:** Multi-stage Python builds (`python:3.12-slim-bookworm`), `nginxinc/nginx-unprivileged`, non-root UIDs (`10001` / `101`), pinned tags, and `.dockerignore`.
- **12-Factor App & Cloud Parity:** Identical service DNS names across `docker-compose.yml` (local dev) and Kubernetes (`ConfigMap` + `Secret` + `StatefulSet`).

---

## Cloud Architecture Mapping

| Local / Kubernetes Component | AWS Equivalent | Huawei Cloud Equivalent |
| :--- | :--- | :--- |
| Minikube + Calico CNI | Amazon EKS | Cloud Container Engine (CCE) |
| Nginx Ingress + TLS Secret | AWS ALB + ACM | ELB + SSL Certificate Manager |
| MinIO StatefulSet (S3 API) | Amazon S3 | Object Storage Service (OBS) |
| PostgreSQL StatefulSet + PVC | Amazon RDS + EBS | RDS for PostgreSQL + EVS |
| Redis Deployment | Amazon ElastiCache | Distributed Cache Service (DCS) |
| K8s Secrets | AWS Secrets Manager / KMS | DEW / KMS |

---

## Project Structure

~~~text
SeraphCordon/
├── app/
│   ├── gateway/          # FastAPI Gateway (Rate Limit, HMAC Vault, Probes) + Multi-stage Dockerfile
│   ├── worker/           # Async Redis Consumer + MinIO/PostgreSQL Writer + SIGTERM Handler
│   ├── prober/           # Synthetic Endpoint Prober (Loop in Compose / CronJob in K8s)
│   └── frontend/         # Dark-mode SRE Dashboard + Unprivileged Nginx Config
├── k8s/
│   ├── 00-namespace.yaml
│   ├── 01-config-secrets.yaml
│   ├── 02-postgres-statefulset.yaml
│   ├── 03-redis.yaml
│   ├── 04-minio-statefulset.yaml
│   ├── 05-gateway-deployment.yaml
│   ├── 06-worker-deployment.yaml
│   ├── 07-frontend-deployment.yaml
│   ├── 08-ingress-tls.yaml
│   ├── 09-network-policies.yaml
│   ├── 10-cronjobs.yaml
│   └── 11-hpa.yaml
├── scripts/
│   ├── deploy.sh         # Automated end-to-end Minikube + TLS + K8s rollout
│   ├── test-isolation.sh # Calico Zero-Trust penetration/isolation verification
│   ├── chaos_verify.py   # Load balancing, zero-downtime rollout & rate-limit test suite
│   └── cleanup.sh        # Clean namespace teardown
├── docker-compose.yml
└── .env.example
~~~

---

## Quick Start

### Option 1: Docker Compose (Local Dev)
~~~bash
cp .env.example .env
docker compose up -d --build
# Open http://localhost:8080
~~~

### Option 2: Kubernetes (Minikube with Calico CNI)
~~~bash
chmod +x scripts/*.sh scripts/*.py
./scripts/deploy.sh

# Map local Ingress domain
echo "$(minikube ip) seraphcordon.local" | sudo tee -a /etc/hosts
# Open https://seraphcordon.local
~~~

---

## Verified Resilience & Security Tests

### 1. Zero-Trust NetworkPolicy Isolation (`./scripts/test-isolation.sh`)
~~~text
Simulating compromised Frontend pod (label: app=frontend)...
[TEST 1] Frontend -> Gateway:8000 (SHOULD ALLOW): ALLOWED (OK)
[TEST 2] Frontend -> PostgreSQL:5432 (SHOULD BLOCK): BLOCKED BY CALICO (OK)
[TEST 3] Frontend -> Redis:6379 (SHOULD BLOCK): BLOCKED BY CALICO (OK)
[TEST 4] Frontend -> MinIO:9000 (SHOULD BLOCK): BLOCKED BY CALICO (OK)
~~~

### 2. Zero-Downtime Rolling Update & Rate Limiting (`python3 scripts/chaos_verify.py`)
~~~text
=== [1/3] Multi-Pod Load Balancing Test ===
Gateway pods that served traffic (2): ['gateway-58d76fdbdf-r27fz', 'gateway-58d76fdbdf-rlwsz']

=== [2/3] Zero-Downtime Rolling Update Test ===
deployment "gateway" successfully rolled out
Rollout complete -> Successful (200): 13, 5xx/Dropped: 0

=== [3/3] Distributed Rate Limiter Shield Test (Redis) ===
Sent 35 rapid requests -> Shield Blocked (429): 35
Enforcement handled across pods: ['gateway-7f6d6cf68f-2hmfz', 'gateway-7f6d6cf68f-mczmx']
~~~

---

## Phase 2 Roadmap (Upcoming)
- [ ] CI/CD Pipeline with **GitHub Actions** + **ArgoCD** (GitOps)
- [ ] Infrastructure Provisioning with **Terraform** (AWS / Huawei Cloud)
- [ ] Configuration Management with **Ansible**
- [ ] Full Observability Stack with **Prometheus & Grafana**
