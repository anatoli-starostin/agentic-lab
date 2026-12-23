"""The portal's web app.

  GET  /                          the landing page: the branch's pages and lab.yaml's links
  GET  /p/<name>/<path>           a page's files, as on the branch
  GET  /whoami                    who's viewing: {member, name, admin, can_write} (member and
                                  name null when the viewer isn't a lab member)
  GET|POST /gw/<source>/<path>    the gateway: read-only requests to a source, the source's
                                  key added here; for lab members only
  /kv/<ns>[/<key>]                the key-value store (kv.py): anyone on the tailnet reads,
                                  lab members write, signed with their portal login

  GET    /kv/<ns>?prefix=<p>      the live keys under p, with values and who changed them when
  GET    /kv/<ns>?since=<v>       only what changed after version v, deletes included
  PUT    /kv/<ns>/<key>           set one key (the body: its JSON value); If-Match: <version>
                                  writes only if the key is still at that version (0: absent)
  DELETE /kv/<ns>/<key>           delete one key
  DELETE /kv/<ns>?prefix=<p>      delete everything under p
  POST   /kv/<ns>                 {"set": {key: value}, "delete": [key]}, applied together
  Every write answers {"version": <the namespace's new version>}.

Who's viewing comes from `tailscale serve` (Tailscale-User-Login), trusted only on
requests from 127.0.0.1, where the portal listens.

Gateway sources (lab.yaml `portal.sources`), by `auth`:
  wandb   W&B's API: GET, or POST of a GraphQL query (never a mutation)
  s3      a bucket, under `prefix` only: GET <key> reads an object, GET ?list=<sub> lists
          keys (S3 Signature V4 with the source's access key)
  bearer  GET only, `Authorization: Bearer <key>`
  none    GET only
"""
import base64
import datetime as dt
import hashlib
import hmac
import html
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET

import httpx2
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .kv import KVError

AUTH_KINDS = ("wandb", "s3", "bearer", "none")
GW_TIMEOUT_S = 30
GW_MAX_BYTES = 50 * 2**20
_MUTATION = re.compile(r"\b(mutation|subscription)\b")
_PASS_HEADERS = ("content-type", "cache-control", "etag", "last-modified")
_KEY = re.compile(r"^[A-Za-z0-9._/=-]*$")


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


# ── S3 Signature V4 (GET only) ───────────────────────────────────────────────

