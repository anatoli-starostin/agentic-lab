"""The Slack DM permission channel (DESIGN.md §7).

The broker's own Slack app ("Lab Approvals") DMs the human each request, with buttons:
Run once · <grant> for 1 hour · <grant> for this task · Deny. A reply in the request's
thread denies it with that text as a note for the agent. When a request is decided (or
times out), its message is updated to say so, and the buttons go away.

Socket Mode: no public URL; events arrive over a connection authenticated with the app
token, so the clicking user's id in a payload comes from Slack itself. The broker checks
it is the person the request is for.
"""
import asyncio
import datetime as dt
import logging

from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse
from slack_sdk.web.async_client import AsyncWebClient

from .core import (BIBLE_TOOL, PENDING, TRUNCATED, Broker, BrokerError, Request, summary,
                   visible)

log = logging.getLogger("agentic_lab.broker.slack")

LABELS = {"once": "✅ allowed once", "hour": "✅ granted for 1 hour",
          "task": "✅ granted for this task", "deny": "⛔ denied", "timeout": "⌛ timed out (denied)",
          "withdrawn": "↩️ withdrawn (the agent stopped waiting, e.g. its task was cancelled)",
          "auto": "🤖 not run: auto mode, and your bible didn't settle it"}


def _grant_text(options):
    v = lambda o: visible(str(o["value"]), ascii_only=True)     # noqa: E731
    return ", ".join(v(o) if o["kind"] == "domain" else
                     f"writes to {v(o)}" if o["kind"] == "write" else v(o)
                     for o in options)


def _literal(text, limit=2800):
    """Blocks showing `text` exactly as it is: preformatted rich text, which Slack doesn't
    read as markup (no links, mentions or code fences from inside), in pieces."""
    pieces = [text[i:i + limit] for i in range(0, len(text), limit)] or [""]
    return [{"type": "rich_text", "elements": [{"type": "rich_text_preformatted",
             "elements": [{"type": "text", "text": p}]}]} for p in pieces]


def _plain(text):
    return {"type": "section", "text": {"type": "plain_text", "text": text[:2900],
                                        "emoji": False}}


def _bare(text):
    """No Slack markup characters in a phrase put inside *bold*."""
    return str(text).replace("*", "").replace("~", "").replace("`", "'")


