import logging
import os
import signal
import sys
import time

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [PROBER] %(levelname)s %(message)s",
)
logger = logging.getLogger("seraphcordon-prober")

GATEWAY_URL = os.getenv("GATEWAY_URL", "http://gateway:8000").rstrip("/")
PROBER_ONCE = os.getenv("PROBER_ONCE", "false").lower() == "true"
PROBE_INTERVAL = int(os.getenv("PROBE_INTERVAL", "20"))
PROBE_TIMEOUT = int(os.getenv("PROBE_TIMEOUT", "4"))

running = True


def handle_signal(signum, _frame):
    global running
    logger.info("Received signal %s, stopping prober...", signum)
    running = False


signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)


def fetch_targets():
    for attempt in range(1, 11):
        try:
            resp = requests.get(f"{GATEWAY_URL}/api/targets", timeout=5)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            logger.warning("Waiting for gateway (%d/10): %s", attempt, exc)
            if PROBER_ONCE and attempt >= 3:
                raise
            time.sleep(2)
    return []


def run_probe_cycle():
    targets = fetch_targets()
    if not targets:
        logger.info("No targets configured.")
        return

    for t in targets:
        name = t["name"]
        url = t["url"]
        start = time.perf_counter()
        status_code = 0
        is_up = False
        error_detail = None

        try:
            r = requests.get(url, timeout=PROBE_TIMEOUT)
            status_code = r.status_code
            is_up = 200 <= status_code < 400
            if not is_up:
                error_detail = f"Unexpected HTTP status {status_code}"
        except requests.RequestException as exc:
            error_detail = str(exc)

        latency_ms = (time.perf_counter() - start) * 1000.0
        payload = {
            "target_name": name,
            "url": url,
            "status_code": status_code,
            "latency_ms": round(latency_ms, 2),
            "is_up": is_up,
            "error_detail": error_detail,
        }

        try:
            ev = requests.post(f"{GATEWAY_URL}/api/events", json=payload, timeout=5)
            logger.info(
                "Probed %s -> status=%s up=%s latency=%.1fms (gateway=%s)",
                name,
                status_code,
                is_up,
                latency_ms,
                ev.status_code,
            )
        except requests.RequestException as exc:
            logger.error("Failed to send event for %s: %s", name, exc)


def main():
    logger.info("SeraphCordon Prober started (once=%s, interval=%ss)", PROBER_ONCE, PROBE_INTERVAL)
    if PROBER_ONCE:
        run_probe_cycle()
        sys.exit(0)

    while running:
        try:
            run_probe_cycle()
        except Exception as exc:
            logger.error("Probe cycle error: %s", exc)

        for _ in range(PROBE_INTERVAL):
            if not running:
                break
            time.sleep(1)

    logger.info("Prober exited cleanly.")


if __name__ == "__main__":
    main()
