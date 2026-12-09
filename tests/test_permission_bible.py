"""A manager's permission bible (#133, first part): its strict format, kept by the broker and
versioned, changed only by its member approving a proposal of their manager's in Lab
Approvals; recited word for word; admins see every one, members their own."""
import asyncio
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from agentic_lab.broker import core as C
from agentic_lab.broker.http import app
from agentic_lab.broker.slack import decided_blocks, request_blocks
from agentic_lab.policy import bible as BB

from test_broker import FakeSocketClient, FakeSocketRequest, _channel

HUMANS = {"alice": {"slack_user": "U-ALICE", "timeout_s": 120},
          "bob": {"slack_user": "U-BOB", "timeout_s": 120}}
AGENTS = {"mgr-alice": {"role": "manager", "human": "alice"},
          "mgr-shared": {"role": "manager", "human": "alice", "access": "shared"},
          "worker-a": {"role": "worker", "human": "alice"},
          "secretary": {"role": "secretary", "human": "alice"}}
RULES = BB.EXAMPLE


@pytest.fixture
def broker(tmp_path):
    return C.Broker(tmp_path, HUMANS, AGENTS)


# ── the format ───────────────────────────────────────────────────────────────

def test_the_example_parses_into_clauses():
    cs = BB.parse(RULES)
    assert [(c["n"], c["effect"], c["scope"]) for c in cs] == [
        (1, "ALLOW", "always"), (2, "ALLOW", "task"), (3, "DENY", None), (4, "ASK", None)]
    assert cs[0]["text"].endswith("(installing Python packages).")     # continued line


def test_scopes_and_tell_me():
    cs = BB.parse("# my rules\n1. ALLOW (10 h, tell me): long runs on my H100.\n"
                  "2. ALLOW (once): reading arxiv.org.")
    assert (cs[0]["scope"], cs[0]["tell"]) == ("10 h", True)
    assert (cs[1]["scope"], cs[1]["tell"]) == ("once", False)
    assert BB.parse("") == [] and BB.parse("# only notes") == []


@pytest.mark.parametrize("text, said", [
    ("1. ALLOW: x", "needs a scope"),
    ("1. ALLOW (forever): x", "scope must be"),
    ("1. ALLOW (800 h): x", "scope must be"),
    ("1. DENY (task): x", "only ALLOW takes a scope"),
    ("1. ALLOW (once):", "say what it covers"),
    ("1. ALLOW (once): a\n3. DENY: b", "out of order"),
    ("2. DENY: b", "out of order"),
    ("Allow anything reasonable.", "isn't a clause"),
    ("1. MAYBE: x", "isn't a clause"),
    ("1. ALLOW (once): " + "x" * BB.MAX_CHARS, "too long"),
])
def test_anything_else_is_refused(text, said):
    with pytest.raises(BB.BibleError, match=said):
        BB.parse(text)


# ── the broker keeps it, the member approves changes ─────────────────────────

def test_no_bible_at_first(broker):
    b = broker.bible("mgr-alice", "alice")
    assert b["version"] == 0 and b["text"] == "" and broker.bibles() == {}


def test_a_proposal_takes_effect_only_when_its_member_approves(broker):
    r = broker.propose_bible("mgr-alice", "alice", RULES, why="alice asked for pip installs")
    assert r.tool == C.BIBLE_TOOL and r.human == "alice" and r.state == C.PENDING
    assert "+1. ALLOW (always)" in r.detail
    assert broker.bible("mgr-alice", "alice")["version"] == 0      # not yet
    with pytest.raises(C.BrokerError, match="only the person asked"):
        broker.decide(r.id, "once", "U-BOB")                        # not someone else
    with pytest.raises(C.BrokerError, match="approved or denied"):
        broker.decide(r.id, "hour", "U-ALICE")
    broker.decide(r.id, "once", "U-ALICE")
    b = broker.bible("mgr-alice", "alice")
    assert (b["version"], b["approved_by"], b["proposed_by"]) == (1, "alice", "mgr-alice")
    assert b["text"] == BB.normalize(RULES) and b["why"] == "alice asked for pip installs"
    assert broker.get(r.id).decision["bible_version"] == 1
    assert broker.bibles() == {"mgr-alice": {"alice": b}}


