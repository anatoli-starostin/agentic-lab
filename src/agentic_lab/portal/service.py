"""`lab portal serve`: the portal as a system service, as its own Unix user (lab-portal),
listening on 127.0.0.1 behind `tailscale serve` (HTTPS on the tailnet, and who's viewing).

    ~/.config/agentic-lab/agent-tokens.yaml   {agent: token}: who may publish
    ~/.config/agentic-lab/sources.yaml        {source: key}: the gateway's keys
    ~/.local/state/agentic-lab/portal/        the entries
"""
import os

import yaml

from ..registry import load as load_lab
from .app import app
from .store import Store

CONFIG = "~/.config/agentic-lab"
STATE = "~/.local/state/agentic-lab/portal"
PORT = 8790


def _yaml(path):
    try:
        with open(os.path.expanduser(path)) as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


def build(lab_path, config=CONFIG, state=STATE):
    lab = load_lab(lab_path)
    portal = lab.data.get("portal") or {}
    tokens = {t: a for a, t in _yaml(f"{config}/agent-tokens.yaml").items() if t}
    keys = {s: str(k).strip() for s, k in _yaml(f"{config}/sources.yaml").items() if k}
    store = Store(os.path.expanduser(state))
    return app(store, lab, tokens, sources=portal.get("sources") or {}, keys=keys)


def serve(lab_path, host="127.0.0.1", port=PORT):
    import uvicorn
    uvicorn.run(build(lab_path), host=host, port=port, log_level="warning", access_log=False)
