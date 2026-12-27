"""`lab manager serve <agent>`: a manager as a system service (DESIGN.md §4.3).

Runs as the manager's own Unix user. Its secrets (readable by the service, never by the
agent):

    ~/.config/agentic-lab/slack.env            the manager's Slack app: SLACK_BOT_TOKEN, SLACK_APP_TOKEN
    ~/.config/agentic-lab/workers.yaml         {worker-id: token} to reach workers
    ~/.config/agentic-lab/broker.yaml          {url, token} for approvals
    ~/.config/agentic-lab/claude-oauth-token   the seat token
    ~/.config/agentic-lab/monitor-token        the secretary's token for /v1/status
    ~/.config/agentic-lab/secretary.yaml       {url, token}: asking the secretary for the
                                               member (power on, shared VMs; #132)
"""
import asyncio
import datetime as dt
import logging
import os
import signal
import time
from types import SimpleNamespace

import yaml

from .. import agent_notes as AN
from .. import github as GH
from ..broker.service import _env_file
from ..eventlog import EventLog
from ..live import Live, processes
from ..registry import load as load_lab
from ..slackio import SILENT, SlackIO
from ..worker.approver import BrokerApprover
from ..worker.runner import NoChannelApprover
from ..worker.service import _read_secret
from ..worker.usage import UsageLog, probe_loop, probe_now
from .brain import TURN_BUDGET_S, Brain, guest_notice
from . import followup as F
from . import routines as RT
from .followup import CANCEL_AFTER_S, checkin_prompt, finished_prompt, follow, ready_prompt
from .memory import Memory
from .state import Conversation, ManagerState
from .tools import BrokerClient, SecretaryClient
from .workers import CHECK_CONNECT_S, WorkerError, Workers

CONFIG = "~/.config/agentic-lab"
STATE = "~/.local/state/agentic-lab"
log = logging.getLogger("agentic_lab.manager")


def compose(lab, msg, guest_thread=None):
    """The prompt for one Slack message. `guest_thread`: for a guest's turn in a shared
    thread, the thread as everyone sees it (its own session starts from that)."""
    who = (lab.humans.get(msg.human) or {}).get("name") or msg.human
    parts = []
    if guest_thread is not None:
        parts.append("The thread so far (what everyone in it can see):\n" +
                     ("\n".join(guest_thread) or "(nothing yet)"))
    elif msg.history:
        parts.append("Earlier in this thread (before you were mentioned):\n" +
                     "\n".join(msg.history))
    if guest_thread is None and getattr(msg, "channel_recent", None):
        parts.append("Recent messages in this channel, before this one (more with "
                     "read_channel):\n" + "\n".join(msg.channel_recent))
    parts.append(f"[{who} ({msg.human})]: {msg.text}")
    if msg.files:
        parts.append("Attached files, saved in your working folder: " + ", ".join(msg.files))
    if not msg.mentioned:
        parts.append(f"(This thread message wasn't addressed to you. Answer only if it's "
                     f"useful from you; otherwise reply exactly {SILENT}.)")
    return "\n\n".join(parts)


MEANWHILE_MAX = 20      # guest lines kept for the owner's next turn
LAB_NOTES_MAX = 10      # the lab's notes kept for a conversation's next turn

CATCH_UP = ("[lab] While you weren't running, these direct messages came here (oldest "
            "first; you haven't seen or answered them). Answer them along with the new one "
            "where they still need it:\n")

BUSY = ("Still working on the previous message here; I'll read this right after "
        "(a few minutes at most).")



def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

