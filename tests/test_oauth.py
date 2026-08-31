"""End-to-end tests for QiaoOAuthProvider.

These drive a real HTTP server rather than calling the provider directly: the
parts most likely to break are the ones the base class wires up (route mounting,
PKCE enforcement, the interstitial redirect), and those only exist over HTTP.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import uvicorn

from fastmcp.server import create_proxy

from qiao.oauth import QiaoOAuthProvider
from qiao.passwords import hash_password

PASSWORD = "correct-horse-battery-staple"
BACKEND = os.path.join(os.path.dirname(__file__), "fixtures", "echo_server.py")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


class Harness:
    """A running qiao instance plus a client that ignores the ambient proxy."""

    def __init__(self, base: str, provider: QiaoOAuthProvider) -> None:
        self.base = base
        self.provider = provider
        # trust_env=False matters: a SOCKS proxy in the environment will
        # otherwise swallow loopback traffic and the failure looks like the
        # server never started.
        self.http = httpx.Client(timeout=10, follow_redirects=False, trust_env=False)

    def register(self, **overrides) -> str:
        body = {
            "client_name": "test-client",
            "redirect_uris": ["http://localhost:9999/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
        body.update(overrides)
        r = self.http.post(f"{self.base}/register", json=body)
        assert r.status_code in (200, 201), r.text
        return r.json()["client_id"]

    def authorize(self, client_id: str, challenge: str | None, **extra) -> httpx.Response:
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "http://localhost:9999/callback",
            "state": "state&with#specials",
        }
        if challenge:
            params["code_challenge"] = challenge
            params["code_challenge_method"] = "S256"
        params.update(extra)
        return self.http.get(f"{self.base}/authorize", params=params)

    def login(self, login_url: str, password: str) -> httpx.Response:
        txn = parse_qs(urlparse(login_url).query)["txn"][0]
        return self.http.post(
            f"{self.base}/qiao/login", data={"txn": txn, "password": password}
        )

    def token(self, client_id: str, code: str, verifier: str, **extra) -> httpx.Response:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "http://localhost:9999/callback",
            "client_id": client_id,
            "code_verifier": verifier,
        }
        data.update(extra)
        return self.http.post(f"{self.base}/token", data=data)

    def full_login(self, resource: str | None = None, client_id: str | None = None) -> dict:
        """Run the whole dance and return the token response body.

        Pass ``client_id`` to log in again as a client that already registered,
        which is what a connector does when its token expires; leave it out to
        register a new one, which is what adding a connector does.
        """
        client_id = client_id or self.register()
        verifier, challenge = _pkce()
        extra = {"resource": resource} if resource else {}
        r = self.authorize(client_id, challenge, **extra)
        assert r.status_code == 302, r.text
        r = self.login(r.headers["location"], PASSWORD)
        assert r.status_code == 302, r.text
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        token_extra = {"resource": resource} if resource else {}
        r = self.token(client_id, code, verifier, **token_extra)
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
def harness(tmp_path):
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    provider = QiaoOAuthProvider(
        base_url=base,
        password_hash=hash_password(PASSWORD),
        db_path=str(tmp_path / "oauth.db"),
    )
    proxy = create_proxy(BACKEND, auth=provider)
    server = uvicorn.Server(
        uvicorn.Config(proxy.http_app(), host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    client = httpx.Client(timeout=1, trust_env=False)
    for _ in range(200):
        try:
            client.get(f"{base}/.well-known/oauth-authorization-server")
            break
        except Exception:
            time.sleep(0.05)
    else:
        raise RuntimeError("server did not start")

    h = Harness(base, provider)
    yield h

    h.http.close()
    server.should_exit = True
    thread.join(timeout=5)
    provider.close()


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_metadata_advertises_what_we_implement(harness):
    md = harness.http.get(
        f"{harness.base}/.well-known/oauth-authorization-server"
    ).json()
    assert md["authorization_response_iss_parameter_supported"] is True
    # Connectors are public PKCE clients; "none" must be offered.
    assert "none" in md["token_endpoint_auth_methods_supported"]
    assert md["code_challenge_methods_supported"] == ["S256"]
    assert md["registration_endpoint"].endswith("/register")


def test_unauthenticated_request_points_at_resource_metadata(harness):
    r = harness.http.post(
        f"{harness.base}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert r.status_code == 401
    header = r.headers["www-authenticate"]
    assert header.startswith("Bearer ")
    assert "resource_metadata=" in header

    url = header.split('resource_metadata="', 1)[1].split('"', 1)[0]
    assert harness.http.get(url).status_code == 200


# ---------------------------------------------------------------------------
# The owner gate
# ---------------------------------------------------------------------------


def test_authorize_redirects_to_login_not_to_client(harness):
    client_id = harness.register()
    _, challenge = _pkce()
    r = harness.authorize(client_id, challenge)
    assert r.status_code == 302
    location = r.headers["location"]
    assert "/qiao/login?txn=" in location
    # The client must not receive a code until the password is entered.
    assert "code=" not in location


def test_login_page_renders_a_password_form(harness):
    client_id = harness.register()
    _, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    page = harness.http.get(login_url)
    assert page.status_code == 200
    assert 'type="password"' in page.text
    # Mobile: the owner usually approves on a phone.
    assert "viewport" in page.text


def test_wrong_password_yields_no_code(harness):
    client_id = harness.register()
    _, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    r = harness.login(login_url, "wrong")
    assert r.status_code == 401
    assert "location" not in r.headers


def test_repeated_failures_lock_out(harness):
    client_id = harness.register()
    _, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    for _ in range(5):
        harness.login(login_url, "wrong")
    r = harness.login(login_url, "wrong")
    assert r.status_code == 429
    # Even the correct password is refused while locked out.
    assert harness.login(login_url, PASSWORD).status_code == 429


def test_unknown_transaction_is_rejected(harness):
    r = harness.http.post(
        f"{harness.base}/qiao/login", data={"txn": "nope", "password": PASSWORD}
    )
    assert r.status_code == 400
    assert "location" not in r.headers


# ---------------------------------------------------------------------------
# Authorization response
# ---------------------------------------------------------------------------


def test_successful_login_returns_code_state_and_iss(harness):
    client_id = harness.register()
    _, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    r = harness.login(login_url, PASSWORD)
    assert r.status_code == 302

    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code"]
    # State must survive verbatim, including characters that break naive
    # string concatenation.
    assert q["state"] == ["state&with#specials"]
    # RFC 9207 — and it must equal the issuer we advertise.
    md = harness.http.get(
        f"{harness.base}/.well-known/oauth-authorization-server"
    ).json()
    assert q["iss"] == [md["issuer"]]


def test_pkce_is_required(harness):
    client_id = harness.register()
    r = harness.authorize(client_id, challenge=None)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q.get("error") == ["invalid_request"]
    assert "code" not in q


# FastMCP deliberately answers invalid_grant with 401 rather than the 400 that
# RFC 6749 §5.2 specifies, reading the MCP spec's "invalid or expired tokens MUST
# receive a HTTP 401" as covering the token endpoint too. These tests pin that
# behaviour rather than the RFC, because it is what connectors will meet.
GRANT_REJECTED = 401


def test_wrong_verifier_is_rejected(harness):
    client_id = harness.register()
    _, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    code = parse_qs(
        urlparse(harness.login(login_url, PASSWORD).headers["location"]).query
    )["code"][0]
    r = harness.token(client_id, code, secrets.token_urlsafe(64))
    assert r.status_code == GRANT_REJECTED
    assert r.json()["error"] == "invalid_grant"


def test_authorization_code_is_single_use(harness):
    client_id = harness.register()
    verifier, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    code = parse_qs(
        urlparse(harness.login(login_url, PASSWORD).headers["location"]).query
    )["code"][0]

    assert harness.token(client_id, code, verifier).status_code == 200
    replay = harness.token(client_id, code, verifier)
    assert replay.status_code == GRANT_REJECTED
    assert replay.json()["error"] == "invalid_grant"


# ---------------------------------------------------------------------------
# Audience (RFC 8707)
# ---------------------------------------------------------------------------


def test_resource_for_another_server_is_refused(harness):
    client_id = harness.register()
    _, challenge = _pkce()
    r = harness.authorize(
        client_id, challenge, resource="https://evil.example.com/mcp"
    )
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q.get("error") == ["invalid_target"]


def test_resource_with_extra_query_params_is_accepted(harness):
    """ChatGPT appends its own query parameters to the resource URL."""
    client_id = harness.register()
    _, challenge = _pkce()
    r = harness.authorize(
        client_id, challenge, resource=f"{harness.base}/mcp?kb_name=X"
    )
    assert "/qiao/login?txn=" in r.headers["location"]


def test_missing_resource_is_allowed(harness):
    """Claude's connector omits `resource` entirely; requiring it locks it out."""
    body = harness.full_login(resource=None)
    assert body["access_token"]


