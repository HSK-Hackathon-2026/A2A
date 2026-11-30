from hspkit.db import Database
from hspkit.x402 import PAYWALL_SCHEMA


def test_execute_returns_rowcount_for_updates(tmp_path):
    db = Database(tmp_path / "t.db", "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER);")
    rid = db.execute("INSERT INTO t (v) VALUES (?)", (1,))
    assert rid == 1
    db.execute("INSERT INTO t (v) VALUES (?)", (2,))
    assert db.execute("UPDATE t SET v = 9 WHERE id = ? AND v = 1", (1,)) == 1
    # second identical conditional update affects nothing (must NOT return the last insert rowid)
    assert db.execute("UPDATE t SET v = 9 WHERE id = ? AND v = 1", (1,)) == 0
    assert db.execute("DELETE FROM t WHERE id = 99") == 0


def test_paywall_consume_is_single_use(tmp_path):
    db = Database(tmp_path / "p.db", PAYWALL_SCHEMA)
    db.insert("paywall_orders", {"id": "pw_1", "merchant": "m", "resource": "/r", "amount": "1.00",
                                 "cart_mandate_id": "C1", "status": "paid"})
    db.insert("paywall_orders", {"id": "pw_2", "merchant": "m", "resource": "/r", "amount": "1.00",
                                 "cart_mandate_id": "C2", "status": "paid"})

    class _M:  # minimal stand-in; consume() only touches the db
        cfg = type("c", (), {"merchant_name": "m"})()

    from hspkit.x402 import Paywall
    pw = Paywall.__new__(Paywall)
    pw.db = db
    assert pw.consume("pw_1") is True
    assert pw.consume("pw_1") is False
