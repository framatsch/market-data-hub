# market-data-hub - FastAPI data service for market and company data
# Copyright (C) 2026  Market Data Hub Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
MCP (Model Context Protocol) router — integrated into FastAPI.

Exposes two endpoints when MCP_ENABLED=true:
  GET  /mcp/sse       — SSE stream (session establishment + notifications)
  POST /mcp/messages  — JSON-RPC 2.0 tool calls

Session routing: each SSE connection gets a UUID; POST requests carry it
as a query param so responses can be pushed back into the SSE stream.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from time import perf_counter
from typing import Any

import structlog
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app import response_meta
from app.cache import cached_call
from app.config import APP_VERSION
from app.models.earnings import earnings_today
from app.observability.audit import audit_log
from app.observability.metrics import record_data_request, release_cache_misses
from app.observability.telemetry import (
    MCP_DATA_TOOLS,
    RequestTelemetry,
    canonical_telemetry_symbol,
    request_telemetry,
)
from app.providers.registry import get_registry
from app.services.company_service import CompanyService
from app.services.earnings_service import (
    EarningsService,
    earnings_service,
    parse_symbol_list,
)
from app.services.news_service import NewsService
from app.services.option_windows import resolve_option_window, validate_range_strikes
from app.services.options_service import OptionsService
from app.services.price_service import PriceService
from app.services.volatility_service import VolatilityService
from app.utils.errors import AppError, DataValidationError
from app.utils.symbols import (
    COMPANY_TYPES,
    OPTION_CHAIN_TYPES,
    OPTION_UNDERLYING_TYPES,
    PRICE_TYPES,
    PROFILE_TYPES,
    VOLATILITY_TYPES,
    ParsedSymbol,
    SecType,
    parse_symbol,
    strip_option_prefix,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/mcp", tags=["mcp"])
metadata_router = APIRouter(tags=["mcp"])

# ---------------------------------------------------------------------------
# Session registry: session_id -> asyncio.Queue of SSE event strings
# ---------------------------------------------------------------------------
_ACTIVE_STREAMS: dict[str, asyncio.Queue[str]] = {}


# ---------------------------------------------------------------------------
# SSE transport
# ---------------------------------------------------------------------------


@router.get("")
@router.get("/sse")
async def mcp_sse(request: Request) -> StreamingResponse:
    """
    Open a persistent SSE stream for an MCP client.

    Immediately emits an 'endpoint' event with the session-specific POST URL.
    Sends keepalive comments every 15 s to prevent TCP timeout.
    Cleans up the session on disconnect.
    """
    session_id = str(uuid.uuid4())
    queue: asyncio.Queue[str] = asyncio.Queue()

    async def event_stream() -> AsyncGenerator[str, None]:
        # Registered here, not before: a stream that never starts leaves no session.
        _ACTIVE_STREAMS[session_id] = queue
        logger.debug("MCP SSE session opened: %s", session_id)
        try:
            # Tell the client which URL to POST to
            yield f"event: endpoint\ndata: /mcp/messages?session_id={session_id}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield msg
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _ACTIVE_STREAMS.pop(session_id, None)
            logger.debug("MCP SSE session closed: %s", session_id)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@metadata_router.get("/.well-known/oauth-protected-resource")
@metadata_router.get("/.well-known/oauth-protected-resource/mcp")
@router.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource_metadata(request: Request) -> JSONResponse:
    """Advertise that the public MCP endpoint does not require OAuth."""
    return JSONResponse(
        {
            "resource": str(request.url_for("mcp_streamable_http")),
            "authorization_servers": [],
            "scopes_supported": [],
            "bearer_methods_supported": ["header"],
        }
    )


@metadata_router.get("/.well-known/oauth-authorization-server")
@metadata_router.get("/.well-known/oauth-authorization-server/mcp")
@metadata_router.get("/.well-known/openid-configuration")
@metadata_router.get("/.well-known/openid-configuration/mcp")
@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/openid-configuration")
async def oauth_not_required_metadata() -> JSONResponse:
    """Return a controlled response for OAuth discovery probes from MCP clients."""
    return JSONResponse(
        {
            "error": "oauth_not_required",
            "error_description": "This MCP endpoint is public.",
        },
        status_code=404,
    )


@metadata_router.post("/register")
async def oauth_dynamic_registration_not_required() -> JSONResponse:
    """Claude probes this during remote MCP setup; no registration is needed here."""
    return JSONResponse(
        {
            "error": "oauth_not_required",
            "error_description": "This MCP endpoint is public.",
        },
        status_code=400,
    )


# ---------------------------------------------------------------------------
# JSON-RPC message endpoint
# ---------------------------------------------------------------------------


def _invalid_message(code: int, message: str) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}},
        status_code=400,
    )


async def _read_message(request: Request) -> dict[str, Any] | JSONResponse:
    """The JSON-RPC message object, or the error response for an unusable body."""
    try:
        payload = await request.json()
    except ValueError:  # malformed JSON or not UTF-8
        return _invalid_message(_JSONRPC_PARSE_ERROR, "Request body is not valid JSON")
    if not isinstance(payload, dict):
        return _invalid_message(
            _JSONRPC_INVALID_REQUEST,
            "Request body must be a single JSON-RPC message object",
        )
    return payload


