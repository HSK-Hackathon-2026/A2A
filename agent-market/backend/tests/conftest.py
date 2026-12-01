import asyncio
import os
import time

import httpx
import pytest

os.environ.setdefault("SEARCH_OFFLINE", "1")


def pytest_configure(config):
    config.addinivalue_line("markers", "llm: tests that call the real local gemma4 model via Ollama")
    config.addinivalue_line("markers", "browser: tests that load the built frontend in headless Chrome")


@pytest.fixture(scope="module")
def stack(tmp_path_factory, request):
    """HSP gateway sandbox + AgentPort / Delego (Spend Guard embedded) on free ports (LLM disabled unless opted in)."""
    from hsp_gateway.app import create_app as gateway_app
    from hspkit.testing import UvicornThread, free_port

    llm = getattr(request.module, "USE_LLM", False)
    if not llm:
        os.environ["LLM_DISABLED"] = "1"
    else:
        os.environ.pop("LLM_DISABLED", None)
    from agent_market.app import create_app as market_app

    gport = free_port()
    gw = UvicornThread(gateway_app(tmp_path_factory.mktemp("gw"), f"http://127.0.0.1:{gport}", block_time=0.25),
                       port=gport).start()
    mport = free_port()
    app = market_app(tmp_path_factory.mktemp("market"), f"http://127.0.0.1:{mport}", gw.url)
    market = UvicornThread(app, port=mport).start()
    # wait for demo seed (wallets + uploaded example agents)
    end = time.time() + 30
    while time.time() < end:
        ids = {a["id"] for a in httpx.get(f"{market.url}/api/v1/agents").json()}
        if {"word-stats", "unit-converter"} <= ids:
            break
        time.sleep(0.3)
    yield {"gw": gw, "market": market, "app": app}
    market.stop()
    gw.stop()


def login(base: str, username: str = "demo", password: str = "demo1234") -> httpx.Client:
    c = httpx.Client(base_url=base, timeout=60)
    r = c.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    c.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return c


def wait_call(c: httpx.Client, call_id: str, timeout: float = 60) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/v1/me/calls/{call_id}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.3)
    raise AssertionError("call did not finish")


def run(coro):
    return asyncio.run(coro)
