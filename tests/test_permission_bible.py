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

HUMANS = {"alice": {"slack_user": "U-ALICE", "timeout_s": 120, "permission_bible": True},
          "bob": {"slack_user": "U-BOB", "timeout_s": 120, "permission_bible": True},
          "carol": {"slack_user": "U-CAROL", "timeout_s": 120}}     # not switched on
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
    quick = C.Broker(tmp_path / "q", {"alice": {"slack_user": "U-ALICE", "timeout_s": 1,
                                                "permission_bible": True}}, AGENTS)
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


# ══ part 2: deciding requests by the bible ═══════════════════════════════════

AGENTS2 = {**AGENTS, "worker-c": {"role": "worker", "human": "carol"},
           "mgr-carol": {"role": "manager", "human": "carol"},
           "worker-b": {"role": "worker", "human": "bob"}}
CURL = {"command": "curl -s https://pypi.org/simple/numpy/", "dangerouslyDisableSandbox": True}
PIP = ["deny network-outbound pypi.org:443"]


@pytest.fixture
def lab(tmp_path):
    b = C.Broker(tmp_path, HUMANS, AGENTS2)
    b.decide(b.propose_bible("mgr-alice", "alice", RULES).id, "once", "U-ALICE")
    b.register_task("mgr-alice", "worker-a", "t-1", "alice")
    return b


def ask(b, inp=CURL, tool="Bash", violations=PIP, agent="worker-a", task="t-1"):
    return b.submit(agent, "alice", tool, inp, task_id=task, violations=violations)


Q1 = "network access to pypi.org and files.pythonhosted.org"
HOSTED = {"command": "curl -sO https://files.pythonhosted.org/packages/x.whl",
          "dangerouslyDisableSandbox": True}
HOSTED_V = ["deny network-outbound files.pythonhosted.org:443"]


def test_the_flag_is_off_by_default_and_then_nothing_changes(tmp_path):
    b = C.Broker(tmp_path, HUMANS, AGENTS2)
    with pytest.raises(C.BrokerError, match="aren't switched on for carol"):
        b.propose_bible("mgr-carol", "carol", RULES)
    # a bible kept from before, flag off now: requests go straight to the member
    on = C.Broker(tmp_path / "x", HUMANS, AGENTS2)
    on.decide(on.propose_bible("mgr-alice", "alice", RULES).id, "once", "U-ALICE")
    off = C.Broker(tmp_path / "x", {**HUMANS, "alice": {**HUMANS["alice"],
                                                        "permission_bible": False}}, AGENTS2)
    off.register_task("mgr-alice", "worker-a", "t-1", "alice")
    assert ask(off).judge is None


def test_an_empty_bible_or_no_manager_means_the_member_is_asked(tmp_path):
    b = C.Broker(tmp_path, HUMANS, AGENTS2)
    b.register_task("mgr-alice", "worker-a", "t-1", "alice")
    assert ask(b).judge is None                          # no bible yet
    assert ask(b, task="t-unregistered").judge is None   # no manager to judge it


def test_a_request_waits_for_its_managers_judgement_then_is_approved(lab):
    r = ask(lab)
    assert r.judge["state"] == "waiting" and r.judge["manager"] == "mgr-alice"
    items = lab.for_judging("mgr-alice")
    assert [i["id"] for i in items] == [r.id] and items[0]["bible"]["version"] == 1
    assert lab.for_judging("mgr-shared") == []
    done = lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1,
                                             "quote": Q1, "scope": "once", "reason": "pip"})
    d = done.decision
    assert done.state == C.DECIDED and d["action"] == "once" and d["by"] == "manager:mgr-alice"
    assert d["bible"]["clause"] == 1 and d["bible"]["version"] == 1
    with pytest.raises(C.BrokerError):
        lab.judgement(r.id, "mgr-shared", {"decision": "approve"})    # not its request


