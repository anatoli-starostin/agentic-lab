"""A manager of the lab's own (a shared agent with its own Claude seat): `instructions` for
it alone, `loops` (it works on its own, around the clock), `dm_members` (it may write to
members), and a seat without Slack whose requests its `approver` decides."""
import asyncio
from types import SimpleNamespace

from agentic_lab import registry
from agentic_lab.broker import core as C
from agentic_lab.broker.service import humans_from_lab
from agentic_lab.manager import routines as RT
from agentic_lab.manager.state import ManagerState

from test_manager import EXAMPLE

WORK = {"name": "tasks", "prompt": "Take the next item of your task list.",
        "channel": "C-KEEP", "pause_min": 2, "idle_min": 15}


def keeper_lab():
    lab = registry.load(EXAMPLE)
    lab.data["humans"]["keeper-seat"] = {"name": "Keeper's seat", "approver": "alice",
                                         "permission_bible": True, "auto_mode": True}
    lab.data["hosts"]["keeper-vm"] = {"kind": "cloud", "provider": "nebius",
                                      "instance": "keeper-vm", "idle_stop_min": 0}  # 24/7
    lab.data["agents"]["mgr-keeper"] = {
        "role": "manager", "human": "keeper-seat", "host": "keeper-vm", "access": "shared",
        "instructions": "Keep order in the lab.", "loops": [WORK], "dm_members": 2}
    return lab


def errors(lab):
    return [str(i) for i in registry.check(lab) if i.level == "error"]


def test_lab_yaml():
    lab = keeper_lab()
    assert errors(lab) == []        # a seat with a manager and no Slack: its approver's
    a = lab.data["agents"]["mgr-keeper"]
    a["loops"] = [{**WORK, "idle_min": 1}, {**WORK, "name": "b", "colour": 1}, {"name": "x"}]
    a["dm_members"] = 99
    got = " ".join(errors(lab))
    assert "idle_min must be between pause_min" in got and "unknown key 'colour'" in got
    assert "needs prompt" in got and "dm_members" in got
    lab = keeper_lab()
    lab.data["agents"]["worker-a"]["loops"] = [WORK]
    assert "'loops' applies to managers only" in " ".join(errors(lab))
    lab = keeper_lab()
    lab.data["humans"]["keeper-seat"]["approver"] = "nobody"
    assert "must be another human" in " ".join(errors(lab))
    lab = keeper_lab()
    del lab.data["humans"]["keeper-seat"]["approver"]
    assert "no slack_user" in " ".join(errors(lab))


def test_the_seats_requests_go_to_its_approver(tmp_path):
    lab = keeper_lab()
    humans = humans_from_lab(lab)
    assert humans["keeper-seat"]["slack_user"] == humans["alice"]["slack_user"]
    assert humans["keeper-seat"]["approver"] == "alice"
    b = C.Broker(tmp_path, humans, lab.agents)
    r = b.propose_bible("mgr-keeper", "keeper-seat", "1. ALLOW (task): network access to "
                        "api.github.com.")
    assert r.human == "keeper-seat"
    d = b.decide(r.id, "once", humans["alice"]["slack_user"]).decision
    assert d["by"] == "keeper-seat" and d["approver"] == "alice"
    assert b.bible("mgr-keeper", "keeper-seat")["version"] == 1


def test_its_instructions_are_in_its_prompt():
    assert "Keep order in the lab." in RT.instructions({"instructions": "Keep order in the lab."})
    assert RT.instructions({}) == ""


def test_it_works_on_and_on_resting_longer_when_theres_nothing_to_do(tmp_path):
    clock = [1000.0]
    started, results, release = [], [], asyncio.Event()

    async def run(r):
        started.append(clock[0])
        await release.wait()
        release.clear()
        return results.pop(0)

    async def step(minutes=0, free=False):
        clock[0] += 60 * minutes
        if free:
            release.set()
        await asyncio.sleep(0.05)

    async def go():
        stop = asyncio.Event()
        sched = RT.Schedule(str(tmp_path / "loops.json"))
        task = asyncio.create_task(RT.loop([WORK], run, sched, stop, clock=lambda: clock[0],
                                           tick_s=0.01))
        results.extend([False, True, False])
        await step(60)
        assert started == []            # off until its controller starts it
        clock[0] = 1000.0
        sched.switch(True, "alice", clock[0])
        await step()                    # at once when started
        await step(30)                  # a long run: never a second one meanwhile
        assert started == [1000.0]
        await step(0, free=True)        # it ends (did some work): 2 min pause
        await step(1)
        assert len(started) == 1
        await step(1)
        assert started[-1] == 1000.0 + 32 * 60
        await step(0, free=True)        # nothing to do (<idle>): 15 min rest
        await step(14)
        assert len(started) == 2
        await step(1)
        assert len(started) == 3
        await step(0, free=True)
        stop.set()
        await task
    asyncio.run(go())
    again = RT.Schedule(str(tmp_path / "loops.json"))   # a restart doesn't run it early
    assert again.on and again.due([WORK], clock[0]) == []
    again.switch(False, "alice", clock[0])
    assert RT.Schedule(str(tmp_path / "loops.json")).due([WORK], clock[0] + 9e9) == []


