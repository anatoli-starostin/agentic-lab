"""A manager's status endpoint, for the secretary (tailnet only).

    GET  /v1/status?hours=24   {"usage": ..., "events": [...], "activity": ...}
                               (bearer: the secretary's token; activity: Manager.activity)
         &now=1                and "now": Manager.now (the web UI's live view)
    POST /v1/usage/check       {"limits": ...}: read the seat's limits now (one tiny request)
    POST /v1/pool              {"at", "rows"}: the shared VMs as the secretary sees them
                               (secretary/pool.py), kept for the manager's shared_vms tool

Workers answer the same over MCP; a manager has no MCP server, so it serves this instead.
"""
import datetime as dt
import hmac

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..configrepo import applied_versions


def app(token, usage, events, check=None, github=None, activity=None, now=None, pool=None):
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
                             "activity": activity() if activity is not None else None,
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

    return Starlette(routes=[Route("/v1/status", status, methods=["GET"]),
                             Route("/v1/usage/check", check_usage, methods=["POST"]),
                             Route("/v1/pool", put_pool, methods=["POST"])])
