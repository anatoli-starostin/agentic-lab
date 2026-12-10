"""What a permission bible's judgement leaves behind (#133): the judge's answer kept on the
request and (prompt and all) on the manager for a while; the member's time counted from when
they're asked; and why the bible didn't settle it, told to the agent and to the manager's
conversation, so they can act on it instead of asking the same again."""
import asyncio
import datetime as dt
import json
import os
import time
from types import SimpleNamespace

from agentic_lab.broker import core as C
from agentic_lab.broker.slack import request_blocks
from agentic_lab.manager import judge as J
from agentic_lab.worker.approver import _explain

from test_permission_bible import Q1, LabBroker, ask, lab  # noqa: F401  (lab: a fixture)


def _iso(t):
    return t.isoformat(timespec="seconds")


# ── the broker keeps the judge's answer ──────────────────────────────────────

def test_the_answer_is_kept_whatever_came_of_it(lab):
    r1, r2, r3 = ask(lab), ask(lab), ask(lab)
    lab.judgement(r1.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1,
                                       "scope": "once", "reason": "pip install", "raw": "x"})
    lab.judgement(r2.id, "mgr-alice", {"decision": "approve", "clause": 1,
                                       "quote": "network access to anything at all"})
    lab.judgement(r3.id, "mgr-alice", {"decision": "ask", "reason": "not this host"})
    a1 = lab.get(r1.id).judge["answer"]
    assert a1 == {"decision": "approve", "clause": "1", "quote": Q1, "scope": "once",
                  "reason": "pip install"}                  # its fields only
    j2 = lab.get(r2.id).judge
    assert j2["state"] == "asked" and j2["answer"]["quote"] == \
        "network access to anything at all"                 # what failed the check
    assert j2["problem"] == "its quote isn't the words of clause 1"
    assert lab.get(r3.id).judge["answer"] == {"decision": "ask", "reason": "not this host"}


def test_lab_approvals_shows_what_a_failed_judgement_cited(lab):
    r = ask(lab)
    lab.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1,
                                      "quote": "network access to anything at all"})
    text = json.dumps(request_blocks(lab.get(r.id)))
    assert "its quote isn" in text and "It would have approved it, citing clause 1" in text
    assert "network access to anything at all" in text
    r2 = ask(lab)
    lab.judgement(r2.id, "mgr-alice", {"decision": "ask", "reason": "unsure"})
    assert "citing clause" not in json.dumps(request_blocks(lab.get(r2.id)))


# ── the member's time counts from when they're asked ─────────────────────────

