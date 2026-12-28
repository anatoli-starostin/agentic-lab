"""Shared VMs (secretary/pool.py): a pool of machines with one worker per member on each,
taken in turns. The secretary assigns them (all or none, under a lock: never one VM to two
members), the workers enforce it (tasks only with the VM's lease), a stopped VM goes back
to the pool, and managers see where things stand."""
import asyncio
import multiprocessing
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from agentic_lab import registry
from agentic_lab.manager import status as MS
from agentic_lab.manager.service import Manager
from agentic_lab.secretary import pool as PL
from agentic_lab.secretary import power as P
from agentic_lab.secretary.service import Secretary
from agentic_lab.worker import tasks as T
from agentic_lab.worker.server import Access, Caller, Lease

from test_worker import TOK_A, TOK_B, _call, _with_server

EXAMPLE = Path(__file__).parent.parent / "examples" / "minimal" / "lab.yaml"


def pool_lab(hosts=("pool-1", "pool-2", "pool-3"), pool="h100"):
    """The minimal lab plus bob and carol, and shared VMs with a worker of alice's and
    one of bob's on each (carol has none)."""
    lab = registry.load(EXAMPLE)
    lab.humans["alice"]["admin"] = True
    lab.humans["bob"] = {"name": "Bob", "slack_user": "U-BOB",
                         "channels": [{"type": "slack_dm"}]}
    lab.humans["carol"] = {"name": "Carol", "slack_user": "U-CAROL"}
    lab.agents["mgr-bob"] = {"role": "manager", "human": "bob", "host": "mgr-vm-01",
                             "port": 8774 + 9}
    for h in hosts:
        lab.hosts[h] = {"kind": "cloud", "provider": "nebius", "instance": h,
                        "idle_stop_min": 30, "pool": pool}
        lab.agents[f"{h}-alice"] = {"role": "worker", "human": "alice", "host": h}
        lab.agents[f"{h}-bob"] = {"role": "worker", "human": "bob", "host": h, "port": 8780}
    return lab


def errors(lab):
    return [str(i) for i in registry.check(lab) if i.level == "error"]


# ── lab.yaml ─────────────────────────────────────────────────────────────────

def test_a_pool_lab_checks_clean_and_lists_its_pools():
    lab = pool_lab()
    assert errors(lab) == []
    assert lab.pools() == {"h100": ["pool-1", "pool-2", "pool-3"]}
    assert lab.pool_of("pool-2") == "h100" and lab.pool_of("gpu-a") is None
    assert lab.pool_worker("pool-2", "bob") == "pool-2-bob"
    assert lab.pool_worker("pool-2", "carol") is None


@pytest.mark.parametrize("change, said", [
    (lambda lab: lab.agents.update({"x-mgr": {"role": "manager", "human": "carol",
                                              "host": "pool-1", "port": 8790}}),
     "only workers run there"),
    (lambda lab: lab.agents["pool-1-bob"].update(access="shared"), "access: dedicated"),
    (lambda lab: lab.agents.update({"pool-1-bob2": {"role": "worker", "human": "bob",
                                                    "host": "pool-1", "port": 8790}}),
     "one worker per member per shared VM"),
    (lambda lab: lab.hosts["pool-1"].update(idle_stop_min=0), "idle_stop_min above 0"),
    (lambda lab: lab.hosts["pool-1"].update(kind="onprem"), "a cloud host the secretary powers"),
    (lambda lab: lab.hosts["pool-1"].pop("instance"), "a cloud host the secretary powers"),
    (lambda lab: lab.hosts["pool-1"].update(pool="H 100"), "pool is a name"),
    (lambda lab: lab.agents["pool-1-bob"].pop("port"), "port 8770 on host pool-1 is taken"),
])
def test_what_a_shared_vm_may_not_be(change, said):
    lab = pool_lab()
    change(lab)
    assert any(said in e for e in errors(lab)), errors(lab)


# ── assignments ──────────────────────────────────────────────────────────────

