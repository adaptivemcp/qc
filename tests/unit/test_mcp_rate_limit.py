"""The HTTP transport's rate limit is per authenticated client, enforced in ASGI.

SPEC 12.6 asks for per-client rate limits. The tool-handler seam has no client identity, so
the budget moved to a middleware that runs inside the SDK's `AuthenticationMiddleware`, where
`scope["user"].access_token.client_id` is the verified principal. Under OIDC each client gets
its own window; a static-token deployment has one credential, so its verifier returns one
client id and the budget is shared by construction rather than by special case.

These tests drive the middleware directly with crafted scopes, so they check the identity
keying and the window without starting a server or sleeping.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from qc.mcp.server import RateLimitMiddleware


def _user(client_id: str) -> AuthenticatedUser:
    return AuthenticatedUser(
        AccessToken(token="secret-token-value", client_id=client_id, scopes=["mcp"])
    )


def _scope(client_id: str | None = None) -> dict[str, Any]:
    scope: dict[str, Any] = {"type": "http", "path": "/mcp"}
    if client_id is not None:
        scope["user"] = _user(client_id)
    return scope


class _App:
    """Inner ASGI app that records how many requests actually reached MCP."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.calls += 1


def _request(
    middleware: RateLimitMiddleware, client_id: str | None = None
) -> tuple[_App, list[dict[str, Any]]]:
    """Run one request through the middleware; return the inner app and sent messages."""
    app = middleware.app
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(middleware(_scope(client_id), receive, send))
    return app, sent


def _middleware(limit: float, clock: Any = None) -> RateLimitMiddleware:
    from collections import defaultdict

    kwargs: dict[str, Any] = {"hits": defaultdict(list), "window": 60.0, "limit": limit}
    if clock is not None:
        kwargs["clock"] = clock
    return RateLimitMiddleware(_App(), **kwargs)


def test_two_clients_get_separate_budgets() -> None:
    middleware = _middleware(limit=1)

    _app, first = _request(middleware, "alice")
    assert first == []  # allowed, the inner app answered

    _app, second = _request(middleware, "alice")
    assert second[0]["status"] == 429

    # Bob is a different principal, so Alice's spent budget does not touch his.
    _app, third = _request(middleware, "bob")
    assert third == []


def test_the_static_token_shares_one_budget_without_a_special_case() -> None:
    # StaticTokenVerifier returns one client id for every caller, so keying on the id makes
    # the budget shared by construction — not by an `if mode == "static"` branch.
    middleware = _middleware(limit=1)

    assert _request(middleware, "static-client")[1] == []
    assert _request(middleware, "static-client")[1][0]["status"] == 429


def test_a_request_without_a_principal_uses_the_anonymous_bucket() -> None:
    middleware = _middleware(limit=1)

    assert _request(middleware, None)[1] == []
    assert _request(middleware, None)[1][0]["status"] == 429
    # An anonymous request does not spend an authenticated client's budget.
    assert _request(middleware, "alice")[1] == []


def test_the_window_slides_and_its_boundary_is_exclusive() -> None:
    now = [0.0]
    middleware = _middleware(limit=1, clock=lambda: now[0])

    assert _request(middleware, "alice")[1] == []

    now[0] = 59.999
    assert _request(middleware, "alice")[1][0]["status"] == 429

    # A hit exactly one window old is no longer counted (`now - t < window`).
    now[0] = 60.0
    assert _request(middleware, "alice")[1] == []


def test_a_refusal_is_429_with_retry_after_and_no_internals() -> None:
    middleware = _middleware(limit=1)
    _request(middleware, "alice")
    reached_before = middleware.app.calls
    app, sent = _request(middleware, "alice")

    start, body = sent
    assert start["status"] == 429
    headers = dict(start["headers"])
    assert headers[b"retry-after"] == b"60"
    payload = json.loads(body["body"])
    assert payload["error"] == "rate_limit_exceeded"
    # Nothing about the server, the policy or the data belongs in a refusal.
    assert set(payload) == {"error", "message"}
    # The refused request never reached the MCP layer.
    assert app.calls == reached_before


def test_the_wired_app_enforces_the_budget_end_to_end(tmp_path: Any) -> None:
    """The middleware is in the app the server actually serves, and runs after auth.

    This is the wiring the unit tests above cannot see: `build_http_app` appends the limit
    to the SDK's middleware list, and a request that reaches it with a valid static token is
    counted against that client. The second request is refused before the MCP layer.
    """
    from starlette.testclient import TestClient

    from qc.application.runtime import Runtime
    from qc.config.loader import McpHttpConfig
    from qc.mcp.server import build_http_app

    token = "a" * 32
    app = build_http_app(
        Runtime(root=tmp_path), token, McpHttpConfig(enabled=True, rate_limit_per_minute=1)
    )
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "rate-limit-test", "version": "0"},
        },
    }
    headers = {
        "accept": "application/json, text/event-stream",
        "authorization": f"Bearer {token}",
    }

    # The Host header must be a localhost name: the transport's DNS-rebinding guard rejects
    # TestClient's default `testserver` with 421.
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        first = client.post("/mcp", json=request, headers=headers)
        second = client.post("/mcp", json=request, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.headers["retry-after"] == "60"


def test_non_http_scopes_are_not_counted() -> None:
    from collections import defaultdict

    async def lifespan(scope: Any, receive: Any, send: Any) -> None:
        return None

    middleware = RateLimitMiddleware(
        lifespan, hits=defaultdict(list), window=60.0, limit=1, clock=lambda: 0.0
    )
    asyncio.run(middleware({"type": "lifespan"}, None, None))  # type: ignore[arg-type]
