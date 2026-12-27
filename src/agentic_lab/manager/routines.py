"""A manager's own initiative (lab.yaml, on a manager):

- `instructions`: the admins' words for this one manager (its purpose, how it works),
  added to its system prompt after the lab's agent_notes.
- `loops`: it works on its own, nobody asking, around the clock: `{name, prompt, channel,
  pause_min, idle_min}`. A run is a turn of its own (a fresh session; its memory carries
  what it learnt) for the manager's own `human` (its seat, permission bible, approver),
  e.g. "take the next item of your task list and work on it". When a run ends the next
  starts `pause_min` later; after a run that found nothing to do (it replied <idle>),
  `idle_min` later. What it says goes to `channel` (a Slack channel id), unless it has
  nothing to say (<silent>, <idle>, even with words of its own around them). One run at a time per loop; when the next is due is
  kept on disk, so a restart doesn't make it run early. The loops are OFF until its
  controller starts them, in their DM with it (the `work_loop` tool, only there): the
  member whose seat it runs on, or that seat's approver when the seat has no Slack. On
  or off is kept on disk; each switch is said in the loops' channels.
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

IDLE = "<idle>"         # a loop's run found nothing to do: the longer pause
SILENT = "<silent>"     # it did something, nothing worth posting (slackio.SILENT)
MAX_INSTRUCTIONS = 8000  # characters: it's in every one of its sessions' system prompt
MAX_DM = 3000           # characters of one DM
TICK_S = 30
_LOOP = {"name": str, "prompt": str, "channel": str, "pause_min": int, "idle_min": int}
_LOOP_REQUIRED = ("name", "prompt", "channel")
DEFAULT_PAUSE_MIN, DEFAULT_IDLE_MIN = 2, 15


def check_agent(a):
    """[(where, message)] for a manager's instructions, loops and dm_members."""
    out = []
    ins = a.get("instructions")
    if isinstance(ins, str):
        if not ins.strip():
            out.append(("instructions", "is empty: leave it out instead"))
        elif len(ins) > MAX_INSTRUCTIONS:
            out.append(("instructions", f"is {len(ins)} characters; keep it under "
                                        f"{MAX_INSTRUCTIONS} (link to a document for more)"))
    names = set()
    loops = a.get("loops")
    for i, r in enumerate(loops if isinstance(loops, list) else []):
        w = f"loops[{i}]"
        if not isinstance(r, dict):
            out.append((w, "must be a mapping {name, prompt, channel, pause_min, idle_min}"))
            continue
        for k, t in _LOOP.items():
            v = r.get(k)
            if (v is None and k in _LOOP_REQUIRED) or (
                    v is not None and (not isinstance(v, t) or isinstance(v, bool))):
                out.append((w, f"needs {k} ({t.__name__})"))
        for k in set(r) - set(_LOOP):
            out.append((w, f"unknown key {k!r}"))
        p, idle = _pauses(r)
        if isinstance(p, int) and not 0 <= p <= 1440:
            out.append((w, "pause_min must be between 0 and 1440"))
        if isinstance(idle, int) and isinstance(p, int) and not p <= idle <= 1440:
            out.append((w, "idle_min must be between pause_min and 1440"))
        if isinstance(r.get("name"), str):
            if not r["name"] or not r["name"].replace("-", "").isalnum():
                out.append((w, "name: letters, digits and '-'"))
            if r["name"] in names:
                out.append((w, f"name {r['name']!r} twice"))
            names.add(r["name"])
        if isinstance(r.get("prompt"), str) and not r["prompt"].strip():
            out.append((w, "prompt is empty"))
    flat = a.get("flat_channels")
    if isinstance(flat, list) and not all(
            isinstance(c, str) and c[:1] in "CG" and c.isalnum() for c in flat):
        out.append(("flat_channels", "a list of Slack channel ids (C… or G…)"))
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


def _pauses(r):
    return (r.get("pause_min", DEFAULT_PAUSE_MIN),
            r.get("idle_min", max(DEFAULT_IDLE_MIN, r.get("pause_min", DEFAULT_PAUSE_MIN))
                  if isinstance(r.get("pause_min", 0), int) else None))


