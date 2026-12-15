"""What the running server is configured with, in one place.

stdio uses the defaults: configuration from the environment, one shared GUS
client, no throttle. The HTTP entry point installs its own ``Runtime``.
"""

from __future__ import annotations

import contextvars
import math
import os
import threading
from typing import Optional

from .client import RegonClient, RegonConfig, TEST_KEY
from .throttle import Throttle


def load_config() -> RegonConfig:
    """Read and validate configuration from the environment."""
    raw_timeout = os.getenv("REGON_TIMEOUT", "30")
    try:
        timeout = float(raw_timeout)
    except ValueError as exc:
        raise ValueError(f"REGON_TIMEOUT must be a number; got {raw_timeout!r}") from exc
    if not (timeout > 0 and math.isfinite(timeout)):
        raise ValueError(f"REGON_TIMEOUT must be a positive finite number; got {timeout!r}")
    # RegonConfig validates api_key non-empty and environment membership.
    return RegonConfig(
        api_key=os.getenv("REGON_API_KEY", TEST_KEY),
        environment=os.getenv("REGON_ENV", "test"),
        timeout=timeout,
    )


class Runtime:
    """Server-wide settings and the shared GUS client built from them."""

    def __init__(
        self,
        config: Optional[RegonConfig] = None,
        throttle: Optional[Throttle] = None,
        behind_proxy: bool = False,
        auth=None,
    ):
        self._config = config
        self.throttle = throttle  # None: no admission control (stdio)
        self.behind_proxy = behind_proxy  # trust X-Forwarded-For from our own proxy
        self.auth = auth  # oauth.GusKeyProvider when callers sign in (HTTP)
        self._client: Optional[RegonClient] = None
        self._lock = threading.Lock()

    @property
    def config(self) -> RegonConfig:
        if self._config is None:
            self._config = load_config()
        return self._config

    def client(self) -> RegonClient:
        # Tools run in worker threads: build the shared client exactly once.
        with self._lock:
            if self._client is None:
                self._client = RegonClient(self.config)
            return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None


_current = Runtime()

# Client built from a caller-supplied key. It lives for exactly one tool call:
# the key is never written to disk, logged, cached or shared between requests.
request_client: contextvars.ContextVar[Optional[RegonClient]] = contextvars.ContextVar(
    "regon_request_client", default=None
)


def current() -> Runtime:
    return _current


def use(runtime: Runtime) -> None:
    """Install ``runtime`` as the one every tool call sees."""
    global _current
    _current = runtime


def active_client() -> RegonClient:
    """The client answering this call: the caller's own, else the server's."""
    return request_client.get() or _current.client()


def active_config() -> RegonConfig:
    per_request = request_client.get()
    return per_request.config if per_request is not None else _current.config
