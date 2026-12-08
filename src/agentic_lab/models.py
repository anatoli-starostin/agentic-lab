"""Which Claude model each agent runs (#135), changed from Slack without a deploy.

- lab.yaml's `model:` (an agent's, or its pool's) is the default; without one, Claude Code's
  own default for the seat.
- The secretary keeps overrides (`models.json`, `Overrides`): {agent: {model, since, by,
  until?}}. An override wins while it's set; `until` ends it by itself; a reset removes it.
- The secretary pushes an agent's override to it (a worker's `set_model` tool, a manager's
  /v1/model, its own token only) and keeps them in line every round (`mismatches`), so a
  stopped agent gets it when it's back. The agent keeps it in a file (`Choice`): a restart
  doesn't lose it. It applies from the next task or conversation turn, never mid-session.
- Only the models lab.yaml lists (`models:`, default ALLOWED) may be chosen; aliases
  ("opus", "sonnet 5.5") name one of them.
"""
import contextlib
import datetime as dt
import fcntl
import json
import os
import re

ALLOWED = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
FAMILIES = ("opus", "sonnet", "haiku", "fable")


def _now():
    return dt.datetime.now(dt.timezone.utc)


def allowed(lab):
    """The models a member may choose (lab.yaml `models:`, else ALLOWED)."""
    return tuple((lab.data or {}).get("models") or ALLOWED)


def resolve(lab, name):
    """The model id `name` stands for: an allowed id, or an alias (`opus`, `Sonnet 5.5`,
    `claude-opus`): the allowed model of that family (the newest listed first). ValueError
    with the choices otherwise."""
    ok = allowed(lab)
    n = re.sub(r"[\s_.]+", "-", str(name or "").strip().lower())
    if n in ok:
        return n
    n = n.removeprefix("claude-")
    for m in ok:                                    # sonnet-5-5 / 5-5-sonnet
        if n and (m.removeprefix("claude-") == n):
            return m
    fam = next((f for f in FAMILIES if f in n.split("-")), None)
    if fam:
        ver = "-".join(p for p in n.split("-") if p != fam)
        hits = [m for m in ok if f"-{fam}" in m and (not ver or m.endswith(f"-{ver}"))]
        if hits:
            return hits[0]
    raise ValueError(f"{name!r} isn't a model this lab allows: {', '.join(ok)} "
                     "(or opus, sonnet, haiku)")


def short(model):
    """`claude-opus-5-5` -> `Opus 5.5` (for people)."""
    if not model:
        return "Claude Code's default"
    m = re.match(r"claude-([a-z]+)-(\d+)-(\d+)$", model)
    return f"{m.group(1).capitalize()} {m.group(2)}.{m.group(3)}" if m else model


def label(report):
    """An agent's model as its health or status reports it, for the views: `Opus 5.5
    (chosen)` for an override, `Sonnet 5.5` for lab.yaml's ("" if it didn't say)."""
    if not isinstance(report, dict):
        return ""
    return short(report.get("model")) + (" (chosen)" if report.get("override") else "")


def default(lab, agent):
    """The agent's model from lab.yaml (None: Claude Code's default for its seat)."""
    return (lab.agents.get(agent) or {}).get("model")


# ── the agent's side ────────────────────────────────────────────────────────

class Choice:
    """The model this agent runs: the secretary's override if it set one (kept in `path`, a
    restart keeps it), else lab.yaml's. Read at every task or turn start: a change applies
    from the next one."""

    def __init__(self, path, default=None, allowed=ALLOWED):
        self.path, self.default, self.allowed = path, default, tuple(allowed)

    @property
    def override(self):
        try:
            with open(self.path) as f:
                m = json.load(f).get("model")
            return m if isinstance(m, str) and m in self.allowed else None
        except (OSError, ValueError, AttributeError):
            return None

    def __call__(self):
        return self.override or self.default

    def set(self, model):
        """`model`: an allowed id, or None/"" (back to lab.yaml's)."""
        if model and model not in self.allowed:
            raise ValueError(f"{model!r} isn't allowed here ({', '.join(self.allowed)})")
        if not model:
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.path)
            return
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"model": model, "at": _now().isoformat(timespec="seconds")}, f)
        os.replace(tmp, self.path)

    def report(self):
        """For the secretary (health, status): what it runs and why."""
        o = self.override
        return {"model": o or self.default, "default": self.default, "override": o}


# ── the secretary's side ────────────────────────────────────────────────────

class Overrides:
    """{agent: {"model", "since", "by", "until"?}} in `path`, changed under a lock."""

    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)

    def _load(self):
        try:
            with open(self.path) as f:
                return dict(json.load(f).get("agents") or {})
        except (OSError, ValueError, AttributeError):
            return {}

    @contextlib.contextmanager
    def _locked(self):
        with open(self.path + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                d = self._load()
                before = json.dumps(d, sort_keys=True)
                yield d
                if json.dumps(d, sort_keys=True) != before:
                    tmp = f"{self.path}.{os.getpid()}.tmp"
                    with open(tmp, "w") as f:
                        json.dump({"agents": d}, f, indent=1)
                    os.replace(tmp, self.path)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def read(self, now=None):
        """The overrides in force (an expired one isn't, even before `expire` drops it)."""
        with self._locked() as d:
            return {a: dict(v) for a, v in d.items() if not _ended(v, now)}

    def set(self, agents, model, by, until=None, now=None):
        since = (now or _now()).isoformat(timespec="seconds")
        with self._locked() as d:
            for a in agents:
                d[a] = {"model": model, "since": since, "by": by,
                        **({"until": until} if until else {})}

    def reset(self, agents):
        """Removes their overrides; returns the agents that had one."""
        with self._locked() as d:
            return [a for a in agents if d.pop(a, None) is not None]

    def expire(self, now=None):
        """Drops the overrides whose `until` has passed; returns {agent: the old one}."""
        with self._locked() as d:
            gone = {a: v for a, v in d.items() if _ended(v, now)}
            for a in gone:
                del d[a]
        return gone


def _ended(v, now=None):
    try:
        return bool(v.get("until")) and dt.datetime.fromisoformat(v["until"]) <= (now or _now())
    except (TypeError, ValueError):
        return False


def mismatches(lab, overrides, snapshot):
    """[(agent, the override it should hold, or None)] for the reachable workers and managers
    whose own word (`model.override` in their health or status) differs. An agent that
    doesn't report one (an older one) is left alone."""
    agents = (snapshot or {}).get("agents") or {}
    out = []
    for aid, a in lab.agents.items():
        if a.get("role") not in ("worker", "manager"):
            continue
        s = agents.get(aid) or {}
        if not s.get("up") or not isinstance(s.get("model"), dict):
            continue
        want = (overrides.get(aid) or {}).get("model")
        if want not in allowed(lab):        # lab.yaml no longer lists it: its default
            want = None
        if s["model"].get("override") != want:
            out.append((aid, want))
    return out