def test_token_bound_to_this_server_carries_its_audience(harness):
    body = harness.full_login(resource=f"{harness.base}/mcp")
    token = harness.provider._store.get_access_token(body["access_token"])
    assert token is not None
    assert token.resource == f"{harness.base}/mcp"


async def test_token_minted_for_another_audience_is_not_honoured(harness):
    """The hole the base class leaves open: it accepts any token it issued.

    Reached through the store because /authorize refuses to mint one — the point
    is that validation does not rely on that single check.
    """
    expiry = time.time() + 3600
    harness.provider._store.put_access_token(
        "foreign", "c1", [], expiry, resource="https://evil.example.com/mcp"
    )
    harness.provider._store.put_access_token(
        "ours", "c1", [], expiry, resource=f"{harness.base}/mcp"
    )
    harness.provider._store.put_access_token("legacy", "c1", [], expiry, resource=None)

    assert await harness.provider.load_access_token("foreign") is None
    assert await harness.provider.load_access_token("ours") is not None
    # No audience recorded means the client never sent `resource` (Claude).
    assert await harness.provider.load_access_token("legacy") is not None


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def test_refresh_rotates_and_invalidates_the_old_token(harness):
    client_id = harness.register()
    verifier, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    code = parse_qs(
        urlparse(harness.login(login_url, PASSWORD).headers["location"]).query
    )["code"][0]
    first = harness.token(client_id, code, verifier).json()

    r = harness.http.post(
        f"{harness.base}/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
            "client_id": client_id,
        },
    )
    assert r.status_code == 200
    second = r.json()
    assert second["access_token"] != first["access_token"]
    assert second["refresh_token"] != first["refresh_token"]

    replay = harness.http.post(
        f"{harness.base}/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
            "client_id": client_id,
        },
    )
    assert replay.status_code == GRANT_REJECTED
    assert replay.json()["error"] == "invalid_grant"