def _hmac(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sigv4_headers(url, region, access_key, secret_key, now=None, service="s3"):
    """Headers that sign a GET of `url` (AWS Signature Version 4, empty payload)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    u = urllib.parse.urlsplit(url)
    payload = hashlib.sha256(b"").hexdigest()
    query = "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
                     for k, v in sorted(urllib.parse.parse_qsl(u.query, keep_blank_values=True)))
    headers = {"host": u.netloc, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
    signed = ";".join(sorted(headers))
    canonical = "\n".join(["GET", u.path or "/", query,
                           "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), signed,
                           payload])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), service),
                "aws4_request")
    sig = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {"x-amz-content-sha256": payload, "x-amz-date": amz_date,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                             f"SignedHeaders={signed}, Signature={sig}"}


def s3_request(src, key_pair, path, query):
    """(url, headers) for a read under the source's bucket and prefix, or raises
    ValueError. `?list=<sub>` lists keys; otherwise `path` is an object's key."""
    prefix = (src.get("prefix") or "").lstrip("/")
    base = f"{src['url'].rstrip('/')}/{src['bucket']}"
    if "list" in query:
        sub = query.get("list") or ""
        if not _KEY.match(sub) or ".." in sub:
            raise ValueError("bad list prefix")
        params = {"list-type": "2", "prefix": prefix + sub, "max-keys": "1000"}
        if query.get("token"):
            params["continuation-token"] = query["token"]
        url = base + "/?" + urllib.parse.urlencode(params)
    else:
        if not path or not _KEY.match(path) or ".." in path.split("/"):
            raise ValueError("bad key")
        url = base + "/" + urllib.parse.quote(prefix + path, safe="/-_.~")
    access, secret = (key_pair or {}).get("access_key_id", ""), (key_pair or {}).get(
        "secret_access_key", "")
    return url, sigv4_headers(url, src.get("region", "us-east-1"), access, secret)


def s3_listing(xml_bytes, prefix):
    """ListObjectsV2's answer as JSON: keys relative to the source's prefix."""
    root = ET.fromstring(xml_bytes)
    ns = {"s": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
    q = (lambda t: f"s:{t}") if ns else (lambda t: t)
    keys = [{"key": (c.findtext(q("Key"), "", ns) or "")[len(prefix):],
             "size": int(c.findtext(q("Size"), "0", ns) or 0),
             "modified": c.findtext(q("LastModified"), "", ns)}
            for c in root.findall(q("Contents"), ns)]
    nxt = root.findtext(q("NextContinuationToken"), None, ns)
    return {"keys": keys, "next": nxt}


def auth_header(kind, key):
    if kind == "wandb":         # W&B's API: HTTP basic, user "api", the key as password
        return {"Authorization": "Basic " + base64.b64encode(f"api:{key}".encode()).decode()}
    if kind == "bearer":
        return {"Authorization": f"Bearer {key}"}
    return {}


# ── the app ──────────────────────────────────────────────────────────────────

def app(content, lab, sources=None, keys=None, transport=None, kv=None):
    """`content`: portal.content.Content; `sources`: lab.yaml's {name: {...}}; `keys`:
    {source: its key (a string; for s3 {access_key_id, secret_access_key})}; `kv`:
    portal.kv.KV, the store (None: /kv answers 503)."""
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

    def may_see(page, member, admin):
        return page.get("visibility") != "owner" or admin or page.get("owner") == member

    def err(msg, status=400):
        return JSONResponse({"error": msg}, status_code=status)

    async def landing(request: Request):
        member, admin = viewer(request)
        pages = [p for p in content.pages() if may_see(p, member, admin)]
        from .content import describe
        return HTMLResponse(landing_html(lab, pages, member, describe(content)))

    async def page(request: Request):
        name = request.path_params["name"]
        member, admin = viewer(request)
        p = content.page(name)
        if p is None or not may_see(p, member, admin):
            return Response("Not found", status_code=404)
        if "path" not in request.path_params:
            return RedirectResponse(f"/p/{name}/")
        full = content.file(name, request.path_params["path"])
        if full is None:
            return Response("Not found", status_code=404)
        return FileResponse(full, headers={"Cache-Control": "no-cache"})

    async def gateway(request: Request):
        member, _ = viewer(request)
        if member is None:
            return err("the gateway is for lab members (open the page through the portal)", 403)
        name, path = request.path_params["source"], request.path_params.get("path", "")
        src = sources.get(name)
        if src is None:
            return err(f"no source {name!r}", 404)
        kind = src.get("auth", "none")
        body = await request.body()
        if len(body) > 2**20:
            return err("request too large", 413)
        why = read_only(kind, request.method, path, body)
        if why:
            return err(why, 403)
        if name not in keys and kind != "none":
            return err(f"the portal has no key for {name} yet", 503)
        q = dict(request.query_params)
        try:
            if kind == "s3":
                url, headers = s3_request(src, keys.get(name), path, q)
                q = None
            else:
                url = src["url"].rstrip("/") + "/" + path
                headers = {"Content-Type": request.headers.get("content-type", "application/json"),
                           **auth_header(kind, keys.get(name, ""))}
        except ValueError as e:
            return err(str(e))
        try:
            async with httpx2.AsyncClient(timeout=GW_TIMEOUT_S, transport=transport) as c:
                r = await c.request(request.method, url, params=q,
                                    content=body if request.method == "POST" else None,
                                    headers=headers)
        except httpx2.HTTPError as e:
            return err(f"{name} didn't answer ({type(e).__name__})", 502)
        if len(r.content) > GW_MAX_BYTES:
            return err("the answer is too large for the portal", 502)
        if kind == "s3" and "list" in request.query_params and r.status_code == 200:
            try:
                return JSONResponse(s3_listing(r.content, (src.get("prefix") or "").lstrip("/")))
            except ET.ParseError:
                return err(f"{name} answered something that isn't a listing", 502)
        return Response(r.content, status_code=r.status_code,
                        headers={k: v for k, v in r.headers.items()
                                 if k.lower() in _PASS_HEADERS})

    async def whoami(request: Request):
        member, admin = viewer(request)
        name = ((lab.humans.get(member) or {}).get("name") or member) if member else None
        return JSONResponse({"member": member, "name": name, "admin": admin,
                             "can_write": member is not None},
                            headers={"Cache-Control": "no-store"})

    async def store(request: Request):
        if kv is None:
            return err("the portal has no store", 503)
        ns, key = request.path_params["ns"], request.path_params.get("key")
        q, method = request.query_params, request.method
        try:
            if method == "GET":
                if key is not None:
                    return err("read a key with GET /kv/<ns>?prefix=<key>", 405)
                since = q.get("since")
                return JSONResponse(await run_in_threadpool(
                    kv.read, ns, q.get("prefix", ""),
                    int(since) if since not in (None, "") else None))
            member, _ = viewer(request)
            if member is None:
                return err("writing is for lab members (open the page through the portal)", 403)
            origin = request.headers.get("origin")
            if origin and urllib.parse.urlsplit(origin).netloc != request.headers.get("host"):
                return err("writes only from the portal's own pages", 403)
            if method in ("PUT", "POST") and not request.headers.get(
                    "content-type", "").startswith("application/json"):
                return err("send JSON (Content-Type: application/json)", 415)
            body = await request.body()
            if len(body) > 8 * 2**20:
                return err("request too large", 413)
            data = json.loads(body) if body else None
            args = {}
            if method == "PUT" and key is not None:
                args["sets"] = {key: data}
                if request.headers.get("if-match") not in (None, ""):
                    args["if_match"] = {key: int(request.headers["if-match"].strip('" '))}
            elif method == "DELETE" and key is not None:
                args["deletes"] = [key]
            elif method == "DELETE" and "prefix" in q:
                args["prefix"] = q["prefix"]
            elif method == "POST" and key is None:
                if not isinstance(data, dict) or not isinstance(data.get("set", {}), dict) \
                        or not isinstance(data.get("delete", []), list):
                    return err('a batch is {"set": {key: value}, "delete": [key]}')
                args = {"sets": data.get("set"), "deletes": data.get("delete")}
            else:
                return err("not a store request (see the portal's README)", 405)
            v = await run_in_threadpool(lambda: kv.write(ns, member, **args))
            return JSONResponse({"version": v})
        except KVError as e:
            return err(str(e), e.status)
        except ValueError:
            return err("not valid JSON or a number where one is needed")

    return Starlette(routes=[
        Route("/", landing),
        Route("/whoami", whoami),
        Route("/p/{name}", page),
        Route("/p/{name}/{path:path}", page),
        Route("/gw/{source}/{path:path}", gateway, methods=["GET", "POST"]),
        Route("/kv/{ns}", store, methods=["GET", "POST", "DELETE"]),
        Route("/kv/{ns}/{key:path}", store, methods=["GET", "PUT", "DELETE"]),
    ])


# ── the landing page ─────────────────────────────────────────────────────────

def landing_html(lab, pages, member, served):
    e = html.escape
    who = ((lab.humans.get(member) or {}).get("name") or member) if member else None
    links = (lab.data.get("portal") or {}).get("links") or []
    cards = [_card(e(x.get("title", "")), e(x.get("description", "")), e(x["url"]), "link", "",
                   "") for x in links]
    for p in pages:
        owner = (lab.humans.get(p.get("owner")) or {}).get("name") or p.get("owner") or ""
        cards.append(_card(e(p["title"]), e(p["description"]), f"/p/{e(p['name'])}/",
                           "only you" if p.get("visibility") == "owner" else "", e(owner),
                           e(str(p.get("owner") or ""))))
    body = "\n".join(cards) or '<p class="empty">No pages yet.</p>'
    where = (f"{e(served['repo'])} · {e(served['branch'])} · {e(served['path'])}/"
             + (f" @ {e(served['commit'])}" if served.get("commit") else ""))
    if served.get("problem"):
        where += f' · <span class="warn">last fetch failed: {e(served["problem"])}</span>'
    clocks = (lab.data.get("portal") or {}).get("clocks") or []
    aside = ""
    if clocks:      # times are the browser's, from each city's zone: always live, never stale
        aside = ('<aside class="clocks" aria-label="World clock"><h2>World clock</h2>'
                 + "".join(f'<div class="clock" data-tz="{e(c["tz"])}"><span class="city">'
                           f'{e(c["city"])}</span><span class="time">--:--</span>'
                           f'<span class="zone"></span></div>' for c in clocks)
                 + "</aside>")
    return PAGE.format(lab=e(lab.name), who=e(f"Signed in as {who}") if who else "",
                       cards=body, where=where, aside=aside,
                       layout="layout with-clocks" if clocks else "layout")


def _card(title, desc, href, badge, meta, owner):
    badge_html = f'<span class="badge">{badge}</span>' if badge else ""
    return (f'<a class="card" href="{href}" data-text="{title.lower()} {desc.lower()} '
            f'{owner.lower()}"><div class="t">{title}{badge_html}</div>'
            f'<div class="d">{desc}</div><div class="m">{meta}</div></a>')


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{lab} portal</title>
<style>
:root {{ --bg:#f6f7fb; --fg:#1d2033; --muted:#6b7089; --card:#fff; --line:#e3e6f0; --acc:#283593; --warn:#b3261e; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#14161f; --fg:#e8eaf6; --muted:#9aa0bd;
  --card:#1d2030; --line:#2c3047; --acc:#9fa8da; --warn:#f2b8b5; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif; background:var(--bg); color:var(--fg); }}
header {{ padding:28px 16px 8px; max-width:1100px; margin:0 auto; display:flex; flex-wrap:wrap; gap:12px; align-items:baseline; justify-content:space-between; }}
h1 {{ margin:0; font-size:24px; }} h1 span {{ color:var(--acc); }}
.who, footer {{ color:var(--muted); font-size:13px; }}
.bar {{ max-width:1100px; margin:0 auto; padding:8px 16px; }}
input {{ width:100%; max-width:420px; padding:9px 12px; border:1px solid var(--line); border-radius:8px; background:var(--card); color:var(--fg); font:inherit; }}
.layout {{ max-width:1100px; margin:0 auto; padding:12px 16px 24px; display:grid; gap:20px; }}
@media (min-width:900px) {{ .with-clocks {{ grid-template-columns:minmax(0,1fr) 210px; }} }}
main {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(260px,1fr)); gap:14px; align-content:start; }}
.clocks {{ border:1px solid var(--line); border-radius:12px; background:var(--card); padding:14px 16px; align-self:start; }}
@media (max-width:899px) {{ .clocks {{ order:-1; display:grid; grid-template-columns:repeat(auto-fill,minmax(140px,1fr)); gap:4px 14px; }} .clocks h2 {{ grid-column:1/-1; }} }}
.clocks h2 {{ margin:0 0 8px; font-size:13px; font-weight:600; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }}
.clock {{ display:grid; grid-template-columns:1fr auto; align-items:baseline; padding:6px 0; border-top:1px solid var(--line); }}
.clock:first-of-type {{ border-top:0; }}
.city {{ font-size:14px; }} .time {{ font-size:20px; font-weight:600; font-variant-numeric:tabular-nums; }}
.zone {{ grid-column:1/-1; font-size:12px; color:var(--muted); }}
.card {{ display:block; padding:16px; border:1px solid var(--line); border-radius:12px; background:var(--card); color:inherit; text-decoration:none; }}
.card:hover {{ border-color:var(--acc); }}
.t {{ font-weight:600; margin-bottom:6px; }} .d {{ color:var(--muted); font-size:14px; }}
.m {{ color:var(--muted); font-size:12px; margin-top:10px; }}
.badge {{ margin-left:8px; font-size:11px; font-weight:500; padding:1px 7px; border-radius:10px; border:1px solid var(--line); color:var(--muted); }}
.empty {{ color:var(--muted); }} .warn {{ color:var(--warn); }}
footer {{ max-width:1100px; margin:0 auto; padding:0 16px 32px; }}
</style></head><body>
<header><h1>{lab} <span>portal</span></h1><div class="who">{who}</div></header>
<div class="bar"><input id="q" type="search" placeholder="Search pages and dashboards" aria-label="Search"></div>
<div class="{layout}">
<main id="cards">
{cards}
</main>
{aside}
</div>
<footer>Pages from {where}</footer>
<script>
function tick() {{
  var now = new Date();
  document.querySelectorAll('.clock').forEach(function (c) {{
    try {{
      var tz = c.dataset.tz;
      c.querySelector('.time').textContent = new Intl.DateTimeFormat('en-GB',
        {{ timeZone: tz, hour: '2-digit', minute: '2-digit' }}).format(now);
      var day = new Intl.DateTimeFormat('en-GB', {{ timeZone: tz, weekday: 'short' }}).format(now);
      var off = new Intl.DateTimeFormat('en-GB', {{ timeZone: tz, timeZoneName: 'shortOffset' }})
        .formatToParts(now).filter(function (p) {{ return p.type === 'timeZoneName'; }});
      c.querySelector('.zone').textContent = day + (off.length ? ' · ' + off[0].value : '');
    }} catch (e) {{ c.querySelector('.time').textContent = '?'; }}
  }});
}}
tick(); setInterval(tick, 15000);
document.getElementById('q').addEventListener('input', function () {{
  var q = this.value.toLowerCase();
  document.querySelectorAll('.card').forEach(function (c) {{
    c.style.display = c.dataset.text.indexOf(q) >= 0 ? '' : 'none';
  }});
}});
</script>
</body></html>
"""
