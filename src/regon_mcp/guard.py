"""What happens around every tool call: admission, the caller's key, errors.

The MCP SDK shows a ``ToolError``'s message to the caller and hides the text of
any other exception, so this module is the single place that decides what a
caller may see when something goes wrong.
"""

from __future__ import annotations

import functools
import json
from contextlib import contextmanager
from typing import Callable, Iterator, Optional, TypeVar

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from . import runtime
from .client import RegonClient, RegonConfig, TEST_KEY
from .oauth import key_environment, key_fingerprint
from .errors import RegonAuthError, RegonError, RegonProtocolError, RegonTransportError

_BUSY = (
    "Too many lookups right now, from you or from everyone together. "
    "Wait a few seconds and try again."
)
_CALLER_KEY_REJECTED = (
    "GUS no longer accepts the API key you signed in with, so no lookup was "
    "made. Disconnect and reconnect the connector to sign in with a valid key "
    "issued by GUS (regon_bir@stat.gov.pl)."
)
# First match wins, so subclasses come before RegonError.
_MESSAGES: list[tuple[type[Exception], str]] = [
    (
        RegonAuthError,
        "GUS rejected the API key, so no lookup was made. The server operator "
        "needs to check REGON_API_KEY and REGON_ENV: the public test key works "
        "only with REGON_ENV=test, a production USER_KEY only with REGON_ENV=prod.",
    ),
    (
        RegonTransportError,
        "Could not reach the GUS REGON service. This is usually a temporary "
        "outage or maintenance window on the GUS side; retry in a minute.",
    ),
    (
        RegonProtocolError,
        "The GUS REGON service returned a response this server could not read. "
        "Retry once; if it keeps failing, report it at "
        "https://github.com/SmartMobileHouse/regon-mcp/issues.",
    ),
    (RegonError, "The GUS REGON lookup failed; retry in a minute."),
]


def _headers(ctx: Optional[Context]):
    """Request headers, or None when not called over HTTP."""
    if ctx is None:
        return None
    try:
        return ctx.headers
    except ValueError:  # called outside a request (e.g. directly from Python)
        return None


def _user_key() -> Optional[str]:
    """The GUS key the caller signed in with, from their access token."""
    token = get_access_token()
    provider = runtime.current().auth
    if token is None or provider is None:
        return None  # stdio: the server's own configuration applies
    key = provider.key_for(token.token)
    if key is None:  # the SDK accepted the token a moment ago; it has just expired
        raise ValueError("Your sign-in has expired. Try again; the connector will renew it.")
    return key


def address_of(headers, client) -> Optional[str]:
    """Network address of a caller, used for per-caller throttling only."""
    if runtime.current().behind_proxy:
        # The proxy appends the address it saw, so only the last entry is
        # trustworthy; anything before it is whatever the client sent.
        last = (headers.get("x-forwarded-for") or "").rsplit(",", 1)[-1].strip()
        if last:
            return last[:64]
    return getattr(client, "host", None)


def _caller_id(ctx: Optional[Context]) -> Optional[str]:
    """Who a call counts against for per-caller throttling.

    A signed-in call is counted per GUS key: Claude's requests all come from
    Anthropic's servers, so their network address says nothing about the user.
    """
    token = get_access_token()
    provider = runtime.current().auth
    if token is not None and provider is not None:
        key = provider.key_for(token.token)
        if key:
            return key_fingerprint(key)
    headers = _headers(ctx)
    if headers is None:
        return None
    return address_of(headers, getattr(ctx.request_context.request, "client", None))


@contextmanager
def _admitted(ctx: Optional[Context]) -> Iterator[None]:
    """Hold a throttle slot for the duration of the call, or refuse it."""
    throttle = runtime.current().throttle
    if throttle is None:
        yield
        return
    if not throttle.acquire(_caller_id(ctx)):
        raise ToolError(_BUSY)
    try:
        yield
    finally:
        throttle.release()


@contextmanager
def _caller_client() -> Iterator[Optional[RegonClient]]:
    """A GUS client on the caller's own key for this one call, if they signed in."""
    key = _user_key()
    if key is None:
        yield None
        return
    # trust_env=False: the key must reach GUS directly, never through a proxy
    # configured in the server's environment.
    client = RegonClient(
        RegonConfig(
            api_key=key,
            environment=key_environment(key),
            timeout=runtime.current().config.timeout,
        ),
        trust_env=False,
    )
    del key  # the client holds the only copy from here on
    token = runtime.request_client.set(client)
    try:
        yield client
    finally:
        runtime.request_client.reset(token)
        try:
            client.close()  # best-effort logout of the GUS session
        finally:
            client.config.api_key = ""  # drop the key even if still referenced


def _tool_error(exc: Exception, by_caller_key: bool) -> ToolError:
    """The message a caller sees for ``exc``."""
    if isinstance(exc, ValueError):  # a bad argument or header, already worded for the caller
        return ToolError(str(exc))
    if by_caller_key:
        # GUS fault text is outside our control and could echo the key it was
        # sent, so a call made with a caller's key gets no upstream text.
        if isinstance(exc, RegonAuthError):
            return ToolError(_CALLER_KEY_REJECTED)
        detail = ""
    else:
        own = runtime.current().config.api_key
        text = str(exc) if own == TEST_KEY else str(exc).replace(own, "[key]")
        detail = f" (Detail: {text})"
    message = next(text for kind, text in _MESSAGES if isinstance(exc, kind))
    return ToolError(message + detail)


_F = TypeVar("_F", bound=Callable[..., dict])


def tool_call(fn: _F) -> _F:
    """Wrap a tool: throttle it, use the caller's key if sent, explain failures.

    The tool must accept ``ctx: Optional[Context] = None`` so the SDK passes
    the request in.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        ctx = kwargs.get("ctx")
        by_caller_key = False
        with _admitted(ctx):
            # `from None`: the original traceback would keep the per-request
            # client (and its key) reachable after the call.
            try:
                with _caller_client() as client:
                    by_caller_key = client is not None
                    result = fn(*args, **kwargs)
                    if client is not None and client.leaks_into(
                        json.dumps(result, ensure_ascii=False)
                    ):
                        # The upstream echoed the caller's key or session id
                        # into a record. Never relay that, whatever the cause.
                        raise RegonProtocolError("upstream response contained credentials")
                    return result
            except (ValueError, RegonError) as exc:
                raise _tool_error(exc, by_caller_key) from None

    return wrapper  # type: ignore[return-value]
