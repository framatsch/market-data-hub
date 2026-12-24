# provider-no-default Specification

## Purpose
Define the state without configured providers: what a first start creates, how requests without a `provider` are resolved, and the error returned when no default provider exists.
## Requirements
### Requirement: 503 when no provider configured
When a request needs a default provider of a given type and none is configured, API endpoints SHALL return HTTP 503 with a descriptive error message. Index company profiles need no provider. An earnings request of kind `all` SHALL fail only when neither earnings default is configured.

#### Scenario: Price provider not configured
- **WHEN** `GET /prices/{symbol}/last` is called with no default price provider configured
- **THEN** the response SHALL be HTTP 503 with `error.code` `PROVIDER_NOT_AVAILABLE` and `error.message` `No price provider configured — enable a provider in the admin UI`

#### Scenario: Options provider not configured
- **WHEN** `GET /options/{symbol}/chain` is called with no default options provider configured
- **THEN** the response SHALL be HTTP 503 with `error.code` `PROVIDER_NOT_AVAILABLE` and `error.message` `No options provider configured — enable a provider in the admin UI`

#### Scenario: News provider not configured
- **WHEN** `GET /companies/{symbol}/news` is called with no default news provider configured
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
When a request needs a provider and names none, the system SHALL use the default provider resolved by the `ProviderRegistry` for the respective capability. When the registry is asked for a named provider that is not enabled or does not implement the capability, it SHALL reject the request with `INVALID_PROVIDER` and SHALL NOT select another provider instead. An earnings request for a single role (`upcoming` or `reported`) that names an enabled earnings provider without that role SHALL be rejected with `CAPABILITY_NOT_SUPPORTED`; with kind `all` that provider SHALL serve only the role it implements. Serving stored data, including stale data of another provider after a transient failure, is specified in `market-history-store`. The simulated `/ws/prices` stream does not use the registry.

#### Scenario: Default provider used
- **WHEN** a price is requested without `provider` and the effective default price provider is `schwab`
- **THEN** the price SHALL come from `schwab`

#### Scenario: Requested provider not enabled
- **WHEN** `GET /prices/{symbol}/last` is called with `provider=lseg` and `lseg` is disabled
- **THEN** the response SHALL be HTTP 400 with code `INVALID_PROVIDER`
