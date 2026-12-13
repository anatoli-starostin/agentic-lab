"""What a permission bible's judge reads (#133, after a trial): every message of the member
of the past day in the thread the request came from, however busy it is (their plan, left
before they went to sleep, used to scroll out behind the manager's messages), and the lab's
own facts about them: their machines, the shared VMs they hold, whether auto mode is on."""
import asyncio
from types import SimpleNamespace

from agentic_lab import slackio as S
from agentic_lab.manager import judge as J

from test_dm_catch_up import NOW, dm, make_io


def _thread(io, msgs):
    async def replies(cursor=None, **kw):
        return {"messages": msgs}
    io.web.conversations_replies = replies


def test_a_busy_thread_keeps_every_message_of_the_member_of_the_past_day():
    old = dm(f"{NOW - 2 * 86400:.6f}", "start: the ladder study")          # the first
    stale = dm(f"{NOW - 30 * 3600:.6f}", "yesterday's plan")              # over a day ago
    plan = dm(f"{NOW - 5 * 3600:.6f}", "I need to sleep: after the 16K, run the winner at 48K")
    chatter = [dm(f"{NOW - 4 * 3600 + i:.6f}", f"status {i}", user="U-BOT", bot_id="B1")
               for i in range(S.JUDGE_MESSAGES + 50)]
    msgs = [old, stale, plan] + chatter
    io = make_io(msgs)
    _thread(io, msgs)
    lines = asyncio.run(io.for_judge("C1", old["ts"], f"{NOW:.6f}", member="alice"))
    assert lines[0] == "[alice]: start: the ladder study"
    assert lines[1] == "[... 1 messages skipped ...]"                    # yesterday's
    assert lines[2] == "[alice]: I need to sleep: after the 16K, run the winner at 48K"
    assert lines[3] == "[... 50 messages skipped ...]"
    assert lines[4:] == [f"[manager]: status {i}" for i in range(50, S.JUDGE_MESSAGES + 50)]
    # without the member: as before, the first and the latest
    lines = asyncio.run(io.for_judge("C1", old["ts"], f"{NOW:.6f}"))
    assert "plan" not in " ".join(lines) and len(lines) == S.JUDGE_MESSAGES + 2


def test_a_dm_reads_the_past_day():
    seen = {}
    io = make_io([])

    async def history(**kw):
        seen.update(kw)
        return {"messages": [dm(f"{NOW - 7200:.6f}", "use the big dataset")]
                + [dm(f"{NOW - 3600 + i:.6f}", f"ok {i}", user="U-BOT", bot_id="B1")
                   for i in range(S.JUDGE_MESSAGES + 5)]}
    io.web.conversations_history = history
    lines = asyncio.run(io.for_judge("D1", None, f"{NOW:.6f}", member="alice"))
    assert float(seen["oldest"]) == NOW - S.JUDGE_MEMBER_HOURS * 3600
    assert lines[0] == "[alice]: use the big dataset"
    assert lines[1] == "[... 5 messages skipped ...]" and len(lines) == S.JUDGE_MESSAGES + 2


def test_trimming_drops_others_first_and_merges_the_gaps(monkeypatch):
    monkeypatch.setattr(J, "CONTEXT_CHARS", 300)
    lines = (["[alice]: the topic"] + ["[... 7 messages skipped ...]"]
             + [f"[manager]: {'x' * 40} {i}" for i in range(6)]
             + ["[alice]: run it at 48K tonight"]
             + [f"[manager]: {'y' * 40} {i}" for i in range(3)])
    out = J._conversation(lines, "alice").split("\n")
    assert out[0] == "[alice]: the topic" and "[alice]: run it at 48K tonight" in out
    assert out[1].startswith("[... ") and int(out[1].split()[1]) >= 8   # merged with the 7
    assert sum(len(x) + 1 for x in out) <= 300 + 40
    assert out[-1].startswith("[manager]: yyy")                         # the latest stay


def test_the_prompt_states_the_labs_facts():
    item = {"id": "r-1", "agent": "w1", "human": "alice", "tool": "mcp__lab__start_run",
            "bible": {"version": 1, "text": "1. ALLOW (task): runs"},
            "context": {"conversation": ["[alice]: go"],
                        "facts": {"machines": ["h100-alice"], "shared_vms": ["shared-2"]}},
            "facts": {"auto": {"until": "2026-12-14T07:00:00+00:00", "note": "sleeping"}}}
    p = J.prompt(item)
    assert "the member's machines (their own workers): h100-alice" in p
    assert "shared VMs the member holds now: shared-2" in p
    assert "isn't run): on until 2026-12-14T07:00:00+00:00 UTC (sleeping)" in p
    p = J.prompt({**item, "facts": {"auto": None}})
    assert "isn't run): off" in p
    p = J.prompt({**item, "facts": None, "context": {"conversation": []}})
    assert "the lab's facts: (not known)" in p


def test_the_manager_knows_the_members_machines_and_shared_vms():
    from agentic_lab.manager.service import Manager
    lab = SimpleNamespace(
        agents={"h100-alice": {"role": "worker", "human": "alice", "host": "h100-alice"},
                "cpu-alice": {"role": "worker", "human": "alice", "host": "cpu-alice"},
                "shared-1-alice": {"role": "worker", "human": "alice", "host": "shared-1"},
                "team": {"role": "worker", "human": "alice", "host": "box",
                         "access": "shared"},
                "h100-bob": {"role": "worker", "human": "bob", "host": "h100-bob"},
                "mgr-alice": {"role": "manager", "human": "alice", "host": "mgr"}},
        pool_of=lambda h: "h100" if h.startswith("shared-") else None)
    m = Manager.__new__(Manager)
    m.lab = lab
    m.pool = {"rows": [{"host": "shared-1", "member": "bob"},
                       {"host": "shared-2", "member": "alice"}]}
    assert m.member_facts("alice") == {"machines": ["h100-alice", "cpu-alice"],
                                       "shared_vms": ["shared-2"]}
    assert m.member_facts(None) == {}
