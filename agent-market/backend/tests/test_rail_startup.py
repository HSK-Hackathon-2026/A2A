"""The market starts without HSP: HSP's server is asked in the background, an unreachable server only makes paid
calls answer ``hsp_unreachable``, and paid calls work as soon as it answers again."""
import os
import time

import httpx
import pytest
from conftest import fake_rail, fast, login


@pytest.fixture(scope="module")
def down(tmp_path_factory):
    from hspkit.testing import UvicornThread, free_port

    os.environ["LLM_DISABLED"] = "1"
    from agent_market.app import create_app

    rail, fake, node = fake_rail()
    fake.forbidden = True  # like HSP QA for an IP that is not allow-listed
    port = free_port()
    app = create_app(tmp_path_factory.mktemp("down"), f"http://127.0.0.1:{port}", rail=rail)
    fast(app)
    server = UvicornThread(app, port=port).start()
    end = time.time() + 30
    while time.time() < end and "word-stats" not in {a["id"] for a in httpx.get(f"{server.url}/api/v1/agents").json()}:
        time.sleep(0.2)
    yield {"market": server, "app": app, "hsp": fake, "chain": node}
    server.stop()


def test_the_market_starts_and_says_hsp_is_unreachable(down):
    base = down["market"].url
    end = time.time() + 10
    while time.time() < end and httpx.get(f"{base}/api/v1/system").json()["hsp"]["reachable"] is None:
        time.sleep(0.1)
    hsp = httpx.get(f"{base}/api/v1/system").json()["hsp"]
    assert hsp["reachable"] is False and hsp["pay_to"] and hsp["treasury_custodial"] is True
    assert "word-stats" in {a["id"] for a in httpx.get(f"{base}/api/v1/agents").json()}  # the catalogue is up
    c = login(base)
    r = c.post("/api/v1/agents/web-search/invoke", json={"input": {"query": "down"}})
    assert r.status_code == 502 and r.json()["error"] == "hsp_unreachable"
    job = c.post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "down"}, "wait": True}).json()
    assert job["status"] == "error" and job["code"] == "hsp_unreachable"
    assert c.get("/api/v1/me/wallet").status_code == 200  # the wallet view reads the chain, not HSP


def test_paid_calls_work_once_hsp_answers(down):
    down["hsp"].forbidden = False
    c = login(down["market"].url)
    job = c.post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "up"}, "wait": True}).json()
    assert job["status"] == "succeeded", job
    assert httpx.get(f"{down['market'].url}/api/v1/system").json()["hsp"]["reachable"] is True
