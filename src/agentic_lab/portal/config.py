"""lab.yaml's `portal:`.

    portal:
      host: ds-portal              # where it runs (a host in hosts:), behind tailscale serve
      port: 8790                   # on 127.0.0.1 there (default 8790)
      content:                     # the pages: a folder of a branch, fetched every minute
        repo: acme/general         # GitHub owner/name
        branch: main
        path: portal
        github: acme-bot           # an identity in github.accounts that can read it
      clocks:                      # a world clock beside the cards (optional)
      - {city: London, tz: Europe/London}
      links:                       # cards for pages that live elsewhere
      - {title: Lab dashboard, url: "http://…:8774", description: "..."}
      sources:                     # the gateway: read-only, the key added by the portal
        wandb: {url: "https://api.wandb.ai", auth: wandb}      # key: api-key
        data: {url: "https://storage.example", auth: s3, bucket: b, prefix: portal/,
               region: r}                                      # key: s3-key
    Keys: `lab secret request service:portal-<source> api-key` (s3: `s3-key`).
"""
import re

from .app import AUTH_KINDS

_SOURCE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DEFAULT_PORT = 8790


def key_kind(src):
    return "s3-key" if (src or {}).get("auth") == "s3" else "api-key"


def check(portal, hosts, github_accounts=None):
    """[(where, message)]."""
    out = []
    if not isinstance(portal, dict):
        return [("portal", "must be a mapping {host, port, content, links, sources}")]
    for k in set(portal) - {"host", "port", "content", "links", "sources", "clocks"}:
        out.append(("portal", f"unknown key {k!r}"))
    if portal.get("host") not in hosts:
        out.append(("portal.host", f"{portal.get('host')!r} is not in hosts"))
    port = portal.get("port", DEFAULT_PORT)
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
        out.append(("portal.port", "a port from 1024 to 65535"))
    c = portal.get("content")
    if not isinstance(c, dict):
        out.append(("portal.content", "needs {repo, branch, path, github}"))
    else:
        for k in set(c) - {"repo", "branch", "path", "github"}:
            out.append(("portal.content", f"unknown key {k!r}"))
        if not _REPO.match(str(c.get("repo", ""))):
            out.append(("portal.content.repo", "owner/name on GitHub"))
        if not isinstance(c.get("branch", "main"), str) or not isinstance(c.get("path", "portal"), str):
            out.append(("portal.content", "branch and path are text"))
        gh = c.get("github")
        if gh is not None and gh not in (github_accounts or {}):
            out.append(("portal.content.github", f"{gh!r} is not in github.accounts"))
        elif gh is not None and (github_accounts or {}).get(gh, {}).get("app_id"):
            out.append(("portal.content.github", "a bot account's token, not a GitHub App "
                                                 "(not supported here yet)"))
    clocks = portal.get("clocks") or []
    if not isinstance(clocks, list):
        out.append(("portal.clocks", "a list of {city, tz}"))
        clocks = []
    for i, c in enumerate(clocks):
        if not (isinstance(c, dict) and set(c) == {"city", "tz"}
                and isinstance(c["city"], str) and _zone_ok(c["tz"])):
            out.append((f"portal.clocks[{i}]", "{city, tz} with an IANA time zone, e.g. "
                                               "{city: Tokyo, tz: Asia/Tokyo}"))
    links = portal.get("links") or []
    if not isinstance(links, list):
        out.append(("portal.links", "a list of {title, url, description}"))
        links = []
    for i, x in enumerate(links):
        if not (isinstance(x, dict) and isinstance(x.get("title"), str)
                and isinstance(x.get("url"), str) and x["url"].startswith(("http://", "https://"))
                and set(x) <= {"title", "url", "description"}):
            out.append((f"portal.links[{i}]", "{title, url (http… or https…), description}"))
    sources = portal.get("sources") or {}
    if not isinstance(sources, dict):
        return out + [("portal.sources", "a mapping {name: {url, auth, ...}}")]
    for name, src in sources.items():
        where = f"portal.sources.{name}"
        if not _SOURCE.match(str(name)):
            out.append((where, "name: lowercase letters, digits and '-'"))
        if not (isinstance(src, dict) and isinstance(src.get("url"), str)
                and src["url"].startswith("https://")):
            out.append((where, "needs url: https://…"))
            continue
        kind = src.get("auth", "none")
        if kind not in AUTH_KINDS:
            out.append((where, f"auth: one of {AUTH_KINDS}"))
        allowed = {"url", "auth"} | ({"bucket", "prefix", "region"} if kind == "s3" else set())
        for k in set(src) - allowed:
            out.append((where, f"unknown key {k!r}"))
        if kind == "s3":
            if not src.get("bucket") or not src.get("region"):
                out.append((where, "an s3 source needs bucket and region"))
            if not str(src.get("prefix") or "").strip("/"):
                out.append((where, "an s3 source needs a prefix (the portal reads only under "
                                   "it, never the whole bucket)"))
    return out


def _zone_ok(tz):
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(str(tz))
        return isinstance(tz, str)
    except (ZoneInfoNotFoundError, ValueError):
        return False


def port_of(lab):
    return (lab.data.get("portal") or {}).get("port", DEFAULT_PORT)
