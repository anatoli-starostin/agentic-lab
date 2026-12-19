"""An agent's presence in Slack: what it sees, and how it answers (DESIGN.md §4.3).

Shared by managers and the secretary. Scope:
  - A DM is one conversation (its threads are conversations of their own). A manager
    catches up on the DMs it missed while it wasn't running (missed_dms; manager/service.py).
  - In channels, the agent takes part only in threads where it's mentioned or already
    involved, never the whole channel. When first mentioned partway through a thread, it
    reads the thread so far: its first 5 messages (they often set the topic) and the last
    50 before the mention. Mentioned at a channel's top level, it gets the channel's last
    10 top-level messages of the past day. Beyond that, a manager reads the channel of its
    conversation when it needs to (read_channel: the top level or any thread, attachments
    too), never another channel.
  - In a thread it's involved in, it sees every message and decides for itself whether to
    answer (it may answer `<silent>`): judgment stays in the model, not in filters.
  - A "flat" channel (lab.yaml `flat_channels` on a manager): the agent follows all of it,
    top level and every thread, and decides for itself whether to join in when it isn't
    mentioned. The top level is one conversation, like a DM, answered at the top level
    (with the channel's latest messages, its own included, for context); a thread is a
    conversation of its own, answered in the thread (the first time, with the thread so
    far and the top level before it). It never starts a thread itself.
  - Every message is checked against lab.yaml: the sender must be a lab member who may use
    this agent (a dedicated agent serves only its own member).
  - Attachments are downloaded into the agent's working folder; the agent is told where.

Socket Mode: no public URL, events arrive over a connection authenticated with the app token.
"""
import asyncio
import datetime as dt
import logging
import os
import re
import time

import aiohttp
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse
from slack_sdk.web.async_client import AsyncWebClient

log = logging.getLogger("agentic_lab.slack")

SILENT = "<silent>"
MAX_TEXT = 3800                 # Slack's limit is ~4000 characters per message
MAX_BLOCKS_TEXT = 12000         # a message with blocks: its text (Slack keeps 40,000)
MAX_FILE_BYTES = 50 * 1024 * 1024
HISTORY_MESSAGES = 50           # on first mention: the last messages before it...
HISTORY_FIRST = 5               # ...plus the thread's first ones (where the topic is set)
HISTORY_PAGES = 5               # at most 5 x 200 messages read
DM_CATCHUP_HOURS = 72           # DMs missed while a manager wasn't running: at most this far
DM_CATCHUP_MAX = 20             # back, the last this many of them,
DM_CATCHUP_CHARS = 1000         # each cut to this length
CHANNEL_RECENT = 10             # mentioned at a channel's top level: its last messages...
CHANNEL_RECENT_HOURS = 24       # ...of the past day
CHANNEL_CHARS = 1500            # read_channel: each message cut to this length
JUDGE_MESSAGES = 30             # a request's judge reads its conversation's last messages
JUDGE_CHARS = 1500              # (and a thread's first), each cut to this length,
JUDGE_MEMBER_HOURS = 24         # and every message of its member of the past day there
JUDGE_MEMBER_MAX = 60           # (their latest this many): what they asked never scrolls out


def _size(n):
    """A file's size for a listing; nothing when Slack doesn't say (a listing may give 0 for
    a file it hasn't processed yet, which would read as an empty file)."""
    if not n:
        return ""
    return f" ({n} bytes)" if n < 1024 else f" ({round(n / 1024)} KB)" if n < 1024 ** 2 \
        else f" ({n / 1024 ** 2:.1f} MB)"


class Incoming:
    """One message the agent should consider."""

    def __init__(self, channel, thread_ts, ts, user, human, text, private, mentioned,
                 history=None, files=None):
        self.channel, self.thread_ts, self.ts = channel, thread_ts, ts
        self.user, self.human, self.text = user, human, text
        self.private = private          # a DM
        self.mentioned = mentioned      # addressed to this agent (DM, or @mention)
        self.history = history or []    # earlier thread messages, on first involvement
        self.files = files or []        # local paths of attachments
        self.channel_recent = []        # a top-level mention: the channel's latest messages