class Manager:
    pool = None         # the shared VMs, as the secretary last said ({at, rows}; pool.py)
    watching = None     # {conversation: {task id: quiet since}} during watchdog turns

    def __init__(self, lab, agent_id, slack, brain, workers, broker, state, memory, workdir):
        self.lab, self.agent_id = lab, agent_id
        self.slack, self.brain, self.workers, self.broker = slack, brain, workers, broker
        self.state, self.memory, self.workdir = state, memory, workdir
        self._caught_up = set()         # DMs caught up on since this manager started
        self._locks = {}
        self._told_busy = set()         # conversations told "still working" this busy spell
        self.started_at, self.last_turn_at = _now(), None
        self.pool = {}
        self.secretary = None     # asking the secretary for the member (#132)

    def _conv_of(self, item):
        """The conversation a request came from: its task's (that member's), or, for this
        manager's own request, the one its turn was in. (conversation, task) or Nones."""
        t = self.state.tasks.get(item.get("task_id") or "")
        if t is not None and t.requester == item.get("human"):
            return self.state.conversations.get(t.conversation), t
        if not item.get("task_id") and item.get("agent") == self.agent_id:
            key = self.brain.asked_in.get(item.get("id"))
            return (self.state.conversations.get(key) if key else None), None
        return None, None

    async def judge_asked(self, item, judge):
        """The member's bible didn't settle a request (#133): the conversation it came from
        is told why at its next turn, so the manager can act on it (explain, change the
        request, or tell the member) instead of asking the same again."""
        conv, _ = self._conv_of(item)
        if conv is None:
            return
        about = item.get("about") or {}
        task = f", task {item['task_id']}" if item.get("task_id") else ""
        until = (f" (it times out at {judge['expires'][11:16]} UTC)"
                 if judge.get("expires") else "")
        where = (f"{item.get('human')}'s requests are in auto mode, so it wasn't run (the "
                 "agent was told). Rework it so the bible covers it, or leave it for them"
                 if judge.get("auto") else f"it's waiting for them in Lab Approvals{until}")
        note = (f"[lab] {_now()[11:16]} UTC: {item.get('agent')}'s request ("
                f"{about.get('what') or item.get('tool')}{task}) wasn't settled by "
                f"{item.get('human')}'s permission bible, so {where}. Why: "
                f"{judge.get('problem') or judge.get('reason')}")
        if judge.get("auto"):       # nobody else will come by: a turn now, not the next one
            task = asyncio.create_task(self._auto_turn(conv, item.get("human"), note))
            self._background = getattr(self, "_background", set())
            self._background.add(task)
            task.add_done_callback(self._background.discard)
            return
        conv.lab_notes = (conv.lab_notes + [note[:1500]])[-LAB_NOTES_MAX:]
        self.state.save()

    async def _auto_turn(self, conv, member, note):
        """In auto mode a request the bible didn't settle wasn't run, and nobody waits for
        the member: the manager gets a turn at once to rework it within their bible (or
        leave it for them), rather than at the conversation's next turn."""
        try:
            private = conv.channel.startswith("D")
            reply = await self._turn(conv, member, private, note + (
                "\n\nAuto mode: the member isn't waiting on this. If the work can go on in a "
                "way their bible covers (e.g. the step of their plan it skipped), have the "
                "worker do that now (note_to_task, or a new task); otherwise leave it for "
                "them. Say in a line what you did, or reply exactly <silent>."))
            if reply and reply.strip() != SILENT:
                await self.post(conv, reply)
        except Exception:
            log.exception("auto mode turn in %s failed", conv.key)

    async def judge_context(self, item):
        """What a request's judge reads besides the bible (#133): the task's full instruction
        and the Slack conversation the request came from (`_conv_of`)."""
        instruction = None
        conv, t = self._conv_of(item)
        if t is not None:
            try:
                view = await asyncio.wait_for(self.workers.call(
                    t.worker, "task_status", {"task_id": t.task_id}), 8)
                instruction = (view or {}).get("instruction")
            except Exception as e:
                log.debug("task %s for a judge: %s", t.task_id, e)
        read = getattr(self.slack, "for_judge", None)
        lines = []
        if conv is not None and read is not None:
            lines = await read(conv.channel, conv.thread_ts, f"{time.time():.6f}",
                               member=item.get("human"))
        facts = self.member_facts(item.get("human"))
        try:                # the GitHub repositories it touches, from GitHub (repos.py)
            from . import repos
            found = await repos.facts(" ".join(
                [str(item.get("detail") or "")]
                + [str(o.get("value")) for o in item.get("options") or []]))
            if found:
                facts = {**facts, "github": found}
        except Exception as e:
            log.debug("GitHub facts for %s: %s", item.get("id"), e)
        return {"instruction": instruction, "conversation": lines, "facts": facts}

    def member_facts(self, member):
        """The lab's facts about `member` for a judge (#133): their machines (the hosts of
        their own workers, shared VMs aside) and the shared VMs they hold now (the
        secretary's last word). From lab.yaml and the secretary, never from an agent."""
        lab = getattr(self, "lab", None)
        if lab is None or not member:
            return {}
        machines = []
        for w, a in lab.agents.items():
            host = a.get("host")
            if (a.get("role") == "worker" and a.get("human") == member and host
                    and a.get("access", "dedicated") == "dedicated"
                    and not lab.pool_of(host) and host not in machines):
                machines.append(host)
        held = [r.get("host") for r in (getattr(self, "pool", None) or {}).get("rows") or []
                if r.get("member") == member and r.get("host")]
        return {"machines": machines, "shared_vms": held}

    def activity(self):
        """What the secretary judges this manager's idleness by (#70): when it started, its
        last turn (set when a turn starts and again when it ends), turns going now, and
        tasks it still follows on workers."""
        return {"started_at": self.started_at, "last_turn_at": self.last_turn_at,
                "turns_in_progress": sum(lock.locked() for lock in self._locks.values()),
                "followed_tasks_open": len(self.state.open_tasks())}

    def now(self):
        """What it's doing right now (the web UI's live view): its turns going on, its
        Unix user's processes (a background command left running shows here)."""
        live = getattr(self.brain, "live", None)
        return {"turns": live.snapshot() if live is not None else [],
                "processes": processes()}

    def may_use(self, human):
        """Every lab member may talk to any manager; for a dedicated manager, other members
        are guests (is_guest): conversation only, no work."""
        return True, ""

    def is_guest(self, human):
        a = self.lab.agents[self.agent_id]
        return a.get("access", "dedicated") == "dedicated" and human != a.get("human")

    def mention(self, human):
        uid = (self.lab.humans.get(human) or {}).get("slack_user")
        return f"<@{uid}>" if uid else human

    async def describe_workers(self):
        """All workers checked at once, each given CHECK_CONNECT_S to answer: a stopped
        machine costs seconds, not the full call timeout, and never holds up the others.
        A worker on a shared VM says so, and whose the VM is (the secretary's last word)."""
        rows = {r.get("host"): r for r in (getattr(self, "pool", None) or {}).get("rows") or []}
        lab = getattr(self, "lab", None)

        def shared(w, d):
            host = (lab.agents.get(w) or {}).get("host") if lab is not None else None
            if not host or not lab.pool_of(host):
                return d
            r = rows.get(host) or {}
            mine = (lab.agents.get(w) or {}).get("human")
            d["shared_vm"] = {
                "host": host, "pool": lab.pool_of(host),
                "holder": r.get("member_name") or r.get("member"),
                "usable": r.get("member") == mine,
                "note": ("the VM is this member's now: tasks go here" if r.get("member") == mine
                         else "taken by another member" if r.get("member")
                         else "free: shared_vms claim gets it for the member")}
            return d

        async def one(w):
            try:
                h = await self.workers.call(w, "health_check", connect_timeout=CHECK_CONNECT_S)
                return shared(w, {"worker": w, "up": True, "tasks": h.get("tasks"),
                                  "gpu": h.get("gpu")})
            except WorkerError as e:
                if e.no_answer:
                    return shared(w, {"worker": w, "up": False,
                                      "error": f"no answer within {CHECK_CONNECT_S} s: its "
                                               "machine is most likely stopped (power "
                                               "starts it, if the member wants)"})
                return shared(w, {"worker": w, "up": False, "error": str(e)})
        return list(await asyncio.gather(*(one(w) for w in self.workers.known())))

    def shared_vms(self, member=None):
        """The shared VMs in words, as the secretary last said (pool.py)."""
        from ..secretary import pool as PL
        if not self.lab.pools():
            return "This lab has no shared VMs."
        p = self.pool or {}
        if not p.get("rows"):
            return ("The secretary hasn't said yet where the shared VMs stand (it does every "
                    "minute): ask it.")
        return (PL.describe(p["rows"], member) + f"\n(as of {p.get('at')}, from the "
                "secretary. To get one, or give one back: shared_vms claim / release, "
                "when the member asks.)")

    def _ctx(self, conv, requester, private):
        owner = self.lab.agents[self.agent_id].get("human")
        return SimpleNamespace(workers=self.workers, broker=self.broker, state=self.state,
                               conv=conv, requester=requester, private=private,
                               memory=self.memory, workdir=self.workdir, slack=self.slack,
                               describe_workers=self.describe_workers, lab=self.lab,
                               shared_vms=self.shared_vms,
                               cancel_guard=lambda task_id: self.cancel_guard(conv, task_id),
                               secretary=getattr(self, "secretary", None),
                               dm_member=(self.dm_member if self.dm_allowed() else None),
                               work_loop=(self.work_loop if self.controls_loops(
                                   requester, private) else None),
                               workspaces=self.workspaces,
                               guest=self.is_guest(requester),
                               owner_name=(self.lab.humans.get(owner) or {}).get("name") or owner,
                               # a seat with an approver: its own bible, whoever asks
                               bible_member=(owner if (self.lab.humans.get(owner) or {})
                                             .get("approver") else requester),
                               guest_name=(self.lab.humans.get(requester) or {}).get("name")
                               or requester)

    async def _catch_up(self, conv, ts):
        """A DM's new message `ts`: on the first one since this manager started, the DMs
        missed since the last one a turn saw (none if it never saw one here). Marks `ts`
        seen."""
        note, seen = "", conv.last_seen_ts
        if conv.key not in self._caught_up:
            self._caught_up.add(conv.key)
            missed = getattr(self.slack, "missed_dms", None)
            if seen is not None and missed is not None:
                lines = await missed(conv.channel, conv.thread_ts, seen, ts)
                if lines:
                    note = CATCH_UP + "\n".join(lines) + "\n\n"
        if seen is None or float(ts) > float(seen):
            conv.last_seen_ts = ts
            self.state.save()
        return note

    async def _turn(self, conv, requester, private, prompt, dm_ts=None):
        lock = self._locks.setdefault(conv.key, asyncio.Lock())
        async with lock:                # one turn at a time per conversation
            self.last_turn_at = _now()
            self._told_busy.discard(conv.key)
            conv.last_requester = requester
            ctx = self._ctx(conv, requester, private)
            if ctx.guest and not private:
                # a guest in the owner's thread: a session of its own, from what the thread
                # shows; never the owner's session (its tools' outputs, files, memory)
                ctx.conv = Conversation(f"{conv.key}#guest", conv.channel, conv.thread_ts)
                prompt = guest_notice(ctx.owner_name, ctx.guest_name) + "\n\n" + prompt
            elif not ctx.guest and conv.meanwhile:
                prompt = ("[lab] Meanwhile in this thread (guest turns):\n"
                          + "\n".join(conv.meanwhile) + "\n\n" + prompt)
                conv.meanwhile = []
                self.state.save()
            if not ctx.guest and getattr(conv, "lab_notes", None):   # e.g. a bible unsettled
                prompt = "\n".join(conv.lab_notes) + "\n\n" + prompt
                conv.lab_notes = []
                self.state.save()
            if dm_ts is not None:       # in turn order, so a DM is never marked seen early
                prompt = await self._catch_up(conv, dm_ts) + prompt
            try:
                reply = await self.brain.turn(ctx, prompt)
            except Exception as e:
                log.exception("turn failed in %s", conv.key)
                return f"Sorry, something went wrong on my side ({type(e).__name__})."
            finally:                    # idle counts from a turn's end (turns run to 5 min)
                self.last_turn_at = _now()
                await self._release_workspaces(conv)
            if ctx.guest and not private and reply and reply.strip() != SILENT:
                conv.meanwhile = (conv.meanwhile + [f"you (to {ctx.guest_name}, a guest): "
                                                    f"{reply[:500]}"])[-MEANWHILE_MAX:]
                self.state.save()
            return reply

    workspaces = None   # its git workspaces (workspace.py), if lab.yaml gives it some

    async def _release_workspaces(self, conv):
        """The turn ended: its worktrees are free; unpushed changes are noted for the
        conversation's next turn."""
        if self.workspaces is None:
            return
        try:
            note = await self.workspaces.release(conv.key)
        except Exception:
            log.exception("releasing the workspaces of %s failed", conv.key)
            return
        if note:
            conv.lab_notes = (conv.lab_notes + [note])[-LAB_NOTES_MAX:]
            self.state.save()

    async def _guest_thread(self, msg):
        """The thread before this message, as everyone sees it (first and last messages)."""
        history = getattr(self.slack, "thread_history", None)
        if history is None or msg.thread_ts is None:
            return msg.history or []
        return await history(msg.channel, msg.thread_ts, msg.ts)

    async def on_message(self, msg):
        conv = self.state.conversation(msg.channel, msg.thread_ts)
        if msg.mentioned:
            await self.slack.react(msg.channel, msg.ts, "eyes")
            lock = self._locks.get(conv.key)
            if lock is not None and lock.locked() and conv.key not in self._told_busy:
                self._told_busy.add(conv.key)       # once per busy spell, not per message
                await self.slack.post(conv.channel, conv.thread_ts, BUSY)
        if not msg.private and self.is_guest(msg.human):     # a guest in a shared thread
            prompt = compose(self.lab, msg, await self._guest_thread(msg))
            who = (self.lab.humans.get(msg.human) or {}).get("name") or msg.human
            conv.meanwhile = (conv.meanwhile + [f"{who} (guest): {msg.text[:500]}"]
                              )[-MEANWHILE_MAX:]
        else:
            prompt = compose(self.lab, msg)
        reply = await self._turn(conv, msg.human, msg.private, prompt,
                                 dm_ts=msg.ts if msg.private else None)
        if msg.mentioned:
            await self.slack.react(msg.channel, msg.ts, "eyes", add=False)
        await self.slack.post(conv.channel, conv.thread_ts, reply)

    async def post(self, conv, text):
        return await self.slack.post(conv.channel, conv.thread_ts, text)

    def folds_progress(self):
        """lab.yaml's fold_progress on this manager: long progress lines folded."""
        return bool((self.lab.agents.get(self.agent_id) or {}).get("fold_progress"))

    async def post_folded(self, conv, text, blocks):
        return await self.slack.post(conv.channel, conv.thread_ts, text, blocks=blocks)

    async def on_action(self, slack_user, human, action_id, value, where):
        """A click on one of its buttons: Details / Hide on a long progress line. Anyone
        who sees the thread may (it changes only how the line is shown); the line is
        rebuilt from the message's own text, so nothing is kept for it."""
        if action_id not in (F.PROGRESS_MORE, F.PROGRESS_LESS) or not where.get("ts"):
            return
        got = F.unfold(where.get("text") or "")
        if got is None:
            log.warning("%s clicked %s on a message that isn't a progress line: %r",
                        slack_user, action_id, (where.get("text") or "")[:60])
            return
        blocks = F.progress_blocks(*got, open=action_id == F.PROGRESS_MORE)
        await self.slack.edit(where["channel"], where["ts"], where["text"], blocks=blocks)

    async def edit(self, conv, ts, text):
        """Edit one of its messages in a conversation (the approval notes)."""
        edit = getattr(self.slack, "edit", None)
        if edit is not None and ts:
            await edit(conv.channel, ts, text)

    def approval_notes(self):
        """The follow-up's approval notes (followup.ApprovalNotes), with its broker."""
        if self.broker is None:
            return None
        from .followup import ApprovalNotes
        return ApprovalNotes(
            self.broker, self.post, self.edit,
            on=lambda h: bool((self.lab.humans.get(h) or {}).get("approvals_history")),
            name=lambda h: ((self.lab.humans.get(h) or {}).get("name") or h).split()[0])

    async def machine_ready(self, conv_key, member, text, ok=True):
        """The secretary says a machine this manager had powered on for `member` is ready
        (or failed, timed out; #134): a turn in the conversation that asked, so the work
        that needed it goes on (e.g. a task submitted now) or the member hears why not."""
        conv = self.state.conversations.get(conv_key)
        if conv is None or member not in self.lab.humans:
            log.warning("ready message for an unknown conversation %s / %s", conv_key, member)
            return
        private = conv.channel.startswith("D")
        reply = await self._turn(conv, member, private, ready_prompt(text, ok))
        await self.post(conv, reply)

    async def checkin(self, conv, task, view, why, since=None):
        """The watchdog's turn about a task that looks stuck (followup.stalled): the manager
        looks into it and acts, or stays silent; what it says is posted. During the turn
        that task can't be cancelled until it's been quiet CANCEL_AFTER_S (`cancel_guard`):
        a quiet task isn't a stuck one."""
        private = conv.channel.startswith("D")
        if self.watching is None:
            self.watching = {}
        watched = self.watching.setdefault(conv.key, {})
        watched[task.task_id] = since if since else time.time()
        try:
            reply = await self._turn(conv, task.requester, private,
                                     checkin_prompt(task, view, why))
        finally:
            watched.pop(task.task_id, None)
        if reply and reply.strip() != SILENT:
            await self.post(conv, reply)

    def cancel_guard(self, conv, task_id):
        """Why a watchdog turn may not cancel `task_id` yet (None: it may)."""
        since = ((self.watching or {}).get(conv.key) or {}).get(task_id)
        if since is None:
            return None
        quiet = time.time() - since
        if quiet < CANCEL_AFTER_S:
            return (f"not yet: it has been quiet {int(quiet // 60)} min, and a watchdog turn "
                    f"may cancel a task only after {CANCEL_AFTER_S // 60} min of quiet. "
                    "Nudge it with note_to_task instead (ask what it's doing, for progress "
                    "reports and more logging), or leave it.")
        return None

    async def work(self, r):
        """One run of its own work loop (routines.py): a fresh session in a conversation of
        its own, for its own seat; what it says is posted in the loop's channel. True when
        it found nothing to do."""
        key = f"loop:{r['name']}"
        conv = self.state.conversations.get(key)
        if conv is None or conv.channel != r["channel"]:
            conv = self.state.conversations[key] = Conversation(key, r["channel"], None)
        conv.session_id = None          # fresh each run: its memory carries what matters
        self.state.save()
        seat = self.lab.agents[self.agent_id].get("human")
        members = [((h or {}).get("name") or hid, h["slack_user"])
                   for hid, h in self.lab.humans.items() if (h or {}).get("slack_user")]
        reply = (await self._turn(conv, seat, False, RT.run_prompt(r, members=members))
                 or "").strip()
        q = RT.quiet(reply)
        if q == RT.IDLE:
            return True
        if reply and q is None:
            await self.post(conv, reply)
        return False

    schedule = None     # its loops' Schedule (routines.py), if it has loops

    def controls_loops(self, requester, private):
        """Its controller, in their DM with it, may start and stop its loops."""
        return (self.schedule is not None and private
                and requester == RT.controller(self.lab, self.agent_id))

    async def work_loop(self, action, by):
        """`work_loop`: status, start or stop its loops. Said in the loops' channels."""
        s = self.schedule
        loops = (self.lab.agents.get(self.agent_id) or {}).get("loops") or []
        if action in ("start", "stop"):
            on = action == "start"
            if s.on != on:
                s.switch(on, by, time.time())
                who = (self.lab.humans.get(by) or {}).get("name") or by
                note = (f"{who} started my own work: from now on I work on my own, around "
                        "the clock." if on else f"{who} stopped my own work: I work only "
                        "when someone asks me, until it's started again.")
                for ch in dict.fromkeys(r["channel"] for r in loops):
                    await self.slack.post(ch, None, note)
                events = getattr(self.brain, "events", None)
                if events is not None:
                    events.add("loop", f"{action} by {by}")
        sw = s.data.get("_switch") or {}
        when = (dt.datetime.fromtimestamp(sw["at"], dt.timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC") if sw.get("at") else None)
        state = ("ON" if s.on else "OFF") + (f" (switched by {sw.get('by')} at {when})"
                                             if when else " (never started)")
        busy = s.busy()
        return (f"Your own work loop is {state}. "
                + (f"A run is going on now: {', '.join(busy)}." if busy else "No run now.")
                + (" A run going on finishes; no new one starts." if not s.on and busy else ""))

    def dm_allowed(self):
        """How many DMs a day it may send each member on its own (0: none)."""
        return int((self.lab.agents.get(self.agent_id) or {}).get("dm_members") or 0)

    async def dm_member(self, member, text, asked_by, from_conv):
        """Write to `member` in a DM on its own (lab.yaml dm_members a day each). Their
        DM conversation is told what it wrote, so a reply is understood. Returns what
        happened, in words."""
        allowed = self.dm_allowed()
        h = self.lab.humans.get(member) or {}
        if not allowed:
            return "refused: this manager may not DM members on its own (lab.yaml dm_members)"
        if not h.get("slack_user") or member == self.lab.agents[self.agent_id].get("human"):
            return f"refused: {member!r} isn't a lab member with Slack"
        text = (text or "").strip()
        if not text or len(text) > RT.MAX_DM:
            return f"refused: the message must be 1 to {RT.MAX_DM} characters"
        day = _now()[:10]
        log_ = getattr(self, "dm_log", None)
        if log_ is not None and log_.count(member, day) >= allowed:
            return (f"refused: you already wrote to {member} {allowed} time(s) today (the "
                    "lab's limit). Put it in your next message to them, or wait for tomorrow.")
        channel = await self.slack.open_dm(h["slack_user"])
        await self.slack.post(channel, None, text)
        if log_ is not None:
            log_.add(member, day)
        conv = self.state.conversation(channel, None)
        conv.lab_notes = (conv.lab_notes + [
            f"[lab] {_now()[11:16]} UTC: you wrote to {member} here on your own (dm_member, "
            f"from {from_conv}, asked by {asked_by}): {text[:1200]}"])[-LAB_NOTES_MAX:]
        self.state.save()
        events = getattr(self.brain, "events", None)
        if events is not None:
            events.add("dm", text[:500], member=member, asked_by=asked_by)
        return f"sent to {member} in their DM"

    async def finished(self, conv, task, view):
        """The wrap-up of a finished task (posted by the follow-up, which retries a failed
        post without a new turn)."""
        private = conv.channel.startswith("D")
        return await self._turn(conv, task.requester, private, finished_prompt(task, view))


async def serve(lab_path, agent_id, host=None, port=None):
    lab = load_lab(lab_path)
    a = lab.agents.get(agent_id) or {}
    if a.get("role") != "manager":
        raise SystemExit(f"{agent_id!r} is not a manager in {lab_path}")
    slack_env = _env_file(_read_secret(f"{CONFIG}/slack.env"))
    if not (slack_env.get("SLACK_BOT_TOKEN") and slack_env.get("SLACK_APP_TOKEN")):
        raise SystemExit("no Slack tokens in ~/.config/agentic-lab/slack.env")
    worker_tokens = yaml.safe_load(_read_secret(f"{CONFIG}/workers.yaml") or "") or {}
    workers = Workers({w: lab.worker_url(w) for w in worker_tokens if w in lab.agents},
                      worker_tokens)
    broker_cfg = yaml.safe_load(_read_secret(f"{CONFIG}/broker.yaml") or "") or {}
    if broker_cfg.get("url") and broker_cfg.get("token"):
        broker = BrokerClient(broker_cfg["url"], broker_cfg["token"])
        approver = BrokerApprover(broker_cfg["url"], broker_cfg["token"])
    else:
        log.warning("no broker configured: writes outside the sandbox will be denied")
        broker, approver = None, NoChannelApprover()
    from .. import member_env as ME
    env = ME.read(STATE)        # its member's own keys (member_env.py): the lab's below win
    member_keys = sorted(env)   # named in its system prompt (agent_notes.py)
    seat = _read_secret(f"{CONFIG}/claude-oauth-token")
    if seat:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = seat
    env.update(GH.env_for(lab, agent_id))      # its GitHub bot, if it has one

    workdir = os.path.expanduser(a.get("workdir", "~/work"))
    os.makedirs(workdir, exist_ok=True)
    from .. import safefs
    safefs.pin(workdir)         # resolved once: its file operations stay there
    tmpdir = lab.agent_tmpdir(agent_id)      # hosts with readers: a tmp they can find (#43)
    if tmpdir:
        os.makedirs(tmpdir, exist_ok=True)
        env["TMPDIR"] = tmpdir
    state_root = os.path.expanduser(STATE)
    state = ManagerState(state_root)
    memory = Memory(os.path.join(state_root, "memory"), shared=a.get("access") == "shared",
                    workdir=workdir)
    moved = memory.migrate()            # the lab's old notes, into Claude Code's memory
    if moved:
        log.info("moved the old notes %s into the members' memory", ", ".join(moved))
    usage = UsageLog(os.path.join(state_root, "usage.json"))
    events = EventLog(os.path.join(state_root, "events"))
    events.prune()

    def settings_for(grants):
        return lab.agent_settings(agent_id, extra_grants=grants,
                                  now=dt.datetime.now(dt.timezone.utc))

    from .. import models as MD
    # lab.yaml's model, or the one the secretary chose for it (#135): read at each turn
    choice = MD.Choice(os.path.join(state_root, "model.json"), default=a.get("model"),
                       allowed=MD.allowed(lab))
    brain = Brain(lab.display_name(agent_id), lab.name, workdir, settings_for,
                  approver=approver, model=choice, env=env, usage=usage, events=events,
                  prompt_extra=lambda: (GH.instructions(lab, agent_id)
                                        + AN.instructions(lab, member_keys)
                                        + RT.instructions(a)),
                  turn_budget_s=60 * a.get("turn_budget_min", TURN_BUDGET_S // 60),
                  live=Live())
    members = {(h or {}).get("slack_user"): hid for hid, h in lab.humans.items()
               if (h or {}).get("slack_user")}
    mgr = Manager(lab, agent_id, None, brain, workers, broker, state, memory, workdir)
    mgr.secretary = SecretaryClient.from_config(_read_secret(f"{CONFIG}/secretary.yaml"))
    slack = SlackIO(slack_env["SLACK_BOT_TOKEN"], slack_env["SLACK_APP_TOKEN"], members,
                    mgr.may_use, mgr.on_message, os.path.join(workdir, "inbox"),
                    engaged=state.engaged, on_action=mgr.on_action,
                    flat=a.get("flat_channels") or ())
    mgr.slack = slack

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await slack.start()
    log.info("manager %s (%s): %d worker(s), broker=%s, %d member(s) known",
             agent_id, lab.display_name(agent_id), len(workers.known()), bool(broker),
             len(members))
    GH.start(lab, agent_id, stop)       # a GitHub App identity: keep its token fresh
    follower = asyncio.create_task(follow(
        state, workers, mgr.post, mgr.finished, stop, mention=mgr.mention, checkin=mgr.checkin,
        notes=mgr.approval_notes(),
        post_folded=mgr.post_folded if mgr.folds_progress() else None,
        register=(lambda t: broker.register_task(t.worker, t.task_id, t.requester))
        if broker is not None else None))
    status_server = None
    if host and port:               # the secretary's view: usage and events
        import uvicorn

        from .status import app as status_app
        status_server = uvicorn.Server(uvicorn.Config(
            status_app(_read_secret(f"{CONFIG}/monitor-token"), usage, events,
                       check=(lambda: probe_now(usage, seat)) if seat else None,
                       github=lambda: GH.problems(lab, agent_id), activity=mgr.activity,
                       now=mgr.now, pool=mgr.pool, ready=mgr.machine_ready, model=choice),
            host=host, port=port, log_level="warning", access_log=False))
        status_server.install_signal_handlers = lambda: None   # this process handles signals
        asyncio.create_task(status_server.serve())
    prober = asyncio.create_task(probe_loop(usage, seat, stop))
    mgr.dm_log = RT.DMLog(os.path.join(state_root, "dms.json"))
    scheduled = None
    if a.get("loops"):              # it works on its own, around the clock (routines.py)
        mgr.schedule = RT.Schedule(os.path.join(state_root, "loops.json"))
        scheduled = asyncio.create_task(RT.loop(a["loops"], mgr.work, mgr.schedule, stop))
    cleaner = None
    if a.get("workspaces"):         # its git workspaces, kept bounded (workspace.py)
        from . import workspace as WS
        gh_env = {k: v for k, v in env.items() if k in ("GIT_CONFIG_GLOBAL", "LAB_GITHUB_DIR",
                                                       "GH_CONFIG_DIR", "PATH")}
        mgr.workspaces = WS.Workspaces(workdir, a["workspaces"], env=gh_env,
                                       pr_state=WS.gh_pr_state(gh_env))
        cleaner = asyncio.create_task(WS.keep_clean(mgr.workspaces, stop))
    judging = None
    if broker is not None:          # its member's requests, by their permission bible (#133)
        from . import judge as J
        judging = asyncio.create_task(J.loop(
            broker, stop, env={"CLAUDE_CODE_OAUTH_TOKEN": seat} if seat else {},
            events=events, context=mgr.judge_context,
            log_dir=os.path.join(state_root, "judgements"), asked=mgr.judge_asked))
    await stop.wait()
    if status_server is not None:
        status_server.should_exit = True
    await slack.stop()
    follower.cancel()
    prober.cancel()
    if scheduled is not None:
        scheduled.cancel()
    if cleaner is not None:
        cleaner.cancel()
    if judging is not None:
        judging.cancel()


class ConsoleIO:
    """Stands in for Slack in `lab manager ask`: everything is printed."""

    def __init__(self):
        self.engaged = set()

    async def post(self, channel, thread_ts, text):
        if text and text.strip() != SILENT:
            print(f"\n[{channel}] {text}", flush=True)

    async def upload(self, channel, thread_ts, path, title, comment=None):
        print(f"\n[{channel}] (file posted: {title} <- {path}){' ' + comment if comment else ''}",
              flush=True)

    async def react(self, *a, **kw):
        pass


async def ask(lab_path, agent_id, human, text, wait_s=900):
    """One message to a manager from the command line, as `human`; the reply, task
    progress and results are printed. Uses its own state (`cli/`), so it can run while the
    service does. For admins (checking a manager works) and for tests."""
    from ..slackio import Incoming
    lab = load_lab(lab_path)
    a = lab.agents.get(agent_id) or {}
    if a.get("role") != "manager":
        raise SystemExit(f"{agent_id!r} is not a manager in {lab_path}")
    if human not in lab.humans:
        raise SystemExit(f"no human {human!r} in {lab_path}")
    worker_tokens = yaml.safe_load(_read_secret(f"{CONFIG}/workers.yaml") or "") or {}
    workers = Workers({w: lab.worker_url(w) for w in worker_tokens if w in lab.agents},
                      worker_tokens)
    broker_cfg = yaml.safe_load(_read_secret(f"{CONFIG}/broker.yaml") or "") or {}
    broker = approver = None
    if broker_cfg.get("url") and broker_cfg.get("token"):
        broker = BrokerClient(broker_cfg["url"], broker_cfg["token"])
        approver = BrokerApprover(broker_cfg["url"], broker_cfg["token"])
    from .. import member_env as ME
    env = ME.read(STATE)        # its member's own keys (member_env.py): the lab's below win
    member_keys = sorted(env)   # named in its system prompt (agent_notes.py)
    seat = _read_secret(f"{CONFIG}/claude-oauth-token")
    if seat:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = seat
    env.update(GH.env_for(lab, agent_id))      # its GitHub bot, if it has one
    workdir = os.path.expanduser(a.get("workdir", "~/work"))
    os.makedirs(workdir, exist_ok=True)
    from .. import safefs
    safefs.pin(workdir)         # resolved once: its file operations stay there
    state_root = os.path.expanduser(STATE)
    state = ManagerState(os.path.join(state_root, "cli"))
    memory = Memory(os.path.join(state_root, "memory"), shared=a.get("access") == "shared",
                    workdir=workdir)

    def settings_for(grants):
        return lab.agent_settings(agent_id, extra_grants=grants,
                                  now=dt.datetime.now(dt.timezone.utc))

    from .. import models as MD
    brain = Brain(lab.display_name(agent_id), lab.name, workdir, settings_for,
                  approver=approver or NoChannelApprover(),
                  model=MD.Choice(os.path.join(state_root, "model.json"),
                                  default=a.get("model"), allowed=MD.allowed(lab)), env=env,
                  prompt_extra=lambda: (GH.instructions(lab, agent_id)
                                        + AN.instructions(lab, member_keys)),
                  turn_budget_s=60 * a.get("turn_budget_min", TURN_BUDGET_S // 60))
    io = ConsoleIO()
    mgr = Manager(lab, agent_id, io, brain, workers, broker, state, memory, workdir)
    mgr.secretary = SecretaryClient.from_config(_read_secret(f"{CONFIG}/secretary.yaml"))
    ok, why = mgr.may_use(human)
    if not ok:
        raise SystemExit(why)
    await mgr.on_message(Incoming("cli", None, "0", None, human, text, True, True))
    stop = asyncio.Event()
    GH.start(lab, agent_id, stop)       # a GitHub App identity: keep its token fresh
    follower = asyncio.create_task(follow(state, workers, mgr.post, mgr.finished, stop,
                                          mention=lambda h: h))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    while state.open_tasks() and loop.time() < deadline:
        await asyncio.sleep(2)
    await asyncio.sleep(1)
    stop.set()
    await follower
    if state.open_tasks():
        print(f"\n(still running after {wait_s}s: "
              f"{', '.join(t.task_id for t in state.open_tasks())})")
