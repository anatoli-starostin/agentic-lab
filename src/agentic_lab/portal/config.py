"""lab.yaml's `portal:`.

    portal:
      host: ds-portal              # where it runs (a host in hosts:), behind tailscale serve
      port: 8790                   # on 127.0.0.1 there (default 8790)
      links:                       # cards for pages that live elsewhere
      - {title: Lab dashboard, url: "http://…:8774", description: "..."}
      sources:                     # the gateway: read-only, the key added by the portal
        wandb: {url: "https://api.wandb.ai", auth: wandb}   # key: service:portal-wandb api-key
"""
import re

from .app import AUTH_KINDS

_SOURCE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")


def check(portal, hosts):
    """[(where, message)]."""
    out = []
    if not isinstance(portal, dict):
        return [("portal", "must be a mapping {host, port, links, sources}")]
    for k in set(portal) - {"host", "port", "links", "sources"}:
        out.append(("portal", f"unknown key {k!r}"))
    if portal.get("host") not in hosts:
        out.append(("portal.host", f"{portal.get('host')!r} is not in hosts"))
    port = portal.get("port", 8790)
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
        out.append(("portal.port", "a port from 1024 to 65535"))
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
        return out + [("portal.sources", "a mapping {name: {url, auth}}")]
    for name, src in sources.items():
        where = f"portal.sources.{name}"
        if not _SOURCE.match(str(name)):
            out.append((where, "name: lowercase letters, digits and '-'"))
        if not (isinstance(src, dict) and isinstance(src.get("url"), str)
                and src["url"].startswith("https://")):
            out.append((where, "needs url: https://…"))
            continue
        if src.get("auth", "none") not in AUTH_KINDS:
            out.append((where, f"auth: one of {AUTH_KINDS}"))
        for k in set(src) - {"url", "auth"}:
            out.append((where, f"unknown key {k!r}"))
    return out


def port_of(lab):
    return (lab.data.get("portal") or {}).get("port", 8790)
