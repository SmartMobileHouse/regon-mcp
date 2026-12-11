# Runs regon-mcp as a remote (Streamable HTTP) MCP server.
#
# Dependencies are installed from uv.lock, so the image contains exactly the
# versions that were tested and audited, not whatever is newest at build time.
# Base images are pinned by digest; the tag is only there for readers.
FROM ghcr.io/astral-sh/uv:0.9-python3.12-bookworm-slim@sha256:a2e8b64aed3382a20c03fc6f1e03fe95fb312425e071ad27d7936a0f02c3e497 AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-bookworm@sha256:209c477b2d5268b578d813ae5a4668682b55252a5b32ad1148dd49e937119101
RUN useradd --system --no-create-home --uid 10001 regon
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OTEL_PROPAGATORS=none
USER 10001

EXPOSE 8000
# REGON_API_KEY is deliberately not set: callers send their own GUS key in the
# X-Regon-Api-Key header, and requests without one get the GUS test database.
CMD ["regon-mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000", "--path", "/regon", "--public", "--behind-proxy"]
