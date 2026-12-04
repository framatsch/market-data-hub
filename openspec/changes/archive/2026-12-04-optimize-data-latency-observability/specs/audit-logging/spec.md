## ADDED Requirements

### Requirement: Audit output independent of stdout redirection
Audit events (`request_completed`, `mcp_tool_completed`) SHALL be written to the process's standard output file descriptor through a stream bound at logging setup, so that a temporary or leaked reassignment of `sys.stdout` (for example `contextlib.redirect_stdout` used to capture SDK output in another thread) can neither capture nor suppress them. Code that captures third-party console output SHALL do so only while holding a lock that prevents concurrent captures.

#### Scenario: Concurrent SDK output capture
- **WHEN** a worker thread captures LSEG SDK output with `redirect_stdout` while a data request completes on the event loop
- **THEN** the `request_completed` line is written to stdout and does not appear in the captured SDK output

#### Scenario: Leaked redirect
- **WHEN** `sys.stdout` is left pointing to a `StringIO` after overlapping captures
- **THEN** subsequent audit events still reach stdout

### Requirement: Single LSEG session creation
Concurrent requests that find no usable LSEG session SHALL create at most one new session; the other requests SHALL wait for it and use it.

#### Scenario: Three concurrent first requests
- **WHEN** three requests needing LSEG arrive at the same time without an open session
- **THEN** exactly one "Creating new Refinitiv session" log record is written and all three requests use the same session
