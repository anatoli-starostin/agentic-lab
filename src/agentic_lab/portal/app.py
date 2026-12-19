"""The portal's web app.

  GET  /                          the landing page: its entries and lab.yaml's links
  GET  /p/<name>/<path>           an entry's page (its latest version) and live data files
  GET|POST /gw/<source>/<path>    the gateway: read-only requests to a source (W&B...),
                                  with the source's key added here; for lab members only
  POST   /api/pages/<name>        publish a version (tar.gz body; title, description,
                                  visibility, owner as query parameters)   [agent token]
  PUT    /api/pages/<name>/data/<path>   replace one live data file          [agent token]
  DELETE /api/pages/<name>        remove an entry                            [agent token]
  GET    /api/pages               the entries                                [agent token]

Who's viewing comes from `tailscale serve` (Tailscale-User-Login), trusted only on
requests from 127.0.0.1, where the portal listens. An agent publishes for the member it
works for: a dedicated agent for its own member, a shared one for any member.
"""
import base64
import hmac
import html
import json
import re

import httpx2
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import (FileResponse, HTMLResponse, JSONResponse, RedirectResponse,
                                 Response)
from starlette.routing import Route

from .store import MAX_BYTES, MAX_DATA_BYTES, Store, StoreError

AUTH_KINDS = ("wandb", "bearer", "none")
GW_TIMEOUT_S = 30
GW_MAX_BYTES = 20 * 2**20
_MUTATION = re.compile(r"\b(mutation|subscription)\b")
_PASS_HEADERS = ("content-type", "content-encoding", "cache-control", "etag", "last-modified")


def read_only(kind, method, path, body):
    """Why a gateway request isn't a read (None: it is)."""
    if method == "GET":
        return None
    if kind == "wandb" and method == "POST" and path.rstrip("/").endswith("graphql"):
        try:
            query = json.loads(body or b"{}").get("query") or ""
        except (ValueError, AttributeError):
            return "a GraphQL request is a JSON body with a query"
        if _MUTATION.search(query):
            return "only queries: no mutations through the portal"
        return None
    return f"only reads through the portal ({method} isn't one here)"


def auth_header(kind, key):
    if kind == "wandb":         # W&B's API: HTTP basic, user "api", the key as password
        return {"Authorization": "Basic " + base64.b64encode(f"api:{key}".encode()).decode()}
    if kind == "bearer":
        return {"Authorization": f"Bearer {key}"}
    return {}


