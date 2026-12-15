"""Offline MCP-surface tests: tool discovery + no-network tool behavior."""

import asyncio

import pytest

from mcp.server.mcpserver.exceptions import ToolError

from regon_mcp import cli, server
from regon_mcp.errors import RegonAuthError, RegonProtocolError, RegonTransportError

EXPECTED_TOOLS = [
    "get_full_report",
    "list_report_types",
    "search_bulk",
    "search_by_krs",
    "search_by_nip",
    "search_by_regon",
]


def test_all_tools_registered():
    tools = asyncio.run(server.mcp.list_tools())
    assert sorted(t.name for t in tools) == EXPECTED_TOOLS


def test_list_report_types_offline_has_source():
    out = server.list_report_types()
    assert out["count"] == len(server.REPORT_TYPES)
    assert out["source"]["api"] == "BIR1.1"
    assert "attribution" in out["source"]


def test_invalid_identifier_rejected_before_network():
    # normalize_* raises ValueError before any BIR call is made.
    with pytest.raises(ToolError):
        server.search_by_nip("abc")
    with pytest.raises(ToolError):
        server.get_full_report("000331501", "NotAReport")


def test_every_tool_is_annotated_read_only():
    # The Claude directory requires a title and read-only/destructive hints.
    for tool in asyncio.run(server.mcp.list_tools()):
        ann = tool.annotations
        assert ann is not None, tool.name
        assert ann.title, tool.name
        assert ann.read_only_hint is True, tool.name
        assert ann.destructive_hint is False, tool.name
        assert len(tool.name) <= 64


def test_every_tool_argument_is_described():
    for tool in asyncio.run(server.mcp.list_tools()):
        for name, schema in tool.input_schema["properties"].items():
            assert schema.get("description"), f"{tool.name}.{name}"


class _FailingClient:
    def __init__(self, exc):
        self._exc = exc

    def search(self, **_):
        raise self._exc


@pytest.mark.parametrize(
    "exc, expected",
    [
        (RegonTransportError("Zaloguj request failed: timeout"), "retry in a minute"),
        (RegonAuthError("login failed"), "REGON_API_KEY"),
        (RegonProtocolError("SOAP fault: boom"), "issues"),
    ],
)
def test_upstream_errors_say_what_to_do(monkeypatch, exc, expected):
    monkeypatch.setattr(server, "active_client", lambda: _FailingClient(exc))
    with pytest.raises(ToolError) as info:
        server.search_by_nip("5261040828")
    message = str(info.value)
    assert expected in message
    assert str(exc) in message  # the original detail is kept


class _EmptyClient:
    def search(self, **_):
        return []


def test_empty_result_explains_itself(monkeypatch):
    monkeypatch.setattr(server, "active_client", lambda: _EmptyClient())
    out = server.search_by_nip("5261040828")
    assert out["count"] == 0
    assert "No matching entity" in out["message"]


def test_bulk_limit_error_names_the_limit():
    with pytest.raises(ToolError, match="batches of 20"):
        server.search_bulk(["5261040828"] * 21, "nip")


def test_context_is_not_exposed_as_a_tool_argument():
    for tool in asyncio.run(server.mcp.list_tools()):
        assert "ctx" not in tool.input_schema["properties"], tool.name


@pytest.mark.parametrize(
    "argv",
    [
        ["--transport", "bogus"],
        ["--transport", "streamable-http"],  # no public URL
        ["--transport", "streamable-http", "--public-url", "http://mcp.example.com/regon"],  # not https
        ["--transport", "streamable-http", "--public-url", "https://mcp.example.com"],  # no path
    ],
)
def test_bad_cli_values_are_rejected(argv):
    with pytest.raises(SystemExit):
        cli.parse_args(argv)


def test_stdio_is_the_default_and_ignores_http_options():
    args = cli.parse_args([])
    assert args.transport == "stdio"
    assert (args.host, args.port) == ("127.0.0.1", 8000)


def test_http_needs_a_token_secret(monkeypatch):
    monkeypatch.delenv("REGON_TOKEN_SECRET", raising=False)
    with pytest.raises(ValueError, match="REGON_TOKEN_SECRET"):
        cli.build_http_app(public_url="https://mcp.example.com/regon")
    with pytest.raises(ValueError, match="not a valid key"):
        cli.build_http_app(public_url="https://mcp.example.com/regon", secret="too-short")


@pytest.mark.parametrize("id_type", ["regon9", "REGON9"])
def test_bulk_checks_regon_length_for_the_chosen_type(id_type):
    with pytest.raises(ToolError, match="9-digit"):
        server.search_bulk(["12345678512347"], id_type)


def test_bulk_rejects_unknown_id_type():
    with pytest.raises(ToolError, match="nip, krs, regon9, regon14"):
        server.search_bulk(["5261040828"], "pesel")
