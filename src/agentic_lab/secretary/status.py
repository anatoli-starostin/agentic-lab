"""The lab's state, as the secretary sees it: collected from every agent, every few seconds.

Workers are asked over MCP with the secretary's read-only tokens; the broker for pending
approvals and grants; systemd for the services on this host. Usage is aggregated per
account (each member's Claude seat): the seat's limit windows are shared by all its
agents, so the freshest reading wins, and every number keeps when and from which agent it
came.
"""
import asyncio
import datetime as dt
import subprocess

import httpx2

from .. import disk as _disk
from ..manager.workers import WorkerError, Workers


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _unit_state(unit):
    try:
        r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True,
                           timeout=5)
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


async def broker_overview(url, token):
    try:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                      timeout=10) as c:
            r = await c.get(f"{url.rstrip('/')}/v1/overview")
            r.raise_for_status()
            return r.json()
    except (httpx2.HTTPError, ValueError) as e:
        return {"error": str(e)}


async def manager_status(lab, manager, token, hours=0, now=False, connect_timeout=None):
    """A manager's /v1/status (usage, and events for the last `hours`; with `now`, what
    it's doing right now). `connect_timeout`: how long its machine may take to answer at
    all (default: the whole timeout)."""
    name, port = lab.address(manager)
    timeout = httpx2.Timeout(10, connect=connect_timeout or 10)
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                  timeout=timeout) as c:
        r = await c.get(f"http://{name}:{port}/v1/status",
                        params={"hours": hours, **({"now": 1} if now else {})})
        r.raise_for_status()
        return r.json()


async def check_seat(lab, human, workers: Workers, managers, own=None, up=()):
    """Have one agent on `human`'s seat read the seat's limits now: the secretary itself
    (`own`: (its id, async check)), else a manager, else a worker; those the last snapshot
    saw `up` first, and a machine that doesn't answer within CONNECT_S is skipped as off
    (a member's stopped machines used to hold the button for a minute or more). Returns
    the agent asked."""
    errors = []
    up = set(up or ())
    mine = [aid for aid, a in lab.agents.items() if a.get("human") == human]
    mine.sort(key=lambda aid: (not (own is not None and aid == own[0]), aid not in up))
    for aid in mine:
        a = lab.agents[aid]
        try:
            if own is not None and aid == own[0]:
                await own[1]()
            elif a.get("role") == "manager" and aid in managers:
                name, port = lab.address(aid)
                async with httpx2.AsyncClient(
                        timeout=httpx2.Timeout(40, connect=CONNECT_S),
                        headers={"Authorization": f"Bearer {managers[aid]}"}) as c:
                    r = await c.post(f"http://{name}:{port}/v1/usage/check")
                    if r.status_code != 200:
                        raise ValueError((r.json() or {}).get("error") or r.status_code)
            elif a.get("role") == "worker" and aid in workers.known():
                await workers.call(aid, "check_usage", retries=0, connect_timeout=CONNECT_S)
            else:
                continue
            return aid
        except Exception as e:
            errors.append(f"{lab.display_name(aid)}: {e}")
    raise RuntimeError("; ".join(errors) or "no running agent on this seat to ask")


RECENT = 10                 # a worker's latest tasks on the dashboard
CONNECT_S = 5               # a machine that hasn't answered by then is off (not a slow reply)


def task_summary(t):
    """A task as the dashboard shows it: what it is, its state and timing, and (for its
    member and admins only: visibility.TASK_PUBLIC keeps the rest from others) why it waits
    or failed and its latest progress line."""
    w = t.get("waiting") or {}
    last = (t.get("progress") or [{}])[-1] or {}
    return {**{k: t.get(k) for k in ("id", "state", "requester", "manager", "created",
                                      "started", "finished", "instruction")},
            "waiting": {k: w.get(k) for k in ("note", "since", "wake_at", "runs") if w.get(k)}
            or None,
            "error": (t.get("error") or "")[:300] or None,
            "last_progress": (last.get("message") or "")[:300] or None,
            "last_progress_at": last.get("at")}

