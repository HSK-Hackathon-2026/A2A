"""scripts/hsp-mcp-pay.py: what it writes down about signatures, and how that stops a second run.

A signature for an HSP payment stays usable for up to an hour. A run that forgets one (it crashed, the order id
changed, two runs overlapped) could put a second signature next to it, and both could be submitted.
"""
import importlib.util
import time
from pathlib import Path

import pytest
from hspkit.hsp_mcp_pay import PayResult

PAYER = "0xA6D261FE3cb2F4f015A3c8B9BcF0A5BCc03bdc10"
OTHER = "0x9999999999999999999999999999999999999999"


@pytest.fixture
def runner(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[3] / "scripts" / "hsp-mcp-pay.py"
    spec = importlib.util.spec_from_file_location("hsp_mcp_pay_script", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "RECORDS", tmp_path / "records")
    return mod


def test_deadline_written_before_signing_blocks_every_later_order_of_that_payer(runner):
    deadline = int(time.time()) + 3600
    assert runner.live_signature(PAYER) is None
    runner.note_signing("flow-a", PAYER, deadline)  # ... and the run dies here, before it could save a result
    assert runner.live_signature(PAYER) == deadline  # a new order (another flow) is covered too
    assert runner.live_signature(PAYER.lower()) == deadline
    assert runner.live_signature(OTHER) is None  # another wallet is not held up


def test_only_the_payment_run_itself_clears_the_note_made_before_signing(runner):
    deadline = int(time.time()) + 3600
    runner.note_signing("flow-a", PAYER, deadline)
    runner.save(PayResult("failed", "Could not sign", flow_id="flow-a"), PAYER, paid_through=True)
    assert runner.live_signature(PAYER) is None  # the run ended in order and the wallet never signed

    runner.note_signing("flow-b", PAYER, deadline)  # ... and this run dies; the signature may be with the server
    for outcome in ("pending", "failed", "settled"):  # whatever a later status query (--track) finds
        runner.save(PayResult(outcome, "", flow_id="flow-b", status="payment-required"))
        assert runner.live_signature(PAYER) == deadline


def test_settled_payment_still_holds_the_payer_until_the_signature_is_dead(runner):
    deadline = int(time.time()) + 3600
    runner.note_signing("flow-c", PAYER, deadline)
    runner.save(PayResult("unknown", "No response to submit_payment", flow_id="flow-c", signed_until=deadline), PAYER, paid_through=True)
    assert runner.live_signature(PAYER) == deadline  # submitted or not, that signature is out there
    runner.save(PayResult("settled", "", flow_id="flow-c", status="payment-successful"))  # a later --track
    assert runner.live_signature(PAYER) == deadline  # "settled" is the server's word; the deadline is ours
    record = runner.read_record(runner.record_path("flow-c"))
    assert record["payer"] == PAYER and record["signed_until"] == deadline and record["outcome"] == "settled"
    assert [h["outcome"] for h in record["history"]] == ["unknown"]  # the earlier result is not overwritten


def test_another_wallet_cannot_write_into_a_flows_record(runner):
    deadline = int(time.time()) + 3600
    runner.note_signing("flow-d", OTHER, deadline)  # OTHER signed for this order and its run died
    with pytest.raises(SystemExit):  # PAYER is pointed at the same order: even a declined dry run must not save
        runner.save(PayResult("declined", "Approval before signing was declined", flow_id="flow-d"), PAYER, paid_through=True)
    with pytest.raises(SystemExit):
        runner.note_signing("flow-d", PAYER, deadline + 60)
    assert runner.read_record(runner.record_path("flow-d"))["payer"] == OTHER
    assert runner.live_signature(OTHER) == deadline  # OTHER's signature is still in sight
    assert not runner.same_payer(runner.read_record(runner.record_path("flow-d")), PAYER)
    assert runner.same_payer({}, PAYER) and runner.same_payer({"payer": PAYER.lower()}, PAYER)


def test_record_without_a_payer_counts_for_everyone_and_an_unreadable_record_stops_the_run(runner):
    deadline = int(time.time()) + 600
    runner.write_record(runner.record_path("old"), {"flow_id": "old", "signed_until": deadline, "outcome": "unknown"})
    assert runner.live_signature(PAYER) == deadline and runner.live_signature(OTHER) == deadline
    for name, text in (("broken.json", "{not json"), ("list.json", "[1, 2]"), ("empty.json", "")):
        bad = runner.RECORDS / name
        bad.write_text(text, encoding="utf-8")
        with pytest.raises(SystemExit):  # it may be hiding a live signature
            runner.live_signature(PAYER)
        bad.unlink()


def test_flow_id_from_the_server_never_chooses_the_directory(runner):
    for flow_id in ["../../etc/passwd", "a/b", "", "x" * 500, "..", "flow\n1"]:
        path = runner.record_path(flow_id)
        assert path.parent == runner.RECORDS and path.name.startswith("flow-")


def test_one_run_per_paying_wallet(runner):
    lock = runner.lock_payer(PAYER)
    with pytest.raises(SystemExit):
        runner.lock_payer(PAYER.lower())  # the same wallet, written differently
    runner.lock_payer(OTHER).close()  # another wallet is free
    lock.close()
    # the lock is on the open file: a run that ended (or died) leaves the file behind, but not the lock
    assert (runner.RECORDS / f"{PAYER.lower()}.lock").exists()
    runner.lock_payer(PAYER).close()
    assert runner.live_signature(PAYER) is None  # and the lock file is not mistaken for a record


def test_one_run_per_order_whichever_wallet(runner):
    lock = runner.lock_flow("flow-e")
    with pytest.raises(SystemExit):
        runner.lock_flow("flow-e")
    runner.lock_flow("flow-f").close()  # another order is free
    runner.lock_payer(PAYER).close()  # and the order's lock is not the wallet's
    lock.close()
    runner.lock_flow("../../etc/passwd").close()  # a hostile id still locks inside the records directory
    assert all(p.parent == runner.RECORDS for p in runner.RECORDS.iterdir())
