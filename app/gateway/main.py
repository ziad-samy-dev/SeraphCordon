import hashlib
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Optional

import psycopg
import redis
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from minio import Minio
from pydantic import BaseModel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [GATEWAY] %(levelname)s %(message)s",
)
logger = logging.getLogger("seraphcordon-gateway")

POD_NAME = os.getenv("HOSTNAME", "local-gateway")
DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://seraph:seraphpass@postgres:5432/seraphdb"
)
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "minio:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin123")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "seraph-incidents")
SIGNING_SECRET = os.getenv("SIGNING_SECRET", "dev-signing-secret-change-in-k8s")
RATE_LIMIT_MAX = int(os.getenv("RATE_LIMIT_MAX", "30"))
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "60"))
SIGNED_URL_TTL = int(os.getenv("SIGNED_URL_TTL", "300"))

redis_client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
minio_client = Minio(
    MINIO_ENDPOINT,
    access_key=MINIO_ACCESS_KEY,
    secret_key=MINIO_SECRET_KEY,
    secure=False,
)


def init_db_and_storage() -> None:
    for attempt in range(1, 16):
        try:
            with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS targets (
                            id SERIAL PRIMARY KEY,
                            name TEXT UNIQUE NOT NULL,
                            url TEXT NOT NULL,
                            created_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        CREATE TABLE IF NOT EXISTS checks (
                            id SERIAL PRIMARY KEY,
                            target_name TEXT NOT NULL,
                            url TEXT NOT NULL,
                            status_code INT NOT NULL,
                            latency_ms DOUBLE PRECISION NOT NULL,
                            is_up BOOLEAN NOT NULL,
                            incident_key TEXT,
                            checked_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        CREATE TABLE IF NOT EXISTS audit_logs (
                            id SERIAL PRIMARY KEY,
                            incident_key TEXT NOT NULL,
                            requester_ip TEXT NOT NULL,
                            action TEXT NOT NULL,
                            created_at TIMESTAMPTZ DEFAULT NOW()
                        );
                        """
                    )
                    cur.execute("SELECT COUNT(*) FROM targets;")
                    if cur.fetchone()[0] == 0:
                        cur.executemany(
                            "INSERT INTO targets (name, url) VALUES (%s, %s) ON CONFLICT DO NOTHING;",
                            [
                                ("gateway-health", "http://gateway:8000/healthz"),
                                ("frontend-ui", "http://frontend:8080/healthz"),
                                ("simulated-outage", "http://gateway:8000/api/mock-unhealthy"),
                            ],
                        )
            if not minio_client.bucket_exists(MINIO_BUCKET):
                minio_client.make_bucket(MINIO_BUCKET)
            logger.info("PostgreSQL & MinIO initialized successfully.")
            return
        except Exception as exc:
            logger.warning("Init attempt %d/15 failed: %s", attempt, exc)
            time.sleep(2)
    raise RuntimeError("Failed to initialize PostgreSQL / MinIO")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db_and_storage()
    yield
    logger.info("Gateway shutting down gracefully...")


app = FastAPI(title="SeraphCordon Gateway API", version="1.0.0", lifespan=lifespan)


class TargetIn(BaseModel):
    name: str
    url: str


class CheckEventIn(BaseModel):
    target_name: str
    url: str
    status_code: int
    latency_ms: float
    is_up: bool
    error_detail: Optional[str] = None


def sign_download(key: str, expires: int) -> str:
    payload = f"{key}:{expires}".encode("utf-8")
    return hmac.new(SIGNING_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()


@app.middleware("http")
async def distributed_rate_limiter(request: Request, call_next):
    path = request.url.path
    if path in ("/healthz", "/readyz"):
        response = await call_next(request)
        response.headers["X-Pod-Name"] = POD_NAME
        return response

    client_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if not client_ip:
        client_ip = request.client.host if request.client else "unknown"

    window_bucket = int(time.time() // RATE_LIMIT_WINDOW)
    rate_key = f"ratelimit:{client_ip}:{window_bucket}"

    try:
        current = redis_client.incr(rate_key)
        if current == 1:
            redis_client.expire(rate_key, RATE_LIMIT_WINDOW + 5)
        remaining = max(0, RATE_LIMIT_MAX - current)
        if current > RATE_LIMIT_MAX:
            return JSONResponse(
                status_code=429,
                content={
                    "error": "Rate limit exceeded (SeraphCordon Shield)",
                    "limit": RATE_LIMIT_MAX,
                    "window_seconds": RATE_LIMIT_WINDOW,
                    "pod": POD_NAME,
                },
                headers={
                    "X-RateLimit-Limit": str(RATE_LIMIT_MAX),
                    "X-RateLimit-Remaining": "0",
                    "X-Pod-Name": POD_NAME,
                },
            )
    except Exception as exc:
        logger.error("Redis rate limiter error: %s", exc)
        remaining = RATE_LIMIT_MAX

    response = await call_next(request)
    response.headers["X-RateLimit-Limit"] = str(RATE_LIMIT_MAX)
    response.headers["X-RateLimit-Remaining"] = str(remaining)
    response.headers["X-Pod-Name"] = POD_NAME
    return response


@app.get("/healthz")
def liveness():
    return {"status": "alive", "service": "gateway", "pod": POD_NAME}


@app.get("/readyz")
def readiness():
    try:
        redis_client.ping()
        with psycopg.connect(DATABASE_URL, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
        return {"status": "ready", "pod": POD_NAME}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Dependency not ready: {exc}")


@app.get("/api/info")
def info():
    return {
        "platform": "SeraphCordon",
        "pod": POD_NAME,
        "rate_limit": f"{RATE_LIMIT_MAX} req / {RATE_LIMIT_WINDOW}s",
        "queue_depth": redis_client.llen("seraph:events"),
    }


@app.get("/api/mock-unhealthy")
def mock_unhealthy():
    raise HTTPException(status_code=503, detail="Simulated downstream failure for incident testing")


@app.get("/api/targets")
def list_targets():
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, url, created_at FROM targets ORDER BY id;")
            rows = cur.fetchall()
    return [
        {"id": r[0], "name": r[1], "url": r[2], "created_at": r[3].isoformat()}
        for r in rows
    ]


@app.post("/api/targets", status_code=201)
def create_target(target: TargetIn):
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO targets (name, url) VALUES (%s, %s) ON CONFLICT (name) DO UPDATE SET url = EXCLUDED.url RETURNING id;",
                (target.name, target.url),
            )
            tid = cur.fetchone()[0]
    return {"id": tid, "name": target.name, "url": target.url}


@app.post("/api/events", status_code=202)
def ingest_event(event: CheckEventIn):
    payload = event.model_dump()
    payload["ingested_at"] = time.time()
    redis_client.lpush("seraph:events", json.dumps(payload))
    return {"status": "queued", "target": event.target_name, "pod": POD_NAME}


@app.get("/api/checks")
def list_checks(limit: int = Query(default=25, ge=1, le=100)):
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, target_name, url, status_code, latency_ms, is_up, incident_key, checked_at
                FROM checks ORDER BY id DESC LIMIT %s;
                """,
                (limit,),
            )
            rows = cur.fetchall()
    return [
        {
            "id": r[0],
            "target_name": r[1],
            "url": r[2],
            "status_code": r[3],
            "latency_ms": round(r[4], 2),
            "is_up": r[5],
            "incident_key": r[6],
            "checked_at": r[7].isoformat(),
        }
        for r in rows
    ]


@app.get("/api/vault/sign")
def get_signed_url(key: str):
    expires = int(time.time()) + SIGNED_URL_TTL
    sig = sign_download(key, expires)
    return {
        "incident_key": key,
        "expires_at": expires,
        "ttl_seconds": SIGNED_URL_TTL,
        "download_url": f"/api/vault/download?key={key}&expires={expires}&sig={sig}",
    }


@app.get("/api/vault/download")
def download_incident(request: Request, key: str, expires: int, sig: str):
    if int(time.time()) > expires:
        raise HTTPException(status_code=403, detail="Signed link has expired")

    expected = sign_download(key, expires)
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=403, detail="Invalid cryptographic signature")

    client_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if not client_ip:
        client_ip = request.client.host if request.client else "unknown"

    try:
        obj = minio_client.get_object(MINIO_BUCKET, key)
        data = obj.read()
        obj.close()
        obj.release_conn()
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Incident snapshot not found: {exc}")

    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO audit_logs (incident_key, requester_ip, action) VALUES (%s, %s, %s);",
                (key, client_ip, "DOWNLOAD_SNAPSHOT"),
            )

    return Response(
        content=data,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{os.path.basename(key)}"'},
    )


@app.get("/api/audit")
def list_audit_logs(limit: int = Query(default=20, ge=1, le=100)):
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, incident_key, requester_ip, action, created_at FROM audit_logs ORDER BY id DESC LIMIT %s;",
                (limit,),
            )
            rows = cur.fetchall()
    return [
        {
            "id": r[0],
            "incident_key": r[1],
            "requester_ip": r[2],
            "action": r[3],
            "created_at": r[4].isoformat(),
        }
        for r in rows
    ]