async def collect(lab, workers: Workers, broker=None, local_units=None, managers=None,
                  own=None):
    """One snapshot of the lab. `managers`: {manager-id: the secretary's token there};
    `own`: (secretary id, its UsageLog), since the secretary counts too."""
    """One snapshot of the lab (a dict, ready for JSON and the web page)."""
    agents = {}
    for aid, a in lab.agents.items():
        agents[aid] = {"id": aid, "name": lab.display_name(aid), "role": a.get("role"),
                       "human": a.get("human"), "host": a.get("host"),
                       "access": a.get("access")}
    if own is not None:
        sec_id, own_usage = own
        agents[sec_id].update(up=True, usage=own_usage.load(), disk=_disk.read())
    async def one_manager(m, token):
        try:
            st = await manager_status(lab, m, token, connect_timeout=CONNECT_S)
            agents[m].update(up=True, usage=st.get("usage"), github=st.get("github") or {},
                             applied=st.get("applied"), activity=st.get("activity"),
                             model=st.get("model"), disk=st.get("disk"))
        except (httpx2.HTTPError, ValueError) as e:
            agents[m].update(up=False, error=str(e))

    async def one_worker(w):
        try:
            h = await workers.call(w, "health_check", retries=0, connect_timeout=CONNECT_S)
            tasks = await workers.call(w, "list_tasks", retries=0, connect_timeout=CONNECT_S)
            agents[w].update(up=True, gpu=h.get("gpu"), gpus=h.get("gpus"),
                             gpu_processes=h.get("gpu_processes"), queue=h.get("tasks"),
                             keep_awake=h.get("keep_awake"), runs=h.get("runs"),
                             github=h.get("github") or {}, applied=h.get("applied"),
                             activity=h.get("activity"), pool=h.get("pool"),
                             usage=h.get("usage"), disk_free_gb=h.get("disk_free_gb"),
                             disk=h.get("disk"),
                             model=h.get("model"),
                             recent=[task_summary(t) for t in (tasks or [])[-RECENT:]][::-1])
        except WorkerError as e:
            agents[w].update(up=False, error=str(e))

    # all at once: a stopped machine costs one connect timeout, not one per machine in a row
    # (with most machines off, rounds took minutes, and so did noticing a machine that's back)
    await asyncio.gather(*(one_manager(m, t) for m, t in (managers or {}).items()),
                         *(one_worker(w) for w in workers.known()))
    for aid, unit in (local_units or {}).items():
        agents.setdefault(aid, {})["service"] = await asyncio.to_thread(_unit_state, unit)

    accounts = {}
    for hid, h in lab.humans.items():
        mine = [aid for aid, a in agents.items() if a.get("human") == hid]
        limits, tokens_today, today = {}, {}, dt.date.today().isoformat()
        measured = {}               # kind -> (the freshest reading with a percentage, when)
        for aid in mine:
            u = agents[aid].get("usage") or {}
            for kind, lim in (u.get("limits") or {}).items():
                if kind not in limits or lim.get("observed_at", "") > limits[kind].get("observed_at", ""):
                    limits[kind] = {**lim, "from": aid}
                if lim.get("utilization") is not None:
                    pct_at = lim.get("utilization_at") or lim.get("observed_at", "")
                    best = measured.get(kind)
                    if best is None or pct_at > best[1]:
                        measured[kind] = (lim, pct_at)
            for model, t in ((u.get("days") or {}).get(today) or {}).items():
                acc = tokens_today.setdefault(aid, {"new": 0, "cached": 0})
                acc["cached"] += t.get("cacheReadInputTokens", 0)
                acc["new"] += (t.get("inputTokens", 0) + t.get("outputTokens", 0)
                               + t.get("cacheCreationInputTokens", 0))
        for kind, lim in limits.items():
            m = measured.get(kind)
            if (lim.get("utilization") is None and m
                    and m[0].get("resets_at") == lim.get("resets_at")):
                lim.update(utilization=m[0]["utilization"], utilization_at=m[1])
        accounts[hid] = {"name": (h or {}).get("name") or hid, "agents": mine,
                         "limits": limits, "tokens_today": tokens_today}

    approvals = await broker_overview(*broker) if broker else {"error": "no broker configured"}
    return {"lab": lab.name, "at": _now(), "agents": agents, "accounts": accounts,
            "approvals": approvals, "applied": _applied()}


def keep_readings(state, prev, now=None):
    """A seat's limit readings come from its agents that are up; when none is (machines
    off), its last ones are kept from the previous snapshot, with their own as-of times and
    marked `kept`, instead of the seat showing nothing. A window that has reset since is
    dropped: its old percentage says nothing any more."""
    now = now or dt.datetime.now(dt.timezone.utc)
    old = (prev or {}).get("accounts") or {}
    for hid, acc in ((state or {}).get("accounts") or {}).items():
        for kind, lim in ((old.get(hid) or {}).get("limits") or {}).items():
            if kind in acc["limits"]:
                continue
            try:
                resets = dt.datetime.fromisoformat(lim.get("resets_at"))
            except (TypeError, ValueError):
                resets = None
            if resets is not None and resets <= now:
                continue
            acc["limits"][kind] = {**lim, "kept": True}
    return state


def _applied(path="/etc/agentic-lab/applied.yaml"):
    """What this host runs: the config and framework commits of the last `lab apply`."""
    import yaml
    try:
        with open(path) as f:
            return yaml.safe_load(f) or {}
    except (OSError, ValueError):
        return {}
