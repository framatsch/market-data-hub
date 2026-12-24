# mcp-router Specification

## Purpose
Define the MCP (Model Context Protocol) transport integrated into the FastAPI application: the feature flag, the SSE and Streamable HTTP endpoints, JSON-RPC methods and error objects, and the answers to OAuth discovery probes.

## Requirements

### Requirement: Feature flag controls router mount
The system SHALL mount the `/mcp` router and the MCP metadata routes only when `MCP_ENABLED=true`. The default SHALL be `false`.

#### Scenario: Flag disabled
- **WHEN** `MCP_ENABLED` is not set or `false`
- **THEN** `/mcp`, `/mcp/sse` and `/mcp/messages` SHALL return HTTP 404

#### Scenario: Flag enabled
- **WHEN** `MCP_ENABLED=true`
- **THEN** `/mcp`, `/mcp/sse` and `/mcp/messages` SHALL be reachable

### Requirement: MCP SSE endpoint
The system SHALL expose a Server-Sent Events stream at `GET /mcp/sse` and, with identical behaviour, at `GET /mcp`. Each connection SHALL get its own session ID.

#### Scenario: Client opens SSE stream
- **WHEN** a client sends `GET /mcp/sse`
- **THEN** the server SHALL respond with `Content-Type: text/event-stream` and immediately emit an `endpoint` event whose data is the session-specific POST URL `/mcp/messages?session_id=<uuid>`

#### Scenario: Keepalive while idle
- **WHEN** no message is queued for 15 seconds
- **THEN** the server SHALL emit the comment `: keepalive`

#### Scenario: Session cleanup on disconnect
- **WHEN** the client disconnects or the stream ends at any time
- **THEN** the session SHALL be removed from the active stream registry

### Requirement: SSE message endpoint
The system SHALL accept single JSON-RPC 2.0 message objects at `POST /mcp/messages?session_id=<uuid>` and answer them with HTTP 202 and an empty body. If the message produces a JSON-RPC response, the system SHALL deliver it as a `message` event in the SSE stream of that session.

#### Scenario: Tool call dispatched
- **WHEN** a `tools/call` request is posted with the `session_id` of an open stream
- **THEN** the server SHALL run the matching tool, push the JSON-RPC response into that stream and return HTTP 202

#### Scenario: Unknown session
- **WHEN** the `session_id` does not match an open stream
- **THEN** the call SHALL still be processed, the response SHALL be dropped with a logged warning, and the server SHALL return HTTP 202

### Requirement: Streamable HTTP endpoint
The system SHALL accept single JSON-RPC 2.0 message objects at `POST /mcp` without a session and return the JSON-RPC response directly in the HTTP response body.

#### Scenario: Request answered inline
- **WHEN** a client posts a `tools/list` request with an `id` to `/mcp`
- **THEN** the server SHALL respond with HTTP 200 and the JSON-RPC response as JSON

#### Scenario: Notification
- **WHEN** a client posts a message without an `id` to `/mcp`
- **THEN** the server SHALL respond with HTTP 202 and an empty body

### Requirement: Unusable message bodies
Both transports SHALL answer a body that is not a single JSON-RPC message object with HTTP 400 and a JSON-RPC error with `id` `null`, without processing any part of it.

#### Scenario: Malformed JSON
- **WHEN** a client posts a body that is not valid JSON
- **THEN** the error SHALL have code `-32700`

#### Scenario: Batch or other non-object
- **WHEN** a client posts a JSON array or any other JSON value that is not an object
- **THEN** the error SHALL have code `-32600`

### Requirement: Supported JSON-RPC methods
Both transports SHALL support `initialize`, `ping`, `tools/list` and `tools/call`, and SHALL treat every method starting with `notifications/` as a no-op. A message without an `id`, or with `id` `null`, SHALL never produce a JSON-RPC response, not even on an error.

#### Scenario: Initialize
- **WHEN** a client calls `initialize`
- **THEN** the result SHALL contain `protocolVersion` `2024-11-05`, the `tools` capability, and `serverInfo` with the name `market-data-hub` and the running application version

#### Scenario: List tools
- **WHEN** a client calls `tools/list`
- **THEN** the result SHALL contain every registered tool with `name`, `description` and `inputSchema`

#### Scenario: Unknown method
- **WHEN** a client calls a method that is not supported
- **THEN** the response SHALL be a JSON-RPC error with code `-32601` and `data.app_code` `UNKNOWN_METHOD`

### Requirement: JSON-RPC error objects
A failed call SHALL return a JSON-RPC error object with an integer `code` and a `message`, and SHALL NOT close the stream. For an `AppError`, `data.app_code` SHALL carry the application error code and `data.details` its details when present. `UNKNOWN_METHOD` and `UNKNOWN_TOOL` SHALL map to `-32601`, `DATA_VALIDATION_ERROR`, `INVALID_PARAMS` and `INVALID_PROVIDER` to `-32602`, and every other `AppError` to `-32000`. Any other exception SHALL map to `-32603`.

#### Scenario: Provider error
- **WHEN** a tool fails with an `AppError` of code `PROVIDER_NOT_ENTITLED`
- **THEN** the error SHALL have code `-32000` and `data.app_code` `PROVIDER_NOT_ENTITLED`

#### Scenario: Unexpected exception
- **WHEN** a tool raises an exception that is not an `AppError`
- **THEN** the error SHALL have code `-32603` and the exception SHALL be logged

### Requirement: OAuth discovery probes
The MCP endpoint SHALL NOT require OAuth and SHALL answer the discovery requests of MCP clients in a controlled way. Each `/.well-known/` path below SHALL also be available with the suffix `/mcp` and under the prefix `/mcp`, with the same answer.

#### Scenario: Protected resource metadata
- **WHEN** a client requests `/.well-known/oauth-protected-resource`
- **THEN** the response SHALL be HTTP 200 with the URL of `/mcp` as `resource` and an empty `authorization_servers` list

#### Scenario: Authorization server metadata
- **WHEN** a client requests `/.well-known/oauth-authorization-server` or `/.well-known/openid-configuration`
- **THEN** the response SHALL be HTTP 404 with `error` `oauth_not_required`

#### Scenario: Dynamic client registration
- **WHEN** a client posts to `/register`
- **THEN** the response SHALL be HTTP 400 with `error` `oauth_not_required`
