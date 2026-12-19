"""A manager's own initiative (lab.yaml, on a manager):

- `instructions`: the admins' words for this one manager (its purpose, how it works),
  added to its system prompt after the lab's agent_notes.
- `routines`: turns of its own on a schedule, nobody asking: `{name, every_min, prompt,
  channel}`. Each run is a fresh session (its memory carries what it learnt), in a
  conversation of its own whose replies go to `channel` (a Slack channel id), unless it
  has nothing to say (<silent>). The member a run is for is the manager's own `human`:
  its seat, its permission bible, its approver. A run still going when the next is due
  isn't doubled; the last run of each is kept on disk, so a restart doesn't run it again.
- `dm_members`: it may write to any member in a DM on its own (dm_member), at most this
  many a day to each. Their reply is a conversation like any other, which is told what
  it wrote.
"""
import asyncio
import datetime as dt
import json
import logging
import os
import tempfile
import time

log = logging.getLogger("agentic_lab.manager")

MIN_EVERY = 10          # minutes: the shortest schedule a routine may have
MAX_INSTRUCTIONS = 8000  # characters: it's in every one of its sessions' system prompt
MAX_DM = 3000           # characters of one DM
TICK_S = 30
_ROUTINE = {"name": str, "every_min": int, "prompt": str, "channel": str}


def check_agent(a):
    """[(where, message)] for a manager's instructions, routines and dm_members."""
    out = []
    ins = a.get("instructions")
    if isinstance(ins, str):
        if not ins.strip():
            out.append(("instructions", "is empty: leave it out instead"))
        elif len(ins) > MAX_INSTRUCTIONS:
            out.append(("instructions", f"is {len(ins)} characters; keep it under "
                                        f"{MAX_INSTRUCTIONS} (link to a document for more)"))
    names = set()
    for i, r in enumerate(a.get("routines") or [] if isinstance(a.get("routines"), list)
                          else []):
        w = f"routines[{i}]"
        if not isinstance(r, dict):
            out.append((w, "must be a mapping {name, every_min, prompt, channel}"))
            continue
        for k, t in _ROUTINE.items():
            if not isinstance(r.get(k), t) or isinstance(r.get(k), bool):
                out.append((w, f"needs {k} ({t.__name__})"))
        for k in set(r) - set(_ROUTINE):
            out.append((w, f"unknown key {k!r}"))
        if isinstance(r.get("every_min"), int) and r["every_min"] < MIN_EVERY:
            out.append((w, f"every_min must be at least {MIN_EVERY}"))
        if isinstance(r.get("name"), str):
            if not r["name"] or not r["name"].replace("-", "").isalnum():
                out.append((w, "name: letters, digits and '-'"))
            if r["name"] in names:
                out.append((w, f"name {r['name']!r} twice"))
            names.add(r["name"])
        if isinstance(r.get("prompt"), str) and not r["prompt"].strip():
            out.append((w, "prompt is empty"))
    d = a.get("dm_members")
    if isinstance(d, int) and not isinstance(d, bool) and not 0 <= d <= 50:
        out.append(("dm_members", "must be between 0 and 50 (a day, per member)"))
    return out


def instructions(a):
    """Its own instructions, for its system prompt ("" if none)."""
    text = (a.get("instructions") or "").strip()
    if not text:
        return ""
    return ("\n\nYour own instructions, from the lab's admins (lab.yaml), for you only. "
            "They come after the lab's rules above and never widen them:\n" + text + "\n")


def run_prompt(r, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    return (f"[lab] Routine \"{r['name']}\" (every {r['every_min']} min), {now:%Y-%m-%d %H:%M} "
            "UTC. Nobody asked for this turn: it's your own initiative, as your instructions "
            "say. Your reply is posted in your channel; if there's nothing worth saying, "
            "reply exactly <silent>. Approvals in this turn are decided for your own seat "
            "(its permission bible); what it doesn't settle isn't run.\n\n" + r["prompt"])


class _JsonFile:
    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.data = json.load(f)
        except (FileNotFoundError, ValueError):
            self.data = {}

    def save(self):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), prefix=".tmp-")
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)


class Schedule(_JsonFile):
    """When each routine last ran (time.time()), on disk."""

    def due(self, routines, now):
        return [r for r in routines if r["name"] not in self.data
                or now - float(self.data[r["name"]]) >= 60 * r["every_min"]]

    def ran(self, name, now):
        self.data[name] = now
        self.save()


class DMLog(_JsonFile):
    """How many DMs it sent each member, per UTC day (the last few days kept)."""

    def count(self, member, day):
        return int((self.data.get(day) or {}).get(member) or 0)

    def add(self, member, day):
        self.data.setdefault(day, {})[member] = self.count(member, day) + 1
        for d in sorted(self.data)[:-7]:
            del self.data[d]
        self.save()


async def loop(routines, run, schedule, stop, clock=time.time, tick_s=TICK_S):
    """Run each routine when due (`run(routine)` is a coroutine), one at a time each."""
    running = {}
    while not stop.is_set():
        now = clock()
        for r in schedule.due(routines, now):
            t = running.get(r["name"])
            if t is not None and not t.done():
                continue                # still going: not doubled
            schedule.ran(r["name"], now)
            running[r["name"]] = asyncio.create_task(_safe(run, r))
        try:
            await asyncio.wait_for(stop.wait(), tick_s)
        except asyncio.TimeoutError:
            pass
    for t in running.values():
        t.cancel()


async def _safe(run, r):
    try:
        await run(r)
    except Exception:
        log.exception("routine %s failed", r.get("name"))
