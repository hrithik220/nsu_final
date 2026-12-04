"""Load test for the NeuraFlow prioritisation API.

Default profile (as specified for the competition):
  * 20 concurrent users
  * 30 second duration
  * Reports: total requests, error count and rate, latency p50 / p95 / p99,
    and the throughput achieved.

The load is applied to the meaningful path: GET /api/queue, which is the
operator prioritisation endpoint (it runs all four intelligence roles, the
fusion policy and the ranking).

Usage:
    python scripts/loadtest.py
    python scripts/loadtest.py --url http://127.0.0.1:8077 --concurrency 20 --duration 30
    python scripts/loadtest.py --path /api/queue --duration 60 --json-out var/loadtest.json

Exit code is 0 when the run completed (errors are reported, not fatal), and 1
if the target was unreachable at all.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx


@dataclass
class Result:
    latencies: list[float] = field(default_factory=list)
    statuses: dict[int, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, latency: float, status: int | None, error: str | None) -> None:
        with self.lock:
            self.latencies.append(latency)
            if status is not None:
                self.statuses[status] = self.statuses.get(status, 0) + 1
            if error:
                self.errors.append(error)


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile (stable for small samples)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def worker(client: httpx.Client, url: str, result: Result, stop: threading.Event) -> None:
    while not stop.is_set():
        start = time.perf_counter()
        status = None
        error = None
        try:
            r = client.get(url)
            status = r.status_code
            r.read()
            if status >= 400:
                error = f"HTTP {status}"
        except Exception as exc:  # network / timeout / connection error
            error = f"{type(exc).__name__}: {exc}"
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        result.record(elapsed_ms, status, error)


def run_load(url: str, path: str, concurrency: int, duration: int, timeout: float) -> dict:
    base = url.rstrip("/")
    target = base + path
    result = Result()
    stop = threading.Event()

    limits = httpx.Limits(max_connections=concurrency * 2,
                          max_keepalive_connections=concurrency * 2)
    with httpx.Client(timeout=timeout, limits=limits) as client:
        # Warm-up: one request so the first timed request is not paying for
        # connection setup and any lazy initialisation.
        try:
            client.get(target).read()
        except Exception:
            pass

        threads = [
            threading.Thread(target=worker, args=(client, target, result, stop), daemon=True)
            for _ in range(concurrency)
        ]
        wall_start = time.perf_counter()
        for t in threads:
            t.start()
        time.sleep(duration)
        stop.set()
        for t in threads:
            t.join(timeout=timeout + 5)
        wall = time.perf_counter() - wall_start

    total = len(result.latencies)
    ok = sum(v for k, v in result.statuses.items() if k < 400)
    errs = total - ok
    lat = result.latencies
    report = {
        "target": target,
        "concurrency": concurrency,
        "requested_duration_s": duration,
        "actual_wall_time_s": round(wall, 3),
        "requests_total": total,
        "requests_successful": ok,
        "requests_failed": errs,
        "error_rate_pct": round((errs / total * 100.0) if total else 0.0, 3),
        "status_codes": {str(k): v for k, v in sorted(result.statuses.items())},
        "latency_ms": {
            "min": round(min(lat), 2) if lat else 0.0,
            "mean": round(statistics.fmean(lat), 2) if lat else 0.0,
            "p50": round(percentile(lat, 0.50), 2),
            "p95": round(percentile(lat, 0.95), 2),
            "p99": round(percentile(lat, 0.99), 2),
            "max": round(max(lat), 2) if lat else 0.0,
        },
        "throughput_rps": round(total / wall, 2) if wall > 0 else 0.0,
        "sample_errors": result.errors[:5],
    }
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="NeuraFlow load test")
    p.add_argument("--url", default="http://127.0.0.1:8077", help="base URL of the running app")
    p.add_argument("--path", default="/api/queue", help="path to load test")
    p.add_argument("--concurrency", type=int, default=20, help="concurrent users")
    p.add_argument("--duration", type=int, default=30, help="duration in seconds")
    p.add_argument("--timeout", type=float, default=30.0, help="per-request timeout seconds")
    p.add_argument("--json-out", default=None, help="write the JSON report to this path")
    args = p.parse_args(argv)

    print(f"NeuraFlow load test")
    print(f"  target      : {args.url.rstrip('/')}{args.path}")
    print(f"  concurrency : {args.concurrency}")
    print(f"  duration    : {args.duration}s")
    print(f"  running ...")

    report = run_load(args.url, args.path, args.concurrency, args.duration, args.timeout)

    lat = report["latency_ms"]
    print()
    print("=" * 62)
    print("LOAD TEST REPORT")
    print("=" * 62)
    print(f"  requests total     : {report['requests_total']}")
    print(f"  requests successful: {report['requests_successful']}")
    print(f"  requests failed    : {report['requests_failed']}"
          f"  ({report['error_rate_pct']}%)")
    print(f"  status codes       : {report['status_codes']}")
    print(f"  latency p50        : {lat['p50']} ms")
    print(f"  latency p95        : {lat['p95']} ms")
    print(f"  latency p99        : {lat['p99']} ms")
    print(f"  latency min/max    : {lat['min']} / {lat['max']} ms")
    print(f"  throughput         : {report['throughput_rps']} req/s")
    print(f"  wall time          : {report['actual_wall_time_s']} s")
    if report["sample_errors"]:
        print(f"  sample errors      : {report['sample_errors']}")
    print("=" * 62)

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"JSON report written to {out}")

    # A run where every single request failed is not a valid measurement.
    # Say so loudly rather than printing impressive-looking throughput numbers.
    if report["requests_successful"] == 0:
        print()
        print("INVALID RUN: every request failed. The numbers above are not a "
              "measurement of the server.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
