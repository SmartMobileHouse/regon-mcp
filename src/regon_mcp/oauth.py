"""Sign-in for the hosted server: OAuth 2.1 whose only credential is a GUS key.

Claude connects through standard OAuth (dynamic client registration, PKCE).
The "account" a user signs in with is their own GUS BIR1 API key: they enter
it on a page served here, the key is checked with GUS once, and from then on
it travels only inside the tokens the client holds.

The server keeps no database. Client registrations, sign-in requests,
authorization codes and tokens are all sealed with one server secret
(``REGON_TOKEN_SECRET``): encrypted so nobody else can read them, and
authenticated so nobody can alter them. The only state kept is in memory: the
codes and refresh tokens already used, so each works once (forgotten when they
would have expired, and on restart).

Consequences of being stateless, accepted on purpose:
- A token cannot be revoked individually. Tokens expire (access: 1 hour,
  refresh: 30 days, renewed on use, and never beyond 90 days after the
  sign-in); rotating REGON_TOKEN_SECRET revokes all.
- A restart forgets which codes and refresh tokens were used; a used one
  could then be replayed until it expires.
"""

from __future__ import annotations

import hashlib
import html
import json
import secrets
import time
from typing import Optional
from urllib.parse import urlencode, urlparse

import anyio
from cryptography.fernet import Fernet, InvalidToken
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import Field
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import runtime
from .client import RegonClient, RegonConfig, TEST_KEY
from .errors import RegonAuthError, RegonError

ACCESS_TTL = 60 * 60
REFRESH_TTL = 30 * 24 * 60 * 60
# However often it is refreshed, a sign-in ends this long after the key was
# entered, so a stolen refresh token cannot be kept alive for ever.
MAX_SIGN_IN_AGE = 90 * 24 * 60 * 60
CODE_TTL = 2 * 60
SIGN_IN_TTL = 15 * 60

# Where a client may ask us to send the user back. Claude's web callback, and
# loopback addresses on any port for local clients such as Claude Code. Any
# other client is refused at registration, so a sign-in link can never hand a
# code to a site that could then use someone's key.
_EXACT_REDIRECTS = {"https://claude.ai/api/mcp/auth_callback"}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def redirect_allowed(uri: str) -> bool:
    if uri in _EXACT_REDIRECTS:
        return True
    parsed = urlparse(uri)
    return parsed.scheme == "http" and (parsed.hostname or "") in _LOOPBACK_HOSTS


def key_environment(key: str) -> str:
    """The public test key only works against GUS's test database."""
    return "test" if key == TEST_KEY else "prod"


def looks_like_key(key: str) -> bool:
    return 0 < len(key) <= 64 and key.isascii() and key.isalnum()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Sealer:
    """Seals small JSON payloads with the server secret (Fernet: AES + HMAC)."""

    def __init__(self, secret: str):
        try:
            self._fernet = Fernet(secret.encode())
        except (ValueError, TypeError):
            raise ValueError(
                "REGON_TOKEN_SECRET is not a valid key. Generate one with: "
                'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
            ) from None

    def seal(self, kind: str, payload: dict, ttl: Optional[int]) -> str:
        body = {"kind": kind, **payload}
        if ttl is not None:
            body["exp"] = int(time.time()) + ttl
        return self._fernet.encrypt(json.dumps(body, separators=(",", ":")).encode()).decode()

    def open(self, kind: str, sealed: str) -> Optional[dict]:
        """The payload, or None if it was not sealed by us, is another kind, or expired."""
        try:
            body = json.loads(self._fernet.decrypt(sealed.encode()))
        except (InvalidToken, ValueError, TypeError):
            return None
        if not isinstance(body, dict) or body.get("kind") != kind:
            return None
        if "exp" in body and body["exp"] < time.time():
            return None
        return body


class _Code(AuthorizationCode):
    gus_key: str = Field(repr=False)
    jti: str


class _Refresh(RefreshToken):
    gus_key: str = Field(repr=False)
    signed_in_at: int
    jti: str


