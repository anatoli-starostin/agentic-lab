"""Power-on answers at once with an ETA and says when each machine is ready (#134)."""
import asyncio
import datetime as dt
import time
from types import SimpleNamespace

from starlette.testclient import TestClient

from agentic_lab.eventlog import EventLog
from agentic_lab.manager import status as MS
from agentic_lab.manager.followup import ready_prompt
from agentic_lab.manager.service import Manager
from agentic_lab.secretary import api as API
from agentic_lab.secretary import power as P
from agentic_lab.secretary import starts as ST

from test_shared_vms import pool_lab, secretary

AGO = lambda s: dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=s)  # noqa: E731


def with_starts(tmp_path, monkeypatch, **kw):
    sec, done, told = secretary(tmp_path, monkeypatch, **kw)
    sec.starts = ST.Starts(str(tmp_path / "starts.json"))
    sec.events = EventLog(str(tmp_path / "events"))
    said = []

    async def tell(target, text, member=None, ok=True):
        said.append((target, text, ok))
    sec.tell = tell
    announced = []

    async def announce(text):
        announced.append(text)
        return True
    sec.announce = announce
    return sec, done, said, announced


def state(up=(), lease=()):
    return {"agents": {a: {"up": True, **({"pool": {"active": True}} if a in lease else {})}
                       for a in up}}


# ── the cloud call ────────────────────────────────────────────────────────────

def test_a_nebius_start_does_not_wait(monkeypatch):
    lab = pool_lab()
    seen = []

    async def cli(*args, **kw):
        seen.append(args)
        return "{}"
    monkeypatch.setattr(P, "_cli", cli)
    monkeypatch.setattr(P, "powerable", lambda lab_, host: (True, ""))
    asyncio.run(P.start(lab, "pool-1"))
    assert seen == [("compute", "instance", "start", "--id", "pool-1", "--async")]


# ── ETA ───────────────────────────────────────────────────────────────────────

def test_the_eta_comes_from_past_starts():
    lab = pool_lab()
    lab.hosts["solo"] = {"kind": "cloud", "provider": "nebius", "instance": "s"}
    ev = lambda h, s: {"kind": "ready", "host": h, "seconds": s}  # noqa: E731
    assert ST.eta_s(lab, "pool-1", []) == ST.DEFAULT_ETA_S
    events = [ev("pool-2", 80), ev("pool-2", 100), ev("solo", 300)]
    assert ST.eta_s(lab, "pool-1", events) == 90         # its pool's
    assert ST.eta_s(lab, "solo", events) == 300          # its own
    events += [ev("pool-1", 60)] * 3 + [ev("pool-1", 600)] * 2
    assert ST.eta_s(lab, "pool-1", events) == 60         # the median of its last 5
    lab.hosts["other"] = {"kind": "cloud", "provider": "aws", "instance": "o"}
    assert ST.eta_s(lab, "other", [ev("solo", 200)]) == 200     # the lab's


def test_how_an_eta_and_a_duration_read():
    assert ST.say_eta(20) == "about 1 min" and ST.say_eta(60) == "about 1 min"
    assert ST.say_eta(87) == "about 1½ min" and ST.say_eta(121) == "about 2½ min"
    assert ST.took(87) == "1 min 27 s" and ST.took(42) == "42 s"


# ── when it's ready ──────────────────────────────────────────────────────────

def test_a_shared_vm_is_ready_when_its_holders_worker_holds_the_lease():
    lab = pool_lab()
    rec = {"since": AGO(60).isoformat(), "member": "bob"}
    both = ["pool-1-alice", "pool-1-bob"]
    assert ST.readiness(lab, "pool-1", rec, state(), "STARTING")[0] is None
    assert ST.readiness(lab, "pool-1", rec, state(both), "RUNNING")[0] is None   # no lease
    assert ST.readiness(lab, "pool-1", rec, state(both, ["pool-1-bob"]), "RUNNING")[0] == "ready"
    # another member's worker there being down doesn't hold it up
    assert ST.readiness(lab, "pool-1", rec, state(["pool-1-bob"], ["pool-1-bob"]),
                        "RUNNING")[0] == "ready"
    # still being caught up with a missed deploy: not yet
    assert ST.readiness(lab, "pool-1", rec, state(both, ["pool-1-bob"]), "RUNNING",
                        booting=True)[0] is None