def quiet(reply):
    """IDLE or SILENT when a run's reply says it has nothing to post, else None. A reply
    that starts or ends with the marker counts too ("Nothing new since 20:07. <idle>"):
    the words around it are its own reasoning, not news for the channel."""
    text = (reply or "").strip()
    for marker in (IDLE, SILENT):
        if text == marker or text.startswith(marker) or text.endswith(marker):
            return marker
    return None


def run_prompt(r, now=None, members=()):
    """`members`: [(name, slack user id)], whom it may @-mention in its channel."""
    now = now or dt.datetime.now(dt.timezone.utc)
    who = ""
    if members:
        who = ("\nTo address members in your channel, mention them (they're notified; a "
               "plain name isn't): " + ", ".join(f"{n} <@{u}>" for n, u in members) + ". "
               "They answer by mentioning you, in a thread of your message.\n")
    return (f"[lab] Your own work (\"{r['name']}\"), {now:%Y-%m-%d %H:%M} UTC. Nobody asked "
            "for this turn: you work on your own, around the clock, as your instructions say. "
            "Your next turn like this starts a few minutes after this one ends, so do one "
            "meaningful step and leave the list in order for the next. What you reply is "
            f"posted in your channel: say only what people should know. If there's nothing "
            f"worth saying, reply {SILENT} alone; if there was nothing to do, reply {IDLE} "
            f"alone (you then rest longer). Never explain a {SILENT} or {IDLE}: a reply with "
            "either of them in it isn't posted at all. Approvals in this turn are decided for your own "
            "seat (its permission bible); what it doesn't settle isn't run.\n" + who + "\n"
            + r["prompt"])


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
    """Whether its loops are on (off until its controller starts them), who switched them
    and when, and when each may run next (time.time()); on disk, so a restart keeps it."""
    running = None          # {loop name: its run going now} (the loop's, not on disk)

    @property
    def on(self):
        return bool((self.data.get("_switch") or {}).get("on"))

    def switch(self, on, by, now):
        self.data["_switch"] = {"on": bool(on), "by": by, "at": now}
        if on:                          # started: the first run at once
            for k in [k for k in self.data if not k.startswith("_")]:
                del self.data[k]
        self.save()

    def due(self, loops, now):
        if not self.on:
            return []
        return [r for r in loops if now >= float(self.data.get(r["name"]) or 0)]

    def next_at(self, name, at):
        self.data[name] = at
        self.save()

    def busy(self):
        return [n for n, t in (self.running or {}).items() if not t.done()]


class DMLog(_JsonFile):
    """How many DMs it sent each member, per UTC day (the last few days kept)."""

    def count(self, member, day):
        return int((self.data.get(day) or {}).get(member) or 0)

    def add(self, member, day):
        self.data.setdefault(day, {})[member] = self.count(member, day) + 1
        for d in sorted(self.data)[:-7]:
            del self.data[d]
        self.save()


async def loop(loops, run, schedule, stop, clock=time.time, tick_s=TICK_S):
    """Run each loop when due: `run(loop)` is a coroutine returning True when the run found
    nothing to do. One run at a time per loop; the next is due its pause after it ends.
    Nothing runs while the loops are off (Schedule.switch); a run going on when they're
    switched off finishes."""
    running = schedule.running = {}

    async def one(r):
        idle = False
        try:
            idle = bool(await run(r))
        except Exception:
            log.exception("loop %s failed", r.get("name"))
        pause, idle_pause = _pauses(r)
        schedule.next_at(r["name"], clock() + 60 * (idle_pause if idle else pause))

    while not stop.is_set():
        now = clock()
        for r in schedule.due(loops, now):
            t = running.get(r["name"])
            if t is not None and not t.done():
                continue                # still going: one at a time
            running[r["name"]] = asyncio.create_task(one(r))
        try:
            await asyncio.wait_for(stop.wait(), tick_s)
        except asyncio.TimeoutError:
            pass
    for t in running.values():
        t.cancel()


def controller(lab, agent_id):
    """Who may start and stop a manager's loops: its member, or its seat's approver."""
    human = (lab.agents.get(agent_id) or {}).get("human")
    return (lab.humans.get(human) or {}).get("approver") or human