def test_a_denial_or_a_timeout_changes_nothing(broker, tmp_path):
    r = broker.propose_bible("mgr-alice", "alice", RULES)
    broker.decide(r.id, "deny", "U-ALICE", note="too wide")
    assert broker.bible("mgr-alice", "alice")["version"] == 0
    quick = C.Broker(tmp_path / "q", {"alice": {"slack_user": "U-ALICE", "timeout_s": 1}},
                     AGENTS)
    r = quick.propose_bible("mgr-alice", "alice", RULES)
    import datetime as dt
    req = quick.get(r.id)
    req.expires = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat()
    quick._save(req)
    assert quick.expire() and quick.bible("mgr-alice", "alice")["version"] == 0


def test_versions_follow_one_another_and_a_stale_proposal_cant_apply(broker):
    r1 = broker.propose_bible("mgr-alice", "alice", RULES)
    broker.decide(r1.id, "once", "U-ALICE")
    r2 = broker.propose_bible("mgr-alice", "alice", RULES + "\n5. DENY: deleting data.")
    # a newer proposal withdraws the older pending one
    r3 = broker.propose_bible("mgr-alice", "alice", RULES + "\n5. DENY: deleting files.")
    assert broker.get(r2.id).decision["action"] == "withdrawn"
    broker.decide(r3.id, "once", "U-ALICE")
    assert broker.bible("mgr-alice", "alice")["version"] == 2
    assert len(broker._bible_versions("mgr-alice", "alice")) == 2   # history kept
    # a proposal made against v2, after which v3 came another way, can't be applied
    r4 = broker.propose_bible("mgr-alice", "alice", "1. DENY: everything.")
    req = broker.get(r4.id)
    req.about["bible"]["base"] = 1
    broker._save(req)
    with pytest.raises(C.BrokerError, match="changed since"):
        broker.decide(r4.id, "once", "U-ALICE")
    assert broker.bible("mgr-alice", "alice")["version"] == 2


def test_emptying_it_is_a_change_like_any_other(broker):
    broker.decide(broker.propose_bible("mgr-alice", "alice", RULES).id, "once", "U-ALICE")
    r = broker.propose_bible("mgr-alice", "alice", "")
    broker.decide(r.id, "once", "U-ALICE")
    b = broker.bible("mgr-alice", "alice")
    assert b["version"] == 2 and b["text"] == ""


@pytest.mark.parametrize("who, member, text, said", [
    ("worker-a", "alice", RULES, "only a manager"),
    ("mgr-alice", "bob", RULES, "dedicated to alice"),
    ("mgr-alice", "nobody", RULES, "unknown human"),
    ("mgr-alice", "alice", "allow everything", "not a valid bible"),
    ("mgr-alice", "alice", "", "no change"),
])
def test_what_a_proposal_must_be(broker, who, member, text, said):
    with pytest.raises(C.BrokerError, match=said):
        broker.propose_bible(who, member, text)


def test_a_shared_manager_keeps_one_per_member(broker):
    broker.decide(broker.propose_bible("mgr-shared", "bob", "1. DENY: x.").id, "once", "U-BOB")
    assert broker.bible("mgr-shared", "bob")["version"] == 1
    assert broker.bible("mgr-shared", "alice")["version"] == 0


# ── the HTTP API ─────────────────────────────────────────────────────────────

def test_the_managers_routes(broker):
    tokens = {"tm": "mgr-alice", "tw": "worker-a", "ts": "secretary"}
    c = TestClient(app(broker, tokens))
    h = lambda t: {"Authorization": f"Bearer {t}"}       # noqa: E731
    r = c.post("/v1/bible", json={"member": "alice", "text": RULES, "why": "asked"},
               headers=h("tm"))
    assert r.status_code == 200 and r.json()["tool"] == C.BIBLE_TOOL
    assert c.post("/v1/bible", json={"member": "alice", "text": RULES},
                  headers=h("tw")).status_code == 403
    assert c.post("/v1/bible", json={"member": "alice", "text": "x"},
                  headers=h("tm")).status_code == 400
    broker.decide(r.json()["id"], "once", "U-ALICE")
    g = c.get("/v1/bible", params={"member": "alice"}, headers=h("tm")).json()
    assert g["version"] == 1 and [x["n"] for x in g["clauses"]] == [1, 2, 3, 4]
    assert c.get("/v1/bible", params={"member": "bob"}, headers=h("tm")).status_code == 400
    ov = c.get("/v1/overview", headers=h("ts")).json()
    assert ov["bibles"]["mgr-alice"]["alice"]["version"] == 1


# ── Lab Approvals ────────────────────────────────────────────────────────────

