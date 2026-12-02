"""The HSP merchant was renamed (Agent Market → AgentPort). An instance that ran under the old name restarts and keeps
working: the gateway record is renamed in place (same app_key), spend policies and the treasury label are carried
over, the guard's directory drops the old name, and new Cart Mandates carry the new name and AP- ids."""
import os
import time

import httpx
import pytest
from conftest import login, wait_call


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    from hsp_gateway.app import create_app as gateway_app
    from hspkit.testing import UvicornThread, free_port

    os.environ["LLM_DISABLED"] = "1"
    port = free_port()
    gw = UvicornThread(gateway_app(tmp_path_factory.mktemp("gw"), f"http://127.0.0.1:{port}", block_time=0.25),
                       port=port).start()
    yield gw
    gw.stop()


def _market(data, gw_url: str, merchant_name: str | None):
    """Start the app on ``data``; ``merchant_name`` set → behaves like the release that used that name."""
    from agent_market.app import create_app
    from hspkit.testing import UvicornThread, free_port

    if merchant_name:
        os.environ["HSP_MERCHANT_NAME"] = merchant_name
    else:
        os.environ.pop("HSP_MERCHANT_NAME", None)
    try:
        port = free_port()
        app = create_app(data, f"http://127.0.0.1:{port}", gw_url)
        srv = UvicornThread(app, port=port).start()
    finally:
        os.environ.pop("HSP_MERCHANT_NAME", None)
    end = time.time() + 30
    while time.time() < end:
        if {"translator-lite", "word-stats"} <= {a["id"] for a in httpx.get(f"{srv.url}/api/v1/agents").json()}:
            break
        time.sleep(0.3)
    return srv, app


def test_restart_after_rename_migrates_merchant_policies_and_keeps_paying(gateway, tmp_path):
    data = tmp_path / "market"
    # 1. the release that registered the merchant as "Agent Market"
    old, _ = _market(data, gateway.url, "Agent Market")
    try:
        c = login(old.url)
        assert c.get("/api/v1/me/guard").json()["wallet"]["policy"]["allowed_merchants"] == ["Agent Market"]
        assert c.get("/api/v1/system").json()["hsp"]["merchant"] == "Agent Market"
    finally:
        old.stop()
    legacy = (data / "hsp-merchant-agent-market.json").read_text()
    listed = {m["merchant_name"]: m["app_key"] for m in httpx.get(f"{gateway.url}/sandbox/merchants").json()}
    app_key = listed["Agent Market"]
    assert app_key in legacy

    # 2. this release on the same data
    new, app = _market(data, gateway.url, None)
    try:
        c = login(new.url)
        assert c.get("/api/v1/system").json()["hsp"]["merchant"] == "AgentPort"
        listed = {m["merchant_name"]: m["app_key"] for m in httpx.get(f"{gateway.url}/sandbox/merchants").json()}
        assert listed.get("AgentPort") == app_key and "Agent Market" not in listed      # renamed in place
        assert (data / "hsp-merchant-agentport.json").exists() and not (data / "hsp-merchant-agent-market.json").exists()
        ov = c.get("/api/v1/me/guard").json()
        assert ov["wallet"]["policy"]["allowed_merchants"] == ["AgentPort"]
        assert [m["name"] for m in ov["merchants"]] == ["AgentPort"]
        engine = app.state.guard.guard
        labels = {w["label"] for w in engine.list_wallets(None, "treasury")}
        assert "AgentPort treasury" in labels and "Agent Market treasury" not in labels
        # a paid call goes through the guard under the new name and new ids
        job = c.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "input": {"text": "Renamed merchant", "target_lang": "ko"},
                                               "wait": True}).json()
        if job.get("status") == "running":
            job = wait_call(c, job["id"])
        assert job["status"] == "succeeded", job
        rc = job["receipt"]
        assert rc["merchant"] == "AgentPort" and rc["cart_mandate_id"].startswith("AP-") and rc["payment_id"].startswith("ap_")
        # the gateway flow carries the new name on the Cart Mandate
        flow = httpx.get(f"{gateway.url}/api/v1/payment/flow/{rc['flow_id']}").json()["data"]
        assert flow["cart_mandate"]["contents"]["merchant_name"] == "AgentPort"
        # idempotent: running the migration again changes nothing
        assert engine.rename_merchant(("Agent Market",), "AgentPort") == {"policies": 0, "wallets": 0, "directory": 0}
    finally:
        new.stop()
