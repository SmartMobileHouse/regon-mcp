"""Sign-in for the hosted server: OAuth 2.1 whose only credential is a GUS key.

Claude connects through standard OAuth (dynamic client registration, PKCE).
The "account" a user signs in with is their own GUS BIR1 API key: they enter
it on a page served here, the key is checked with GUS once, and from then on
it travels only inside the tokens the client holds.

The server keeps no database. Client registrations, sign-in requests,
authorization codes and tokens are all sealed with one server secret
(``REGON_TOKEN_SECRET``): encrypted so nobody else can read them, and
authenticated so nobody can alter them, and each names this server. The only
state is in memory: the codes already used, and for each sign-in which refresh
token is current, so each code and refresh token works once.

Consequences of being stateless, accepted on purpose:
- A token cannot be revoked individually. Tokens expire (access: 1 hour,
  refresh: 30 days, renewed on use, and never beyond 90 days after the
  sign-in); rotating REGON_TOKEN_SECRET revokes all.
- A restart forgets that state; a spent code or refresh token could then be
  replayed until it expires.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import secrets
import time
from typing import Optional
from urllib.parse import parse_qs, quote, urlencode, urlparse

import anyio
from cryptography.fernet import Fernet, InvalidToken
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, Field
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
# code to a site that could then use someone's key. (IPv6 loopback is left out:
# the sign-in page's form-action policy cannot name it.)
_EXACT_REDIRECTS = {"https://claude.ai/api/mcp/auth_callback"}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1"}
_MAX_REDIRECTS = 5
_MAX_URI = 512
_MAX_CLIENT_ID = 2048
_STATE = re.compile(r"\A[\x20-\x7e]{0,256}\Z")  # RFC 6749 VSCHAR, bounded
_PUBLIC_PATH = re.compile(r"\A(/[A-Za-z0-9_-]+)+\Z")
# Remembered sign-ins (one small entry each). When full, new sign-ins are
# refused until entries expire; live ones are never dropped.
_MAX_SIGN_INS = 100_000
# Query names the server adds to a redirect; a client's own may not reuse them.
_RESPONSE_PARAMS = {"code", "state", "error", "error_description", "error_uri", "iss"}
# Characters Starlette's RedirectResponse leaves unencoded in a Location header.
_LOCATION_SAFE = ":/%#?=@[]!$&'()*+,;"


def _valid_challenge(challenge: str) -> bool:
    """An S256 challenge: the canonical unpadded base64url of 32 bytes."""
    if len(challenge) != 43:
        return False
    try:
        raw = base64.urlsafe_b64decode(challenge + "=")
    except (ValueError, TypeError):
        return False
    return len(raw) == 32 and base64.urlsafe_b64encode(raw).decode().rstrip("=") == challenge


def redirect_allowed(uri: str) -> bool:
    if len(uri) > _MAX_URI:
        return False
    if uri in _EXACT_REDIRECTS:
        return True
    parsed = urlparse(uri)
    return (
        parsed.scheme == "http"
        and (parsed.hostname or "") in _LOOPBACK_HOSTS
        and not parsed.fragment
        and not (set(parse_qs(parsed.query, keep_blank_values=True)) & _RESPONSE_PARAMS)
        # Only a URI that reaches the client byte for byte: the SDK rebuilds
        # the query and Starlette percent-encodes the Location header.
        and construct_redirect_uri(uri) == uri
        and quote(uri, safe=_LOCATION_SAFE) == uri
        and parsed.username is None
        and parsed.password is None
    )


def canonical_url(url: str) -> str:
    """One spelling per URL: lower-case host, no default port, no trailing slash."""
    return str(AnyHttpUrl(url)).rstrip("/")


# Paths the app itself serves at the host root; the endpoint cannot be one.
_RESERVED_PATHS = {"/authorize", "/token", "/register"}


def public_url(url: str) -> str:
    """The canonical public URL, or ValueError if it cannot be served as given.

    Error messages never repeat the URL: it might contain credentials.
    """
    if "?" in url or "#" in url:
        raise ValueError("the public URL must have no query or fragment")
    try:
        canonical = canonical_url(url)
    except ValueError:
        raise ValueError("the public URL is not a valid URL") from None
    parsed = urlparse(canonical)
    loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ValueError("the public URL must start with https://")
    if parsed.username or parsed.password or parsed.params:
        raise ValueError("the public URL must not contain credentials or parameters")
    if not _PUBLIC_PATH.match(parsed.path) or parsed.path in _RESERVED_PATHS:
        raise ValueError(
            "the public URL must end in a path of letters, digits, '-' and '_', "
            "such as https://mcp.example.com/regon (and not /authorize, /token or /register)"
        )
    return canonical


def key_environment(key: str) -> str:
    """The public test key only works against GUS's test database."""
    return "test" if key == TEST_KEY else "prod"


