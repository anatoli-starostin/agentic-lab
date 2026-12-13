"""The manager's watchdog: a task that stops moving (running with no new progress line, or
waiting on a long run whose log stopped growing) for STALL_S gets its manager a turn to look
into it, and again after 15, 30, then every 60 min while nothing moves. Until then, and once
it moves again, nothing."""
import asyncio
import datetime as dt

from agentic_lab.manager import followup as F
from agentic_lab.manager.state import ManagerState

T0 = 1_800_000_000.0


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")


def task(tmp_path):
    st = ManagerState(tmp_path)
    conv = st.conversation("C1", "1.0")
    st.track("t-1", "worker-a", conv.key, "alice")
    return st, st.tasks["t-1"]


def run_view(state, log_at):
    return {"state": state, "progress": [{"at": iso(T0), "message": "training"}],
            "progress_total": 1,
            "runs": [{"id": "r-1", "name": "big", "state": "running", "started": iso(T0),
                      "log_updated": iso(log_at), "log_tail": "step 100\nstep 200"}]}


def test_a_running_task_without_progress_for_15_min(tmp_path):
    _, t = task(tmp_path)
    v = {"state": "running", "progress": [{"message": "a"}], "progress_total": 1}
    assert F.stalled(t, v, "running", 1, now=T0) is None             # first seen
    t.state = "running"
    assert F.stalled(t, v, "running", 1, now=T0 + 14 * 60) is None
    assert F.stalled(t, v, "running", 1, now=T0 + 16 * 60) == "no new progress line for 16 min"
    assert F.stalled(t, v, "running", 2, now=T0 + 17 * 60) is None   # it moved: from now
    assert F.stalled(t, v, "running", 2, now=T0 + 30 * 60) is None
    assert F.stalled(t, v, "running", 2, now=T0 + 33 * 60) is not None


def test_a_waiting_task_is_judged_by_its_runs_log(tmp_path):
    _, t = task(tmp_path)
    t.state = "waiting"
    v = run_view("waiting", T0)
    F.stalled(t, v, "waiting", 1, now=T0)
    assert F.stalled(t, v, "waiting", 1, now=T0 + 10 * 60) is None
    assert "hasn't grown for 20 min" in F.stalled(t, v, "waiting", 1, now=T0 + 20 * 60)
    fresh = run_view("waiting", T0 + 25 * 60)                       # the log grows again
    assert F.stalled(t, fresh, "waiting", 1, now=T0 + 26 * 60) is None
    # an old worker that doesn't say when its log changed: not judged
    old = run_view("waiting", T0)
    del old["runs"][0]["log_updated"]
    assert F.stalled(t, old, "waiting", 1, now=T0 + 99 * 60) is None
    # waiting for a human, queued, done: never
    for st in ("awaiting_approval", "queued", "done"):
        assert F.stalled(t, v, st, 1, now=T0 + 99 * 60) is None


def test_the_manager_gets_a_turn_then_fewer(tmp_path, monkeypatch):
    st, t = task(tmp_path)
    clock = [T0]
    monkeypatch.setattr(F.time, "time", lambda: clock[0])
    v = {"state": "running", "progress": [{"message": "loading"}], "progress_total": 1}
    turns, posts = [], []

    class Workers:
        async def call(self, worker, tool, args=None):
            return dict(v)

    async def post(c, text):
        posts.append(text)

    async def checkin(conv, task, view, why, since):
        turns.append((clock[0], why))
        assert since == T0
        assert "[lab] Watchdog: task t-1" in F.checkin_prompt(task, view, why)

    def tick(minutes):
        clock[0] = T0 + minutes * 60
        asyncio.run(F.check_once(st, Workers(), post, None, checkin=checkin))
    for m in range(0, 140):
        tick(m)
    got = [int((at - T0) // 60) for at, _ in turns]
    assert got == [15, 30, 60, 120]             # after 15 min, then 15, 30, 60 min later
    v["progress_total"] = 2                     # it moves: the count starts over
    v["progress"] = [{"message": "loading"}, {"message": "step 1"}]
    for m in range(140, 160):
        tick(m)
    assert [int((at - T0) // 60) for at, _ in turns][4:] == [155]


def test_the_prompt_shows_the_runs_log():
    t = type("T", (), {"task_id": "t-1", "worker": "w", "requester": "alice",
                       "state": "waiting", "quiet_log": f"{T0:.0f}", "quiet_since": T0})()
    p = F.checkin_prompt(t, run_view("waiting", T0), "its long run's log hasn't grown",
                         now=T0 + 20 * 60)
    assert "Run r-1 (big), running" in p and "step 200" in p and "<silent>" in p
    assert "Being quiet isn't being stuck" in p and "note_to_task" in p
    assert "Cancelling is not possible yet" in p and "(this one: 20 min)" in p
    p = F.checkin_prompt(t, run_view("waiting", T0), "x", now=T0 + 70 * 60)
    assert "quiet for 70 min, so you may cancel it" in p
    assert "prepare the next try" in p and "timeouts on commands" in p


def test_a_watchdog_turn_cant_cancel_a_task_quiet_under_an_hour(tmp_path, monkeypatch):
    import asyncio as aio
    from types import SimpleNamespace
    from agentic_lab.manager import service as S
    m = S.Manager.__new__(S.Manager)
    conv = SimpleNamespace(key="C1/1.0", channel="C1")
    tried = []

    async def turn(c, requester, private, prompt):
        tried.append(m.cancel_guard(c, "t-1"))
        tried.append(m.cancel_guard(c, "t-2"))           # not the watched task
        return "<silent>"
    m._turn = turn
    t = SimpleNamespace(task_id="t-1", worker="w", requester="alice", state="running",
                        quiet_log="", quiet_since=T0)
    clock = [T0 + 20 * 60]
    monkeypatch.setattr(S.time, "time", lambda: clock[0])
    monkeypatch.setattr(F.time, "time", lambda: clock[0])
    aio.run(m.checkin(conv, t, {"state": "running"}, "quiet", since=T0))
    assert tried[0].startswith("not yet: it has been quiet 20 min") and tried[1] is None
    clock[0] = T0 + 61 * 60
    aio.run(m.checkin(conv, t, {"state": "running"}, "quiet", since=T0))
    assert tried[2] is None                                  # an hour: it may
    assert m.cancel_guard(conv, "t-1") is None               # outside a watchdog turn: always



def test_a_runs_view_says_when_its_log_changed(tmp_path):
    import os
    from agentic_lab import safefs
    (tmp_path / "runs").mkdir()
    log = tmp_path / "runs" / "log"
    log.write_text("step 1\n")
    os.utime(log, (T0, T0))
    assert safefs.mtime(str(tmp_path), "runs/log") == T0
