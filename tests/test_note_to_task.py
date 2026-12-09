"""A manager steers a task that isn't finished (#123): a note, kept on the task, reaches the
worker's session after its current step (a queued task when it starts, a waiting one is
woken), never a finished one."""
import asyncio
from types import SimpleNamespace

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

from agentic_lab.worker import runner as R
from agentic_lab.worker import tasks as T
from agentic_lab.worker.server import Access, Caller

from test_worker import TOK_A, _call, _free_port


def store_with(tmp_path, state=T.RUNNING):
    store = T.TaskStore(tmp_path / "tasks")
    t = store.submit("train the small model", "alice", "mgr-alice")
    if state != T.QUEUED:
        store.update(t.id, state=T.RUNNING)
        if state != T.RUNNING:
            store.update(t.id, state=state, **({"waiting": {"note": "its runs", "runs": []}}
                                               if state == T.WAITING else {}))
    return store, t.id


# ── the store ────────────────────────────────────────────────────────────────

def test_a_note_is_kept_on_the_task_and_in_its_progress(tmp_path):
    store, tid = store_with(tmp_path)
    t = store.add_note(tid, "  stop after 2k steps  ", "mgr-alice")
    assert t.notes[0]["text"] == "stop after 2k steps" and t.notes[0]["delivered"] is None
    assert t.progress[-1]["message"] == "note from mgr-alice: stop after 2k steps"
    got = store.take_notes(tid)
    assert [n["text"] for n in got] == ["stop after 2k steps"]
    assert store.take_notes(tid) == []                  # given once
    assert store.get(tid).notes[0]["delivered"]         # and the record stays


def test_a_waiting_task_is_woken_by_a_note(tmp_path):
    store, tid = store_with(tmp_path, T.WAITING)
    t = store.add_note(tid, "skip the ablation", "mgr-alice")
    assert t.state == T.QUEUED and t.wake == "a note from mgr-alice"


@pytest.mark.parametrize("end", [T.DONE, T.FAILED, "cancel"])
def test_no_note_for_a_finished_or_cancelled_task(tmp_path, end):
    store, tid = store_with(tmp_path)
    if end == "cancel":
        store.request_cancel(tid)
    else:
        store.update(tid, state=end)
    with pytest.raises(T.TaskError, match="new task"):
        store.add_note(tid, "also log X", "mgr-alice")
    with pytest.raises(T.TaskError, match="empty"):
        store_with(tmp_path / "x")[0].add_note(store_with(tmp_path / "y")[1], " ", "m")


# ── the worker's session ─────────────────────────────────────────────────────

class FakeSession:
    """Stands in for ClaudeSDKClient. Each turn: one tool call (the PostToolUse hooks run,
    as Claude Code would), then `during(turn)` (e.g. the manager sends a note), then its
    reply; `finish` at turn N calls finish_task."""

    made = []

    def __init__(self, options, during=None, finish_at=None, outcome=None):
        self.options, self.queries, self.context = options, [], []
        self.during, self.finish_at, self.outcome = during, finish_at, outcome
        FakeSession.made.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, prompt):
        self.queries.append(prompt)

    async def interrupt(self):
        pass

    async def receive_response(self):
        turn = len(self.queries)
        for m in self.options.hooks["PostToolUse"]:
            if m.matcher is None:
                for h in m.hooks:
                    out = await h({"tool_input": {}}, "tu-1", None)
                    if out:
                        self.context.append(out["hookSpecificOutput"]["additionalContext"])
        if self.during:
            self.during(turn)
        if self.finish_at == turn:
            self.outcome["result"] = {"summary": "done", "artifacts": []}
        yield AssistantMessage(content=[TextBlock(text=f"turn {turn}")], model="m")
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                            is_error=False, num_turns=1, session_id="s-1", result="ok")


class Approver:
    async def ask(self, *a, **kw):
        pass

    async def active_grants(self):
        return []


def run_task(tmp_path, monkeypatch, store, tid, during=None, finish_at=None):
    FakeSession.made.clear()
    r = R.SdkRunner("w", str(tmp_path), lambda g: {}, approver=Approver())
    holder = {}
    real_options = r._options

    def options(task, store_, outcome, session, grants):
        holder["outcome"] = outcome
        return real_options(task, store_, outcome, session, grants)
    r._options = options
    monkeypatch.setattr(R, "ClaudeSDKClient", lambda opts: FakeSession(
        opts, during, finish_at, holder["outcome"]))
    asyncio.run(r.run(store.get(tid), store))
    return FakeSession.made


def test_a_note_reaches_the_running_session_after_its_step(tmp_path, monkeypatch):
    store, tid = store_with(tmp_path)
    store.add_note(tid, "also log the grad norm", "mgr-alice")     # before its next step
    s, = run_task(tmp_path, monkeypatch, store, tid, finish_at=1)
    # given at the start (it came before the session), not again after the step
    assert "also log the grad norm" in s.queries[0] and s.context == []
    assert store.get(tid).state == T.DONE


