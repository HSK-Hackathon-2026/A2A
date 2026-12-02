"""Two doors that were open: a seller's endpoint URL pointing into our own network, and a call's record being
readable by anyone who knew its id."""
import httpx
import pytest
from agent_market.http_agent import HttpAgentError, validate_endpoint, verify_market_signature
from conftest import login

OWN = "http://127.0.0.1:4100"


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:4000/admin",                 # another service on this machine
    "http://localhost:4000/",                      # the same, by name
    "http://169.254.169.254/latest/meta-data/",    # cloud metadata
    "http://10.0.0.5/", "http://192.168.0.10:8080/", "http://172.16.3.4/",
    "http://[::1]:4000/", "http://0.0.0.0/",
    "http://127.0.0.1:4101/",                      # our host, another port: not our origin
    "http://user:pw@8.8.8.8/",                     # credentials in the URL
    "ftp://8.8.8.8/", "http:///nohost", "not a url",
])
def test_endpoints_inside_our_network_are_refused(url, monkeypatch):
    monkeypatch.delenv("AGENT_ENDPOINT_ALLOW_PRIVATE", raising=False)
    with pytest.raises(HttpAgentError):
        validate_endpoint(url, OWN)


def test_public_addresses_and_our_own_origin_are_allowed(monkeypatch):
    monkeypatch.delenv("AGENT_ENDPOINT_ALLOW_PRIVATE", raising=False)
    assert validate_endpoint("https://8.8.8.8/agent", OWN)                      # a public address (nothing is fetched here)
    assert validate_endpoint(f"{OWN}/examples/agents/unit-convert", OWN)        # the market's own example endpoints
    with pytest.raises(HttpAgentError):
        validate_endpoint("http://127.0.0.1:4100/x", None)                      # ...only when it really is our origin
    for path in ("/api/v1/admin/sweep-unredeemed",                              # a route that trusts loopback callers
                 "/examples/agents/../../api/v1/admin/sweep-unredeemed", "/examples/agents/%2e%2e/x", "/", ""):
        with pytest.raises(HttpAgentError):                                     # ...and only those endpoints
            validate_endpoint(OWN + path, OWN)
    monkeypatch.setenv("AGENT_ENDPOINT_ALLOW_PRIVATE", "1")                     # one-machine development
    assert validate_endpoint("http://127.0.0.1:9000/agent", OWN)


def test_signature_helper_compares_in_constant_time_and_still_works():
    assert not verify_market_signature("s", b"{}", None, None)
    assert not verify_market_signature("s", b"{}", "0", "00")


def test_a_seller_cannot_register_a_local_service_as_its_endpoint(stack):
    provider = login(stack["market"].url, "provider", "provider1234")
    body = {"kind": "http", "name": "Inside Job", "category": "Test", "endpoint": "http://127.0.0.1:4000/healthz",
            "pricing": {"model": "per_call", "price": "0.01"}, "sample_input": {"x": 1}}
    r = provider.post("/api/v1/agents", json=body)
    assert r.status_code == 400 and "private addresses" in r.text  # refused before the health check goes out


def test_a_calls_record_is_for_its_buyer_and_the_operator(stack):
    base = stack["market"].url
    demo, provider, admin = login(base), login(base, "provider", "provider1234"), login(base, "admin", "admin1234")
    res = demo.post("/api/v1/me/calls", json={"agent_id": "word-stats", "input": {"text": "a b c"}, "wait": True}).json()
    assert res["status"] == "succeeded", res
    url = f"/api/v1/invocations/{res['invocation_id']}"
    assert demo.get(url).status_code == 200 and admin.get(url).json()["id"] == res["invocation_id"]
    assert httpx.get(base + url).status_code == 404        # no login: as if it did not exist
    assert provider.get(url).status_code == 404            # someone else's login: the same
    assert demo.get("/api/v1/invocations/inv_nope").status_code == 404


def test_our_own_agent_call_cannot_run_the_loopback_only_sweep(stack):
    # a seller's endpoint name that resolves to loopback when the market connects would bring the market's own
    # call here, from 127.0.0.1: the headers every agent call carries give it away
    url = stack["market"].url + "/api/v1/admin/sweep-unredeemed"
    r = httpx.post(url, headers={"X-Market-Invocation": "inv_x", "X-Market-Agent": "a"}, json={"input": {}})
    assert r.status_code == 403 and "agent call" in r.text
    assert validate_endpoint("https://market.example/shop/examples/agents/unit-convert", "https://market.example/shop")
    with pytest.raises(HttpAgentError):
        validate_endpoint("https://market.example/examples/agents/unit-convert", "https://market.example/shop")