def test_the_dm_shows_the_change_and_the_whole_text(broker):
    broker.decide(broker.propose_bible("mgr-alice", "alice", RULES).id, "once", "U-ALICE")
    r = broker.propose_bible("mgr-alice", "alice", RULES + "\n5. DENY: deleting files.",
                             why="she asked")
    t = str(request_blocks(r))
    assert "v1 → v2" in t and "Why (its words): she asked" in t
    assert "+5. DENY: deleting files." in t and "1. ALLOW (always)" in t
    labels = [e["text"]["text"] for b in request_blocks(r) if b["type"] == "actions"
              for e in b["elements"]]
    assert labels == ["Approve this bible", "Deny"]
    broker.decide(r.id, "once", "U-ALICE")
    assert "bible v2 is in force" in str(decided_blocks(broker.get(r.id)))


def test_only_the_member_approves_in_slack(broker):
    ch = _channel(broker)

    async def scenario():
        ch.loop = asyncio.get_running_loop()
        r = broker.propose_bible("mgr-alice", "alice", RULES)
        await asyncio.sleep(0.05)
        for user in ("U-BOB", "U-ALICE"):
            await ch._on_socket(FakeSocketClient(), FakeSocketRequest("interactive", {
                "type": "block_actions", "user": {"id": user}, "channel": {"id": "D-ALICE"},
                "actions": [{"value": f"{r.id}|once"}]}))
            await asyncio.sleep(0.05)
            v = broker.bible("mgr-alice", "alice")["version"]
            assert v == (0 if user == "U-BOB" else 1)
    asyncio.run(scenario())


# ── the manager's tools ──────────────────────────────────────────────────────

def manager_tools(fake_broker, guest=False):
    from agentic_lab.manager import tools as MT
    ctx = SimpleNamespace(requester="alice", guest=guest, broker=fake_broker)
    captured, real = {}, MT.create_sdk_mcp_server

    def grab(name, tools):
        captured.update({t.name: t.handler for t in tools})
        return real(name, tools=tools)
    MT.create_sdk_mcp_server = grab
    try:
        MT.build(ctx)
    finally:
        MT.create_sdk_mcp_server = real
    return captured


class FakeBroker:
    def __init__(self, b):
        self.b = b

    async def bible(self, member):
        return self.b.bible("mgr-alice", member)

    async def propose_bible(self, member, text, why=None):
        try:
            return self.b.propose_bible("mgr-alice", member, text, why).view()
        except C.BrokerError as e:
            from agentic_lab.manager.workers import WorkerError
            raise WorkerError(f"broker: {e}")


def run(handler, args):
    return asyncio.run(handler(args))


def test_the_manager_recites_and_proposes(broker):
    t = manager_tools(FakeBroker(broker))
    assert "No permission bible yet" in run(t["read_bible"], {})["content"][0]["text"]
    r = run(t["propose_bible"], {"text": RULES, "why": "asked"})
    assert "Proposed as v1" in r["content"][0]["text"] and "in Lab Approvals" in \
        r["content"][0]["text"]
    bad = run(t["propose_bible"], {"text": "allow all"})
    assert bad.get("is_error") and "not a valid bible" in bad["content"][0]["text"]
    broker.decide(broker.pending("alice")[0].id, "once", "U-ALICE")
    said = run(t["read_bible"], {})["content"][0]["text"]
    assert "v1, approved by alice" in said and BB.normalize(RULES) in said
    g = manager_tools(FakeBroker(broker), guest=True)
    assert run(g["read_bible"], {}).get("is_error")
    assert run(g["propose_bible"], {"text": RULES}).get("is_error")


# ── who sees which ───────────────────────────────────────────────────────────

def test_members_see_their_own_admins_every_one():
    from agentic_lab.secretary import visibility as V
    from agentic_lab.secretary.web import _bibles
    b = {"version": 1, "text": "1. DENY: x.", "approved_by": "alice", "at": None}
    state = {"agents": {}, "approvals": {"pending": [], "grants": {},
                                         "bibles": {"mgr-alice": {"alice": b},
                                                    "mgr-bob": {"bob": b}}}}
    mine = V._for_member(__import__("copy").deepcopy(state), "bob")
    assert mine["approvals"]["bibles"] == {"mgr-bob": {"bob": b}}
    assert "bibles" not in V._for_nobody(state)["approvals"]
    html = _bibles(state)
    assert "mgr-alice" in html and "mgr-bob" in html and "1. DENY: x." in html
    assert _bibles({"approvals": {}}) == ""