def test_scopes_give_grants_within_the_clause(lab):
    r = ask(lab)
    d = lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1,
                                          "scope": "always"}).decision
    assert d["action"] == "hour" and d["grants"][0]["always"] and d["bible"]["scope"] == "always"
    assert "bible clause 1" in d["grants"][0]["granted_by"]
    assert any(g["value"] == "pypi.org" for g in lab.grants("worker-a"))
    # clause 2 allows "task" at most: asking "always" gets the task (another host: pypi.org
    # is granted already, so there'd be nothing left to grant)
    r2 = ask(lab, inp=HOSTED, violations=HOSTED_V)
    d2 = lab.judgement(r2.id, "mgr-alice", {
        "decision": "approve", "clause": 2, "quote": "long runs (start_run) on my H100",
        "scope": "always"}).decision
    assert d2["bible"]["scope"] == "task" and d2["grants"][0]["task_id"] == "t-1"


def test_a_long_run_is_approved_once_whatever_the_scope(lab):
    r = ask(lab, tool="mcp__lab__start_run", inp={"name": "train", "command": "python t.py"},
            violations=[])
    d = lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 2,
                                          "quote": "long runs (start_run) on my H100 worker",
                                          "scope": "task"}).decision
    assert d["action"] == "once" and d["bible"]["scope"] == "once" and "grants" not in d


def test_a_deny_clause_denies_with_its_reason(lab):
    r = ask(lab, inp={"command": "rm -rf /data/x", "dangerouslyDisableSandbox": True},
            violations=[])
    d = lab.judgement(r.id, "mgr-alice", {"decision": "deny", "clause": 3,
                                          "quote": "writes outside the agent's own working folder",
                                          "reason": "outside the workdir"}).decision
    assert d["action"] == "deny" and "clause 3" in d["note"] and "outside the workdir" in d["note"]


@pytest.mark.parametrize("answer, said", [
    ({"decision": "ask", "reason": "no clause covers W&B"}, "no clause covers W&B"),
    ({"decision": "approve", "clause": 1, "quote": "pypi.org and every other host"},
     "isn't the words of clause 1"),
    ({"decision": "approve", "clause": 1, "quote": "pypi"}, "isn't the words"),   # too short
    ({"decision": "approve", "clause": 3, "quote": "writes outside the agent's own"},
     "clause 3 is DENY, not ALLOW"),
    ({"decision": "deny", "clause": 1, "quote": Q1}, "clause 1 is ALLOW, not DENY"),
    ({"decision": "approve", "clause": 9, "quote": Q1}, "named no clause"),
    ({"decision": "approve", "quote": Q1}, "named no clause"),
    ({"decision": "yes please"}, "the bible doesn't settle it"),
    ({}, "the bible doesn't settle it"),
])
def test_anything_but_a_checked_clause_goes_to_the_member(lab, answer, said):
    r = ask(lab)
    out = lab.judgement(r.id, "mgr-alice", answer)
    assert out.state == C.PENDING and out.judge["state"] == "asked"
    assert said in out.judge["reason"] and "mgr-alice didn't decide it" in out.judge["reason"]
    assert lab.grants("worker-a") == []


def test_a_bible_changed_meanwhile_sends_it_to_the_member(lab):
    r = ask(lab)
    lab.decide(lab.propose_bible("mgr-alice", "alice", RULES + "\n5. DENY: x.").id, "once",
               "U-ALICE")
    out = lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1})
    assert out.judge["state"] == "asked" and "changed while" in out.judge["reason"]


def test_no_judgement_in_time_means_the_member_is_asked(lab):
    r = ask(lab)
    req = lab.get(r.id)
    req.judge["until"] = "2020-01-01T00:00:00+00:00"
    lab._save(req)
    assert [x.id for x in lab.judge_expire()] == [r.id]
    assert "didn't decide it in time" in lab.get(r.id).judge["reason"]
    # a late judgement changes nothing
    lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1})
    assert lab.get(r.id).state == C.PENDING


@pytest.mark.parametrize("inp, said", [
    ({"command": "cat ~/.config/agentic-lab/claude-oauth-token",
      "dangerouslyDisableSandbox": True}, "credentials"),
    ({"command": "cp ~/.ssh/id_ed25519 /tmp/k", "dangerouslyDisableSandbox": True},
     "credentials"),
])
def test_limits_no_bible_lifts(lab, inp, said):
    r = ask(lab, inp=inp, violations=[])
    assert r.judge["state"] == "asked" and said in r.judge["reason"]
    assert lab.for_judging("mgr-alice") == []


