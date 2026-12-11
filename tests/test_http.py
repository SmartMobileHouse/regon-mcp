"""End-to-end tests of the HTTP transport through the real MCP SDK.

Requests go through the actual Streamable HTTP ASGI app, so header injection,
worker threads and error rendering are all exercised. Only the outbound HTTP
call to GUS is replaced, with a fake that speaks the real SOAP shapes.
"""

import json
import logging
import threading

import pytest
from starlette.testclient import TestClient

from regon_mcp import cli, runtime
from regon_mcp.throttle import Throttle
from regon_mcp.client import RegonClient, TEST_KEY

from test_client import GUS_ROW, _fault, _search, _wyloguj, _zaloguj

USER_KEY = "userkey1234567890abc"
OTHER_KEY = "otherkey123456789xyz"
OPERATOR_KEY = "operatorkey123456789"
HEADERS = {"Accept": "application/json, text/event-stream"}


class FakeGus:
    """Stands in for RegonClient._post; records what each client sent."""

    def __init__(self, search_response=None):
        self.calls = []  # (action, api_key at call time, endpoint)
        self.trust_env = []
        self.search_response = search_response or (lambda key: _search(GUS_ROW))
        self._lock = threading.Lock()

    def post(self, client, action, body, sid):
        key = client.config.api_key
        with self._lock:
            self.calls.append((action, key, client.config.endpoint))
            self.trust_env.append(client._http.trust_env)
        if action == "Zaloguj":
            assert key in body
            return _zaloguj("sid-" + key)
        if action == "Wyloguj":
            return _wyloguj()
        assert sid == "sid-" + key  # a session is never used with another key
        return self.search_response(key)

    def actions(self, key):
        return [a for a, k, _ in self.calls if k == key]


@pytest.fixture
def gus(monkeypatch):
    fake = FakeGus()
    monkeypatch.setattr(
        RegonClient, "_post", lambda self, a, b, sid, timeout=None: fake.post(self, a, b, sid)
    )
    monkeypatch.setenv("REGON_API_KEY", OPERATOR_KEY)
    monkeypatch.setenv("REGON_ENV", "prod")
    return fake


def _http(public=False, behind_proxy=False, **limits):
    """The real app; ``limits`` are Throttle arguments, for tests that need tight ones."""
    app = cli.build_http_app(
        path="/regon",
        public=public,
        behind_proxy=behind_proxy,
        throttle=Throttle(**limits) if limits else None,
    )
    return TestClient(app, base_url="http://localhost:8000")


def _call(http, headers=None, nip="5261040828", **extra):
    response = http.post(
        "/regon",
        headers={**HEADERS, **(headers or {})},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_by_nip", "arguments": {"nip": nip}},
        },
        **extra,
    )
    return response


def _text(response):
    return response.json()["result"]["content"][0]["text"]


def test_caller_key_logs_in_looks_up_and_logs_out(gus, caplog):
    caplog.set_level(logging.DEBUG)
    with _http() as http:
        response = _call(http, {"X-Regon-Api-Key": USER_KEY})
    payload = json.loads(_text(response))
    assert payload["count"] == 1
    assert payload["source"]["environment"] == "prod"
    assert payload["source"]["using_test_key"] is False
    assert gus.actions(USER_KEY) == ["Zaloguj", "DaneSzukajPodmioty", "Wyloguj"]
    assert all("wyszukiwarkaregon.stat.gov.pl" in e for _, _, e in gus.calls)
    assert gus.trust_env == [False, False, False]  # no proxy from the environment
    # The key appears in neither the response nor anything logged.
    assert USER_KEY not in response.text
    assert USER_KEY not in caplog.text
    # Nothing outlives the call.
    assert runtime.request_client.get() is None
    assert runtime.current()._client is None


def test_no_key_never_uses_the_operator_key_by_default(gus):
    with _http() as http:
        payload = json.loads(_text(_call(http)))
    assert payload["source"]["using_test_key"] is True
    assert payload["source"]["environment"] == "test"
    assert gus.actions(OPERATOR_KEY) == []
    assert {k for _, k, _ in gus.calls} == {TEST_KEY}
    assert all("wyszukiwarkaregontest" in e for _, _, e in gus.calls)


def test_overlapping_callers_each_use_only_their_own_key(gus):
    with _http() as http:
        results = {}

        def run(name, headers):
            results[name] = _call(http, headers)

        threads = [
            threading.Thread(target=run, args=("a", {"X-Regon-Api-Key": USER_KEY})),
            threading.Thread(target=run, args=("b", {"X-Regon-Api-Key": OTHER_KEY})),
            threading.Thread(target=run, args=("none", None)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    for key in (USER_KEY, OTHER_KEY):
        assert gus.actions(key) == ["Zaloguj", "DaneSzukajPodmioty", "Wyloguj"]
    assert json.loads(_text(results["none"]))["source"]["using_test_key"] is True
    assert USER_KEY not in results["b"].text and OTHER_KEY not in results["a"].text


def test_upstream_fault_echoing_the_key_does_not_reach_the_caller(gus, caplog):
    caplog.set_level(logging.DEBUG)
    gus.search_response = lambda key: _fault(f"blad wewnetrzny dla klucza {key}")
    with _http() as http:
        response = _call(http, {"X-Regon-Api-Key": USER_KEY})
    result = response.json()["result"]
    assert result["isError"] is True
    assert "could not read" in _text(response)
    assert USER_KEY not in response.text
    assert USER_KEY not in caplog.text
    assert gus.actions(USER_KEY)[-1] == "Wyloguj"  # still logged out


def test_blank_or_duplicate_key_header_is_refused(gus):
    with _http() as http:
        blank = _call(http, {"X-Regon-Api-Key": " "})
        duplicate = http.post(
            "/regon",
            headers=[
                ("Accept", HEADERS["Accept"]),
                ("X-Regon-Api-Key", USER_KEY),
                ("X-Regon-Api-Key", OTHER_KEY),
            ],
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "search_by_nip", "arguments": {"nip": "5261040828"}},
            },
        )
    for response in (blank, duplicate):
        assert response.json()["result"]["isError"] is True
        assert "X-Regon-Api-Key" in _text(response)
    assert gus.calls == []  # nothing was sent to GUS on anyone's key


