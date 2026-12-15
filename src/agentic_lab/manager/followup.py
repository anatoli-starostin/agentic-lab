"""Follow the tasks a manager submitted and keep their conversations informed.

Every few seconds, for each open task: new progress lines are posted in the task's
conversation as they arrive (by code, verbatim, no LLM); when a task starts waiting for a
human's approval, the conversation is told where to look; when its worker can't be
reached for a while (its machine stopped...), the conversation is told once, and again
when it's back; when it finishes, the manager agent gets a message about it and writes the
wrap-up for the member. A watchdog: a task running with no new progress, or waiting on a long
run whose log stopped growing, for STALL_S gives the manager a turn to look into it (it
decides: leave it, nudge the worker, or cancel and redo), again later while nothing moves.
"""
import asyncio
import datetime as dt
import logging
import time

from .workers import WorkerError

log = logging.getLogger("agentic_lab.manager")
POLL_S = 8
TERMINAL = ("done", "failed", "cancelled")


_wrapups = set()                # wrap-ups running in the background (kept referenced)
_wrapping = set()               # task ids whose wrap-up is running (not started twice)
GIVE_UP_AFTER = 15              # rounds a worker doesn't know a task before we stop following
WRAPUP_TRIES = 5                # failed wrap-ups before giving up on one
WRAPUP_PAUSE_S = (30, 120, 600, 1800)   # between them
REFUSED = (400, 404, 409)       # the broker's definite "no" to a registration
REGISTER_PAUSE_MAX_S = 600      # retries back off up to this
QUIET_NOTICE_S = 120            # a worker unreachable this long is said in the conversation
STALL_S = 15 * 60               # watchdog: no news from a task this long, its manager looks
CHECKIN_AFTER = (15 * 60, 30 * 60, 60 * 60)     # then again after these, while nothing moves
CANCEL_AFTER_S = 60 * 60        # a watchdog turn may cancel a task only once it's this quiet
FOLD_CHARS, FOLD_LINES = 300, 4     # a progress line longer than this is shown folded
FOLD_SHOWN = 200                    # ...as its first line, cut to this
SECTION_CHARS = 2900                # a context block's text holds 3000
PROGRESS_MORE, PROGRESS_LESS = "progress_more", "progress_less"
_checking = set()               # task ids whose watchdog turn is running


async def _wrapup(state, finished, post, conv, t, view):
    """The agent writes the wrap-up, then it's posted; only then is the task done (a
    restart before that redoes what's missing, so the result is never lost, #58). The
    reply is kept once written: a failed post is retried without a new turn. A wrap-up
    that keeps failing is retried a few times, with pauses, then given up."""
    try:
        if t.wrapup_reply is None:
            t.wrapup_reply = await finished(conv, t, view) or ""
            state.save()
        if t.wrapup_reply:
            await post(conv, t.wrapup_reply)
        t.done, t.wrapup_reply = True, None
        state.save()
    except Exception:
        t.wrapup_tries += 1
        if t.wrapup_tries >= WRAPUP_TRIES:
            log.exception("wrapping up %s failed %d times: giving up", t.task_id,
                          t.wrapup_tries)
            t.done = True
        else:
            log.exception("wrapping up %s failed", t.task_id)
            t.wrapup_next = time.time() + WRAPUP_PAUSE_S[min(t.wrapup_tries,
                                                             len(WRAPUP_PAUSE_S)) - 1]
        state.save()
    finally:
        _wrapping.discard(t.task_id)


def _ts(iso):
    try:
        return dt.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return None


def stalled(t, view, st, total, now=None):
    """Why task `t` looks stuck (None if it doesn't), and the marks it's judged by updated:
    running with no new progress line for STALL_S, or waiting while every active run's log
    has stopped growing for STALL_S (a worker too old to say when a log changed: not
    judged)."""
    now = time.time() if now is None else now
    if st not in ("running", "waiting"):
        t.quiet_since, t.checkins, t.checkin_next = 0.0, 0, 0.0
        return None
    active = [r for r in view.get("runs") or [] if r.get("state") in ("starting", "running")]
    logs = [_ts(r.get("log_updated")) for r in active]
    mark = max((x for x in logs if x), default=None)
    log_mark = f"{mark:.0f}" if mark else ""
    if (not t.quiet_since or total != t.quiet_seen or st != t.state
            or (st == "waiting" and log_mark != t.quiet_log)):
        t.quiet_since, t.quiet_seen, t.quiet_log = now, total, log_mark
        t.checkins, t.checkin_next = 0, 0.0
        return None
    if st == "running" and now - t.quiet_since >= STALL_S:
        return f"no new progress line for {int((now - t.quiet_since) // 60)} min"
    if (st == "waiting" and active and all(logs) and now - mark >= STALL_S):
        return (f"its long run's log hasn't grown for {int((now - mark) // 60)} min, while "
                "the run is still on")
    return None