@router.post("/messages")
async def mcp_messages(
    request: Request,
    session_id: str = Query(..., description="Session ID returned by /mcp/sse"),
) -> Response:
    """
    Accept a JSON-RPC 2.0 MCP tool call, dispatch it, and push the result
    into the SSE queue for the given session.
    """
    payload = await _read_message(request)
    if isinstance(payload, JSONResponse):
        return payload
    method = payload.get("method")
    rpc_id = payload.get("id")
    params = payload.get("params", {})

    response_payload = await _handle_json_rpc(method, params, rpc_id)
    if response_payload is None:
        return Response(status_code=202)

    queue = _ACTIVE_STREAMS.get(session_id)
    if queue:
        msg = json.dumps(response_payload)
        await queue.put(f"event: message\ndata: {msg}\n\n")
    else:
        logger.warning("MCP session not found: %s — response dropped", session_id)

    return Response(status_code=202)


@router.post("", name="mcp_streamable_http")
async def mcp_streamable_http(request: Request) -> Response:
    """
    Accept Streamable HTTP JSON-RPC calls at /mcp.

    Claude's remote MCP connector posts directly to the configured URL. Keep the
    legacy SSE endpoint above, but answer these calls inline instead of requiring
    the /mcp/messages session transport.
    """
    payload = await _read_message(request)
    if isinstance(payload, JSONResponse):
        return payload
    method = payload.get("method")
    rpc_id = payload.get("id")
    params = payload.get("params", {})

    response_payload = await _handle_json_rpc(method, params, rpc_id)
    if response_payload is None:
        return Response(status_code=202)
    return JSONResponse(response_payload)


_JSONRPC_PARSE_ERROR = -32700
_JSONRPC_INVALID_REQUEST = -32600
_JSONRPC_METHOD_NOT_FOUND = -32601
_JSONRPC_INVALID_PARAMS = -32602
_JSONRPC_INTERNAL_ERROR = -32603
_JSONRPC_SERVER_ERROR = -32000

_APP_ERROR_JSONRPC_CODES: dict[str, int] = {
    "UNKNOWN_METHOD": _JSONRPC_METHOD_NOT_FOUND,
    "UNKNOWN_TOOL": _JSONRPC_METHOD_NOT_FOUND,
    "DATA_VALIDATION_ERROR": _JSONRPC_INVALID_PARAMS,
    "INVALID_PARAMS": _JSONRPC_INVALID_PARAMS,
    "INVALID_PROVIDER": _JSONRPC_INVALID_PARAMS,
}


def _app_error_to_jsonrpc(exc: AppError) -> dict[str, Any]:
    """Convert an AppError to a JSON-RPC 2.0 error object with an integer code."""
    data: dict[str, Any] = {"app_code": exc.code}
    if exc.details:
        data["details"] = exc.details
    return {
        "code": _APP_ERROR_JSONRPC_CODES.get(exc.code, _JSONRPC_SERVER_ERROR),
        "message": exc.message,
        "data": data,
    }


async def _handle_json_rpc(
    method: str, params: dict[str, Any], rpc_id: Any
) -> dict[str, Any] | None:
    """Dispatch a JSON-RPC request and serialise the response payload."""
    try:
        result = await _dispatch(method, params)
        if rpc_id is None:
            return None
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}
    except AppError as exc:
        logger.warning("MCP AppError in method=%s: %s", method, exc.message)
        if rpc_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": _app_error_to_jsonrpc(exc),
        }
    except Exception as exc:
        logger.error(
            "MCP unexpected error in method=%s: %s", method, exc, exc_info=True
        )
        if rpc_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {
                "code": _JSONRPC_INTERNAL_ERROR,
                "message": str(exc) or "Internal server error",
            },
        }


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


async def _dispatch(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """Route an MCP JSON-RPC call to the appropriate handler."""
    if method == "initialize":
        return {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "market-data-hub", "version": APP_VERSION},
        }

    if isinstance(method, str) and method.startswith("notifications/"):
        return None

    if method == "ping":
        return {}

    if method == "tools/list":
        return {"tools": TOOL_REGISTRY}

    if method == "tools/call":
        return await _dispatch_tool(params)

    raise AppError(f"Unknown method: {method}", code="UNKNOWN_METHOD")


def _tool_arguments(args: Any) -> dict[str, Any]:
    """Validated tool arguments with a normalized `provider` (as on the REST routes)."""
    if args is None:
        return {}
    if not isinstance(args, dict):
        raise DataValidationError("Tool arguments must be an object")
    provider = args.get("provider")
    if provider is None:
        return args
    if not isinstance(provider, str):
        raise DataValidationError("provider must be a string")
    return {**args, "provider": provider.strip().lower() or None}


