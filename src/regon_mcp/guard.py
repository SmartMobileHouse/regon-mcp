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

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from . import runtime
from .client import RegonClient, RegonConfig, TEST_KEY
from .errors import RegonAuthError, RegonError, RegonProtocolError, RegonTransportError

# HTTP header in which a caller may send their own GUS production USER_KEY.
# A standard name on purpose: Claude only lets users add request headers with
# well-known authentication names (authorization, x-api-key, x-auth-token).
USER_KEY_HEADER = "x-api-key"

_BUSY = (
    "Too many lookups right now, from you or from everyone together. "
    "Wait a few seconds and try again."
)
_CALLER_KEY_REJECTED = (
    "GUS rejected the USER_KEY sent in the X-Api-Key header, so no lookup "
    "was made. Check the key in the connector settings; it must be a production "
    "key issued by GUS (regon_bir@stat.gov.pl)."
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


def _user_key(ctx: Optional[Context]) -> Optional[str]:
    """The caller's own GUS key from the request headers, if one was sent."""
    headers = _headers(ctx)
    if not headers or USER_KEY_HEADER not in headers:
        return None
    getlist = getattr(headers, "getlist", None)
    if getlist is not None and len(getlist(USER_KEY_HEADER)) > 1:
        raise ValueError(
            "The request carries more than one X-Api-Key header; send exactly one."
        )
    key = (headers.get(USER_KEY_HEADER) or "").strip()
    # A header that is present but blank or malformed is an error, never a
    # silent fall back to the server's own key.
    if not key or len(key) > 64 or not (key.isascii() and key.isalnum()):
        raise ValueError(
            "The X-Api-Key header does not hold a GUS USER_KEY (letters "
            "and digits only). Check the key in the connector settings, or "
            "remove the header."
        )
    return key


def _caller_address(ctx: Optional[Context]) -> Optional[str]:
    """Network address of the caller, used for per-caller throttling only."""
    headers = _headers(ctx)
    if headers is None:
        return None
    if runtime.current().behind_proxy:
        # The proxy appends the address it saw, so only the last entry is
        # trustworthy; anything before it is whatever the client sent.
        last = headers.get("x-forwarded-for", "").rsplit(",", 1)[-1].strip()
        if last:
            return last[:64]
    client = getattr(ctx.request_context.request, "client", None)
    return getattr(client, "host", None)


@contextmanager
def _admitted(ctx: Optional[Context]) -> Iterator[None]:
    """Hold a throttle slot for the duration of the call, or refuse it."""
    throttle = runtime.current().throttle
    if throttle is None:
        yield
        return
    if not throttle.acquire(_caller_address(ctx)):
        raise ToolError(_BUSY)
    try:
        yield
    finally:
        throttle.release()


@contextmanager
def _caller_client(ctx: Optional[Context]) -> Iterator[Optional[RegonClient]]:
    """A GUS client on the caller's own key for this one call, if they sent one."""
    key = _user_key(ctx)
    if key is None:
        yield None
        return
    # A caller's own key is always a production key. trust_env=False: it must
    # reach GUS directly, never through a proxy from the server's environment.
    client = RegonClient(
        RegonConfig(api_key=key, environment="prod", timeout=runtime.current().config.timeout),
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
                with _caller_client(ctx) as client:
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
