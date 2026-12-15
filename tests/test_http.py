"""End-to-end tests of the HTTP transport through the real MCP SDK.

Requests go through the actual Streamable HTTP ASGI app, so OAuth discovery,
sign-in, token checks, worker threads and error rendering are all exercised.
Only the outbound HTTP call to GUS is replaced, with a fake that speaks the
real SOAP shapes.
"""

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from starlette.testclient import TestClient

from regon_mcp import cli, oauth, runtime
from regon_mcp.client import RegonClient, TEST_KEY
from regon_mcp.throttle import Throttle

from test_client import GUS_ROW, _fault, _search, _wyloguj, _zaloguj

USER_KEY = "userkey1234567890abc"
OTHER_KEY = "otherkey123456789xyz"
OPERATOR_KEY = "operatorkey123456789"
PUBLIC_URL = "http://localhost:8000/regon"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
HEADERS = {"Accept": "application/json, text/event-stream"}
GOOD_KEYS = {USER_KEY, OTHER_KEY, TEST_KEY}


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
            return _zaloguj("sid-" + key if key in GOOD_KEYS else "")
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


def _http(public_url=PUBLIC_URL, behind_proxy=False, secret=None, **limits):
    """The real app; ``limits`` are Throttle arguments, for tests that need tight ones."""
    app = cli.build_http_app(
        public_url=public_url,
        behind_proxy=behind_proxy,
        throttle=Throttle(**limits) if limits else None,
        secret=secret or Fernet.generate_key().decode(),
    )
    parsed = urlparse(public_url)
    return TestClient(app, base_url=f"{parsed.scheme}://{parsed.netloc}")


def _mint(provider, key):
    tokens, _ = provider._tokens("test-client", key, [], int(time.time()), "sign-in-id", 0)
    return tokens


def _bearer(key):
    """Headers carrying a valid access token for ``key``, minted directly."""
    return {"Authorization": f"Bearer {_mint(runtime.current().auth, key).access_token}"}


