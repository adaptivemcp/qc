"""MCP transport setup: stdio (default) and Streamable HTTP (SPEC 12.1).

Both transports share :class:`qc.mcp.service.QCService` and therefore the
same policy checks, budgets, and error envelope. HTTP mode requires
authentication and is denied unless explicitly enabled in config.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from mcp.server.fastmcp import FastMCP

from qc.application.runtime import Runtime
from qc.domain.errors import AuthError, InvalidArgumentsError
from qc.mcp.metadata import TOOLS_METADATA_EXTENSION, register_tools_metadata
from qc.mcp.schemas import TOOL_SPECS
from qc.mcp.service import QCService, build_dispatch, call_tool
from qc.observability.logging import get_logger, setup_logging

log = get_logger("mcp.transport")

#: Shared by both transports. Budgets are named here because the
#: ``tools-metadata`` document deliberately carries none (its ``budget`` field
#: is a *cost* the client spends against; QC's ceilings are time/row/query, see
#: qc.mcp.metadata).
INSTRUCTIONS = (
    "QueryCleaner/QC exposes bounded, policy-enforced data profiling and "
    "synthetic generation tools. Raw source rows are denied by default. All "
    "operations are budgeted (time/rows/queries, enforced server-side) and "
    "audited; server policy cannot be modified through tools. Adaptive hosts "
    "may read the resource dev.adaptivemcp://tools-metadata for advisory "
    "per-tool risk, ownership and approval suggestions."
)


def run_stdio(runtime: Runtime) -> None:
    """Serve MCP over stdio (default local AI-client transport)."""
    setup_logging(level="warning", json_output=True)
    server = build_server(runtime, transport="mcp-stdio")
    log.info("mcp stdio server starting")
    server.run(transport="stdio")


class StaticTokenVerifier:
    """Bearer-token verifier for a single pre-shared token (ADR-003).

    Compares in constant time; returns an AccessToken bound to this
    server's resource URL. Long-term this is meant to sit behind an
    OIDC-capable gateway; the static token is the v1 stopgap.
    """

    def __init__(self, token: str, *, client_id: str = "static-client") -> None:
        self._token = token
        self._client_id = client_id

    async def verify_token(self, token: str) -> Any:
        import secrets as pysecrets

        if not pysecrets.compare_digest(token, self._token):
            return None
        from mcp.server.auth.provider import AccessToken

        return AccessToken(token=token, client_id=self._client_id, scopes=["mcp"])


def run_http(runtime: Runtime) -> None:
    """Serve MCP over Streamable HTTP with required authentication.

    Refuses to start when auth is disabled or the token reference is
    missing (SPEC 12.1: remote mode must require authentication).
    """
    cfg = runtime.config.mcp_http
    if not cfg.enabled:
        raise InvalidArgumentsError("mcp.http.enabled is false; set it in qc.toml to serve HTTP")
    if not cfg.require_auth:
        raise AuthError(
            "refusing to start HTTP transport with require_auth=false; "
            "remote mode must require authentication (SPEC 12.1)"
        )
    mode = getattr(cfg, "mode", "static")
    if mode == "oidc":
        if cfg.oidc is None:  # pragma: no cover - rejected by config validation
            raise AuthError("mcp.http.mode is oidc but [mcp.http.oidc] is missing")
        if not cfg.oidc.issuer_url or not cfg.oidc.audience:
            raise AuthError("[mcp.http.oidc] needs issuer_url and audience")
        token = ""  # no shared secret in oidc mode; the verifier is the check
    else:
        if not cfg.auth_token_ref:
            raise AuthError(
                "mcp.http.auth_token_ref is not set; remote mode needs a token "
                "(e.g. env:QC_MCP_HTTP_TOKEN)"
            )
        # validate the token resolves *before* binding the port
        from qc.security.secrets import resolve_secret

        token = resolve_secret(cfg.auth_token_ref)
        if len(token) < 16:
            raise AuthError("HTTP auth token must be at least 16 characters")

    setup_logging(level="info", json_output=True)
    app = build_http_app(runtime, token, cfg)
    log.info(
        "mcp http server starting",
        # `auth=` in a log line trips the redactor (it looks like a credential pair), so the
        # mode goes in its own field.
        fields={"detail": f"{cfg.host}:{cfg.port}", "verifier": mode},
    )
    import uvicorn

    # Serving the app ourselves (rather than `server.run`) is what lets the rate-limit
    # middleware be inserted; the SDK's own runner builds its app privately.
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


def _auth_for(token: str, cfg: Any, any_http_url: Any, auth_settings: Any) -> tuple[Any, Any]:
    """Choose the token verifier and auth settings from `[mcp.http]`.

    `static` keeps the v1 shared token; `oidc` validates a JWT against the provider's JWKS
    and binds it to QC's audience (`validate_token_resource=True`), which is the difference
    between "some token was presented" and "a token minted for this server was presented".
    """
    if getattr(cfg, "mode", "static") == "oidc":
        from qc.mcp.oidc import JwtTokenVerifier

        oidc = cfg.oidc
        if oidc is None:  # pragma: no cover - rejected by config validation
            raise RuntimeError("oidc mode requires [mcp.http.oidc]")
        verifier = JwtTokenVerifier(
            issuer=oidc.issuer_url,
            audience=oidc.audience,
            required_scopes=oidc.required_scopes,
            jwks_uri=oidc.jwks_uri,
            cache_seconds=oidc.cache_seconds,
        )
        # `resource_server_url` must be an absolute URL, but an OAuth audience is just a
        # string (`qc-mcp` is a normal one). The verifier already pins `aud` exactly, so the
        # middleware's extra resource check is only added when the audience *is* a URL.
        audience_is_url = oidc.audience.startswith(("http://", "https://"))
        auth = auth_settings(
            issuer_url=any_http_url(oidc.issuer_url),
            resource_server_url=any_http_url(oidc.audience) if audience_is_url else None,
            validate_token_resource=audience_is_url,
        )
        return verifier, auth
    return (
        StaticTokenVerifier(token),
        auth_settings(
            issuer_url=any_http_url(f"http://{cfg.host}:{cfg.port}"),
            resource_server_url=None,
            validate_token_resource=False,
        ),
    )


class _QCFastMCP(FastMCP):
    """FastMCP that answers tool names it does not register with QC's own envelope.

    Excluded capabilities (`execute_sql`, `get_raw_rows`, …) must not be advertised in
    `tools/list`, so they are not registered — and the transport would then answer a probe
    with its bare ``Unknown tool: execute_sql``. The per-capability explanation
    (`docs/mcp.md`: "Requesting them returns `UNSUPPORTED_CAPABILITY`") never reached a
    client. Routing unregistered names through the dispatcher yields the documented envelope
    for exclusions and a stable `NOT_FOUND` for a typo, instead of transport text.
    """

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name not in self._tool_manager._tools:
            return _as_mcp_result(call_tool({}, name, arguments or {}))
        return await super().call_tool(name, arguments)


def _hide_validation_inputs() -> None:
    """Keep validation errors from echoing submitted values.

    FastMCP builds an argument model from each tool's signature and validates *before* the
    dispatcher runs, formatting the error itself. Pydantic's default message includes
    `input_value='…'`, which would put a submitted value (a profile id, a path, a cell) into
    the client-visible error — the opposite of `docs/mcp.md`. Hiding inputs leaves the field
    path and the constraint, and the dispatcher's own envelope still reports paths only.
    """
    from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase

    ArgModelBase.model_config["hide_input_in_errors"] = True


def build_server_http(runtime: Runtime, token: str, cfg: Any) -> Any:
    """FastMCP server with bearer auth. The rate limit wraps the ASGI app; see `build_http_app`."""
    from mcp.server.auth.settings import AuthSettings
    from pydantic import AnyHttpUrl

    from qc.mcp.schemas import TOOL_SPECS as specs

    _hide_validation_inputs()
    service = QCService(runtime, transport="mcp-http")
    dispatch = build_dispatch(service)

    verifier, auth = _auth_for(token, cfg, AnyHttpUrl, AuthSettings)
    server = _QCFastMCP(
        name="qc",
        instructions=INSTRUCTIONS,
        token_verifier=verifier,
        auth=auth,
        host=cfg.host,
        port=cfg.port,
        max_request_body_size=cfg.max_request_bytes,
    )

    for spec in specs:
        _register(server, spec, dispatch)
    register_tools_metadata(server)
    advertise_only_implemented(server, resources=True)
    return server


def _rate_limit_key(scope: dict[str, Any]) -> str:
    """The bucket key for one request: the verified client id, or the anonymous bucket.

    No key is invented from the raw credential: a token is not an identity, and a client
    that rotates tokens would otherwise get a fresh budget with each one.
    """
    token = getattr(scope.get("user"), "access_token", None)
    client_id = getattr(token, "client_id", None)
    return str(client_id) if client_id else "anonymous"


class RateLimitMiddleware:
    """HTTP 429 after ``limit`` requests per authenticated client inside ``window``.

    This is the per-client enforcement SPEC 12.6 asks for, and it lives here because this is
    the first seam where a client identity exists: the tool handler only sees the tool name,
    while the ASGI scope carries the ``AccessToken`` the verifier produced.

    It is appended to the app's middleware list, which Starlette applies outermost-first, so
    it runs *inside* the SDK's ``AuthenticationMiddleware`` and ``scope["user"]`` is already
    the verified principal. Keying on ``client_id`` makes the budget per-client under OIDC,
    and static-token deployments get one shared budget without a special case — their
    verifier returns the same client id for every caller, because there is only one
    credential to attribute.

    ``clock`` is injectable so the window is arithmetic in tests, not a sleep.
    """

    def __init__(
        self,
        app: Any,
        *,
        hits: dict[str, list[float]],
        window: float,
        limit: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self._hits = hits
        self._window = window
        self._limit = limit
        self._clock = clock

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        key = _rate_limit_key(scope)
        now = self._clock()
        recent = [t for t in self._hits[key] if now - t < self._window]
        if len(recent) >= self._limit:
            self._hits[key] = recent
            await self._reject(send)
            return
        recent.append(now)
        self._hits[key] = recent
        await self.app(scope, receive, send)

    async def _reject(self, send: Any) -> None:
        # Transport-level refusal: the request never reached the MCP layer, so there is no
        # JSON-RPC id to answer. The body names the limit and nothing about the server.
        body = json.dumps(
            {"error": "rate_limit_exceeded", "message": "rate limit exceeded; retry later"}
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"retry-after", str(max(1, int(self._window))).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def build_http_app(runtime: Runtime, token: str, cfg: Any) -> Any:
    """The Streamable HTTP ASGI app: FastMCP plus the per-client rate limit.

    `streamable_http_app()` already carries the SDK's ``AuthenticationMiddleware`` in its
    middleware list; appending puts this one *innermost*, so the authenticated client is in
    scope when it runs. `add_middleware` would insert it outermost and it would see no
    principal — the same mistake the tool-level guard had, in a different place.
    """
    from collections import defaultdict

    from starlette.middleware import Middleware

    app = build_server_http(runtime, token, cfg).streamable_http_app()
    app.user_middleware.append(
        Middleware(
            RateLimitMiddleware,
            hits=defaultdict(list),
            window=60.0,
            limit=float(cfg.rate_limit_per_minute),
        )
    )
    return app


def build_server(runtime: Runtime, *, transport: str = "mcp-stdio") -> Any:
    """Build a FastMCP server exposing exactly the v1 tool set."""
    _hide_validation_inputs()
    service = QCService(runtime, transport=transport)
    dispatch = build_dispatch(service)
    server = _QCFastMCP(name="qc", instructions=INSTRUCTIONS)
    for spec in TOOL_SPECS:
        _register(server, spec, dispatch)
    # Advisory adaptive policy, for hosts that read it (SEP-2133). Optional by
    # design: nothing in QC's own enforcement depends on a client seeing it.
    register_tools_metadata(server)
    advertise_only_implemented(server, resources=True)
    return server


def advertise_only_implemented(server: Any, *, resources: bool) -> None:
    """Advertise only the capabilities this server actually serves.

    FastMCP registers prompt, resource and completion handlers unconditionally, so the
    SDK's default capability block tells a client that QC supports prompts, logging and
    completions. It does not: prompts and templates are declined by design (SPEC 12.5),
    and there is no logging or completion support at all. A client that trusts an
    over-broad block asks for features that are not there — a bug in the advertisement
    rather than in the client (qc#46). Trimming the block is the fix; the SDK's prompt
    handler stays registered and answers an empty list, which is truthful, while the
    absent capability is what tells a client not to ask.

    `resources` is explicit because the answer depends on what was registered: QC serves
    exactly one resource (`dev.adaptivemcp://tools-metadata`), and the caller that
    registered it says so. A test compares this flag with what `resources/list` really
    returns.

    The same flag gates the **extension advertisement**: SEP-2133 says a server should
    declare `dev.adaptivemcp/tools-metadata` in `capabilities.extensions`, so a client can
    learn about the resource from `initialize` instead of probing. It is advertised only
    while the resource actually exists.
    """
    from mcp.types import ServerCapabilities

    inner = server._mcp_server
    original = inner.create_initialization_options

    def create_initialization_options(  # type: ignore[no-untyped-def]
        notification_options=None, experimental_capabilities=None
    ):
        options = original(notification_options, experimental_capabilities)
        capabilities = ServerCapabilities(
            tools=options.capabilities.tools,
            resources=options.capabilities.resources if resources else None,
        )
        if resources:
            # SEP-2133's extension identifier. `ServerCapabilities` carries it as an extra
            # field (the schema is open), so it is set rather than passed to the constructor.
            capabilities.extensions = {TOOLS_METADATA_EXTENSION: {}}  # type: ignore[attr-defined]
        options.capabilities = capabilities
        return options

    inner.create_initialization_options = create_initialization_options


def _register(server: Any, spec: Any, dispatch: dict[str, Any]) -> None:
    """Register one tool with a strict schema derived from its model."""
    input_model = spec.input_model

    async def handler(**kwargs: Any) -> Any:
        import asyncio

        def call() -> dict[str, Any]:
            return call_tool(dispatch, spec.name, kwargs)

        return _as_mcp_result(await asyncio.to_thread(call))

    handler.__name__ = spec.name
    handler.__doc__ = spec.description
    handler.__signature__ = _signature_for(input_model)  # type: ignore[attr-defined]
    server.tool(name=spec.name, description=spec.description, annotations=spec.annotations)(handler)


def _as_mcp_result(result: dict[str, Any]) -> Any:
    """Return a protocol-native error for an error envelope.

    QC keeps its structured envelope (stable ``error`` code + message), but a
    policy denial / budget cap / validation failure is a *tool-execution error*
    per MCP, not a success. Returning a ``CallToolResult`` with ``isError=True``
    (and the same envelope as ``structuredContent``) means standard MCP clients
    treat it as a failure, instead of having to sniff an in-band ``status``.
    """
    if result.get("status") != "error":
        return result
    from mcp.types import CallToolResult, TextContent

    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(result, indent=2))],
        structuredContent=result,
        isError=True,
    )


def _signature_for(model: Any) -> Any:
    """Build a signature matching the pydantic model fields."""
    import inspect

    fields = model.model_fields
    params = [
        inspect.Parameter(
            name=name,
            kind=inspect.Parameter.KEYWORD_ONLY,
            default=fieldInfo,
            annotation=fieldInfo.annotation,
        )
        for name, fieldInfo in fields.items()
    ]
    return inspect.Signature(params, return_annotation=dict)
