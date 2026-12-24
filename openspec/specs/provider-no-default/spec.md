# provider-no-default Specification

## Purpose
Define the state without configured providers: what a first start creates, how requests without a `provider` are resolved, and the error returned when no default provider exists.
## Requirements
### Requirement: 503 when no provider configured
When no default provider of a given type is configured, API endpoints SHALL return HTTP 503 with a descriptive error message.

#### Scenario: Price provider not configured
- **WHEN** `GET /api/prices/{symbol}` is called with no default price provider configured
- **THEN** the response SHALL be HTTP 503 with `error.code` `PROVIDER_NOT_AVAILABLE` and `error.message` `No price provider configured — enable a provider in the admin UI`

#### Scenario: Options provider not configured
- **WHEN** `GET /api/options/{symbol}/chain` is called with no default options provider configured
- **THEN** the response SHALL be HTTP 503 with `error.code` `PROVIDER_NOT_AVAILABLE` and `error.message` `No options provider configured — enable a provider in the admin UI`

#### Scenario: News provider not configured
- **WHEN** `GET /api/news/{symbol}` is called with no default news provider configured
- **THEN** the response SHALL be HTTP 503 with `error.code` `PROVIDER_NOT_AVAILABLE` and `error.message` `No news provider configured — enable a provider in the admin UI`

### Requirement: Initial provider state on first start
When the configuration is loaded and a provider has no stored configuration, the system SHALL store it as disabled. This applies to every provider, including `mock`. Every missing default provider setting SHALL be stored as unset. Admins enable providers explicitly.

#### Scenario: Fresh installation
- **WHEN** the application starts with an empty `keys.db`
- **THEN** all providers SHALL be disabled and all default provider settings SHALL be `None`

#### Scenario: Existing installation
- **WHEN** the application starts with stored provider configurations
- **THEN** the stored configurations SHALL NOT be overwritten

### Requirement: Default provider resolved by the registry
Requests without an explicit `provider` SHALL use the default provider resolved by the `ProviderRegistry` for the respective capability. An explicitly requested provider that is not enabled or does not implement the capability SHALL be rejected with `INVALID_PROVIDER`; the system SHALL NOT answer from another provider instead.

#### Scenario: Default provider used
- **WHEN** a price is requested without `provider` and the effective default price provider is `schwab`
- **THEN** the price SHALL come from `schwab`

#### Scenario: Requested provider not enabled
- **WHEN** a price is requested with `provider=lseg` and `lseg` is disabled
- **THEN** the response SHALL be HTTP 400 with code `INVALID_PROVIDER`