async def _dispatch_tool(params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise AppError("Tool call parameters must be an object", code="INVALID_PARAMS")
    name = params.get("name")
    handler = TOOL_HANDLERS.get(name) if isinstance(name, str) else None
    args = params.get("arguments", {})
    tool = name if isinstance(name, str) and handler is not None else "unknown"
    telemetry = RequestTelemetry(
        uuid.uuid4().hex, "mcp", endpoint=MCP_DATA_TOOLS.get(tool, "other")
    )
    if isinstance(args, dict):
        telemetry.symbol = canonical_telemetry_symbol(
            args.get("symbol"), args.get("sec_type")
        )
    success = False
    token = request_telemetry.set(telemetry)
    with structlog.contextvars.bound_contextvars(
        request_id=telemetry.request_id, provider=None
    ):
        try:
            if not isinstance(name, str):
                raise AppError("Tool name must be a string", code="INVALID_PARAMS")
            if handler is None:
                raise AppError(f"Unknown tool: {name}", code="UNKNOWN_TOOL")
            result = await handler(_tool_arguments(args))
            success = not result.get("isError", False)
            return result
        finally:
            try:
                timing = telemetry.finish(perf_counter())
                if success and telemetry.endpoint != "other":
                    record_data_request(telemetry, timing.elapsed)
                log = audit_log.info if success else audit_log.warning
                log(
                    "mcp_tool_completed",
                    request_id=telemetry.request_id,
                    tool=tool,
                    status="ok" if success else "error",
                    **timing.log_fields(telemetry, success),
                )
            finally:
                release_cache_misses(telemetry)
                request_telemetry.reset(token)


# ---------------------------------------------------------------------------
# Shared service instances (re-use the same singletons as the HTTP layer)
# ---------------------------------------------------------------------------


def _price_service() -> PriceService:
    return PriceService(get_registry())


def _options_service() -> OptionsService:
    return OptionsService(get_registry())


def _company_service() -> CompanyService:
    return CompanyService(get_registry())


def _news_service() -> NewsService:
    return NewsService(get_registry())


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


def _text_content(data: Any) -> dict[str, Any]:
    """Wrap serialised data in the standard MCP content envelope."""
    return {"content": [{"type": "text", "text": json.dumps(data, default=str)}]}


def _cache_data(data: Any) -> Any:
    """Preserve the existing MCP string encoding for Decimal/date values on HIT."""
    return json.loads(json.dumps(data, default=str))


def _symbol(args: dict[str, Any], allowed: frozenset[SecType]) -> ParsedSymbol:
    """Resolve the tool's `symbol` + optional `sec_type` with the central parser."""
    sec_type = args.get("sec_type")
    if sec_type is not None and not isinstance(sec_type, str):
        raise DataValidationError("sec_type must be a string")
    return parse_symbol(_text_arg(args, "symbol"), sec_type, allowed=allowed)


def _text_arg(args: dict[str, Any], name: str) -> str:
    """A required, non-empty string argument."""
    value = args.get(name)
    if not isinstance(value, str) or not value.strip():
        raise DataValidationError(f"{name} is required and must be a non-empty string")
    return value


def _date_arg(args: dict[str, Any], name: str, default: date) -> date:
    try:
        return date.fromisoformat(args[name]) if args.get(name) else default
    except (TypeError, ValueError) as exc:
        raise DataValidationError(f"{name} must use YYYY-MM-DD") from exc


def _datetime_arg(args: dict[str, Any], name: str, default: datetime) -> datetime:
    try:
        return datetime.fromisoformat(args[name]) if args.get(name) else default
    except (TypeError, ValueError) as exc:
        raise DataValidationError(f"{name} must be an ISO date or datetime") from exc


def _int_arg(args: dict[str, Any], name: str, default: int) -> int:
    value = args.get(name)
    if value is None:
        return default
    try:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError(value)
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise DataValidationError(f"{name} must be an integer") from exc


def _symbols_arg(args: dict[str, Any]) -> list[ParsedSymbol]:
    raw = args.get("symbols") or []
    if not isinstance(raw, str) and not (
        isinstance(raw, list) and all(isinstance(item, str) for item in raw)
    ):
        raise DataValidationError("symbols must be a list of strings")
    return parse_symbol_list(raw)


async def _tool_get_last_price(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, PRICE_TYPES)
    provider = args.get("provider")
    quote = await _price_service().get_latest_price(symbol, provider_name=provider)
    if not quote:
        return _text_content(f"No price data found for {symbol.canonical}")
    return _text_content(quote.model_dump())


async def _tool_get_historical_prices(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, PRICE_TYPES)
    interval = args.get("interval", "1d")
    provider = args.get("provider")
    end = _datetime_arg(args, "end_date", datetime.now(UTC))
    start = _datetime_arg(args, "start_date", end - timedelta(days=30))

    async def load() -> Any:
        bars = await _price_service().get_historical_prices(
            symbol,
            interval,
            start,
            end,
            provider_name=provider,
        )
        return _cache_data([b.model_dump() for b in bars])

    bars = await cached_call(
        "prices:history",
        symbol,
        {
            "interval": interval,
            "provider": provider,
            "start": args.get("start_date"),
            "end": args.get("end_date"),
        },
        load,
        refresh=args.get("refresh", False),
    )
    if not bars:
        return _text_content(f"No historical data found for {symbol.canonical}")
    return _text_content(bars)


async def _tool_get_option_chain(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, OPTION_CHAIN_TYPES)
    expiry_str = args.get("expiry")
    if not expiry_str and symbol.sec_type == "future":
        raise DataValidationError("expiry is required for a futures option chain")
    expiry = _date_arg(args, "expiry", date.today())
    provider = args.get("provider")
    trading_class = args.get("trading_class") if symbol.sec_type == "future" else None

    async def load() -> Any:
        chain = await _options_service().get_option_chain(
            symbol, expiry, provider_name=provider, trading_class=trading_class
        )
        return _cache_data(chain.model_dump())

    chain = await cached_call(
        "options:chain",
        symbol,
        {"expiry": expiry_str, "provider": provider, "trading_class": trading_class},
        load,
        refresh=args.get("refresh", False),
    )
    return _text_content(chain)


def _option_range_args(args: dict[str, Any]) -> dict[str, Any]:
    """Normalize MCP range arguments before the shared service validates the window."""
    result: dict[str, Any] = {}
    for key, target in (("from", "from_date"), ("to", "to_date")):
        value = args.get(key)
        if value is not None:
            try:
                result[target] = date.fromisoformat(value)
            except (TypeError, ValueError) as exc:
                raise DataValidationError(f"Invalid {key} date") from exc
    for key in ("dte_min", "dte_max"):
        value = args.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int):
                raise DataValidationError(f"{key} must be an integer")
            result[key] = value
    provider = args.get("provider")
    if provider is not None and not isinstance(provider, str):
        raise DataValidationError("provider must be a string")
    result["provider_name"] = provider.lower() if isinstance(provider, str) else None
    return result


