"""`lab worker serve`: the worker's system service (DESIGN.md §4.2, §10).

Started by a system unit as the agent's own Unix user (lab-<agent-id>). Reads its
configuration from lab.yaml and its secrets from files only that user can read:

    ~/.config/agentic-lab/manager-tokens.yaml   {manager-id: bearer token} for managers
    ~/.config/agentic-lab/claude-oauth-token    the seat token (`claude setup-token`)
    ~/.config/agentic-lab/broker.yaml           {url: ..., token: ...} for approvals

State (the task queue) lives in ~/.local/state/agentic-lab/tasks.
"""
import asyncio
import datetime as dt
import logging
import os

import uvicorn
import yaml

from .. import agent_notes as AN
from .. import github as GH
from ..registry import load as load_lab
from . import tasks as T
from .approver import BrokerApprover
from .runner import KEEP_FREE_GB, NoChannelApprover, SdkRunner
from .runs import RunStore
from ..policy.sandbox import cache_env
from .server import Access, Caller, build_mcp, http_app, run_tasks
from ..portal.client import PortalClient
from ..eventlog import EventLog
from ..live import Live
from .usage import UsageLog, probe_loop, probe_now

CONFIG = "~/.config/agentic-lab"
STATE = "~/.local/state/agentic-lab"

log = logging.getLogger("agentic_lab.worker")


def _read_secret(path):
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        return None
    if os.stat(path).st_mode & 0o077:
        raise SystemExit(f"{path} must be readable by its owner only (chmod 600)")
    with open(path) as f:
        return f.read().strip()


def access_for(lab, agent_id, tokens_text):
    """Bearer tokens -> callers, from manager-tokens.yaml, checked against lab.yaml."""
    a = lab.agents[agent_id]
    by_manager = yaml.safe_load(tokens_text or "") or {}
    tokens = {}
    for mgr, token in by_manager.items():
        m = lab.agents.get(mgr)
        if not m or m.get("role") not in ("manager", "secretary"):
            raise SystemExit(f"manager-tokens.yaml: {mgr!r} is not a manager (or the "
                             "secretary) in lab.yaml")
        if not isinstance(token, str) or len(token) < 32:
            raise SystemExit(f"manager-tokens.yaml: token for {mgr} must be 32+ characters")
        # the secretary monitors: read-only, and never subject to "dedicated"
        tokens[token] = Caller(mgr, m["human"], readonly=m.get("role") == "secretary")
    dedicated = a.get("access", "dedicated") == "dedicated"
    return Access(tokens, allowed_humans={a["human"]} if dedicated else None)


def loop_ended(task, stop, server):
    """The task loop ended. If the worker isn't stopping, that's a bug: its tasks
    would never run or wake again while the worker still looks up. Say why, and exit so
    systemd restarts the worker (Restart=always) with its loops running again."""
    if stop.is_set():
        return
    err = None if task.cancelled() else task.exception()
    log.error("the task loop ended unexpectedly (%s): restarting the worker",
              f"{type(err).__name__}: {err}" if err else "no error", exc_info=err)
    server.should_exit = True


