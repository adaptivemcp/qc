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
from qc.domain.errors import AuthError, BudgetExceededError, InvalidArgumentsError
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
    server = build_server_http(runtime, token, cfg)
    log.info(
        "mcp http server starting",
        # `auth=` in a log line trips the redactor (it looks like a credential pair), so the
        # mode goes in its own field.
        fields={"detail": f"{cfg.host}:{cfg.port}", "verifier": mode},
    )
    server.run(transport="streamable-http")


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


def build_server_http(runtime: Runtime, token: str, cfg: Any) -> Any:
    """FastMCP server with bearer auth and a server-wide rate limit wired."""
    from collections import defaultdict

    from mcp.server.auth.settings import AuthSettings
    from pydantic import AnyHttpUrl

    from qc.mcp.schemas import TOOL_SPECS as specs

    service = QCService(runtime, transport="mcp-http")
    dispatch = build_dispatch(service)

    hits: dict[str, list[float]] = defaultdict(list)
    window = 60.0
    limit = float(cfg.rate_limit_per_minute)

    verifier, auth = _auth_for(token, cfg, AnyHttpUrl, AuthSettings)
    server = FastMCP(
        name="qc",
        instructions=INSTRUCTIONS,
        token_verifier=verifier,
        auth=auth,
        host=cfg.host,
        port=cfg.port,
        max_request_body_size=cfg.max_request_bytes,
    )

    rate_limited_guard = _rate_limit_guard(hits, window, limit)
    for spec in specs:
        _register(server, spec, dispatch, guard=rate_limited_guard)
    register_tools_metadata(server)
    advertise_only_implemented(server, resources=True)
    return server


#: One bucket, because this seam has no client identity to key a second one on.
_RATE_LIMIT_BUCKET = "server"


def _rate_limit_guard(
    hits: dict[str, list[float]],
    window: float,
    limit: float,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[str], None]:
    """Reject tool calls after ``limit`` invocations inside ``window``, server-wide.

    The budget is deliberately shared rather than per-client: the tool handler is handed the
    tool name, and the SDK's request context carries the JSON-RPC request, not the HTTP
    identity, so there is no client id at this seam. With the default static token every
    caller presents the same credential anyway, so "per-client" would have one member.
    SPEC 12.6 asks for per-client limits; the honest place for them is in front of the
    server (the gateway that terminates the caller's token) or an ASGI middleware where
    ``request.user.access_token.client_id`` still exists. Until one of those lands this is
    one budget for the process, and `docs/operations.md` says so instead of promising more.

    ``clock`` is injectable so the window can be tested without sleeping.
    """

    def guard(_tool: str) -> None:
        now = clock()
        hits[_RATE_LIMIT_BUCKET] = [t for t in hits[_RATE_LIMIT_BUCKET] if now - t < window]
        if len(hits[_RATE_LIMIT_BUCKET]) >= limit:
            raise BudgetExceededError(
                "server-wide rate limit exceeded; retry after the window",
                dimension="rate_limit",
            )
        hits[_RATE_LIMIT_BUCKET].append(now)

    return guard


def build_server(runtime: Runtime, *, transport: str = "mcp-stdio") -> Any:
    """Build a FastMCP server exposing exactly the v1 tool set."""
    service = QCService(runtime, transport=transport)
    dispatch = build_dispatch(service)
    server = FastMCP(name="qc", instructions=INSTRUCTIONS)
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
    and there is no logging or completion support at all. A client that trusts the block
    tries them and gets an error, which is a bug in the advertisement rather than in the
    client (qc#46).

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


def _register(server: Any, spec: Any, dispatch: dict[str, Any], guard: Any = None) -> None:
    """Register one tool with a strict schema derived from its model."""
    input_model = spec.input_model

    async def handler(**kwargs: Any) -> Any:
        import asyncio

        def call() -> dict[str, Any]:
            if guard is not None:
                guard(spec.name)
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
