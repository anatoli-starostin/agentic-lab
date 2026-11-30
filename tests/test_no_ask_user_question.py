"""Claude Code's AskUserQuestion is a question for the member, not a risk: it never goes to
approvals (no one can answer it at a terminal in the lab, approved or not). A worker's question
goes into its task's progress, which its manager follows; a manager or the secretary is told to
ask in words."""
import asyncio
from types import SimpleNamespace

from agentic_lab.worker import tasks as T
from agentic_lab.worker.runner import ASK_IN_WORDS, SdkRunner, question_text

Q = {"questions": [{"question": "Which data source?", "header": "Data", "multiSelect": False,
                    "options": [{"label": "S3", "description": "copy it to the bucket"},
                                {"label": "HF"}]}]}


def test_a_workers_question_goes_to_its_progress_not_to_approvals(tmp_path):
    store = T.TaskStore(tmp_path / "tasks")
    t = store.update(store.submit("x", "alice", "m").id, state=T.RUNNING)
    asked = []

    class Approver:
        async def ask(self, *a, **kw):
            asked.append(a)

        async def active_grants(self):
            return []
    r = SdkRunner("w", str(tmp_path), lambda g: {}, approver=Approver())
    opts = r._options(t, store, {}, {"violations": [], "restart_for": None}, [])
    res = asyncio.run(opts.can_use_tool("AskUserQuestion", Q, None))
    assert asked == []                                  # no approval request, no DM
    assert res.message == ASK_IN_WORDS["worker"] and not res.interrupt
    task = store.get(t.id)
    assert task.state == T.RUNNING                      # not "awaiting approval"
    last = task.progress[-1]["message"]
    assert "Which data source?" in last and "- S3: copy it to the bucket" in last
    assert "- HF" in last


def test_the_question_in_words():
    assert question_text(Q).splitlines() == ["Question: Which data source?",
                                             "  - S3: copy it to the bucket", "  - HF"]
    assert question_text({}) == "Question (no text)"


def test_a_manager_never_sees_it_and_is_told_to_ask_in_words(monkeypatch):
    from agentic_lab.manager import brain as B
    from test_manager import _FakeClient
    clients = []

    def factory(options):
        clients.append(_FakeClient(options))
        return clients[-1]
    br = B.Brain("Flash", "lab", "/tmp", lambda grants: {}, turn_budget_s=0.3)
    br.client_factory = factory
    conv = SimpleNamespace(key="c", session_id=None)
    ctx = SimpleNamespace(conv=conv, requester="alice", guest=False, owner_name="Alice",
                          guest_name="Alice", state=SimpleNamespace(save=lambda: None))
    asyncio.run(br.turn(ctx, "hello"))
    o = clients[-1].options
    assert "AskUserQuestion" in o.disallowed_tools
    res = asyncio.run(o.can_use_tool("AskUserQuestion", Q, None))
    assert res.behavior == "deny" and res.message == ASK_IN_WORDS["manager"]


def test_a_finished_task_with_a_question_is_for_the_manager_first():
    from agentic_lab.manager.followup import finished_prompt
    p = finished_prompt(SimpleNamespace(task_id="t-1", worker="w", requester="alice"),
                        {"state": "done", "result": {"summary": "Question: S3 or HF?"}})
    assert "answer it yourself" in p and "only otherwise ask the member" in p


def test_a_monitor_of_a_command_needs_no_human_one_of_a_websocket_does():
    from agentic_lab.worker.runner import allowed_without_asking
    assert allowed_without_asking("Monitor", {"command": "tail -f run.log | grep loss",
                                              "description": "loss", "timeout_ms": 60000})
    assert not allowed_without_asking("Monitor", {"ws": {"url": "wss://anywhere.example"},
                                                  "description": "x"})
    assert not allowed_without_asking("Monitor", {})
    assert not allowed_without_asking("Workflow", {"script": "x"})     # still asks
