"""Read-only, anonymized Schwab expiration hints and native range-size probe.

Run inside an already configured MDH environment with the existing encrypted
Schwab token (APP_ENCRYPTION_KEY/KEYS_DB_PATH stay on that host). Never prints
tokens, response headers, account data, contract symbols or prices. It sends
two expiration-list requests and four bounded native chain-window requests.
Only run in a staging/production environment when the operator approves this
small burst of read-only upstream market-data requests.
"""

import argparse
import asyncio
import json
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.admin.runtime import get_key_repository, initialize_admin_runtime

BASE_URL = "https://api.schwabapi.com/marketdata/v1"
ET = ZoneInfo("America/New_York")
EXPIRATION_FIELDS = ("expirationDate", "expirationType", "optionRoots", "standard", "settlementType")


def expiration_summary(data: dict[str, Any], start: str, end: str) -> list[dict[str, Any]]:
    """Keep only future window dates and whitelisted series/root hints."""
    return [
        {field: item[field] for field in EXPIRATION_FIELDS if field in item}
        for item in data.get("expirationList", [])
        if isinstance(item, dict)
        and isinstance(item.get("expirationDate"), str)
        and start <= item["expirationDate"][:10] <= end
    ]


async def probe() -> dict[str, Any]:
    initialize_admin_runtime()
    token_json = await get_key_repository().get("schwab", "token_json")
    if not token_json:
        raise RuntimeError("Schwab token not configured in this MDH environment")
    token = json.loads(token_json)
    token = token.get("token", token)
    headers = {"Authorization": f"Bearer {token['access_token']}"}
    today = datetime.now(ET).date()
    end = today + timedelta(days=60)
    output: dict[str, Any] = {
        "as_of_et": today.isoformat(), "window_end": end.isoformat(),
        "source": "Schwab marketdata/v1 read-only anonymized summaries",
        "symbols": {},
    }
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=60) as client:
        for symbol in ("SPY", "$SPX"):
            lists = await client.get("/expirationchain", params={"symbol": symbol}, headers=headers)
            entry: dict[str, Any] = {"expiration_status": lists.status_code}
            if lists.status_code == 200:
                entry["expirations"] = expiration_summary(
                    lists.json(), today.isoformat(), end.isoformat()
                )
            entry["native_windows"] = []
            for start in (today, today + timedelta(days=30)):
                started = time.monotonic()
                # The response is measured but never retained or printed.
                async with client.stream(
                    "GET", "/chains", headers=headers,
                    params={
                        "symbol": symbol, "contractType": "ALL", "strikeCount": 6,
                        "fromDate": start.isoformat(), "toDate": end.isoformat(),
                    },
                ) as response:
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                    entry["native_windows"].append({
                        "from": start.isoformat(), "to": end.isoformat(),
                        "strike_count": 6, "status": response.status_code,
                        "bytes": size, "elapsed_ms": round(1000 * (time.monotonic() - started)),
                    })
                await asyncio.sleep(0.25)
            output["symbols"][symbol] = entry
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--confirm-read-only", action="store_true", help="Acknowledge six upstream read-only requests")
    args = parser.parse_args()
    if not args.confirm_read_only:
        parser.error("Pass --confirm-read-only after operator approval")
    print(json.dumps(asyncio.run(probe()), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
