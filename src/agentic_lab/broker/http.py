"""The broker's HTTP API for agents (tailnet only; bearer token = which agent is calling).

    POST /v1/requests            file an approval request -> the request (id, expires, options)
    GET  /v1/requests/{id}?wait= the request; with wait=N, hold up to N s for a decision
    GET  /v1/grants              the calling agent's active grants
  managers only:
    POST /v1/tasks               register a submitted task: {worker, task_id, requester}
    GET  /v1/pending             pending requests of its tasks (and its own)
    POST /v1/requests/{id}/context   add a note for the human: {text}
    GET  /v1/bible?member=       its permission bible for that member (#133)
    POST /v1/bible               propose a new version: {member, text | default: true, why}
                                 -> the request
                                 the member decides (only their approval applies it)
    GET  /v1/judging             requests waiting for its judgement by the bible (#133)
    POST /v1/requests/{id}/judgement   {decision: approve|deny|ask, clause, quote, scope,
                                 reason}: checked by the broker; otherwise the member is asked
  the secretary only (read-only, for the web UI):
    GET  /v1/overview            all pending requests, active grants and bibles

Agents pull decisions; there is no way to push one to an agent. An agent sees only its own
requests and grants; a manager also sees, and may annotate, those of its tasks.
"""
import asyncio
import hmac
import os

from starlette.applications import Starlette
from starlette.requests import Request as HttpRequest
from starlette.responses import JSONResponse
from starlette.routing import Route

from .core import PENDING, Broker, BrokerError

MAX_WAIT_S = 30
MAX_BODY = 64 * 1024


