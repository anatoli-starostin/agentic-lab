"""Members choose their agents' Claude model from Slack (#135): an override the secretary
keeps and pushes, lab.yaml's model as the default, from the next task or turn on."""
import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from agentic_lab import models as MD
from agentic_lab import registry
from agentic_lab.manager import status as MS
from agentic_lab.secretary import api as API
from agentic_lab.worker import tasks as T
from agentic_lab.worker.runner import SdkRunner
from agentic_lab.worker.server import Access, Caller

from test_shared_vms import pool_lab, secretary
from test_worker import TOK_A, TOK_B, _call, _free_port

UTC = dt.timezone.utc


# ── names and lab.yaml ───────────────────────────────────────────────────────

@pytest.mark.parametrize("said, model", [
    ("opus", "claude-opus-5-5"), ("Sonnet", "claude-sonnet-5-5"),
    ("sonnet 5.5", "claude-sonnet-5-5"), ("claude-haiku-5-5", "claude-haiku-5-5"),
    ("Opus 5.5", "claude-opus-5-5")])
def test_aliases_name_an_allowed_model(said, model):
    assert MD.resolve(pool_lab(), said) == model


@pytest.mark.parametrize("said", ["gpt-5", "opus 4.1", "", None, "claude-opus-4-1"])
def test_anything_else_is_refused_with_the_choices(said):
    with pytest.raises(ValueError, match="claude-sonnet-5-5"):
        MD.resolve(pool_lab(), said)


def test_lab_yaml_may_narrow_the_list():
    lab = pool_lab()
    lab.data["models"] = ["claude-sonnet-5-5", "claude-haiku-5-5"]
    assert MD.resolve(lab, "haiku") == "claude-haiku-5-5"
    with pytest.raises(ValueError):
        MD.resolve(lab, "opus")
    assert not [i for i in registry.check(lab) if i.level == "error"]
    lab.data["models"] = ["claude-sonnet-5-5", "gpt-5"]
    assert any("models[1]" in str(i) for i in registry.check(lab) if i.level == "error")


def test_names_for_people():
    assert MD.short("claude-opus-5-5") == "Opus 5.5"
    assert MD.short(None) == "Claude Code's default"
    assert MD.label({"model": "claude-opus-5-5", "override": "claude-opus-5-5"}) == \
        "Opus 5.5 (chosen)"
    assert MD.label({"model": "claude-sonnet-5-5", "override": None}) == "Sonnet 5.5"
    assert MD.label(None) == ""


# ── the agent's side ─────────────────────────────────────────────────────────

def test_an_agents_choice_survives_a_restart_and_resets_to_lab_yaml(tmp_path):
    path = str(tmp_path / "state" / "model.json")
    c = MD.Choice(path, default="claude-sonnet-5-5")
    assert c() == "claude-sonnet-5-5" and c.report()["override"] is None
    c.set("claude-opus-5-5")
    again = MD.Choice(path, default="claude-sonnet-5-5")        # a restart
    assert again() == "claude-opus-5-5"
    assert again.report() == {"model": "claude-opus-5-5", "default": "claude-sonnet-5-5",
                              "override": "claude-opus-5-5"}
    with pytest.raises(ValueError):
        again.set("gpt-5")
    again.set(None)
    assert again() == "claude-sonnet-5-5" and MD.Choice(path).report()["model"] is None


def test_a_model_no_longer_allowed_isnt_used(tmp_path):
    path = str(tmp_path / "model.json")
    MD.Choice(path).set("claude-opus-5-5")
    assert MD.Choice(path, default="claude-sonnet-5-5",
                     allowed=["claude-sonnet-5-5"])() == "claude-sonnet-5-5"


def test_a_worker_uses_the_choice_from_its_next_task(tmp_path):
    store = T.TaskStore(tmp_path / "tasks")
    t = store.update(store.submit("x", "alice", "m").id, state=T.RUNNING)

    class Approver:
        async def ask(self, *a, **kw):
            pass

        async def active_grants(self):
            return []
    choice = MD.Choice(str(tmp_path / "model.json"), default="claude-sonnet-5-5")
    r = SdkRunner("w", str(tmp_path), lambda g: {}, approver=Approver(), model=choice)
    opts = lambda: r._options(t, store, {}, {"violations": [], "restart_for": None}, [])  # noqa
    first = opts()
    choice.set("claude-opus-5-5")
    assert first.model == "claude-sonnet-5-5"           # the session already started keeps it
    assert opts().model == "claude-opus-5-5"            # the next one gets it
    # a plain string (the console, older callers) still works
    assert SdkRunner("w", str(tmp_path), lambda g: {}, approver=Approver(),
                     model="claude-haiku-5-5")._options(
        t, store, {}, {"violations": [], "restart_for": None}, []).model == "claude-haiku-5-5"


