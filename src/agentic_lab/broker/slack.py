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
    # the whole request stays, with the decision in place of the buttons
    blocks = [*_details(req, pending=False), {"type": "divider"}]
    if _by_bible(req):
        return blocks + _bible_decision(req)
    line = LABELS.get(action, action)
    if action in ("hour", "task") and d.get("grants"):
        line += f": {_grant_text(d['grants'])}"
    by = f" by {d['by']}" if d.get("by") else ""
    blocks.append(_plain(f"{line}{by}"))
    if d.get("note"):
        blocks.append(_plain(d["note"][:500]))
    return blocks


def _bible_decision(req):
    """How a request was decided under the member's bible (#133): by which clause, the
    judge's reason, the grants (with Revoke); or, in auto mode, why it wasn't run."""
    d = req.decision or {}
    b = d.get("bible") or {}
    a = (req.judge or {}).get("answer") or {}
    if d.get("action") == "auto":
        why = (req.judge or {}).get("problem")
        return [_plain(LABELS["auto"] + (f": {why}" if why else "")
                       + ". The agent was told, and your manager reworks it within the bible "
                       "or leaves it for you.")]
    manager = str(d.get("by") or "").removeprefix("manager:") or "your manager"
    if d.get("action") == "deny":
        line = f"⛔ denied by {manager} under your permission bible, clause {b.get('clause')}"
    else:
        line = (f"✅ approved by {manager} under your permission bible, clause "
                f"{b.get('clause')} ({b.get('scope') or 'once'})")
        if d.get("grants"):
            line += f": {_grant_text(d['grants'])}"
    if d.get("revoked"):
        line += " · revoked"
    sec = _plain(line)
    if d.get("grants") and not d.get("revoked"):
        sec["accessory"] = {"type": "button", "action_id": "revoke",
                            "text": {"type": "plain_text", "text": "Revoke"},
                            "value": f"{req.id}|revoke"}
    blocks = [sec]
    said = [f"Clause {b.get('clause')}: \u201c{a['quote'][:500]}\u201d" if a.get("quote")
            else None, f"The judge: {a['reason'][:500]}" if a.get("reason") else None]
    if any(said):
        blocks.append(_plain("\n".join(x for x in said if x)))
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
                   "Revoking takes the grant back; the bible stays as it is (ask your manager "
                   "to change it)." if d.get("grants") else
                   "To change what your bible allows, ask your manager."}]})
    return blocks


def _by_bible(req):
    """Decided under a bible, or not settled by it in auto mode (#133): never asked of the
    member, so its message is posted already decided."""
    d = req.decision or {}
    return str(d.get("by") or "").startswith("manager:") or d.get("action") == "auto"


def _history_only(broker, req):
    """Its member has the approvals history (humans.<id>.approvals_history): a request
    decided without them is shown there, not in their DM."""
    return bool((broker.humans.get(req.human) or {}).get("approvals_history"))


def home_view(broker, human, history_url):
    """Lab Approvals' Home tab for `human`: their pending requests, what was decided for
    them today, and a link to the full history (every decision, by them or not)."""
    pend = broker.pending(human)
    day = broker.history(human, days=1)
    decided = [r for r in day if r.state != PENDING]
    by_bible = sum(1 for r in decided if _by_bible(r))
    lines = [f"*Waiting for you:* {len(pend)}" + (" (in Messages)" if pend else ""),
             f"*Decided in the past 24 h:* {len(decided)} ({by_bible} without you: your "
             f"permission bible or auto mode, {len(decided) - by_bible} by you or timed out)"]
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": "Lab Approvals"}},
              {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}}]
    if history_url:
        blocks += [{"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "Approvals history"},
             "url": history_url, "action_id": "open_history"}]},
            {"type": "context", "elements": [{"type": "mrkdwn", "text":
             "Every request of your agents, whoever decided it, with the bible's clause and "
             "a Revoke button for what it granted. Opens on the lab's tailnet."}]}]
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
                   "Switch tabs (Messages, then Home) for fresh numbers."}]})
    return {"type": "home", "blocks": blocks}


