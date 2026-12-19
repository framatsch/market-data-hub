# option-roots Specification

## Purpose
Cross-provider `OptionQuote.option_root` contract identity across Schwab, Polygon, IBKR TWS, and IBKR Web, plus per-contract flattened CSV export on single-expiry non-futures option chains.

## Requirements
### Requirement: OptionQuote reports contract option_root across all options providers
`OptionQuote` SHALL include an optional field `option_root: str | None = None` serialised as `option_root`. Every options provider (`schwab`, `polygon`, `ibkr`, `ibkrweb`) SHALL populate `option_root` (trimmed, upper-cased) on every `OptionQuote` returned by `get_option_chain` and `get_option_quote` whenever the provider supplies a root/trading class or an OCC option symbol:
- `schwab`: from `optionRoot`, else OCC root of `symbol`.
- `polygon`: from the OCC root of the contract `ticker` (ignoring any `O:` prefix).
- `ibkr`: from `contract.tradingClass`, else OCC root of `contract.localSymbol`.
- `ibkrweb`: from `tradingClass` (`terms.trading_class` for futures, `secdef/info` `tradingClass` for equities/ETFs, with OCC/root fallback for conid-only cache entries and `get_option_quote`).

When neither a provider root nor a valid OCC symbol is available, `option_root` SHALL be `null`. Existing single-class-per-strike discovery behaviour in `ibkr` and `ibkrweb` SHALL remain unchanged by this capability.

#### Scenario: Polygon quote carries OCC root
- **WHEN** `PolygonProvider` parses a contract with ticker `O:SPXW270115C07215000`
- **THEN** the resulting `OptionQuote` has `option_root="SPXW"`

#### Scenario: IBKR TWS quote carries tradingClass
- **WHEN** `IBKRProvider` builds an `OptionQuote` from a contract with `tradingClass="EW3"`
- **THEN** the resulting `OptionQuote` has `option_root="EW3"`

#### Scenario: IBKR Web equity and futures quotes carry option_root
- **WHEN** `IBKRWebProvider` returns a futures option chain with `trading_class="ES"` or an equity option chain for `AAPL`
- **THEN** each `OptionQuote` has `option_root="ES"` or `option_root="AAPL"` respectively

#### Scenario: Missing option_root remains valid on deserialisation
- **WHEN** an `OptionQuote` JSON object without an `option_root` key is validated by Pydantic
- **THEN** validation succeeds with `option_root=None`

### Requirement: Non-futures option chain CSV exports one row per contract
`GET /options/{symbol}/chain?format=csv` for stock, ETF and index underlyings SHALL flatten `chain.options` into one CSV row per `OptionQuote`, including the `option_root` column, rather than emitting a single row with a nested `options` cell. Futures chains SHALL retain their existing per-contract rows with repeated chain metadata columns, now also including `option_root`. An empty option chain SHALL return an empty CSV body with `text/csv` content type.

#### Scenario: Multi-root index chain exported as CSV
- **WHEN** `GET /options/I:SPX/chain?expiry=2027-01-15&provider=schwab&format=csv` is requested and the chain contains 24 contracts across `SPX` and `SPXW`
- **THEN** the CSV response has a header containing `option_root` and 24 contract rows (one per contract)

#### Scenario: Empty non-futures chain exported as CSV
- **WHEN** `GET /options/AAPL/chain?expiry=2027-01-15&provider=schwab&format=csv` returns `options=[]`
- **THEN** the response has status 200, media type `text/csv`, and an empty body