def _escape(text):
    """For Slack's notification text: no markup, no mentions."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def bible_blocks(req: Request):
    """The DM for a proposed new permission bible (#133): the change and the whole text, to
    approve or deny. Nothing changes until its member approves it."""
    b = (req.about or {}).get("bible") or {}
    base = b.get("base") or 0
    until = (dt.datetime.fromisoformat(req.expires).strftime("%H:%M UTC")
             if req.expires else None)
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text":
               f"*{req.agent}* proposes a new version of your *permission bible* "
               f"(v{base} → v{base + 1}): the rules by which it may approve your agents' "
               "requests without asking you."}}]
    if (req.about or {}).get("why"):
        blocks.append(_plain(f"Why (its words): {req.about['why']}"))
    if req.context:
        blocks.append(_plain(f"Note from the manager: {req.context}"))
    blocks += [_plain("What changes (- removed, + added):"), *_literal(req.detail),
               _plain("The new bible in full:"),
               *_literal(b.get("text") or "(empty: no rules, you decide every request)")]
    blocks += [
        {"type": "actions", "block_id": "decide", "elements": [
            {"type": "button", "style": "primary", "action_id": "once",
             "text": {"type": "plain_text", "text": "Approve this bible"},
             "value": f"{req.id}|once"},
            {"type": "button", "style": "danger", "action_id": "deny",
             "text": {"type": "plain_text", "text": "Deny"}, "value": f"{req.id}|deny"}]},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
         "Nothing changes unless you approve. Reply in this thread to deny with a note"
         + (f" · denied if not answered by {until}" if until else "")}]}]
    return blocks


def _details(req: Request, pending=True):
    """What a request is: who wants what and why, the judge's reason, exactly what it would
    run. The same once it is decided (past tense), so the message stays informative."""
    task = f" (task `{req.task_id}`)" if req.task_id else ""
    ab = req.about or summary(req.tool, {}, req.violations)   # one filed before #126
    wants = "wants" if pending else "wanted"
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn",
         "text": f"*{req.agent}* {wants} to *{_escape(_bare(ab.get('what') or 'act'))}*{task}"
                 + "." + (f" Its sandbox doesn't allow {_escape(', '.join(ab['blocked']))}."
                          if ab.get("blocked") else "")}},
    ]
    if (req.judge or {}).get("reason"):     # #133: why your bible didn't decide it
        blocks.append(_plain(f"Not decided by your permission bible: {req.judge['reason']}"))
        a = req.judge.get("answer") or {}
        if a.get("decision") in ("approve", "deny") and a.get("quote"):
            # it would have decided, but the broker's check failed: what it cited
            verb = "approved" if a["decision"] == "approve" else "denied"
            blocks.append(_plain(f"It would have {verb} it, citing clause "
                                 f"{a.get('clause', '?')}: \u201c{a['quote'][:500]}\u201d"))
    # the agent's own words: plain text (no markup or links), and said to be its words
    said = [f"{k}: {ab[key]}" for key, k in (("why", "Why"), ("task", "Task"),
                                              ("progress", "Latest progress")) if ab.get(key)]
    if said:
        blocks.append(_plain("\n".join(said)))
        blocks.append({"type": "context", "elements": [{"type": "plain_text", "emoji": False,
                       "text": "In the agent's own words. What would actually run is below."}]})
    if ab.get("note"):              # the lab's own words
        blocks.append(_plain("Note: " + ab["note"]))
    blocks += [_plain("Exactly what it would do:" if pending else "Exactly what it asked to do:"),
               *_literal(req.detail)]
    if req.violations:
        blocks.append(_plain("Sandbox refused: " + "; ".join(req.violations)))
    if req.context:
        blocks.append(_plain(f"Note from the manager: {req.context}"))
    return blocks


def request_blocks(req: Request):
    """The DM for a pending request: everything it would allow, shown literally."""
    if req.tool == BIBLE_TOOL:
        return bible_blocks(req)
    until = (dt.datetime.fromisoformat(req.expires).strftime("%H:%M UTC")
             if req.expires else None)          # None: no timeout, it waits for you
    blocks = _details(req)
    shown_in_full = TRUNCATED not in req.detail
    if req.options and shown_in_full:
        blocks.append(_plain("Allowing it for a while grants all of these:\n"
                             + "\n".join(f"• {_grant_text([o])}" for o in req.options)))
    buttons = []
    if shown_in_full:
        buttons.append({"type": "button", "style": "primary", "action_id": "once",
                        "text": {"type": "plain_text", "text": "Run once"},
                        "value": f"{req.id}|once"})
    else:
        blocks.append(_plain("This is too long to show here in full, so it can only be "
                             "denied. Ask the agent for something you can read (e.g. a script "
                             "file it shows you)."))
    if req.options and shown_in_full:
        n = len(req.options)
        what = _grant_text(req.options) if n == 1 else f"these {n}"
        buttons += [
            {"type": "button", "action_id": "hour", "value": f"{req.id}|hour",
             "text": {"type": "plain_text", "text": f"Allow {what} · 1 hour"[:75]}},
            {"type": "button", "action_id": "task", "value": f"{req.id}|task",
             "text": {"type": "plain_text", "text": f"Allow {what} · this task"[:75]}},
        ]
    buttons.append({"type": "button", "style": "danger", "action_id": "deny",
                    "text": {"type": "plain_text", "text": "Deny"}, "value": f"{req.id}|deny"})
    blocks += [
        {"type": "actions", "block_id": "decide", "elements": buttons},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
         "Reply in this thread to deny with a note for the agent"
         + (f" · auto-deny at {until}" if until else " · it waits for your answer")}]},
    ]
    return blocks


def decided_blocks(req: Request):
    d = req.decision or {}
    action = d.get("action")
    if req.tool == BIBLE_TOOL:
        line = (f"✅ approved by {d.get('by')}: bible v{d.get('bible_version')} is in force"
                if action == "once" else
                "⛔ denied: the bible stays as it was" if action == "deny" else
                "⌛ not answered in time: the bible stays as it was" if action == "timeout"
                else f"↩️ withdrawn ({d.get('note') or 'no longer proposed'})")
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text":
                   f"*{req.agent}*: a new version of your permission bible"}},
                  *_literal(req.detail[:2500] + ("…" if len(req.detail) > 2500 else "")),
                  _plain(line)]
        if d.get("note") and action == "deny":
            blocks.append(_plain(d["note"][:500]))
        return blocks
    line = LABELS.get(action, action)
    if action in ("hour", "task") and d.get("grants"):
        line += f": {_grant_text(d['grants'])}"
    by = f" by {d['by']}" if d.get("by") else ""
    # the whole request stays, with the decision in place of the buttons
    blocks = [*_details(req, pending=False), {"type": "divider"}, _plain(f"{line}{by}")]
    if d.get("note"):
        blocks.append(_plain(d["note"][:500]))
    return blocks


def _by_bible(req):
    """Decided under a bible, or not settled by it in auto mode (#133): shown in the hourly
    message, not one of its own."""
    d = req.decision or {}
    return str(d.get("by") or "").startswith("manager:") or d.get("action") == "auto"


def bible_line(req):
    """One request decided under a bible, for the hourly message."""
    d = req.decision or {}
    b = d.get("bible") or {}
    what = (req.about or {}).get("what") or req.detail[:80]
    if d.get("action") == "auto":
        why = str((req.judge or {}).get("problem") or "")
        return (f"🤖 not run (auto mode) · *{_escape(_bare(req.agent))}*: "
                f"{_escape(_bare(what))[:120]}" + (f" · {_escape(why)[:200]}" if why else ""))
    head = "⛔ denied" if d.get("action") == "deny" else "✅ approved"
    scope = "" if d.get("action") == "deny" else f", {b.get('scope') or 'once'}"
    tail = " · *revoked*" if d.get("revoked") else ""
    return (f"{head} · *{_escape(_bare(req.agent))}*: {_escape(_bare(what))[:120]} "
            f"· clause {b.get('clause')}{scope}{tail}")


def digest_blocks(reqs, title):
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": title}}]
    for r in reqs:
        sec = {"type": "section", "text": {"type": "mrkdwn", "text": bible_line(r)}}
        d = r.decision or {}
        if d.get("grants") and not d.get("revoked"):
            sec["accessory"] = {"type": "button", "action_id": "revoke",
                                "text": {"type": "plain_text", "text": "Revoke"},
                                "value": f"{r.id}|revoke"}
        blocks.append(sec)
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
                   "Decided by your manager under your permission bible (🤖: not settled by "
                   "it in auto mode, so not run). Revoking takes the grant back; the "
                   "bible stays as it is (ask your manager to change it)."}]})
    return blocks


DIGEST_MAX = 40             # requests per hourly message (then a new one)


class SlackChannel:
    def __init__(self, broker: Broker, bot_token, app_token):
        self.broker = broker
        self.web = AsyncWebClient(token=bot_token)
        self.socket = SocketModeClient(app_token=app_token, web_client=self.web)
        self.loop = None
        broker.listeners.append(self._on_change)

    # broker -> Slack
    def _on_change(self, req: Request):
        if self.loop is None:
            return
        if req.state == PENDING and (req.judge or {}).get("state") == "waiting":
            return                  # its manager judges it by the bible first (#133)
        if req.state != PENDING and _by_bible(req):
            coro = self._digest(req)
        else:
            coro = (self._post(req) if req.state == PENDING and not req.channel_ref
                    else self._update(req))
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.loop.create_task(coro)
        else:
            asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def _post(self, req: Request):
        user = self.broker.humans.get(req.human, {}).get("slack_user")
        if not user:
            log.error("no slack_user for %s; can't ask about %s", req.human, req.id)
            return
        try:
            im = await self.web.conversations_open(users=user)
            channel = im["channel"]["id"]
            text = (f"{req.agent} proposes a new version of your permission bible"
                    if req.tool == BIBLE_TOOL else
                    f"{req.agent} asks for approval: {req.detail[:200]}")
            r = await self.web.chat_postMessage(channel=channel, blocks=request_blocks(req),
                                                text=_escape(text))
            self.broker.set_channel_ref(req.id, {"channel": channel, "ts": r["ts"]})
        except Exception:
            log.exception("could not DM %s about %s", req.human, req.id)

    async def _update(self, req: Request):
        ref = req.channel_ref or self.broker.get(req.id).channel_ref
        if not ref:
            return
        blocks = decided_blocks(req) if req.state != PENDING else request_blocks(req)
        try:
            await self.web.chat_update(channel=ref["channel"], ts=ref["ts"], blocks=blocks,
                                       text=_escape(f"{req.agent}: {req.detail[:200]}"))
        except Exception:
            log.exception("could not update the message for %s", req.id)

    # requests decided under a bible: one message an hour per member, updated in place;
    # "always" grants and "tell me" clauses in a message of their own, at once (#133)
    def _digests(self):
        import json
        import os
        path = os.path.join(self.broker.root, "digests.json")
        try:
            with open(path) as f:
                return path, json.load(f)
        except (OSError, ValueError):
            return path, {"messages": {}, "current": {}}

    async def _digest(self, req: Request):
        path, st = self._digests()
        ref = req.channel_ref or self.broker.get(req.id).channel_ref
        try:
            if ref.get("digest"):               # already shown: e.g. revoked, update it
                key = ref["ts"]
            else:
                user = self.broker.humans.get(req.human, {}).get("slack_user")
                if not user:
                    return
                d = req.decision or {}
                b = d.get("bible") or {}
                at_once = b.get("tell") or b.get("scope") == "always"
                hour = (d.get("at") or "")[:13]
                cur = st["current"].get(req.human) or {}
                msg = st["messages"].get(cur.get("ts") or "")
                if at_once or not msg or cur.get("hour") != hour or \
                        len(msg["items"]) >= DIGEST_MAX:
                    im = await self.web.conversations_open(users=user)
                    channel = im["channel"]["id"]
                    title = (f"*Approved now under your permission bible* (clause "
                             f"{b.get('clause')})" if at_once else
                             f"*Decided under your permission bible* ({hour[11:13]}:00 UTC hour)")
                    r = await self.web.chat_postMessage(
                        channel=channel, blocks=digest_blocks([req], title),
                        text=_escape(f"{req.agent}: decided under your permission bible"))
                    key = r["ts"]
                    st["messages"][key] = {"channel": channel, "title": title,
                                           "items": [req.id]}
                    if not at_once:
                        st["current"][req.human] = {"hour": hour, "ts": key}
                else:
                    key = cur["ts"]
                    msg["items"].append(req.id)
                self.broker.set_channel_ref(req.id, {"channel": st["messages"][key]["channel"],
                                                     "ts": key, "digest": True})
                self.broker._write(path, st)
            m = st["messages"].get(key)
            if not m:
                return
            reqs = [self.broker.get(rid) for rid in m["items"]]
            await self.web.chat_update(channel=m["channel"], ts=key,
                                       blocks=digest_blocks(reqs, m["title"]),
                                       text=_escape("decided under your permission bible"))
        except Exception:
            log.exception("could not show %s in the bible summary", req.id)

    # Slack -> broker
    async def _on_socket(self, client: SocketModeClient, sreq: SocketModeRequest):
        await client.send_socket_mode_response(SocketModeResponse(envelope_id=sreq.envelope_id))
        p = sreq.payload or {}
        try:
            if sreq.type == "interactive" and p.get("type") == "block_actions":
                user = (p.get("user") or {}).get("id")
                for a in p.get("actions") or []:
                    rid, _, action = (a.get("value") or "").partition("|")
                    if action == "revoke":
                        self._revoke(rid, user, p)
                    else:
                        self._decide(rid, action, user, None, p)
            elif sreq.type == "events_api":
                ev = p.get("event") or {}
                if (ev.get("type") == "message" and ev.get("channel_type") == "im"
                        and ev.get("thread_ts") and not ev.get("bot_id")
                        and not ev.get("subtype")):
                    req = self._by_thread(ev["channel"], ev["thread_ts"])
                    if req:
                        self._decide(req.id, "deny", ev.get("user"), ev.get("text", ""), None)
        except Exception:
            log.exception("handling a Slack event failed")

    def _by_thread(self, channel, ts):
        for req in self.broker.pending():
            if req.channel_ref == {"channel": channel, "ts": ts}:
                return req
        return None

    def _decide(self, rid, action, user, note, payload):
        try:
            self.broker.decide(rid, action, user, note=note)
        except BrokerError as e:
            log.warning("decision on %s by %s refused: %s", rid, user, e)
            if payload and payload.get("channel"):
                self.loop.create_task(self.web.chat_postEphemeral(
                    channel=payload["channel"]["id"], user=user, text=f"Not applied: {e}"))

    def _revoke(self, rid, user, payload):
        try:
            self.broker.revoke(rid, user)
        except BrokerError as e:
            log.warning("revoke of %s by %s refused: %s", rid, user, e)
            if payload and payload.get("channel"):
                self.loop.create_task(self.web.chat_postEphemeral(
                    channel=payload["channel"]["id"], user=user, text=f"Not revoked: {e}"))

    async def start(self):
        self.loop = asyncio.get_running_loop()
        self.socket.socket_mode_request_listeners.append(self._on_socket)
        await self.socket.connect()
        # requests filed while we were down: post them now
        for req in self.broker.pending():
            if not req.channel_ref and (req.judge or {}).get("state") != "waiting":
                await self._post(req)

    async def stop(self):
        await self.socket.close()