async def serve(lab_path, agent_id, host, port, model=None, names=()):
    lab = load_lab(lab_path)
    if agent_id not in lab.agents or lab.agents[agent_id].get("role") != "worker":
        raise SystemExit(f"{agent_id!r} is not a worker in {lab_path}")
    a = lab.agents[agent_id]

    access = access_for(lab, agent_id, _read_secret(f"{CONFIG}/manager-tokens.yaml"))
    store = T.TaskStore(os.path.expanduser(f"{STATE}/tasks"))
    from .. import member_env as ME
    env = ME.read(STATE)        # its member's own keys (member_env.py): the lab's below win
    member_keys = sorted(env)   # named in its system prompt (agent_notes.py)
    seat_token = _read_secret(f"{CONFIG}/claude-oauth-token")
    if seat_token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = seat_token
    env.update(GH.env_for(lab, agent_id))      # its GitHub bot, if it has one
    workdir = os.path.expanduser(a.get("workdir", "~/work"))
    os.makedirs(workdir, exist_ok=True)
    from .. import safefs
    safefs.pin(workdir)         # resolved once: the folder its file operations stay in
    # tools' caches in the working folder, for the agent and everything it starts (#45);
    # the settings say so too, this also covers what doesn't read them
    env.update(cache_env(workdir))
    tmpdir = lab.agent_tmpdir(agent_id)      # hosts with readers: a tmp they can find (#43)
    if tmpdir:
        os.makedirs(tmpdir, exist_ok=True)
        env["TMPDIR"] = tmpdir
    broker_cfg = yaml.safe_load(_read_secret(f"{CONFIG}/broker.yaml") or "") or {}
    if broker_cfg.get("url") and broker_cfg.get("token"):
        approver = BrokerApprover(broker_cfg["url"], broker_cfg["token"])
    else:
        log.warning("no broker configured: actions outside the sandbox will be denied")
        approver = NoChannelApprover()
    usage = UsageLog(os.path.expanduser(f"{STATE}/usage.json"))
    events = EventLog(os.path.expanduser(f"{STATE}/events"))
    events.prune()

    def settings_for(grants):
        return lab.agent_settings(agent_id, extra_grants=grants,
                                  now=dt.datetime.now(dt.timezone.utc))

    runs = RunStore(os.path.expanduser(f"{STATE}/runs"), workdir, agent_id)
    from .. import models as MD
    # lab.yaml's model, or the one the secretary chose for it (#135): read at each task start
    choice = MD.Choice(os.path.expanduser(f"{STATE}/model.json"),
                       default=model or a.get("model"), allowed=MD.allowed(lab))
    runner = SdkRunner(agent_id, workdir, settings_for, approver=approver,
                       model=choice, env=env, usage=usage, events=events,
                       prompt_extra=lambda: (GH.instructions(lab, agent_id)
                                             + AN.instructions(lab, member_keys)), runs=runs,
                       keep_free_gb=a.get("keep_free_gb", KEEP_FREE_GB), live=Live(),
                       portal=PortalClient.from_config())

    async def guardrails():
        active = await approver.active_grants()
        return {"settings": lab.agent_settings(agent_id),
                "standing_grants": a.get("grants") or [], "active_grants": active}

    lease = None                # a shared VM (secretary/pool.py): tasks only with its lease
    if lab.pool_of(a.get("host")):
        from .server import Lease
        lease = Lease(os.path.expanduser(f"{STATE}/pool-lease.json"), host=a.get("host"))
    mcp = build_mcp(agent_id, store, access, guardrails=guardrails, usage=usage, lease=lease,
                    workdir=workdir, events=events, runs=runs, live=runner.live, model=choice,
                    github=lambda: GH.problems(lab, agent_id),
                    check=(lambda: probe_now(usage, seat_token)) if seat_token else None)
    # the names managers may use to reach us: the bind address, and e.g. the tailnet name
    allowed = [f"{h}:{port}" for h in (host, *names)]
    app, _ = http_app(mcp, access, allowed_hosts=allowed)
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info",
                                           access_log=False))

    # uvicorn handles SIGTERM/SIGINT (a graceful shutdown); when it returns, the rest stops
    stop = asyncio.Event()

    log.info("worker %s: %d manager(s), serving on %s:%d", agent_id,
             len(access._tokens), host, port)
    tasks = asyncio.create_task(run_tasks(store, runner, stop, runs))
    tasks.add_done_callback(lambda t: loop_ended(t, stop, server))
    GH.start(lab, agent_id, stop)       # a GitHub App identity: keep its token fresh
    prober = asyncio.create_task(probe_loop(usage, seat_token, stop))
    await server.serve()
    stop.set()
    tasks.cancel()
    prober.cancel()
