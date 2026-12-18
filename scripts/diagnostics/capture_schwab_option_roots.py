# market-data-hub - FastAPI data service for market and company data
# Copyright (C) 2026  Market Data Hub Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Capture an anonymised Schwab option-chain response to check option roots.

Evidence step for the OpenSpec change ``preserve-schwab-option-roots``. It sends
two read-only market-data requests (``/expirationchain`` and ``/chains``) with
the access token already stored in the admin key repository:

* the token is never refreshed, written back or printed;
* only whitelisted market-data fields are kept, never headers, the token or
  account data;
* the output is written to stdout (or ``--out``) and goes to
  ``tests/fixtures/schwab/``.

Run it where the admin runtime can read ``schwab.token_json``:

    python scripts/diagnostics/capture_schwab_option_roots.py \
        --symbol '$SPX' --expiry 2027-01-15 --strike-count 6 > spx.json

A summary goes to stderr: for each date key and strike, the number of
contracts and their ``optionRoot`` values.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from typing import Any

import httpx

from app.admin.runtime import get_key_repository, initialize_admin_runtime

BASE_URL = "https://api.schwabapi.com/marketdata/v1"

CHAIN_TOP_FIELDS = (
    "symbol",
    "status",
    "strategy",
    "isDelayed",
    "isIndex",
    "underlyingPrice",
    "numberOfContracts",
)
CONTRACT_FIELDS = (
    "putCall",
    "symbol",
    "description",
    "exchangeName",
    "optionRoot",
    "strikePrice",
    "expirationDate",
    "daysToExpiration",
    "expirationType",
    "settlementType",
    "lastTradingDay",
    "multiplier",
    "isIndexOption",
    "nonStandard",
    "mini",
    "bid",
    "ask",
    "last",
    "mark",
    "totalVolume",
    "openInterest",
    "volatility",
    "delta",
    "gamma",
    "theta",
    "vega",
)
EXPIRATION_FIELDS = (
    "expirationDate",
    "daysToExpiration",
    "expirationType",
    "settlementType",
    "optionRoots",
    "standard",
)


def _pick(item: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {name: item[name] for name in fields if name in item}


def anonymise_chain(data: dict[str, Any]) -> dict[str, Any]:
    """Keep the map structure and only whitelisted fields."""
    result = _pick(data, CHAIN_TOP_FIELDS)
    for map_key in ("callExpDateMap", "putExpDateMap"):
        exp_map = data.get(map_key)
        if not isinstance(exp_map, dict):
            continue
        result[map_key] = {
            date_key: {
                strike_key: [
                    _pick(contract, CONTRACT_FIELDS)
                    for contract in contracts
                    if isinstance(contract, dict)
                ]
                for strike_key, contracts in strikes.items()
                if isinstance(contracts, list)
            }
            for date_key, strikes in exp_map.items()
            if isinstance(strikes, dict)
        }
    return result


def anonymise_expirations(data: dict[str, Any], expiry: str) -> dict[str, Any]:
    """Keep only the expirations around the captured date."""
    items = data.get("expirationList") or []
    kept = [
        _pick(item, EXPIRATION_FIELDS)
        for item in items
        if isinstance(item, dict)
        and str(item.get("expirationDate", "")).startswith(expiry[:7])
    ]
    return {"expirationList": kept}


def summarise(chain: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for map_key in ("callExpDateMap", "putExpDateMap"):
        for date_key, strikes in (chain.get(map_key) or {}).items():
            for strike_key, contracts in strikes.items():
                roots = [c.get("optionRoot") for c in contracts]
                symbols = [c.get("symbol") for c in contracts]
                lines.append(
                    f"{map_key} {date_key} {strike_key}: n={len(contracts)} "
                    f"roots={roots} symbols={symbols}"
                )
    return lines


async def capture(symbol: str, expiry: str, strike_count: int) -> dict[str, Any]:
    initialize_admin_runtime()
    token_json = await get_key_repository().get("schwab", "token_json")
    if not token_json:
        raise SystemExit("schwab.token_json is not configured")
    token = json.loads(token_json)
    token = token.get("token", token)
    headers = {"Authorization": f"Bearer {token['access_token']}"}

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as client:
        exp_resp = await client.get(
            "/expirationchain", params={"symbol": symbol}, headers=headers
        )
        chain_resp = await client.get(
            "/chains",
            params={
                "symbol": symbol,
                "contractType": "ALL",
                "strikeCount": strike_count,
                "fromDate": expiry,
                "toDate": expiry,
            },
            headers=headers,
        )
    for name, resp in (("expirationchain", exp_resp), ("chains", chain_resp)):
        if resp.status_code != httpx.codes.OK:
            raise SystemExit(f"{name} failed with HTTP {resp.status_code}")

    return {
        "_capture": {
            "source": "Schwab Trader API marketdata/v1 (anonymised)",
            "captured_on": datetime.now(UTC).date().isoformat(),
            "request": {
                "symbol": symbol,
                "contractType": "ALL",
                "strikeCount": strike_count,
                "fromDate": expiry,
                "toDate": expiry,
            },
        },
        "expirationchain": anonymise_expirations(exp_resp.json(), expiry),
        "chain": anonymise_chain(chain_resp.json()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--symbol", default="$SPX")
    parser.add_argument("--expiry", required=True, help="YYYY-MM-DD")
    parser.add_argument("--strike-count", type=int, default=6)
    parser.add_argument("--out", help="write JSON here instead of stdout")
    args = parser.parse_args()

    result = asyncio.run(capture(args.symbol, args.expiry, args.strike_count))
    for line in summarise(result["chain"]):
        print(line, file=sys.stderr)
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
