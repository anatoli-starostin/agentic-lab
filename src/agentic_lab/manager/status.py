"""A manager's status endpoint, for the secretary (tailnet only).

    GET  /v1/status?hours=24   {"usage": ..., "events": [...], "activity": ...}
                               (bearer: the secretary's token; activity: Manager.activity)
         &now=1                and "now": Manager.now (the web UI's live view)
    POST /v1/usage/check       {"limits": ...}: read the seat's limits now (one tiny request)
    POST /v1/pool              {"at", "rows"}: the shared VMs as the secretary sees them
                               (secretary/pool.py), kept for the manager's shared_vms tool
    POST /v1/ready             {"conv", "member", "text", "ok"}: a machine this manager had
                               powered on for its member is ready (or failed, #134): a turn
                               in that conversation (Manager.machine_ready)
    POST /v1/model             {"model"}: the Claude model it runs from its next turn on
                               (an allowed id; null or "": back to lab.yaml's, #135); the
                               status says which it runs ("model": models.Choice.report)

Workers answer the same over MCP; a manager has no MCP server, so it serves this instead.
"""
import asyncio
import datetime as dt
import hmac
import logging

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import disk as _disk
from ..configrepo import applied_versions


log = logging.getLogger("agentic_lab.manager")


def app(token, usage, events, check=None, github=None, activity=None, now=None, pool=None,
        ready=None, model=None):
    def authorized(request):
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and token and hmac.compare_digest(
            given.encode(), token.encode())

    async def status(request: Request):
        if not authorized(request):
            return JSONResponse({"error": "unknown token"}, status_code=401)
        try:
            hours = min(float(request.query_params.get("hours", 24)), 24 * 14)
        except ValueError:
            hours = 24
        return JSONResponse({"usage": usage.load(),
                             "events": events.read(since=dt.timedelta(hours=hours), limit=2000),
                             "github": github() if github is not None else {},
                             "applied": applied_versions(),       # missed deploys (#61)
                             "disk": _disk.read(),                # its machine's disk
                             "activity": activity() if activity is not None else None,
                             **({"model": model.report()} if model is not None else {}),
                             # only when asked (the live view): processes cost a `ps`
                             **({"now": now()} if now is not None
                                and request.query_params.get("now") else {})})

    async def check_usage(request: Request):
        if not authorized(request):
            return JSONResponse({"error": "unknown token"}, status_code=401)
        if check is None:
            return JSONResponse({"error": "this manager has no seat to check"}, status_code=404)
        try:
            return JSONResponse({"limits": await check()})
        except Exception as e:
            return JSONResponse({"error": f"usage check failed: {e}"}, status_code=502)

    async def put_pool(request: Request):
        if not authorized(request):
            return JSONResponse({"error": "unknown token"}, status_code=401)
        if pool is None:
            return JSONResponse({"error": "not kept here"}, status_code=404)
        try:
            d = await request.json()
            rows = d["rows"]
            if not isinstance(rows, list):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "expected {at, rows: [...]}"}, status_code=400)
        pool.clear()
        pool.update(at=d.get("at"), rows=rows)
        return JSONResponse({"ok": True})

    pending = set()     # the turns started by /v1/ready (kept until done)

    async def put_ready(request: Request):
        if not authorized(request):
            return JSONResponse({"error": "unknown token"}, status_code=401)
        if ready is None:
            return JSONResponse({"error": "not handled here"}, status_code=404)
        try:
            d = await request.json()
            conv, text = d["conv"], d["text"]
            if not (isinstance(conv, str) and isinstance(text, str)):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": "expected {conv, member, text, ok}"},
                                status_code=400)

        async def run():
            try:
                await ready(conv, d.get("member"), text[:2000], bool(d.get("ok", True)))
            except Exception:
                log.exception("the secretary's ready message for %s", conv)
        t = asyncio.create_task(run())      # a turn takes a while: answer the secretary now
        pending.add(t)
        t.add_done_callback(pending.discard)
        return JSONResponse({"ok": True}, status_code=202)

    async def put_model(request: Request):
        if not authorized(request):
            return JSONResponse({"error": "unknown token"}, status_code=401)
        if model is None:
            return JSONResponse({"error": "not kept here"}, status_code=404)
        try:
            m = (await request.json()).get("model")
            if m is not None and not isinstance(m, str):
                raise ValueError
            model.set(m or None)
        except (ValueError, AttributeError, TypeError) as e:
            return JSONResponse({"error": str(e) or "expected {model}"}, status_code=400)
        log.info("model from the next turn on: %s", model() or "Claude Code's default")
        return JSONResponse(model.report())

    return Starlette(routes=[Route("/v1/status", status, methods=["GET"]),
                             Route("/v1/usage/check", check_usage, methods=["POST"]),
                             Route("/v1/pool", put_pool, methods=["POST"]),
                             Route("/v1/ready", put_ready, methods=["POST"]),
                             Route("/v1/model", put_model, methods=["POST"])])