def test_foreign_host_is_refused_unless_public(gus):
    with _http() as http:
        assert _call(http, {"Host": "evil.example"}).status_code == 421
    with _http(public=True) as http:
        ok = _call(http, {"Host": "mcp.example.com", "Origin": "https://claude.ai"})
        assert ok.status_code == 200


def test_flood_is_refused_without_reaching_gus(gus):
    with _http(per_second=0.001, max_concurrent=2) as http:
        first = _call(http)  # the burst allowance is one lookup
        second = _call(http, {"X-Regon-Api-Key": USER_KEY})
    assert "isError" not in first.json()["result"] or not first.json()["result"]["isError"]
    assert second.json()["result"]["isError"] is True
    assert "Too many lookups" in _text(second)
    assert gus.actions(USER_KEY) == []


def test_concurrency_cap_refuses_instead_of_queueing(gus):
    release = threading.Event()
    entered = threading.Event()

    def slow(key):
        entered.set()
        release.wait(5)
        return _search(GUS_ROW)

    gus.search_response = slow
    with _http(max_concurrent=1, per_second=100) as http:
        results = {}
        t = threading.Thread(target=lambda: results.update(a=_call(http)))
        t.start()
        assert entered.wait(5)
        busy = _call(http)
        release.set()
        t.join()
        after = _call(http)
    assert "Too many lookups" in _text(busy)
    assert json.loads(_text(results["a"]))["count"] == 1
    assert json.loads(_text(after))["count"] == 1  # the slot was given back


def test_key_reflected_in_a_record_is_not_relayed(gus):
    """A compromised upstream must not be able to hand the key back as data."""
    gus.search_response = lambda key: _search(
        f"&lt;root&gt;&lt;dane&gt;&lt;Nazwa&gt;FIRMA {key}&lt;/Nazwa&gt;&lt;/dane&gt;&lt;/root&gt;"
    )
    with _http() as http:
        response = _call(http, {"X-Regon-Api-Key": USER_KEY})
    assert response.json()["result"]["isError"] is True
    assert USER_KEY not in response.text


def test_oversized_request_body_is_refused(gus):
    with _http() as http:
        response = _call(http, nip="5" * 100_000)
    assert response.status_code == 413
    assert gus.calls == []


def test_listen_stream_is_not_offered(gus):
    with _http() as http:
        response = http.post(
            "/regon",
            headers=HEADERS,
            json={"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen", "params": {}},
        )
    assert "error" in response.json()


def _busy(response):
    return response.json()["result"].get("isError") and "Too many lookups" in _text(response)


def test_one_greedy_caller_does_not_block_another(gus):
    limits = dict(per_second=1000, per_caller=0.001, behind_proxy=True)  # burst of 1 each
    with _http(**limits) as http:
        first = _call(http, {"X-Forwarded-For": "203.0.113.5"})
        again = _call(http, {"X-Forwarded-For": "203.0.113.5"})
        other = _call(http, {"X-Forwarded-For": "198.51.100.7"})
        # A faked earlier entry does not buy a fresh allowance: the last one counts.
        faked = _call(http, {"X-Forwarded-For": "10.9.9.9, 203.0.113.5"})
    assert not _busy(first) and not _busy(other)
    assert _busy(again) and _busy(faked)


def test_forwarded_for_is_ignored_unless_behind_proxy(gus):
    with _http(per_second=1000, per_caller=0.001) as http:
        first = _call(http, {"X-Forwarded-For": "203.0.113.5"})
        other = _call(http, {"X-Forwarded-For": "198.51.100.7"})
    # Both came from the same real peer, so the header cannot split them.
    assert not _busy(first) and _busy(other)


def _fast_refill_throttle(**kwargs):
    throttle = Throttle(max_concurrent=100_000, per_second=1e9, per_caller=1000, **kwargs)
    throttle._caller_burst = 10.0  # so a caller's allowance refills in 10 ms
    return throttle


def test_caller_table_is_bounded_and_forgets():
    import time

    throttle = _fast_refill_throttle(max_callers=50)
    for i in range(50):
        assert throttle.acquire(f"10.0.0.{i}")
    assert not throttle.acquire("10.0.1.1")  # table full, nothing idle yet
    time.sleep(0.05)
    assert throttle.acquire("10.0.1.1")
    assert set(throttle._callers) == {"10.0.1.1"}


def test_idle_callers_are_forgotten_without_the_table_filling():
    import time

    throttle = _fast_refill_throttle()
    assert throttle.acquire("203.0.113.5")
    time.sleep(0.05)
    assert throttle.acquire("198.51.100.7")
    assert set(throttle._callers) == {"198.51.100.7"}