def test_a_machine_without_agents_is_ready_when_running():
    lab = pool_lab()
    lab.hosts["bare"] = {"kind": "cloud", "provider": "nebius", "instance": "b"}
    rec = {"since": AGO(30).isoformat()}
    assert ST.readiness(lab, "bare", rec, state(), "STARTING")[0] is None
    assert ST.readiness(lab, "bare", rec, state(), "RUNNING")[0] == "ready"


def test_a_start_that_never_began_fails_after_the_grace_and_a_slow_one_times_out():
    lab = pool_lab()
    early = {"since": AGO(30).isoformat(), "member": "bob"}
    late = {"since": AGO(ST.GRACE_S + 5).isoformat(), "member": "bob"}
    assert ST.readiness(lab, "pool-1", early, state(), "STOPPED")[0] is None
    what, why = ST.readiness(lab, "pool-1", late, state(), "STOPPED")
    assert what == "failed" and "stopped" in why
    old = {"since": AGO(ST.TIMEOUT_S + 5).isoformat(), "member": "bob"}
    what, why = ST.readiness(lab, "pool-1", old, state(), "RUNNING")
    assert what == "timeout" and "not answering" in why


# ── the secretary ────────────────────────────────────────────────────────────

def test_power_on_answers_at_once_with_an_eta_and_watches(tmp_path, monkeypatch):
    sec, done, _, _ = with_starts(tmp_path, monkeypatch)
    here = {"kind": "slack", "channel": "D1", "thread_ts": None}
    r = asyncio.run(sec.power("pool-1", "on", "test", notify=here))
    assert r.startswith("pool-1: powering on, ready in about 2 min; I'll say here")
    assert sec.starts.pending()["pool-1"]["notify"] == [here]


def test_a_claim_starts_its_vms_at_the_same_time(tmp_path, monkeypatch):
    sec, done, _, _ = with_starts(tmp_path, monkeypatch)

    async def slow(lab_, host):
        await asyncio.sleep(0.5)
        done.append(("on", host))
    monkeypatch.setattr(P, "start", slow)
    here = {"kind": "slack", "channel": "D1", "thread_ts": None}
    t = time.monotonic()
    r = asyncio.run(sec.shared_vms("claim", "bob", count=3, asked_by="bob", notify=here))
    assert time.monotonic() - t < 1.2                    # three starts, not one after another
    assert "Gave Bob 3 shared VM(s)" in r and r.count("ready in about") == 3
    assert "I'll say here when each is ready" in r
    pending = sec.starts.pending()
    assert set(pending) == {"pool-1", "pool-2", "pool-3"}
    assert all(p["member"] == "bob" and p["notify"] == [here] for p in pending.values())


def test_ready_is_said_where_it_was_asked_and_teaches_the_eta(tmp_path, monkeypatch):
    sec, _, said, _ = with_starts(tmp_path, monkeypatch)
    here = {"kind": "slack", "channel": "D1", "thread_ts": None}
    sec.starts.watch("pool-1", here, "bob", now=AGO(87))
    sec.latest = {"state": state(["pool-1-alice", "pool-1-bob"], ["pool-1-bob"])}

    async def running(lab_, host):
        return "RUNNING"
    monkeypatch.setattr(P, "status", running)
    asyncio.run(sec.check_starts())
    (target, text, ok), = said
    assert target == here and ok and "pool-1 is ready: tasks go to worker pool-1-bob" in text
    assert "took 1 min 2" in text and sec.starts.pending() == {}
    assert sec.eta("pool-2") == "about 1½ min"           # the pool's own start, from now on


def test_a_failed_start_gives_the_shared_vm_back(tmp_path, monkeypatch):
    sec, _, said, announced = with_starts(tmp_path, monkeypatch)
    sec.pool.claim(sec.lab, "bob", 1)
    host = sec.pool.of("bob")[0]
    mgr = {"kind": "manager", "manager": "mgr-bob", "conv": "D9"}
    sec.starts.watch(host, mgr, "bob", now=AGO(ST.GRACE_S + 10))
    sec.latest = {"state": state()}

    async def stopped(lab_, h):
        return "STOPPED"
    monkeypatch.setattr(P, "status", stopped)
    asyncio.run(sec.check_starts())
    (target, text, ok), = said
    assert target == mgr and not ok and "didn't start" in text and "back in the pool" in text
    assert sec.pool.of("bob") == [] and announced