class GusKeyProvider:
    """OAuth authorization server for the MCP SDK, backed by sealed values only."""

    def __init__(self, sealer: Sealer, public_url: str):
        self._sealer = sealer
        self.public_url = public_url.rstrip("/")
        self._used: dict[str, float] = {}  # used code/refresh id -> when it expires

    # ---- clients (RFC 7591 dynamic registration) ---------------------------
    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not redirect_allowed(str(uri)):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    "This server signs in only Claude (https://claude.ai/api/mcp/auth_callback) "
                    "and local clients on a loopback address.",
                )
        # Every client is public and proves itself with PKCE, as Claude does.
        # A client secret would add nothing, and the SDK cannot check one sent
        # by HTTP Basic alone.
        client_info.token_endpoint_auth_method = "none"
        client_info.client_secret = None
        client_info.client_secret_expires_at = None
        record = client_info.model_dump(mode="json", exclude={"client_id"}, exclude_none=True)
        # The client id *is* the sealed registration: nothing to store.
        client_info.client_id = self._sealer.seal("client", record, ttl=None)

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        record = self._sealer.open("client", client_id)
        if record is None:
            return None
        record.pop("kind")
        return OAuthClientInformationFull.model_validate({**record, "client_id": client_id})

    # ---- authorization -----------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self.public_url:
            raise AuthorizeError("invalid_target", "This server issues tokens only for itself.")
        pending = {
            "client": _digest(client.client_id),
            "client_name": (client.client_name or "")[:80],
            "redirect_uri": str(params.redirect_uri),
            "explicit": params.redirect_uri_provided_explicitly,
            "challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [],
        }
        request = self._sealer.seal("pending", pending, SIGN_IN_TTL)
        return f"{self.public_url}/sign-in?{urlencode({'request': request})}"

    def open_pending(self, request: str) -> Optional[dict]:
        return self._sealer.open("pending", request)

    def issue_code(self, pending: dict, gus_key: str) -> str:
        """The redirect URL that hands the client its authorization code."""
        fields = {k: pending[k] for k in ("client", "redirect_uri", "explicit", "challenge", "scopes")}
        code = self._sealer.seal(
            "code", {**fields, "key": gus_key, "jti": secrets.token_urlsafe(16)}, CODE_TTL
        )
        return construct_redirect_uri(pending["redirect_uri"], code=code, state=pending["state"])

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[_Code]:
        body = self._sealer.open("code", authorization_code)
        if body is None or body["client"] != _digest(client.client_id):
            return None
        if body["jti"] in self._used:
            return None  # each code works once
        return _Code(
            code=authorization_code,
            scopes=body["scopes"],
            expires_at=body["exp"],
            client_id=client.client_id,
            code_challenge=body["challenge"],
            redirect_uri=body["redirect_uri"],
            redirect_uri_provided_explicitly=body["explicit"],
            resource=self.public_url,
            gus_key=body["key"],
            jti=body["jti"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: _Code
    ) -> OAuthToken:
        now = time.time()
        self._mark_used(authorization_code.jti, authorization_code.expires_at)
        return self._tokens(
            client.client_id, authorization_code.gus_key, authorization_code.scopes, int(now)
        )

    def _mark_used(self, jti: str, expires_at: float) -> None:
        now = time.time()
        self._used = {j: exp for j, exp in self._used.items() if exp > now}
        self._used[jti] = expires_at

    # ---- tokens ------------------------------------------------------------
    def _tokens(
        self, client_id: str, gus_key: str, scopes: list[str], signed_in_at: int
    ) -> OAuthToken:
        payload = {"client": _digest(client_id), "key": gus_key, "scopes": scopes}
        remaining = signed_in_at + MAX_SIGN_IN_AGE - int(time.time())
        return OAuthToken(
            access_token=self._sealer.seal("access", payload, min(ACCESS_TTL, remaining)),
            expires_in=min(ACCESS_TTL, remaining),
            refresh_token=self._sealer.seal(
                "refresh",
                {**payload, "since": signed_in_at, "jti": secrets.token_urlsafe(16)},
                min(REFRESH_TTL, remaining),
            ),
            scope=" ".join(scopes) or None,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[_Refresh]:
        body = self._sealer.open("refresh", refresh_token)
        if body is None or body["client"] != _digest(client.client_id):
            return None
        if body["since"] + MAX_SIGN_IN_AGE <= time.time() or body["jti"] in self._used:
            return None
        return _Refresh(
            token=refresh_token,
            client_id=client.client_id,
            scopes=body["scopes"],
            expires_at=body["exp"],
            resource=self.public_url,
            gus_key=body["key"],
            signed_in_at=body["since"],
            jti=body["jti"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: _Refresh, scopes: list[str]
    ) -> OAuthToken:
        self._mark_used(refresh_token.jti, refresh_token.expires_at)  # rotation: one use each
        return self._tokens(
            client.client_id,
            refresh_token.gus_key,
            scopes or refresh_token.scopes,
            refresh_token.signed_in_at,
        )

    async def load_access_token(self, token: str) -> Optional[AccessToken]:
        body = self._sealer.open("access", token)
        if body is None:
            return None
        return AccessToken(
            token=token,
            client_id=body["client"],
            scopes=body["scopes"],
            expires_at=body["exp"],
            resource=self.public_url,
        )

    def key_for(self, access_token: str) -> Optional[str]:
        """The GUS key sealed inside a valid access token."""
        body = self._sealer.open("access", access_token)
        return None if body is None else body["key"]

    async def revoke_token(self, token) -> None:  # revocation is not offered
        return None


# ---- the sign-in page ------------------------------------------------------

def _verify_with_gus(key: str) -> None:
    """Log in to GUS with the key once, then log out. Raises RegonError."""
    config = RegonConfig(
        api_key=key, environment=key_environment(key), timeout=runtime.current().config.timeout
    )
    with RegonClient(config, trust_env=False) as client:
        client.login()


def _page(body: str, form_target: str = "", status: int = 200) -> HTMLResponse:
    # form-action must also allow the origin the form's redirect goes to, or
    # browsers block the hand-off back to the client.
    csp = (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
        f"frame-ancestors 'none'; form-action 'self' {form_target}".strip()
    )
    return HTMLResponse(
        _TEMPLATE.replace("{body}", body),
        status_code=status,
        headers={
            "Content-Security-Policy": csp,
            "X-Frame-Options": "DENY",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _form(request_value: str, pending: dict, error: str = "") -> HTMLResponse:
    redirect = urlparse(pending["redirect_uri"])
    app = html.escape(pending["client_name"] or redirect.hostname or "an application")
    alert = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
    body = f"""
<h1>Sign in with your GUS API key</h1>
<p><strong>{app}</strong> wants to look up companies in the Polish REGON register on your behalf.
You will be returned to <strong>{html.escape(redirect.hostname or "")}</strong>.</p>
{alert}
<form method="post" autocomplete="off">
  <input type="hidden" name="request" value="{html.escape(request_value)}">
  <label for="api_key">GUS BIR1 API key</label>
  <input id="api_key" name="api_key" type="password" required maxlength="64"
         autocomplete="off" spellcheck="false" aria-describedby="help">
  <p id="help" class="help">The key is free: request it by email from
  <a href="mailto:regon_bir@stat.gov.pl">regon_bir@stat.gov.pl</a>.
  To try the connector first, enter the public test key <code>{TEST_KEY}</code>;
  it returns anonymized test data only.</p>
  <button type="submit">Sign in</button>
</form>
<p class="small">Your key is checked with GUS once. It is then kept only inside the
encrypted sign-in token held by {app}; this server stores no copy.
<a href="https://github.com/SmartMobileHouse/regon-mcp/blob/main/PRIVACY.md">Privacy policy</a></p>
"""
    target = f"{redirect.scheme}://{redirect.netloc}"
    return _page(body, form_target=target, status=400 if error else 200)


def _expired() -> HTMLResponse:
    return _page(
        "<h1>This sign-in link has expired</h1>"
        "<p>Go back to the application you were connecting and start again.</p>",
        status=400,
    )


def sign_in_endpoint(provider: GusKeyProvider, address_of):
    """Starlette endpoint for GET and POST on the sign-in page."""

    async def endpoint(request: Request) -> Response:
        if request.method == "GET":
            sealed = request.query_params.get("request", "")
            pending = provider.open_pending(sealed)
            return _expired() if pending is None else _form(sealed, pending)

        form = await request.form()
        sealed = str(form.get("request", ""))
        key = str(form.get("api_key", "")).strip()
        pending = provider.open_pending(sealed)
        if pending is None:
            return _expired()
        if not looks_like_key(key):
            return _form(sealed, pending, "A GUS API key has letters and digits only. Check it and try again.")
        throttle = runtime.current().throttle
        if throttle is not None and not throttle.acquire(address_of(request)):
            return _form(sealed, pending, "Too many attempts right now. Wait a few seconds and try again.")
        try:
            await anyio.to_thread.run_sync(_verify_with_gus, key)
        except RegonAuthError:
            return _form(sealed, pending, "GUS did not accept this key. Check it and try again.")
        except RegonError:
            return _form(sealed, pending, "GUS could not be reached to check the key. Try again in a minute.")
        finally:
            if throttle is not None:
                throttle.release()
        return RedirectResponse(provider.issue_code(pending, key), status_code=302)

    return endpoint


_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Sign in: Polish Company Lookup</title>
<style>
  :root { color-scheme: light dark; font-family: system-ui, sans-serif; line-height: 1.5; }
  body { max-width: 34rem; margin: 3rem auto; padding: 0 1.25rem; }
  h1 { font-size: 1.4rem; }
  label { display: block; font-weight: 600; margin-top: 1.25rem; }
  input[type=password] { width: 100%; box-sizing: border-box; padding: .6rem; font: inherit;
    border: 1px solid #888; border-radius: .4rem; margin-top: .35rem; }
  button { margin-top: 1rem; padding: .6rem 1.4rem; font: inherit; font-weight: 600;
    border: 0; border-radius: .4rem; background: #1f3a38; color: #fff; cursor: pointer; }
  button:focus-visible, input:focus-visible, a:focus-visible { outline: 3px solid #e8a33d; outline-offset: 2px; }
  .help, .small { font-size: .9rem; opacity: .85; }
  .error { padding: .6rem .8rem; border-radius: .4rem; background: #fde7e7; color: #7a1010; }
  code { font-size: .95em; }
</style>
</head>
<body>
<main>{body}</main>
</body>
</html>
"""
