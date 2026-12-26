"""A shared manager on its own seat (a human with an approver) and that seat's worker: their
approval requests are decided by the seat's own bible, whichever member the work is for (a
member's bible covers only that member's own agents)."""
import asyncio
from types import SimpleNamespace

from agentic_lab.broker import core as C
from agentic_lab.policy import bible as BB

from test_permission_bible import CURL, PIP, Q1, RULES, FakeBroker, manager_tools, run

HUMANS = {"alice": {"slack_user": "U-ALICE", "timeout_s": 120, "permission_bible": True},
          "bob": {"slack_user": "U-BOB", "timeout_s": 120, "permission_bible": True},
          # the seat: no Slack of its own, its approver (alice) decides for it
          "keep": {"slack_user": "U-ALICE", "approver": "alice", "timeout_s": 120,
                   "permission_bible": True}}
AGENTS = {"mgr-alice": {"role": "manager", "human": "alice"},
          "worker-a": {"role": "worker", "human": "alice"},
          "mgr-keep": {"role": "manager", "human": "keep", "access": "shared"},
          "keep-worker": {"role": "worker", "human": "keep"},
          "worker-b": {"role": "worker", "human": "bob"}}


def lab(tmp_path, keep_rules=RULES, humans=HUMANS):
    b = C.Broker(tmp_path, humans, AGENTS)
    b.decide(b.propose_bible("mgr-alice", "alice", RULES).id, "once", "U-ALICE")
    if keep_rules:
        b.decide(b.propose_bible("mgr-keep", "keep", keep_rules).id, "once", "U-ALICE")
    b.register_task("mgr-keep", "keep-worker", "t-1", "alice")
    return b


def ask(b, agent="keep-worker", task="t-1"):
    return b.submit(agent, "alice", "Bash", CURL, task_id=task, violations=PIP)


def test_the_seats_bible_decides_its_worker_whoever_asked(tmp_path):
    b = lab(tmp_path)
    r = ask(b)
    assert r.human == "alice"                       # alice asked: she's still the one asked
    assert r.judge["state"] == "waiting" and r.judge["manager"] == "mgr-keep"
    [item] = b.for_judging("mgr-keep")
    assert item["bible"]["version"] == 1 and item["bible"]["text"] == BB.normalize(RULES)
    done = b.judgement(r.id, "mgr-keep", {"decision": "approve", "clause": 1, "quote": Q1,
                                          "scope": "once", "reason": "pip"})
    assert done.state == C.DECIDED and done.decision["by"] == "manager:mgr-keep"


def test_the_members_own_bible_never_decides_the_seats_agents(tmp_path):
    b = lab(tmp_path, keep_rules=None)              # the seat has no bible yet
    r = ask(b)
    assert r.judge is None                          # alice is asked, as without a bible
    assert b.for_judging("mgr-alice") == [] and b.for_judging("mgr-keep") == []


def test_another_members_agent_is_still_beyond_every_bible(tmp_path):
    b = lab(tmp_path)
    b.register_task("mgr-alice", "worker-b", "t-2", "alice")         # bob's worker, alice's manager
    r = b.submit("worker-b", "alice", "Bash", CURL, task_id="t-2", violations=PIP)
    assert r.judge["state"] == "asked" and "isn't the member's own" in r.judge["reason"]


def test_what_the_bible_doesnt_settle_follows_the_seats_auto_mode(tmp_path):
    auto = {**HUMANS, "keep": {**HUMANS["keep"], "auto_mode": True}}
    b = lab(tmp_path, humans=auto)
    r = b.judgement(ask(b).id, "mgr-keep", {"decision": "ask", "reason": "not covered"})
    assert r.state == C.DECIDED and r.decision["action"] == "auto"   # nobody waits
    assert "keep's bible" in r.judge["reason"]
    b2 = lab(tmp_path / "manual")
    r2 = b2.judgement(ask(b2).id, "mgr-keep", {"decision": "ask", "reason": "not covered"})
    assert r2.state == C.PENDING and r2.judge["state"] == "asked"    # alice decides


def test_the_seats_manager_reads_and_proposes_its_own_bible(tmp_path):
    b = lab(tmp_path)

    class SeatBroker(FakeBroker):
        async def bible(self, member):
            return self.b.bible("mgr-keep", member)

        async def propose_bible(self, member, text, why=None):
            return self.b.propose_bible("mgr-keep", member, text, why).view()

    from agentic_lab.manager import tools as MT
    captured, real = {}, MT.create_sdk_mcp_server

    def grab(name, tools):
        captured.update({t.name: t.handler for t in tools})
        return real(name, tools=tools)
    MT.create_sdk_mcp_server = grab
    try:
        MT.build(SimpleNamespace(requester="bob", guest=False, broker=SeatBroker(b),
                                 bible_member="keep"))
    finally:
        MT.create_sdk_mcp_server = real
    said = run(captured["read_bible"], {})["content"][0]["text"]
    assert "v1, approved by keep" in said and "your own seat's bible, keep's" in said
    run(captured["propose_bible"], {"text": RULES + "\n# a note", "why": "asked"})
    [p] = [r for r in b.pending("keep") if r.tool == C.BIBLE_TOOL]
    assert p.agent == "mgr-keep" and b.pending("bob") == []
    # a member's own manager: unchanged
    t = manager_tools(FakeBroker(b))
    assert "own seat" not in run(t["read_bible"], {})["content"][0]["text"]
