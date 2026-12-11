# Runs regon-mcp as a remote (Streamable HTTP) MCP server.
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --system --no-create-home regon
USER regon

EXPOSE 8000
# REGON_API_KEY is deliberately not set: callers send their own GUS key in the
# X-Regon-Api-Key header, and requests without one get the GUS test database.
CMD ["regon-mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000", "--path", "/regon", "--public"]