def test_only_its_controller_starts_and_stops_it_in_their_dm(tmp_path):
    m, posts, _, _ = _keeper(tmp_path)
    m.schedule = RT.Schedule(str(tmp_path / "loops.json"))
    assert RT.controller(m.lab, "mgr-keeper") == "alice"        # the seat's approver
    conv = m.state.conversation("D-ALICE", None)
    assert m._ctx(conv, "alice", True).work_loop is not None
    assert m._ctx(conv, "alice", False).work_loop is None       # not in a channel
    m.lab.data["humans"]["bob"] = {"name": "Bob", "slack_user": "U-BOB"}
    assert m._ctx(conv, "bob", True).work_loop is None          # nor anyone else
    assert "OFF (never started)" in asyncio.run(m.work_loop("status", "alice"))
    out = asyncio.run(m.work_loop("start", "alice"))
    assert "ON (switched by alice" in out and m.schedule.on
    assert posts[-1][0] == "C-KEEP" and "started my own work" in posts[-1][2]
    asyncio.run(m.work_loop("start", "alice"))                  # already on: said once
    assert len(posts) == 1
    assert "OFF" in asyncio.run(m.work_loop("stop", "alice")) and not m.schedule.on
    assert "stopped my own work" in posts[-1][2]
    assert not RT.Schedule(str(tmp_path / "loops.json")).on     # kept on disk
    m2, *_ = _keeper(tmp_path / "noloops")
    assert m2._ctx(conv, "alice", True).work_loop is None       # no loops: no switch


def _keeper(tmp_path, lab=None):
    from agentic_lab.manager.service import Manager
    m = Manager.__new__(Manager)
    m.lab, m.agent_id = lab or keeper_lab(), "mgr-keeper"
    m.state = ManagerState(str(tmp_path))
    m._locks, m._told_busy, m._caught_up = {}, set(), set()
    m.memory, m.workdir, m.broker, m.workers = None, str(tmp_path), None, None
    m.dm_log = RT.DMLog(str(tmp_path / "dms.json"))
    posts, turns = [], []

    class Slack:
        async def post(self, channel, thread_ts, text, blocks=None):
            posts.append((channel, thread_ts, text))

        async def open_dm(self, user):
            return "D-" + user

    async def turn(ctx, prompt):
        turns.append((ctx.conv.key, ctx.conv.session_id, ctx.requester, prompt))
        ctx.conv.session_id = "s-new"
        return reply[0]
    reply = ["Two PRs have no issue: #12, #14."]
    m.slack, m.brain = Slack(), SimpleNamespace(turn=turn, events=None)
    return m, posts, turns, reply


def test_a_work_turn_is_its_seats_in_a_fresh_session_posted_in_its_channel(tmp_path):
    m, posts, turns, reply = _keeper(tmp_path)
    assert asyncio.run(m.work(WORK)) is False
    assert asyncio.run(m.work(WORK)) is False
    (k1, s1, who, prompt), (_, s2, _, _) = turns
    assert k1 == "loop:tasks" and s1 is None and s2 is None
    assert who == "keeper-seat" and "Nobody asked for this turn" in prompt
    assert "Take the next item of your task list." in prompt
    alice = m.lab.humans["alice"]
    assert f"{alice['name']} <@{alice['slack_user']}>" in prompt     # whom it may mention
    assert "Keeper's seat" not in prompt
    assert posts[0] == ("C-KEEP", None, "Two PRs have no issue: #12, #14.")
    reply[0] = "<silent>"
    assert asyncio.run(m.work(WORK)) is False
    reply[0] = "<idle>"
    assert asyncio.run(m.work(WORK)) is True
    assert len(posts) == 2
    # words of its own around a marker: still not posted (DeepKeep, 2026-12-27)
    reply[0] = "Nothing new since my 20:07 check.\n\n<idle>"
    assert asyncio.run(m.work(WORK)) is True
    reply[0] = "<silent> (I only updated the state branch)"
    assert asyncio.run(m.work(WORK)) is False
    assert len(posts) == 2
    assert "Never explain" in turns[-1][3]


def test_it_writes_to_members_a_few_times_a_day(tmp_path):
    m, posts, _, _ = _keeper(tmp_path)
    alice = m.lab.humans["alice"]["slack_user"]

    def dm(member, text="Your PR #12 has no issue: which one is it for?"):
        return asyncio.run(m.dm_member(member, text, asked_by="keeper-seat",
                                       from_conv="loop:tasks"))
    assert dm("alice") == "sent to alice in their DM"
    assert posts[-1] == ("D-" + alice, None, "Your PR #12 has no issue: which one is it for?")
    note, = m.state.conversations["D-" + alice].lab_notes
    assert "you wrote to alice here on your own" in note and "PR #12" in note
    assert dm("alice").startswith("sent")
    assert "already wrote to alice 2 time(s) today" in dm("alice")
    assert dm("keeper-seat").startswith("refused") and dm("zed").startswith("refused")
    assert dm("alice", "x" * 5000).startswith("refused")
    lab = keeper_lab()
    del lab.data["agents"]["mgr-keeper"]["dm_members"]
    m2, *_ = _keeper(tmp_path / "off", lab)
    assert m2._ctx(m2.state.conversation("C1", None), "alice", False).dm_member is None
    assert "may not DM" in asyncio.run(m2.dm_member("alice", "hi", "alice", "C1"))


