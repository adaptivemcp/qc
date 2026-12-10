"""The configured request-body bound is enforced before the MCP layer.

`max_request_bytes` was only ever exercised by the config loader: a regression that stopped
the transport enforcing it would leave an oversized POST to be parsed and rejected as a tool
argument (or, worse, accepted) with nothing failing. SPEC 12.6 asks for bounded requests, and
`docs/mcp.md` states the bound, so this builds the real app — auth, session manager and the
SDK's body-limit middleware — and checks both outcomes.
"""

from __future__ import annotations

from pathlib import Path

from starlette.testclient import TestClient

from qc.application.runtime import Runtime
from qc.config.loader import McpHttpConfig
from qc.mcp.server import build_http_app

TOKEN = "a" * 32
HEADERS = {
    "accept": "application/json, text/event-stream",
    "authorization": f"Bearer {TOKEN}",
}

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "request-size-test", "version": "0"},
    },
}

#: Deliberately not valid JSON: the transport must refuse it on size, before any parsing —
#: that is the difference between "the bound works" and "the parser noticed a broken body".
OVERSIZED = b'{"padding":"' + b"x" * 4096


def _client(root: Path, max_request_bytes: int) -> TestClient:
    app = build_http_app(
        Runtime(root=root), TOKEN, McpHttpConfig(enabled=True, max_request_bytes=max_request_bytes)
    )
    # The Host header must be a localhost name: the transport's DNS-rebinding guard rejects
    # TestClient's default `testserver` with 421.
    return TestClient(app, base_url="http://127.0.0.1:8765")


def test_a_normal_request_passes_and_an_oversized_one_is_refused(tmp_path: Path) -> None:
    with _client(tmp_path, 1024) as client:
        ok = client.post("/mcp", json=INITIALIZE, headers=HEADERS)
        too_large = client.post(
            "/mcp", content=OVERSIZED, headers={**HEADERS, "content-type": "application/json"}
        )

    assert ok.status_code == 200
    assert too_large.status_code == 413
    assert too_large.text == "Request body too large"


def test_the_bound_is_the_configured_one_not_a_constant(tmp_path: Path) -> None:
    """The same bytes must be refused only by a bound they exceed.

    A hardcoded limit (or one read from the wrong setting) would pass the test above on this
    machine and still be wrong for an operator who declared a different window.
    """
    oversized_headers = {**HEADERS, "content-type": "application/json"}

    with _client(tmp_path / "tight", 1024) as client:
        refused = client.post("/mcp", content=OVERSIZED, headers=oversized_headers)

    with _client(tmp_path / "loose", 8192) as client:
        allowed = client.post("/mcp", content=OVERSIZED, headers=oversized_headers)

    assert refused.status_code == 413
    # Not a 413: the same body is out of bounds for one app and in bounds for the other. It
    # still fails parsing (the bytes are not JSON), which is a different, later refusal.
    assert allowed.status_code != 413