async def _tool_get_option_chains(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, OPTION_CHAIN_TYPES)
    params = _option_range_args(args)
    try:
        bounds = {
            key: Decimal(str(args[key])) if key in args else None
            for key in ("min_strike", "max_strike")
        }
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise DataValidationError("Invalid option strike bounds") from exc
    lower, upper = validate_range_strikes(bounds["min_strike"], bounds["max_strike"])
    right = args.get("right")
    if right is not None and right not in ("call", "put"):
        raise DataValidationError("right must be call or put")
    market_data_type = args.get("market_data_type")
    if market_data_type is not None and (
        isinstance(market_data_type, bool) or not isinstance(market_data_type, int)
    ):
        raise DataValidationError("market_data_type must be an integer")
    allow_partial = args.get("allow_partial", False)
    if not isinstance(allow_partial, bool):
        raise DataValidationError("allow_partial must be a boolean")
    window = resolve_option_window(
        params.get("from_date"), params.get("to_date"),
        params.get("dte_min"), params.get("dte_max"),
    )

    async def load() -> Any:
        result = await _options_service().get_option_chain_range(
            symbol, from_date=window.start, to_date=window.end,
            min_strike=lower, max_strike=upper, right=right,
            market_data_type=market_data_type,
            provider_name=params["provider_name"], allow_partial=allow_partial,
        )
        if result.partial:
            response_meta.current().skip_cache = True
        return result.model_dump(mode="json", by_alias=True)

    data = await cached_call(
        "options:chains", symbol,
        {"from": window.start, "to": window.end, "min_strike": lower,
         "max_strike": upper, "right": right, "market_data_type": market_data_type,
         "provider": params["provider_name"], "format": "json", "allow_partial": allow_partial},
        load, refresh=args.get("refresh", False),
    )
    return _text_content(data)


async def _tool_get_option_expirations(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, OPTION_CHAIN_TYPES)
    params = _option_range_args(args)
    window = resolve_option_window(
        params.get("from_date"), params.get("to_date"),
        params.get("dte_min"), params.get("dte_max"),
    )

    async def load() -> Any:
        entries = await _options_service().get_option_expirations(
            symbol, from_date=window.start, to_date=window.end,
            provider_name=params["provider_name"],
        )
        return [entry.model_dump(mode="json") for entry in entries]

    data = await cached_call(
        "options:expirations", symbol,
        {"from": window.start, "to": window.end,
         "provider": params["provider_name"], "format": "json"},
        load, refresh=args.get("refresh", False),
    )
    return _text_content(data)


async def _tool_get_option_quote(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, OPTION_UNDERLYING_TYPES)
    option_id = strip_option_prefix(_text_arg(args, "option_id"))
    provider = args.get("provider")
    quote = await _options_service().get_option_quote(
        symbol, option_id, provider_name=provider
    )
    return _text_content(quote.model_dump())


async def _tool_get_company_profile(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, PROFILE_TYPES)
    provider = args.get("provider")

    async def load() -> Any:
        profile = await _company_service().get_company_profile(
            symbol, provider_name=provider
        )
        return _cache_data(profile.model_dump())

    profile = await cached_call(
        "companies:profile",
        symbol,
        {"provider": provider},
        load,
        refresh=args.get("refresh", False),
    )
    return _text_content(profile)


async def _tool_search_companies(args: dict[str, Any]) -> dict[str, Any]:
    query = _text_arg(args, "query")
    provider = args.get("provider")

    async def load() -> Any:
        results = await _company_service().search_companies(
            query, provider_name=provider
        )
        return _cache_data([r.model_dump() for r in results])

    results = await cached_call(
        "companies:search",
        None,
        {"q": query, "provider": provider},
        load,
        refresh=args.get("refresh", False),
    )
    return _text_content(results)


async def _tool_get_company_news(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, COMPANY_TYPES)
    today = date.today()
    from_date = _date_arg(args, "from_date", today - timedelta(days=7))
    to_date = _date_arg(args, "to_date", today)
    limit = _int_arg(args, "limit", 20)
    if limit < 1:
        raise DataValidationError("limit must be at least 1")
    provider_name = args.get("provider")

    async def load() -> Any:
        articles = await _news_service().get_company_news(
            symbol, from_date, to_date, provider_name=provider_name, limit=limit
        )
        return _cache_data([a.model_dump() for a in articles])

    articles = await cached_call(
        "companies:news",
        symbol,
        {
            "from_date": args.get("from_date"),
            "to_date": args.get("to_date"),
            "limit": limit,
            "provider": provider_name,
        },
        load,
        refresh=args.get("refresh", False),
    )
    return _text_content(articles)