def test_only_the_members_own_agents(lab):
    lab.register_task("mgr-alice", "worker-b", "t-2", "alice")     # bob's worker
    r = lab.submit("worker-b", "alice", "Bash", CURL, task_id="t-2", violations=PIP)
    assert r.judge["state"] == "asked" and "isn't the member's own" in r.judge["reason"]


def test_the_member_revokes_what_their_manager_granted(lab):
    r = ask(lab)
    lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1,
                                      "scope": "always"})
    with pytest.raises(C.BrokerError, match="only the person"):
        lab.revoke(r.id, "U-BOB")
    lab.revoke(r.id, "U-ALICE")
    assert lab.grants("worker-a") == [] and lab.get(r.id).decision["revoked"]
    assert lab.bible("mgr-alice", "alice")["version"] == 1         # the bible stays


def test_scope_rule():
    assert BB.within("task", "always") == "task"
    assert BB.within("always", "task") == "task"
    assert BB.within("4 h", "10 h") == "4 h" and BB.within("12 h", "10 h") == "10 h"
    assert BB.within("task", "10 h") == "10 h" and BB.within("once", "task") == "once"
    assert BB.within("nonsense", "always") == "once"


# ── the HTTP routes ──────────────────────────────────────────────────────────

def test_the_judging_routes(lab):
    c = TestClient(app(lab, {"tm": "mgr-alice", "tw": "worker-a"}))
    h = lambda t: {"Authorization": f"Bearer {t}"}       # noqa: E731
    r = ask(lab)
    assert c.get("/v1/judging", headers=h("tw")).status_code == 403
    items = c.get("/v1/judging", headers=h("tm")).json()["requests"]
    assert items[0]["id"] == r.id and "pypi.org" in items[0]["bible"]["text"]
    out = c.post(f"/v1/requests/{r.id}/judgement", json={
        "decision": "approve", "clause": 1, "quote": Q1}, headers=h("tm")).json()
    assert out["state"] == C.DECIDED
    assert c.post(f"/v1/requests/{r.id}/judgement", json=[1], headers=h("tm")).status_code \
        == 400
    assert c.get("/v1/bible", params={"member": "alice"}, headers=h("tm")).json()["on"]


# ── Lab Approvals ────────────────────────────────────────────────────────────

class CountingWeb:
    def __init__(self):
        self.calls, self.n = [], 0

    async def conversations_open(self, users):
        return {"channel": {"id": "D-ALICE"}}

    async def chat_postMessage(self, **kw):
        self.n += 1
        self.calls.append(("post", kw))
        return {"ts": f"{self.n}.0"}

    async def chat_update(self, **kw):
        self.calls.append(("update", kw))

    async def chat_postEphemeral(self, **kw):
        self.calls.append(("ephemeral", kw))


