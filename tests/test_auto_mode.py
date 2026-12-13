"""Auto mode (#133, after a trial): the member's manager decides their agents' requests by
their permission bible on its own, and what the bible doesn't settle isn't run (the agent is
told why) instead of waiting for an answer that can't come, e.g. while they sleep. lab.yaml
gives each member's default; they turn it on or off from Slack, for good or until a time.
A clause marked `auto` applies only then: the broker checks it, not the judge."""
import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from agentic_lab.broker import core as C
from agentic_lab.broker.slack import _by_bible, decided_blocks
from agentic_lab.manager import judge as J
from agentic_lab.policy import bible as BB
from agentic_lab.worker.approver import _explain

from test_permission_bible import AGENTS2, HUMANS, Q1, LabBroker, ask

AUTO_RULES = BB.EXAMPLE.rstrip("\n") + (
    "\n5. ALLOW (task, auto): network access to example.org while nobody waits for me.\n")
QA = "network access to example.org"


@pytest.fixture
def lab(tmp_path):
    b = C.Broker(tmp_path, HUMANS, AGENTS2)
    b.decide(b.propose_bible("mgr-alice", "alice", AUTO_RULES).id, "once", "U-ALICE")
    b.register_task("mgr-alice", "worker-a", "t-1", "alice")
    return b


def test_the_auto_modifier():
    c1, c2, c3 = BB.parse("1. ALLOW (task, auto, tell me): runs.\n2. DENY (auto): pushes.\n"
                          "3. ALLOW (once): pip.")
    assert (c1["scope"], c1["auto"], c1["tell"]) == ("task", True, True)
    assert (c2["effect"], c2["scope"], c2["auto"]) == ("DENY", None, True)
    assert c3["auto"] is False
    with pytest.raises(BB.BibleError, match="needs one scope"):
        BB.parse("1. ALLOW (auto): runs.")


def test_lab_yaml_gives_the_default_and_the_member_changes_it(tmp_path, monkeypatch):
    b = C.Broker(tmp_path, {**HUMANS, "bob": {**HUMANS["bob"], "auto_mode": True}}, AGENTS2)
    assert b.auto_of("alice") is None and b.auto_of("bob") == {"until": None, "note": None}
    assert b.auto_detail("bob")["source"] == "lab.yaml"
    t0 = dt.datetime(2026, 12, 13, 23, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(C, "now", lambda: t0)
    d = b.set_auto("alice", True, "alice", until="2026-12-14T07:00:00+00:00", note="sleeping")
    assert d == {"on": True, "until": "2026-12-14T07:00:00+00:00", "note": "sleeping",
                 "by": "alice", "source": "set by alice"}
    b.set_auto("bob", False, "bob")                                  # off, for good
    assert b.auto_of("bob") is None
    monkeypatch.setattr(C, "now", lambda: t0 + dt.timedelta(hours=9))
    assert b.auto_of("alice") is None                                # its time is up
    b.set_auto("bob", "default", "bob")
    assert b.auto_of("bob") is not None                              # lab.yaml's again
    with pytest.raises(C.BrokerError, match="already past"):
        b.set_auto("alice", True, "alice", until="2026-12-01T00:00:00+00:00")
    with pytest.raises(C.BrokerError, match="unknown human"):
        b.set_auto("zed", True, "zed")
    with pytest.raises(C.BrokerError, match="on, off or default"):
        b.set_auto("alice", "maybe", "alice")


def test_the_judge_is_told_and_an_auto_clause_holds_only_in_auto_mode(lab):
    r = ask(lab)
    assert lab.for_judging("mgr-alice")[0]["facts"] == {"auto": None}
    lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 5, "quote": QA})
    req = lab.get(r.id)
    assert req.state == C.PENDING and req.judge["problem"] == \
        "clause 5 applies only in auto mode, and it's off"
    lab.set_auto("alice", True, "alice")
    r = ask(lab)
    assert lab.for_judging("mgr-alice")[0]["facts"]["auto"] == {"until": None, "note": None}
    lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 5, "quote": QA,
                                      "scope": "task"})
    assert lab.get(r.id).decision["bible"]["clause"] == 5           # approved under it


def test_in_auto_mode_what_the_bible_doesnt_settle_isnt_run(lab):
    lab.set_auto("alice", True, "alice", note="sleeping")
    r = ask(lab)
    lab.judgement(r.id, "mgr-alice", {"decision": "ask", "reason": "no clause for this host"})
    req = lab.get(r.id)
    assert req.state == C.DECIDED and req.decision["action"] == "auto"
    assert req.decision["auto"] == {"until": None, "note": "sleeping"}
    assert req.judge["problem"] == "no clause for this host"
    msg = _explain(req.decision, req.judge)
    assert msg.startswith("The human's requests are in auto mode")
    assert "It was checked against their permission bible, which didn't settle it: no " \
           "clause for this host" in msg
    shown = str(decided_blocks(req))
    assert _by_bible(req) and "🤖 not run: auto mode" in shown and "no clause for this host" in shown
    # an approval under the bible is unchanged
    r2 = ask(lab)
    lab.judgement(r2.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1})
    assert lab.get(r2.id).decision["action"] == "once"
    # off again: it waits for the member, as before
    lab.set_auto("alice", False, "alice")
    r3 = ask(lab)
    lab.judgement(r3.id, "mgr-alice", {"decision": "ask", "reason": "unsure"})
    assert lab.get(r3.id).state == C.PENDING