class SlackChannel:
    def __init__(self, broker: Broker, bot_token, app_token, history_url=None):
        self.broker = broker
        self.history_url = history_url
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
        if req.state != PENDING and _by_bible(req) and not req.channel_ref:
            if _history_only(self.broker, req):
                return              # on the approvals history page, not in their DM
            coro = self._post_decided(req)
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
            seat = self.broker.humans.get(req.human, {}).get("approver")
            whose = f"{req.human}'s" if seat else "your"
            text = (f"{req.agent} proposes a new version of {whose} permission bible"
                    if req.tool == BIBLE_TOOL else
                    f"{req.agent} asks for approval: {req.detail[:200]}")
            blocks = request_blocks(req)
            if seat:
                text = f"For {req.human} (you approve for this seat): " + text
                blocks = [_plain(f"For {req.human}: a Claude seat without Slack, whose "
                                 "requests you approve (lab.yaml: approver). \"Your\" below "
                                 "means this seat's.")] + blocks
            r = await self.web.chat_postMessage(channel=channel, blocks=blocks,
                                                text=_escape(text))
            self.broker.set_channel_ref(req.id, {"channel": channel, "ts": r["ts"]})
        except Exception:
            log.exception("could not DM %s about %s", req.human, req.id)

    async def _update(self, req: Request):
        ref = req.channel_ref or self.broker.get(req.id).channel_ref
        if not ref or ref.get("digest"):    # in an hourly message of before: left as it was
            return
        blocks = decided_blocks(req) if req.state != PENDING else request_blocks(req)
        try:
            await self.web.chat_update(channel=ref["channel"], ts=ref["ts"], blocks=blocks,
                                       text=_escape(f"{req.agent}: {req.detail[:200]}"))
        except Exception:
            log.exception("could not update the message for %s", req.id)

    async def _post_decided(self, req: Request):
        """A request decided under the member's bible (#133): its own message, in full."""
        user = self.broker.humans.get(req.human, {}).get("slack_user")
        if not user:
            return
        try:
            im = await self.web.conversations_open(users=user)
            channel = im["channel"]["id"]
            what = (req.about or {}).get("what") or req.detail[:200]
            r = await self.web.chat_postMessage(
                channel=channel, blocks=decided_blocks(req),
                text=_escape(f"{req.agent}: {what} (decided under your permission bible)"))
            self.broker.set_channel_ref(req.id, {"channel": channel, "ts": r["ts"]})
        except Exception:
            log.exception("could not show %s, decided under the bible", req.id)

    # Slack -> broker
    async def _on_socket(self, client: SocketModeClient, sreq: SocketModeRequest):
        await client.send_socket_mode_response(SocketModeResponse(envelope_id=sreq.envelope_id))
        p = sreq.payload or {}
        try:
            if sreq.type == "interactive" and p.get("type") == "block_actions":
                user = (p.get("user") or {}).get("id")
                for a in p.get("actions") or []:
                    if a.get("action_id") == "open_history":   # a link: Slack opens it
                        continue
                    rid, _, action = (a.get("value") or "").partition("|")
                    if action == "revoke":
                        self._revoke(rid, user, p)
                    else:
                        self._decide(rid, action, user, None, p)
            elif sreq.type == "events_api":
                ev = p.get("event") or {}
                if ev.get("type") == "app_home_opened" and ev.get("tab") == "home":
                    await self._publish_home(ev.get("user"))
                    return
                if (ev.get("type") == "message" and ev.get("channel_type") == "im"
                        and ev.get("thread_ts") and not ev.get("bot_id")
                        and not ev.get("subtype")):
                    req = self._by_thread(ev["channel"], ev["thread_ts"])
                    if req:
                        self._decide(req.id, "deny", ev.get("user"), ev.get("text", ""), None)
        except Exception:
            log.exception("handling a Slack event failed")

    async def _publish_home(self, user):
        """Lab Approvals' Home tab: what waits for them, and the approvals history page."""
        human = next((h for h, x in self.broker.humans.items()
                      if user and x.get("slack_user") == user), None)
        if human is None:
            return
        try:
            await self.web.views_publish(user_id=user, view=home_view(
                self.broker, human, self.history_url))
        except Exception:
            log.exception("publishing Lab Approvals' Home tab for %s failed", human)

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