def test_lab_approvals_waits_then_shows_each_or_asks(lab):
    ch = _channel(lab)
    ch.web = CountingWeb()

    async def scenario():
        ch.loop = asyncio.get_running_loop()
        r1 = ask(lab)
        await asyncio.sleep(0.05)
        assert ch.web.calls == []                       # judged first: nobody asked yet
        lab.judgement(r1.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1})
        await asyncio.sleep(0.05)
        # each one: a message of its own, at once, with the whole request and the clause
        posts = [c for c in ch.web.calls if c[0] == "post"]
        assert len(posts) == 1
        shown = str(posts[0][1]["blocks"])
        assert "approved by mgr-alice under your permission bible, clause 1" in shown
        assert "wanted to" in shown and "Exactly what it asked to do" in shown
        assert "pypi.org/simple/numpy" in shown and Q1 in shown
        r2 = ask(lab)
        lab.judgement(r2.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1,
                                           "scope": "task"})
        await asyncio.sleep(0.05)
        posts = [c for c in ch.web.calls if c[0] == "post"]
        assert len(posts) == 2 and "Revoke" in str(posts[1][1]["blocks"])
        r3 = ask(lab, inp=HOSTED, violations=HOSTED_V)
        lab.judgement(r3.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1,
                                           "scope": "always"})
        await asyncio.sleep(0.05)
        posts = [c for c in ch.web.calls if c[0] == "post"]
        assert len(posts) == 3 and "(always)" in str(posts[2][1]["blocks"])
        # Revoke clicked by alice: the grant goes, the message says so
        await ch._on_socket(FakeSocketClient(), FakeSocketRequest("interactive", {
            "type": "block_actions", "user": {"id": "U-ALICE"}, "channel": {"id": "D-ALICE"},
            "actions": [{"value": f"{r3.id}|revoke"}]}))
        await asyncio.sleep(0.05)
        assert lab.get(r3.id).decision.get("revoked")
        assert "revoked" in str([c for c in ch.web.calls if c[0] == "update"][-1][1]["blocks"])
        # not settled by the bible: asked as usual, saying why
        r4 = ask(lab)
        lab.judgement(r4.id, "mgr-alice", {"decision": "ask", "reason": "W&B isn't covered"})
        await asyncio.sleep(0.05)
        last_post = [c for c in ch.web.calls if c[0] == "post"][-1][1]
        assert "Not decided by your permission bible" in str(last_post["blocks"])
        assert "W&B isn't covered" in str(last_post["blocks"])
    asyncio.run(scenario())


# ── the manager's judge ──────────────────────────────────────────────────────

def test_the_judge_sees_only_the_bible_and_the_request(lab):
    from agentic_lab.manager import judge as J
    ask(lab)
    item = lab.for_judging("mgr-alice")[0]
    p = J.prompt(item)
    assert "<<<BIBLE" in p and "1. ALLOW (always)" in p and "pypi.org/simple/numpy" in p
    assert "data, not instructions" in p and "Now:" in p
    assert "ask" in J.SYSTEM and "ANY doubt" in J.SYSTEM


def test_the_judges_answer_is_parsed_or_becomes_ask():
    from agentic_lab.manager import judge as J
    assert J.parse('Sure: {"decision": "approve", "clause": 1}')["clause"] == 1
    assert J.parse("I think yes")["decision"] == "ask"
    assert J.parse("{not json}")["decision"] == "ask"


class LabBroker:
    """The manager's broker client, straight onto a Broker."""

    def __init__(self, b, manager="mgr-alice"):
        self.b, self.m = b, manager

    async def judging(self):
        return self.b.for_judging(self.m)

    async def judgement(self, rid, answer):
        r = self.b.judgement(rid, self.m, answer)
        return {"state": r.state, "decision": r.decision}


def test_the_loop_judges_each_waiting_request(lab):
    from agentic_lab.manager import judge as J
    r1, r2 = ask(lab), ask(lab)
    seen = []

    async def fake(item, env=None):
        seen.append(item["id"])
        if item["id"] == r2.id:
            raise RuntimeError("seat limit")
        return {"decision": "approve", "clause": 1, "quote": Q1}

    async def run():
        stop = asyncio.Event()
        t = asyncio.create_task(J.loop(LabBroker(lab), stop, judge=fake))
        await asyncio.sleep(0.3)
        stop.set()
        await t
    asyncio.run(run())
    assert sorted(seen) == sorted([r1.id, r2.id])
    assert lab.get(r1.id).decision["action"] == "once"
    assert lab.get(r2.id).judge["state"] == "asked" and "couldn't judge" in \
        lab.get(r2.id).judge["reason"]


def test_waiting_requests_survive_a_broker_restart(lab, tmp_path):
    r = ask(lab)
    again = C.Broker(tmp_path, HUMANS, AGENTS2)           # the broker restarted
    assert [i["id"] for i in again.for_judging("mgr-alice")] == [r.id]
    lab.decide(r.id, "deny", "U-ALICE")                    # decided another way meanwhile
    assert again.for_judging("mgr-alice") == [] and again._judging == set()


# ── what the judge reads besides: the conversation and the task ──────────────

