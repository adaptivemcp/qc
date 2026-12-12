"""OIDC bearer verification for the MCP HTTP server (SPEC 12.4, ADR-003).

Offline: the JWKS document is injected. What these tests pin is the validation order the
operations docs promise — signature, then claims, then scopes — plus the two properties a
naive verifier gets wrong: an algorithm taken from the token (``none``/HS256 bypass) and a
rotated key that a cached JWKS would keep rejecting.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from qc.mcp.oidc import JwtTokenVerifier

ISSUER = "https://idp.example.com"
AUDIENCE = "https://qc.example.com"
JWKS_URI = f"{ISSUER}/.well-known/jwks.json"


def _rsa_key() -> tuple[Any, dict[str, Any]]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = RSAAlgorithm.to_jwk(private.public_key(), as_dict=True)
    jwk.update({"kid": "rsa-1", "use": "sig", "alg": "RS256"})
    return private, jwk


def _ec_key() -> tuple[Any, dict[str, Any]]:
    private = ec.generate_private_key(ec.SECP256R1())
    jwk = ECAlgorithm.to_jwk(private.public_key(), as_dict=True)
    jwk.update({"kid": "ec-1", "use": "sig", "alg": "ES256"})
    return private, jwk


def _token(private: Any, *, kid: str, alg: str = "RS256", **overrides: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "user-1",
        "exp": now + 300,
        "iat": now,
        "scope": "qc:mcp profile:read",
        **overrides,
    }
    return jwt.encode(claims, private, algorithm=alg, headers={"kid": kid})


def _verifier(document: dict[str, Any], **kwargs: Any) -> JwtTokenVerifier:
    calls: list[str] = []

    def fetcher(url: str) -> dict[str, Any]:
        calls.append(url)
        if url.endswith("openid-configuration"):
            return {"issuer": ISSUER, "jwks_uri": JWKS_URI}
        return document

    verifier = JwtTokenVerifier(
        issuer=ISSUER,
        audience=AUDIENCE,
        required_scopes=["qc:mcp"],
        jwks_uri=JWKS_URI,
        fetcher=fetcher,
        **kwargs,
    )
    verifier.calls = calls  # type: ignore[attr-defined]
    return verifier


def _verify(verifier: JwtTokenVerifier, token: str) -> Any:
    return asyncio.run(verifier.verify_token(token))


def test_a_valid_rs256_token_is_accepted_with_its_scopes() -> None:
    private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})

    token = _verify(verifier, _token(private, kid="rsa-1"))

    assert token is not None
    assert token.client_id == "user-1"
    assert token.subject == "user-1"
    assert token.scopes == ["qc:mcp", "profile:read"]
    assert token.resource == AUDIENCE
    assert token.expires_at and token.expires_at > time.time()


def test_a_valid_es256_token_is_accepted() -> None:
    private, jwk = _ec_key()
    verifier = _verifier({"keys": [jwk]})

    token = _verify(verifier, _token(private, kid="ec-1", alg="ES256"))

    assert token is not None
    assert token.client_id == "user-1"


def test_an_expired_token_is_refused() -> None:
    private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})

    expired = _token(private, kid="rsa-1", exp=int(time.time()) - 3600)

    assert _verify(verifier, expired) is None


def test_a_token_for_another_audience_is_refused() -> None:
    private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})

    wrong = _token(private, kid="rsa-1", aud="https://other.example.com")

    assert _verify(verifier, wrong) is None


def test_a_token_from_another_issuer_is_refused() -> None:
    private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})

    wrong = _token(private, kid="rsa-1", iss="https://evil.example.com")

    assert _verify(verifier, wrong) is None


def test_the_client_identity_falls_back_to_azp_when_sub_is_absent() -> None:
    # Keycloak's light access token carries `azp` and no `sub`; falling back to a constant
    # would attribute every token to the same client.
    private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "azp": "qc-mcp",
        "exp": int(time.time()) + 300,
        "scope": "qc:mcp",
    }
    token = jwt.encode(claims, private, algorithm="RS256", headers={"kid": "rsa-1"})

    access = _verify(verifier, token)

    assert access is not None
    assert access.client_id == "qc-mcp"
    assert access.subject is None


def test_a_token_missing_a_required_scope_is_refused() -> None:
    private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})

    token = _token(private, kid="rsa-1", scope="profile:read")

    assert _verify(verifier, token) is None


def test_an_unsigned_or_hmac_token_is_refused_even_with_a_valid_claim_set() -> None:
    _, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "attacker",
        "exp": int(time.time()) + 300,
        "scope": "qc:mcp",
    }

    unsigned = jwt.encode(claims, key="", algorithm="none")
    hmac = jwt.encode(
        claims,
        key="a-shared-secret-long-enough-for-hs256",
        algorithm="HS256",
        headers={"kid": "rsa-1"},
    )

    assert _verify(verifier, unsigned) is None
    assert _verify(verifier, hmac) is None


def test_a_removed_key_keeps_verifying_until_the_cache_expires() -> None:
    """The documented revocation window, pinned.

    A key the provider removed is still trusted while the JWKS document it came in is fresh —
    that is what a cache *means* — and the window closes when `cache_seconds` elapses. If this
    test ever fails, either the cache stopped caching or the TTL stopped applying, and
    `operations.md` ("revocation is a TTL property") would be wrong.
    """
    old_private, old_jwk = _rsa_key()
    published: list[dict[str, Any]] = [{"keys": [old_jwk]}]
    calls: list[str] = []
    # A fake clock, not `sleep`: the window is a property of the TTL arithmetic, and a test
    # that waits 50 ms is a test that fails when the machine is busy — which it did.
    now = [1000.0]

    def fetcher(url: str) -> dict[str, Any]:
        calls.append(url)
        return published[-1]

    verifier = JwtTokenVerifier(
        issuer=ISSUER,
        audience=AUDIENCE,
        required_scopes=["qc:mcp"],
        jwks_uri=JWKS_URI,
        fetcher=fetcher,
        cache_seconds=60.0,
        clock=lambda: now[0],
    )
    token = _token(old_private, kid=old_jwk["kid"])

    assert _verify(verifier, token) is not None
    fetches = len(calls)

    # The provider rotates the key away. The cache is still fresh (one second later, well
    # inside 60), so the token keeps verifying and no fetch happens: this is the window, not
    # a bug.
    _, replacement = _rsa_key()
    published.append({"keys": [replacement]})
    now[0] += 1.0
    assert _verify(verifier, token) is not None
    assert len(calls) == fetches

    # Once the TTL elapses the next verification refetches, the key is gone, and the same
    # token is refused. The boundary is explicit: exactly at `expires_at` it is no longer
    # fresh (`now < expires_at`), so 60.0 seconds after the fetch is already outside.
    now[0] += 60.0
    assert _verify(verifier, token) is None
    assert len(calls) == fetches + 1


def test_the_jwks_is_cached_between_requests() -> None:
    private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})
    token = _token(private, kid="rsa-1")

    assert _verify(verifier, token) is not None
    assert _verify(verifier, token) is not None

    assert verifier.calls == [JWKS_URI]  # type: ignore[attr-defined]


def test_a_rotated_key_is_picked_up_by_refetching_once() -> None:
    old_private, old_jwk = _rsa_key()
    new_private, new_jwk = _rsa_key()
    new_jwk["kid"] = "rsa-2"
    documents = [{"keys": [old_jwk]}, {"keys": [new_jwk]}]
    calls: list[str] = []

    def fetcher(url: str) -> dict[str, Any]:
        calls.append(url)
        return documents[0] if len(calls) == 1 else documents[-1]

    verifier = JwtTokenVerifier(
        issuer=ISSUER,
        audience=AUDIENCE,
        required_scopes=["qc:mcp"],
        jwks_uri=JWKS_URI,
        fetcher=fetcher,
    )

    assert _verify(verifier, _token(old_private, kid="rsa-1")) is not None
    # The provider rotated: a new kid arrives while the cached document is still fresh.
    rotated = _token(new_private, kid="rsa-2")
    assert _verify(verifier, rotated) is not None
    assert len(calls) == 2


def test_a_signature_failure_under_a_known_kid_refetches_once() -> None:
    """Rotation *in place*: the provider republishes the same kid with new material.

    An unknown kid already triggers a refetch. The same kid with different bytes is the case that
    looked like a bad token: the cached key fails the signature, so one refetch is the only way to
    see the replacement. Rate-limited, so a hostile token cannot force a fetch per request.
    """
    old_private, old_jwk = _rsa_key()
    new_private, _unused = _rsa_key()
    new_jwk = RSAAlgorithm.to_jwk(new_private.public_key(), as_dict=True)
    new_jwk.update({"kid": old_jwk["kid"], "use": "sig", "alg": "RS256"})
    published: list[dict[str, Any]] = [{"keys": [old_jwk]}]
    calls: list[str] = []
    now = [1000.0]

    def fetcher(url: str) -> dict[str, Any]:
        calls.append(url)
        return published[-1]

    verifier = JwtTokenVerifier(
        issuer=ISSUER,
        audience=AUDIENCE,
        required_scopes=["qc:mcp"],
        jwks_uri=JWKS_URI,
        fetcher=fetcher,
        cache_seconds=300.0,
        clock=lambda: now[0],
    )

    # Warm the cache with the old material under `rsa-1`.
    assert _verify(verifier, _token(old_private, kid="rsa-1")) is not None
    assert len(calls) == 1

    # Same kid, new key: the cached key cannot verify it.
    published.append({"keys": [new_jwk]})
    token = _token(new_private, kid="rsa-1")
    assert _verify(verifier, token) is not None
    assert len(calls) == 2, "one refetch, then the retry succeeds"

    # A bogus signature within the refetch window is refused without another fetch.
    bogus = _token(old_private, kid="rsa-1")  # signed by the material that is no longer published
    assert _verify(verifier, bogus) is None
    assert len(calls) == 2, "an attacker-forced failure is rate-limited"


def test_the_jwks_uri_is_discovered_when_not_configured() -> None:
    private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})
    # Drop the configured URI: the verifier must read openid-configuration first.
    verifier._jwks_uri = None  # type: ignore[attr-defined]

    assert _verify(verifier, _token(private, kid="rsa-1")) is not None
    assert verifier.calls[:2] == [  # type: ignore[attr-defined]
        f"{ISSUER}/.well-known/openid-configuration",
        JWKS_URI,
    ]


def test_an_unknown_kid_does_not_loop_refetching() -> None:
    stranger_private, jwk = _rsa_key()
    verifier = _verifier({"keys": [jwk]})

    token = _token(stranger_private, kid="does-not-exist")

    assert _verify(verifier, token) is None
    # One fetch for the document plus one rotation attempt, then stop.
    assert len(verifier.calls) == 2  # type: ignore[attr-defined]


def test_unexpected_errors_are_reported_as_unauthenticated(
    caplog: pytest.LogCaptureFixture,
) -> None:
    verifier = _verifier({"keys": []})

    assert _verify(verifier, "not-a-jwt") is None


class TestConfig:
    def test_oidc_section_is_parsed(self, tmp_path) -> None:
        from qc.config.loader import load_config

        path = tmp_path / "qc.toml"
        path.write_text(
            "version = 1\n"
            "[mcp.http]\n"
            "enabled = true\n"
            'mode = "oidc"\n'
            "[mcp.http.oidc]\n"
            f'issuer_url = "{ISSUER}"\n'
            f'audience = "{AUDIENCE}"\n'
            'required_scopes = ["qc:mcp"]\n',
            encoding="utf-8",
        )
        cfg = load_config(path)
        assert cfg.mcp_http.mode == "oidc"
        assert cfg.mcp_http.oidc is not None
        assert cfg.mcp_http.oidc.issuer_url == ISSUER
        assert cfg.mcp_http.oidc.required_scopes == ["qc:mcp"]

    def test_oidc_mode_without_the_block_is_refused(self, tmp_path) -> None:
        from qc.config.loader import load_config
        from qc.domain.errors import InvalidArgumentsError

        path = tmp_path / "qc.toml"
        path.write_text(
            'version = 1\n[mcp.http]\nenabled = true\nmode = "oidc"\n', encoding="utf-8"
        )
        with pytest.raises(InvalidArgumentsError, match=r"mcp.http.oidc"):
            load_config(path)

    def test_the_http_server_wires_the_oidc_verifier_and_resource_binding(self, tmp_path) -> None:
        from mcp.server.auth.settings import AuthSettings
        from pydantic import AnyHttpUrl

        from qc.config.loader import load_config
        from qc.mcp.oidc import JwtTokenVerifier
        from qc.mcp.server import _auth_for

        path = tmp_path / "qc.toml"
        path.write_text(
            "version = 1\n"
            "[mcp.http]\n"
            "enabled = true\n"
            'mode = "oidc"\n'
            "[mcp.http.oidc]\n"
            f'issuer_url = "{ISSUER}"\n'
            f'audience = "{AUDIENCE}"\n',
            encoding="utf-8",
        )
        cfg = load_config(path).mcp_http

        verifier, auth = _auth_for("", cfg, AnyHttpUrl, AuthSettings)

        assert isinstance(verifier, JwtTokenVerifier)
        assert verifier.audience == AUDIENCE
        assert str(auth.resource_server_url).rstrip("/") == AUDIENCE
        # The binding that matters: a token minted for another service is refused.
        assert auth.validate_token_resource is True


def test_a_non_url_audience_does_not_break_startup(tmp_path) -> None:
    # OAuth audiences are strings; API identifiers like `qc-mcp` are the common case. The
    # verifier pins `aud` exactly, so the middleware's resource check is only usable when the
    # audience is an absolute URL — it must not be forced into `AnyHttpUrl`.
    from mcp.server.auth.settings import AuthSettings
    from pydantic import AnyHttpUrl

    from qc.config.loader import load_config
    from qc.mcp.oidc import JwtTokenVerifier
    from qc.mcp.server import _auth_for

    path = tmp_path / "qc.toml"
    path.write_text(
        "version = 1\n"
        "[mcp.http]\n"
        "enabled = true\n"
        'mode = "oidc"\n'
        "[mcp.http.oidc]\n"
        f'issuer_url = "{ISSUER}"\n'
        'audience = "qc-mcp"\n',
        encoding="utf-8",
    )
    cfg = load_config(path).mcp_http

    verifier, auth = _auth_for("", cfg, AnyHttpUrl, AuthSettings)

    assert isinstance(verifier, JwtTokenVerifier)
    assert auth.resource_server_url is None
    assert auth.validate_token_resource is False
