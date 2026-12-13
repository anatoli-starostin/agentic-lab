"""Switching a permission bible off (#133, before bibles go on for everyone): lab.yaml says
who has bibles on (lab-wide, or per member); a member switches theirs off or on again from
Slack, through the secretary or their manager. Off, every request is asked of them as
before bibles, auto mode does nothing, and their bible is kept for later."""
import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from agentic_lab.broker import core as C

from test_auto_mode import _secretary
from test_permission_bible import AGENTS2, HUMANS, Q1, RULES, ask, manager_tools, run


@pytest.fixture
def lab(tmp_path):
    b = C.Broker(tmp_path, HUMANS, AGENTS2)
    b.decide(b.propose_bible("mgr-alice", "alice", RULES).id, "once", "U-ALICE")
    b.register_task("mgr-alice", "worker-a", "t-1", "alice")
    return b


def test_lab_yaml_switches_bibles_on_for_everyone():
    from agentic_lab.broker.service import humans_from_lab
    lab = SimpleNamespace(data={"permission_bible": True},
                          humans={"alice": {}, "bob": {"permission_bible": False}})
    h = humans_from_lab(lab)
    assert h["alice"]["permission_bible"] is True and h["bob"]["permission_bible"] is False
    lab.data = {}
    assert humans_from_lab(lab)["alice"]["permission_bible"] is False


def test_off_asks_the_member_everything_and_keeps_the_bible(lab):
    assert lab.bible_detail("alice") == {"on": True, "by": None, "at": None,
                                         "source": "lab.yaml"}
    being_judged = ask(lab)
    assert being_judged.judge["state"] == "waiting"
    d = lab.set_bible_on("alice", False, "alice")
    assert (d["on"], d["source"]) == (False, "set by alice")
    r = lab.get(being_judged.id)                         # the one being judged: hers now
    assert r.state == C.PENDING and r.judge["state"] == "asked"
    assert r.judge["reason"] == "you switched your permission bible off"
    assert ask(lab).judge is None                        # new ones: straight to her
    # a late answer of the judge decides nothing
    lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1})
    assert lab.get(r.id).state == C.PENDING
    with pytest.raises(C.BrokerError, match="switched off"):
        lab.propose_bible("mgr-alice", "alice", RULES + "\n")
    assert lab.bible("mgr-alice", "alice")["version"] == 1          # kept
    lab.set_bible_on("alice", True, "alice")
    assert ask(lab).judge["state"] == "waiting"
    lab.set_bible_on("alice", False, "alice")
    lab.set_bible_on("alice", "default", "alice")                   # lab.yaml's: on
    assert lab.bible_on("alice")
    with pytest.raises(C.BrokerError, match="unknown human"):
        lab.set_bible_on("zed", False, "zed")
    with pytest.raises(C.BrokerError, match="on, off or default"):
        lab.set_bible_on("alice", "maybe", "alice")


def test_off_auto_mode_does_nothing(lab, monkeypatch):
    lab.set_auto("alice", True, "alice")
    r = ask(lab)
    lab.set_bible_on("alice", False, "alice")
    req = lab.get(r.id)
    assert req.state == C.PENDING and not req.decision           # waits for her, not closed
    lab.set_bible_on("alice", True, "alice")
    r = ask(lab)
    later = C.now() + dt.timedelta(seconds=C.JUDGE_S + 5)
    monkeypatch.setattr(C, "now", lambda: later)
    lab.judge_expire()
    assert lab.get(r.id).decision["action"] == "auto"            # on: auto mode as before


def test_the_broker_api_is_the_secretarys(tmp_path):
    from starlette.testclient import TestClient
    from agentic_lab.broker.http import app
    b = C.Broker(tmp_path, HUMANS, AGENTS2)
    tokens = {"t-sec-" + "x" * 30: "secretary", "t-mgr-" + "x" * 30: "mgr-alice"}
    c = TestClient(app(b, tokens))
    h = {"Authorization": "Bearer t-sec-" + "x" * 30}
    r = c.post("/v1/bible_switch", json={"human": "alice", "on": False, "by": "alice"},
               headers=h)
    assert r.status_code == 200 and r.json()["alice"]["on"] is False
    assert c.post("/v1/bible_switch", json={"human": "alice", "on": True, "by": "x"},
                  headers={"Authorization": "Bearer t-mgr-" + "x" * 30}).status_code == 403
    assert c.get("/v1/bible_switch", headers=h).json()["carol"]["on"] is False


def test_the_secretary_switches_it():
    sent, logged = [], []
    s = _secretary(SimpleNamespace(add=lambda kind, text="", **m: logged.append(kind)))

    async def call(body):
        sent.append(body)
        on = body is None or body["on"] is not False
        return {"bob": {"on": on, "by": body and body["by"],
                        "source": "lab.yaml" if body is None else "set by bob"}}

    def go(action, asked_by="bob", **kw):
        return asyncio.run(s.bible_switch("bob", action, asked_by=asked_by, call=call, **kw))
    assert "refused" in go("off", asked_by="carol") and sent == []
    assert "is off (set by bob)" in go("off")
    assert sent[-1] == {"human": "bob", "by": "bob", "on": False}
    go("on", asked_by="alice")                                       # an admin
    assert sent[-1]["on"] is True
    go("default")
    assert sent[-1]["on"] == "default"
    assert "is on (lab.yaml's default)" in go("status") and sent[-1] is None
    assert "action must be" in go("sometimes")
    assert logged == ["permission_bible"] * 3 and s.told == []
    asyncio.run(s.bible_switch("bob", "off", asked_by="bob", via="DeepStar", call=call))
    assert s.told[0][1].startswith("DeepStar changed this for you:")


def test_the_manager_switches_it_when_asked():
    asked = []

    class Sec:
        async def bible_switch(self, member, action):
            asked.append((member, action))
            return f"{member}'s permission bible is off"
    t = manager_tools(None)
    out = run(t["bible_switch"], {"action": "off"})["content"][0]["text"]
    assert "no way to ask the secretary" in out                     # no secretary: refused
    from agentic_lab.manager import tools as MT
    ctx = SimpleNamespace(requester="alice", guest=False, broker=None, secretary=Sec())
    got = {}
    real = MT.create_sdk_mcp_server
    MT.create_sdk_mcp_server = lambda name, tools: got.update({x.name: x.handler
                                                                for x in tools})
    try:
        MT.build(ctx)
    finally:
        MT.create_sdk_mcp_server = real
    assert "is off" in run(got["bible_switch"], {"action": "off"})["content"][0]["text"]
    assert asked == [("alice", "off")]


def test_lab_yaml_checks_the_lab_wide_switch():
    from agentic_lab import registry
    from test_manager import EXAMPLE
    lab = registry.load(EXAMPLE)
    lab.data["permission_bible"] = True
    assert not [i for i in registry.check(lab) if "permission_bible" in str(i)]