async def _tool_get_market_status(args: dict[str, Any]) -> dict[str, Any]:
    provider = args.get("provider")

    async def load() -> Any:
        status = await _price_service().get_market_status(provider_name=provider)
        return _cache_data(status.model_dump())

    status = await cached_call(
        "market-status",
        None,
        {"provider": provider},
        load,
        refresh=args.get("refresh", False),
    )
    return _text_content(status)


# ---------------------------------------------------------------------------
# Tool registry (MCP schema descriptors)
# ---------------------------------------------------------------------------


def _volatility_service() -> VolatilityService:
    return VolatilityService(get_registry())


async def _tool_get_implied_volatility(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, VOLATILITY_TYPES)

    async def load() -> Any:
        snapshot = await _volatility_service().get_implied_volatility(
            symbol,
            ric=args.get("ric"),
            provider_name=(args.get("provider") or "").lower() or None,
        )
        return snapshot.model_dump(mode="json")

    snapshot = await cached_call(
        "volatility:snapshot",
        symbol,
        {
            "ric": args.get("ric"),
            "provider": args.get("provider"),
        },
        load,
        refresh=args.get("refresh", False),
    )
    return _text_content(snapshot)


async def _tool_get_implied_volatility_history(args: dict[str, Any]) -> dict[str, Any]:
    end = _date_arg(args, "end_date", date.today())
    start = _date_arg(args, "start_date", end - timedelta(days=365))
    symbol = _symbol(args, VOLATILITY_TYPES)

    async def load() -> Any:
        history = await _volatility_service().get_implied_volatility_history(
            symbol,
            start,
            end,
            tenor_days=_int_arg(args, "tenor_days", 30),
            ric=args.get("ric"),
            provider_name=(args.get("provider") or "").lower() or None,
        )
        return history.model_dump(mode="json")

    history = await cached_call(
        "volatility:history",
        symbol,
        {
            "start": args.get("start_date"),
            "end": args.get("end_date"),
            "tenor_days": args.get("tenor_days"),
            "ric": args.get("ric"),
            "provider": args.get("provider"),
        },
        load,
        refresh=args.get("refresh", False),
    )
    return _text_content(history)


async def _tool_get_implied_volatility_stats(args: dict[str, Any]) -> dict[str, Any]:
    symbol = _symbol(args, VOLATILITY_TYPES)

    async def load() -> Any:
        stats = await _volatility_service().get_implied_volatility_stats(
            symbol,
            window=_int_arg(args, "window", 252),
            tenor_days=_int_arg(args, "tenor_days", 30),
            ric=args.get("ric"),
            provider_name=(args.get("provider") or "").lower() or None,
        )
        return stats.model_dump(mode="json")

    stats = await cached_call(
        "volatility:stats",
        symbol,
        {
            "window": args.get("window"),
            "tenor_days": args.get("tenor_days"),
            "ric": args.get("ric"),
            "provider": args.get("provider"),
        },
        load,
        refresh=args.get("refresh", False),
    )
    return _text_content(stats)


def _earnings_service() -> EarningsService:
    return earnings_service


async def _earnings_call(
    route_key: str, args: dict[str, Any], params: dict[str, Any], load: Any
) -> dict[str, Any]:
    # A bound ResponseMeta lets the cache backend skip stale answers.
    token = response_meta.begin()
    try:
        result = await cached_call(
            route_key, None, params, load, refresh=args.get("refresh", False)
        )
    finally:
        response_meta.end(token)
    return _text_content(result)


async def _tool_get_earnings_calendar(args: dict[str, Any]) -> dict[str, Any]:
    from app.api.routes_earnings import earnings_envelope

    symbols = _symbols_arg(args)
    today = earnings_today()
    start = _date_arg(args, "from_date", today - timedelta(days=30))
    end = _date_arg(args, "to_date", today + timedelta(days=90))
    provider = (args.get("provider") or "").lower() or None
    kind = args.get("kind") or "all"
    if kind not in ("all", "upcoming", "reported"):
        raise DataValidationError("kind must be one of all, upcoming, reported")

    async def load() -> Any:
        result = await _earnings_service().calendar(symbols, start, end, provider, kind)
        return earnings_envelope(result.events, result).model_dump(mode="json")

    return await _earnings_call(
        "earnings:calendar",
        args,
        {
            "symbols": ",".join(symbol.canonical for symbol in symbols),
            "from_date": args.get("from_date"),
            "to_date": args.get("to_date"),
            "kind": kind if kind != "all" else None,
            "provider": provider,
        },
        load,
    )


async def _tool_get_next_earnings(args: dict[str, Any]) -> dict[str, Any]:
    from app.api.routes_earnings import earnings_envelope, order_by_request

    symbols = _symbols_arg(args)
    provider = (args.get("provider") or "").lower() or None

    async def load() -> Any:
        result = await _earnings_service().next(symbols, provider)
        result.rows.sort(key=lambda row: row.symbol)  # canonical, cache-safe order
        return earnings_envelope(result.rows, result).model_dump(mode="json")

    response = await _earnings_call(
        "earnings:next",
        args,
        {
            "symbols": ",".join(symbol.canonical for symbol in symbols),
            "provider": provider,
        },
        load,
    )
    envelope = json.loads(response["content"][0]["text"])
    ordered = order_by_request(envelope, [symbol.canonical for symbol in symbols])
    return _text_content(ordered)