def quiet_since(t):
    """Since when the watchdog has had no news from `t` (time.time()): its log's last change
    for a task waiting on runs, else the last progress line or state change seen."""
    try:
        return float(t.quiet_log) if t.state == "waiting" and t.quiet_log else t.quiet_since
    except ValueError:
        return t.quiet_since


def checkin_prompt(task, view, why, now=None):
    """The turn the watchdog gives the manager about a task that looks stuck."""
    now = time.time() if now is None else now
    quiet = int((now - quiet_since(task)) // 60)
    lines = [f"[lab] Watchdog: task {task.task_id} on {task.worker} (for {task.requester}) "
             f"is {view.get('state')}, and {why}."]
    prog = view.get("progress") or []
    if prog:
        lines.append("Its latest progress: " + "; ".join(
            f"{p.get('at', '')[11:16]} {p.get('message')}" for p in prog[-3:]))
    w = view.get("waiting") or {}
    if w.get("note"):
        lines.append(f"It's waiting on: {w['note']}")
    for r in view.get("runs") or []:
        if r.get("state") in ("starting", "running"):
            tail = "\n".join((r.get("log_tail") or "").splitlines()[-8:])
            lines.append(f"Run {r.get('id')} ({r.get('name')}), {r.get('state')} since "
                         f"{r.get('started')}, log last changed {r.get('log_updated')}:\n"
                         + tail)
    can_cancel = quiet * 60 >= CANCEL_AFTER_S
    lines.append(
        "Look into it (task_status, task_result). Being quiet isn't being stuck: a long step, "
        "a slow phase (loading data, compiling, evaluating) or a run that logs rarely is "
        "fine; then reply exactly <silent>. If it does look stuck, first nudge it: "
        "note_to_task asking the worker what it's doing, to report progress (report_progress) "
        "at least every 10 minutes, and to log more. "
        + ("Cancelling is not possible yet: a watchdog turn may cancel only a task quiet for "
           f"{CANCEL_AFTER_S // 60} min or more (this one: {quiet} min)."
           if not can_cancel else
           f"It has been quiet for {quiet} min, so you may cancel it (cancel_task) if it's "
           "clearly stuck (no log growth, no answer to your note). If you do, prepare the "
           "next try before submitting it again: the same work, plus instructions that "
           "make it observable: report progress at each phase and at least every 10 "
           "minutes, log enough to see where it is, put timeouts on commands that could "
           "hang, run anything longer than a few minutes as a long run (start_run) with its "
           "own log, and say what went wrong last time.")
        + " Within what the member asked for. Tell the member only what they need to know "
        "or decide, in a line or two (always if you cancelled).")
    return "\n".join(lines)


async def _checkin(state, checkin, conv, t, view, why):
    try:
        await checkin(conv, t, view, why, quiet_since(t))
    except Exception:
        log.exception("watchdog turn for %s failed", t.task_id)
    finally:
        _checking.discard(t.task_id)


class ApprovalNotes:
    """The thread's note about a task's pending approval, for members with the approvals
    history (humans.<id>.approvals_history): one per request, said without mentioning them
    while their bible is being checked, with the mention once it's theirs to answer, and
    edited in place (Slack notifies nobody of an edit) once decided: "auto-approved by
    Anatoly's permission bible (clause 3)", "denied by Anatoly", "not run: auto mode"."""

    def __init__(self, broker, post, edit, on, name):
        self.broker, self.post, self.edit, self.on, self.name = broker, post, edit, on, name


def _what(r):
    what = ((r.get("about") or {}).get("what") or r.get("detail") or "an action")[:160]
    return what.replace("*", "").replace("_", " ").replace("`", "'").replace("~", "")


def waiting_note(t, r, phase, mention, name):
    if phase == "judging":
        return (f"⏳ _{t.worker}_ needs an approval to {_what(r)}. Checking it against "
                f"{name(t.requester)}'s permission bible…")
    return (f"⏳ _{t.worker}_ is waiting for an approval from {mention(t.requester)} in their "
            f"DM from the lab's approvals app: {_what(r)}.")


def progress_text(worker, message):
    return f"🔧 _{worker}_ · {message}"


def folds(message):
    """Is this progress line long enough to be shown folded (fold_progress)?"""
    return len(message) > FOLD_CHARS or message.count("\n") >= FOLD_LINES


def _shown(message):
    first = message.strip().split("\n", 1)[0]
    if len(first) > FOLD_SHOWN:
        first = first[:FOLD_SHOWN].rsplit(" ", 1)[0] or first[:FOLD_SHOWN]
    return first.rstrip() + " …"


def _small(text):
    """A context block: Slack's small grey print, the only smaller text a message has."""
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def progress_blocks(worker, message, open=False):
    """A progress line as Slack blocks (fold_progress), in small grey print so the
    conversation's own messages stand out. A long one folded: its first line and a Details
    button below it; `open`, all of it and a Hide button. The message's text is always all
    of it, so the button needs nothing kept: the click brings it back (Manager.on_action)."""
    if not folds(message):
        return [_small(progress_text(worker, message))]
    button = {"type": "button", "action_id": PROGRESS_LESS if open else PROGRESS_MORE,
              "text": {"type": "plain_text", "text": "Hide" if open else "Details"}}
    if open:
        full = progress_text(worker, message)
        shown = [_small(full[i:i + SECTION_CHARS])
                 for i in range(0, len(full), SECTION_CHARS)][:40]
    else:
        shown = [_small(progress_text(worker, _shown(message)))]
    return shown + [{"type": "actions", "elements": [button]}]


def unfold(text):
    """(worker, message) of a progress line's text as Slack gives it back, or None. Slack
    keeps the emoji as its shortcode (`:wrench:`), not as posted (seen live: Details did
    nothing)."""
    head, sep, message = text.partition("_ · ")
    for mark in ("🔧 _", ":wrench: _"):
        if sep and head.startswith(mark):
            return head[len(mark):], message
    return None


def decided_note(t, r, name):
    d = r.get("decision") or {}
    act, by = d.get("action"), str(d.get("by") or "")
    who, what = name(t.requester), _what(r)
    clause = (d.get("bible") or {}).get("clause")
    if act == "auto":
        return (f"🤖 _{t.worker}_: {what}, not run: auto mode, and {who}'s permission bible "
                "didn't settle it.")
    if by.startswith("manager:"):
        verb = "denied" if act == "deny" else "auto-approved"
        return (f"{'⛔' if act == 'deny' else '✅'} _{t.worker}_: {what}, {verb} by {who}'s "
                f"permission bible (clause {clause}).")
    if act in ("once", "hour", "task"):
        span = {"once": "", "hour": " for 1 hour", "task": " for this task"}[act]
        return f"✅ _{t.worker}_: {what}, approved by {who}{span}."
    if act == "deny":
        return f"⛔ _{t.worker}_: {what}, denied by {who}."
    if act == "timeout":
        return f"⌛ _{t.worker}_: {what}, not answered in time, so denied."
    return f"↩️ _{t.worker}_: {what}, withdrawn."


async def _approval_notes(notes, t, conv, st, mention):
    """Post, re-say or close the thread's notes of `t`'s requests (ApprovalNotes)."""
    if st != "awaiting_approval" and not t.approval_notes:
        return
    try:
        pend = [r for r in await notes.broker.pending() if r.get("task_id") == t.task_id]
    except Exception as e:
        log.warning("approval notes of %s: %s", t.task_id, e)
        return
    for r in pend:
        phase = "judging" if (r.get("judge") or {}).get("state") == "waiting" else "asked"
        n = t.approval_notes.get(r["id"])
        if n and n.get("phase") == phase:
            continue
        text = waiting_note(t, r, phase, mention, notes.name)
        if n:
            if n.get("ts"):
                await notes.edit(conv, n["ts"], text)
            n["phase"] = phase
        else:
            t.approval_notes[r["id"]] = {"ts": await notes.post(conv, text), "phase": phase}
    ids = {r["id"] for r in pend}
    for rid, n in list(t.approval_notes.items()):
        if rid in ids:
            continue
        try:
            r = await notes.broker.get(rid)
        except Exception as e:
            log.warning("approval note of %s: %s", rid, e)
            if getattr(e, "status", None) == 404:
                del t.approval_notes[rid]
            continue
        if r.get("state") == "pending":
            continue
        if n.get("ts"):
            await notes.edit(conv, n["ts"], decided_note(t, r, notes.name))
        del t.approval_notes[rid]


async def check_once(state, workers, post, finished, mention=lambda human: human,
                     background=False, register=None, checkin=None, notes=None,
                     post_folded=None):
    """One round. `post(conv, text)` posts in a conversation; `finished(conv, task, view)`
    hands a finished task to the agent; `mention(human)` renders a human for Slack;
    `register(task)` registers a task with the broker (retried until it works).
    `background`: run each wrap-up (a whole agent turn) on its own, so a long one never
    holds up the other tasks' progress. `checkin(conv, task, view, why, since)`: the
    manager's turn about a task that looks stuck (the watchdog, `stalled`), quiet since
    `since`. `notes`: ApprovalNotes, for members with the approvals history.
    `post_folded(conv, text, blocks)`: posts a progress line as blocks, small, a long one
    folded (fold_progress)."""
    for t in state.open_tasks():
        if t.task_id in _wrapping or t.wrapup_next > time.time():
            continue
        if not t.registered and register is not None and t.register_next <= time.time():
            try:
                await register(t)
                t.registered = True
                state.save()
            except Exception as e:
                status = getattr(e, "status", None)
                if "already registered" in str(e):     # an earlier try got through
                    t.registered = True
                elif status in REFUSED:                # a definite no: retrying won't help
                    log.error("the broker refused registering %s: %s", t.task_id, e)
                    t.registered = True
                else:       # unreachable, 5xx, a token being rotated...: until it works
                    t.register_tries += 1
                    t.register_next = time.time() + min(
                        REGISTER_PAUSE_MAX_S, POLL_S * 2 ** min(t.register_tries, 10))
                    log.warning("registering %s with the broker (try %d): %s", t.task_id,
                                t.register_tries, e)
                state.save()
        try:
            view = await workers.call(t.worker, "task_result", {"task_id": t.task_id})
        except WorkerError as e:
            if "no task" in str(e):             # the worker doesn't know it (any more)
                t.misses += 1
                if t.misses >= GIVE_UP_AFTER:
                    conv = state.conversations.get(t.conversation)
                    if conv is not None:
                        await post(conv, f"⚠️ _{t.worker}_ no longer knows task {t.task_id}; "
                                         "I've stopped following it.")
                    t.done = True
                state.save()
            elif "unreachable" in str(e):
                await _unreachable(state, post, mention, t)
            log.warning("following %s: %s", t.task_id, e)
            continue
        t.misses = 0
        conv = state.conversations.get(t.conversation)
        if conv is None:
            t.done = True
            continue
        if t.unreachable_since:                 # it answers again
            if t.unreachable_noted:
                await post(conv, f"✅ _{t.worker}_ is reachable again; I'm following task "
                                 f"{t.task_id} again.")
            t.unreachable_since, t.unreachable_noted = 0.0, False
            state.save()
        lines = view.get("progress") or []
        # new lines by the total ever added: the worker keeps only the last ones (#58)
        total = max(view.get("progress_total") or 0, len(lines))
        if total < t.progress_seen:             # counted otherwise before an upgrade
            t.progress_seen = max(0, total - 1)
        new = max(0, total - t.progress_seen)
        if new > len(lines):
            text = progress_text(t.worker, f"… {new - len(lines)} earlier progress lines "
                                           "not shown")
            if post_folded is not None:
                await post_folded(conv, text, progress_blocks(t.worker, text.split(" · ", 1)[1]))
            else:
                await post(conv, text)
            t.progress_seen = total - len(lines)
            state.save()
        for p in lines[len(lines) - min(new, len(lines)):] if new else []:
            text = progress_text(t.worker, p["message"])
            if post_folded is not None:
                await post_folded(conv, text, progress_blocks(t.worker, p["message"]))
            else:
                await post(conv, text)
            t.progress_seen += 1                # one by one: a failed post isn't repeated
            state.save()
        st = view.get("state")
        if notes is not None and notes.on(t.requester):
            try:
                await _approval_notes(notes, t, conv, st, mention)
            except Exception:
                log.exception("approval notes of %s", t.task_id)
            state.save()
        elif st == "awaiting_approval" and not t.approval_noted:
            await post(conv, f"⏳ _{t.worker}_ is waiting for an approval from "
                             f"{mention(t.requester)} in their DM from the lab's approvals app.")
            t.approval_noted = True
        elif st == "running":
            t.approval_noted = False
        why = stalled(t, view, st, total)
        if why and checkin is not None and t.task_id not in _checking and \
                time.time() >= t.checkin_next:
            t.checkin_next = time.time() + CHECKIN_AFTER[min(t.checkins,
                                                             len(CHECKIN_AFTER) - 1)]
            t.checkins += 1
            _checking.add(t.task_id)
            log.info("watchdog: %s %s", t.task_id, why)
            job = _checkin(state, checkin, conv, t, view, why)
            if background:
                task = asyncio.create_task(job)
                _wrapups.add(task)
                task.add_done_callback(_wrapups.discard)
            else:
                await job
        t.state = st
        if st in TERMINAL:
            _wrapping.add(t.task_id)
            state.save()
            if background:
                task = asyncio.create_task(_wrapup(state, finished, post, conv, t, view))
                _wrapups.add(task)
                task.add_done_callback(_wrapups.discard)
            else:
                await _wrapup(state, finished, post, conv, t, view)
        state.save()


async def _unreachable(state, post, mention, t):
    """The worker doesn't answer: after QUIET_NOTICE_S, the conversation is told once (the
    member may need to power its machine on), instead of the manager going on silently."""
    now = time.time()
    if not t.unreachable_since:
        t.unreachable_since = now
        state.save()
    if t.unreachable_noted or now - t.unreachable_since < QUIET_NOTICE_S:
        return
    conv = state.conversations.get(t.conversation)
    if conv is None:
        return
    since = dt.datetime.fromtimestamp(t.unreachable_since, dt.timezone.utc)
    await post(conv, f"⚠️ _{t.worker}_ can't be reached since {since:%H:%M} UTC (is its "
                     f"machine stopped?). Task {t.task_id} is on hold there, not lost: "
                     f"{mention(t.requester)}, if it's off, ask me (or the secretary) to power it on. "
                     "I'll say when it's back.")
    t.unreachable_noted = True
    state.save()


async def follow(state, workers, post, finished, stop: asyncio.Event, mention=None,
                 register=None, checkin=None, notes=None, post_folded=None):
    while not stop.is_set():
        try:
            await check_once(state, workers, post, finished,
                             mention or (lambda human: human), background=True,
                             register=register, checkin=checkin, notes=notes,
                             post_folded=post_folded)
        except Exception:
            log.exception("follow-up round failed")
        try:
            await asyncio.wait_for(stop.wait(), POLL_S)
        except asyncio.TimeoutError:
            pass


def ready_prompt(text, ok=True):
    """The turn when the secretary says a machine you had powered on is ready (#134)."""
    return ("[lab] A message from the secretary (not from the member) about a machine you "
            f"had it power on for them:\n{text}\n\n"
            + ("If the member asked you for work that needed it, go on with that now (e.g. "
               "submit the task to that worker) and tell them in a line or two; if not, "
               "just tell them it's ready."
               if ok else
               "Tell the member, briefly, and what they can do instead (another shared VM, "
               "try later, ask an admin). Don't retry by yourself.")
            + " If there's nothing to say, reply with exactly <silent>.")


def finished_prompt(task, view):
    r = view.get("result") or {}
    lines = [f"[lab] Task {task.task_id} on {task.worker} (for {task.requester}) has finished: "
             f"{view.get('state')}."]
    if r.get("summary"):
        lines.append(f"Worker's summary: {r['summary']}")
    if r.get("artifacts"):
        lines.append("Artifacts on the worker: " + ", ".join(r["artifacts"]))
    if view.get("error"):
        lines.append(f"Error: {view['error']}")
    lines.append("If the worker stopped on a question: answer it yourself when what the member "
                 "said (here or in your memory) makes the answer clear, and send the worker a "
                 "new task with that answer, saying so to the member in one line; only "
                 "otherwise ask the member, with the options.")
    lines.append("Tell the member in this conversation what came of it, briefly. Post only "
                 "the file(s) they asked for, in the form they asked for (e.g. the PDF, not "
                 "its sources), with post_worker_file; name the other artifacts and offer to "
                 "post them.")
    return "\n".join(lines)