def test_a_manager_uses_the_choice_from_its_next_turn(tmp_path):
    from agentic_lab.manager import brain as B
    from test_manager import _FakeClient
    clients = []

    def factory(options):
        clients.append(_FakeClient(options))
        return clients[-1]
    choice = MD.Choice(str(tmp_path / "model.json"), default=None)
    br = B.Brain("Flash", "lab", "/tmp", lambda grants: {}, turn_budget_s=0.3, model=choice)
    br.client_factory = factory
    ctx = SimpleNamespace(conv=SimpleNamespace(key="c", session_id=None), requester="alice",
                          guest=False, owner_name="Alice", guest_name="Alice",
                          state=SimpleNamespace(save=lambda: None))
    asyncio.run(br.turn(ctx, "hello"))
    choice.set("claude-opus-5-5")
    asyncio.run(br.turn(ctx, "again"))
    assert [c.options.model for c in clients] == [None, "claude-opus-5-5"]


def test_only_the_secretary_sets_a_workers_model(tmp_path):
    import uvicorn

    from agentic_lab.worker.server import build_mcp, http_app
    store = T.TaskStore(tmp_path / "tasks")
    choice = MD.Choice(str(tmp_path / "model.json"), default="claude-sonnet-5-5")
    access = Access({TOK_A: Caller("mgr-alice", "alice"),
                     TOK_B: Caller("secretary", "alice", readonly=True)},
                    allowed_humans={"alice"})

    async def scenario(url):
        err, msg = await _call(url, TOK_A, "set_model", {"model": "claude-opus-5-5"})
        assert err and "only the secretary" in msg
        err, msg = await _call(url, TOK_B, "set_model", {"model": "gpt-5"})
        assert err and "isn't allowed" in msg
        err, h = await _call(url, TOK_B, "set_model", {"model": "claude-opus-5-5"})
        assert not err and h["model"]["override"] == "claude-opus-5-5"
        err, h = await _call(url, TOK_A, "health_check", {})
        assert h["model"]["model"] == "claude-opus-5-5"
        err, h = await _call(url, TOK_B, "set_model", {"model": ""})
        assert h["model"] == {"model": "claude-sonnet-5-5", "default": "claude-sonnet-5-5",
                              "override": None}

    async def run():
        server = build_mcp("worker-a", store, access, guardrails=lambda: {}, model=choice)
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


def test_a_managers_model_endpoint(tmp_path):
    choice = MD.Choice(str(tmp_path / "model.json"), default="claude-sonnet-5-5")
    usage = SimpleNamespace(load=lambda: {})
    events = SimpleNamespace(read=lambda **kw: [])
    c = TestClient(MS.app("mon", usage, events, model=choice))
    auth = {"Authorization": "Bearer mon"}
    assert c.post("/v1/model", json={"model": "claude-opus-5-5"}).status_code == 401
    assert c.post("/v1/model", json={"model": "gpt-5"}, headers=auth).status_code == 400
    r = c.post("/v1/model", json={"model": "claude-opus-5-5"}, headers=auth)
    assert r.json()["override"] == "claude-opus-5-5" and choice() == "claude-opus-5-5"
    assert c.get("/v1/status", headers=auth).json()["model"]["model"] == "claude-opus-5-5"
    c.post("/v1/model", json={"model": None}, headers=auth)
    assert choice() == "claude-sonnet-5-5"


# ── the secretary ────────────────────────────────────────────────────────────

class Pushes:
    """The secretary's pushes to agents, recorded; `off`: agents that don't answer."""

    def __init__(self, sec, off=()):
        self.calls, self.off = [], set(off)

        async def push(aid, model):
            if aid in self.off:
                raise RuntimeError("not answering")
            self.calls.append((aid, model))
            return {"model": model, "default": None, "override": model}
        sec._push_model = push


def with_models(tmp_path, monkeypatch, off=()):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    sec.models = MD.Overrides(str(tmp_path / "models.json"))
    told = []

    async def tell(member, text):
        told.append((member, text))
    sec._tell_member = tell
    return sec, Pushes(sec, off), told


def ask(sec, action, who, **kw):
    member = kw.pop("member", None) or who
    return asyncio.run(sec.model(action, member, asked_by=who, **kw))


