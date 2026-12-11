"""regon-mcp — an MCP server for the Polish GUS REGON business register (BIR1)."""

__version__ = "0.3.0"

import os as _os

# The MCP SDK would otherwise parse trace-context values that any caller can
# put in a request. This server exports no traces, so that parsing is only
# attack surface. Set OTEL_PROPAGATORS yourself to turn it back on.
_os.environ.setdefault("OTEL_PROPAGATORS", "none")