def app(store: Store, lab, tokens, sources=None, keys=None, transport=None):
    """`tokens`: {token: agent id}; `sources`: lab.yaml's {name: {url, auth}}; `keys`:
    {source: its key}; `transport`: for tests."""
    sources, keys = sources or {}, keys or {}
    logins = {(h or {}).get("tailscale_login", "").lower(): hid
              for hid, h in lab.humans.items() if (h or {}).get("tailscale_login")}

    def viewer(request):
        """(member id or None, is admin)."""
        client = request.client.host if request.client else ""
        login = request.headers.get("tailscale-user-login", "").lower()
        if client not in ("127.0.0.1", "::1") or not login:
            return None, False
        member = logins.get(login)
        return member, bool(member and (lab.humans.get(member) or {}).get("admin"))

    def may_see(entry, member, admin):
        return entry.get("visibility", "team") == "team" or admin or entry.get("owner") == member

    def agent_of(request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and token:
            for known, agent in tokens.items():
                if hmac.compare_digest(known.encode(), token.encode()):
                    return agent
        return None

    def may_act_for(agent, member):
        a = lab.agents.get(agent) or {}
        if member not in lab.humans:
            return False
        return a.get("access", "dedicated") == "shared" or a.get("human") == member

    def err(msg, status=400):
        return JSONResponse({"error": msg}, status_code=status)

    # ── viewing ──────────────────────────────────────────────────────────────

    async def landing(request: Request):
        member, admin = viewer(request)
        entries = [e for e in store.entries() if may_see(e, member, admin)]
        return HTMLResponse(landing_html(lab, entries, member))

    async def page(request: Request):
        name, path = request.path_params["name"], request.path_params.get("path", "")
        member, admin = viewer(request)
        try:
            entry = store.meta(name)
        except StoreError:
            entry = None
        if entry is None or not may_see(entry, member, admin):
            return Response("Not found", status_code=404)
        if "path" not in request.path_params:
            return RedirectResponse(f"/p/{name}/")
        full = store.file(name, path)
        if full is None:
            return Response("Not found", status_code=404)
        live = path.startswith("data/")
        return FileResponse(full, headers={"Cache-Control": "no-store" if live else "no-cache"})

    async def gateway(request: Request):
        member, _ = viewer(request)
        if member is None:
            return err("the gateway is for lab members (open the page through the portal)", 403)
        name, path = request.path_params["source"], request.path_params.get("path", "")
        src = sources.get(name)
        if src is None:
            return err(f"no source {name!r}", 404)
        body = await request.body()
        if len(body) > 1 * 2**20:
            return err("request too large", 413)
        why = read_only(src.get("auth", "none"), request.method, path, body)
        if why:
            return err(why, 403)
        url = src["url"].rstrip("/") + "/" + path
        headers = {"Content-Type": request.headers.get("content-type", "application/json"),
                   **auth_header(src.get("auth", "none"), keys.get(name, ""))}
        try:
            async with httpx2.AsyncClient(timeout=GW_TIMEOUT_S, transport=transport) as c:
                r = await c.request(request.method, url, params=dict(request.query_params),
                                    content=body if request.method == "POST" else None,
                                    headers=headers)
        except httpx2.HTTPError as e:
            return err(f"{name} didn't answer ({type(e).__name__})", 502)
        if len(r.content) > GW_MAX_BYTES:
            return err("the answer is too large for the portal", 502)
        return Response(r.content, status_code=r.status_code,
                        headers={k: v for k, v in r.headers.items()
                                 if k.lower() in _PASS_HEADERS and k.lower() != "content-encoding"})

    # ── publishing (agents) ──────────────────────────────────────────────────

    async def publish(request: Request):
        agent = agent_of(request)
        if not agent:
            return err("unknown token", 401)
        name, q = request.path_params["name"], request.query_params
        owner = q.get("owner") or (lab.agents.get(agent) or {}).get("human")
        if not may_act_for(agent, owner):
            return err(f"{agent} doesn't publish for {owner!r}", 403)
        body = await request.body()
        if len(body) > MAX_BYTES:
            return err("too large", 413)
        try:
            old = store.meta(name)
            if old is not None and old.get("owner") != owner:
                return err(f"{name!r} is {old.get('owner')}'s: choose another name", 409)
            n = store.publish(name, body, q.get("title", ""), owner, by=agent,
                              description=q.get("description", ""),
                              visibility=q.get("visibility", "team"))
        except StoreError as e:
            return err(str(e))
        return JSONResponse({"name": name, "version": n, "path": f"/p/{name}/"})

    async def put_data(request: Request):
        agent = agent_of(request)
        if not agent:
            return err("unknown token", 401)
        name, path = request.path_params["name"], request.path_params["path"]
        try:
            m = store.meta(name)
            if m is None:
                return err(f"no entry {name!r}: publish its page first", 404)
            if not may_act_for(agent, m.get("owner")):
                return err(f"{name!r} is {m.get('owner')}'s", 403)
            body = await request.body()
            if len(body) > MAX_DATA_BYTES:
                return err("too large", 413)
            store.put_data(name, path, body, by=agent)
        except StoreError as e:
            return err(str(e))
        return JSONResponse({"name": name, "path": f"/p/{name}/data/{path}"})

    async def remove(request: Request):
        agent = agent_of(request)
        if not agent:
            return err("unknown token", 401)
        name = request.path_params["name"]
        try:
            m = store.meta(name)
            if m is None:
                return err(f"no entry {name!r}", 404)
            if not may_act_for(agent, m.get("owner")):
                return err(f"{name!r} is {m.get('owner')}'s", 403)
            store.remove(name)
        except StoreError as e:
            return err(str(e))
        return JSONResponse({"removed": name})

    async def listing(request: Request):
        if not agent_of(request):
            return err("unknown token", 401)
        return JSONResponse({"pages": [{k: e.get(k) for k in (
            "name", "title", "owner", "visibility", "updated", "description")}
            for e in store.entries()]})

    return Starlette(routes=[
        Route("/", landing),
        Route("/p/{name}", page),
        Route("/p/{name}/{path:path}", page),
        Route("/gw/{source}/{path:path}", gateway, methods=["GET", "POST"]),
        Route("/api/pages", listing),
        Route("/api/pages/{name}", publish, methods=["POST"]),
        Route("/api/pages/{name}", remove, methods=["DELETE"]),
        Route("/api/pages/{name}/data/{path:path}", put_data, methods=["PUT"]),
    ])


# ── the landing page ─────────────────────────────────────────────────────────

def landing_html(lab, entries, member):
    e = html.escape
    who = (lab.humans.get(member) or {}).get("name") or member if member else None
    links = (lab.data.get("portal") or {}).get("links") or []
    cards = []
    for x in links:
        cards.append(_card(e(x.get("title", "")), e(x.get("description", "")), e(x["url"]),
                           "link", "", ""))
    for x in sorted(entries, key=lambda x: x.get("updated", ""), reverse=True):
        owner = (lab.humans.get(x.get("owner")) or {}).get("name") or x.get("owner") or ""
        meta = f"{e(owner)} · updated {e((x.get('updated') or '')[:16].replace('T', ' '))} UTC"
        cards.append(_card(e(x.get("title", "")), e(x.get("description", "")),
                           f"/p/{e(x['name'])}/", "only you" if x.get("visibility") == "owner"
                           else "", meta, e(x.get("owner") or "")))
    body = "\n".join(cards) or '<p class="empty">Nothing here yet. Ask your agent to publish a page or a dashboard.</p>'
    return PAGE.format(lab=e(lab.name), who=e(f"Signed in as {who}") if who else "",
                       cards=body)


def _card(title, desc, href, badge, meta, owner):
    badge_html = f'<span class="badge">{badge}</span>' if badge else ""
    return (f'<a class="card" href="{href}" data-owner="{owner}" data-text="{title.lower()} '
            f'{desc.lower()}"><div class="t">{title}{badge_html}</div>'
            f'<div class="d">{desc}</div><div class="m">{meta}</div></a>')


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{lab} portal</title>
<style>
:root {{ --bg:#f6f7fb; --fg:#1d2033; --muted:#6b7089; --card:#fff; --line:#e3e6f0; --acc:#283593; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#14161f; --fg:#e8eaf6; --muted:#9aa0bd;
  --card:#1d2030; --line:#2c3047; --acc:#9fa8da; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif; background:var(--bg); color:var(--fg); }}
header {{ padding:28px 16px 8px; max-width:1100px; margin:0 auto; display:flex; flex-wrap:wrap; gap:12px; align-items:baseline; justify-content:space-between; }}
h1 {{ margin:0; font-size:24px; }} h1 span {{ color:var(--acc); }}
.who {{ color:var(--muted); font-size:13px; }}
.bar {{ max-width:1100px; margin:0 auto; padding:8px 16px; }}
input {{ width:100%; max-width:420px; padding:9px 12px; border:1px solid var(--line); border-radius:8px; background:var(--card); color:var(--fg); font:inherit; }}
main {{ max-width:1100px; margin:0 auto; padding:12px 16px 40px; display:grid; grid-template-columns:repeat(auto-fill,minmax(260px,1fr)); gap:14px; }}
.card {{ display:block; padding:16px; border:1px solid var(--line); border-radius:12px; background:var(--card); color:inherit; text-decoration:none; }}
.card:hover {{ border-color:var(--acc); }}
.t {{ font-weight:600; margin-bottom:6px; }} .d {{ color:var(--muted); font-size:14px; }}
.m {{ color:var(--muted); font-size:12px; margin-top:10px; }}
.badge {{ margin-left:8px; font-size:11px; font-weight:500; padding:1px 7px; border-radius:10px; border:1px solid var(--line); color:var(--muted); }}
.empty {{ color:var(--muted); }}
</style></head><body>
<header><h1>{lab} <span>portal</span></h1><div class="who">{who}</div></header>
<div class="bar"><input id="q" type="search" placeholder="Search pages and dashboards" aria-label="Search"></div>
<main id="cards">
{cards}
</main>
<script>
document.getElementById('q').addEventListener('input', function () {{
  var q = this.value.toLowerCase();
  document.querySelectorAll('.card').forEach(function (c) {{
    c.style.display = (c.dataset.text + ' ' + c.dataset.owner).indexOf(q) >= 0 ? '' : 'none';
  }});
}});
</script>
</body></html>
"""