def test_put_all_my_workers_on_opus(tmp_path, monkeypatch):
    sec, pushes, told = with_models(tmp_path, monkeypatch)
    r = ask(sec, "set", "bob", which="workers", model="opus")
    bobs = ["pool-1-bob", "pool-2-bob", "pool-3-bob"]
    assert "Opus 5.5" in r and "next task" in r and "limits faster" in r
    assert set(sec.models.read()) == set(bobs)
    assert pushes.calls == [(w, "claude-opus-5-5") for w in bobs]
    assert told == []                                   # he asked himself
    s = ask(sec, "status", "bob")
    assert "Opus 5.5, chosen by bob" in s and "Bob" not in s.split("\n")[0]
    assert "mgr-bob (manager on mgr-vm-01): Claude Code's default (lab.yaml)" in s


def test_one_agent_by_name_and_back_to_default(tmp_path, monkeypatch):
    sec, pushes, _ = with_models(tmp_path, monkeypatch)
    ask(sec, "set", "bob", agent="MGR-BOB", model="haiku")
    assert sec.models.read()["mgr-bob"]["model"] == "claude-haiku-5-5"
    r = ask(sec, "reset", "bob", agent="mgr-bob")
    assert "lab.yaml's model" in r and sec.models.read() == {}
    assert pushes.calls[-1] == ("mgr-bob", None)


def test_a_member_changes_only_their_own_agents(tmp_path, monkeypatch):
    sec, pushes, told = with_models(tmp_path, monkeypatch)
    r = ask(sec, "set", "bob", agent="pool-1-alice", model="opus")
    assert r.startswith("refused") and sec.models.read() == {} and pushes.calls == []
    r = ask(sec, "set", "bob", member="alice", model="opus")
    assert r.startswith("refused")
    # alice is an admin: bob's are hers to change, and he's told
    r = ask(sec, "set", "alice", member="bob", which="manager", model="opus")
    assert "mgr-bob" in r and told and told[0][0] == "bob" and "Alice changed" in told[0][1]
    # anyone may look
    assert "pool-1-alice" in ask(sec, "status", "bob", agent="pool-1-alice")


def test_a_lab_shared_manager_is_for_admins(tmp_path, monkeypatch):
    sec, _, _ = with_models(tmp_path, monkeypatch)
    sec.lab.agents["mgr-bob"]["access"] = "shared"
    assert ask(sec, "set", "bob", agent="mgr-bob", model="opus").startswith("refused")


def test_what_a_request_must_name(tmp_path, monkeypatch):
    sec, pushes, _ = with_models(tmp_path, monkeypatch)
    assert "isn't a model this lab allows" in ask(sec, "set", "bob", model="gpt-5")
    assert "no agent" in ask(sec, "set", "bob", agent="nobody", model="opus")
    assert "only workers' and managers'" in ask(sec, "set", "alice", agent="secretary",
                                                model="opus")
    assert "has no" in ask(sec, "status", "carol")
    assert "hours" in ask(sec, "set", "bob", model="opus", hours="soon")
    assert "passed" in ask(sec, "set", "bob", model="opus", until="2020-01-01T10:00")
    assert pushes.calls == [] and sec.models.read() == {}


def test_opus_for_the_next_ten_hours_then_back(tmp_path, monkeypatch):
    sec, pushes, told = with_models(tmp_path, monkeypatch)
    ask(sec, "set", "bob", agent="pool-1-bob", model="opus", hours=10)
    until = dt.datetime.fromisoformat(sec.models.read()["pool-1-bob"]["until"])
    assert dt.timedelta(hours=9.9) < until - dt.datetime.now(UTC) <= dt.timedelta(hours=10)
    later = until + dt.timedelta(seconds=1)
    assert sec.models.read(now=later) == {}             # over, even before it's dropped
    assert list(sec.models.expire(now=later)) == ["pool-1-bob"]
    assert sec.models.read() == {}