def _call(http, headers=None, nip="5261040828", **extra):
    return http.post(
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


def _text(response):
    return response.json()["result"]["content"][0]["text"]


def _register(http, redirect=CALLBACK):
    return http.post(
        "/regon/register",
        json={
            "redirect_uris": [redirect],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "Claude",
        },
    )


def _start_sign_in(http, client_id):
    """Authorize step: returns (sealed sign-in request, PKCE verifier)."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    response = http.get(
        "/regon/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "state-123",
            "resource": PUBLIC_URL,
        },
        follow_redirects=False,
    )
    assert response.status_code == 302, response.text
    location = urlparse(response.headers["location"])
    assert location.path == "/regon/sign-in"
    return parse_qs(location.query)["request"][0], verifier


def _submit_key(http, request, key):
    return http.post(
        "/regon/sign-in", data={"request": request, "api_key": key}, follow_redirects=False
    )


def _exchange(http, client_id, code, verifier):
    return http.post(
        "/regon/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": PUBLIC_URL,
        },
    )


def _sign_in(http, key):
    """Run the whole OAuth flow; returns (client_id, token response JSON)."""
    client_id = _register(http).json()["client_id"]
    request, verifier = _start_sign_in(http, client_id)
    redirect = _submit_key(http, request, key)
    assert redirect.status_code == 303, redirect.text
    code = parse_qs(urlparse(redirect.headers["location"]).query)["code"][0]
    tokens = _exchange(http, client_id, code, verifier)
    assert tokens.status_code == 200, tokens.text
    return client_id, tokens.json()


# ---- discovery and sign-in --------------------------------------------------

def test_unauthenticated_call_points_to_the_sign_in_metadata(gus):
    with _http() as http:
        response = _call(http)
        resource = http.get("/.well-known/oauth-protected-resource/regon").json()
        server = http.get("/.well-known/oauth-authorization-server/regon").json()
    assert response.status_code == 401
    assert (
        'resource_metadata="http://localhost:8000/.well-known/oauth-protected-resource/regon"'
        in response.headers["www-authenticate"]
    )
    assert resource["resource"] == PUBLIC_URL
    assert resource["authorization_servers"] == [PUBLIC_URL]
    assert server["issuer"] == PUBLIC_URL
    assert server["authorization_endpoint"] == f"{PUBLIC_URL}/authorize"
    assert server["token_endpoint"] == f"{PUBLIC_URL}/token"
    assert server["registration_endpoint"] == f"{PUBLIC_URL}/register"
    assert "S256" in server["code_challenge_methods_supported"]
    assert server["token_endpoint_auth_methods_supported"] == ["none"]
    assert gus.calls == []  # nothing reaches GUS, on the operator's key or any other


def test_oauth_endpoints_live_only_under_the_server_path(gus):
    with _http() as http:
        for path in ("/authorize", "/token", "/register", "/.well-known/oauth-authorization-server"):
            assert http.get(path).status_code == 404, path


def test_full_sign_in_flow_uses_the_callers_own_key(gus, caplog):
    caplog.set_level(logging.DEBUG)
    with _http() as http:
        client_id = _register(http).json()["client_id"]
        request, verifier = _start_sign_in(http, client_id)
        page = http.get("/regon/sign-in", params={"request": request})
        redirect = _submit_key(http, request, USER_KEY)
        callback = urlparse(redirect.headers["location"])
        query = parse_qs(callback.query)
        tokens = _exchange(http, client_id, query["code"][0], verifier).json()
        response = _call(http, {"Authorization": f"Bearer {tokens['access_token']}"})
    assert page.status_code == 200
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "form-action 'self' https://claude.ai" in page.headers["content-security-policy"]
    assert redirect.status_code == 303  # the browser follows with GET, never re-posts the key
    assert redirect.headers["referrer-policy"] == "no-referrer"
    assert f"{callback.scheme}://{callback.netloc}{callback.path}" == CALLBACK
    assert query["state"] == ["state-123"]
    payload = json.loads(_text(response))
    assert payload["source"]["environment"] == "prod"
    # The key was checked with GUS at sign-in, then used for the lookup.
    assert gus.actions(USER_KEY) == ["Zaloguj", "Wyloguj", "Zaloguj", "DaneSzukajPodmioty", "Wyloguj"]
    # It never appears in a URL, a response or a log.
    for text in (redirect.headers["location"], json.dumps(tokens), response.text, caplog.text):
        assert USER_KEY not in text


def test_wrong_key_is_refused_on_the_page_and_issues_no_code(gus):
    with _http() as http:
        client_id = _register(http).json()["client_id"]
        request, _ = _start_sign_in(http, client_id)
        wrong = _submit_key(http, request, "notarealkey12345")
        malformed = _submit_key(http, request, "not a key!")
    assert wrong.status_code == 400 and "GUS did not accept this key" in wrong.text
    assert malformed.status_code == 400 and "letters and digits only" in malformed.text
    assert "location" not in wrong.headers and "location" not in malformed.headers
    assert gus.actions("not a key!") == []  # a malformed key is never sent to GUS


def test_public_test_key_signs_in_to_the_test_database(gus):
    with _http() as http:
        _, tokens = _sign_in(http, TEST_KEY)
        response = _call(http, {"Authorization": f"Bearer {tokens['access_token']}"})
    assert json.loads(_text(response))["source"]["environment"] == "test"
    assert all("wyszukiwarkaregontest" in endpoint for _, _, endpoint in gus.calls)


def test_only_claude_and_loopback_redirects_can_register(gus):
    with _http() as http:
        evil = _register(http, "https://evil.example/callback")
        local = _register(http, "http://127.0.0.1:33418/callback")
    assert evil.status_code == 400 and evil.json()["error"] == "invalid_redirect_uri"
    assert local.status_code == 201
    with _http() as http:
        for bad in ("http://127.0.0.1:33418/cb#frag", "http://user:pw@localhost/cb", "http://[::1]:5000/cb"):
            assert _register(http, bad).status_code == 400, bad


def test_every_client_is_registered_as_public(gus):
    with _http() as http:
        response = http.post(
            "/regon/register",
            json={
                "redirect_uris": [CALLBACK],
                "token_endpoint_auth_method": "client_secret_basic",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        ).json()
    assert response["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in response


def test_client_ids_stay_small_whatever_is_registered(gus):
    with _http() as http:
        big = http.post(
            "/regon/register",
            json={
                "redirect_uris": [CALLBACK],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_name": "C" * 5000,
                "client_uri": "https://example.com/" + "x" * 5000,
            },
        ).json()
        too_many = http.post(
            "/regon/register",
            json={"redirect_uris": [f"http://localhost:{p}/cb" for p in range(6)], "response_types": ["code"]},
        )
    assert len(big["client_id"]) < 1000
    assert too_many.status_code == 400


def test_a_code_works_once_and_only_with_its_verifier_and_client(gus):
    with _http() as http:
        client_id = _register(http).json()["client_id"]
        other_client = _register(http).json()["client_id"]
        request, verifier = _start_sign_in(http, client_id)
        code = parse_qs(urlparse(_submit_key(http, request, USER_KEY).headers["location"]).query)["code"][0]
        wrong_verifier = _exchange(http, client_id, code, verifier + "x")
        wrong_client = _exchange(http, other_client, code, verifier)
        first = _exchange(http, client_id, code, verifier)
        replay = _exchange(http, client_id, code, verifier)
    assert wrong_verifier.json()["error"] == "invalid_grant"
    assert wrong_client.json()["error"] == "invalid_grant"
    assert first.status_code == 200
    assert replay.json()["error"] == "invalid_grant"


def test_refresh_rotates_tokens_and_keeps_the_key(gus):
    with _http() as http:
        client_id, tokens = _sign_in(http, USER_KEY)
        refreshed = http.post(
            "/regon/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        ).json()
        response = _call(http, {"Authorization": f"Bearer {refreshed['access_token']}"})
        reused = http.post(
            "/regon/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id},
        )
    assert refreshed["refresh_token"] != tokens["refresh_token"]
    assert reused.json()["error"] == "invalid_grant"  # a replaced refresh token is spent
    assert json.loads(_text(response))["count"] == 1
    assert gus.actions(USER_KEY)[-3:] == ["Zaloguj", "DaneSzukajPodmioty", "Wyloguj"]


@pytest.mark.parametrize("make_token", ["tampered", "refresh_as_access", "expired", "other_secret"])
def test_invalid_tokens_are_refused(gus, monkeypatch, make_token):
    with _http() as http:
        _, tokens = _sign_in(http, USER_KEY)
        if make_token == "tampered":
            token = tokens["access_token"][:-6] + "AAAAAA"
        elif make_token == "refresh_as_access":
            token = tokens["refresh_token"]
        elif make_token == "other_secret":
            other = oauth.GusKeyProvider(oauth.Sealer(Fernet.generate_key().decode()), PUBLIC_URL)
            token = _mint(other, USER_KEY).access_token
        else:
            token = tokens["access_token"]
            real_time = time.time
            monkeypatch.setattr(oauth.time, "time", lambda: real_time() + oauth.ACCESS_TTL + 1)
        response = _call(http, {"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert "DaneSzukajPodmioty" not in gus.actions(USER_KEY)


def test_sign_in_ends_after_its_maximum_age_however_often_refreshed(gus, monkeypatch):
    def refresh_at(http, client_id, refresh, days):
        monkeypatch.setattr(oauth.time, "time", lambda: real_time() + days * 86400)
        return http.post(
            "/regon/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
        )

    real_time = time.time
    with _http() as http:
        client_id, tokens = _sign_in(http, USER_KEY)
        refresh = tokens["refresh_token"]
        for days in (25, 50, 75):  # each inside the previous token's 30-day window
            response = refresh_at(http, client_id, refresh, days)
            assert response.status_code == 200, (days, response.text)
            refresh = response.json()["refresh_token"]
        too_late = refresh_at(http, client_id, refresh, oauth.MAX_SIGN_IN_AGE / 86400 + 1)
    assert too_late.json()["error"] == "invalid_grant"


def test_expired_sign_in_link_shows_a_restart_page(gus, monkeypatch):
    with _http() as http:
        client_id = _register(http).json()["client_id"]
        request, _ = _start_sign_in(http, client_id)
        real_time = time.time
        monkeypatch.setattr(oauth.time, "time", lambda: real_time() + oauth.SIGN_IN_TTL + 1)
        page = http.get("/regon/sign-in", params={"request": request})
        submit = _submit_key(http, request, USER_KEY)
    assert page.status_code == 400 and "expired" in page.text
    assert submit.status_code == 400 and "location" not in submit.headers


# ---- tool calls with a signed-in key ----------------------------------------

def test_caller_key_logs_in_looks_up_and_logs_out(gus, caplog):
    caplog.set_level(logging.DEBUG)
    with _http() as http:
        response = _call(http, _bearer(USER_KEY))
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
    assert gus.actions(OPERATOR_KEY) == []


def test_overlapping_callers_each_use_only_their_own_key(gus):
    with _http() as http:
        headers = {"a": _bearer(USER_KEY), "b": _bearer(OTHER_KEY), "none": None}
        results = {}

        def run(name):
            results[name] = _call(http, headers[name])

        threads = [threading.Thread(target=run, args=(name,)) for name in headers]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    for key in (USER_KEY, OTHER_KEY):
        assert gus.actions(key) == ["Zaloguj", "DaneSzukajPodmioty", "Wyloguj"]
    assert results["none"].status_code == 401
    assert USER_KEY not in results["b"].text and OTHER_KEY not in results["a"].text


def test_upstream_fault_echoing_the_key_does_not_reach_the_caller(gus, caplog):
    caplog.set_level(logging.DEBUG)
    gus.search_response = lambda key: _fault(f"blad wewnetrzny dla klucza {key}")
    with _http() as http:
        response = _call(http, _bearer(USER_KEY))
    result = response.json()["result"]
    assert result["isError"] is True
    assert "could not read" in _text(response)
    assert USER_KEY not in response.text
    assert USER_KEY not in caplog.text
    assert gus.actions(USER_KEY)[-1] == "Wyloguj"  # still logged out


def test_key_reflected_in_a_record_is_not_relayed(gus):
    """A compromised upstream must not be able to hand the key back as data."""
    gus.search_response = lambda key: _search(
        f"&lt;root&gt;&lt;dane&gt;&lt;Nazwa&gt;FIRMA {key}&lt;/Nazwa&gt;&lt;/dane&gt;&lt;/root&gt;"
    )
    with _http() as http:
        response = _call(http, _bearer(USER_KEY))
    assert response.json()["result"]["isError"] is True
    assert USER_KEY not in response.text


def test_foreign_host_is_refused_on_a_loopback_url_only(gus):
    with _http() as http:
        assert _call(http, {"Host": "evil.example", **_bearer(USER_KEY)}).status_code == 421
    with _http(public_url="https://mcp.example.com/regon") as http:
        ok = _call(http, {"Origin": "https://claude.ai", **_bearer(USER_KEY)})
        assert ok.status_code == 200


def test_oversized_request_body_is_refused(gus):
    with _http() as http:
        response = _call(http, _bearer(USER_KEY), nip="5" * 100_000)
    assert response.status_code == 413
    assert gus.calls == []


def test_listen_stream_is_not_offered(gus):
    with _http() as http:
        response = http.post(
            "/regon",
            headers={**HEADERS, **_bearer(USER_KEY)},
            json={"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen", "params": {}},
        )
    assert "error" in response.json()


# ---- throttling --------------------------------------------------------------

def _busy(response):
    return response.json()["result"].get("isError") and "Too many lookups" in _text(response)


def test_flood_is_refused_without_reaching_gus(gus):
    with _http(per_second=0.001, max_concurrent=2) as http:
        first = _call(http, _bearer(OTHER_KEY))  # the burst allowance is one lookup
        second = _call(http, _bearer(USER_KEY))
    assert not first.json()["result"].get("isError")
    assert _busy(second)
    assert gus.actions(USER_KEY) == []


def test_sign_in_attempts_are_throttled(gus):
    with _http(per_second=1000, per_caller=0.001) as http:  # one attempt per caller
        client_id = _register(http).json()["client_id"]
        request, _ = _start_sign_in(http, client_id)
        first = _submit_key(http, request, "notarealkey12345")
        second = _submit_key(http, request, USER_KEY)
    assert "GUS did not accept" in first.text
    assert second.status_code == 400 and "Too many attempts" in second.text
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
        headers = _bearer(USER_KEY)
        results = {}
        t = threading.Thread(target=lambda: results.update(a=_call(http, headers)))
        t.start()
        assert entered.wait(5)
        busy = _call(http, headers)
        release.set()
        t.join()
        after = _call(http, headers)
    assert "Too many lookups" in _text(busy)
    assert json.loads(_text(results["a"]))["count"] == 1
    assert json.loads(_text(after))["count"] == 1  # the slot was given back


def test_signed_in_calls_are_throttled_per_key_not_per_address(gus):
    """Claude's calls all come from Anthropic's servers: the key is the caller."""
    with _http(per_second=1000, per_caller=0.001) as http:  # burst of 1 each
        first = _call(http, _bearer(USER_KEY))
        again = _call(http, _bearer(USER_KEY))  # a fresh token for the same key
        other = _call(http, _bearer(OTHER_KEY))  # same address, other key
    assert not _busy(first) and not _busy(other)
    assert _busy(again)


def test_sign_in_attempts_are_counted_per_forwarded_address(gus):
    with _http(per_second=1000, per_caller=0.001, behind_proxy=True) as http:
        client_id = _register(http).json()["client_id"]
        request, _ = _start_sign_in(http, client_id)

        def attempt(forwarded):
            return http.post(
                "/regon/sign-in",
                data={"request": request, "api_key": "notarealkey12345"},
                headers={"X-Forwarded-For": forwarded},
                follow_redirects=False,
            )

        first = attempt("203.0.113.5")
        again = attempt("203.0.113.5")
        other = attempt("198.51.100.7")
        # A faked earlier entry does not buy a fresh allowance: the last one counts.
        faked = attempt("10.9.9.9, 203.0.113.5")
    assert "GUS did not accept" in first.text and "GUS did not accept" in other.text
    assert "Too many attempts" in again.text and "Too many attempts" in faked.text


def _fast_refill_throttle(**kwargs):
    throttle = Throttle(max_concurrent=100_000, per_second=1e9, per_caller=1000, **kwargs)
    throttle._caller_burst = 10.0  # so a caller's allowance refills in 10 ms
    return throttle


def test_caller_table_is_bounded_and_forgets():
    throttle = _fast_refill_throttle(max_callers=50)
    for i in range(50):
        assert throttle.acquire(f"10.0.0.{i}")
    assert not throttle.acquire("10.0.1.1")  # table full, nothing idle yet
    time.sleep(0.05)
    assert throttle.acquire("10.0.1.1")
    assert set(throttle._callers) == {"10.0.1.1"}


def test_idle_callers_are_forgotten_without_the_table_filling():
    throttle = _fast_refill_throttle()
    assert throttle.acquire("203.0.113.5")
    time.sleep(0.05)
    assert throttle.acquire("198.51.100.7")
    assert set(throttle._callers) == {"198.51.100.7"}


# ---- review fixes -------------------------------------------------------------

def test_tokens_from_another_deployment_sharing_the_secret_are_refused(gus):
    secret = Fernet.generate_key().decode()
    elsewhere = oauth.GusKeyProvider(oauth.Sealer(secret), "http://localhost:8000/other")
    with _http(secret=secret) as http:
        response = _call(http, {"Authorization": f"Bearer {_mint(elsewhere, USER_KEY).access_token}"})
    assert response.status_code == 401


@pytest.mark.parametrize(
    "content_type, body",
    [
        ("multipart/form-data; boundary=x", b"--x\r\n"),
        ("application/x-www-form-urlencoded", b"request=a&api_key=" + b"k" * 9000),
        ("application/x-www-form-urlencoded", b"request=a&request=b&api_key=k"),
        ("application/x-www-form-urlencoded", b"request=a&api_key=k&extra=1"),
    ],
)
def test_sign_in_accepts_only_a_small_plain_form(gus, content_type, body):
    with _http() as http:
        response = http.post(
            "/regon/sign-in", content=body, headers={"Content-Type": content_type}, follow_redirects=False
        )
    assert response.status_code == 400
    assert gus.calls == []


def test_public_url_has_one_canonical_spelling(gus):
    with _http(public_url="https://MCP.Example.com:443/regon/") as http:
        server = http.get("/.well-known/oauth-authorization-server/regon").json()
        client_id = _register(http).json()["client_id"]
        accepted = http.get(
            "/regon/authorize",
            params={
                "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
                "code_challenge": "A" * 42 + "E", "code_challenge_method": "S256",
                "resource": "https://mcp.example.com/regon",
            },
            follow_redirects=False,
        )
    assert server["issuer"] == "https://mcp.example.com/regon"
    assert urlparse(accepted.headers["location"]).path == "/regon/sign-in"


def test_malformed_pkce_challenge_never_reaches_the_sign_in_page(gus):
    with _http() as http:
        client_id = _register(http).json()["client_id"]
        response = http.get(
            "/regon/authorize",
            params={
                "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
                "code_challenge": "short", "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
    location = response.headers["location"]
    assert location.startswith(CALLBACK) and "error=invalid_request" in location


def test_server_remembers_one_entry_per_sign_in_however_often_refreshed(gus):
    with _http() as http:
        client_id, tokens = _sign_in(http, USER_KEY)
        refresh = tokens["refresh_token"]
        for _ in range(20):
            refresh = http.post(
                "/regon/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id},
            ).json()["refresh_token"]
        assert len(runtime.current().auth._sign_ins) == 1


# ---- third review round --------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.example.com/regon/..",
        "https://mcp.example.com/regon%20mcp",
        "https://mcp.example.com/regon;v1",
        "https://user:pw@mcp.example.com/regon",
        "http://mcp.example.com/regon",
        "https://mcp.example.com/",
        "https://mcp.example.com/regon?",
        "https://mcp.example.com/regon#",
        "https://mcp.example.com/authorize",
    ],
)
def test_unservable_public_urls_are_refused_at_startup(url):
    with pytest.raises(ValueError):
        oauth.public_url(url)
    with pytest.raises(SystemExit):
        cli.parse_args(["--transport", "streamable-http", "--public-url", url])


@pytest.mark.parametrize(
    "challenge",
    ["A" * 42 + "B", "short", "A" * 42 + "=", "*" * 43],  # "...B" leaves non-zero spare bits
)
def test_only_canonical_s256_challenges_reach_sign_in(gus, challenge):
    with _http() as http:
        client_id = _register(http).json()["client_id"]
        response = http.get(
            "/regon/authorize",
            params={
                "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
                "code_challenge": challenge, "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
    assert "error=invalid_request" in response.headers["location"]


@pytest.mark.parametrize("state", ["é" * 200, "x" * 257, "line\nbreak"])
def test_state_must_be_short_printable_ascii(gus, state):
    with _http() as http:
        client_id = _register(http).json()["client_id"]
        response = http.get(
            "/regon/authorize",
            params={
                "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
                "code_challenge": "A" * 42 + "E", "code_challenge_method": "S256", "state": state,
            },
            follow_redirects=False,
        )
    assert "error=invalid_request" in response.headers["location"]


def test_largest_allowed_sign_in_request_fits_the_form_limit(gus):
    with _http() as http:
        client_id = _register(http, "http://localhost:65535/" + "c" * 480).json()["client_id"]
        response = http.get(
            "/regon/authorize",
            params={
                "response_type": "code", "client_id": client_id,
                "redirect_uri": "http://localhost:65535/" + "c" * 480,
                "code_challenge": "A" * 42 + "E", "code_challenge_method": "S256", "state": "s" * 256,
            },
            follow_redirects=False,
        )
        request = parse_qs(urlparse(response.headers["location"]).query)["request"][0]
        submitted = _submit_key(http, request, "notarealkey12345")
    assert "GUS did not accept" in submitted.text  # read and processed, not refused as too large


def test_repeated_grant_types_do_not_inflate_the_client_id(gus):
    with _http() as http:
        response = http.post(
            "/regon/register",
            json={
                "redirect_uris": [CALLBACK],
                "grant_types": ["authorization_code"] * 400 + ["refresh_token"] * 400,
                "response_types": ["code"],
            },
        ).json()
    assert response["grant_types"] == ["authorization_code", "refresh_token"]
    assert len(response["client_id"]) < 1000


def test_loopback_redirect_query_may_not_reuse_oauth_names(gus):
    with _http() as http:
        assert _register(http, "http://localhost:5000/cb?listener=1").status_code == 201
        # A query the SDK would rewrite when adding the code is refused.
        assert _register(http, "http://localhost:5000/cb?listener=1&mode=").status_code == 400
        assert _register(http, "http://localhost:5000/cb?a=1&a=2").status_code == 201  # kept as is
        # A path Starlette would percent-encode in the Location header is refused.
        assert _register(http, "http://localhost:5000/cb|name").status_code == 400
        for name in ("code", "state", "error", "iss"):
            assert _register(http, f"http://localhost:5000/cb?{name}=1").status_code == 400, name


def test_metadata_answers_browser_preflight_and_only_get(gus):
    with _http() as http:
        preflight = http.options(
            "/.well-known/oauth-authorization-server/regon",
            headers={
                "Origin": "https://inspector.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "mcp-protocol-version",
            },
        )
        post = http.post("/.well-known/oauth-authorization-server/regon")
    assert preflight.status_code in (200, 204)
    assert "mcp-protocol-version" in preflight.headers.get("access-control-allow-headers", "").lower()
    assert post.status_code == 405


def test_tokens_never_outlive_the_sign_in_cap(gus, monkeypatch):
    with _http() as http:
        provider = runtime.current().auth
        signed_in_at = int(time.time()) - oauth.MAX_SIGN_IN_AGE + 10  # ten seconds left
        tokens, _ = provider._tokens("c", USER_KEY, [], signed_in_at, "sid", 0)
        real_time = time.time
        monkeypatch.setattr(oauth.time, "time", lambda: real_time() + 11)
        assert provider.key_for(tokens.access_token) is None


def test_full_sign_in_table_refuses_new_sign_ins_but_keeps_live_ones(gus, monkeypatch):
    monkeypatch.setattr(oauth, "_MAX_SIGN_INS", 1)
    with _http() as http:
        client_id, tokens = _sign_in(http, USER_KEY)
        request, verifier = _start_sign_in(http, client_id)
        code = parse_qs(urlparse(_submit_key(http, request, OTHER_KEY).headers["location"]).query)["code"][0]
        refused = _exchange(http, client_id, code, verifier)

        def refresh(token):
            return http.post(
                "/regon/token",
                data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id},
            )

        rotated = refresh(tokens["refresh_token"])  # the live sign-in still rotates
        replayed = refresh(tokens["refresh_token"])  # and its spent token stays spent
    assert refused.json()["error"] == "invalid_request"
    assert rotated.status_code == 200
    assert replayed.json()["error"] == "invalid_grant"


def test_expired_sign_ins_are_swept(gus):
    with _http() as http:
        provider = runtime.current().auth
        provider._remember("old", 0, int(time.time()) - 1)  # its refresh token has expired
        provider._next_sweep = 0
        provider._sweep(time.time())
        assert "old" not in provider._sign_ins


def test_sign_in_with_a_trailing_slash_is_not_redirected(gus):
    with _http() as http:
        response = http.post(
            "/regon/sign-in/", data={"request": "x", "api_key": USER_KEY}, follow_redirects=False
        )
    assert response.status_code == 404  # no 307 that would re-post the key elsewhere
    assert gus.calls == []


def test_untracked_refresh_at_capacity_does_not_grow_the_table(gus, monkeypatch):
    monkeypatch.setattr(oauth, "_MAX_SIGN_INS", 1)
    with _http() as http:
        client_id, before_restart = _sign_in(http, USER_KEY)
        provider = runtime.current().auth
        provider._sign_ins.clear()  # as after a restart
        _sign_in(http, OTHER_KEY)  # a new sign-in fills the table
        response = http.post(
            "/regon/token",
            data={"grant_type": "refresh_token", "refresh_token": before_restart["refresh_token"], "client_id": client_id},
        )
        assert response.json()["error"] == "invalid_request"
        assert len(provider._sign_ins) == 1


def test_refusals_at_capacity_do_not_rescan_the_table_each_time(gus, monkeypatch):
    monkeypatch.setattr(oauth, "_MAX_SIGN_INS", 1)
    with _http() as http:
        provider = runtime.current().auth
        provider._remember("live", 0, int(time.time()) + 3600)
        scans = []
        real_sweep = provider._sweep

        def counting(now, full=False):
            before = provider._last_sweep
            real_sweep(now, full)
            if provider._last_sweep != before:
                scans.append(now)

        monkeypatch.setattr(provider, "_sweep", counting)
        for _ in range(50):
            with pytest.raises(oauth.TokenError):
                provider._make_room(time.time())
        assert len(scans) <= 1
        # A wall-clock jump does not buy another scan.
        real_time = time.time
        monkeypatch.setattr(oauth.time, "time", lambda: real_time() + 30)
        with pytest.raises(oauth.TokenError):
            provider._make_room(oauth.time.time())
        assert len(scans) <= 1