_SYMBOL_HELP = (
    "Symbol: AAPL (stock/ETF), I:SPX or ^SPX (index), F:ES or /ES (front-month "
    "future). Provider-native forms (.SPX, $SPX, ESc1) are rejected. Errors: "
    "501 CAPABILITY_NOT_SUPPORTED = not implemented for this provider and type; "
    "403 PROVIDER_NOT_ENTITLED = the provider subscription does not cover it."
)
_SYMBOL_PRICE = {"type": "string", "description": _SYMBOL_HELP}
_SYMBOL_UNDERLYING = {
    "type": "string",
    "description": "Underlying: AAPL (stock/ETF) or I:SPX / ^SPX (index). "
    "501 when the provider has no index option implementation.",
}
_SYMBOL_COMPANY = {
    "type": "string",
    "description": "Stock or ETF ticker, e.g. AAPL; index and future symbols are rejected.",
}
_SYMBOL_PROFILE = {
    "type": "string",
    "description": "Stock, ETF or well-known index, e.g. AAPL, XLK or I:SPX; futures are rejected.",
}
_SEC_TYPE = {
    "type": "string",
    "enum": ["stock", "etf", "index", "future"],
    "description": "Optional, case-insensitive; prefer the symbol prefix (F:, I:). "
    "Must agree with any prefix.",
}


