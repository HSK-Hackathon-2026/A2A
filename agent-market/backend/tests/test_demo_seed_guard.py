"""The demo sellers are seeded only onto accounts and agents the seeding itself made. Anyone may sign up, and may
pick a demo seller's name or a demo agent's id first: the labelled review history (reviews nobody paid for) must
never land on such an account."""
from agent_market.auth import Auth
from agent_market.demo_sellers import SELLERS, _seed_account, seed_history
from agent_market.reputation_service import REVIEWS_TABLE
from agent_market.store import SCHEMA
from hspkit.db import Database, dumps

SAFESIGN = next(s for s in SELLERS if s["username"] == "safesign")  # the seller with a labelled history
FIXTURE = next(s for s in SELLERS if s["username"] == "quickanswers")  # one without


def fresh(tmp_path):
    db = Database(tmp_path / "market.db", SCHEMA)
    db.execute(REVIEWS_TABLE)
    return db, Auth(db)


def publish(db, agent_id: str, user_id: str, provider_id: str) -> None:
    db.insert("agents", {"id": agent_id, "name": agent_id, "provider_id": provider_id, "owner_user_id": user_id,
                         "kind": "python", "pricing": dumps({"model": "per_call", "price": "0.01"})})


def seed_reviews(db, provider_id: str) -> int:
    return db.scalar("SELECT COUNT(*) FROM reviews WHERE provider_id = ? AND source = 'seed'", (provider_id,))


def test_a_fresh_market_gets_the_demo_seller_and_its_history(tmp_path):
    db, auth = fresh(tmp_path)
    u = _seed_account(auth, db, SAFESIGN, "pw-nobody-knows")
    assert u and u["username"] == "safesign" and u["role"] == "provider"
    assert _seed_account(auth, db, SAFESIGN, "another-pw-456")["id"] == u["id"]  # the next start finds its own account
    for a in SAFESIGN["agents"]:
        publish(db, a["id"], u["id"], "p-safesign")
    assert seed_history(db, SAFESIGN["history"], u["id"]) > 0 and seed_reviews(db, "p-safesign") > 0
    assert seed_history(db, SAFESIGN["history"], u["id"]) == 0  # once


def test_a_name_somebody_registered_first_is_left_alone(tmp_path):
    db, auth = fresh(tmp_path)
    stranger = auth.create_user("safesign", "stranger-pw", "Not SafeSign", "provider")
    assert _seed_account(auth, db, SAFESIGN, "seed-pw-123") is None
    assert db.scalar("SELECT COUNT(*) FROM demo_seed") == 0
    # even holding every agent id of the seller does not make the account the seeded one: no seed review is there
    for a in SAFESIGN["agents"]:
        publish(db, a["id"], stranger["id"], "p-stranger")
    assert _seed_account(auth, db, SAFESIGN, "seed-pw-123") is None
    assert seed_reviews(db, "p-stranger") == 0


def test_an_agent_id_somebody_took_first_gets_no_history(tmp_path):
    db, auth = fresh(tmp_path)
    stranger = auth.create_user("someone", "stranger-pw", "Someone", "provider")
    publish(db, SAFESIGN["history"]["agent"], stranger["id"], "p-stranger")
    u = _seed_account(auth, db, SAFESIGN, "seed-pw-123")
    assert u is not None
    assert seed_history(db, SAFESIGN["history"], u["id"]) == 0 and seed_reviews(db, "p-stranger") == 0


def test_an_account_seeded_before_the_mark_existed_is_recognised(tmp_path):
    db, auth = fresh(tmp_path)
    old = auth.create_user("safesign", "seed-pw-123", "SafeSign Labs", "provider")  # made by the seeding of an earlier version
    for a in SAFESIGN["agents"]:
        publish(db, a["id"], old["id"], "p-safesign")
    db.insert("reviews", {"id": "rev_seed_0", "invocation_id": "inv_seed_x_0", "agent_id": SAFESIGN["history"]["agent"],
                          "provider_id": "p-safesign", "user_id": "seed", "payer": "0x5eed", "amount": "3.00", "score": 5,
                          "reason": "seed", "status": "recorded", "source": "seed", "flags": "[]"})
    assert _seed_account(auth, db, SAFESIGN, "seed-pw-123")["id"] == old["id"]
    assert db.one("SELECT user_id FROM demo_seed WHERE username = 'safesign'")["user_id"] == old["id"]
    # a seller without a history: owning all of its agents is what the earlier seeding left
    fx = auth.create_user(FIXTURE["username"], "seed-pw-123", FIXTURE["name"], "provider")
    assert _seed_account(auth, db, FIXTURE, "seed-pw-123") is None  # no agent yet: not recognisably seeded
    for a in FIXTURE["agents"]:
        publish(db, a["id"], fx["id"], "p-fixture")
    assert _seed_account(auth, db, FIXTURE, "seed-pw-123")["id"] == fx["id"]
