## MODIFIED Requirements

### Requirement: Request count metric
The system SHALL track total HTTP requests with a counter metric named `mdh_http_requests_total`.

#### Scenario: Request count increments
- **WHEN** any API request completes
- **THEN** `mdh_http_requests_total` counter increments by 1 for the corresponding label combination

#### Scenario: Each label combination tracked separately
- **WHEN** requests are made to different providers/routes
- **THEN** each unique combination of provider, route, and status_class has its own counter


### Requirement: Low cardinality labels
Every metric SHALL have a fixed label set, and every label SHALL take values only from a predefined, enumerated set; any other value SHALL be mapped to a fallback value of that set. The HTTP request metrics `mdh_http_requests_total` and `mdh_http_request_duration_seconds` SHALL use the labels `provider`, `route` (route group) and `status_class`. The data request metrics SHALL use the labels defined by the `data-source-observability` capability. Application metrics SHALL NOT use label names that scrape targets attach themselves (`endpoint`, `job`, `instance`, `namespace`, `pod`, `service`, `container`), because such labels are renamed to `exported_<name>` at scrape time. The realistic number of series of all metrics together SHALL stay below 5,000 per instance; the worst-case budget per metric SHALL be documented in the change that introduces or extends it.

#### Scenario: Provider label values bounded
- **WHEN** metrics are collected
- **THEN** the `provider` label only contains values: ibkr, ibkrweb, lseg, finnhub, polygon, prixe, schwab, alphavantage, financialdatasets, earningsapi, none, and for data request metrics also multiple

#### Scenario: Route group label values bounded
- **WHEN** HTTP request metrics are collected
- **THEN** the `route` label only contains values: prices, options, news, companies, volatility, earnings, market-status, health, admin, mcp, metrics, other

#### Scenario: Volatility routes grouped
- **WHEN** `GET /volatility/AAPL/stats` completes
- **THEN** `mdh_http_requests_total{route="volatility"}` increases by 1, not `route="other"`

#### Scenario: Data route label values bounded
- **WHEN** data request or layer timing metrics are collected
- **THEN** the `route` label only contains the 14 data route keys or `other`

#### Scenario: Status class groups HTTP codes
- **WHEN** responses have status codes 200, 201, 400, 401, 500, 503
- **THEN** status_class label contains only: 2xx, 4xx, 5xx

#### Scenario: Unknown value clamped
- **WHEN** a provider name that is not in the enumerated set is recorded
- **THEN** the metric uses the fallback value `none`

#### Scenario: No target label names exported
- **WHEN** `/metrics` is scraped
- **THEN** no sample carries a label named `endpoint`, `job`, `instance`, `namespace`, `pod`, `service` or `container`