TOOL_REGISTRY: list[dict[str, Any]] = [
    {
        "name": "get_last_price",
        "description": "Get the latest price quote for a stock, ETF, index or front-month future.",
        "inputSchema": {
            "type": "object",
            "required": ["symbol"],
            "properties": {
                "symbol": _SYMBOL_PRICE,
                "sec_type": _SEC_TYPE,
                "provider": {
                    "type": "string",
                    "description": "Price provider override (e.g. ibkr, ibkrweb, lseg)",
                },
            },
        },
    },
    {
        "name": "get_historical_prices",
        "description": "Get historical OHLCV price bars for a symbol.",
        "inputSchema": {
            "type": "object",
            "required": ["symbol"],
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Fetch live data and overwrite the cache.",
                },
                "symbol": _SYMBOL_PRICE,
                "interval": {
                    "type": "string",
                    "description": "Bar interval: 1m, 5m, 15m, 1h, 4h, 1d, 1w (default: 1d). Missing intervals are derived by aggregating smaller bars; derived bars carry source_interval.",
                },
                "start_date": {
                    "type": "string",
                    "format": "date",
                    "description": "ISO date string (default: 30 days ago)",
                },
                "end_date": {
                    "type": "string",
                    "format": "date",
                    "description": "ISO date string (default: today)",
                },
                "sec_type": _SEC_TYPE,
                "provider": {
                    "type": "string",
                    "description": "Price provider override (e.g. ibkr, ibkrweb, lseg)",
                },
            },
        },
    },
    {
        "name": "get_option_chain",
        "description": "Get all option contracts for a symbol on a given expiry date. Each contract includes option_root when known; an SPX/SPXW date can contain several contracts per strike and right.",
        "inputSchema": {
            "type": "object",
            "required": ["symbol", "expiry"],
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Fetch live data and overwrite the cache.",
                },
                "symbol": {
                    "type": "string",
                    "description": "Underlying: AAPL (stock/ETF), I:SPX / ^SPX (index), or F:ES (futures root). "
                    "501 when the provider does not support the underlying type.",
                },
                "expiry": {
                    "type": "string",
                    "format": "date",
                    "description": "Option expiry date (ISO format, e.g. 2024-01-19)",
                },
                "trading_class": {
                    "type": "string",
                    "description": "Futures option class (case-insensitive); ignored for other underlyings.",
                },
                "provider": {
                    "type": "string",
                    "description": "Options provider override (e.g. ibkr, ibkrweb, schwab)",
                },
            },
        },
    },
    {
        "name": "get_option_quote",
        "description": "Get a quote for a specific option contract, including its option_root when known (e.g. SPXW).",
        "inputSchema": {
            "type": "object",
            "required": ["symbol", "option_id"],
            "properties": {
                "symbol": _SYMBOL_UNDERLYING,
                "option_id": {
                    "type": "string",
                    "description": "Option contract identifier, e.g. AAPL240119C00150000; an O: prefix is accepted and stripped.",
                },
                "provider": {
                    "type": "string",
                    "description": "Options provider override (e.g. ibkr, ibkrweb, schwab)",
                },
            },
        },
    },
    {
        "name": "get_option_chains",
        "description": "Complete, bounded option chains for an inclusive ET date/DTE window. Both strikes are required. Default is fail-closed; allow_partial marks failed expiry/root entries.",
        "inputSchema": {
            "type": "object",
            "required": ["symbol", "min_strike", "max_strike"],
            "properties": {
                "refresh": {"type": "boolean", "default": False, "description": "Fetch live and refresh the cache"},
                "symbol": {"type": "string", "description": "Stock/ETF or index underlying; futures ranges return 501"},
                "from": {"type": "string", "format": "date", "description": "Inclusive ET start date (today by default)"},
                "to": {"type": "string", "format": "date", "description": "Required inclusive end date for date windows"},
                "dte_min": {"type": "integer", "description": "Inclusive minimum calendar-day DTE (0 by default)"},
                "dte_max": {"type": "integer", "description": "Required inclusive maximum calendar-day DTE for DTE windows"},
                "min_strike": {"type": "number", "description": "Required inclusive lower strike"},
                "max_strike": {"type": "number", "description": "Required inclusive upper strike"},
                "right": {"type": "string", "enum": ["call", "put"], "description": "Option side; omitted means both"},
                "market_data_type": {"type": "integer", "description": "IBKR market data type"},
                "provider": {"type": "string", "description": "Options provider override"},
                "allow_partial": {"type": "boolean", "default": False, "description": "Mark unavailable expiries instead of failing if at least one succeeds"},
            },
        },
    },
    {
        "name": "get_option_expirations",
        "description": "List complete expiry/root identities in an inclusive future-only ET date/DTE window without fetching quotes.",
        "inputSchema": {
            "type": "object",
            "required": ["symbol"],
            "properties": {
                "refresh": {"type": "boolean", "default": False, "description": "Fetch live and refresh the cache"},
                "symbol": {"type": "string", "description": "Stock/ETF or index underlying; futures listings return 501"},
                "from": {"type": "string", "format": "date", "description": "Inclusive ET start date (today by default)"},
                "to": {"type": "string", "format": "date", "description": "Required inclusive end date for date windows"},
                "dte_min": {"type": "integer", "description": "Inclusive minimum calendar-day DTE (0 by default)"},
                "dte_max": {"type": "integer", "description": "Required inclusive maximum calendar-day DTE for DTE windows"},
                "provider": {"type": "string", "description": "Options provider override"},
            },
        },
    },
    {
        "name": "get_company_profile",
        "description": "Get a profile of a stock, ETF or well-known index (name, description, exchange, currency, sector, industry, employees). Indices and ETF sector/description come from a curated reference table.",
        "inputSchema": {
            "type": "object",
            "required": ["symbol"],
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Fetch live data and overwrite the cache.",
                },
                "symbol": _SYMBOL_PROFILE,
                "provider": {
                    "type": "string",
                    "description": "Company data provider override (e.g. ibkr, ibkrweb, lseg)",
                },
            },
        },
    },
    {
        "name": "search_companies",
        "description": "Search for companies by name or ticker.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Fetch live data and overwrite the cache.",
                },
                "query": {"type": "string", "description": "Search term, e.g. Apple"},
                "provider": {
                    "type": "string",
                    "description": "Company data provider override (e.g. ibkr, ibkrweb, lseg)",
                },
            },
        },
    },
    {
        "name": "get_company_news",
        "description": "Get recent news articles for a company. Financial Datasets is limited to the 10 most recent articles.",
        "inputSchema": {
            "type": "object",
            "required": ["symbol"],
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Fetch live data and overwrite the cache.",
                },
                "symbol": _SYMBOL_COMPANY,
                "from_date": {
                    "type": "string",
                    "format": "date",
                    "description": "Start date (default: 7 days ago)",
                },
                "to_date": {
                    "type": "string",
                    "format": "date",
                    "description": "End date (default: today)",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max articles to return (default: 20)",
                },
                "provider": {
                    "type": "string",
                    "description": "News provider override (finnhub, ibkr, financialdatasets, mock)",
                },
            },
        },
    },
    {
        "name": "get_market_status",
        "description": "Get the current market status (open/closed/extended hours).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Fetch live data and overwrite the cache.",
                },
                "provider": {
                    "type": "string",
                    "description": "Price provider override; only polygon delivers a market status",
                },
            },
        },
    },
]