def test_tokens_are_not_stored_in_the_clear(harness, tmp_path):
    body = harness.full_login()
    blob = (tmp_path / "oauth.db").read_bytes()
    assert body["access_token"].encode() not in blob
    assert body["refresh_token"].encode() not in blob


def test_tokens_survive_a_restart(tmp_path):
    """A new process must still honour tokens issued by the previous one."""
    db = str(tmp_path / "oauth.db")
    first = QiaoOAuthProvider(
        base_url="https://qiao.example.com",
        password_hash=hash_password(PASSWORD),
        db_path=db,
    )
    first._store.put_access_token(
        "tok", "client-1", ["a"], time.time() + 3600, resource=None
    )
    first.close()

    second = QiaoOAuthProvider(
        base_url="https://qiao.example.com",
        password_hash=hash_password(PASSWORD),
        db_path=db,
    )
    try:
        stored = second._store.get_access_token("tok")
        assert stored is not None
        assert stored.client_id == "client-1"
    finally:
        second.close()


# ---------------------------------------------------------------------------
# Passthrough
# ---------------------------------------------------------------------------


async def test_authorized_client_reaches_the_backend(harness):
    from fastmcp import Client
    from fastmcp.client.auth.bearer import BearerAuth

    body = harness.full_login()
    async with Client(f"{harness.base}/mcp", auth=BearerAuth(body["access_token"])) as c:
        tools = {t.name for t in await c.list_tools()}
        assert {"echo", "add"} <= tools
        assert (await c.call_tool("echo", {"text": "passthrough"})).content[
            0
        ].text == "passthrough"