def test_a_second_token_of_the_same_bot_account():
    lab = keeper_lab()
    lab.data["github"]["accounts"]["keeper-bot"] = {"login": "flash-bot",
                                                    "email": "flash@example.org"}
    lab.data["agents"]["mgr-keeper"]["github"] = "keeper-bot"
    assert errors(lab) == []
    assert lab.github_login("keeper-bot") == "flash-bot"
    assert lab.github_login("flash-bot") == "flash-bot"
    lab.data["github"]["accounts"]["keeper-bot"]["login"] = "not a login!"
    assert "login: a bot account's GitHub login" in " ".join(errors(lab))


def _flat_io(got):
    from agentic_lab.slackio import SlackIO
    io = SlackIO.__new__(SlackIO)
    io.members, io.me, io.engaged, io.flat = {"U-ALICE": "alice"}, "U-BOT", set(), {"C-KEEP"}
    io.may_use = lambda h: (True, "")

    async def on_message(msg):
        got.append(msg)

    async def recent(channel, ts):
        return ["DeepKeep: What does order mean to you?"]
    async def history(channel, thread_ts, ts):
        return ["[alice]: the thread so far"]
    io.on_message, io.channel_recent, io._history = on_message, recent, history
    return io


def test_a_flat_channel_top_level_and_every_thread_answered_where_they_are():
    got = []
    io = _flat_io(got)

    def ev(**kw):
        asyncio.run(io._on_event({"type": "message", "user": "U-ALICE", "ts": "5.0",
                                  "channel": "C-KEEP", "text": "hi all", **kw}))
    ev()                                            # not addressed to it: it sees it
    m = got[-1]
    assert (m.thread_ts, m.mentioned, m.private) == (None, False, False)
    assert m.channel_recent == ["DeepKeep: What does order mean to you?"]
    ev(type="app_mention", text="<@U-BOT> what do you think?")
    assert (got[-1].thread_ts, got[-1].mentioned) == (None, True)
    ev(text="<@U-BOT> what do you think?")          # the same mention as a message: once
    assert len(got) == 2
    ev(channel="C-OTHER")                           # another channel's top level: not its
    ev(channel="C-OTHER", thread_ts="4.0")          # nor another channel's threads
    assert len(got) == 2
    ev(thread_ts="4.0")                             # a thread here, unasked: it follows it
    m = got[-1]
    assert (m.thread_ts, m.mentioned) == ("4.0", False)    # answered in the thread
    assert m.history == ["[alice]: the thread so far"]
    assert m.channel_recent == ["DeepKeep: What does order mean to you?"]  # the top level
    ev(thread_ts="4.0", ts="6.0")                   # the same thread again: no re-reading
    assert got[-1].history == [] and got[-1].channel_recent == []
    ev(type="app_mention", thread_ts="4.0", ts="7.0", text="<@U-BOT> and you?")
    assert (got[-1].thread_ts, got[-1].mentioned) == ("4.0", True)
    ev(thread_ts="4.0", ts="7.0", text="<@U-BOT> and you?")     # once
    assert len(got) == 5
    ev(type="app_mention", channel="C-OTHER", text="<@U-BOT> hi")
    assert got[-1].thread_ts == "5.0"               # elsewhere: answered in a thread
    assert len(got) == 6
    from agentic_lab.manager.state import ManagerState
    import tempfile
    st = ManagerState(tempfile.mkdtemp())
    assert st.conversation("C-KEEP", None).key == "C-KEEP"


def test_flat_channels_in_lab_yaml():
    lab = keeper_lab()
    lab.data["agents"]["mgr-keeper"]["flat_channels"] = ["C-KEEP"]
    assert "flat_channels" in " ".join(errors(lab))             # not a channel id
    lab.data["agents"]["mgr-keeper"]["flat_channels"] = ["C0CS22ZRG6M"]
    assert errors(lab) == []
    lab.data["agents"]["worker-a"]["flat_channels"] = ["C0CS22ZRG6M"]
    assert "'flat_channels' applies to managers only" in " ".join(errors(lab))


def test_its_own_seat_gives_it_keys_a_shared_agent_of_a_person_gets_none():
    from agentic_lab import member_env as ME
    lab = keeper_lab()
    keys = {"keeper-seat": {"WANDB_API_KEY": "team"}, "alice": {"WANDB_API_KEY": "alice's"}}
    assert ME.for_agent(lab, "mgr-keeper", keys.get) == {"WANDB_API_KEY": "team"}
    assert "mgr-keeper" in ME.agents_of(lab, "keeper-seat")
    lab.data["agents"]["mgr-keeper"]["human"] = "alice"      # shared, on a person's seat
    assert ME.for_agent(lab, "mgr-keeper", keys.get) == {}
