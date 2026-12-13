"""The secretary's API for managers (#132): a manager asks it, for the member it's talking
with, to power that member's machines on or off and to claim or give back shared VMs: the same
things the member could ask the secretary in Slack, without switching to it.

    POST /v1/power        {"member", "host" | "worker", "action": "on" | "off" | "force_off",
                           "conv"?}
    POST /v1/shared_vms   {"member", "action": "claim" | "release" | "status",
                           "count"?, "pool"?, "host"?, "conv"?}
    POST /v1/model        {"member", "action": "status" | "set" | "reset", "agent"?,
                           "which"?, "model"?, "hours"?, "until"?}: the Claude model of the
                           member's agents (#135), as if they had asked in Slack
    POST /v1/auto         {"member", "action": "status" | "on" | "off" | "default",
                           "until"?, "hours"?, "note"?}: the member's auto mode, for their
                           permission bible (#133); the member is told when it changes

`conv`: the manager's conversation asking. A power-on answers at once with an ETA, and the
secretary tells the manager (its /v1/ready) when each machine is ready or failed, for that
conversation (starts.py, #134).

Served on the tailnet, on its own port (API_PORT), apart from the web UI. Every call
carries the manager's bearer token (`api:<manager>`, apply.py), and the token, not what
the call says, decides which manager is asking. The member is the one the manager is
talking with (its code decides that from the Slack event, never its LLM); the secretary
accepts only a member the manager serves: its own member, or any member for a manager with
`access: shared`. What the member may do is then decided as for a Slack request: their own
machines only (_power_refused), shared VMs for themselves only and only by claiming
(even an admin's manager: powered on unclaimed, a shared VM is billed and takes no task); a busy machine is
powered off only with `force_off`, which the manager sends once the member has confirmed
losing what the secretary named (as in Slack); a shared VM's release is never forced.
"""
import hmac
import logging

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

API_PORT = 8775

log = logging.getLogger("agentic_lab.secretary")


def serves(lab, manager, member):
    """May `manager` act for `member`: its own member, or anyone for a shared manager."""
    a = lab.agents.get(manager) or {}
    if a.get("role") != "manager" or member not in lab.humans:
        return False
    return a.get("access", "dedicated") == "shared" or a.get("human") == member


def host_of(lab, body):
    """The machine a call names: `host`, or the host of `worker`."""
    host = body.get("host")
    if not host and body.get("worker"):
        host = (lab.agents.get(body["worker"]) or {}).get("host")
    return host if host in lab.hosts else None


def app(sec, tokens):
    """`sec`: the Secretary; `tokens`: {manager: token}."""
    lab = sec.lab

    def caller(request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        for m, t in tokens.items():
            if t and hmac.compare_digest(t.encode(), token.encode()):
                return m
        return None

    async def checked(request):
        m = caller(request)
        if m is None or (lab.agents.get(m) or {}).get("role") != "manager":
            return None, None, JSONResponse({"error": "unknown token"}, status_code=401)
        try:
            body = await request.json()
            assert isinstance(body, dict)
        except Exception:
            return None, None, JSONResponse({"error": "a JSON object, please"}, status_code=400)
        member = body.get("member")
        if not serves(lab, m, member):
            return None, None, JSONResponse(
                {"error": f"{lab.display_name(m)} doesn't act for {member!r}"}, status_code=403)
        return m, body, None

    def notify(m, body):
        conv = body.get("conv")
        return ({"kind": "manager", "manager": m, "conv": conv}
                if isinstance(conv, str) and conv else None)

    async def power(request):
        m, body, bad = await checked(request)
        if bad:
            return bad
        action = body.get("action", "on")
        if action not in ("on", "off", "force_off"):
            return JSONResponse({"error": "action must be on, off or force_off"},
                                status_code=400)
        host = host_of(lab, body)
        if host is None:
            return JSONResponse({"error": "name a machine (host) or a worker on it"},
                                status_code=400)
        if action == "on" and lab.pool_of(host):
            # a shared VM is powered on by claiming it, admin or not: on, unclaimed, it's
            # billed and no worker there takes a task
            return JSONResponse({"text": (
                f"refused: {host} is a shared VM (pool {lab.pool_of(host)}): powering it on "
                "doesn't give it to the member. Use shared_vms with action claim: it gives "
                "them a free one (running ones first) and powers it on.")})
        name = sec._name(body["member"])
        log.info("%s asks to power %s %s for %s", m, action, host, body["member"])
        text = await sec.power(host, action,
                               f"{name}'s request, through {lab.display_name(m)}",
                               asked_by=body["member"], notify=notify(m, body))
        return JSONResponse({"text": text})

    async def shared_vms(request):
        m, body, bad = await checked(request)
        if bad:
            return bad
        action = body.get("action", "status")
        if action not in ("claim", "release", "status"):
            return JSONResponse({"error": "action must be claim, release or status"},
                                status_code=400)
        try:
            count = int(body.get("count") or 1)
        except (TypeError, ValueError):
            return JSONResponse({"error": "count must be a number"}, status_code=400)
        log.info("%s asks shared_vms %s for %s", m, action, body["member"])
        text = await sec.shared_vms(action, body["member"], count=count, pool=body.get("pool"),
                                    host=body.get("host"), force=False,
                                    asked_by=body["member"], notify=notify(m, body))
        return JSONResponse({"text": text})

    async def model(request):
        m, body, bad = await checked(request)
        if bad:
            return bad
        action = body.get("action", "status")
        if action not in ("status", "set", "reset"):
            return JSONResponse({"error": "action must be status, set or reset"},
                                status_code=400)
        args = {k: body.get(k) for k in ("agent", "which", "model", "hours", "until")}
        if any(v is not None and not isinstance(v, (str, int, float)) for v in args.values()):
            return JSONResponse({"error": "agent, which, model, until: text; hours: a number"},
                                status_code=400)
        log.info("%s asks model %s for %s", m, action, body["member"])
        text = await sec.model(action, body["member"], asked_by=body["member"], **args)
        return JSONResponse({"text": text})

    async def auto(request):
        m, body, bad = await checked(request)
        if bad:
            return bad
        action = body.get("action", "status")
        if action not in ("status", "on", "off", "default"):
            return JSONResponse({"error": "action must be status, on, off or default"},
                                status_code=400)
        until, hours, note = body.get("until"), body.get("hours"), body.get("note")
        if any(v is not None and not isinstance(v, str) for v in (until, note)) or (
                hours is not None and not isinstance(hours, (int, float))):
            return JSONResponse({"error": "until, note: text; hours: a number"},
                                status_code=400)
        log.info("%s asks auto mode %s for %s", m, action, body["member"])
        text = await sec.auto_mode(body["member"], action, until=until, hours=hours,
                                   note=note, asked_by=body["member"], via=m)
        return JSONResponse({"text": text})

    async def bible_switch(request):
        m, body, bad = await checked(request)
        if bad:
            return bad
        action = body.get("action", "status")
        if action not in ("status", "on", "off", "default"):
            return JSONResponse({"error": "action must be status, on, off or default"},
                                status_code=400)
        log.info("%s asks permission bible %s for %s", m, action, body["member"])
        text = await sec.bible_switch(body["member"], action, asked_by=body["member"], via=m)
        return JSONResponse({"text": text})

    return Starlette(routes=[Route("/v1/power", power, methods=["POST"]),
                             Route("/v1/bible_switch", bible_switch, methods=["POST"]),
                             Route("/v1/shared_vms", shared_vms, methods=["POST"]),
                             Route("/v1/model", model, methods=["POST"]),
                             Route("/v1/auto", auto, methods=["POST"])])