TOOL_REGISTRY.extend(
    [
        {
            "name": "get_implied_volatility",
            "description": "Underlying ATM implied volatility in four-place annualized decimal fractions; LSEG daily/hourly 30/60/90-day indices or IBKR live/delayed 30-day model. .U means OPRA, not futures.",
            "inputSchema": {
                "type": "object",
                "required": ["symbol"],
                "properties": {
                    "refresh": {
                        "type": "boolean",
                        "default": False,
                        "description": "Fetch live data and overwrite the cache.",
                    },
                    "symbol": _SYMBOL_PRICE,
                    "sec_type": _SEC_TYPE,
                    "ric": {
                        "type": "string",
                        "description": "LSEG-only explicit instrument override; bypasses market validation.",
                    },
                    "provider": {
                        "type": "string",
                        "description": "Volatility provider override (lseg, ibkr or ibkrweb).",
                    },
                },
            },
        },
        {
            "name": "get_implied_volatility_history",
            "description": "Daily underlying IV history in decimal fractions, ascending by date. Default 365 calendar days. IBKR only supports stock/ETF/index at tenor 30; LSEG also supports futures and tenors 60/90.",
            "inputSchema": {
                "type": "object",
                "required": ["symbol"],
                "properties": {
                    "refresh": {
                        "type": "boolean",
                        "default": False,
                        "description": "Fetch live data and overwrite the cache.",
                    },
                    "symbol": _SYMBOL_PRICE,
                    "start_date": {
                        "type": "string",
                        "format": "date",
                        "description": "Start date (default end minus 365 days).",
                    },
                    "end_date": {
                        "type": "string",
                        "format": "date",
                        "description": "End date (default today).",
                    },
                    "tenor_days": {
                        "type": "integer",
                        "enum": [30, 60, 90],
                        "default": 30,
                    },
                    "sec_type": _SEC_TYPE,
                    "ric": {
                        "type": "string",
                        "description": "LSEG-only explicit instrument override.",
                    },
                    "provider": {
                        "type": "string",
                        "description": "Volatility history provider override (lseg or ibkr; ibkrweb is snapshot-only).",
                    },
                },
            },
        },
        {
            "name": "get_implied_volatility_stats",
            "description": "IV Rank/Percentile on a 0–100 scale over the last window daily IV points (default 252). IVR is sensitive to outlier days; IVP is robust. Current/min/max IV are four-place decimal fractions. No outlier filtering.",
            "inputSchema": {
                "type": "object",
                "required": ["symbol"],
                "properties": {
                    "refresh": {
                        "type": "boolean",
                        "default": False,
                        "description": "Fetch live data and overwrite the cache.",
                    },
                    "symbol": _SYMBOL_PRICE,
                    "window": {
                        "type": "integer",
                        "minimum": 20,
                        "maximum": 756,
                        "default": 252,
                    },
                    "tenor_days": {
                        "type": "integer",
                        "enum": [30, 60, 90],
                        "default": 30,
                    },
                    "sec_type": _SEC_TYPE,
                    "ric": {
                        "type": "string",
                        "description": "LSEG-only explicit instrument override.",
                    },
                    "provider": {
                        "type": "string",
                        "description": "Volatility history provider override (lseg or ibkr; ibkrweb is snapshot-only).",
                    },
                },
            },
        },
    ]
)


_EARNINGS_SYMBOLS = {
    "type": "array",
    "items": {"type": "string"},
    "minItems": 1,
    "maxItems": 50,
    "description": 'Stock symbols, e.g. ["AAPL", "MSFT"]. ETFs are answered as '
    "not_applicable; index, future and option symbols are rejected.",
}
_REFRESH = {
    "type": "boolean",
    "default": False,
    "description": "Fetch live data and overwrite the cache.",
}

TOOL_REGISTRY.extend(
    [
        {
            "name": "get_earnings_calendar",
            "description": "Earnings events of up to 50 stocks in a date range, oldest first, with release time (bmo/amc/during/unknown), date_status as stated by the provider, EPS estimate/actual/surprise, revenue estimate/actual (earningsapi) and per-symbol status in meta.symbols. `kind` selects upcoming (announced, not yet reported), reported or all (default); upcoming events come from the upcoming provider, reported ones from the history provider. Upcoming dates are announced dates only; MDH never estimates. meta.stale is true when stored events were served because the provider failed or its request budget is exhausted.",
            "inputSchema": {
                "type": "object",
                "required": ["symbols"],
                "properties": {
                    "refresh": _REFRESH,
                    "symbols": _EARNINGS_SYMBOLS,
                    "from_date": {
                        "type": "string",
                        "format": "date",
                        "description": "First report date (default: today - 30 days).",
                    },
                    "to_date": {
                        "type": "string",
                        "format": "date",
                        "description": "Last report date (default: today + 90 days; max range 800 days).",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["all", "upcoming", "reported"],
                        "description": "Event filter: upcoming (announced, not yet reported), reported or all (default).",
                    },
                    "provider": {
                        "type": "string",
                        "description": "Earnings provider override (e.g. earningsapi, alphavantage).",
                    },
                },
            },
        },
        {
            "name": "get_next_earnings",
            "description": "Next announced earnings event per symbol, in request order: event or null, days_until (New York calendar days), last_reported (latest stored reported event) and status (ok, none_scheduled when no date is announced yet, not_applicable for ETFs). Served by the upcoming provider: a market-wide calendar provider needs at most one request, a per-symbol provider (earningsapi) uses its day-calendar window and requests only stocks the store cannot answer, within its request budget.",
            "inputSchema": {
                "type": "object",
                "required": ["symbols"],
                "properties": {
                    "refresh": _REFRESH,
                    "symbols": _EARNINGS_SYMBOLS,
                    "provider": {
                        "type": "string",
                        "description": "Earnings provider override (e.g. alphavantage).",
                    },
                },
            },
        },
    ]
)


TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {
    "get_last_price": _tool_get_last_price,
    "get_historical_prices": _tool_get_historical_prices,
    "get_option_chain": _tool_get_option_chain,
    "get_option_chains": _tool_get_option_chains,
    "get_option_expirations": _tool_get_option_expirations,
    "get_option_quote": _tool_get_option_quote,
    "get_company_profile": _tool_get_company_profile,
    "search_companies": _tool_search_companies,
    "get_company_news": _tool_get_company_news,
    "get_market_status": _tool_get_market_status,
    "get_implied_volatility": _tool_get_implied_volatility,
    "get_implied_volatility_history": _tool_get_implied_volatility_history,
    "get_implied_volatility_stats": _tool_get_implied_volatility_stats,
    "get_earnings_calendar": _tool_get_earnings_calendar,
    "get_next_earnings": _tool_get_next_earnings,
}