def test_nothing_is_said_before_it_is_ready(tmp_path, monkeypatch):
    sec, _, said, _ = with_starts(tmp_path, monkeypatch)
    sec.starts.watch("pool-1", {"kind": "slack", "channel": "D1"}, "bob", now=AGO(20))
    sec.latest = {"state": state()}

    async def starting(lab_, host):
        return "STARTING"
    monkeypatch.setattr(P, "status", starting)
    asyncio.run(sec.check_starts())
    assert said == [] and "pool-1" in sec.starts.pending()


def test_powering_off_ends_the_watch(tmp_path, monkeypatch):
    sec, _, _, _ = with_starts(tmp_path, monkeypatch)
    sec.starts.watch("pool-1", {"kind": "slack", "channel": "D1"}, "bob")
    asyncio.run(sec.power("pool-1", "off", "test"))
    assert sec.starts.pending() == {}


def test_slack_tags_the_member_in_a_channel_thread_not_in_a_dm(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    posted = []

    async def post(channel, thread_ts, text):
        posted.append((channel, text))
    sec.slack = SimpleNamespace(post=post)
    asyncio.run(sec.tell({"kind": "slack", "channel": "C1", "thread_ts": "1.2"}, "ready", "bob"))
    asyncio.run(sec.tell({"kind": "slack", "channel": "D1", "thread_ts": None}, "ready", "bob"))
    assert posted == [("C1", "<@U-BOB> ready"), ("D1", "ready")]


def test_the_api_passes_the_managers_conversation_on(tmp_path, monkeypatch):
    sec, _, _, _ = with_starts(tmp_path, monkeypatch)
    seen = {}

    async def power(host, action, why="", asked_by=None, notify=None):
        seen["notify"] = notify
        return "ok"
    sec.power = power
    c = TestClient(API.app(sec, {"mgr-bob": "tok"}))
    # a machine of bob's own (a shared VM is claimed instead, #138)
    c.post("/v1/power", json={"member": "bob", "host": "mgr-vm-01", "conv": "D9:"},
           headers={"Authorization": "Bearer tok"})
    assert seen["notify"] == {"kind": "manager", "manager": "mgr-bob", "conv": "D9:"}


# ── the manager ──────────────────────────────────────────────────────────────

def test_the_manager_gets_a_turn_when_its_machine_is_ready():
    got = []

    async def ready(conv, member, text, ok):
        got.append((conv, member, text, ok))
    app = MS.app("sec-tok", SimpleNamespace(load=dict), SimpleNamespace(read=lambda **k: []),
                 ready=ready)
    with TestClient(app) as c:
        assert c.post("/v1/ready", json={"conv": "D9:", "text": "x"}).status_code == 401
        r = c.post("/v1/ready", json={"conv": "D9:", "member": "bob", "text": "pool-1 is ready",
                                      "ok": True}, headers={"Authorization": "Bearer sec-tok"})
        assert r.status_code == 202
        for _ in range(50):
            if got:
                break
            time.sleep(0.02)
    assert got == [("D9:", "bob", "pool-1 is ready", True)]


def test_the_managers_ready_turn_goes_on_with_the_work():
    m = Manager.__new__(Manager)
    m.lab = pool_lab()
    conv = SimpleNamespace(key="D9:", channel="D9", thread_ts=None)
    m.state = SimpleNamespace(conversations={"D9:": conv})
    turns, posts = [], []

    async def turn(conv_, requester, private, prompt, dm_ts=None):
        turns.append((requester, private, prompt))
        return "Submitted it to pool-1-bob."

    async def post(conv_, text):
        posts.append(text)
    m._turn, m.post = turn, post
    asyncio.run(m.machine_ready("D9:", "bob", "pool-1 is ready", True))
    (who, private, prompt), = turns
    assert who == "bob" and private and "pool-1 is ready" in prompt and "submit" in prompt
    assert posts == ["Submitted it to pool-1-bob."]
    asyncio.run(m.machine_ready("nope", "bob", "x", True))       # unknown: nothing
    assert len(turns) == 1
    assert "Don't retry" in ready_prompt("didn't start", ok=False)