def test_the_members_timeout_starts_when_they_are_asked(lab, monkeypatch):
    t0 = dt.datetime(2026, 12, 10, 4, 58, 17, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(C, "now", lambda: t0)
    lab.set_timeout("alice", 60, "alice")
    r = ask(lab)
    assert lab.get(r.id).expires == _iso(t0 + dt.timedelta(seconds=60))
    t1 = t0 + dt.timedelta(seconds=50)                  # the judge took 50 s
    monkeypatch.setattr(C, "now", lambda: t1)
    lab.judgement(r.id, "mgr-alice", {"decision": "ask", "reason": "unsure"})
    req = lab.get(r.id)
    assert req.expires == _iso(t1 + dt.timedelta(seconds=60))
    assert req.judge["asked"] == _iso(t1)
    monkeypatch.setattr(C, "now", lambda: t0 + dt.timedelta(seconds=70))
    assert lab.expire() == []                           # it would have timed out by now
    monkeypatch.setattr(C, "now", lambda: t1 + dt.timedelta(seconds=61))
    assert [x.id for x in lab.expire()] == [r.id]


def test_no_timeout_stays_none(lab):
    r = ask(lab)
    assert lab.get(r.id).expires                        # the fixture's 120 s
    lab.set_timeout("alice", None, "alice")
    r = ask(lab)
    lab.judgement(r.id, "mgr-alice", {"decision": "ask", "reason": "unsure"})
    assert lab.get(r.id).expires is None


def test_a_judge_too_slow_also_gives_the_member_their_full_time(lab, monkeypatch):
    t0 = dt.datetime(2026, 12, 10, 6, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(C, "now", lambda: t0)
    r = ask(lab)
    t1 = t0 + dt.timedelta(seconds=95)
    monkeypatch.setattr(C, "now", lambda: t1)
    assert [x.id for x in lab.judge_expire()] == [r.id]
    req = lab.get(r.id)
    assert req.expires == _iso(t1 + dt.timedelta(seconds=120))
    assert req.judge["problem"] == "the manager didn't judge it in time"


# ── the agent is told why ────────────────────────────────────────────────────

def test_the_agent_is_told_why_the_bible_didnt_settle_it(lab):
    r = ask(lab)
    lab.judgement(r.id, "mgr-alice", {"decision": "ask", "reason": "int3, not the int4 "
                                                                    "you agreed"})
    lab._time_out(lab.get(r.id))
    req = lab.get(r.id).view()
    msg = _explain(req["decision"], req["judge"])
    assert msg.startswith("Nobody answered in time")
    assert "permission bible, which didn't settle it: int3, not the int4 you agreed" in msg
    assert "your manager can address it" in msg
    denied = _explain({"action": "deny", "by": "alice", "note": "no"}, req["judge"])
    assert "A human denied this. They said: no" in denied and "int3" in denied


def test_nothing_about_a_bible_when_none_was_involved():
    assert "bible" not in _explain({"action": "timeout"})
    assert "bible" not in _explain({"action": "deny", "by": "alice"},
                                   {"state": "waiting"})
    # denied by the manager under a clause: its note says so already
    assert "didn't settle" not in _explain(
        {"action": "deny", "by": "manager:mgr-alice", "note": "Denied by mgr-alice"},
        {"state": "asked", "reason": "x"})


# ── the manager: its conversation is told, and the judgement is kept ─────────

def test_the_loop_keeps_each_judgement_and_tells_when_asked(lab, tmp_path):
    r1, r2 = ask(lab), ask(lab)
    told = []

    class Broker(LabBroker):
        async def judgement(self, rid, answer):
            assert "raw" not in answer                  # the raw text stays on the manager
            req = self.b.judgement(rid, self.m, answer)
            return {"state": req.state, "decision": req.decision, "judge": req.judge,
                    "expires": req.expires}

    async def fake(item, env=None):
        if item["id"] == r1.id:
            return {"decision": "approve", "clause": 1, "quote": Q1, "raw": "approve it"}
        return {"decision": "ask", "reason": "another host", "raw": "{...ask...}"}

    async def asked(item, judge):
        told.append((item["id"], judge["problem"], judge["expires"]))

    async def run():
        stop = asyncio.Event()
        t = asyncio.create_task(J.loop(Broker(lab), stop, judge=fake, asked=asked,
                                       log_dir=str(tmp_path / "judgements")))
        await asyncio.sleep(0.3)
        stop.set()
        await t
    asyncio.run(run())
    assert told == [(r2.id, "another host", lab.get(r2.id).expires)]    # not the approved
    kept = json.load(open(tmp_path / "judgements" / f"{r2.id}.json"))
    assert kept["answer"]["raw"] == "{...ask...}" and kept["outcome"]["state"] == "pending"
    assert "<<<BIBLE" in kept["prompt"] and kept["system"] == J.SYSTEM
    assert kept["member"] == "alice" and kept["model"] == J.JUDGE_MODEL
    ok = json.load(open(tmp_path / "judgements" / f"{r1.id}.json"))
    assert ok["outcome"]["decision"]["action"] == "once"


def test_judgements_are_kept_for_30_days(tmp_path):
    d = tmp_path / "j"
    d.mkdir()
    old, new = d / "r-old.json", d / "r-new.json"
    for f in (old, new):
        f.write_text("{}")
    past = time.time() - (J.KEEP_DAYS + 1) * 86400
    os.utime(old, (past, past))
    J.prune(str(d))
    assert not old.exists() and new.exists()
    J.prune(None)                                       # no folder: nothing to do
    J.prune(str(tmp_path / "missing"))


def _manager(tmp_path):
    from agentic_lab.manager.service import Manager
    from agentic_lab.manager.state import Conversation, ManagerState, TrackedTask
    state = ManagerState(str(tmp_path / "state.json"))
    state.conversations["C1/1.1"] = Conversation("C1/1.1", "C1", "1.1")
    state.tasks["t-1"] = TrackedTask("t-1", "worker-a", "C1/1.1", "alice")
    m = Manager.__new__(Manager)
    m.agent_id, m.state = "mgr-alice", state
    m.brain = SimpleNamespace(asked_in={})
    return m, state


def test_the_conversation_is_told_why_at_its_next_turn(tmp_path):
    m, state = _manager(tmp_path)
    item = {"id": "r-1", "agent": "worker-a", "task_id": "t-1", "human": "alice",
            "tool": "mcp__lab__start_run", "about": {"what": "start a long run (int3)"}}
    asyncio.run(m.judge_asked(item, {"problem": "int3, not int4", "reason": "x",
                                     "expires": "2026-12-10T05:00:18+00:00"}))
    note, = state.conversations["C1/1.1"].lab_notes
    assert "worker-a's request (start a long run (int3), task t-1)" in note
    assert "alice's permission bible" in note and "times out at 05:00 UTC" in note
    assert note.endswith("Why: int3, not int4")
    # kept across a restart
    from agentic_lab.manager.state import ManagerState
    again = ManagerState(str(tmp_path / "state.json"))
    assert again.conversations["C1/1.1"].lab_notes == [note]
    # another member's task, or an unknown one: no conversation to tell
    asyncio.run(m.judge_asked({**item, "human": "bob"}, {"problem": "y"}))
    asyncio.run(m.judge_asked({**item, "task_id": "t-9"}, {"problem": "y"}))
    assert len(state.conversations["C1/1.1"].lab_notes) == 1


def test_the_next_turn_gets_the_notes_once(tmp_path):
    from agentic_lab.manager.service import Manager
    m, state = _manager(tmp_path)
    conv = state.conversations["C1/1.1"]
    conv.lab_notes = ["[lab] 04:59 UTC: why it waits"]
    prompts = []

    class Brain:
        asked_in = {}

        async def turn(self, ctx, prompt):
            prompts.append(prompt)
            return "ok"
    m.brain, m._locks, m._told_busy = Brain(), {}, set()
    m._ctx = lambda conv, requester, private: SimpleNamespace(guest=False, conv=conv)
    asyncio.run(Manager._turn(m, conv, "alice", True, "what's up?"))
    asyncio.run(Manager._turn(m, conv, "alice", True, "and now?"))
    assert prompts[0] == "[lab] 04:59 UTC: why it waits\n\nwhat's up?"
    assert prompts[1] == "and now?" and conv.lab_notes == []
