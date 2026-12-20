# Single-expiry options API

`GET /options/{symbol}/chain?expiry=YYYY-MM-DD` returns an `OptionChain` with an
`options` array of `OptionQuote` objects. `GET /options/{symbol}/quote/{option_id}`
returns one `OptionQuote`. The underlying `I:SPX` (or `^SPX`) refers to the SPX
index; the option ID identifies an individual listed contract. Both routes
accept an optional `provider` query parameter.

Each quote includes `option_root: string | null`. For example, on 2027-01-15 a
Schwab `I:SPX` chain can contain `SPX   270115C07215000` and
`SPXW  270115C07215000` at the same strike and right. Their `option_root`
values are `SPX` and `SPXW` respectively. Do not deduplicate by
`(expiry, type, strike)`; use the full option symbol or root as well. If a
provider supplies neither root metadata nor a valid OCC identifier, the field
is `null`. Old cached responses may omit the field until the cache is cleared.

`format=csv` produces a row for each contract, including an `option_root`
column, for stocks, ETFs and indices. The empty chain has an empty CSV body.
Futures chains retain their repeated chain metadata columns per contract.

MCP `get_option_chain` and `get_option_quote` expose the same contract fields.

## Expiration listings and bounded ranges

`GET /options/{symbol}/expirations` lists every verified `(expiry, option_root)`
in an inclusive future-only window, without contracts or strike bounds.
`GET /options/{symbol}/chains` returns the same identities with option quotes;
both `min_strike` and `max_strike` are required for `/chains` and apply to all
expiries. Supply either `from`/`to` ISO dates (start defaults to today) **or**
`dte_min`/`dte_max` calendar-day offsets (minimum defaults to 0). The end bound
is mandatory. Today and DTE are calculated in `America/New_York`, including
weekends; no NYSE trading-day conversion is applied. Windows cannot start in
the past or span more than 400 days.

Each range result has `mode: "range"`, resolved `from`/`to`, `partial` and
`expirations`. Entries keep every root on the same expiry separately. Series
`expiration_type` is the actual listed series when verified, otherwise
`unknown`; a Friday date alone does **not** make a contract monthly. Missing
open interest remains `null`, whereas a reported zero remains `0`.

`/chains` initially permits at most 40 expiry/root entries and 2,000 selected
contracts after right/strike filtering (configurable); larger requests return
422 with count and limit, never a truncated success. A listed root with no
matching contracts is an `ok` entry with `options: []`. By default one failed
expiry fails the request. `allow_partial=true` returns successful entries
alongside `unavailable` entries with error code/message; if every entry fails,
the request still fails. Entitlement and incomplete-listing errors always fail
the entire request. Both routes support `format=csv`; range CSV retains an
explicit metadata-only row for empty or unavailable entries. Futures
underlyings (`F:ES` etc.) return 501 in range/listing mode; `/chain` remains
unchanged. MCP `get_option_chains` and `get_option_expirations` expose matching
data and validation semantics.

Provider notes:

- **Schwab:** lists via the expiration chain. `S` with the standard root (`SPX`
  for `I:SPX`, `SPY` for SPY) is `monthly`. `W` covers dailies, weeklies and
  quarter/month ends, so it stays `unknown`, as does `SPXW` on a standard
  date. Chains are fetched in sequential 14-day windows
  (`SCHWAB_OPTION_RANGE_CHUNK_DAYS`); a failed window is bisected once and
  only a still-failing half is marked unavailable.
- **IBKR Web:** a month's maturities are complete only after querying every
  listed strike, because one strike misses weekly and daily expiries. The
  first request per month costs several hundred paced gateway calls (about a
  minute for SPY); the completed month is cached for an hour.
- **IBKR TWS:** one connection and one `reqSecDefOptParams` call per request.
  Strike-grid contracts that do not exist for an expiry are dropped during
  qualification, and every selected contract must be priced.
- **Polygon:** paginated reference contracts and snapshots. Live validation is
  pending because the current key is not entitled to options.

All providers report `unknown` wherever no verified series hint exists. Live
acceptance (SPY, 30–60 DTE, bounded puts) passed on Schwab, IBKR Web and TWS
with identical dates and roots; Polygon is pending an options entitlement.

`GET /options/{symbol}/chain`, `/chains`, and `/expirations` (along with their MCP counterparts) maintain separate, permanently isolated response caches with independent keys and TTL policies (`/chains` and `/expirations` expire by ET midnight; `/chain` keeps the market-closed extension). No mode reads from or writes into another mode's cache. All three prefixes are cleared together by the admin `options_chain` cache scope.

## Client compatibility

The client's chain normalizer retains both contracts, but its GEX repricing
currently indexes contracts by strike and option side. That calculation can
overwrite one root when SPX and SPXW share both fields; a separate client
migration is needed before asserting root-aware GEX results. A search of
TradeSensei's default branch found no direct MDH option-chain or CSV consumer.