def test_until_is_in_the_members_own_time(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo
    sec, _, _ = with_models(tmp_path, monkeypatch)

    async def tz(member):
        return ZoneInfo("Asia/Jerusalem")
    asyncio.run(sec.model("set", "bob", agent="mgr-bob", model="opus",
                          until="2099-01-01T12:00", asked_by="bob", tz_of=tz))
    assert sec.models.read()["mgr-bob"]["until"] == "2099-01-01T10:00:00+00:00"


def test_a_stopped_agent_gets_it_when_its_back(tmp_path, monkeypatch):
    sec, pushes, _ = with_models(tmp_path, monkeypatch, off={"pool-2-bob"})
    r = ask(sec, "set", "bob", which="workers", model="opus")
    assert "Not reachable now (pool-2-bob)" in r
    assert ("pool-2-bob", "claude-opus-5-5") not in pushes.calls
    # each round: the agents that answer and say otherwise are put right
    state = {"agents": {
        "pool-1-bob": {"up": True, "model": {"override": "claude-opus-5-5"}},
        "pool-2-bob": {"up": True, "model": {"override": None}},     # back, still default
        "pool-3-bob": {"up": False},
        "mgr-bob": {"up": True, "model": {"override": "claude-haiku-5-5"}},  # stale
        "pool-1-alice": {"up": True}}}                  # an older worker: says nothing
    pushes.off.clear()
    pushes.calls.clear()
    asyncio.run(sec.models_round(state))
    assert sorted(pushes.calls) == [("mgr-bob", None), ("pool-2-bob", "claude-opus-5-5")]
    assert state["agents"]["pool-2-bob"]["model"]["override"] == "claude-opus-5-5"
    assert set(state["models"]) == {"pool-1-bob", "pool-2-bob", "pool-3-bob"}


def test_a_model_lab_yaml_no_longer_lists_isnt_pushed(tmp_path, monkeypatch):
    sec, pushes, _ = with_models(tmp_path, monkeypatch)
    sec.models.set(["pool-1-bob"], "claude-opus-5-5", "bob")
    sec.lab.data["models"] = ["claude-sonnet-5-5"]
    state = {"agents": {"pool-1-bob": {"up": True, "model": {"override": None}}}}
    asyncio.run(sec.models_round(state))
    assert pushes.calls == []


def test_an_ended_override_is_said_and_undone(tmp_path, monkeypatch):
    sec, pushes, told = with_models(tmp_path, monkeypatch)
    sec.models.set(["pool-1-bob"], "claude-opus-5-5", "bob",
                   until="2020-01-01T00:00:00+00:00")
    state = {"agents": {"pool-1-bob": {"up": True,
                                       "model": {"override": "claude-opus-5-5"}}}}
    asyncio.run(sec.models_round(state))
    assert told and told[0][0] == "bob" and "back on" in told[0][1]
    assert pushes.calls == [("pool-1-bob", None)] and state["models"] == {}


# ── through a manager ────────────────────────────────────────────────────────

def test_a_manager_asks_for_its_member(tmp_path, monkeypatch):
    sec, pushes, _ = with_models(tmp_path, monkeypatch)
    c = TestClient(API.app(sec, {"mgr-bob": "tok-bob"}))
    bob = {"Authorization": "Bearer tok-bob"}
    r = c.post("/v1/model", json={"member": "bob", "action": "set", "which": "workers",
                                  "model": "sonnet", "hours": 2}, headers=bob)
    assert "Sonnet 5.5 until" in r.json()["text"] and len(pushes.calls) == 3
    # its own member only, and as that member (bob's rights)
    assert c.post("/v1/model", json={"member": "alice", "action": "status"},
                  headers=bob).status_code == 403
    r = c.post("/v1/model", json={"member": "bob", "action": "set", "agent": "pool-1-alice",
                                  "model": "opus"}, headers=bob)
    assert r.json()["text"].startswith("refused")
    assert c.post("/v1/model", json={"member": "bob", "action": "delete"},
                  headers=bob).status_code == 400
    assert c.post("/v1/model", json={"member": "bob", "action": "set", "model": ["x"]},
                  headers=bob).status_code == 400


def test_the_managers_tool_goes_to_the_secretary():
    from test_managers_ask_secretary import run, tools_for

    class Sec:
        calls = []

        async def model(self, member, action, **kw):
            self.calls.append((member, action, kw))
            return "ok"
    s = Sec()
    t = tools_for(s)
    assert run(t["model"], {"action": "set", "which": "workers", "model": "opus",
                            "hours": 10})["content"][0]["text"] == "ok"
    assert s.calls == [("bob", "set", {"agent": None, "which": "workers", "model": "opus",
                                       "hours": 10, "until": None})]
    assert run(tools_for(s, guest=True)["model"], {}).get("is_error")


# ── the views ────────────────────────────────────────────────────────────────

def test_the_dashboard_and_home_show_each_agents_model():
    from agentic_lab.secretary import home as H
    from agentic_lab.secretary.web import _agent_line
    a = {"name": "DeepStar", "role": "worker", "human": "bob", "up": True,
         "model": {"model": "claude-opus-5-5", "default": None, "override": "claude-opus-5-5"}}
    assert "Opus 5.5 (chosen)" in _agent_line("w", a)
    state = {"agents": {"w": a, "m": {"name": "Mgr", "role": "manager", "human": "bob",
                                      "model": {"model": "claude-sonnet-5-5"}}}}
    assert "Opus 5.5 (chosen)" in str(H._workers(state, "bob"))
    assert "Sonnet 5.5" in str(H._managers(state, "bob"))