class SlackIO:
    flat = frozenset()      # channels whose top level is one conversation (flat_channels)
    def __init__(self, bot_token, app_token, members, may_use, on_message, inbox,
                 engaged=None, on_home=None, on_action=None, flat=()):
        """`members`: {slack user id: human id}; `may_use(human) -> (ok, reason)`;
        `on_message(Incoming)` is awaited per message (the caller serializes per
        conversation); `inbox`: folder for attachments; `engaged`: a set of thread keys
        the agent is involved in (persisted by the caller)."""
        self.bot_token = bot_token
        self.web = AsyncWebClient(token=bot_token)
        self.socket = SocketModeClient(app_token=app_token, web_client=self.web)
        self.members, self.may_use, self.on_message = members, may_use, on_message
        self.inbox = inbox
        self.engaged = engaged if engaged is not None else set()
        self.on_home = on_home          # awaited with (slack user id) when the Home tab opens
        # awaited with (slack user, lab member or None, action_id, value, {channel, ts,
        # thread_ts, text}) when someone clicks one of the agent's buttons
        self.on_action = on_action
        self.flat = set(flat)           # channels whose top level is one conversation
        self.me = None

    # ── sending ──────────────────────────────────────────────────────────────

    async def post(self, channel, thread_ts, text, blocks=None):
        """Post `text` (in pieces if long); the last piece's ts, to edit it later. With
        `blocks`, one message shown as the blocks, `text` its full text (notifications,
        search, and what anyone reading the thread back gets)."""
        if not text or text.strip() == SILENT:
            return None
        if blocks:
            r = await self.web.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                                text=text[:MAX_BLOCKS_TEXT], blocks=blocks,
                                                unfurl_links=False)
            return (r or {}).get("ts") if hasattr(r, "get") else None
        ts = None
        for i in range(0, len(text), MAX_TEXT):
            r = await self.web.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                                text=text[i:i + MAX_TEXT], unfurl_links=False)
            ts = (r or {}).get("ts") if hasattr(r, "get") else None
        return ts

    async def open_dm(self, slack_user):
        """The DM channel with a member (opened if need be)."""
        r = await self.web.conversations_open(users=slack_user)
        return r["channel"]["id"]

    async def edit(self, channel, ts, text, blocks=None):
        """Replace a message of its own (Slack doesn't notify anyone of an edit)."""
        if blocks:
            await self.web.chat_update(channel=channel, ts=ts, text=text[:MAX_BLOCKS_TEXT],
                                       blocks=blocks)
        else:
            await self.web.chat_update(channel=channel, ts=ts, text=text[:MAX_TEXT])

    async def upload(self, channel, thread_ts, path, title, comment=None, data=None):
        """Post a file: `data` (bytes, read safely by the caller) or the file at `path`."""
        await self.web.files_upload_v2(channel=channel, thread_ts=thread_ts,
                                       file=data if data is not None else path,
                                       filename=title, title=title,
                                       initial_comment=comment or None)

    async def react(self, channel, ts, name, add=True):
        try:
            if add:
                await self.web.reactions_add(channel=channel, timestamp=ts, name=name)
            else:
                await self.web.reactions_remove(channel=channel, timestamp=ts, name=name)
        except Exception:
            pass                        # a missing reaction is never worth failing over

    # ── receiving ────────────────────────────────────────────────────────────

    def _strip_mention(self, text):
        return re.sub(rf"<@{self.me}>\s*", "", text or "").strip()

    async def _download(self, files, key):
        out = []
        from . import safefs
        # the inbox is in the agent's working folder: written there safely (safefs)
        base = os.path.dirname(os.path.abspath(self.inbox))
        folder = os.path.join(os.path.basename(self.inbox),
                              re.sub(r"[^A-Za-z0-9._-]", "_", key))
        async with aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self.bot_token}"}) as http:
            for f in files:
                url = f.get("url_private_download") or f.get("url_private")
                if not url or (f.get("size") or 0) > MAX_FILE_BYTES:
                    continue
                name = os.path.basename(f.get("name") or f.get("id") or "file")
                if name in ("", ".", ".."):
                    name = "file"
                async with http.get(url) as r:
                    if r.status != 200:
                        continue
                    data = await r.read()
                try:
                    out.append(safefs.write(base, os.path.join(folder, name), data))
                except OSError:
                    continue
        return out

    async def _history(self, channel, thread_ts, before_ts):
        """The thread before `before_ts`: its first HISTORY_FIRST messages and the last
        HISTORY_MESSAGES (Slack returns replies oldest first, so read up to the mention)."""
        msgs, cursor = [], None
        try:
            for _ in range(HISTORY_PAGES):
                r = await self.web.conversations_replies(channel=channel, ts=thread_ts,
                                                         limit=200, cursor=cursor)
                page = r.get("messages", [])
                done = any(m.get("ts") == before_ts for m in page)
                msgs += [m for m in page if float(m.get("ts", 0)) < float(before_ts)]
                cursor = (r.get("response_metadata") or {}).get("next_cursor")
                if done or not cursor:
                    break
        except Exception:
            if not msgs:
                return []
        lines = [self._line(m) for m in msgs]
        if len(lines) <= HISTORY_FIRST + HISTORY_MESSAGES:
            return lines
        skipped = len(lines) - HISTORY_FIRST - HISTORY_MESSAGES
        return (lines[:HISTORY_FIRST] + [f"[... {skipped} messages skipped ...]"]
                + lines[-HISTORY_MESSAGES:])

    async def missed_dms(self, channel, thread_ts, after_ts, before_ts):
        """The member's messages in a DM (or one of its threads) after `after_ts` and before
        `before_ts`, oldest first, within the DM_CATCHUP_* bounds. [] if Slack fails."""
        after = max(float(after_ts), float(before_ts) - DM_CATCHUP_HOURS * 3600)
        kw = {"channel": channel, "oldest": f"{after:.6f}", "latest": before_ts,
              "inclusive": False, "limit": 200}
        if thread_ts is None:
            call = self.web.conversations_history
        else:
            call, kw["ts"] = self.web.conversations_replies, thread_ts
        msgs, cursor = [], None
        try:
            for _ in range(HISTORY_PAGES):
                r = await call(cursor=cursor, **kw)
                msgs += r.get("messages", [])
                cursor = (r.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
        except Exception as e:
            log.warning("couldn't read missed DMs in %s: %s", channel, e)
            return []
        msgs = sorted((m for m in msgs
                       if after < float(m.get("ts", 0)) < float(before_ts)
                       and not m.get("bot_id") and m.get("user") in self.members
                       and m.get("subtype") in (None, "file_share")),
                      key=lambda m: float(m["ts"]))
        lines = [self._line(m)[:DM_CATCHUP_CHARS].rstrip()
                 + (" [attachments, not downloaded]" if m.get("files") else "") for m in msgs]
        if len(lines) > DM_CATCHUP_MAX:
            lines = ([f"[... {len(lines) - DM_CATCHUP_MAX} earlier messages not shown ...]"]
                     + lines[-DM_CATCHUP_MAX:])
        return lines

    async def for_judge(self, channel, thread_ts, before_ts, member=None):
        """The conversation an approval request came from, for its judge (#133): who said
        what, oldest first, a lab member by their lab id and this manager as `manager`. A
        thread: its first message, its last JUDGE_MESSAGES and, in between, every message
        of `member` (the request's) of the past JUDGE_MEMBER_HOURS: what they asked for
        stays in view however busy the thread is. A DM: the same without a first. Gaps are
        marked "[... n messages skipped ...]". [] if Slack fails."""
        msgs = []
        since = float(before_ts) - JUDGE_MEMBER_HOURS * 3600
        try:
            if thread_ts is None:
                r = await self.web.conversations_history(channel=channel, latest=before_ts,
                                                         oldest=f"{since:.6f}", limit=200)
                msgs = r.get("messages", [])
            else:
                cursor = None
                for _ in range(HISTORY_PAGES):
                    r = await self.web.conversations_replies(channel=channel, ts=thread_ts,
                                                             limit=200, cursor=cursor)
                    msgs += r.get("messages", [])
                    cursor = (r.get("response_metadata") or {}).get("next_cursor")
                    if not cursor:
                        break
        except Exception as e:
            log.warning("couldn't read %s for a judge: %s", channel, e)
            if not msgs:
                return []
        msgs = sorted((m for m in msgs if float(m.get("ts", 0)) < float(before_ts)
                       and m.get("subtype") in (None, "file_share", "bot_message")),
                      key=lambda m: float(m["ts"]))
        uid = next((u for u, h in self.members.items() if h == member), None) \
            if member else None
        theirs = [i for i, m in enumerate(msgs) if uid and m.get("user") == uid
                  and not m.get("bot_id") and float(m["ts"]) >= since]
        keep = set(range(max(0, len(msgs) - JUDGE_MESSAGES), len(msgs)))
        keep |= set(theirs[-JUDGE_MEMBER_MAX:])
        if thread_ts is not None and msgs:
            keep.add(0)
        lines, last = [], -1
        for i in sorted(keep):
            if i - last > 1 and (last >= 0 or thread_ts is not None):
                lines.append(f"[... {i - last - 1} messages skipped ...]")
            last = i
            m = msgs[i]
            if m.get("user") == self.me:
                who = "manager"
            elif m.get("user") in self.members and not m.get("bot_id"):
                who = self.members[m["user"]]
            else:
                who = "other (" + ((m.get("bot_profile") or {}).get("name")
                                   or m.get("username") or "unknown") + ")"
            text = (m.get("text") or "").strip()
            if len(text) > JUDGE_CHARS:
                text = text[:JUDGE_CHARS] + " [...cut]"
            lines.append(f"[{who}]: {text}" + (" [attachments]" if m.get("files") else ""))
        return lines

    def _channel_line(self, m, replies=True):
        """A channel message for read_channel: when, who, its text, its files, its thread."""
        who = (self.members.get(m.get("user"))
               or (m.get("bot_profile") or {}).get("name") or m.get("username")
               or m.get("user") or "bot")
        if m.get("user") == self.me:
            who = "you"
        when = dt.datetime.fromtimestamp(float(m.get("ts", 0)), dt.timezone.utc)
        text = (m.get("text") or "").strip()
        if len(text) > CHANNEL_CHARS:
            text = text[:CHANNEL_CHARS] + " [...cut]"
        line = f"[{when:%m-%d %H:%M} UTC, ts {m.get('ts')}] {who}: {text}"
        files = [(f.get("name") or f.get("id") or "file") + _size(f.get("size"))
                 for f in m.get("files") or []]
        if files:
            line += " [files: " + ", ".join(files) + "]"
        if replies and m.get("reply_count") and m.get("thread_ts") == m.get("ts"):
            line += f" [thread: {m['reply_count']} replies, thread {m['ts']}]"
        return line

    async def _read(self, call, **kw):
        msgs, cursor = [], None
        for _ in range(HISTORY_PAGES):
            r = await call(limit=200, cursor=cursor, **kw)
            msgs += r.get("messages", [])
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return sorted(msgs, key=lambda m: float(m.get("ts", 0)))

    async def channel_recent(self, channel, before_ts):
        """The channel's last CHANNEL_RECENT top-level messages of the past day before
        `before_ts`, for a top-level mention. [] if Slack fails."""
        try:
            msgs = await self._read(self.web.conversations_history, channel=channel,
                                    oldest=f"{float(before_ts) - CHANNEL_RECENT_HOURS * 3600:.6f}",
                                    latest=before_ts, inclusive=False)
        except Exception as e:
            log.warning("couldn't read recent messages in %s: %s", channel, e)
            return []
        msgs = [m for m in msgs if float(m.get("ts", 0)) < float(before_ts)
                and m.get("subtype") in (None, "file_share", "bot_message")]
        return [self._channel_line(m) for m in msgs[-CHANNEL_RECENT:]]

    async def read_channel(self, channel, thread_ts=None, hours=72, limit=30,
                           download_key=None):
        """A channel's top level over the last `hours` (or one thread of it, whole), its
        last `limit` messages, oldest first; with `download_key`, their attachments are
        downloaded too (inbox/<key>). Returns (lines, local paths). Slack errors raise."""
        if thread_ts:
            msgs = await self._read(self.web.conversations_replies, channel=channel,
                                    ts=thread_ts)
            msgs = msgs[:1] + msgs[1:][-(limit - 1):] if len(msgs) > limit else msgs
        else:
            msgs = await self._read(self.web.conversations_history, channel=channel,
                                    oldest=f"{time.time() - hours * 3600:.6f}")
            msgs = msgs[-limit:]
        msgs = [m for m in msgs if m.get("subtype") in (None, "file_share", "bot_message",
                                                         "thread_broadcast")]
        lines = [self._channel_line(m, replies=not thread_ts) for m in msgs]
        paths = []
        if download_key:
            paths = await self._download([f for m in msgs for f in m.get("files") or []],
                                         download_key)
        return lines, paths

    async def thread_history(self, channel, thread_ts, before_ts):
        """The thread as everyone sees it, before `before_ts` (a guest's turn starts here)."""
        return await self._history(channel, thread_ts, before_ts)

    def _line(self, m):
        who = self.members.get(m.get("user"), m.get("username") or m.get("user") or "bot")
        if m.get("bot_id") and m.get("user") == self.me:
            who = "you"
        return f"{who}: {m.get('text', '')}"

    async def _on_socket(self, client: SocketModeClient, req: SocketModeRequest):
        await client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        if req.type == "interactive":
            p = req.payload or {}
            if p.get("type") != "block_actions" or self.on_action is None:
                return
            user = (p.get("user") or {}).get("id")
            msg = p.get("message") or {}
            where = {"channel": (p.get("channel") or {}).get("id"), "ts": msg.get("ts"),
                     "thread_ts": msg.get("thread_ts"), "text": msg.get("text") or ""}
            for a in p.get("actions") or []:
                try:            # the clicker is who Slack says it is: checked by the handler
                    await self.on_action(user, self.members.get(user), a.get("action_id"),
                                         a.get("value"), where)
                except Exception:
                    log.exception("handling a button failed")
            return
        if req.type != "events_api":
            return
        ev = (req.payload or {}).get("event") or {}
        try:
            await self._on_event(ev)
        except Exception:
            log.exception("handling a Slack event failed")

    async def _on_event(self, ev):
        etype, user = ev.get("type"), ev.get("user")
        if etype == "app_home_opened":
            if self.on_home is not None and ev.get("tab") == "home" and user in self.members:
                await self.on_home(user)
            return
        if ev.get("bot_id") or user == self.me or not user:
            return                      # never answer bots (including itself)
        if ev.get("subtype") not in (None, "file_share"):
            return                      # edits, joins, deletions...
        channel, ts = ev.get("channel"), ev.get("ts")
        private = ev.get("channel_type") == "im"
        mentioned_here = f"<@{self.me}>" in (ev.get("text") or "")

        if private:
            if etype != "message":
                return
            thread_ts, mentioned = ev.get("thread_ts"), True
        elif etype == "app_mention" and channel in self.flat and not ev.get("thread_ts"):
            thread_ts, mentioned = None, True       # a flat channel: answered at the top
        elif etype == "app_mention":
            thread_ts, mentioned = ev.get("thread_ts") or ts, True
        elif etype == "message" and ev.get("thread_ts"):
            thread_ts = ev["thread_ts"]
            if mentioned_here or (f"{channel}/{thread_ts}" not in self.engaged
                                  and channel not in self.flat):   # a flat one: every thread
                return                  # mentions arrive as app_mention; other threads aren't ours
            mentioned = False
        elif etype == "message" and channel in self.flat:
            if mentioned_here:
                return                  # it arrives as app_mention too
            thread_ts, mentioned = None, False
        else:
            return

        human = self.members.get(user)
        if human is None:
            if mentioned:
                await self.post(channel, thread_ts if not private else None,
                                "Sorry, I only work with members of this lab.")
            return
        ok, reason = self.may_use(human)
        if not ok:
            if mentioned:
                await self.post(channel, thread_ts if not private else None, reason)
            return

        history, recent = [], []
        key = channel if thread_ts is None else f"{channel}/{thread_ts}"
        if not private and thread_ts is None:       # a flat channel's top level
            recent = await self.channel_recent(channel, ts)
        elif not private and key not in self.engaged:
            self.engaged.add(key)
            if thread_ts != ts:         # mentioned partway through a thread: read it first
                history = await self._history(channel, thread_ts, ts)
                if channel in self.flat:    # ...and what the top level said before it
                    recent = await self.channel_recent(channel, thread_ts)
            else:                       # a new thread: what the channel was just saying
                recent = await self.channel_recent(channel, ts)
        files = await self._download(ev.get("files") or [], key) if ev.get("files") else []
        msg = Incoming(channel, thread_ts, ts, user, human, self._strip_mention(ev.get("text")),
                       private, mentioned, history, files)
        msg.channel_recent = recent
        await self.on_message(msg)

    async def start(self):
        auth = await self.web.auth_test()
        self.me = auth["user_id"]
        self.socket.socket_mode_request_listeners.append(self._on_socket)
        await self.socket.connect()

    async def stop(self):
        await self.socket.close()
