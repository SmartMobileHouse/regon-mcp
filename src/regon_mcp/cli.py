"""Command line: run the server over stdio (default) or Streamable HTTP."""

from __future__ import annotations

import argparse
import logging
from typing import Optional

from mcp.server.transport_security import TransportSecuritySettings

from . import runtime
from .client import RegonConfig
from .server import mcp
from .throttle import Throttle

# A tool call is a few hundred bytes; nothing legitimate comes close to this.
_MAX_REQUEST_BYTES = 64 * 1024

_LOCALHOST_ONLY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
    allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
)
_ANY_HOST = TransportSecuritySettings(enable_dns_rebinding_protection=False)


def _url_path(value: str) -> str:
    if not value.startswith("/"):
        raise argparse.ArgumentTypeError(f"must start with '/'; got {value!r}")
    return value


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="regon-mcp",
        description="MCP server for the Polish GUS REGON business register.",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="stdio for a local client (default); streamable-http to host it remotely.",
    )
    http = parser.add_argument_group("streamable-http options")
    http.add_argument("--host", default="127.0.0.1")
    http.add_argument("--port", type=int, default=8000)
    http.add_argument(
        "--path",
        type=_url_path,
        default="/mcp",
        help="URL path of the endpoint, e.g. /regon to share a hostname with other servers.",
    )
    http.add_argument(
        "--public",
        action="store_true",
        help=(
            "Accept requests for any Host and Origin. Needed when the server is "
            "published under a public hostname (for example behind a reverse "
            "proxy); without it only localhost requests are answered."
        ),
    )
    http.add_argument(
        "--behind-proxy",
        action="store_true",
        help=(
            "Take the caller's address from the last X-Forwarded-For entry. Set "
            "it only when every request comes through your own reverse proxy; "
            "otherwise callers could fake their address."
        ),
    )
    return parser.parse_args(argv)


def build_http_app(
    *,
    path: str = "/mcp",
    public: bool = False,
    behind_proxy: bool = False,
    throttle: Optional[Throttle] = None,
):
    """Build the Streamable HTTP ASGI app and install its runtime.

    Callers who send no key of their own are served from the GUS test database
    whatever REGON_API_KEY / REGON_ENV say: a public server never lends out
    the operator's key.
    """
    timeout = runtime.load_config().timeout  # fail at startup if the environment is bad
    runtime.use(
        runtime.Runtime(
            config=RegonConfig(timeout=timeout),
            throttle=throttle or Throttle(),
            behind_proxy=behind_proxy,
        )
    )
    # Host/Origin checks stop DNS rebinding against a local server, so they
    # stay on (localhost only) whatever address is bound. A public deployment
    # has no ambient credentials to protect and must accept Claude's requests,
    # whose Origin a strict check would refuse, so --public switches them off.
    #
    # Stateless + plain JSON: every tool is a single request/response, so
    # there is no session to keep and any replica can answer.
    return mcp.streamable_http_app(
        streamable_http_path=path,
        stateless_http=True,
        json_response=True,
        transport_security=_ANY_HOST if public else _LOCALHOST_ONLY,
        max_request_body_size=_MAX_REQUEST_BYTES,
    )


def main(argv: Optional[list[str]] = None) -> None:
    """Console-script entry point."""
    args = parse_args(argv)
    try:
        if args.transport == "stdio":
            mcp.run()
            return
        app = build_http_app(path=args.path, public=args.public, behind_proxy=args.behind_proxy)
        import uvicorn

        # The SDK logs each failed tool call with its message, which can quote
        # the identifier that was looked up, and httpx logs every outbound
        # request. A hosted server keeps neither, and no access log.
        for name in ("mcp", "httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)
        uvicorn.run(app, host=args.host, port=args.port, access_log=False)
    finally:
        runtime.current().close()
