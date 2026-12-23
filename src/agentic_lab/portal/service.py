"""`lab portal serve`: the portal as a system service, as its own Unix user (lab-portal),
listening on 127.0.0.1 behind `tailscale serve` (HTTPS on the tailnet, and who's viewing).

    ~/.config/agentic-lab/github-token      reads the content's repository
    ~/.config/agentic-lab/sources.yaml      {source: key}: the gateway's keys
    ~/.local/state/agentic-lab/portal/      the repository and its snapshots; kv.sqlite, the
                                            store, and kv-backups/, its daily copies
"""
import json
import os
import threading

import yaml

from ..registry import load as load_lab
from .app import app
from .content import Content
from .kv import KV, snapshot_loop

CONFIG = "~/.config/agentic-lab"
STATE = "~/.local/state/agentic-lab/portal"


def _read(path):
    try:
        with open(os.path.expanduser(path)) as f:
            return f.read()
    except FileNotFoundError:
        return None


def keys_of(text):
    """sources.yaml: {source: key}; an s3 source's key is its JSON {access_key_id, ...}."""
    out = {}
    for s, k in (yaml.safe_load(text or "") or {}).items():
        if not k:
            continue
        k = str(k).strip()
        if k.startswith("{"):
            try:
                k = json.loads(k)
            except ValueError:
                continue
        out[s] = k
    return out


def build(lab_path, config=CONFIG, state=STATE):
    """(the app, its Content, its KV)."""
    lab = load_lab(lab_path)
    portal = lab.data.get("portal") or {}
    c = portal.get("content") or {}
    token = (_read(f"{config}/github-token") or "").strip() or None
    os.makedirs(os.path.expanduser(state), mode=0o700, exist_ok=True)
    content = Content(os.path.expanduser(state), c.get("repo", ""), c.get("branch", "main"),
                      c.get("path", "portal"), token=token)
    keys = keys_of(_read(f"{config}/sources.yaml"))
    kv = KV(os.path.join(os.path.expanduser(state), "kv.sqlite"))
    return app(content, lab, sources=portal.get("sources") or {}, keys=keys, kv=kv), content, kv


def serve(lab_path, host="127.0.0.1", port=8790):
    import uvicorn
    web, content, kv = build(lab_path)
    stop = threading.Event()
    threading.Thread(target=content.loop, args=(stop,), daemon=True, name="portal-sync").start()
    threading.Thread(target=snapshot_loop, daemon=True, name="portal-kv-backup",
                     args=(kv, os.path.join(os.path.dirname(kv.path), "kv-backups"), stop)).start()
    try:
        # proxy_headers off: tailscale serve sends X-Forwarded-For with the viewer's tailnet
        # address, and uvicorn would make that the client (it trusts 127.0.0.1); the portal
        # trusts Tailscale-User-Login only from 127.0.0.1, so every viewer was anonymous
        uvicorn.run(web, host=host, port=port, log_level="warning", access_log=False,
                    proxy_headers=False)
    finally:
        stop.set()
