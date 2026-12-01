"""Automatic provider settlement: the background loop pays providers once they are owed ≥ SETTLEMENT_MIN_USD,
or once their oldest unsettled entry is older than SETTLEMENT_MAX_AGE_SEC. The operator's manual run shares the
same lock, so no ledger entry is ever paid twice."""
import os
import time

import pytest
from conftest import login

ENV = {"SETTLEMENT_INTERVAL_SEC": "1", "SETTLEMENT_MIN_USD": "0.025", "SETTLEMENT_MAX_AGE_SEC": "3600"}


@pytest.fixture(scope="module", autouse=True)
def _auto_settlement_env():
    old = {k: os.environ.get(k) for k in ENV}
    os.environ.update(ENV)  # read by create_app(), i.e. before the module's stack starts
    yield
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def _ledger(admin, provider_name: str) -> dict:
    return next((p for p in admin.get("/api/v1/ledger").json()["providers"] if p["provider_name"] == provider_name), {})


def _wait(pred, timeout: float = 15) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.3)
    return False


def test_auto_settlement_by_amount_and_by_age(stack):
    base = stack["market"].url
    demo, admin = login(base), login(base, "admin", "admin1234")
    system = admin.get("/api/v1/system").json()["settlement"]
    assert system["auto"] is True and system["interval_sec"] == 1 and system["min_usd"] == "0.025"

    def search(q: str) -> None:
        r = demo.post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": q}, "wait": True}).json()
        assert r["status"] == "succeeded", r

    search("auto settlement 1")  # Market Labs is owed $0.01 < $0.025 → not yet
    time.sleep(2.5)
    assert _ledger(admin, "Market Labs")["unsettled"] == "0.01"
    search("auto settlement 2")
    search("auto settlement 3")  # $0.02 after two calls is still below; $0.03 ≥ $0.025 → the loop pays it
    assert _wait(lambda: _ledger(admin, "Market Labs").get("unsettled") == "0.00"), _ledger(admin, "Market Labs")
    auto = [s for s in admin.get("/api/v1/ledger").json()["settlements"] if s.get("mode") == "auto"]
    assert auto and auto[0]["status"] == "executed" and auto[0]["tx_hash"] and auto[0]["amount"] == "0.03"

    # by age: a balance under the threshold (but above the $0.01 dust floor) is paid once it is old enough
    for i in range(3):  # TransLite nets $0.004 per call → $0.012
        r = demo.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "wait": True,
                                                "input": {"text": f"Old unsettled {i}", "target_lang": "ko"}}).json()
        assert r["status"] == "succeeded", r
    time.sleep(2.5)
    assert _ledger(admin, "TransLite")["unsettled"] == "0.012"  # young and < $0.025 → untouched
    stack["app"].state.market.db.execute(
        "UPDATE ledger SET created_at = '2020-01-01T00:00:00Z' WHERE status = 'unsettled' AND agent_id = 'translator-lite'")
    assert _wait(lambda: _ledger(admin, "TransLite").get("unsettled") == "0.00")
    # the operator's manual run finds nothing left to pay twice
    assert all(s["provider_name"] not in ("Market Labs", "TransLite")
               for s in admin.post("/api/v1/settlements/run").json())
