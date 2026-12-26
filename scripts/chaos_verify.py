#!/usr/bin/env python3
import json
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE_URL = "https://seraphcordon.local/api/info"
SSL_CTX = ssl._create_unverified_context()


def fetch_info():
    req = urllib.request.Request(BASE_URL, method="GET")
    try:
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=4) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body.get("pod", "unknown")
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get("X-Pod-Name", "unknown")
    except Exception as exc:
        return 0, str(exc)


def test_load_balancing():
    print("\n=== [1/3] Multi-Pod Load Balancing Test ===")
    pods_seen = set()
    for _ in range(8):
        code, pod = fetch_info()
        if code == 200:
            pods_seen.add(pod)
        time.sleep(0.15)
    print(f"Gateway pods that served traffic ({len(pods_seen)}): {sorted(pods_seen)}")


def test_zero_downtime_rollout():
    print("\n=== [2/3] Zero-Downtime Rolling Update Test ===")
    subprocess.run(
        ["kubectl", "rollout", "restart", "deployment/gateway", "-n", "seraphcordon"],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    print("Triggered rolling restart on deployment/gateway... polling /api/info continuously:")
    ok = 0
    errors = 0
    pods_during_rollout = set()

    for _ in range(18):
        code, pod = fetch_info()
        if code == 200:
            ok += 1
            pods_during_rollout.add(pod)
        elif code != 429:
            errors += 1
        time.sleep(1.0)

    subprocess.run(
        ["kubectl", "rollout", "status", "deployment/gateway", "-n", "seraphcordon", "--timeout=90s"],
        check=True,
    )
    print(f"Rollout complete -> Successful (200): {ok}, 5xx/Dropped: {errors}, Pods seen: {sorted(pods_during_rollout)}")


def test_distributed_rate_limit():
    print("\n=== [3/3] Distributed Rate Limiter Shield Test (Redis) ===")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: fetch_info(), range(35)))

    allowed = sum(1 for code, _ in results if code == 200)
    blocked = sum(1 for code, _ in results if code == 429)
    pods = sorted({pod for _, pod in results if pod})
    print(f"Sent 35 rapid requests -> Allowed (200): {allowed}, Shield Blocked (429): {blocked}")
    print(f"Enforcement handled across pods: {pods}")
    if blocked == 0:
        print("WARN: No 429 responses triggered (try running again if window just reset).")


def main():
    test_load_balancing()
    test_zero_downtime_rollout()
    test_distributed_rate_limit()
    print("\nAll SeraphCordon verification checks finished!")


if __name__ == "__main__":
    main()
