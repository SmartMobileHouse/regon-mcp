<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/SmartMobileHouse/regon-mcp/main/assets/logo-dark.svg">
    <img src="https://raw.githubusercontent.com/SmartMobileHouse/regon-mcp/main/assets/logo.svg" alt="regon-mcp logo" width="96" height="96">
  </picture>
</p>
<h1 align="center">regon-mcp</h1>
<p align="center">
  <strong>An MCP server that gives AI assistants typed access to the Polish REGON business register (GUS BIR1).</strong><br>
  Look up any Polish company by NIP, REGON or KRS through six simple tools, with no SOAP code on your side.
</p>

<!-- mcp-name: io.github.SmartMobileHouse/regon-mcp -->

<div align="center">

[![PyPI](https://img.shields.io/pypi/v/regon-mcp)](https://pypi.org/project/regon-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/regon-mcp)](https://pypi.org/project/regon-mcp/)
[![CI](https://github.com/SmartMobileHouse/regon-mcp/actions/workflows/publish.yml/badge.svg)](https://github.com/SmartMobileHouse/regon-mcp/actions/workflows/publish.yml)
[![License](https://img.shields.io/github/license/SmartMobileHouse/regon-mcp)](LICENSE)
[![Smart Mobile House](https://img.shields.io/badge/built%20by-Smart%20Mobile%20House-1F3A38)](https://smartmobilehouse.com)

</div>

## What it does

A [Model Context Protocol](https://modelcontextprotocol.io) server that gives AI
assistants clean, typed access to the **Polish REGON business register** (GUS
BIR1). Look up any Polish company by **NIP**, **REGON**, or **KRS** and get back
structured data — name, address, legal form, activity codes — without touching
the underlying SOAP API.

The official [GUS BIR1 API](https://api.stat.gov.pl/Home/RegonApi) is a WCF SOAP
service with WS-Addressing, MTOM multipart responses, an HTTP-header session
token, and XML-nested-inside-XML result payloads. `regon-mcp` hides all of that
behind a handful of simple tools.

| Tool | Description |
| --- | --- |
| `search_by_nip(nip)` | Look up an entity by 10-digit NIP (tax id). |
| `search_by_regon(regon)` | Look up an entity by 9- or 14-digit REGON. |
| `search_by_krs(krs)` | Look up an entity by 10-digit KRS (court register). |
| `search_bulk(identifiers, id_type)` | Look up up to 20 entities of one type at once. |
| `get_full_report(regon, report_type)` | Fetch a detailed report for one entity. |
| `list_report_types()` | List valid report names, with guidance on which to use. |

Every response includes a `source` block that names the register (REGON / GUS),
the environment, and a UTC `retrieved_at` timestamp — so downstream use can cite
the data correctly, as GUS requires.

Design notes: [the regon-mcp write-up](https://smartmobilehouse.com/blog/open-source-mcp-server-regon-registry/).

## Quick start

No install needed — run it straight from the repo with
[uv](https://docs.astral.sh/uv/):

```bash
uvx --from git+https://github.com/SmartMobileHouse/regon-mcp regon-mcp
```

From [PyPI](https://pypi.org/project/regon-mcp/): `uvx regon-mcp`.

By default it uses the **public test key** against the anonymized GUS test
database, so it runs with zero setup. For live data, request a free `USER_KEY`
from `regon_bir@stat.gov.pl` and set the environment variables below.

### Use it in Claude Desktop / Claude Code

Add to your MCP config (e.g. `claude_desktop_config.json` or a project
`.mcp.json`):

```json
{
  "mcpServers": {
    "regon": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/SmartMobileHouse/regon-mcp", "regon-mcp"],
      "env": {
        "REGON_API_KEY": "your-user-key",
        "REGON_ENV": "prod"
      }
    }
  }
}
```

During development, point it at a local checkout instead:

```json
{
  "mcpServers": {
    "regon": {
      "command": "uvx",
      "args": ["--from", "/absolute/path/to/regon-mcp", "regon-mcp"],
      "env": { "REGON_API_KEY": "abcde12345abcde12345" }
    }
  }
}
```

## Status

- [x] Look up entities by NIP, REGON and KRS
- [x] Bulk lookup of up to 20 entities of one type
- [x] Detailed reports, with guidance on which report type to use
- [x] A `source` block with the register, environment and UTC retrieval time in every response
- [x] Runs with zero setup on the public test key; live data with a free GUS `USER_KEY`
- [x] Offline test suite, including an in-memory MCP tool-discovery smoke test
- [x] Published on PyPI and the official MCP Registry
- [x] Remote hosting over Streamable HTTP, with callers bringing their own GUS key

## Example prompts

- "Look up the company with NIP 526-104-08-28 and give me its registered address."
- "Check these five NIPs and tell me which ones are no longer active: …"
- "Get the full REGON report for KRS 0000028860, including its PKD activity codes."

## Host it as a remote server

The same program can serve MCP over Streamable HTTP, so claude.ai and other
remote clients can connect to it by URL (needs regon-mcp 0.4 or later):

```bash
export REGON_TOKEN_SECRET="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
uvx "regon-mcp>=0.4" --transport streamable-http --host 127.0.0.1 --port 8000 \
  --public-url https://mcp.example.com/regon
```

Put it behind a reverse proxy that terminates HTTPS at the public URL. The
server answers at the URL's path, and its sign-in endpoints sit under the same
path, so several servers can share one hostname. A `Dockerfile` and a
Compose/Caddy example are in [`deploy/`](deploy/).

**Users sign in with their own GUS key.** Every call needs OAuth sign-in
(dynamic client registration and PKCE, as Claude expects). The sign-in page
asks for the user's GUS API key, checks it with GUS once, and seals it into the
tokens the client receives: encrypted and authenticated with
`REGON_TOKEN_SECRET`, so only this server can read them. The server keeps no
database and stores no keys. For each lookup it opens the token, logs in to GUS
with the key, runs the lookup and logs out. The public test key
(`abcde12345abcde12345`) signs in to GUS's anonymized test database, for trying
the connector out. The server never uses its own `REGON_API_KEY` over HTTP.

Tokens last an hour and are renewed with a refresh token that lasts 30 days
from its last use; every sign-in ends 90 days after the key was entered. Because nothing is stored, a single token cannot be revoked;
changing `REGON_TOKEN_SECRET` signs everyone out. Sign-in only redirects to
Claude (`https://claude.ai/api/mcp/auth_callback`) or to a loopback address,
so a sign-in link cannot hand a code to another site.

**Built-in limits.** At most 8 lookups run at once and 5 a second across all
callers, and 1 a second (bursts of 10) per signed-in GUS key; sign-in attempts
are limited the same way per network address. The rest are refused with a
"try again" error. Lookups are counted per key because Claude's requests all
come from Anthropic's servers. Behind your own reverse proxy add
`--behind-proxy`, so sign-in attempts are told apart by the address the proxy
reports in `X-Forwarded-For`. Responses from GUS are capped in size and time.
The server keeps no access log and does not log requests.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `REGON_API_KEY` | public test key | Your GUS BIR `USER_KEY`. |
| `REGON_ENV` | `test` | `test` (anonymized data) or `prod` (live data). |
| `REGON_TIMEOUT` | `30` | HTTP timeout in seconds. |

These configure the stdio server. The HTTP transport is set up with
command-line options only; see `regon-mcp --help`.

Use `REGON_ENV=prod` only with a real `USER_KEY`; the test key works only
against the test environment.

## Troubleshooting

All tools are read-only. When something goes wrong the tool returns an error
that says what happened and what to do:

| What you see | Cause | Fix |
| --- | --- | --- |
| `count: 0` with a `message` | No such entity, or you are on the test database. | Check the number; for live data set a production key and `REGON_ENV=prod`. |
| "NIP … has an invalid checksum" (or REGON) | A mistyped identifier, caught before any request is sent. | Correct the number. |
| "GUS rejected the API key" | Wrong key, or a key used against the wrong environment. | The test key needs `REGON_ENV=test`; a production key needs `prod`. |
| "GUS no longer accepts the API key you signed in with" | The key was withdrawn by GUS, or you signed in with a wrong key. | Disconnect and reconnect the connector, then sign in with a valid key. |
| "Could not reach the GUS REGON service" | GUS outage or maintenance, or no network. | Retry in a minute. |
| HTTP 421 "Invalid Host header" | A loopback `--public-url` reached through another hostname. | Set `--public-url` to the public HTTPS URL. |

Still stuck? See [support](SECURITY.md). How data is handled:
[privacy policy](PRIVACY.md).

## Development

```bash
git clone https://github.com/SmartMobileHouse/regon-mcp
cd regon-mcp
uv sync                 # create the venv and install deps
uv run pytest           # offline tests: validation, parsing, mocked client,
                        # and an in-memory MCP tool-discovery smoke test.
                        # (network tests are deselected by default)
uv run regon-mcp        # run the server over stdio

# Live tests against the GUS endpoint (deselected unless opted in):
REGON_RUN_NETWORK=1 uv run pytest -m network            # session lifecycle (test env)
REGON_PROD_KEY=<your-key> uv run pytest -m network      # positive-control on live data
```

The client is a small hand-rolled SOAP layer over `httpx` (see
`src/regon_mcp/client.py`) — no heavyweight SOAP stack, no runtime WSDL fetch.

## Notes & limitations

- The **GUS test database is anonymized** and returns little or no entity data.
  Meaningful results require a production `USER_KEY` with `REGON_ENV=prod`.
- Respect the GUS terms of use and rate limits. This project is an independent
  open-source client and is not affiliated with or endorsed by GUS.
- Data belongs to GUS. When you present it, cite **REGON / GUS** with the
  retrieval date (surfaced in every response's `source` block).

## Contributing

Issues and pull requests are welcome.

## Why regon-mcp?

### The official API is hard to call

The GUS BIR1 API is a WCF SOAP service with WS-Addressing, MTOM multipart responses, an HTTP-header session token and XML nested inside XML result payloads.

### AI assistants need simple, typed tools

- A generic SOAP client leaves the session handling and payload parsing to every integration.
- Assistants need validated identifiers and structured fields they can cite.

### This server does the plumbing once

- A small hand-rolled SOAP layer over `httpx`, with no heavyweight SOAP stack and no runtime WSDL fetch.
- Six tools that return structured data: name, address, legal form and activity codes.
- Every response names its source, as GUS requires.

## License

[MIT](LICENSE) © Smart Mobile House. Built and maintained by [Smart Mobile House](https://smartmobilehouse.com).