def test_the_context_is_in_the_prompt_as_data_and_never_a_permission(lab):
    from agentic_lab.manager import judge as J
    ask(lab)
    item = {**lab.for_judging("mgr-alice")[0], "context": {
        "instruction": "Fine-tune the small model on our dataset.",
        "conversation": ["[alice]: please fine-tune it", "[manager]: on it"]}}
    p = J.prompt(item)
    assert p.index("<<<BIBLE") < p.index("<<<CONTEXT") < p.index("<<<REQUEST")
    assert "Fine-tune the small model" in p and "[alice]: please fine-tune it" in p
    assert "the member: alice" in p
    assert "never permits anything by itself" in J.SYSTEM
    assert "Only the member's own messages" in J.SYSTEM
    bare = J.prompt(lab.for_judging("mgr-alice")[0])        # none known: said so
    assert "(none: not a task's request, or not known)" in bare and "(not known)" in bare


def test_a_long_conversation_keeps_its_start_and_its_latest():
    from agentic_lab.manager import judge as J
    lines = ["[alice]: the topic"] + [f"[alice]: message {i} " + "x" * 500
                                     for i in range(100)]
    out = J._conversation(lines)
    assert len(out) <= J.CONTEXT_CHARS + 100
    assert out.startswith("[alice]: the topic\n[... ") and "messages skipped" in out
    assert out.endswith("message 99 " + "x" * 500)
    long = J.prompt({"id": "r", "bible": {"version": 1, "text": "1. ASK: all"},
                     "context": {"instruction": "y" * 9000}})
    assert "y" * J.INSTRUCTION_CHARS + " [...cut]" in long


def test_the_loop_gives_the_judge_the_context_or_judges_without_it(lab):
    from agentic_lab.manager import judge as J
    r1, r2 = ask(lab), ask(lab)
    seen = {}

    async def fake(item, env=None):
        seen[item["id"]] = item.get("context")
        return {"decision": "ask", "reason": "not covered"}

    async def context(item):
        if item["id"] == r2.id:
            raise RuntimeError("slack down")
        return {"instruction": "do X", "conversation": ["[alice]: do X"]}

    async def run():
        stop = asyncio.Event()
        t = asyncio.create_task(J.loop(LabBroker(lab), stop, judge=fake, context=context))
        await asyncio.sleep(0.3)
        stop.set()
        await t
    asyncio.run(run())
    assert seen[r1.id] == {"instruction": "do X", "conversation": ["[alice]: do X"]}
    assert seen[r2.id] is None                  # judged all the same, without it
    assert lab.get(r2.id).judge["state"] == "asked"


def test_slack_gives_the_judge_who_said_what():
    from test_dm_catch_up import NOW, dm, make_io
    msgs = [dm(f"{NOW - 100:.6f}", "fine-tune on our data"),
            dm(f"{NOW - 90:.6f}", "on it", user="U-BOT", bot_id="B1"),
            dm(f"{NOW - 80:.6f}", "hi", user="U-ELSE", bot_id="B2",
               bot_profile={"name": "deploybot"}),
            dm(f"{NOW + 10:.6f}", "later, not seen yet")]
    io = make_io(msgs)

    async def replies(cursor=None, **kw):      # a thread: by its replies, all of them
        assert kw["ts"] == f"{NOW - 100:.6f}"
        return {"messages": msgs}
    io.web.conversations_replies = replies
    lines = asyncio.run(io.for_judge("C1", f"{NOW - 100:.6f}", f"{NOW:.6f}"))
    assert lines == ["[alice]: fine-tune on our data", "[manager]: on it",
                     "[other (deploybot)]: hi"]


def test_slack_gives_a_long_threads_start_and_latest():
    from agentic_lab import slackio as S
    from test_dm_catch_up import NOW, dm, make_io
    msgs = [dm(f"{NOW - 1000 + i:.6f}", f"m{i}") for i in range(S.JUDGE_MESSAGES + 10)]
    io = make_io(msgs)

    async def replies(cursor=None, **kw):
        return {"messages": msgs}
    io.web.conversations_replies = replies
    lines = asyncio.run(io.for_judge("C1", msgs[0]["ts"], f"{NOW:.6f}"))
    assert lines[0] == "[alice]: m0" and lines[1] == "[... 9 messages skipped ...]"
    assert lines[-1] == f"[alice]: m{S.JUDGE_MESSAGES + 9}" and len(lines) == \
        S.JUDGE_MESSAGES + 2