def test_a_claim_takes_free_vms_running_ones_first(tmp_path):
    lab, a = pool_lab(), PL.Assignments(str(tmp_path / "pool.json"))
    power = {"pool-1": "STOPPED", "pool-2": "RUNNING", "pool-3": "STOPPED"}
    assert a.claim(lab, "alice", 1, power=power) == ["pool-2"]
    assert a.claim(lab, "bob", 2, power=power) == ["pool-1", "pool-3"]
    assert {h: v["member"] for h, v in a.read().items()} == {
        "pool-1": "bob", "pool-2": "alice", "pool-3": "bob"}
    with pytest.raises(PL.PoolError, match="only 0 shared VM"):
        a.claim(lab, "alice", 1, power=power)


def test_a_claim_is_all_or_none(tmp_path):
    lab, a = pool_lab(), PL.Assignments(str(tmp_path / "pool.json"))
    a.claim(lab, "bob", 2)
    with pytest.raises(PL.PoolError, match=r"only 1 .* 2 asked: none given"):
        a.claim(lab, "alice", 2)
    assert a.of("alice") == []


def test_a_vm_on_its_way_down_is_not_given(tmp_path):
    lab, a = pool_lab(("pool-1",)), PL.Assignments(str(tmp_path / "pool.json"))
    with pytest.raises(PL.PoolError, match="only 0"):
        a.claim(lab, "alice", 1, power={"pool-1": "STOPPING"})


def test_who_may_claim_what(tmp_path):
    lab, a = pool_lab(), PL.Assignments(str(tmp_path / "pool.json"))
    with pytest.raises(PL.PoolError, match="Carol has no worker"):
        a.claim(lab, "carol", 1)
    lab.hosts["big-1"] = {"kind": "cloud", "provider": "nebius", "instance": "b",
                          "idle_stop_min": 30, "pool": "h200"}
    lab.agents["big-1-alice"] = {"role": "worker", "human": "alice", "host": "big-1"}
    with pytest.raises(PL.PoolError, match="say which pool: h100, h200"):
        a.claim(lab, "alice", 1)
    assert a.claim(lab, "alice", 1, pool="h200") == ["big-1"]
    with pytest.raises(PL.PoolError, match="Bob has no worker on the shared VMs of pool h200"):
        a.claim(lab, "bob", 1, pool="h200")
    assert a.claim(lab, "bob", 1) == ["pool-1"]     # bob is in one pool only: no need to say


def test_release_gives_back_only_what_is_theirs(tmp_path):
    lab, a = pool_lab(), PL.Assignments(str(tmp_path / "pool.json"))
    a.claim(lab, "alice", 1)
    a.claim(lab, "bob", 1)
    assert a.release("bob", ["pool-1"]) == []          # alice's
    assert a.release("alice", ["pool-1"]) == ["pool-1"]
    assert a.release(None, ["pool-2"]) == ["pool-2"]   # anyone's (an idle stop)
    assert a.read() == {}


def test_a_vm_removed_from_lab_yaml_frees_its_entry(tmp_path):
    lab, a = pool_lab(), PL.Assignments(str(tmp_path / "pool.json"))
    a.claim(lab, "alice", 3)
    del lab.hosts["pool-3"]
    with pytest.raises(PL.PoolError):       # pool-1 and pool-2 are alice's
        a.claim(lab, "bob", 1)
    assert "pool-3" not in a.read()


def _claim_one(path, who, out):
    lab = pool_lab()
    try:
        out.put((who, PL.Assignments(path).claim(lab, "alice" if who % 2 else "bob", 1)[0]))
    except PL.PoolError:
        out.put((who, None))


