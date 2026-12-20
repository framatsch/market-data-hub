<div align="center">

![# Market Data Hub Logo](logo.svg)

# Market Data Hub

</div>

Market Data Hub (MDH) aggregates market data providers (IBKR, LSEG, Schwab, Polygon, Prixe, Finnhub) behind one REST/WebSocket API and an MCP server. Responses are provider-agnostic Pydantic models (`Decimal` for all financial values).

**Capabilities:** latest prices and historical bars · option chains/quotes with Greeks · company profiles/search · news · underlying implied volatility (IV, IV Rank/Percentile) · Redis response cache · Admin UI · Prometheus metrics.

```
FastAPI (app/api) → services → provider registry → IBKR (async) | LSEG (sync SDK) | Schwab | Polygon | Prixe | Finnhub
MCP is mounted in the same FastAPI app (same port)
```

## Providers

| Data | Primary | Fallback | Notes |
|---|---|---|---|
| Prices (stock, ETF, index, future) | IBKR | IBKR Web API, LSEG, Polygon, Prixe, Schwab | Missing subscription → HTTP 403 `PROVIDER_NOT_ENTITLED`. See [Symbol notation](#symbol-notation). |
| Historical OHLCV | IBKR | IBKR Web API, LSEG, Polygon, Schwab | The IBKR Web API returns the current futures contract, not a continuous series. |
| Options (chain, quote, Greeks) | IBKR | IBKR Web API, Schwab | IBKR Web API supports stock and ETF underlyings. |
| Company data | LSEG | IBKR Web API, Finnhub | |
| News | Finnhub | IBKR | LSEG news is not exposed (`provider=lseg` → `INVALID_PROVIDER`). Mock provider for development. |
| Underlying IV | LSEG, IBKR | IBKR Web API (snapshot only) | See [Implied Volatility](#underlying-implied-volatility). |
| Earnings (stocks) | EarningsAPI (free key), Alpha Vantage (free key) | Financial Datasets (pay per request) | Announced dates only, never estimated. See [Earnings Calendar](#earnings-calendar). |

Historical REST/MCP dates are normalized to UTC: naive means UTC, omitted `end` = now, omitted `start` = `end` − 30 days.

### IBKR Web API (Client Portal Gateway)

`ibkrweb` is opt-in and separate from `ibkr` (TWS/IB Gateway). It uses a browser-authenticated Client Portal Gateway and never stores an IBKR password. Use [IBKR's Client Portal Gateway](https://www.interactivebrokers.com/docs/web-api/v1/introduction) on the same host, or start the optional local Compose service:

```bash
docker compose --profile cpgw up -d --build
```

1. Open `https://localhost:5000` in the browser and log in, including any IBKR authentication prompts. The packaged gateway uses a self-signed certificate. For a remote server, open an SSH tunnel (`ssh -L 5000:127.0.0.1:5000 <server>`) and sign in through `https://localhost:5000` on your computer. Do not expose this port publicly.
2. In Admin → Providers → **IBKR Web API (CPGW)**, set the gateway URL: `https://localhost:5000` for a native MDH process on that host, or `https://ibkr-cpgw:5000` when both services run under Compose. Under Compose the browser cannot resolve `ibkr-cpgw`, so also set **Browser login URL** (`login_url`, env `IBKRWEB_LOGIN_URL`) to the address you open the gateway with, e.g. `https://localhost:5000`. Leave **Verify TLS** off only for these local/self-signed endpoints. A remote gateway needs a trusted certificate or a CA bundle readable on the MDH host. The Compose service uses a dedicated `172.30.191.0/24` bridge; if that subnet overlaps your network, change both the Compose subnet and `tools/cpgw/conf.yaml` allowlist together.
3. Enable `ibkrweb` and use **Test connection**. Choose it explicitly (for example `curl 'http://localhost:8000/prices/AAPL/last?provider=ibkrweb'`) or set it as the default for prices, options, companies or volatility in Admin.

Keep-alive normally maintains the brokerage session and retries initialisation after the nightly reset, but IBKR still requires a browser login daily. Admin shows `login_required` when a new login is needed; `IBKRWEB_ALERT_WEBHOOK_URL` optionally posts a reminder. IBKR allows **one brokerage session per username**. Keep `compete` off unless you intend to disconnect the existing IBKR session. Use separate usernames to run TWS and `ibkrweb` side by side. Multiple applications can use the same gateway session; **Logout** affects all of them.

MDH defaults to 6 gateway requests/sec and limits history to 50 requests/min. A 429 pauses the provider for 15 minutes instead of retrying. Leave headroom if more than one application uses the gateway. `market_data_type` checks the data actually delivered by IBKR; it does not change the gateway's stream. Type 1 requires real-time entitlement.

| Capability | `ibkrweb` compared with `ibkr` |
|---|---|
| Prices and OHLCV | Stock/ETF/index and front-month futures; historical futures are not continuous. |
| Options | Stock/ETF chain and individual OCC option quote, with Greeks where entitled. |
| Companies | Contract profile and search by ticker or company name. |
| Volatility | 30-day underlying IV snapshot where available. IV history and IV stats return 501 without an upstream request. |
| News | Not supported. Continue using a news provider. |

## Symbol notation

Every REST route, MCP tool and WebSocket subscription takes the same symbol notation `[<NS>:]<ROOT>` (case-insensitive, whitespace ignored):

| Input | Meaning | Canonical |
|---|---|---|
| `AAPL`, `SPY` | Stock or ETF (bare symbol) | `AAPL`, `SPY` |
| `I:SPX`, `^SPX` | Index | `I:SPX` |
| `F:ES`, `/ES` | Futures root | `F:ES` |
| `O:AAPL250117C00150000` | Option contract (OCC symbol, option ids only) | – |

- A bare symbol is always a stock/ETF: bare `SPX` or `NDX` is **not** an index. Use `I:SPX`, `^SPX` or `sec_type=index`.
- `/ES` works wherever the symbol is not a URL path segment (MCP arguments, WebSocket, query parameters). In REST paths use `F:ES`; `^SPX` may need `%5E` in strict clients.
- `sec_type` (`stock|etf|index|future|option`, case-insensitive, legacy `STK`) stays valid. It must agree with a prefix (`F:ES?sec_type=stock` → 422); `ES?sec_type=future` equals `F:ES`; `sec_type=etf` only combines with bare symbols.
- Provider-native forms (`.SPX`, `$SPX`) are rejected with 422 and a suggestion (`I:SPX`). Native identifiers stay reachable through override parameters such as `ric`.
- Responses echo the canonical symbol (`symbol`, `underlying_symbol`). `source_instrument` on prices shows the native instrument actually queried (`ESZ6`, `ESc1`, `.SPX`, `$SPX`).
- For prices and volatility, futures mean the front month. History uses the provider's continuous series when available (IBKR `ContFuture`, LSEG `c1`) without back-adjustment. `ibkrweb` returns bars for the current front-month contract only. For option chains, the selected option class determines the underlying contract.

Supported types per endpoint: prices, volatility and option-chain underlyings `stock|etf|index|future`; option-quote underlyings `stock|etf|index`; company profile/news `stock|etf`; WebSocket `stock|etf|index|future`. Anything else → 422 before a provider is called.

| Type | IBKR | LSEG | Schwab | Polygon | Prixe |
|---|---|---|---|---|---|
| stock/ETF | `Stock(SMART)` | equity RIC search | `AAPL` | `AAPL` | `AAPL` |
| index | `Index` (`DJI`→`INDU`) | `.SPX` | `$SPX` | `I:SPX` | – |
| future | front-month `Future` / `ContFuture` | `ESc1` (`ZN`→`TY`, `ZB`→`US`, `ZC`→`C`, `ZW`→`W`, `ZS`→`S`) | `/ES` (quotes only) | – | – |
| index option underlying | – | – | `$SPX` | `I:SPX` | – |

Error semantics: **501** `CAPABILITY_NOT_SUPPORTED` means the hub has no mapping for this type at that provider (decided from code, before any call). **403** `PROVIDER_NOT_ENTITLED` means the provider denied access because your subscription does not cover the instrument (decided from the provider's response at request time, never cached; `details` carry `provider`, `symbol`, `instrument`, `provider_message`). 401/credential failures stay `PROVIDER_NOT_AVAILABLE`. Admin → provider details lists the declared support sets.

### Futures option chains

`ibkr` (TWS/IB Gateway) and `ibkrweb` (Client Portal Gateway) support `F:ES` and `F:CL`. Use a futures **root**, not a delivery-month symbol, with the option `expiry`:

```bash
curl 'http://localhost:8000/options/F:CL/chain?provider=ibkrweb&expiry=2026-12-16&min_strike=59.5&max_strike=60.5'
```

Set `trading_class` to select a series (case-insensitive, also available in MCP). Without it, the chain chooses the standard class (`ES` or `LO`) when listed, or the sole available class. Multiple non-standard classes return 422 with `details.trading_classes`. For example, CL options expiring 2026-12-16 default to `LO` on `CLF7`; `trading_class=WL3` instead selects `CLG7`.

Use the returned `underlying_contract`, `underlying_price`, and `multiplier` rather than assuming the front month or a multiplier of 100. Option identifiers are IBKR local symbols, not OCC symbols. Futures CSV repeats the chain metadata on each option row. Delayed data is available where IBKR supplies it; real-time data requires the relevant exchange entitlement. A narrower strike range reduces cold lookup and snapshot time. Other futures roots and options providers return 501; the futures option **quote** endpoint is not supported.

**Breaking changes:** `symbol` in responses is canonical (`I:SPX`, `F:ES` instead of `SPX`, `ES`; stocks unchanged) · missing subscriptions answer 403 `PROVIDER_NOT_ENTITLED` instead of 503 · `.SPX`/`$SPX` input is rejected · index/future requests at providers without a mapping answer 501 instead of returning stock-like data · cache keys changed (old entries expire; optionally clear the cache).

## Quick Start

Requires Python 3.11+, [`uv`](https://docs.astral.sh/uv/), and optionally Docker and a running IBKR Gateway/TWS.

```bash
uv sync --frozen --all-extras
cp .env.example .env            # runtime settings only; credentials go to keys.db
python -m app.main              # http://localhost:8000/docs
```

Docker Compose (includes Redis; `.env.example` uses port 9000):

```bash
cp .env.example .env
docker compose up               # http://localhost:9000/docs
```

Compose builds the image locally by default and tags it `ghcr.io/framatsch/market-data-hub:latest`. To use the published image instead: `docker compose pull && docker compose up --no-build` (override with `MDH_IMAGE`).

Examples:

```bash
curl "http://localhost:8000/health"
curl "http://localhost:8000/prices/IWM/last?provider=ibkr&market_data_type=3"
curl "http://localhost:8000/options/IWM/chain?expiry=2026-01-13&min_strike=227&max_strike=277"
curl "http://localhost:8000/options/I:SPX/chain?expiry=2027-01-15&provider=schwab"
curl "http://localhost:8000/companies/AAPL?provider=lseg"
curl "http://localhost:8000/prices/I:SPX/last?provider=ibkr"
curl "http://localhost:8000/prices/F:ES/history?provider=lseg&interval=1d"
# Intervals: 1m 5m 15m 1h 4h 1d 1w at every provider (missing ones are derived from smaller
# bars and marked with source_interval). Responses carry meta.data_as_of.
```

Single-expiry options expose `option_root` per contract when known. On an SPX
monthly date, the same strike and right can occur under both `SPX` (AM) and
`SPXW` (PM); identify a contract by its option symbol/root, not by strike and
right alone. `GET /options/{symbol}/chain?format=csv` has one row per contract
for stocks, ETFs and indices (including the `option_root` column); an empty
chain produces an empty CSV. Futures CSV retains its chain metadata columns.
See the [options API guide](doc/options-api.md) for the contract shape.
The bounded `/options/{symbol}/chains` and `/options/{symbol}/expirations`
routes cover every expiry/root in an ET calendar-day window (`from`/`to` or
`dte_min`/`dte_max`). Chains require both strike bounds, enforce a 40-entry and
2,000-contract budget (422 instead of truncation) and fail closed unless
`allow_partial=true`. `expiration_type` is `unknown` unless a provider hint
verifies the series. Details and provider notes are in the
[options API guide](doc/options-api.md).

```bash
curl "http://localhost:8000/options/SPY/expirations?dte_min=30&dte_max=60"
curl "http://localhost:8000/options/SPY/chains?dte_min=30&dte_max=60&min_strike=550&max_strike=600&right=put"
```

WebSocket: connect to `ws://localhost:8000/ws/prices` and send `{"type":"subscribe","symbols":["AAPL"],"provider":"ibkr"}`.

## Configuration

Settings come from environment variables (see `.env.example`). **Provider credentials are never read from env vars**; store them encrypted in `keys.db` via the Admin UI/API.

| Variable | Default | Description |
|---|---|---|
| `APP_ENCRYPTION_KEY` | – | Required to save credentials in `keys.db` |
| `KEYS_DB_PATH` | `./keys.db` | Encrypted credentials DB |
| `APP_HOST` / `APP_PORT` | `0.0.0.0` / `8000` | Bind address (HTTP, Admin, MCP share the port) |
| `APP_ENV` | `dev` | `dev`, `test`, `prod` (`prod` requires admin OIDC) |
| `LOG_LEVEL` | `INFO` | |
| `ENABLED_PROVIDERS` | all | Allow-list, e.g. `lseg,ibkr` |
| `MCP_ENABLED` | `false` | Enable MCP endpoints |
| `ADMIN_AUTH_ENABLED` | `true` | Disable only locally |
| `ADMIN_OIDC_ISSUER`, `ADMIN_OIDC_CLIENT_ID`, `ADMIN_OIDC_CLIENT_SECRET`, `ADMIN_OIDC_REDIRECT_URI` | – | Admin OIDC login |
| `IBKR_HOST` / `IBKR_PORT` | `127.0.0.1` / `4001` | Gateway 4001, TWS paper 7497, TWS live 7496 |
| `IBKR_CLIENT_ID`, `IBKR_ACCOUNT_ID`, `IBKR_ENV` | `815`, – , `paper` | |
| `IBKR_MARKET_DATA_TYPE` | `3` | 1 Live, 2 Frozen, 3 Delayed, 4 Delayed Frozen |
| `IBKR_CONNECT_ON_REQUEST` | `false` | Connect lazily |
| `IBKR_FALLBACK_ON_SUBSCRIPTION_ERROR` | `true` | Degrade gracefully on missing entitlements |
| `IBKR_IV_TIMEOUT_SECONDS` | `10` | Wait for streaming IV tick |
| `LSEG_RATE_LIMIT_PER_SEC`, `LSEG_CACHE_TTL_SECONDS`, `LSEG_STRICT_VALIDATION` | `10`, `5`, `false` | |
| `FINNHUB_RATE_LIMIT_PER_MIN`, `FINNHUB_FALLBACK_ON_RATE_LIMIT` | `60`, `true` | Falls back to mock when rate limited |
| `SCHWAB_CALLBACK_URL` | `http://localhost:8000/api/admin/schwab/callback` | Must match the Schwab app |
| `SCHWAB_TOKEN_SOURCE` | `local` | `local` (built-in login) or `remote` (optional external token service), see [Schwab token source](#schwab-token-source) |
| `SCHWAB_TOKEN_SERVICE_URL`, `SCHWAB_TOKEN_SERVICE_APP_ID` | –, `default` | Remote mode only. The URL is the client URL `…/v1/schwab/apps/<app_id>` (its app id wins) or a plain base URL, which uses `SCHWAB_TOKEN_SERVICE_APP_ID` |
| `SCHWAB_TOKEN_SERVICE_API_KEY` | – | Fallback only; a key stored in the Admin UI wins |
| `SCHWAB_TOKEN_SERVICE_TIMEOUT_SECONDS`, `SCHWAB_TOKEN_REFRESH_MARGIN_SECONDS`, `SCHWAB_TOKEN_SERVICE_PROBE_SECONDS` | `5`, `120`, `60` | The margin must stay below 300 |
| `SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS` | `1800` | Remote mode only. After Schwab rejected a token even after a forced refresh, no further forced refresh for that token during this time (`>0`) |
| `PROVIDER_REQUEST_TIMEOUT` / `PROVIDER_MAX_RETRIES` | `10.0` / `3` | |
| `EARNINGS_CALENDAR_RESYNC_HOURS`, `EARNINGS_ACTUALS_WINDOW_DAYS`, `EARNINGS_RETRY_MINUTES` | `24`, `10`, `30` | See [Earnings Calendar](#earnings-calendar) |
| `EARNINGS_DAY_CALENDAR_WEEKDAYS`, `EARNINGS_SYMBOL_RESYNC_DAYS` | `7`, `7` | Day-calendar window and weekly date check of per-symbol providers (EarningsAPI) |

Further provider base-URL/Schwab tuning variables are listed in `.env.example`.

Generate an encryption key:

```bash
python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
```

### Provider credentials (`keys.db`)

| Provider | Keys | Where to get them |
|---|---|---|
| `lseg` | `app_key`, `username`, `password` | [LSEG Developer Portal](https://developer.lseg.com/); entitlements depend on your subscription |
| `finnhub` | `api_key` | [finnhub.io](https://finnhub.io/) (free tier: 60 calls/min) |
| `polygon` | `api_key` | |
| `prixe` | `api_key` | |
| `alphavantage` | `api_key` | [alphavantage.co](https://www.alphavantage.co/support/#api-key) (free key, about 25 requests per day) |
| `financialdatasets` | `api_key` | [financialdatasets.ai](https://www.financialdatasets.ai/) (USD 0.02 per request) |
| `schwab` | `api_key`, `app_secret`, `token_json`, optional `alert_webhook_url`; `token_service_api_key` in remote mode | See below |

### Schwab setup

1. Create an app at [developer.schwab.com](https://developer.schwab.com/) (**Trader API – Individual**) with callback URL `https://127.0.0.1:8182`. New apps need manual approval (a few days) and return `401` until **Ready for Use**.
2. Generate the token on a machine with a browser:
   ```bash
   schwab-generate-token.py --token_file token.json \
     --api_key YOUR_APP_KEY --app_secret YOUR_APP_SECRET \
     --callback_url https://127.0.0.1:8182
   ```
   (The browser warns about the self-signed certificate; that is expected.)
3. Store `api_key`, `app_secret` and the full contents of `token.json` as `token_json` under provider `schwab`. Keep `SCHWAB_CALLBACK_URL` identical to the portal setting.
4. Refresh tokens expire after **7 days**; regenerate weekly (the Admin UI has a guided re-authorization). Never commit or share the token file.
5. Verify: `curl http://localhost:8000/providers`.

### Schwab token source

By default MDH holds the Schwab login itself (`local`, the setup above). Optionally an external Schwab token service can hold the single login instead and hand out short-lived access tokens (`remote`). Local mode needs no token service and stays fully supported.

Contract MDH expects from the token service: `GET /v1/schwab/apps/{app_id}/access-token`, `POST …/access-token/refresh` (body `{"rejected_expires_at": …}`) and `GET …/status`, authenticated with `Authorization: Bearer <service API key>`. Every token has at least 300 s of remaining lifetime; errors are Problem Details with a `code`.

Switch to remote mode:

1. Create an API key for MDH at the token service, bound to the Schwab app MDH should read.
2. In the Admin UI (Providers → Schwab) set **Token source** to `remote`, enter the **Token service URL** and store the key as `token_service_api_key` (it is encrypted and masked like every other credential). Paste the complete client URL the token service shows for the app, `https://tokens.example.com/v1/schwab/apps/<app_id>`; MDH takes the app id from it and calls `…/apps/<app_id>/access-token` and so on. A plain base URL (`https://tokens.example.com`) still works and uses `SCHWAB_TOKEN_SERVICE_APP_ID` (default `default`). A URL that contains `/v1/schwab` in any other form, for example ending in `/access-token`, is rejected. The URL must be `https`, except cluster-internal hosts ending in `.svc` or `.svc.cluster.local`. `SCHWAB_TOKEN_SERVICE_API_KEY` is only a fallback when no key is stored. No restart is needed.
3. Where network policies are used, allow egress from MDH to the token service.
4. Verify with `GET /api/admin/schwab/auth/status` (`token_source: remote`) and one option-chain request.

In remote mode MDH keeps no refresh token and no app secret, renews the access token shortly before it expires, and after a Schwab `401` asks the service for one forced refresh and retries the request once. If Schwab rejects the freshly refreshed token too (for example because the Schwab app is not subscribed to the Market Data API product), MDH stops forcing refreshes for that token: further `401`s fail at once with the Schwab-rejected error until the service hands out a different token, a Schwab call succeeds, the token source or URL changes, or `SCHWAB_TOKEN_SERVICE_REJECT_COOLDOWN_SECONDS` (default `1800`) has passed; then one forced refresh is allowed again. If the service reports that a re-login is required, the provider pauses and recovers by itself once the login is renewed; no webhook is sent. The local OAuth endpoints answer `409` (`SCHWAB_TOKEN_SOURCE_REMOTE`).

Roll back by setting **Token source** back to `local`. This needs a valid stored `token_json`, so re-authorize locally if necessary. Warning: a local login for a Schwab app that the token service also manages replaces the service's refresh token and breaks every other client of that app. Use `local` only for an app no token service manages, or log in at the token service again afterwards.

## Underlying Implied Volatility

IV of a stock, ETF, index or future without fetching option contracts. Choose the provider via Admin **Settings → Default Volatility Provider** or `provider=lseg|ibkr` per request; there is no cross-provider fallback.

| Endpoint | Result | Parameters |
|---|---|---|
| `GET /volatility/{symbol}` | Snapshot, tenors 30/60/90 | `sec_type=stock\|etf\|index\|future` (default `stock`), `provider`, LSEG-only `ric`, `format=json\|csv` |
| `GET /volatility/{symbol}/history` | Daily points | `start`, `end` (default: last 365 days), `tenor_days=30\|60\|90` |
| `GET /volatility/{symbol}/stats` | IV Rank and Percentile | `window=20..756` (default 252), `tenor_days` |

```bash
curl 'http://localhost:8000/volatility/SPY?sec_type=etf&provider=lseg'
curl 'http://localhost:8000/volatility/SPX/stats?sec_type=index&provider=ibkr&window=252'
curl 'http://localhost:8000/volatility/AAPL/history?provider=lseg&tenor_days=30&format=csv'
```

**Units:** IV values are annualized decimal fractions rounded to 4 places, serialized as strings (`"0.2676"` = 26.76%). IV Rank = `(current − min)/(max − min) × 100`; IV Percentile = share of prior points strictly below current × 100 (0–100, 2 decimals). Fewer than 20 history points → 404 `insufficient_history`.

| Provider | Snapshot types | History/stats types | Tenors |
|---|---|---|---|
| LSEG | stock, ETF, index, future | same | 30, 60, 90 |
| IBKR | stock, ETF, index, future | stock, ETF, index | 30 only |

- **LSEG** uses constant-maturity ATM indices over streaming (`{SYMBOL}ATMIV.U` for OPRA equities/ETFs/indices; `{ROOT}ATMIV` for futures such as ES, NQ, YM, C, W, TY). Always set `sec_type` explicitly (e.g. `ESATMIV.U` is Eversource, not the ES future). A supplied `ric` is queried as-is (e.g. `GDAXATMIV.EX`). No energy/metals futures IV.
- **IBKR** uses generic tick 106 (30-day model); futures use the nearest contract ≥7 days to last trade (`source_instrument`), and futures history is rejected. IBKR futures roots differ (ZC, ZW, ZN). `ric` is rejected.
- For commodity exposure, ETF proxies (USO, UNG, GLD, SLV) are available but are not the futures' IV. Prefer `sec_type=index` (SPX/NDX) over ES/NQ for equity-index IV.

Error codes: 400 not a volatility provider · 422 invalid input/market · 501 unsupported operation/tenor · 404 no data · 403 `PROVIDER_NOT_ENTITLED` (subscription does not cover the instrument) · 503 connectivity/config (also when no default provider is set).

## Earnings Calendar

Earnings dates and results of stocks from EarningsAPI (free key), Alpha Vantage (free key) or Financial Datasets (pay per request). Earnings have two roles with their own default: **Default Earnings Upcoming Provider** (announced dates; `earningsapi`, `alphavantage`) and **Default Earnings History Provider** (reported quarters; also `financialdatasets`), set in **Admin → Settings**. `provider=` serves every role the provider implements; without it `/earnings/next` and `kind=upcoming` use the upcoming default, `kind=reported` the history default and `kind=all` both (`meta.providers`).

**EarningsAPI setup:** create a free key at <https://www.earningsapi.com>, store it as `api_key` for `earningsapi` in the Admin UI, enable the provider, run the connection test and select it as upcoming (and history) default. Free tier: 60 requests per minute, 100 per day, 1,000 per month (budget defaults 100/1,000), 24 months of history, values updated once daily. MDH keeps a window of day calendars (previous weekday through `EARNINGS_DAY_CALENDAR_WEEKDAYS` weekdays ahead, about 110 requests per month for the whole market) and requests a single stock only when the store cannot answer: never synchronised, the next quarter after a report, a weekly check while no date is announced, or after a day calendar removed its event. For 100 symbols about 150–280 of 1,000 monthly requests are used, however often clients call MDH. EarningsAPI also delivers revenue estimate/actual (`revenue_estimate`, `revenue_actual`).

| Endpoint | Result |
|---|---|
| `GET /earnings/next?symbols=AAPL,MSFT,SPY` | Next announced event per symbol (request order), `days_until`, `last_reported`, `status` (`ok`, `none_scheduled`, `not_applicable` for ETFs). Calendar providers: one request for all symbols, no history requests; per-symbol providers (`earningsapi`): day-calendar window plus a request only for stocks the store cannot answer, within the request budget. |
| `GET /earnings/calendar?symbols=…&from=…&to=…&kind=all` | Events of up to 50 symbols in a range (default today − 30 … + 90 days), `kind` = `all` (default), `upcoming` or `reported`, `format=csv` |
| `GET /companies/{symbol}/earnings` | Past and upcoming events of one stock |

```bash
curl 'http://localhost:8000/earnings/next?symbols=AAPL,MSFT,SPY'
```

- The calendar holds **announced dates only**: a company that has not announced yet has no event (`none_scheduled`); MDH never estimates a date. `date_status` is what the provider states (`unknown` for Alpha Vantage).
- Events are stored in the history store (`DATABASE_URL`) and refreshed on request: one market-wide calendar request per 24 h, per-symbol history only when missing or after a report. Provider failure or an exhausted budget serves stored events with `meta.stale = true`.
- Metered providers have a **request budget** (`request_budget_per_day` / `request_budget_per_month`, shared by all capabilities of a provider, atomic across replicas via Redis). Alpha Vantage defaults to 25 per day. A request over the budget is refused before it is sent (429 `PROVIDER_QUOTA_EXHAUSTED`); usage is shown in the provider details and at `GET /api/admin/providers/{name}/usage`.
- Alpha Vantage price bars are **not adjusted** for splits or dividends (`price_adjustment: none`).

Full reference: [doc/earnings.md](doc/earnings.md).

## Redis Response Cache

Option chains, price history, company profile/search/news, market status, `/earnings/*`, `/companies/{symbol}/earnings` and all `/volatility/*` endpoints (HTTP and their MCP counterparts) are cached in Redis for every provider. Never cached: `/prices/{symbol}/last`, option quotes, health/metrics/providers/admin, WebSockets. Redis is optional: on outage MDH serves live data and retries after 30 s. `CACHE_ENABLED=false` disables it.

| Variable | Default | Meaning |
|---|---|---|
| `CACHE_ENABLED` | `true` | Enable caching |
| `REDIS_URL` | `redis://localhost:6379/0` | Compose uses `redis://redis:6379/0` |
| `REDIS_TIMEOUT_SECONDS` | `1.0` | Per-call timeout |
| `CACHE_TTL_OPTION_CHAIN_SECONDS` | `900` | |
| `CACHE_TTL_HISTORICAL_CLOSED_SECONDS` | `604800` | Closed historical ranges |
| `CACHE_TTL_HISTORICAL_OPEN_BAR_SECONDS` / `…_INTRADAY_SECONDS` | `300` | Forming/intraday bars |
| `CACHE_TTL_COMPANY_PROFILE_SECONDS` / `…_SEARCH_…` / `…_NEWS_…` | `86400` / `3600` / `600` | |
| `CACHE_TTL_MARKET_STATUS_SECONDS` | `60` | |
| `CACHE_TTL_VOLATILITY_SECONDS` | `900` | Never extended overnight |
| `CACHE_TTL_EARNINGS_SECONDS` | `21600` | Earnings endpoints and tools; never extended overnight |
| `CACHE_EXTEND_WHEN_MARKET_CLOSED` | `true` | Extend chains/history to next US open; **disable for non-US symbols** |
| `OPTION_RANGE_MAX_EXPIRATIONS` / `OPTION_RANGE_MAX_DAYS` | `40` / `400` | Bound range chain entries and inclusive ET date window |
| `OPTION_RANGE_MAX_CONTRACTS` / `OPTION_RANGE_CONCURRENCY` | `2000` / `4` | Selected-contract budget and bounded provider fallback |
| `SCHWAB_OPTION_RANGE_CHUNK_DAYS` | `14` | Sequential native Schwab range chunk size |
| `CACHE_TTL_OPTION_EXPIRATIONS_SECONDS` | `3600` | Initial expiration-list TTL (0 disables; capped at ET midnight) |
| `REDIS_MAXMEMORY` | `256mb` | Compose Redis bound |

- TTLs can be overridden at runtime in **Admin → Settings → Response Cache** (0–30 days; 0 disables). Use **Clear cache…** to invalidate (optionally by endpoint/provider); clear after corporate actions or provider/schema changes.
- Key format: `mdh:{route_path}:{CANONICAL_SYMBOL}:{sorted_query}` with the canonical symbol percent-encoded (`F%3AES`), so `ES?sec_type=future`, `F:ES` and `/ES` share one entry; the effective provider is part of the key. MCP entries add `channel=mcp`.
- Responses carry `X-FastAPI-Cache: HIT|MISS`, `ETag`, `Cache-Control`; `If-None-Match` returns 304.
- Force live: `Cache-Control: no-cache` (refreshes entry) or `no-store` (bypass). MCP: `refresh: true`.
- Compose persists Redis in `redis-data` — don't use `docker compose down -v` unless you also want to lose the keys database.

## Admin UI

`http://localhost:9000/admin` (Compose) or `:8000/admin`: provider status, enable/disable and hot-reload of runtime settings, encrypted credential management, Schwab re-authorization, alert webhooks, cache settings.

Frontend development (React/Vite, proxies `/api` to port 8000):

```bash
cd admin && npm install && npm run dev
```

With Compose, `./admin/dist` is mounted into the container, so run `npm run build:watch` in `admin/` to see UI changes without rebuilding the image.

## MCP

With `MCP_ENABLED=true` MCP runs on the same port:

| Endpoint | Use |
|---|---|
| `POST /mcp` (and `GET /mcp`) | Streamable HTTP, e.g. Claude remote MCP: `http://localhost:8000/mcp` |
| `GET /mcp/sse` + `POST /mcp/messages?session_id=<id>` | Legacy SSE |

Tools: `get_last_price`, `get_historical_prices`, `get_option_chain`, `get_option_chains`, `get_option_expirations`, `get_option_quote`, `get_company_profile`, `search_companies`, `get_company_news`, `get_market_status`, `get_implied_volatility`, `get_implied_volatility_history`, `get_implied_volatility_stats`, `get_earnings_calendar`, `get_next_earnings`. See the [MCP Guide](doc/mcp-guide.md).

## Observability

`GET /metrics` exposes Prometheus request and layer metrics with bounded labels; symbols appear only in logs. Market-data responses include `Server-Timing`, `X-Data-Source`, and `X-Data-Provider`. Each HTTP response echoes a valid `X-Request-ID` or generates one for log correlation. HTTP audits use `request_completed` (`X-Client-ID` identifies the client); MCP tools emit `mcp_tool_completed`.

See the [Grafana dashboard specification](doc/observability/grafana-dashboard-spec.md) for metric labels, log fields, and the PromQL and LogQL queries.

## Deployment

**Docker:** `docker build -t market-data-hub:latest .` · `docker run --env-file .env -p 8000:8000 market-data-hub:latest`. CI pushes images to GHCR from `main`, `develop` and `v*` tags.

**Kubernetes:**

```bash
kubectl create namespace market-data-hub
kubectl create secret generic market-data-hub-secrets \
  --from-literal=app_encryption_key=$APP_ENCRYPTION_KEY -n market-data-hub
# Set your image in deploy/kubernetes.yaml, then:
kubectl apply -f deploy/kubernetes.yaml -n market-data-hub
kubectl port-forward -n market-data-hub svc/market-data-hub 8000:8000
```

Provider credentials are seeded through the Admin UI/API or a persisted `KEYS_DB_PATH`. Manifests live in `deploy/`; see [doc/deployment.md](doc/deployment.md).

## Development

```bash
uv pip install ruff
uv run ruff check app/
python skills/lint_check.py --all
uv run pytest --maxfail=1 --disable-warnings
```

**API contract:** the public REST contract is committed as `openapi/openapi.json` (generated with `uv run python tools/export_openapi.py`; admin routes excluded). CI compares it against the base branch with `oasdiff` (`openapi/oasdiff-severity.txt` also treats removed or relaxed defaulted response fields as breaking) and fails on breaking changes unless `CHANGELOG.md` `## [Unreleased]` adds a `BREAKING` line.

API docs: Swagger UI at `/docs`, ReDoc at `/redoc`. News API details: [doc/news-api-guide.md](doc/news-api-guide.md).
