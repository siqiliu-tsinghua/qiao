"""qiao's authorization server: OAuth 2.1 with a single-owner gate.

FastMCP's ``OAuthProvider`` supplies the protocol surface — discovery metadata,
DCR, the authorize/token/revoke endpoints, PKCE enforcement. This subclass
supplies the parts it deliberately leaves open: where state lives, who is
allowed through, and what a token is bound to.

The gate is one password. qiao is single-user by design; "who are you" collapses
to "do you know the owner's password", and there is no upstream identity
provider in the picture (see SECURITY.md for why).

Three things here are not in the base class and are load-bearing:

* **The login interstitial.** ``authorize()`` is contractually a redirect, so it
  cannot render a password form. It parks the request and redirects to a local
  page, mirroring how FastMCP's own OAuthProxy stages its consent screen.
* **Audience binding (RFC 8707).** The base class carries a ``resource`` field
  but never fills it, so a token minted for another server is accepted as-is.
* **``iss`` on the authorization response (RFC 9207).** FastMCP emits this only
  on the OAuthProxy path; nothing adds it here.
"""

from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass, field

from urllib.parse import urlparse, urlunparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route

from fastmcp.server.auth import OAuthProvider

from qiao.passwords import verify_password
from qiao.store import Store

LOGIN_PATH = "/qiao/login"

DEFAULT_CODE_TTL = 5 * 60
DEFAULT_PENDING_TTL = 15 * 60
DEFAULT_ACCESS_TTL = 60 * 60
DEFAULT_REFRESH_TTL = 30 * 24 * 60 * 60

# Failed-login backoff. The gate is a single password on the public internet,
# so the cost of guessing has to grow.
MAX_FAILURES_BEFORE_LOCKOUT = 5
MAX_LOCKOUT_SECONDS = 900

# Ceilings on in-memory state, so a stranger hammering /authorize cannot grow
# the process without bound. Both are short-lived, so eviction is cheap.
MAX_PENDING = 200
MAX_CODES = 200


def _strip_query(url: str) -> str:
    """Drop query and fragment, and normalise the trailing slash."""
    parsed = urlparse(url)
    return urlunparse(parsed._replace(query="", fragment="")).rstrip("/")


def _has_query(url: str) -> bool:
    return bool(urlparse(url).query)


@dataclass
class _Pending:
    """An authorization request parked while the owner logs in."""

    client_id: str
    redirect_uri: AnyHttpUrl
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    state: str | None
    scopes: list[str] = field(default_factory=list)
    resource: str | None = None
    expires_at: float = 0.0