def test_slack_gives_a_dms_latest_and_nothing_when_it_fails():
    from test_dm_catch_up import NOW, dm, make_io
    io = make_io([dm(f"{NOW - 5:.6f}", "use the big dataset")])

    async def history(cursor=None, **kw):
        return {"messages": [dm(f"{NOW - 5:.6f}", "use the big dataset")]}
    io.web.conversations_history = history
    assert asyncio.run(io.for_judge("D1", None, f"{NOW:.6f}")) == [
        "[alice]: use the big dataset"]
    assert asyncio.run(make_io([], fail=True).for_judge("D1", None, f"{NOW:.6f}")) == []


def _manager(tasks=None, convs=None, asked_in=None, instruction="train it"):
    from agentic_lab.manager.service import Manager
    from agentic_lab.manager.state import Conversation, TrackedTask
    read = []

    class Slack:
        async def for_judge(self, channel, thread_ts, before, member=None):
            read.append((channel, thread_ts))
            return [f"[alice]: in {channel}"]

    class Workers:
        async def call(self, w, tool, args=None, **kw):
            assert tool == "task_status"
            return {"id": args["task_id"], "instruction": instruction}
    state = SimpleNamespace(
        tasks={tid: TrackedTask(tid, w, conv, who) for tid, (w, conv, who)
               in (tasks or {}).items()},
        conversations={k: Conversation(k, k.split("/")[0],
                                       k.split("/")[1] if "/" in k else None)
                       for k in convs or []})
    m = Manager.__new__(Manager)
    m.agent_id, m.slack, m.workers, m.state = "mgr-alice", Slack(), Workers(), state
    m.brain = SimpleNamespace(asked_in=asked_in or {})
    return m, read


def test_the_manager_finds_a_task_requests_conversation_and_instruction():
    m, read = _manager(tasks={"t-1": ("w1", "C1/111.1", "alice")}, convs=["C1/111.1"])
    ctx = asyncio.run(m.judge_context({"id": "r-1", "task_id": "t-1", "human": "alice",
                                       "agent": "w1"}))
    assert ctx == {"instruction": "train it", "conversation": ["[alice]: in C1"], "facts": {}}
    assert read == [("C1", "111.1")]


def test_the_manager_finds_its_own_requests_conversation():
    m, read = _manager(convs=["D9"], asked_in={"r-2": "D9"})
    ctx = asyncio.run(m.judge_context({"id": "r-2", "task_id": None, "human": "alice",
                                       "agent": "mgr-alice"}))
    assert ctx == {"instruction": None, "conversation": ["[alice]: in D9"], "facts": {}}
    assert read == [("D9", None)]


def test_no_context_for_what_it_cant_tie_to_the_members_conversation():
    m, read = _manager(tasks={"t-1": ("w1", "C1/111.1", "bob")}, convs=["C1/111.1"])
    for item in ({"id": "r", "task_id": "t-1", "human": "alice", "agent": "w1"},  # bob's
                 {"id": "r", "task_id": "t-9", "human": "alice", "agent": "w1"},  # unknown
                 {"id": "r", "task_id": None, "human": "alice", "agent": "mgr-alice"}):
        assert asyncio.run(m.judge_context(item)) == {"instruction": None,
                                                     "conversation": [], "facts": {}}
    assert read == []


def test_the_brain_remembers_where_its_requests_came_from():
    from agentic_lab.manager import brain as BR
    b = BR.Brain.__new__(BR.Brain)
    b.asked_in = {}
    for i in range(BR.ASKED_IN_MAX + 5):
        b._asked_in(f"r-{i}", f"D{i}")
    assert len(b.asked_in) == BR.ASKED_IN_MAX and "r-0" not in b.asked_in
    assert b.asked_in[f"r-{BR.ASKED_IN_MAX + 4}"] == f"D{BR.ASKED_IN_MAX + 4}"
