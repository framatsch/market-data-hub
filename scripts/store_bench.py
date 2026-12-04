#!/usr/bin/env python3
"""Store-only latency benchmark of `prices:history` (change optimize-store-answer-path).

Sends daily-history requests that the history store answers without a provider
call and without a Redis read: `Cache-Control: no-cache` skips the response cache,
and `end` is the last closed day, so no tail is due and the store answers alone.
Reports the client latency and the layer times of the `Server-Timing` header per
concurrency level.

    kubectl -n market-data-hub port-forward svc/market-data-hub 18000:8000 &
    python scripts/store_bench.py --base-url http://localhost:18000 \\
        --symbols SPY,QQQ,AAPL,MSFT --end 2026-12-03 --days 600

Run it outside the US session; the requests still write the response cache.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time
import urllib.request
from datetime import date, timedelta
from typing import Any


def _timing(header: str) -> dict[str, float]:
    """`redis;desc="bypass";dur=0.8, db;dur=17.5` -> {"redis": 0.8, "db": 17.5}."""
    out: dict[str, float] = {}
    for part in header.split(","):
        fields = [f.strip() for f in part.split(";")]
        name = fields[0]
        for f in fields[1:]:
            if f.startswith("dur="):
                out[name] = out.get(name, 0.0) + float(f[4:])
    return out


def _get(url: str) -> tuple[float, dict[str, float], str, int]:
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read()
        timing = _timing(response.headers.get("Server-Timing", ""))
        source = response.headers.get("X-Data-Source", "")
    return (time.perf_counter() - started) * 1000, timing, source, len(body)


async def _level(urls: list[str], concurrency: int) -> list[Any]:
    semaphore = asyncio.Semaphore(concurrency)

    async def one(url: str) -> Any:
        async with semaphore:
            return await asyncio.to_thread(_get, url)

    return await asyncio.gather(*(one(u) for u in urls))


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", default="http://localhost:18000")
    parser.add_argument("--symbols", required=True, help="comma separated")
    parser.add_argument("--end", required=True, help="last closed day, YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=600, help="calendar days back")
    parser.add_argument("--levels", default="1,10,30")
    parser.add_argument("--rounds", type=int, default=3, help="requests per symbol")
    args = parser.parse_args()

    end = date.fromisoformat(args.end)
    start = end - timedelta(days=args.days)
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    urls = [
        f"{args.base_url}/prices/{s}/history?interval=1d&start={start}&end={end}"
        for s in symbols
    ] * args.rounds
    print(f"{len(urls)} requests per level, {start}..{end}")
    print(
        "conc | n | p50 ms | p95 ms | total p50 | db mean | redis-write mean | other mean | sources | bytes"
    )
    for level in (int(x) for x in args.levels.split(",")):
        results = asyncio.run(_level(urls, level))
        latency = [r[0] for r in results]
        totals = [r[1].get("total", 0.0) for r in results]
        db = [r[1].get("db", 0.0) for r in results]
        write = [r[1].get("redis-write", 0.0) for r in results]
        other = [
            r[1].get("total", 0.0) - sum(v for k, v in r[1].items() if k != "total")
            for r in results
        ]
        sources = sorted({r[2] for r in results})
        print(
            f"{level:4d} | {len(results)} | {_pct(latency, 0.5):6.1f} | "
            f"{_pct(latency, 0.95):6.1f} | {_pct(totals, 0.5):9.1f} | "
            f"{statistics.mean(db):7.1f} | {statistics.mean(write):16.1f} | "
            f"{statistics.mean(other):10.1f} | {','.join(sources)} | "
            f"{statistics.mean(r[3] for r in results):.0f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
