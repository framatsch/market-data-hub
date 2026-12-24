# prixe-provider Specification

## Purpose
Define the `prixe` price provider, which supplies latest and historical prices of stocks and ETFs from the Prixe Stock API.

## Requirements

### Requirement: Prixe configuration
The system SHALL read the Prixe API key from the credential `api_key` of provider `prixe` in the encrypted key store and send it as a Bearer token. The key SHALL NOT be read from an environment variable. `PRIXE_BASE_URL` SHALL set the API base URL (default `https://api.prixe.io`).

#### Scenario: Missing API key
- **WHEN** a price is requested from `prixe` and no API key is stored
- **THEN** the request SHALL fail with `PROVIDER_NOT_AVAILABLE` without calling the Prixe API

### Requirement: Fetch last sold price
The system SHALL retrieve the latest price from the Prixe API via `POST /api/last_sold`.

#### Scenario: Successful retrieval
- **WHEN** the latest price of a valid ticker is requested from `prixe`
- **THEN** the system SHALL send the ticker in the JSON payload with the Bearer token and return a `PriceQuote` with `provider` `prixe`

#### Scenario: Unknown ticker
- **WHEN** the Prixe API answers HTTP 404
- **THEN** the request SHALL fail with `DATA_NOT_FOUND`

### Requirement: Fetch historical prices
The system SHALL retrieve OHLCV bars from the Prixe API via `POST /api/price` with `ticker`, `start_date`, `end_date` and `interval`, and return only bars within the requested range. Intraday bars outside regular trading hours SHALL be removed unless extended hours are requested.

#### Scenario: Historical bars
- **WHEN** daily bars of a valid ticker are requested from `prixe`
- **THEN** the system SHALL return a list of `PriceBar` objects within the requested range

#### Scenario: Unsupported interval
- **WHEN** an interval is requested that the Prixe API does not support and that cannot be derived from a smaller one (capability `derived-price-intervals`)
- **THEN** the request SHALL fail with `DATA_VALIDATION_ERROR` (HTTP 422) without calling the Prixe API

### Requirement: Mapping to internal models
The system SHALL convert Prixe responses into the internal Pydantic models, with prices as `Decimal`.

#### Scenario: Parsing JSON response
- **WHEN** a valid JSON response is received from the Prixe API
- **THEN** all prices SHALL be converted to `Decimal`

#### Scenario: Incomplete response
- **WHEN** the response has no price, or its OHLC arrays are missing or differ in length
- **THEN** the system SHALL raise a `ProviderError`

### Requirement: Supported instruments
The provider SHALL support stocks and ETFs only.

#### Scenario: Index or future requested
- **WHEN** a price of `I:SPX` or `F:ES` is requested from `prixe`
- **THEN** the request SHALL fail with `CAPABILITY_NOT_SUPPORTED` (HTTP 501) without calling the Prixe API