def test_a_judge_too_slow_in_auto_mode_closes_it_too(lab, monkeypatch):
    lab.set_auto("alice", True, "alice")
    r = ask(lab)
    later = C.now() + dt.timedelta(seconds=C.JUDGE_S + 5)
    monkeypatch.setattr(C, "now", lambda: later)
    lab.judge_expire()
    assert lab.get(r.id).decision["action"] == "auto"


def test_the_managers_conversation_is_told_it_wasnt_run(lab, tmp_path):
    lab.set_auto("alice", True, "alice")
    r = ask(lab)
    told = []

    class Broker(LabBroker):
        async def judgement(self, rid, answer):
            req = self.b.judgement(rid, self.m, answer)
            return {"state": req.state, "decision": req.decision, "judge": req.judge,
                    "expires": req.expires}

    async def fake(item, env=None):
        return {"decision": "ask", "reason": "another host"}

    async def asked(item, judge):
        told.append(judge)
    asyncio.run(J.judge_one(Broker(lab), lab.for_judging("mgr-alice")[0], fake,
                            asked=asked))
    assert told and told[0]["auto"] == {"until": None, "note": None}

    from test_judge_feedback import _manager
    m, state = _manager(tmp_path)
    turns, posts = [], []

    async def turn(conv, member, private, prompt):
        turns.append((conv.key, member, prompt))
        return "Ran the 4K screen first, as you planned."

    async def post(conv, text):
        posts.append(text)
    m._turn, m.post = turn, post
    item = {"id": r.id, "agent": "worker-a", "task_id": "t-1", "human": "alice",
            "tool": "Bash", "about": {"what": "fetch a file"}}

    async def go():
        await m.judge_asked(item, {**told[0]})
        await asyncio.sleep(0.05)               # the turn runs in the background
    asyncio.run(go())
    (key, member, prompt), = turns              # a turn now, not a note for later
    assert key == "C1/1.1" and member == "alice"
    assert "alice's requests are in auto mode, so it wasn't run" in prompt
    assert "Why: another host" in prompt and "Auto mode: the member isn't waiting" in prompt
    assert posts == ["Ran the 4K screen first, as you planned."]
    assert state.conversations["C1/1.1"].lab_notes == []


def _secretary(events=None):
    from agentic_lab.secretary.service import Secretary
    s = Secretary.__new__(Secretary)
    s.lab = SimpleNamespace(humans={"alice": {"admin": True}, "bob": {}, "carol": {}})
    s.events = events
    s.told = []

    async def tell(member, text):
        s.told.append((member, text))
    s._tell_member = tell
    return s


def test_the_secretary_turns_it_on_and_off():
    from zoneinfo import ZoneInfo
    sent, logged = [], []
    s = _secretary(SimpleNamespace(add=lambda kind, text="", **m: logged.append(kind)))

    async def call(body):
        sent.append(body)
        on = bool(body and body["on"] is True)
        return {"bob": {"on": on, "until": body and body["until"], "note": None,
                        "by": "bob", "source": "set by bob"}}

    async def berlin(member):
        return ZoneInfo("Europe/Berlin")

    def go(action, asked_by="bob", **kw):
        return asyncio.run(s.auto_mode("bob", action, asked_by=asked_by, call=call,
                                       tz_of=berlin, **kw))
    assert "refused" in go("on", asked_by="carol") and sent == []
    out = go("on", until="2026-12-14T08:00", note="sleeping")
    assert sent[-1] == {"human": "bob", "by": "bob", "on": True,
                        "until": "2026-12-14T07:00:00+00:00", "note": "sleeping"}
    assert "in auto mode until Mon 08:00 their time (07:00 UTC)" in out
    go("off", asked_by="alice")                                      # an admin
    assert sent[-1]["on"] is False and sent[-1]["until"] is None
    go("default")
    assert sent[-1]["on"] == "default"
    assert "off" in go("status") and sent[-1] is None                # reading
    assert "number" in go("on", hours="soon")
    assert "action must be" in go("sometimes")
    assert logged == ["auto_mode"] * 3 and s.told == []
    asyncio.run(s.auto_mode("bob", "on", hours=8, asked_by="bob", via="DeepStar",
                            call=call, tz_of=berlin))
    assert s.told and s.told[0][1].startswith("DeepStar changed this for you:")


def test_the_broker_api_is_the_secretarys(tmp_path):
    from starlette.testclient import TestClient
    from agentic_lab.broker.http import app
    b = C.Broker(tmp_path, HUMANS, AGENTS2)
    tokens = {"t-sec-" + "x" * 30: "secretary", "t-mgr-" + "x" * 30: "mgr-alice"}
    c = TestClient(app(b, tokens))
    h = {"Authorization": "Bearer t-sec-" + "x" * 30}
    r = c.post("/v1/auto", json={"human": "alice", "on": True, "by": "alice"}, headers=h)
    assert r.status_code == 200 and r.json()["alice"]["on"] is True
    r = c.post("/v1/auto", json={"human": "alice", "on": True, "by": "x"},
               headers={"Authorization": "Bearer t-mgr-" + "x" * 30})
    assert r.status_code == 403
    assert c.post("/v1/auto", json={"human": "zed", "on": True, "by": "x"},
                  headers=h).status_code == 400
    assert json.loads(c.get("/v1/auto", headers=h).text)["bob"]["on"] is False
