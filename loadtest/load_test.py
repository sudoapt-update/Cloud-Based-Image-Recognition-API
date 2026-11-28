"""Load test for the Image Recognition API.

N virtual users send images to POST /predict for a fixed duration.
Each user starts with a different image and cycles through the set,
so at any moment different users upload different images.

Usage:
    python loadtest/load_test.py --url https://<app>.azurecontainerapps.io --users 40 --duration 180
"""

import argparse
import asyncio
import json
import statistics
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
BUCKET_SECONDS = 10


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    k = min(len(values) - 1, max(0, round(p / 100 * (len(values) - 1))))
    return values[k]


async def user(user_id: int, client: httpx.AsyncClient, url: str, images: list[tuple[str, bytes]],
               deadline: float, results: list[dict]) -> None:
    i = user_id % len(images)
    while time.monotonic() < deadline:
        name, data = images[i]
        i = (i + 1) % len(images)
        started = time.monotonic()
        record = {"t": started, "user": user_id, "image": name}
        try:
            r = await client.post(f"{url}/predict", files={"file": (name, data, "image/jpeg")})
            record["status"] = r.status_code
            if r.status_code == 200:
                body = r.json()
                record["label"] = body["predictions"][0]["label"]
                record["replica"] = body.get("served_by", "")
        except httpx.HTTPError as e:
            record["status"] = type(e).__name__
        record["latency_ms"] = (time.monotonic() - started) * 1000
        results.append(record)


async def progress(start: float, deadline: float, results: list[dict]) -> None:
    while time.monotonic() < deadline:
        await asyncio.sleep(BUCKET_SECONDS)
        recent = [r for r in results if r["t"] >= time.monotonic() - BUCKET_SECONDS]
        ok = [r for r in recent if r["status"] == 200]
        replicas = {r["replica"] for r in ok}
        print(f"[{time.monotonic() - start:5.0f}s] total={len(results):6d}  "
              f"last {BUCKET_SECONDS}s: {len(recent) / BUCKET_SECONDS:5.1f} req/s, "
              f"p95={percentile([r['latency_ms'] for r in recent], 95):6.0f} ms, "
              f"errors={len(recent) - len(ok)}, replicas={len(replicas)}")


def summarize(results: list[dict], start: float, duration: float, args) -> dict:
    ok = [r for r in results if r["status"] == 200]
    latencies = [r["latency_ms"] for r in ok]

    timeline = []
    for b in range(int(duration // BUCKET_SECONDS) + 1):
        lo, hi = start + b * BUCKET_SECONDS, start + (b + 1) * BUCKET_SECONDS
        bucket = [r for r in results if lo <= r["t"] < hi]
        bucket_ok = [r for r in bucket if r["status"] == 200]
        if not bucket:
            continue
        timeline.append({
            "second": b * BUCKET_SECONDS,
            "requests_per_sec": round(len(bucket) / BUCKET_SECONDS, 1),
            "p50_ms": round(percentile([r["latency_ms"] for r in bucket_ok], 50)),
            "p95_ms": round(percentile([r["latency_ms"] for r in bucket_ok], 95)),
            "errors": len(bucket) - len(bucket_ok),
            "replicas": len({r["replica"] for r in bucket_ok}),
        })

    return {
        "target": args.url,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "users": args.users,
        "duration_s": args.duration,
        "total_requests": len(results),
        "successful": len(ok),
        "errors": dict(Counter(str(r["status"]) for r in results if r["status"] != 200)),
        "requests_per_sec": round(len(results) / duration, 1),
        "latency_ms": {
            "mean": round(statistics.mean(latencies)) if latencies else 0,
            "p50": round(percentile(latencies, 50)),
            "p95": round(percentile(latencies, 95)),
            "p99": round(percentile(latencies, 99)),
            "max": round(max(latencies)) if latencies else 0,
        },
        "requests_per_replica": dict(Counter(r["replica"] for r in ok).most_common()),
        "top_labels": dict(Counter(r["label"] for r in ok).most_common()),
        "timeline": timeline,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", required=True, help="API base URL")
    parser.add_argument("--users", type=int, default=40, help="concurrent virtual users")
    parser.add_argument("--duration", type=int, default=180, help="test duration, seconds")
    parser.add_argument("--images", default=str(ROOT / "loadtest" / "images"))
    args = parser.parse_args()
    args.url = args.url.rstrip("/")

    images = [(p.name, p.read_bytes()) for p in sorted(Path(args.images).glob("*.jpg"))]
    print(f"Target: {args.url}\nUsers: {args.users}, duration: {args.duration}s, images: {len(images)}\n")

    results: list[dict] = []
    limits = httpx.Limits(max_connections=args.users, max_keepalive_connections=args.users)
    async with httpx.AsyncClient(timeout=60, limits=limits) as client:
        start = time.monotonic()
        deadline = start + args.duration
        await asyncio.gather(
            progress(start, deadline, results),
            *(user(u, client, args.url, images, deadline, results) for u in range(args.users)),
        )
    duration = time.monotonic() - start

    summary = summarize(results, start, duration, args)
    out_dir = ROOT / "results"
    out_dir.mkdir(exist_ok=True)
    out_file = out_dir / f"load_test_{datetime.now():%Y%m%d-%H%M%S}.json"
    out_file.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    lat = summary["latency_ms"]
    print(f"\n=== Summary ===")
    print(f"Requests:     {summary['total_requests']} ({summary['successful']} ok), {summary['requests_per_sec']} req/s")
    print(f"Errors:       {summary['errors'] or 'none'}")
    print(f"Latency (ms): p50={lat['p50']}  p95={lat['p95']}  p99={lat['p99']}  max={lat['max']}")
    print("Per replica:")
    for replica, count in summary["requests_per_replica"].items():
        print(f"  {replica:30} {count}")
    print(f"\nSaved to {out_file.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())
