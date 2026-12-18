## ADDED Requirements

### Requirement: Cached option chains preserve contract identity
A cached single option chain (`mdh:options:chain:*`) SHALL return the same contracts as the provider response it was built from: the same number of contracts, each with its `symbol` and `option_root`, in the same order, for JSON, CSV and MCP alike. The cache key format, TTL policy and `options_chain` clear scope SHALL NOT change. Cache entries written before `option_root` existed SHALL remain readable without error; because HTTP entries store pre-encoded `MDHR1` response bytes (and MCP stores pre-dumped dicts), pre-change entries MAY omit `option_root` until their TTL expires or the `options_chain` scope is cleared.

#### Scenario: Multi-root chain survives a cache hit
- **WHEN** `GET /options/I:SPX/chain?expiry=2027-01-15&provider=schwab` is requested twice and the provider returns `SPX` and `SPXW` contracts for call strike 7215
- **THEN** the provider is called once, and the second (cached) response contains both contracts with `option_root` `SPX` and `SPXW` in the same order as the first

#### Scenario: Pre-change cache entry stays readable
- **WHEN** a pre-change `MDHR1` HTTP cache entry or MCP dict under `mdh:options:chain:I%3ASPX:expiry=2027-01-15&provider=schwab` holds contracts without an `option_root` key
- **THEN** the request is served from the cache without error (and clearing scope `options_chain` forces a fresh provider fetch with `option_root`)

#### Scenario: Cache key unchanged
- **WHEN** `GET /options/I:SPX/chain?expiry=2027-01-15&provider=schwab` is requested
- **THEN** the cache key is `mdh:options:chain:I%3ASPX:expiry=2027-01-15&provider=schwab`, as before this change
