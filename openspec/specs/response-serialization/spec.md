# response-serialization Specification

## Purpose
Single pydantic-core JSON encoding of cached data route answers shared between the HTTP response body and the response cache, preserving the JSON output contract.

## Requirements
### Requirement: Single encoding of cached JSON data answers
A JSON answer of a cached data route whose result is a pydantic model SHALL be encoded once per request with pydantic-core. The encoded bytes SHALL be used both as the HTTP response body and as the value written to the response cache. The encoding SHALL NOT use FastAPI's `jsonable_encoder` for these answers. Routes that adapt cached results per request (a `post` hook) and non-JSON answers (CSV) MAY keep the previous path.

#### Scenario: Price history miss
- **WHEN** a `prices:history` request misses the response cache and is answered with 430 daily bars
- **THEN** the envelope is encoded once, the same bytes are returned to the client and stored in Redis, and the encoding takes less than 3 ms on the reference benchmark

#### Scenario: Cache hit
- **WHEN** the same request hits the response cache
- **THEN** the stored bytes are returned without decoding and re-encoding the envelope

### Requirement: JSON output contract of data answers
The parsed JSON of every cached data answer SHALL be equal to the parsed JSON of the previous HTTP body for the same data (FastAPI's `response_model` serialization of the route, `jsonable_encoder` for routes without a `response_model`): `Decimal` values SHALL stay JSON strings, timestamps SHALL keep their format (`Z` suffix), and field names and the `meta` object SHALL be unchanged. Only whitespace MAY differ. Cache entries written in the previous format SHALL remain readable until they expire.

#### Scenario: Decimal prices keep their format
- **WHEN** a bar with `close = Decimal("603.45")` is returned
- **THEN** the JSON contains `"close":"603.45"`, as before the change

#### Scenario: Contract test per route
- **WHEN** the test suite encodes a representative answer of every route wrapped by the response cache with the previous HTTP path (validation and serialization against the route's declared `response_model`) and with the new path
- **THEN** `json.loads` of both outputs is equal for every route

#### Scenario: New cached route without a contract case
- **WHEN** a route is wrapped by the response cache and the contract test has no case for it
- **THEN** the test suite fails

#### Scenario: Old cache entry
- **WHEN** a cache entry written by the previous release is read
- **THEN** the answer is served from it unchanged
