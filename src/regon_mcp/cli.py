"""Command line: run the server over stdio (default) or Streamable HTTP."""

from __future__ import annotations

import argparse
import logging
import os
from typing import Optional
from urllib.parse import urlparse

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import Response

from . import runtime
from .client import RegonConfig
from .guard import address_of
from .oauth import GusKeyProvider, Sealer, sign_in_endpoint
from .server import create_server, mcp
from .throttle import Throttle

# A tool call is a few hundred bytes; nothing legitimate comes close to this.
_MAX_REQUEST_BYTES = 64 * 1024

_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_LOCALHOST_ONLY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
    allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
)
_ANY_HOST = TransportSecuritySettings(enable_dns_rebinding_protection=False)

_DOCS = "https://github.com/SmartMobileHouse/regon-mcp#readme"


def _public_url(value: str) -> str:
    parsed = urlparse(value)
    loopback = parsed.hostname in _LOOPBACK
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise argparse.ArgumentTypeError(f"must be an https:// URL; got {value!r}")
    if parsed.path in ("", "/") or parsed.query or parsed.fragment:
        raise argparse.ArgumentTypeError(
            f"must be the full endpoint URL with a path, e.g. https://mcp.example.com/regon; got {value!r}"
        )
    return value.rstrip("/")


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
    http = parser.add_argument_group(
        "streamable-http options",
        "Callers sign in with their own GUS API key through OAuth. Set "
        "REGON_TOKEN_SECRET to a key from cryptography's Fernet.generate_key().",
    )
    http.add_argument("--host", default="127.0.0.1")
    http.add_argument("--port", type=int, default=8000)
    http.add_argument(
        "--public-url",
        type=_public_url,
        default=os.getenv("REGON_PUBLIC_URL"),
        help=(
            "The URL clients connect to, e.g. https://mcp.example.com/regon "
            "(or REGON_PUBLIC_URL). Its path is where the server answers."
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
    args = parser.parse_args(argv)
    if args.transport == "streamable-http" and not args.public_url:
        parser.error("streamable-http needs --public-url (or REGON_PUBLIC_URL)")
    return args


def _serve_auth_under(app, prefix: str):
    """Serve the SDK's OAuth endpoints under the server's own path.

    The SDK mounts them at the host's root (/authorize, /token, ...), which
    would collide with other servers sharing the hostname. Their advertised
    URLs carry the server's path, so map those back, and keep the root ones
    unreachable.
    """
    internal = ["/authorize", "/token", "/register"]
    public = {prefix + path: path for path in internal}
    public[f"/.well-known/oauth-authorization-server{prefix}"] = "/.well-known/oauth-authorization-server"
    hidden = set(public.values())

    async def routed(scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"]
            if path in public:
                scope = {**scope, "path": public[path], "raw_path": public[path].encode()}
            elif path in hidden:
                await Response(status_code=404)(scope, receive, send)
                return
        await app(scope, receive, send)

    return routed


def build_http_app(
    *,
    public_url: str,
    behind_proxy: bool = False,
    throttle: Optional[Throttle] = None,
    secret: Optional[str] = None,
):
    """Build the Streamable HTTP ASGI app and install its runtime.

    Every call needs a sign-in: callers authorize with their own GUS key, and
    the server never uses its own REGON_API_KEY over HTTP.
    """
    secret = secret if secret is not None else os.getenv("REGON_TOKEN_SECRET", "")
    if not secret:
        raise ValueError(
            "REGON_TOKEN_SECRET must be set for streamable-http. Generate one with: "
            'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
        )
    provider = GusKeyProvider(Sealer(secret), public_url)
    timeout = runtime.load_config().timeout  # fail at startup if the environment is bad
    runtime.use(
        runtime.Runtime(
            config=RegonConfig(timeout=timeout),
            throttle=throttle or Throttle(),
            behind_proxy=behind_proxy,
            auth=provider,
        )
    )
    server = create_server(
        auth=AuthSettings(
            issuer_url=public_url,
            resource_server_url=public_url,
            validate_token_resource=True,
            service_documentation_url=_DOCS,
            client_registration_options=ClientRegistrationOptions(enabled=True),
        ),
        auth_server_provider=provider,
    )
    prefix = urlparse(public_url).path
    server.custom_route(f"{prefix}/sign-in", methods=["GET", "POST"])(
        sign_in_endpoint(provider, lambda request: address_of(request.headers, request.client))
    )
    # Host/Origin checks stop DNS rebinding against a local server, so they
    # stay on for a loopback URL. A public deployment has no ambient
    # credentials to protect and must accept Claude's requests, whose Origin a
    # strict check would refuse, so they are off there.
    loopback = urlparse(public_url).hostname in _LOOPBACK
    # Stateless + plain JSON: every tool is a single request/response, so
    # there is no session to keep and any replica can answer.
    app = server.streamable_http_app(
        streamable_http_path=prefix,
        stateless_http=True,
        json_response=True,
        transport_security=_LOCALHOST_ONLY if loopback else _ANY_HOST,
        max_request_body_size=_MAX_REQUEST_BYTES,
    )
    return _serve_auth_under(app, prefix)


def main(argv: Optional[list[str]] = None) -> None:
    """Console-script entry point."""
    args = parse_args(argv)
    try:
        if args.transport == "stdio":
            mcp.run()
            return
        app = build_http_app(public_url=args.public_url, behind_proxy=args.behind_proxy)
        import uvicorn

        # The SDK logs each failed tool call with its message, which can quote
        # the identifier that was looked up, and httpx logs every outbound
        # request. A hosted server keeps neither, and no access log.
        for name in ("mcp", "httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)
        uvicorn.run(app, host=args.host, port=args.port, access_log=False)
    finally:
        runtime.current().close()