def test_a_note_mid_step_comes_with_that_steps_result(tmp_path, monkeypatch):
    store, tid = store_with(tmp_path)
    sent = []

    def during(turn):               # the manager sends it while the first step runs...
        if turn == 1 and not sent:
            sent.append(store.add_note(tid, "stop after 2k steps", "mgr-alice"))
    s, = run_task(tmp_path, monkeypatch, store, tid, during=during, finish_at=2)
    # ...after the hook ran for that step: so it's one more turn as the turn ends
    assert len(s.queries) == 2 and "stop after 2k steps" in s.queries[1]
    assert "[Notes from your manager" in s.queries[1]
    assert store.get(tid).state == T.DONE and store.take_notes(tid) == []


def test_the_hook_gives_notes_after_the_next_tool_call(tmp_path):
    store, tid = store_with(tmp_path)
    hook = R._note_hook(tid, store)
    assert asyncio.run(hook({}, "tu", None)) == {}
    store.add_note(tid, "use seed 3", "mgr-alice")
    out = asyncio.run(hook({}, "tu", None))["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse" and "use seed 3" in out["additionalContext"]
    assert "don't change your permissions" in out["additionalContext"]
    assert asyncio.run(hook({}, "tu", None)) == {}


def test_a_note_after_finish_task_is_said_too_late(tmp_path, monkeypatch):
    store, tid = store_with(tmp_path)

    def during(turn):
        store.add_note(tid, "also plot it", "mgr-alice")
    s, = run_task(tmp_path, monkeypatch, store, tid, during=during, finish_at=1)
    assert len(s.queries) == 1                          # no turn after finish_task
    t = store.get(tid)
    assert t.state == T.DONE and "came after the task finished" in t.progress[-1]["message"]


def test_a_woken_task_resumes_with_the_note(tmp_path, monkeypatch):
    store, tid = store_with(tmp_path, T.WAITING)
    store.add_note(tid, "skip the ablation", "mgr-alice")
    store.update(tid, state=T.RUNNING)                  # the task loop picks it up
    s, = run_task(tmp_path, monkeypatch, store, tid, finish_at=1)
    assert "a note from mgr-alice" in s.queries[0] and "skip the ablation" in s.queries[0]


# ── the tools ────────────────────────────────────────────────────────────────

def test_the_workers_tool(tmp_path):
    import uvicorn

    from agentic_lab.worker.server import build_mcp, http_app
    store, tid = store_with(tmp_path)
    access = Access({TOK_A: Caller("mgr-alice", "alice"),
                     "tok-sec": Caller("secretary", "alice", readonly=True)},
                    allowed_humans={"alice"})

    async def scenario(url):
        err, t = await _call(url, TOK_A, "note_to_task", {"task_id": tid, "text": "also X"})
        assert not err and t["notes"][0]["from"] == "mgr-alice"
        err, msg = await _call(url, "tok-sec", "note_to_task", {"task_id": tid, "text": "y"})
        assert err and "monitoring only" in msg
        err, msg = await _call(url, TOK_A, "note_to_task", {"task_id": "t-1", "text": "y"})
        assert err

    async def run():
        server = build_mcp("worker-a", store, access, guardrails=lambda: {})
        app, _ = http_app(server, access)
        port = _free_port()
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                            log_level="error"))
        task = asyncio.create_task(srv.serve())
        while not srv.started:
            await asyncio.sleep(0.02)
        try:
            await scenario(f"http://127.0.0.1:{port}/mcp")
        finally:
            srv.should_exit = True
            await task
    asyncio.run(run())


def test_the_managers_tool_only_for_a_task_it_may_see():
    from agentic_lab.manager import tools as MT
    from test_managers_ask_secretary import run

    calls = []

    class Workers:
        async def call(self, w, tool, args=None, **kw):
            calls.append((w, tool, args))
            return {"state": "running"}
    mine = SimpleNamespace(task_id="t-1", worker="w1", requester="bob")
    ctx = SimpleNamespace(requester="bob", guest=False, workers=Workers(),
                          state=SimpleNamespace(tasks={"t-1": mine}))
    captured, real = {}, MT.create_sdk_mcp_server

    def grab(name, tools):
        captured.update({t.name: t.handler for t in tools})
        return real(name, tools=tools)
    MT.create_sdk_mcp_server = grab
    try:
        MT.build(ctx)
    finally:
        MT.create_sdk_mcp_server = real
    note = captured["note_to_task"]
    orig = MT.visible
    MT.visible = lambda c, t: t.requester == c.requester
    try:
        r = run(note, {"worker": "w1", "task_id": "t-1", "text": "stop at 2k"})
        assert "after its current step" in r["content"][0]["text"]
        assert calls == [("w1", "note_to_task", {"task_id": "t-1", "text": "stop at 2k"})]
        assert run(note, {"worker": "w2", "task_id": "t-1", "text": "x"}).get("is_error")
        assert run(note, {"worker": "w1", "task_id": "t-9", "text": "x"}).get("is_error")
        assert run(note, {"worker": "w1", "task_id": "t-1", "text": " "}).get("is_error")
        mine.requester = "carol"            # not this conversation's
        assert run(note, {"worker": "w1", "task_id": "t-1", "text": "x"}).get("is_error")
    finally:
        MT.visible = orig
    assert len(calls) == 1
