"""Simple load-test harness for Synapse HTTP API.

Usage:
  python scripts/load_test.py --base-url http://127.0.0.1:8000 --requests 200 --concurrency 20
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time

import httpx


async def run(base_url: str, requests: int, concurrency: int, path: str) -> None:
    sem = asyncio.Semaphore(concurrency)
    latencies: list[float] = []
    errors = 0

    async def one(client: httpx.AsyncClient) -> None:
        nonlocal errors
        async with sem:
            started = time.perf_counter()
            try:
                resp = await client.get(path)
                if resp.status_code >= 400:
                    errors += 1
            except Exception:
                errors += 1
            latencies.append((time.perf_counter() - started) * 1000.0)

    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
        await asyncio.gather(*(one(client) for _ in range(requests)))

    print(f"requests={requests} concurrency={concurrency} path={path}")
    print(f"errors={errors}")
    print(f"throughput_rps={requests / (sum(latencies)/1000.0):.2f}")
    print(f"latency_ms_avg={statistics.mean(latencies):.2f}")
    print(f"latency_ms_p50={statistics.median(latencies):.2f}")
    print(f"latency_ms_p95={sorted(latencies)[int(0.95*len(latencies))-1]:.2f}")
    print(f"latency_ms_max={max(latencies):.2f}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--path", default="/health")
    args = parser.parse_args()
    asyncio.run(run(args.base_url, args.requests, args.concurrency, args.path))


if __name__ == "__main__":
    main()