class QiaoOAuthProvider(OAuthProvider):
    """OAuth 2.1 authorization server gated on the owner's password."""

    def __init__(
        self,
        *,
        base_url: AnyHttpUrl | str,
        password_hash: str,
        db_path: str = "qiao_oauth.db",
        resource_base_url: AnyHttpUrl | str | None = None,
        required_scopes: list[str] | None = None,
        code_ttl: int = DEFAULT_CODE_TTL,
        pending_ttl: int = DEFAULT_PENDING_TTL,
        access_token_ttl: int = DEFAULT_ACCESS_TTL,
        refresh_token_ttl: int = DEFAULT_REFRESH_TTL,
        server_name: str = "qiao",
    ) -> None:
        super().__init__(
            base_url=base_url,
            resource_base_url=resource_base_url,
            required_scopes=required_scopes,
            # Connectors register themselves; without this the /register route
            # is not mounted at all and they cannot get a client_id.
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self._password_hash = password_hash
        self._store = Store(db_path)
        self._code_ttl = code_ttl
        self._pending_ttl = pending_ttl
        self._access_ttl = access_token_ttl
        self._refresh_ttl = refresh_token_ttl
        self._server_name = server_name

        self._pending: dict[str, _Pending] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._failures: tuple[int, float] = (0, 0.0)

    def close(self) -> None:
        self._store.close()

    # ------------------------------------------------------------------
    # Audience (RFC 8707)
    # ------------------------------------------------------------------

    def _server_resource(self) -> str | None:
        return str(self._resource_url) if self._resource_url else None

    def _resource_matches(self, requested: str) -> bool:
        server = self._server_resource()
        if server is None:
            return True
        if _has_query(server):
            # A server URL that carries query parameters is using them to mean
            # something; accepting a different set would let a client pick a
            # target we did not offer.
            return requested.rstrip("/") == server.rstrip("/")
        # ChatGPT appends its own query parameters to the resource URL, so an
        # exact comparison rejects a request that is actually for us.
        return _strip_query(requested) == _strip_query(server)

    def _check_resource(self, requested: str | None) -> None:
        """Reject a request aimed at a different resource server.

        A missing ``resource`` is allowed through: Claude's connector omits the
        parameter entirely, and requiring it would lock that client out. Tokens
        issued from such a request simply carry no audience — see SECURITY.md.
        """
        if requested is None:
            return
        if not self._resource_matches(requested):
            raise AuthorizeError(
                error="invalid_target",
                error_description="Resource does not match this server",
            )

    # ------------------------------------------------------------------
    # Owner gate
    # ------------------------------------------------------------------

    def _lockout_remaining(self) -> int:
        count, until = self._failures
        if count < MAX_FAILURES_BEFORE_LOCKOUT:
            return 0
        remaining = until - time.time()
        return int(remaining) + 1 if remaining > 0 else 0

    def _record_failure(self) -> None:
        count = self._failures[0] + 1
        until = 0.0
        if count >= MAX_FAILURES_BEFORE_LOCKOUT:
            backoff = min(2 ** (count - MAX_FAILURES_BEFORE_LOCKOUT), MAX_LOCKOUT_SECONDS)
            until = time.time() + backoff
        self._failures = (count, until)

    def _clear_failures(self) -> None:
        self._failures = (0, 0.0)

    # ------------------------------------------------------------------
    # Expiry sweeping
    # ------------------------------------------------------------------

    def _sweep(self) -> None:
        now = time.time()
        for key, pending in list(self._pending.items()):
            if pending.expires_at <= now:
                del self._pending[key]
        for key, code in list(self._codes.items()):
            if code.expires_at <= now:
                del self._codes[key]

    # ------------------------------------------------------------------
    # Clients
    # ------------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self._store.get_client(client_id)
        if data is None:
            return None
        return OAuthClientInformationFull.model_validate(data)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if client_info.client_id is None:
            raise ValueError("client_id is required")
        self._store.put_client(
            client_info.client_id, client_info.model_dump(mode="json", exclude_none=True)
        )

    # ------------------------------------------------------------------
    # Authorization
    # ------------------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Park the request and send the browser to the password page.

        Returning a local URL rather than the client's redirect_uri is what lets
        a password form exist at all: the base handler treats this return value
        as "where the browser goes next", not "the flow is finished".
        """
        if client.client_id is None:
            raise AuthorizeError(
                error="invalid_client", error_description="Client ID is required"
            )
        self._check_resource(params.resource)

        self._sweep()
        if len(self._pending) >= MAX_PENDING:
            raise AuthorizeError(
                error="temporarily_unavailable",
                error_description="Too many pending authorizations",
            )

        scopes = list(params.scopes or [])
        if client.scope:
            allowed = set(client.scope.split())
            scopes = [s for s in scopes if s in allowed]

        txn = secrets.token_urlsafe(32)
        self._pending[txn] = _Pending(
            client_id=client.client_id,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            code_challenge=params.code_challenge,
            state=params.state,
            scopes=scopes,
            resource=params.resource,
            expires_at=time.time() + self._pending_ttl,
        )
        base = str(self.base_url).rstrip("/")
        return f"{base}{LOGIN_PATH}?txn={txn}"

    def _complete_authorization(self, txn: str) -> str:
        """Mint a code for a parked request and build the client redirect."""
        pending = self._pending.pop(txn)

        self._sweep()
        if len(self._codes) >= MAX_CODES:
            oldest = min(self._codes, key=lambda k: self._codes[k].expires_at)
            del self._codes[oldest]

        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            client_id=pending.client_id,
            redirect_uri=pending.redirect_uri,
            redirect_uri_provided_explicitly=pending.redirect_uri_provided_explicitly,
            scopes=pending.scopes,
            expires_at=time.time() + self._code_ttl,
            code_challenge=pending.code_challenge,
            resource=pending.resource,
        )
        # RFC 9207: the value must equal the discovery document's `issuer`
        # byte for byte, so it comes from the same attribute the metadata does.
        return construct_redirect_uri(
            str(pending.redirect_uri),
            code=code,
            state=pending.state,
            iss=str(self.issuer_url),
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self._codes.get(authorization_code)
        if code is None:
            return None
        if code.expires_at <= time.time():
            del self._codes[authorization_code]
            return None
        if code.client_id != client.client_id:
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # One-time use: pop before doing anything else so a replayed code cannot
        # race a second token out of us.
        if self._codes.pop(authorization_code.code, None) is None:
            raise TokenError(
                error="invalid_grant", error_description="Authorization code is not valid"
            )

        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        now = time.time()
        self._store.put_access_token(
            access_token,
            authorization_code.client_id,
            authorization_code.scopes,
            now + self._access_ttl,
            authorization_code.resource,
        )
        self._store.put_refresh_token(
            refresh_token,
            authorization_code.client_id,
            authorization_code.scopes,
            now + self._refresh_ttl,
        )
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=self._access_ttl,
            scope=" ".join(authorization_code.scopes) or None,
            refresh_token=refresh_token,
        )

    # ------------------------------------------------------------------
    # Tokens
    # ------------------------------------------------------------------

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        stored = self._store.get_refresh_token(refresh_token)
        if stored is None:
            return None
        if stored.expires_at <= time.time():
            self._store.delete_refresh_token(refresh_token)
            return None
        if stored.client_id != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=stored.client_id,
            scopes=stored.scopes,
            expires_at=int(stored.expires_at),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        granted = list(refresh_token.scopes)
        if scopes:
            if not set(scopes).issubset(granted):
                raise TokenError(
                    error="invalid_scope",
                    error_description="Requested scopes exceed the original grant",
                )
            granted = list(scopes)

        # Rotate: the presented refresh token dies with this exchange.
        self._store.delete_refresh_token(refresh_token.token)

        access_token = secrets.token_urlsafe(32)
        new_refresh = secrets.token_urlsafe(32)
        now = time.time()
        self._store.put_access_token(
            access_token,
            refresh_token.client_id,
            granted,
            now + self._access_ttl,
            self._server_resource(),
        )
        self._store.put_refresh_token(
            new_refresh, refresh_token.client_id, granted, now + self._refresh_ttl
        )
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=self._access_ttl,
            scope=" ".join(granted) or None,
            refresh_token=new_refresh,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        stored = self._store.get_access_token(token)
        if stored is None:
            return None
        if stored.expires_at <= time.time():
            self._store.delete_access_token(token)
            return None
        # A token minted for another resource server must not work here. Tokens
        # with no recorded audience predate no such guarantee — they come from
        # clients that never sent `resource` — and are accepted.
        if stored.resource is not None and not self._resource_matches(stored.resource):
            return None
        return AccessToken(
            token=token,
            client_id=stored.client_id,
            scopes=stored.scopes,
            expires_at=int(stored.expires_at),
            resource=stored.resource,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        return await self.load_access_token(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._store.delete_access_token(token.token)
        self._store.delete_refresh_token(token.token)

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        patched: list[Route] = []
        metadata_endpoint = None
        for route in routes:
            if (
                isinstance(route, Route)
                and route.path == "/.well-known/oauth-authorization-server"
            ):
                rebuilt = self._metadata_route(route)
                metadata_endpoint = rebuilt.endpoint
                patched.append(rebuilt)
            elif isinstance(route, Route) and route.path == "/revoke":
                patched.append(
                    Route(
                        path=route.path,
                        endpoint=cors_middleware(self._handle_revoke, ["POST", "OPTIONS"]),
                        methods=["POST", "OPTIONS"],
                        name=route.name,
                    )
                )
            else:
                patched.append(route)
        patched.append(Route(LOGIN_PATH, self._handle_login, methods=["GET", "POST"]))
        if metadata_endpoint is not None:
            # Some clients probe OIDC discovery before, or instead of, RFC 8414 —
            # ChatGPT asks for this path several times per session. The MCP spec
            # accepts either mechanism, so the same document answers both.
            #
            # This is deliberately *not* a conformant OpenID Provider document:
            # qiao issues no ID tokens and publishes no JWKS, so the fields an
            # OIDC client would need are absent rather than invented. A client
            # that truly requires OpenID Connect should fall through on their
            # absence; one that just wanted the endpoints gets them.
            patched.append(
                Route(
                    path="/.well-known/openid-configuration",
                    endpoint=metadata_endpoint,
                    methods=["GET", "OPTIONS"],
                )
            )
        return patched

    def _metadata_route(self, original: Route) -> Route:
        """Rebuild the discovery document to describe what we actually do.

        The base document is accurate for the base class; two of our additions
        are invisible to it, and a client that reads the document is entitled to
        act on what it says.
        """
        assert self.base_url is not None
        # Endpoints come from base_url (where the routes are mounted); `issuer`
        # is the identity clients discovered us by, which RFC 8414 §3.3
        # requires the document to echo back.
        metadata = build_metadata(
            self.base_url,
            self.service_documentation_url,
            self.client_registration_options or ClientRegistrationOptions(),
            self.revocation_options or RevocationOptions(),
        )
        metadata.issuer = self.issuer_url or self.base_url
        # We add `iss` to every authorization response, so advertise it.
        metadata.authorization_response_iss_parameter_supported = True
        # Connectors are public clients using PKCE and hold no secret. The token
        # endpoint accepts them; listing only the client_secret_* methods
        # misdescribes what we support and may deter a conforming client.
        methods = list(metadata.token_endpoint_auth_methods_supported or [])
        if "none" not in methods:
            metadata.token_endpoint_auth_methods_supported = ["none", *methods]
        # Same for revocation: a client that authenticates with nothing at the
        # token endpoint authenticates with nothing here too (RFC 7009 §2.1).
        revoke_methods = list(metadata.revocation_endpoint_auth_methods_supported or [])
        if revoke_methods and "none" not in revoke_methods:
            metadata.revocation_endpoint_auth_methods_supported = ["none", *revoke_methods]

        return Route(
            path=original.path,
            endpoint=cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
            methods=["GET", "OPTIONS"],
            name=original.name,
        )

    async def _handle_revoke(self, request: Request) -> Response:
        """Revoke a token for a public client (RFC 7009).

        The SDK's handler requires ``client_secret``, which no connector has —
        they all register as public PKCE clients. The visible symptom is small
        (a 400 in the log) and the real one is not: **deleting a connector left
        its token working** until it expired on its own, while the owner
        reasonably believed access had been cut.
        """
        form = await request.form()
        client_id = str(form.get("client_id", ""))
        if not client_id:
            return JSONResponse(
                {"error": "invalid_client", "error_description": "client_id is required"},
                status_code=401,
            )
        client = await self.get_client(client_id)
        if client is None:
            return JSONResponse(
                {"error": "invalid_client", "error_description": "Unknown client"},
                status_code=401,
            )
        # A client that registered *with* a secret must still present it.
        if client.client_secret:
            presented = str(form.get("client_secret", ""))
            if not hmac.compare_digest(presented, client.client_secret):
                return JSONResponse(
                    {"error": "invalid_client", "error_description": "Bad client_secret"},
                    status_code=401,
                )

        token = str(form.get("token", ""))
        if token:
            # Either kind, without being told which: the hint is optional and
            # the store simply has nothing to delete for the other one.
            self._store.delete_access_token(token)
            self._store.delete_refresh_token(token)
        # RFC 7009 §2.2: an unknown token is not an error.
        return Response(status_code=200)

    # ------------------------------------------------------------------
    # Login page
    # ------------------------------------------------------------------

    async def _handle_login(self, request: Request) -> Response:
        if request.method == "GET":
            txn = request.query_params.get("txn", "")
            if not self._valid_txn(txn):
                return self._expired_page()
            return HTMLResponse(_login_page(self._server_name, txn, error=""))

        form = await request.form()
        txn = str(form.get("txn", ""))
        password = str(form.get("password", ""))

        if not self._valid_txn(txn):
            return self._expired_page()

        remaining = self._lockout_remaining()
        if remaining:
            return HTMLResponse(
                _login_page(
                    self._server_name,
                    txn,
                    error=f"Too many attempts. Try again in {remaining}s.",
                ),
                status_code=429,
            )

        if not verify_password(password, self._password_hash):
            self._record_failure()
            return HTMLResponse(
                _login_page(self._server_name, txn, error="Incorrect password."),
                status_code=401,
            )

        self._clear_failures()
        return RedirectResponse(self._complete_authorization(txn), status_code=302)

    def _valid_txn(self, txn: str) -> bool:
        self._sweep()
        return bool(txn) and txn in self._pending

    def _expired_page(self) -> HTMLResponse:
        return HTMLResponse(
            _message_page(
                self._server_name,
                "This login link has expired. Start the connection again from your client.",
            ),
            status_code=400,
        )


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


_PAGE = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    display: flex; align-items: center; justify-content: center;
    min-height: 100vh; margin: 0; padding: 24px; box-sizing: border-box;
    background: Canvas; color: CanvasText;
  }}
  .card {{ width: 100%; max-width: 360px; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  p.sub {{ opacity: .65; font-size: 14px; margin: 0 0 24px; }}
  p.err {{ color: #d33; font-size: 14px; margin: 0 0 16px; }}
  label {{ font-size: 14px; display: block; margin-bottom: 6px; }}
  input {{
    width: 100%; padding: 12px; font-size: 16px; box-sizing: border-box;
    border: 1px solid GrayText; border-radius: 8px;
    background: Field; color: FieldText;
  }}
  button {{
    width: 100%; padding: 12px; margin-top: 16px; font-size: 16px;
    border: 0; border-radius: 8px; cursor: pointer;
    background: AccentColor; color: AccentColorText;
  }}
</style>
</head>
<body><div class="card">{body}</div></body>
</html>
"""


def _login_page(server_name: str, txn: str, error: str) -> str:
    error_html = f'<p class="err">{_escape(error)}</p>' if error else ""
    body = f"""\
<h1>{_escape(server_name)}</h1>
<p class="sub">Enter the owner password to connect this client.</p>
{error_html}
<form method="POST">
  <input type="hidden" name="txn" value="{_escape(txn)}">
  <label for="password">Password</label>
  <input type="password" id="password" name="password" autofocus required
         autocomplete="current-password">
  <button type="submit">Authorize</button>
</form>"""
    return _PAGE.format(title=f"{_escape(server_name)} — Authorize", body=body)


def _message_page(server_name: str, message: str) -> str:
    body = f'<h1>{_escape(server_name)}</h1>\n<p class="sub">{_escape(message)}</p>'
    return _PAGE.format(title=_escape(server_name), body=body)
