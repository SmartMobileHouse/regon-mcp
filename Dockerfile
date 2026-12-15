# Runs regon-mcp as a remote (Streamable HTTP) MCP server.
#
# Dependencies are installed from uv.lock, so the image contains exactly the
# versions that were tested and audited, not whatever is newest at build time.
# Base images are pinned by digest (the multi-platform index, so the same
# line builds on x86 and ARM); the tag is only there for readers.
FROM ghcr.io/astral-sh/uv:0.9-python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58 AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
RUN useradd --system --no-create-home --uid 10001 regon
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001

EXPOSE 8000
# Users sign in with their own GUS key; the server's REGON_API_KEY is not used.
# Set at run time: REGON_PUBLIC_URL (e.g. https://mcp.example.com/regon) and
# REGON_TOKEN_SECRET (see deploy/README.md).
CMD ["regon-mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000", "--behind-proxy"]
