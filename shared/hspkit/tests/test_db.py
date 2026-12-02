from hspkit.db import Database


def test_execute_returns_rowcount_for_updates(tmp_path):
    db = Database(tmp_path / "t.db", "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER);")
    rid = db.execute("INSERT INTO t (v) VALUES (?)", (1,))
    assert rid == 1
    db.execute("INSERT INTO t (v) VALUES (?)", (2,))
    assert db.execute("UPDATE t SET v = 9 WHERE id = ? AND v = 1", (1,)) == 1
    # second identical conditional update affects nothing (must NOT return the last insert rowid)
    assert db.execute("UPDATE t SET v = 9 WHERE id = ? AND v = 1", (1,)) == 0
    assert db.execute("DELETE FROM t WHERE id = 99") == 0