def looks_like_key(key: str) -> bool:
    return 0 < len(key) <= 64 and key.isascii() and key.isalnum()


def key_fingerprint(key: str) -> str:
    """Tells signed-in callers apart for rate limiting without holding the key."""
    return "key:" + _digest(key)[:24]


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

    def seal(self, kind: str, payload: dict, expires_at: Optional[int]) -> str:
        body = {"kind": kind, **payload}
        if expires_at is not None:
            body["exp"] = int(expires_at)
        return self._fernet.encrypt(json.dumps(body, separators=(",", ":")).encode()).decode()

    def open(self, kind: str, sealed: str) -> Optional[dict]:
        """The payload, or None if it was not sealed by us, is another kind, or expired."""
        try:
            body = json.loads(self._fernet.decrypt(sealed.encode()))
        except (InvalidToken, ValueError, TypeError):
            return None
        if not isinstance(body, dict) or body.get("kind") != kind:
            return None
        if "exp" in body and body["exp"] <= time.time():
            return None
        return body


class _Code(AuthorizationCode):
    gus_key: str = Field(repr=False)
    jti: str
    signed_in_at: int


class _Refresh(RefreshToken):
    gus_key: str = Field(repr=False)
    signed_in_at: int
    sign_in_id: str
    generation: int


class GusKeyProvider:
    """OAuth authorization server for the MCP SDK, backed by sealed values only."""

    def __init__(self, sealer: Sealer, public_url: str):
        self._sealer = sealer
        self.public_url = canonical_url(public_url)
        self._used_codes: dict[str, float] = {}  # code id -> when it expires
        # sign-in id -> (generation of its current refresh token, when it ends):
        # one entry per sign-in, so a spent refresh token is refused.
        self._sign_ins: dict[str, tuple[int, float]] = {}
        self._next_sweep = 0.0
        self._last_sweep = 0.0

    # Every sealed value names this server, so a value made by another
    # deployment that happens to share the secret is refused here.
    def _seal(self, kind: str, payload: dict, expires_at: Optional[int]) -> str:
        return self._sealer.seal(kind, {**payload, "aud": self.public_url}, expires_at)

    def _open(self, kind: str, sealed: str) -> Optional[dict]:
        body = self._sealer.open(kind, sealed)
        return body if body is not None and body.get("aud") == self.public_url else None

    def _sweep(self, now: float, full: bool = False) -> None:
        """Forget spent codes and sign-ins whose refresh token has expired.
        Runs at most once a minute, or every 5 seconds while the table is full."""
        # Pacing uses the monotonic clock, so a wall-clock jump cannot trigger
        # extra full scans; expiry comparisons use wall-clock ``now``.
        tick = time.monotonic()
        if tick < (self._last_sweep + 5 if full else self._next_sweep):
            return
        self._last_sweep = tick
        self._next_sweep = tick + 60
        self._used_codes = {j: exp for j, exp in self._used_codes.items() if exp > now}
        self._sign_ins = {i: v for i, v in self._sign_ins.items() if v[1] > now}

    def _make_room(self, now: float) -> None:
        """Ensure a new sign-in can be tracked, or refuse it."""
        self._sweep(now)
        if len(self._sign_ins) >= _MAX_SIGN_INS:
            self._sweep(now, full=True)
            if len(self._sign_ins) >= _MAX_SIGN_INS:
                raise TokenError("invalid_request", "Too many active sign-ins right now; try again later.")

    def _remember(self, sign_in_id: str, generation: int, refresh_expires_at: int) -> None:
        self._sign_ins[sign_in_id] = (generation, refresh_expires_at)

    # ---- clients (RFC 7591 dynamic registration) ---------------------------
    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(uri) for uri in client_info.redirect_uris or []]
        if not uris or len(uris) > _MAX_REDIRECTS or not all(map(redirect_allowed, uris)):
            raise RegistrationError(
                "invalid_redirect_uri",
                "This server signs in only Claude (https://claude.ai/api/mcp/auth_callback) "
                f"and local clients on a loopback address, with at most {_MAX_REDIRECTS} redirect URIs.",
            )
        # Every client is public and proves itself with PKCE, as Claude does.
        # A client secret would add nothing, and the SDK cannot check one sent
        # by HTTP Basic alone.
        client_info.token_endpoint_auth_method = "none"
        client_info.client_secret = None
        client_info.client_secret_expires_at = None
        client_info.client_name = (client_info.client_name or "")[:80] or None
        client_info.grant_types = [
            g for g in ("authorization_code", "refresh_token") if g in client_info.grant_types
        ]
        client_info.response_types = ["code"]
        # The client id *is* the sealed registration, holding only what is
        # needed later, so it stays small and nothing is stored.
        record = {
            "uris": uris,
            "name": client_info.client_name,
            "grants": client_info.grant_types,
            "issued": client_info.client_id_issued_at,
        }
        client_id = self._seal("client", record, expires_at=None)
        if len(client_id) > _MAX_CLIENT_ID:
            raise RegistrationError("invalid_client_metadata", "Registration is too large.")
        client_info.client_id = client_id

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        record = self._open("client", client_id)
        if record is None:
            return None
        return OAuthClientInformationFull(
            client_id=client_id,
            redirect_uris=record["uris"],
            client_name=record["name"],
            grant_types=record["grants"],
            response_types=["code"],
            token_endpoint_auth_method="none",
            client_id_issued_at=record["issued"],
        )

    # ---- authorization -----------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource:
            try:
                resource = canonical_url(params.resource)
            except ValueError:
                resource = None
            if resource != self.public_url:
                raise AuthorizeError("invalid_target", "This server issues tokens only for itself.")
        if not _valid_challenge(params.code_challenge):
            raise AuthorizeError("invalid_request", "code_challenge must be an S256 PKCE challenge.")
        if params.state is not None and not _STATE.match(params.state):
            raise AuthorizeError("invalid_request", "state must be at most 256 printable ASCII characters.")
        pending = {
            "client": _digest(client.client_id),
            "client_name": client.client_name or "",
            "redirect_uri": str(params.redirect_uri),
            "explicit": params.redirect_uri_provided_explicitly,
            "challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [],
        }
        request = self._seal("pending", pending, int(time.time()) + SIGN_IN_TTL)
        return f"{self.public_url}/sign-in?{urlencode({'request': request})}"

    def open_pending(self, request: str) -> Optional[dict]:
        return self._open("pending", request)

    def issue_code(self, pending: dict, gus_key: str) -> str:
        """The redirect URL that hands the client its authorization code."""
        fields = {k: pending[k] for k in ("client", "redirect_uri", "explicit", "challenge", "scopes")}
        code = self._seal(
            "code",
            {**fields, "key": gus_key, "jti": secrets.token_urlsafe(16), "since": int(time.time())},
            int(time.time()) + CODE_TTL,
        )
        return construct_redirect_uri(pending["redirect_uri"], code=code, state=pending["state"])

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[_Code]:
        body = self._open("code", authorization_code)
        if body is None or body["client"] != _digest(client.client_id):
            return None
        if body["jti"] in self._used_codes:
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
            signed_in_at=body["since"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: _Code
    ) -> OAuthToken:
        now = time.time()
        self._make_room(now)
        self._used_codes[authorization_code.jti] = authorization_code.expires_at
        sign_in_id = secrets.token_urlsafe(12)
        tokens, refresh_expires_at = self._tokens(
            client.client_id, authorization_code.gus_key, authorization_code.scopes,
            authorization_code.signed_in_at, sign_in_id, 0,
        )
        self._remember(sign_in_id, 0, refresh_expires_at)
        return tokens

    # ---- tokens ------------------------------------------------------------
    def _tokens(
        self, client_id: str, gus_key: str, scopes: list[str],
        signed_in_at: int, sign_in_id: str, generation: int,
    ) -> tuple[OAuthToken, int]:
        """A new token pair, and when its refresh token expires."""
        now = int(time.time())
        ends = signed_in_at + MAX_SIGN_IN_AGE  # read the clock once, cap both tokens
        access_expires_at = min(now + ACCESS_TTL, ends)
        refresh_expires_at = min(now + REFRESH_TTL, ends)
        payload = {"client": _digest(client_id), "key": gus_key, "scopes": scopes}
        refresh = {**payload, "since": signed_in_at, "sid": sign_in_id, "gen": generation}
        tokens = OAuthToken(
            access_token=self._seal("access", payload, access_expires_at),
            expires_in=max(access_expires_at - now, 0),
            refresh_token=self._seal("refresh", refresh, refresh_expires_at),
            scope=" ".join(scopes) or None,
        )
        return tokens, refresh_expires_at

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[_Refresh]:
        body = self._open("refresh", refresh_token)
        if body is None or body["client"] != _digest(client.client_id):
            return None
        if body["since"] + MAX_SIGN_IN_AGE <= time.time():
            return None
        current = self._sign_ins.get(body["sid"])
        if current is not None and current[0] != body["gen"]:
            return None  # already replaced: each refresh token works once
        return _Refresh(
            token=refresh_token,
            client_id=client.client_id,
            scopes=body["scopes"],
            expires_at=body["exp"],
            resource=self.public_url,
            gus_key=body["key"],
            signed_in_at=body["since"],
            sign_in_id=body["sid"],
            generation=body["gen"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: _Refresh, scopes: list[str]
    ) -> OAuthToken:
        now = time.time()
        if refresh_token.sign_in_id in self._sign_ins:
            self._sweep(now)
        else:  # not tracked (after a restart): it needs room like a new sign-in
            self._make_room(now)
        generation = refresh_token.generation + 1
        tokens, refresh_expires_at = self._tokens(
            client.client_id, refresh_token.gus_key, scopes or refresh_token.scopes,
            refresh_token.signed_in_at, refresh_token.sign_in_id, generation,
        )
        self._remember(refresh_token.sign_in_id, generation, refresh_expires_at)
        return tokens

    async def load_access_token(self, token: str) -> Optional[AccessToken]:
        body = self._open("access", token)
        if body is None:
            return None
        return AccessToken(
            token=token,
            client_id=body["client"],
            scopes=body["scopes"],
            expires_at=body["exp"],
            resource=body["aud"],
        )

    def key_for(self, access_token: str) -> Optional[str]:
        """The GUS key sealed inside a valid access token."""
        body = self._open("access", access_token)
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


_MAX_FORM_BYTES = 8 * 1024


async def _read_form(request: Request) -> Optional[dict]:
    """The sign-in form's two fields, read with a size cap; None if malformed.

    Only a small URL-encoded body is accepted (no multipart, no file
    uploads), and it is read before anything else is done with it.
    """
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_FORM_BYTES:
            return None
    try:
        fields = parse_qs(
            body.decode("ascii"), keep_blank_values=True, strict_parsing=True,
            max_num_fields=2, encoding="utf-8", errors="strict",
        )
    except (UnicodeDecodeError, ValueError):
        return None
    if set(fields) != {"request", "api_key"} or any(len(v) != 1 for v in fields.values()):
        return None
    return {name: values[0] for name, values in fields.items()}


def sign_in_endpoint(provider: GusKeyProvider, address_of):
    """Starlette endpoint for GET and POST on the sign-in page."""

    async def endpoint(request: Request) -> Response:
        if request.method == "GET":
            sealed = request.query_params.get("request", "")
            pending = provider.open_pending(sealed)
            return _expired() if pending is None else _form(sealed, pending)

        form = await _read_form(request)
        if form is None:
            return _page("<h1>This request could not be read</h1>", status=400)
        sealed, key = form["request"], form["api_key"].strip()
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
        # 303, not 302: the browser must follow with a GET, never re-post the key.
        return RedirectResponse(
            provider.issue_code(pending, key),
            status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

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