def app(broker: Broker, tokens: dict[str, str]):
    """`tokens`: {token: agent id}. An agent's role comes from lab.yaml (broker.agents)."""

    def caller(request: HttpRequest):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and token:
            for known, agent in tokens.items():
                if hmac.compare_digest(known.encode(), token.encode()):
                    return agent
        return None

    def role(agent):
        return broker.agents.get(agent, {}).get("role", "worker")

    def denied(status=401, msg="unknown token"):
        return JSONResponse({"error": msg}, status_code=status)

    async def body(request):
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise ValueError("too large")
        return await request.json()

    async def submit(request: HttpRequest):
        agent = caller(request)
        if not agent:
            return denied()
        try:
            d = await body(request)
            req = broker.submit(agent, d["human"], d["tool"], d.get("input") or {},
                                task_id=d.get("task_id"), violations=d.get("violations") or [],
                                role=role(agent), about=d.get("about"))
        except (BrokerError, KeyError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(req.view())

    async def get(request: HttpRequest):
        agent = caller(request)
        if not agent:
            return denied()
        rid = request.path_params["rid"]
        try:
            wait = min(float(request.query_params.get("wait", 0)), MAX_WAIT_S)
            req = broker.get(rid)
            if req.agent != agent and req.manager != agent:
                raise BrokerError(f"no request {rid!r}")
            deadline = asyncio.get_running_loop().time() + wait
            while req.state == PENDING and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.5)
                req = broker.get(rid)
        except (BrokerError, ValueError) as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        return JSONResponse(req.view())

    async def withdraw(request: HttpRequest):
        agent = caller(request)
        if not agent:
            return denied()
        try:
            req = broker.withdraw(request.path_params["rid"], agent)
        except BrokerError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        return JSONResponse(req.view())

    async def grants(request: HttpRequest):
        agent = caller(request)
        if not agent:
            return denied()
        return JSONResponse({"agent": agent, "grants": broker.grants(agent)})

    def manager_only(request):
        agent = caller(request)
        if not agent:
            return None, denied()
        if role(agent) != "manager":
            return None, denied(403, "managers only")
        return agent, None

    async def register(request: HttpRequest):
        mgr, err = manager_only(request)
        if err:
            return err
        try:
            d = await body(request)
            broker.register_task(mgr, d["worker"], d["task_id"], d["requester"])
        except (BrokerError, KeyError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse({"registered": d["task_id"]})

    async def pending(request: HttpRequest):
        mgr, err = manager_only(request)
        if err:
            return err
        return JSONResponse({"pending": [r.view() for r in broker.for_manager(mgr)]})

    async def context(request: HttpRequest):
        mgr, err = manager_only(request)
        if err:
            return err
        try:
            d = await body(request)
            req = broker.add_context(request.path_params["rid"], str(d["text"]), manager=mgr)
        except (BrokerError, KeyError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(req.view())

    async def bible(request: HttpRequest):
        mgr, err = manager_only(request)
        if err:
            return err
        try:
            if request.method == "POST":
                d = await body(request)
                req = broker.propose_bible(mgr, str(d["member"]), str(d.get("text") or ""),
                                           d.get("why"), default=bool(d.get("default")))
                return JSONResponse(req.view())
            member = request.query_params.get("member", "")
            if member not in broker.humans:
                raise BrokerError(f"unknown human {member!r}")
            broker.check_access(mgr, member)
            from ..policy import bible as BB
            b = broker.bible(mgr, member)
            return JSONResponse({**b, "clauses": BB.parse(b["text"]),
                                 "on": broker.bible_on(member),
                                 "lab_default": bool(broker.default_bible)})
        except (BrokerError, KeyError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    async def judging(request: HttpRequest):
        mgr, err = manager_only(request)
        if err:
            return err
        return JSONResponse({"requests": broker.for_judging(mgr)})

    async def judgement(request: HttpRequest):
        mgr, err = manager_only(request)
        if err:
            return err
        try:
            d = await body(request)
            if not isinstance(d, dict):
                raise ValueError("a JSON object, please")
            req = broker.judgement(request.path_params["rid"], mgr, d)
        except (BrokerError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse({"state": req.state, "decision": req.decision,
                             "judge": req.judge, "expires": req.expires})

    async def overview(request: HttpRequest):
        agent = caller(request)
        if not agent:
            return denied()
        if role(agent) != "secretary":
            return denied(403, "the secretary only")
        grants = {}
        for name in sorted(os.listdir(broker.grant_dir)):
            if name.endswith(".json"):
                active = broker.grants(name[:-5])
                if active:
                    grants[name[:-5]] = active
        pending = [{k: r.view()[k] for k in ("id", "agent", "task_id", "human", "detail",
                                              "expires", "manager")} for r in broker.pending()]
        return JSONResponse({"pending": pending, "grants": grants,       # timeouts: #77
                             "timeouts": {h: broker.timeout_detail(h) for h in broker.humans},
                             "bibles": broker.bibles()})                # #133

    async def timeouts(request: HttpRequest):
        """Members' approval timeouts (#77), the secretary only: it checks who may change
        whose (a member their own, an admin anyone's)."""
        agent = caller(request)
        if not agent:
            return denied()
        if role(agent) != "secretary":
            return denied(403, "the secretary only")
        try:
            if request.method == "POST":
                d = await body(request)
                broker.set_timeout(d["human"], d.get("timeout_s"), str(d["by"]), d.get("until"))
            return JSONResponse({h: broker.timeout_detail(h) for h in broker.humans})
        except (BrokerError, KeyError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    async def auto(request: HttpRequest):
        """Members' auto mode (#133), the secretary only: it checks who may change whose."""
        agent = caller(request)
        if not agent:
            return denied()
        if role(agent) != "secretary":
            return denied(403, "the secretary only")
        try:
            if request.method == "POST":
                d = await body(request)
                broker.set_auto(d["human"], d.get("on"), str(d["by"]), d.get("until"),
                                d.get("note"))
            return JSONResponse({h: broker.auto_detail(h) for h in broker.humans})
        except (BrokerError, KeyError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    async def history(request: HttpRequest):
        """The approvals history page's data (the secretary only; it shows each member their
        own, admins everyone's): requests of the past `days`, newest first."""
        agent = caller(request)
        if not agent:
            return denied()
        if role(agent) != "secretary":
            return denied(403, "the secretary only")
        try:
            q = request.query_params
            days = min(max(float(q.get("days", 7)), 0.04), 90)
            limit = min(max(int(q.get("limit", 500)), 1), 2000)
            reqs = broker.history(q.get("human") or None, days, limit)
        except (ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse({"requests": [r.view() for r in reqs]})

    async def revoke(request: HttpRequest):
        """Revoke a request's grants for the member the approvals page identified (the
        secretary only: it passes the viewer's Tailscale identity as `human`)."""
        agent = caller(request)
        if not agent:
            return denied()
        if role(agent) != "secretary":
            return denied(403, "the secretary only")
        try:
            d = await body(request)
            req = broker.revoke(request.path_params["rid"], by_human=str(d["human"]))
        except (BrokerError, KeyError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(req.view())

    return Starlette(routes=[
        Route("/v1/history", history, methods=["GET"]),
        Route("/v1/requests/{rid}/revoke", revoke, methods=["POST"]),
        Route("/v1/overview", overview, methods=["GET"]),
        Route("/v1/timeouts", timeouts, methods=["GET", "POST"]),
        Route("/v1/auto", auto, methods=["GET", "POST"]),
        Route("/v1/requests", submit, methods=["POST"]),
        Route("/v1/requests/{rid}", get, methods=["GET"]),
        Route("/v1/requests/{rid}/context", context, methods=["POST"]),
        Route("/v1/requests/{rid}/withdraw", withdraw, methods=["POST"]),
        Route("/v1/grants", grants, methods=["GET"]),
        Route("/v1/tasks", register, methods=["POST"]),
        Route("/v1/pending", pending, methods=["GET"]),
        Route("/v1/bible", bible, methods=["GET", "POST"]),
        Route("/v1/judging", judging, methods=["GET"]),
        Route("/v1/requests/{rid}/judgement", judgement, methods=["POST"]),
    ])