# ---------------------------------------------------------------------------
# Revocation (RFC 7009)
# ---------------------------------------------------------------------------


def test_public_client_can_revoke_without_a_secret(harness):
    """Connectors are public PKCE clients; requiring client_secret means the
    owner deleting a connector never actually cuts off its token."""
    client_id = harness.register()
    verifier, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    code = parse_qs(
        urlparse(harness.login(login_url, PASSWORD).headers["location"]).query
    )["code"][0]
    body = harness.token(client_id, code, verifier).json()

    r = harness.http.post(
        f"{harness.base}/revoke",
        data={"token": body["access_token"], "client_id": client_id},
    )
    assert r.status_code == 200
    assert harness.provider._store.get_access_token(body["access_token"]) is None


def test_revoking_a_refresh_token_works_without_a_hint(harness):
    client_id = harness.register()
    verifier, challenge = _pkce()
    login_url = harness.authorize(client_id, challenge).headers["location"]
    code = parse_qs(
        urlparse(harness.login(login_url, PASSWORD).headers["location"]).query
    )["code"][0]
    body = harness.token(client_id, code, verifier).json()

    r = harness.http.post(
        f"{harness.base}/revoke",
        data={"token": body["refresh_token"], "client_id": client_id},
    )
    assert r.status_code == 200
    assert harness.provider._store.get_refresh_token(body["refresh_token"]) is None


def test_revoking_an_unknown_token_is_not_an_error(harness):
    """RFC 7009 §2.2 — the endpoint says 200 whether or not it knew the token."""
    client_id = harness.register()
    r = harness.http.post(
        f"{harness.base}/revoke", data={"token": "never-issued", "client_id": client_id}
    )
    assert r.status_code == 200


def test_revocation_still_requires_a_known_client(harness):
    r = harness.http.post(
        f"{harness.base}/revoke", data={"token": "x", "client_id": "not-registered"}
    )
    assert r.status_code == 401
    r = harness.http.post(f"{harness.base}/revoke", data={"token": "x"})
    assert r.status_code == 401


def test_metadata_offers_none_for_revocation_too(harness):
    md = harness.http.get(
        f"{harness.base}/.well-known/oauth-authorization-server"
    ).json()
    assert "none" in md["revocation_endpoint_auth_methods_supported"]


def test_oidc_discovery_path_serves_the_same_document(harness):
    """ChatGPT probes this path repeatedly; the MCP spec accepts either
    mechanism, so answering with the OAuth metadata is legitimate."""
    oauth = harness.http.get(
        f"{harness.base}/.well-known/oauth-authorization-server"
    )
    oidc = harness.http.get(f"{harness.base}/.well-known/openid-configuration")
    assert oidc.status_code == 200
    assert oidc.json() == oauth.json()


def test_oidc_document_does_not_claim_openid_capabilities(harness):
    """qiao issues no ID tokens and publishes no JWKS. Advertising either would
    invite a client to attempt a flow that cannot work."""
    md = harness.http.get(f"{harness.base}/.well-known/openid-configuration").json()
    for claimed in (
        "jwks_uri",
        "id_token_signing_alg_values_supported",
        "subject_types_supported",
        "userinfo_endpoint",
    ):
        assert claimed not in md, f"must not advertise {claimed}"
    assert "id_token" not in " ".join(md.get("response_types_supported", []))
