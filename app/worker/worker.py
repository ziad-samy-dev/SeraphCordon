import io
import json
import logging
import os
import signal
import time
from datetime import datetime, timezone

import psycopg
import redis
from minio import Minio

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [WORKER] %(levelname)s %(message)s",
)
logger = logging.getLogger("seraphcordon-worker")

DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://seraph:seraphpass@postgres:5432/seraphdb"
)
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "minio:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin123")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "seraph-incidents")
POD_NAME = os.getenv("HOSTNAME", "local-worker")

running = True


def handle_signal(signum, _frame):
    global running
    logger.info("Received signal %s, finishing current job before exit...", signum)
    running = False


signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)


def wait_for_dependencies(r_client: redis.Redis, m_client: Minio) -> None:
    for attempt in range(1, 21):
        try:
            r_client.ping()
            with psycopg.connect(DATABASE_URL, connect_timeout=2) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1;")
            if not m_client.bucket_exists(MINIO_BUCKET):
                m_client.make_bucket(MINIO_BUCKET)
            logger.info("Worker connected to Redis, PostgreSQL, and MinIO.")
            return
        except Exception as exc:
            logger.warning("Waiting for dependencies (%d/20): %s", attempt, exc)
            time.sleep(2)
    raise RuntimeError("Worker failed to connect to dependencies")


def process_event(event: dict, m_client: Minio) -> None:
    incident_key = None
    if not event.get("is_up", True):
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_name = event["target_name"].replace("/", "_")
        incident_key = f"incidents/{safe_name}-{ts}.json"
        snapshot = {
            "platform": "SeraphCordon",
            "captured_by_worker": POD_NAME,
            "captured_at_utc": ts,
            "target_name": event["target_name"],
            "url": event["url"],
            "status_code": event["status_code"],
            "latency_ms": event["latency_ms"],
            "error_detail": event.get("error_detail") or "Non-2xx health response",
        }
        raw = json.dumps(snapshot, indent=2).encode("utf-8")
        m_client.put_object(
            MINIO_BUCKET,
            incident_key,
            io.BytesIO(raw),
            length=len(raw),
            content_type="application/json",
        )
        logger.info("Stored incident snapshot in MinIO: %s", incident_key)

    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO checks (target_name, url, status_code, latency_ms, is_up, incident_key)
                VALUES (%s, %s, %s, %s, %s, %s);
                """,
                (
                    event["target_name"],
                    event["url"],
                    int(event["status_code"]),
                    float(event["latency_ms"]),
                    bool(event["is_up"]),
                    incident_key,
                ),
            )
    logger.info(
        "Processed check: target=%s up=%s code=%s",
        event["target_name"],
        event["is_up"],
        event["status_code"],
    )


def main() -> None:
    r_client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    m_client = Minio(
        MINIO_ENDPOINT,
        access_key=MINIO_ACCESS_KEY,
        secret_key=MINIO_SECRET_KEY,
        secure=False,
    )
    wait_for_dependencies(r_client, m_client)

    while running:
        try:
            item = r_client.brpop("seraph:events", timeout=2)
            if item is None:
                continue
            _, raw_payload = item
            event = json.loads(raw_payload)
            process_event(event, m_client)
        except Exception as exc:
            logger.error("Worker error processing event: %s", exc)
            time.sleep(1)

    logger.info("Worker exited cleanly.")


if __name__ == "__main__":
    main()