def test_concurrent_claims_never_give_one_vm_twice(tmp_path):
    """Many claims at once, from separate processes (the secretary's turns, the console):
    each VM goes to exactly one of them, and the rest are told none is free."""
    path = str(tmp_path / "pool.json")
    ctx = multiprocessing.get_context("fork")
    out = ctx.Queue()
    procs = [ctx.Process(target=_claim_one, args=(path, i, out)) for i in range(12)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(20)
    got = [out.get(timeout=5) for _ in procs]
    taken = [h for _, h in got if h]
    assert sorted(taken) == ["pool-1", "pool-2", "pool-3"]     # each once, all given
    assert len(PL.Assignments(path).read()) == 3


def test_leases_follow_the_assignments(tmp_path):
    lab = pool_lab(("pool-1", "pool-2"))
    held = {"pool-1": {"member": "bob"}}
    assert PL.desired_leases(lab, held) == {"pool-1-alice": False, "pool-1-bob": True,
                                            "pool-2-alice": False, "pool-2-bob": False}
    snap = {"agents": {"pool-1-alice": {"up": True, "pool": {"active": True}},
                       "pool-1-bob": {"up": True, "pool": {"active": False}},
                       "pool-2-alice": {"up": False},
                       "pool-2-bob": {"up": True, "pool": {"active": False}}}}
    assert sorted(PL.mismatches(lab, held, snap)) == [("pool-1-alice", False),
                                                      ("pool-1-bob", True)]


def test_the_table_and_its_words():
    lab = pool_lab(("pool-1", "pool-2"))
    rows = PL.table(lab, {"pool-1": {"member": "bob", "since": "2026-11-30T10:00:00+00:00"}},
                    {"pool-1": "RUNNING", "pool-2": "STOPPED"})
    assert rows[0]["worker"] == "pool-1-bob" and rows[1]["member"] is None
    text = PL.describe(rows, "alice")
    assert "1 of 2 free" in text
    assert "pool-1 (pool h100, running): Bob's" in text and "pool-2-" not in text.split("\n")[2]
    assert "yours" in PL.describe(rows, "bob")
    assert "you have no worker there" in PL.describe(rows, "carol")


# ── the worker's lease ───────────────────────────────────────────────────────

def test_a_worker_on_a_shared_vm_takes_tasks_only_with_the_lease(tmp_path):
    store = T.TaskStore(tmp_path / "tasks")
    lease = Lease(str(tmp_path / "lease.json"), host="pool-1", boot=lambda: "boot-1")
    access = Access({TOK_A: Caller("mgr-alice", "alice"),
                     TOK_B: Caller("secretary", "alice", readonly=True)},
                    allowed_humans={"alice"})
    import uvicorn

    from agentic_lab.worker.server import build_mcp, http_app
    from test_worker import _free_port

    async def scenario(url):
        err, msg = await _call(url, TOK_A, "submit_task", {"instruction": "a",
                                                          "requester": "alice"})
        assert err and "shared VM (pool-1)" in msg and "shared_vms with action claim" in msg
        err, msg = await _call(url, TOK_A, "pool_lease", {"active": True})
        assert err and "only the secretary" in msg
        err, h = await _call(url, TOK_B, "pool_lease", {"active": True})
        assert not err and h["pool"] == {"host": "pool-1", "active": True}
        err, _ = await _call(url, TOK_A, "submit_task", {"instruction": "b",
                                                        "requester": "alice"})
        assert not err
        err, h = await _call(url, TOK_B, "pool_lease", {"active": False})
        assert not err and h["tasks"] == {"queued": 1} and h["pool"]["active"] is False
        err, msg = await _call(url, TOK_A, "submit_task", {"instruction": "c",
                                                          "requester": "alice"})
        assert err and "isn't assigned" in msg

    async def run():
        server = build_mcp("pool-1-alice", store, access, guardrails=lambda: {}, lease=lease)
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
    assert [t.instruction for t in store.all()] == ["b"]


def test_a_lease_does_not_outlive_a_boot(tmp_path):
    boot = {"id": "boot-1"}
    lease = Lease(str(tmp_path / "lease.json"), boot=lambda: boot["id"])
    assert not lease.active                 # never given
    lease.set(True)
    assert lease.active
    boot["id"] = "boot-2"                   # the VM was stopped: back in the pool
    assert not lease.active
    (tmp_path / "lease.json").write_text("{not json")
    assert not lease.active


def test_a_worker_off_a_shared_vm_has_no_lease(tmp_path):
    store = T.TaskStore(tmp_path)
    access = Access({TOK_B: Caller("secretary", "alice", readonly=True)})

    async def scenario(url):
        err, msg = await _call(url, TOK_B, "pool_lease", {"active": True})
        assert err and "isn't on a shared VM" in msg
        err, h = await _call(url, TOK_B, "health_check", {})
        assert not err and "pool" not in h

    asyncio.run(_with_server(store, access, scenario))


# ── the secretary ────────────────────────────────────────────────────────────

class FakeWorkers:
    """Records lease calls; `busy`: worker -> its queue counts."""

    def __init__(self, busy=None):
        self.busy, self.calls = busy or {}, []

    async def call(self, w, tool, args=None, retries=None, connect_timeout=None):
        self.calls.append((w, tool, (args or {}).get("active")))
        return {"tasks": self.busy.get(w, {}), "runs": [], "gpus": [], "gpu_processes": [],
                "pool": {"active": (args or {}).get("active")}}


def secretary(tmp_path, monkeypatch, power=None, busy=None):
    lab = pool_lab()
    done = []

    async def record(lab_, host, what="off"):
        done.append((what, host))
    monkeypatch.setattr(P, "stop", record)
    monkeypatch.setattr(P, "start", lambda lab_, host: record(lab_, host, "on"))
    sec = Secretary.__new__(Secretary)
    sec.lab, sec.slack, sec.events, sec.via = lab, None, None, "in Slack"
    sec.workers = FakeWorkers(busy)
    sec.pool = PL.Assignments(str(tmp_path / "pool.json"))
    power = power or {"pool-1": "STOPPED", "pool-2": "STOPPED", "pool-3": "STOPPED"}
    sec.latest = {"state": {"agents": {}, "hosts": {h: {"state": s} for h, s in power.items()}}}
    told = []

    async def changed():
        told.append(sec.pool.read())
    sec.on_pool_change = changed

    async def quiet(text):
        return True
    sec.announce = quiet
    return sec, done, told


def ask(sec, action, who, **kw):
    member = kw.pop("member", None) or who
    return asyncio.run(sec.shared_vms(action, member, asked_by=who, **kw))


def test_power_on_two_shared_vms_for_me(tmp_path, monkeypatch):
    sec, done, told = secretary(tmp_path, monkeypatch)
    r = ask(sec, "claim", "bob", count=2)
    assert "Gave Bob 2 shared VM(s)" in r and "worker pool-1-bob" in r
    assert done == [("on", "pool-1"), ("on", "pool-2")]
    assert set(sec.pool.of("bob")) == {"pool-1", "pool-2"} and told


def test_a_running_free_vm_is_handed_over_at_once(tmp_path, monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch, power={"pool-1": "STOPPED",
                                                           "pool-2": "RUNNING",
                                                           "pool-3": "STOPPED"})
    r = ask(sec, "claim", "alice")
    assert "pool-2: ready now" in r and done == []
    # the other member's worker loses the lease before alice's gets it
    assert sec.workers.calls == [("pool-2-bob", "pool_lease", False),
                                 ("pool-2-alice", "pool_lease", True)]


def test_a_vm_that_fails_to_start_is_not_kept(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)

    async def broken(lab_, host):
        raise P.PowerError("quota")
    monkeypatch.setattr(P, "start", broken)
    r = ask(sec, "claim", "alice")
    assert "couldn't: quota; not given" in r
    assert sec.pool.read() == {}


def test_members_act_for_themselves_admins_for_anyone(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    assert ask(sec, "claim", "bob", member="alice").startswith("refused")
    assert "Gave Bob" in ask(sec, "claim", "alice", member="bob")      # alice is an admin
    assert ask(sec, "claim", "carol").startswith("couldn't: Carol has no worker")


def test_release_stops_an_idle_vm_and_refuses_a_busy_one_unless_forced(tmp_path, monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch, busy={"pool-1-bob": {"running": 1}},
                             power={"pool-1": "RUNNING", "pool-2": "RUNNING",
                                    "pool-3": "STOPPED"})
    ask(sec, "claim", "bob", count=2)
    r = ask(sec, "release", "bob", host="pool-1")
    assert "kept: it's busy (pool-1-bob has 1 running)" in r and "force" in r
    assert "pool-1" in sec.pool.of("bob") and done == []
    assert sec.workers.calls[-1] == ("pool-1-bob", "pool_lease", True)   # given back
    r = ask(sec, "release", "bob", host="pool-2")
    assert "pool-2: released" in r and done == [("off", "pool-2")]
    r = ask(sec, "release", "bob", host="pool-1", force=True)
    assert "pool-1: released" in r and done[-1] == ("off", "pool-1")
    assert sec.pool.of("bob") == []
    assert ask(sec, "release", "bob") == "Bob has no shared VM."


def test_a_running_vm_whose_worker_cannot_be_reached_is_kept_unless_forced(tmp_path,
                                                                         monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch, power={"pool-1": "RUNNING"})
    ask(sec, "claim", "bob")

    async def down(w, tool, args=None, retries=None, connect_timeout=None):
        raise RuntimeError("unreachable")
    sec.workers.call = down
    r = ask(sec, "release", "bob")
    assert "kept: I couldn't reach pool-1-bob" in r and sec.pool.of("bob") == ["pool-1"]
    assert "released" in ask(sec, "release", "bob", force=True)
    assert done == [("off", "pool-1")] and sec.pool.read() == {}


def test_a_vm_still_starting_is_released_without_asking(tmp_path, monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch, power={"pool-1": "STARTING"})
    ask(sec, "claim", "bob")

    async def down(w, tool, args=None, retries=None, connect_timeout=None):
        raise RuntimeError("unreachable")
    sec.workers.call = down
    assert "pool-1: released" in ask(sec, "release", "bob")
    assert done == [("off", "pool-1")]


def test_a_stopped_vm_goes_back_to_the_pool(tmp_path, monkeypatch):
    sec, done, told = secretary(tmp_path, monkeypatch)
    ask(sec, "claim", "bob")
    r = asyncio.run(sec.power("pool-1", "off", "idle for 30 min"))      # the idle stop
    assert "back in the pool" in r and sec.pool.read() == {}
    assert told[-1] == {}


def test_power_rules_for_shared_vms(tmp_path, monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch)
    r = asyncio.run(sec.power("pool-1", "on", "asked", asked_by="bob"))
    assert r.startswith("refused") and "shared_vms claim" in r
    ask(sec, "claim", "bob")
    r = asyncio.run(sec.power("pool-1", "off", "asked", asked_by="carol"))
    assert r.startswith("refused") and "Bob's now" in r
    r = asyncio.run(sec.power("pool-1", "off", "asked", asked_by="bob"))
    assert "powering off" in r and sec.pool.read() == {}


def test_status_for_anyone(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    ask(sec, "claim", "bob")
    r = ask(sec, "status", "carol")
    assert "2 of 3 free" in r and "Bob's" in r


def test_the_secretary_tool_and_layout(tmp_path, monkeypatch):
    from agentic_lab.secretary import brain
    assert "shared_vms" in brain.TOOL_NAMES
    assert "shared_vms" in brain.system_prompt("Iris", "lab")
    assert "a shared VM of pool h100" in P.layout(pool_lab())


# ── the managers ─────────────────────────────────────────────────────────────

def test_a_manager_keeps_what_the_secretary_says_and_shows_it():
    lab = pool_lab(("pool-1", "pool-2"))
    pool = {}
    client = TestClient(MS.app("tok-" + "x" * 32, usage=None, events=None, pool=pool))
    rows = PL.table(lab, {"pool-1": {"member": "bob", "since": "t"}}, {"pool-1": "RUNNING"})
    assert client.post("/v1/pool", json={"at": "now", "rows": rows}).status_code == 401
    r = client.post("/v1/pool", json={"at": "now", "rows": rows},
                    headers={"Authorization": "Bearer tok-" + "x" * 32})
    assert r.status_code == 200 and pool["rows"] == rows
    r = client.post("/v1/pool", json={"rows": "no"},
                    headers={"Authorization": "Bearer tok-" + "x" * 32})
    assert r.status_code == 400

    m = Manager.__new__(Manager)
    m.lab, m.pool = lab, pool
    text = m.shared_vms("alice")
    assert "1 of 2 free" in text and "shared_vms claim" in text
    m.pool = {}
    assert "hasn't said yet" in m.shared_vms("alice")


def test_list_workers_marks_workers_on_shared_vms():
    lab = pool_lab(("pool-1", "pool-2"))

    class W:
        def known(self):
            return ["pool-1-bob", "pool-2-bob", "worker-b"]

        async def call(self, w, tool, args=None, retries=1, connect_timeout=None):
            return {"tasks": {}, "gpu": None}

    m = Manager.__new__(Manager)
    m.lab, m.workers = lab, W()
    m.pool = {"rows": PL.table(lab, {"pool-1": {"member": "bob"},
                                     "pool-2": {"member": "alice"}})}
    out = {o["worker"]: o for o in asyncio.run(m.describe_workers())}
    assert out["pool-1-bob"]["shared_vm"]["usable"] is True
    assert out["pool-2-bob"]["shared_vm"]["usable"] is False
    assert out["pool-2-bob"]["shared_vm"]["holder"] == "Alice"
    assert "shared_vm" not in out["worker-b"]


def test_the_manager_tool_and_prompt():
    from agentic_lab.manager import brain, tools
    assert "shared_vms" in tools.TOOL_NAMES
    assert "shared_vms" in brain.system_prompt("Flash", "lab")


# ── the monitoring page ──────────────────────────────────────────────────────

def test_the_monitoring_page_shows_the_shared_vms():
    from agentic_lab.secretary import visibility as V
    from agentic_lab.secretary import web
    lab = pool_lab(("pool-1", "pool-2"))
    rows = PL.table(lab, {"pool-1": {"member": "bob", "since": "2026-11-30T10:00:00+00:00"}},
                    {"pool-1": "RUNNING", "pool-2": "STOPPED"})
    state = {"lab": "lab", "at": "2026-11-30T10:05:00+00:00", "agents": {}, "hosts": {},
             "accounts": {}, "approvals": {"pending": [], "grants": {}},
             "pools": rows}
    html = web.render(state)
    assert "Shared VMs" in html and "1 of 2 free" in html
    assert "<b>Bob</b>" in html and "/logs/pool-1-bob" in html and ">free<" in html
    assert "Shared VMs" not in web.render({**state, "pools": []})
    # an anonymous viewer (an unknown device, an agent) sees no names, so no table at all
    assert "pools" not in V.shape(state, lab, None)


def test_the_home_tab_shows_the_shared_vms():
    from agentic_lab.secretary import home
    lab = pool_lab(("pool-1", "pool-2"))
    rows = PL.table(lab, {"pool-1": {"member": "bob"}}, {"pool-1": "RUNNING"})
    state = {"lab": "lab", "at": "2026-11-30T10:05:00+00:00", "agents": {}, "hosts": {},
             "accounts": {}, "approvals": {}, "pools": rows}
    text = str(home.view(state, "bob", "http://x/"))
    assert "Shared VMs* (1 of 2 free" in text and "pool-1  ·  running  ·  *yours*" in text
    assert "pool-1  ·  running  ·  Bob" in str(home.view(state, "alice", "http://x/"))


# ── pools: workers described once ─────────────────────────────────────────────

POOLS_YAML = """
pools:
  h100:
    members: [alice, bob]
    github: {bob: bob-bot}
    grants:
      - {domain: pypi.org}
hosts:
  pool-1: {kind: cloud, provider: nebius, instance: p1, idle_stop_min: 30, pool: h100}
  pool-2: {kind: cloud, provider: nebius, instance: p2, idle_stop_min: 30, pool: h100}
"""


def short_lab(tmp_path, extra=""):
    """The minimal lab plus bob, and a pool described in a `pools:` section."""
    import yaml
    data = yaml.safe_load(EXAMPLE.read_text())
    add = yaml.safe_load(POOLS_YAML + extra)
    data["humans"]["bob"] = {"name": "Bob", "slack_user": "U-BOB"}
    data["hosts"].update(add.pop("hosts"))
    data["agents"].update(add.pop("agents", {}) or {})
    data.update(add)
    data["github"]["accounts"]["bob-bot"] = {"app_id": 1}
    p = tmp_path / "lab.yaml"
    p.write_text(yaml.safe_dump(data, sort_keys=False))
    return registry.load(str(p))


def test_a_pool_makes_a_worker_per_member_on_each_of_its_vms(tmp_path):
    lab = short_lab(tmp_path)
    made = {a: x for a, x in lab.agents.items() if x.get("host", "").startswith("pool-")}
    assert sorted(made) == ["pool-1-alice", "pool-1-bob", "pool-2-alice", "pool-2-bob"]
    a, b = lab.agents["pool-2-alice"], lab.agents["pool-2-bob"]
    assert (a["role"], a["human"], a["access"], a.get("port")) == ("worker", "alice",
                                                                    "dedicated", None)
    assert b.get("port") == 8780
    assert a["github"] == "flash-bot"           # alice's manager's identity
    assert b["github"] == "bob-bot"             # the pool says so for bob
    assert a["grants"] == [{"domain": "pypi.org"}]
    assert lab.address("pool-1-bob") == ("pool-1.example.ts.net", 8780)
    assert lab.pool_worker("pool-1", "bob") == "pool-1-bob"
    assert set(lab.generated) == set(made)
    assert [str(i) for i in registry.check(lab) if i.level == "error"] == []


def test_what_a_pools_section_may_not_say(tmp_path):
    lab = short_lab(tmp_path, """
agents:
  pool-1-alice: {role: worker, human: alice, host: pool-1}
""")
    errs = [str(i) for i in registry.check(lab) if i.level == "error"]
    assert any("also made by pool h100" in e for e in errs), errs

    lab = short_lab(tmp_path)
    lab.data["pools"]["h100"]["members"].append("zed")
    lab.data["pools"]["h100"]["grants"].append({"domain": "https://x"})
    lab.data["pools"]["h100"]["github"]["carol"] = "x"
    errs = [str(i) for i in registry.check(lab) if i.level == "error"]
    assert any("member 'zed' is not in humans" in e for e in errs)
    assert any("pools.h100.grants[1]" in e for e in errs)
    assert any("'carol' isn't one of the pool's members" in e for e in errs)


def test_a_pool_without_hosts_is_said(tmp_path):
    lab = short_lab(tmp_path)
    for h in ("pool-1", "pool-2"):
        lab.hosts[h]["pool"] = "other"
    assert any("no host is in this pool" in str(i) for i in registry.check(lab))


def test_switched_out_workers_are_not_listed_as_idle():
    from agentic_lab.secretary import home, web
    lab = pool_lab(("pool-1", "pool-2"))
    rows = PL.table(lab, {"pool-1": {"member": "bob"}}, {"pool-1": "RUNNING",
                                                         "pool-2": "STOPPED"})
    up = {"up": True, "role": "worker", "queue": {}}
    agents = {"pool-1-alice": {**up, "name": "pool-1-alice", "host": "pool-1"},
              "pool-1-bob": {**up, "name": "pool-1-bob", "host": "pool-1"},
              "pool-2-alice": {"role": "worker", "name": "pool-2-alice", "host": "pool-2",
                               "queue": {"done": 3, "failed": 1, "cancelled": 1}},  # past
              "pool-2-bob": {"role": "worker", "name": "pool-2-bob", "host": "pool-2",
                             "queue": {"queued": 1}},    # something in flight: still shown
              "worker-b": {**up, "name": "worker-b", "host": "gpu-b"}}
    state = {"lab": "lab", "at": "2026-11-30T10:05:00+00:00", "agents": agents,
             "hosts": {}, "accounts": {}, "approvals": {"pending": [], "grants": {}},
             "pools": rows}
    assert PL.switched_out(state) == {"pool-1-alice", "pool-2-alice"}
    text = str(home.view(state, "bob", "http://x/"))
    assert "pool-1-bob" in text and "worker-b" in text and "pool-2-bob" in text
    assert "*pool-1-alice*" not in text and "*pool-2-alice*" not in text
    html = web.render(state)
    assert "id='w-pool-1-alice'" not in html and "id='w-pool-1-bob'" in html
    assert "1 other member' worker here, switched out" not in html     # grammar
    assert "1 other member's worker here, switched out" in html


def test_a_vm_whose_run_just_ended_is_released(tmp_path, monkeypatch):
    """Seen live, often: a manager released a shared VM right after its task finished and
    was refused, "GPU was 100% busy in the last 5 readings": the idle stop's look back
    (75 s) still showed the run. A release goes by what's there now."""
    sec, done, _ = secretary(tmp_path, monkeypatch,
                             power={"pool-1": "RUNNING", "pool-2": "RUNNING",
                                    "pool-3": "STOPPED"})
    ask(sec, "claim", "bob", count=2)
    assert sorted(sec.pool.of("bob")) == ["pool-1", "pool-2"]
    sec.latest["state"]["agents"] = {"pool-1-bob": {"gpu_recent_max": 100,
                                                    "gpu_readings": 5}}
    assert "pool-1: released" in ask(sec, "release", "bob", host="pool-1")
    # the GPU in use this moment, or a process on it: still kept
    calls = sec.workers.call

    async def hot(w, tool, args=None, retries=None, connect_timeout=None):
        r = await calls(w, tool, args)
        return {**r, "gpus": [{"util": 87}]}
    sec.workers.call = hot
    r = ask(sec, "release", "bob", host="pool-2")
    assert "kept: it's busy (GPU 87% busy)" in r and done == [("off", "pool-1")]


def test_a_claim_right_after_a_release_doesnt_take_the_vm_shutting_down(tmp_path, monkeypatch):
    """2026-12-28: released, claimed again 5 s later: the snapshot still said RUNNING, the
    same VM was given back, and nothing powered it on again."""
    sec, done, _ = secretary(tmp_path, monkeypatch, power={"pool-1": "RUNNING",
                                                           "pool-2": "STOPPED",
                                                           "pool-3": "STOPPED"})
    ask(sec, "claim", "bob")
    assert sec.pool.of("bob") == ["pool-1"]
    assert "released" in ask(sec, "release", "bob") and done == [("off", "pool-1")]
    r = ask(sec, "claim", "bob")                    # the snapshot still says RUNNING
    assert sec.pool.of("bob") == ["pool-2"] and done[-1] == ("on", "pool-2")
    assert "pool-1" not in r
    # with nothing else free, it says why and when to try again
    sec2, _, _ = secretary(tmp_path / "b", monkeypatch, power={"pool-1": "RUNNING"})
    sec2.lab = pool_lab(hosts=("pool-1",))
    ask(sec2, "claim", "bob")
    ask(sec2, "release", "bob")
    r = ask(sec2, "claim", "bob")
    assert r.startswith("couldn't") and "pool-1 still shutting down" in r
    # once it's down (the snapshot says so), it's given and powered on as usual
    sec2.latest["state"]["hosts"]["pool-1"] = {"state": "STOPPED"}
    assert "powering on" in ask(sec2, "claim", "bob")


def test_a_full_vm_is_given_only_when_no_other_is_free(tmp_path, monkeypatch):
    from agentic_lab.secretary import disks as DK
    GB = 10**9
    sec, done, _ = secretary(tmp_path, monkeypatch)
    sec.disk_seen = DK.Seen(str(tmp_path / "seen.json"))
    row = {"host": "pool-1", "pct": 100.0, "at": "2026-12-28T09:40:00+00:00",
           "used": 371 * GB, "total": 371 * GB,
           "by": [{"name": "Eugene", "bytes": 274 * GB}, {"name": "Anatoly", "bytes": 61 * GB}]}
    sec.disk_seen.update([row])
    # kept while the machine is off
    assert DK.Seen(str(tmp_path / "seen.json")).full() == sec.disk_seen.full()
    assert set(sec.disk_seen.full()) == {"pool-1"}
    ask(sec, "claim", "bob")
    assert sec.pool.of("bob") == ["pool-2"]                         # pool-1 skipped
    r = ask(sec, "claim", "bob", count=2)                           # only pool-1, pool-3 left
    assert set(sec.pool.of("bob")) == {"pool-1", "pool-2", "pool-3"}
    assert ":warning: pool-1: its disk was 100% full" in r and "Eugene 274 GB" in r
    assert "clean up" in r
