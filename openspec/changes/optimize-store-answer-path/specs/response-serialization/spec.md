## ADDED Requirements

### Requirement: Single encoding of cached JSON data answers
A JSON answer of a cached data route SHALL be encoded once per request. The encoded bytes SHALL be used both as the HTTP response body and as the value written to the response cache. The encoding SHALL NOT use FastAPI's `jsonable_encoder` for these answers.

#### Scenario: Price history miss
- **WHEN** a `prices:history` request misses the response cache and is answered with 430 daily bars
- **THEN** the envelope is encoded once, the same bytes are returned to the client and stored in Redis, and the encoding takes less than 3 ms CPU on the reference benchmark (`envelope.model_dump_json()` class of cost)

#### Scenario: Cache hit
- **WHEN** the same request hits the response cache
- **THEN** the stored bytes are returned without decoding and re-encoding the envelope

### Requirement: JSON output contract of data answers
The parsed JSON of every cached data answer SHALL be equal to the parsed JSON produced by the previous encoder for the same data: decimal prices, strikes, volatilities and volumes SHALL be JSON numbers, timestamps SHALL keep their format, and field names and the `meta` object SHALL be unchanged. Cache entries written in the previous format SHALL remain readable until they expire.

#### Scenario: Decimal prices stay numbers
- **WHEN** a bar with `close = Decimal("603.45")` is returned
- **THEN** the JSON contains `"close": 603.45`, not `"close": "603.45"`

#### Scenario: Contract test per route
- **WHEN** the test suite encodes representative answers of `prices:history`, `options:chain`, `companies:profile`, `volatility:stats`, `volatility:history` and `earnings:next` with the old and the new path
- **THEN** `json.loads` of both outputs is equal for every route

#### Scenario: Old cache entry
- **WHEN** a cache entry written by the previous release is read
- **THEN** the answer is served from it unchanged
