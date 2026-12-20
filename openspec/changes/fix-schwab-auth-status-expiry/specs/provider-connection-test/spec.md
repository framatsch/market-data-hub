## MODIFIED Requirements

### Requirement: Schwab provider SHALL test OAuth token validity
The Schwab provider SHALL implement `test_connection()` to validate the OAuth token using one lightweight Market Data request. It SHALL NOT use an account request, because a Schwab app that only has the Market Data product is not entitled to account data.

#### Scenario: Valid Schwab OAuth token
- **WHEN** OAuth token is valid and not expired
- **THEN** `test_connection()` SHALL return status_code 200, success True, message "Schwab OAuth token valid"

#### Scenario: Market-Data-only app
- **WHEN** the Schwab app has only the Market Data product and the token is valid
- **THEN** `test_connection()` SHALL return status_code 200 and success True

#### Scenario: Expired or invalid Schwab token
- **WHEN** OAuth token is expired or invalid
- **THEN** `test_connection()` SHALL return status_code 401, success False, message "Schwab OAuth token expired or invalid"

#### Scenario: Schwab service error
- **WHEN** Schwab API returns error or network timeout
- **THEN** `test_connection()` SHALL return status_code 503, success False, message "Schwab service unavailable"
