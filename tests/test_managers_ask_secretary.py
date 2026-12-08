"""Managers ask the secretary for their member (#132): power the member's machines on or off,
claim or give back shared VMs, without the member switching to the secretary."""
import asyncio
from types import SimpleNamespace

import yaml
from starlette.testclient import TestClient

from agentic_lab import apply as A
from agentic_lab import registry
from agentic_lab.manager import tools as MT
from agentic_lab.manager.workers import WorkerError
from agentic_lab.secretary import api as API

from test_apply import SINGLE, fake_intake
from test_shared_vms import secretary

TOK = {"mgr-bob": "tok-bob", "pool-1-bob": "tok-worker"}
BOB = {"Authorization": "Bearer tok-bob"}


def client(sec, tokens=TOK):
    return TestClient(API.app(sec, tokens))


def recorder(sec):
    calls = []

    async def power(host, action, why="", asked_by=None, notify=None):
        calls.append((host, action, asked_by, why))
        return f"{host}: powering {action}"
    sec.power = power
    return calls


def test_only_a_managers_token_is_accepted(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    c = client(sec)
    body = {"member": "bob", "host": "pool-1"}
    assert c.post("/v1/power", json=body).status_code == 401
    assert c.post("/v1/power", json=body,
                  headers={"Authorization": "Bearer nope"}).status_code == 401
    # a worker's token in the file is still no manager's
    assert c.post("/v1/power", json=body,
                  headers={"Authorization": "Bearer tok-worker"}).status_code == 401


def test_a_dedicated_manager_acts_for_its_own_member_only(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    calls = recorder(sec)
    r = client(sec).post("/v1/power", json={"member": "alice", "host": "worker-vm-01"},
                         headers=BOB)
    assert r.status_code == 403 and calls == []
    r = client(sec).post("/v1/shared_vms", json={"member": "carol", "action": "claim"},
                         headers=BOB)
    assert r.status_code == 403


def test_a_shared_manager_acts_for_any_member(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    sec.lab.agents["mgr-bob"]["access"] = "shared"
    assert API.serves(sec.lab, "mgr-bob", "carol")
    assert not API.serves(sec.lab, "mgr-bob", "nobody")
    assert not API.serves(sec.lab, "pool-1-bob", "bob")     # not a manager


def test_power_on_goes_through_the_secretarys_own_rules(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    calls = recorder(sec)
    r = client(sec).post("/v1/power", json={"member": "bob", "worker": "mgr-bob"},
                         headers=BOB)
    assert r.status_code == 200 and r.json()["text"] == "mgr-vm-01: powering on"
    host, action, asked_by, why = calls[0]
    # the agent's host; as if bob asked (his rights decide), saying which manager
    assert (host, action, asked_by) == ("mgr-vm-01", "on", "bob") and "mgr-bob" in why


def test_the_real_rules_refuse_what_the_member_may_not(tmp_path, monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch)
    sec.admins = lambda: "Alice"
    r = client(sec).post("/v1/power", json={"member": "bob", "host": "pool-1"}, headers=BOB)
    # a shared VM is powered on by claiming it, never directly
    assert "shared_vms with action claim" in r.json()["text"] and done == []


def test_what_a_power_call_must_name(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    calls = recorder(sec)
    for bad in ({"member": "bob", "host": "pool-1", "action": "reboot"},
                {"member": "bob"}, {"member": "bob", "host": "no-such-host"}):
        assert client(sec).post("/v1/power", json=bad, headers=BOB).status_code == 400
    assert calls == []


def test_power_off_and_force_off_pass_through_as_the_members(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    calls = recorder(sec)
    for action in ("off", "force_off"):
        r = client(sec).post("/v1/power", json={"member": "bob", "host": "pool-1",
                                                "action": action}, headers=BOB)
        assert r.status_code == 200
    assert [(h, a, who) for h, a, who, _ in calls] == [("pool-1", "off", "bob"),
                                                         ("pool-1", "force_off", "bob")]


def test_the_real_rules_decide_who_powers_off(tmp_path, monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch, power={"pool-1": "RUNNING",
                                                           "pool-2": "STOPPED",
                                                           "pool-3": "STOPPED"})
    sec.admins = lambda: "Alice"
    sec.pool.claim(sec.lab, "alice", 1, power={"pool-1": "RUNNING"})
    r = client(sec).post("/v1/power", json={"member": "bob", "host": "pool-1",
                                            "action": "off"}, headers=BOB)
    # alice's shared VM now: bob's manager can't stop it
    assert "only its holder or an admin" in r.json()["text"] and done == []


def test_a_claim_through_the_manager_is_the_members_own(tmp_path, monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch)
    r = client(sec).post("/v1/shared_vms", json={"member": "bob", "action": "claim",
                                                 "count": 2}, headers=BOB)
    assert "Gave Bob 2 shared VM(s)" in r.json()["text"]
    assert done == [("on", "pool-1"), ("on", "pool-2")]
    assert set(sec.pool.of("bob")) == {"pool-1", "pool-2"}


def test_a_release_through_the_manager_is_never_forced(tmp_path, monkeypatch):
    sec, _, _ = secretary(tmp_path, monkeypatch)
    seen = {}

    async def shared_vms(action, member, count=1, pool=None, host=None, force=False,
                         asked_by=None, notify=None):
        seen.update(action=action, member=member, force=force, asked_by=asked_by)
        return "ok"
    sec.shared_vms = shared_vms
    r = client(sec).post("/v1/shared_vms", json={"member": "bob", "action": "release",
                                                 "force": True}, headers=BOB)
    assert r.json()["text"] == "ok"
    assert seen == {"action": "release", "member": "bob", "force": False, "asked_by": "bob"}
    assert client(sec).post("/v1/shared_vms", json={"member": "bob", "action": "delete"},
                            headers=BOB).status_code == 400


# ── the manager's side ────────────────────────────────────────────────────────

class FakeSecretary:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    async def power(self, member, action, host=None, worker=None, conv=None):
        self.calls.append(("power", member, action, host, worker))
        if self.fail:
            raise WorkerError(self.fail)
        return "powering on"

    async def shared_vms(self, member, action, count=None, pool=None, host=None, conv=None):
        self.calls.append(("shared_vms", member, action, count))
        return "Gave Bob 1 shared VM(s)"


def tools_for(secretary_client, guest=False):
    ctx = SimpleNamespace(requester="bob", guest=guest, secretary=secretary_client,
                          shared_vms=lambda member: f"table for {member}")
    captured = {}
    real = MT.create_sdk_mcp_server

    def grab(name, tools):
        captured.update({t.name: t.handler for t in tools})
        return real(name, tools=tools)
    MT.create_sdk_mcp_server = grab
    try:
        MT.build(ctx)
    finally:
        MT.create_sdk_mcp_server = real
    return captured


def run(handler, args):
    return asyncio.run(handler(args))


def test_the_manager_asks_for_the_member_it_talks_with():
    s = FakeSecretary()
    t = tools_for(s)
    r = run(t["power"], {"worker": "ds-h100-bob"})
    assert not r.get("is_error") and s.calls == [("power", "bob", "on", None, "ds-h100-bob")]
    run(t["power"], {"worker": "ds-h100-bob", "action": "off"})
    assert s.calls[-1] == ("power", "bob", "off", None, "ds-h100-bob")
    s.calls.pop()
    r = run(t["shared_vms"], {"action": "claim", "count": 1})
    assert "Gave Bob" in r["content"][0]["text"]
    assert s.calls[-1] == ("shared_vms", "bob", "claim", 1)
    # status is still the table the secretary pushed: no call
    assert run(t["shared_vms"], {})["content"][0]["text"] == "table for bob"
    assert len(s.calls) == 2


def test_no_asking_for_a_guest_or_without_a_secretary():
    s = FakeSecretary()
    for t in (tools_for(s, guest=True), tools_for(None)):
        assert run(t["power"], {"worker": "w"}).get("is_error")
        assert run(t["shared_vms"], {"action": "claim"}).get("is_error")
    assert s.calls == []


def test_a_refusal_reaches_the_manager_as_an_error():
    t = tools_for(FakeSecretary(fail="secretary: mgr-bob doesn't act for 'alice'"))
    r = run(t["power"], {"host": "x"})
    assert r.get("is_error") and "doesn't act for" in r["content"][0]["text"]


def test_the_secretary_client_reads_its_config():
    assert MT.SecretaryClient.from_config("") is None
    assert MT.SecretaryClient.from_config("url: http://s:8775\n") is None
    c = MT.SecretaryClient.from_config("url: http://s:8775/\ntoken: t\n")
    assert c.url == "http://s:8775" and c.headers == {"Authorization": "Bearer t"}


def test_apply_gives_both_sides_the_same_token(tmp_path):
    lab = registry.load(SINGLE)
    p = A.host_plan(lab, "dev-vm", A.Tokens(tmp_path), fake_intake({
        ("alice", "claude-token"): "sk-ant-x\n",
        ("service:mgr-alice", "slack-app"): "SLACK_BOT_TOKEN=a\n",
        ("service:broker", "slack-app"): "SLACK_BOT_TOKEN=b\n"}))
    f = p["files"]
    sec_side = yaml.safe_load(f["/home/lab-secretary/.config/agentic-lab/manager-api.yaml"][2])
    mgr_side = yaml.safe_load(f["/home/lab-mgr-alice/.config/agentic-lab/secretary.yaml"][2])
    assert set(sec_side) == {"mgr-alice"} and sec_side["mgr-alice"] == mgr_side["token"]
    assert mgr_side["url"].endswith(f":{API.API_PORT}")
    assert f["/home/lab-mgr-alice/.config/agentic-lab/secretary.yaml"][1] == "600"
    # its own token: not the monitoring one the secretary uses to reach it
    mon = yaml.safe_load(f["/home/lab-secretary/.config/agentic-lab/monitor.yaml"][2])
    assert mon["mgr-alice"] != mgr_side["token"]


def test_lab_check_keeps_the_api_port_for_the_secretary():
    lab = registry.load(SINGLE)
    sec_host = lab.agents["secretary"]["host"]
    mgr = next(a for a, x in lab.agents.items() if x.get("role") == "manager")
    lab.agents[mgr]["host"], lab.agents[mgr]["port"] = sec_host, API.API_PORT
    assert any("managers' API" in str(i) for i in registry.check(lab) if i.level == "error")


def test_an_admins_manager_still_claims_a_shared_vm(tmp_path, monkeypatch):
    sec, done, _ = secretary(tmp_path, monkeypatch)
    sec.lab.agents["mgr-bob"]["human"] = "alice"            # alice is an admin
    calls = recorder(sec)
    r = client(sec).post("/v1/power", json={"member": "alice", "host": "pool-1"},
                         headers=BOB)
    assert "Use shared_vms with action claim" in r.json()["text"] and calls == []
    # powering one off (giving it back) still goes through
    r = client(sec).post("/v1/power", json={"member": "alice", "host": "pool-1",
                                            "action": "off"}, headers=BOB)
    assert calls and calls[0][1] == "off"
