"""The approval broker (DESIGN.md §6.3): code, not an LLM, decides who answered.

A worker that needs something outside its sandbox files a request here. The broker asks the
human (through a channel: Slack DM), and records the decision only when it comes from that
human's own verified interaction. A request waits for its human's answer; if the human set
a timeout (`timeout_s` in lab.yaml, or their own override from Slack, #77), an unanswered
request is denied when it runs out, and can't be decided any more. Workers pull
decisions from the broker; nothing else can hand them one.

Decisions:
    once    this one action runs (e.g. one command outside the sandbox)
    grant   widen the agent's sandbox for a while: a domain, a writable folder or a tool,
            for 1 hour or for the rest of the task. Grants are stored here, and workers
            fetch their active grants when a session starts.
    deny    with an optional note from the human ("do it differently")
    timeout nobody answered in time (only with a timeout set)
    withdrawn the agent stopped waiting (e.g. its task was cancelled)
"""
import datetime as dt
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from urllib.parse import urlparse

from ..policy import grants as G

PENDING, DECIDED = "pending", "decided"
# a manager's proposed new permission bible (#133, policy/bible.py): decided like any
# request, by its member only (approve = "once"), and applied only then
BIBLE_TOOL = "lab:permission_bible"
JUDGE_S = 90                    # a manager's judgement after this: the member is asked
ALWAYS = dt.timedelta(days=3650)    # an "always" grant (revocable like any other)
# never decided by a bible, whatever it says: credentials and the lab's own configuration
SECRET_PATHS = re.compile(
    r"\.config/agentic-lab|/etc/agentic-lab|claude-oauth-token|\.ssh/|id_(?:rsa|ed25519|ecdsa)"
    r"|\.aws/credentials|\.netrc|\.git-credentials|\.docker/config\.json|/secrets?/"
    r"|\.local/state/agentic-lab", re.I)
ACTIONS = ("once", "hour", "task", "deny")
TASK_GRANT_MAX = dt.timedelta(hours=24)      # a "this task" grant never outlives a day
DEFAULT_TIMEOUT_S = None        # no timeout: a request waits for its human (lab.yaml: timeout_s)
TIMEOUT_BOUNDS_S = (60, 7 * 86400)      # a member's own timeout: 1 minute to 7 days, or none


class BrokerError(ValueError):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc)


def _iso(t):
    return t.isoformat(timespec="seconds")


@dataclass
class Request:
    id: str
    agent: str              # the worker asking (authenticated by its token)
    task_id: str | None
    human: str              # who decides: the task's requester
    tool: str
    detail: str             # what will happen: the command, the path, the URL...
    violations: list        # what the sandbox refused just before ("network example.com:443")
    options: list           # grants that could cover it: [{"kind": "domain", "value": ...}]
    created: str
    expires: str
    state: str = PENDING
    decision: dict | None = None
    context: str | None = None      # a manager's note for the human
    channel_ref: dict = field(default_factory=dict)   # e.g. the Slack message, to update it
    manager: str | None = None      # the manager whose task (or own action) this is
    requester_confirmed: bool = False   # the human came from a manager's task registration
    # in plain words, for the human (summary()): what it wants, the agent's own reason, the
    # task and its latest progress. The agent's words are its claim; `detail` is what runs
    about: dict | None = None
    # judged by its manager against the member's permission bible first (#133): {"state":
    # "waiting" | "asked", "manager", "until", "version", "answer" (the judge's, as it came),
    # and when asked: "reason" (for the member), "problem" (for the agents), "asked" (when)};
    # asked: the member is asked as usual (the bible didn't settle it, or the manager didn't
    # answer in time), their timeout counting from then
    judge: dict | None = None

    def view(self):
        return asdict(self)


def _digest(text):
    """A bible's text, in short: a default changed in lab.yaml is a new bible too."""
    import hashlib
    return hashlib.sha256((text or "").encode()).hexdigest()[:16]


def _answer_record(answer):
    """A judge's answer as it came (#133), kept on the request: its fields, cut to size."""
    a = answer if isinstance(answer, dict) else {}
    out = {k: str(a[k])[:1000] for k in ("decision", "quote", "scope", "reason")
           if a.get(k) is not None}
    if a.get("clause") is not None:
        out["clause"] = str(a["clause"])[:20]
    return out


# ── what a request could be granted ──────────────────────────────────────────

_URL = re.compile(r"\bhttps?://[^\s'\"<>;|&)`]+")    # a shell's ; | & ) ` end it
_VIOLATION_HOST = re.compile(r"network(?:-outbound)?\s+([A-Za-z0-9.-]+\.[A-Za-z]{2,})(?::\d+)?")


# approved one at a time, never granted for a while: a long run outlives the session and
# its network isn't limited
ONE_OFF_ONLY = ("mcp__lab__start_run",)


def allowed_host(host, allowed):
    """Is `host` in a sandbox allow list (exact, or `*.domain` for its subdomains)?"""
    host = host.lower()
    for a in allowed:
        a = str(a).lower()
        if host == a or (a.startswith("*.") and host.endswith(a[1:])):
            return True
    return False


def grant_options(tool, tool_input, violations):
    """The grants a human could give instead of a one-off approval."""
    opts = []
    if tool in ONE_OFF_ONLY:
        return opts

    def add(kind, value):
        o = {"kind": kind, "value": value}
        if value and o not in opts:
            opts.append(o)

    for v in violations or []:
        m = _VIOLATION_HOST.search(v)
        if m:
            add("domain", m.group(1).lower())
    if tool == "Bash":
        for url in _URL.findall(tool_input.get("command", "")):
            host = urlparse(url).hostname
            if host and not host.replace(".", "").isdigit():
                add("domain", host.lower())
    elif tool in ("Write", "Edit", "NotebookEdit"):
        path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        folder = os.path.dirname(path)
        if folder.startswith(("/", "~/")) and not G.write_refused(folder):
            add("write", folder)            # only what a write grant may name at all
    elif tool in ("WebFetch", "WebSearch") or (tool.startswith("mcp__") and
                                                 G.grantable_tool(tool)):
        add("tool", tool)
    return opts


MAX_DETAIL = 20000          # characters shown; a longer request can only be denied
TRUNCATED = "⚠ TRUNCATED"   # marks a detail that isn't shown in full


# characters that print as nothing (or as a blank) though they're "printable"
BLANKS = {0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800, 0x034F, 0x17B4, 0x17B5, 0x180E, 0x2060,
          0x3000, 0x00A0, 0x00AD, 0xFEFF, 0x061C, 0x200B, 0x200C, 0x200D, 0x11A3, 0x11A4,
          0x11A5, 0x11A6, 0x11A7, 0x1D159, 0x1D173, 0x1D174, 0x1D175, 0x1D176, 0x1D177,
          0x1D178, 0x1D179, 0x1D17A, 0xFFFC, 0xFFFD, 0x2028, 0x2029, 0x202F, 0x205F}


def _shown(c, ascii_only):
    import unicodedata
    o = ord(c)
    if c == "\n" or 0x20 <= o < 0x7F:
        return c
    if ascii_only or o in BLANKS or unicodedata.category(c)[0] in "CMZ":
        return f"\\x{o:02x}" if o < 0x80 else f"\\u{{{o:x}}}"   # \u{…}: never ambiguous
    return c


def _non_ascii_note(text):
    """A line before file content that holds non-ASCII letters (which can look like ASCII
    ones): how many, and the first few, escaped."""
    odd = [c for c in text if ord(c) >= 0x80]
    if not odd:
        return ""
    first = " ".join(f"\\u{{{ord(c):x}}}" for c in dict.fromkeys(odd[:200]))
    return (f"⚠ the content has {len(odd)} non-ASCII characters (look-alikes of ASCII "
            f"letters among them?): {first[:200]}\n")


def visible(text, ascii_only=False):
    """Text made reviewable: runs of spaces or tabs shown with their count, long runs of
    blank lines counted, and every character that could hide something (controls, marks,
    blanks and fillers that print as nothing) as an escape. `ascii_only`: everything
    outside ASCII escaped (commands, paths, addresses)."""
    import re as _re
    text = "".join(_shown(c, ascii_only) for c in text)     # first: the markers stay as is
    text = _re.sub(r" {8,}", lambda m: f" ⟨{len(m.group())} blanks⟩ ", text)
    return _re.sub(r"\n{4,}", lambda m: f"\n⟨{len(m.group())} line breaks⟩\n", text)


def _full(text, ascii_only=False):
    text = visible(text, ascii_only)
    if len(text) > MAX_DETAIL:
        return (text[:MAX_DETAIL]
                + f"\n{TRUNCATED}: {len(text) - MAX_DETAIL} more characters not shown")
    return text


def describe(tool, tool_input):
    """What the agent wants to do, in full (nothing approved is hidden)."""
    if tool == "Bash":
        return _full(tool_input.get("command", ""), ascii_only=True)
    path = visible(str(tool_input.get("file_path") or tool_input.get("notebook_path")),
                   ascii_only=True)
    if tool == "Write":
        content = str(tool_input.get("content", ""))
        return _full(f"Write {path}:\n{_non_ascii_note(content)}{content}")
    if tool == "Edit":
        new = str(tool_input.get("new_string", ""))
        return _full(f"Edit {path}:\n{_non_ascii_note(new)}--- replace:\n"
                     f"{tool_input.get('old_string', '')}\n--- with:\n{new}")
    if tool in ("MultiEdit", "NotebookEdit"):
        return _full(f"{tool} {path}:\n{json.dumps(tool_input, indent=1)}")
    if tool == "WebFetch":
        return _full(f"fetch {tool_input.get('url', '')}", ascii_only=True)
    if tool == "WebSearch":
        return _full(f"search: {tool_input.get('query', '')}")
    if tool == "mcp__lab__start_run":
        return _full(f"start a long run as the agent, until it ends or is stopped; the "
                     f"agent's file rules, network not limited ({tool_input.get('name', 'run')})"
                     + (f" [in {tool_input['cwd']}]" if tool_input.get("cwd") else "")
                     + f":\n{tool_input.get('command', '')}", ascii_only=True)
    return _full(f"{tool} {json.dumps(tool_input, indent=1)}")


def _host(text):
    try:
        return urlparse(str(text)).hostname or ""
    except ValueError:
        return ""


def _short(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


_GIT = re.compile(r"(^|[\s;&|(`$])(git|gh)(\s|$)")


WHY_CHARS = 600         # the agent's own description of a request, as shown


def summary(tool, tool_input, violations=(), about=None):
    """A request in plain words, for the human deciding: `what` it would do, `why` (the
    agent's own description of it, when the tool has one), `blocked` (the hosts or paths the
    sandbox refused), and the task's title and latest progress (`about`, from the agent).
    Derived from the request itself, never written by a model: the literal `detail` is
    still what's approved."""
    i = tool_input if isinstance(tool_input, dict) else {}
    path = str(i.get("file_path") or i.get("notebook_path") or "")
    if tool == "Bash":
        what = ("run a command outside its sandbox" if i.get("dangerouslyDisableSandbox")
                else "run a command")
    elif tool == "mcp__lab__start_run":
        what = f"start a long run ({_short(i.get('name') or 'run', 60)})"
    elif tool == "WebFetch":
        what = f"open a page on {_host(i.get('url')) or 'the web'}"
    elif tool == "WebSearch":
        what = "search the web for " + _short(i.get("query"), 80)
    elif tool == "Read":
        what = f"read {path}"
    elif tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        what = f"change {path}"
    elif tool == "Monitor" and isinstance(i.get("ws"), dict):
        what = f"open a live connection to {_host(i['ws'].get('url')) or 'an address'}"
    elif tool == "Monitor":
        what = "watch a command's output"
    elif tool == "Workflow":
        what = "start a workflow of sub-agents (more Claude sessions on the member's seat)"
    else:
        what = f"use {tool}"
    why = i.get("description") or (i.get("prompt") if tool == "WebFetch" else None)
    blocked = []
    for v in violations or ():
        m = _VIOLATION_HOST.search(str(v))
        if m and m.group(1) not in blocked:
            blocked.append(m.group(1))
    a = about if isinstance(about, dict) else {}
    note = None
    if (tool == "Bash" and i.get("dangerouslyDisableSandbox")
            and _GIT.search(str(i.get("command") or ""))):
        note = ("Outside the sandbox this command gets no GitHub credentials (the lab keeps "
                "them from approved commands): its git or gh calls to GitHub will fail. To "
                "let it reach GitHub, allow the host it needs instead: it then runs inside the "
                "sandbox, with them.")
    out = {"what": what, "why": _short(why, WHY_CHARS) if why else None, "note": note,
           "blocked": blocked[:5] or None,
           "task": _short(a.get("task"), 200) if a.get("task") else None,
           "progress": _short(a.get("progress"), 300) if a.get("progress") else None}
    return {k: v for k, v in out.items() if v}


# ── the broker ───────────────────────────────────────────────────────────────

class Broker:
    """Requests and grants as files under `root`. `humans` maps a human id to
    {"slack_user": ..., "timeout_s": ...}; `agents` maps an agent id to its lab.yaml entry
    (role, human, access). Both come from lab.yaml."""

    def __init__(self, root, humans, agents=None, reachable=None, default_bible=None):
        """`reachable(agent)`: the hosts its sandbox already allows (lab.yaml's standing
        grants, its GitHub hosts, the tailnet): never offered as grants again.
        `default_bible`: lab.yaml's, in force for a member who hasn't approved one."""
        from ..policy import bible as BB
        self.default_bible = BB.normalize(default_bible) if (default_bible or "").strip() \
            else ""
        self.root = root
        self.humans = humans
        self.agents = agents or {}
        self.reachable = reachable
        self.req_dir = os.path.join(root, "requests")
        self.grant_dir = os.path.join(root, "grants")
        self.task_dir = os.path.join(root, "tasks")
        for d in (self.req_dir, self.grant_dir, self.task_dir):
            os.makedirs(d, mode=0o700, exist_ok=True)
        self._lock = threading.RLock()
        self.listeners = []         # callables(request) told about new/decided requests
        # requests waiting for a manager's judgement (#133): an index, so the managers'
        # frequent polls don't read every request file; rebuilt from the files at start
        self._judging = {r.id for r in self.pending()
                         if (r.judge or {}).get("state") == "waiting"}

    # storage
    def _write(self, path, data):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)

    def _req_path(self, rid):
        if not rid.startswith("r-") or not rid[2:].isalnum():
            raise BrokerError(f"bad request id {rid!r}")
        return os.path.join(self.req_dir, rid + ".json")

    def get(self, rid) -> Request:
        try:
            with open(self._req_path(rid)) as f:
                return Request(**json.load(f))
        except FileNotFoundError:
            raise BrokerError(f"no request {rid!r}") from None

    def _save(self, req):
        self._write(self._req_path(req.id), req.view())

    # members' own approval timeouts (#77): lab.yaml is the default, an override wins until
    # it's reset or its `until` passes. A timeout only ever denies, so it may change at runtime.
    def _timeouts_path(self):
        return os.path.join(self.root, "timeouts.json")

    def _overrides(self):
        try:
            with open(self._timeouts_path()) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:      # unreadable: lab.yaml's for everyone, said
            logging.getLogger("agentic_lab.broker").warning(
                "members' approval timeouts unreadable (%s): using lab.yaml's", e)
            return {}

    def timeout_for(self, human):
        """(seconds or None, where it comes from) for a new request to `human`."""
        d = self.timeout_detail(human)
        return d["timeout_s"], d["source"]

    def timeout_detail(self, human):
        """`human`'s effective timeout: {timeout_s, source, by, until} (by and until: None
        unless it's their own override)."""
        o = self._overrides().get(human)
        if o and (not o.get("until") or now() < dt.datetime.fromisoformat(o["until"])):
            return {"timeout_s": o.get("timeout_s"), "by": o.get("by"), "until": o.get("until"),
                    "source": f"set by {o.get('by')}" + (
                        f" until {o['until']}" if o.get("until") else "")}
        return {"timeout_s": (self.humans.get(human) or {}).get("timeout_s") or DEFAULT_TIMEOUT_S,
                "source": "lab.yaml", "by": None, "until": None}

    def set_timeout(self, human, timeout_s, by, until=None):
        """Override `human`'s timeout (None: no timeout); `reset` with timeout_s="default"."""
        if human not in self.humans:
            raise BrokerError(f"unknown human {human!r}")
        if timeout_s not in (None, "default") and not (
                isinstance(timeout_s, int) and not isinstance(timeout_s, bool)
                and TIMEOUT_BOUNDS_S[0] <= timeout_s <= TIMEOUT_BOUNDS_S[1]):
            raise BrokerError("a timeout is 1 minute to 7 days, or none")
        if until is not None:
            u = dt.datetime.fromisoformat(until)
            u = u if u.tzinfo else u.replace(tzinfo=dt.timezone.utc)     # naive: UTC
            if u <= now():
                raise BrokerError("`until` is already past")
            until = _iso(u)
        with self._lock:
            o = self._overrides()
            if timeout_s == "default":
                o.pop(human, None)
            else:
                o[human] = {"timeout_s": timeout_s, "until": until, "by": by, "at": _iso(now())}
            self._write(self._timeouts_path(), o)
        return self.timeout_for(human)

    # auto mode (#133): the member's manager decides by their bible on its own; what the
    # bible doesn't settle isn't run (the agent told why) instead of waiting for them.
    # lab.yaml's humans.<id>.auto_mode is the default; the member turns it on or off from
    # Slack (auto.json), for good or until a time.
    def _auto_path(self):
        return os.path.join(self.root, "auto.json")

    def _autos(self):
        try:
            with open(self._auto_path()) as f:
                return json.load(f) or {}
        except (OSError, ValueError):
            return {}

    def auto_detail(self, human):
        """`human`'s auto mode: {on, until, note, by, source}."""
        o = self._autos().get(human)
        if o and (not o.get("until") or now() < dt.datetime.fromisoformat(o["until"])):
            return {"on": bool(o.get("on")), "until": o.get("until"), "note": o.get("note"),
                    "by": o.get("by"), "source": f"set by {o.get('by')}"}
        return {"on": bool((self.humans.get(human) or {}).get("auto_mode")), "until": None,
                "note": None, "by": None, "source": "lab.yaml"}

    def auto_of(self, human):
        """{until, note} while `human`'s requests are in auto mode, else None."""
        d = self.auto_detail(human)
        return {"until": d["until"], "note": d["note"]} if d["on"] else None

    def set_auto(self, human, on, by, until=None, note=None):
        """Auto mode on or off for `human` (until `until`, an ISO time, then back to
        lab.yaml's), or `on` "default": lab.yaml's from now."""
        if human not in self.humans:
            raise BrokerError(f"unknown human {human!r}")
        if on not in (True, False, "default"):
            raise BrokerError("auto mode is on, off or default")
        if until is not None:
            u = dt.datetime.fromisoformat(until)
            u = u if u.tzinfo else u.replace(tzinfo=dt.timezone.utc)     # naive: UTC
            if u <= now():
                raise BrokerError("`until` is already past")
            until = _iso(u)
        with self._lock:
            a = self._autos()
            if on == "default":
                a.pop(human, None)
            else:
                a[human] = {"on": on, "until": until, "by": by, "at": _iso(now()),
                            "note": (str(note or "").strip()[:200] or None)}
            self._write(self._auto_path(), a)
        return self.auto_detail(human)

    def pending(self, human=None):
        out = []
        for name in sorted(os.listdir(self.req_dir)):
            if name.startswith("r-") and name.endswith(".json"):
                r = self.get(name[:-5])
                if r.state == PENDING and (human is None or r.human == human):
                    out.append(r)
        return out

    def _notify(self, req):
        for fn in self.listeners:
            fn(req)

    # tasks managers registered: who really asked for them
    def _task_path(self, task_id):
        if not task_id.startswith("t-") or not task_id[2:].isalnum():
            raise BrokerError(f"bad task id {task_id!r}")
        return os.path.join(self.task_dir, task_id + ".json")

    def register_task(self, manager, worker, task_id, requester):
        """A manager records who asked for a task it submitted. A worker's later requests
        for that task then go to this human, whatever the worker claims."""
        if requester not in self.humans:
            raise BrokerError(f"unknown human {requester!r}")
        self.check_access(manager, requester)
        with self._lock:
            path = self._task_path(task_id)
            if os.path.exists(path):
                raise BrokerError(f"task {task_id} is already registered")
            self._write(path, {"manager": manager, "worker": worker, "requester": requester})

    def registered_task(self, task_id):
        try:
            with open(self._task_path(task_id)) as f:
                return json.load(f)
        except (FileNotFoundError, BrokerError):
            return None

    def check_access(self, agent, human):
        """May `human` use `agent`? A dedicated agent serves only its own human."""
        a = self.agents.get(agent)
        if a is None:
            raise BrokerError(f"unknown agent {agent!r}")
        if a.get("access", "dedicated") == "dedicated" and a.get("human") != human:
            raise BrokerError(f"{agent} is dedicated to {a.get('human')}, not {human}")

    # requests
    def submit(self, agent, human, tool, tool_input, task_id=None, violations=(),
               role="worker", about=None) -> Request:
        """File a request. For a worker's task registered by a manager, the registered
        requester is asked (the worker's claim only counts for unregistered tasks). A
        manager's own request goes to the member it names, if they may use that manager."""
        manager, confirmed = None, False
        if role == "manager":
            manager = agent
            if human not in self.humans:
                raise BrokerError(f"unknown human {human!r}")
            self.check_access(agent, human)
            confirmed = True
        elif task_id:
            reg = self.registered_task(task_id)
            if reg is not None:
                if reg["worker"] != agent:
                    raise BrokerError(f"task {task_id} isn't {agent}'s")
                human, manager, confirmed = reg["requester"], reg["manager"], True
        if human not in self.humans:
            raise BrokerError(f"unknown human {human!r}")
        timeout = self.timeout_for(human)[0]       # None: no timeout
        t = now()
        req = Request(
            id=f"r-{t.strftime('%Y%m%d%H%M%S%f')}{secrets.token_hex(3)}", agent=agent,
            task_id=task_id, human=human, tool=tool, detail=describe(tool, tool_input),
            violations=list(violations or [])[-5:],
            options=self._new_only(agent, grant_options(tool, tool_input, violations)),
            created=_iso(t),
            expires=_iso(t + dt.timedelta(seconds=int(timeout))) if timeout else None,
            manager=manager, requester_confirmed=confirmed,
            about=summary(tool, tool_input, violations, about))
        req.judge = self._judge_first(req)
        with self._lock:
            self._save(req)
            if (req.judge or {}).get("state") == "waiting":
                self._judging.add(req.id)
        self._notify(req)
        return req

    # permission bibles (#133): one per manager and member, versioned, changed only by the
    # member approving a proposal of their manager's
    def _bible_path(self, manager, member):
        for x in (manager, member):
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", x or ""):
                raise BrokerError(f"bad id {x!r}")
        return os.path.join(self.root, "bibles", manager, member + ".json")

    def _bible_versions(self, manager, member):
        try:
            with open(self._bible_path(manager, member)) as f:
                return list(json.load(f).get("versions") or [])
        except FileNotFoundError:
            return []

    def bible(self, manager, member):
        """The bible in force: {version, text, approved_by, at, proposed_by, why}. Before
        the member approves one of their own: version 0, lab.yaml's default_bible
        (`default`: true), or no text (the member decides everything)."""
        v = self._bible_versions(manager, member)
        if v and v[-1].get("default"):      # they chose the lab's default: as it is now
            return {**v[-1], "text": self.default_bible, "default": True}
        if v:
            return dict(v[-1])
        return {"version": 0, "text": self.default_bible,
                "approved_by": "the lab (its default)" if self.default_bible else None,
                "at": None, "proposed_by": None, "why": None,
                "default": bool(self.default_bible)}

    def bibles(self):
        """{manager: {member: the bible in force}} for every bible there is (admins' view)."""
        out, root = {}, os.path.join(self.root, "bibles")
        for m in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            for name in sorted(os.listdir(os.path.join(root, m))):
                if name.endswith(".json"):
                    b = self.bible(m, name[:-5])
                    if b["version"]:
                        out.setdefault(m, {})[name[:-5]] = b
        return out

    def bible_member(self, req):
        """Whose bible decides `req` (None: no bible may): the member's own agent, theirs;
        an agent on a seat with an approver (a shared manager's own seat and its worker),
        that seat's, whoever the task is for: it's that agent's rules, not the member's."""
        owner = (self.agents.get(req.agent) or {}).get("human")
        if owner == req.human:
            return req.human
        if owner and (self.humans.get(owner) or {}).get("approver"):
            return owner
        return None

    def bible_on(self, member):
        """Is `member`'s manager allowed to decide by their bible (lab.yaml)?"""
        return bool((self.humans.get(member) or {}).get("permission_bible"))

    def _judge_first(self, req):
        """Whether a new request goes to its manager's judgement before its member (#133):
        their bible is switched on and not empty, and no limit says it's the member's.
        None: asked at once, as without a bible."""
        who = self.bible_member(req) or req.human
        if req.tool == BIBLE_TOOL or not req.manager or not self.bible_on(who):
            return None
        b = self.bible(req.manager, who)
        if not b["text"].strip():
            return None
        why = self.beyond_bibles(req)
        if why:
            return {"state": "asked", "manager": req.manager, "version": b["version"],
                    "reason": why}
        return {"state": "waiting", "manager": req.manager, "version": b["version"],
                "digest": _digest(b["text"]),
                "until": _iso(now() + dt.timedelta(seconds=JUDGE_S))}

    def beyond_bibles(self, req):
        """Why no bible may decide `req` (None if one may): limits in code, whatever a
        bible says."""
        if self.bible_member(req) is None:
            return "it's for an agent that isn't the member's own"
        if TRUNCATED in req.detail:
            return "it's too long to show in full"
        text = " ".join([req.detail, *[str(o.get("value")) for o in req.options]])
        if SECRET_PATHS.search(text):
            return "it touches credentials or the lab's configuration"
        return None

    def for_judging(self, manager):
        """The requests waiting for `manager`'s judgement, with what it judges them by."""
        out = []
        for r in self._waiting():
            j = r.judge or {}
            if j.get("manager") == manager:
                who = self.bible_member(r) or r.human
                b = self.bible(manager, who)
                out.append({**{k: r.view()[k] for k in ("id", "agent", "task_id", "human",
                                                          "tool", "detail", "violations",
                                                          "options", "about", "created")},
                            "bible": {"version": b["version"], "text": b["text"],
                                      "default": bool(b.get("default"))},
                            "facts": {"auto": self.auto_of(who)},
                            "now": _iso(now())})
        return out

    def judgement(self, rid, manager, answer) -> Request:
        """`manager`'s judgement of a request against the member's bible, checked here:
        approve or deny only on a clause of the bible in force that says so, quoted word for
        word, within its scope. Anything else: the member is asked."""
        from ..policy import bible as BB
        with self._lock:
            req = self.get(rid)
            j = req.judge or {}
            if j.get("manager") != manager:
                raise BrokerError(f"no request {rid!r}")
            if req.state != PENDING or j.get("state") != "waiting":
                self._judging.discard(rid)
                return req
            self._judging.discard(rid)
            req.judge = {**j, "answer": _answer_record(answer)}   # as it came, whatever next
            who = self.bible_member(req) or req.human
            b = self.bible(manager, who)
            decision = str((answer or {}).get("decision") or "ask").lower()
            reason = str((answer or {}).get("reason") or "").strip()[:500]
            clause, problem = None, None
            if decision not in ("approve", "deny"):
                problem = reason or "the bible doesn't settle it"
            elif b["version"] != j.get("version") or not b["text"].strip() or (
                    j.get("digest") and j["digest"] != _digest(b["text"])):
                problem = "the bible changed while it was being judged"
            else:
                try:
                    n = int((answer or {}).get("clause"))
                    clause = next(c for c in BB.parse(b["text"]) if c["n"] == n)
                except (TypeError, ValueError, StopIteration):
                    problem = "its answer named no clause of the bible"
            if clause is not None:
                quote = " ".join(str((answer or {}).get("quote") or "").split())
                want = "ALLOW" if decision == "approve" else "DENY"
                if clause["effect"] != want:
                    problem = f"clause {clause['n']} is {clause['effect']}, not {want}"
                elif len(quote) < 8 or quote.lower() not in " ".join(
                        clause["text"].split()).lower():
                    problem = f"its quote isn't the words of clause {clause['n']}"
                elif clause.get("auto") and not self.auto_of(who):
                    problem = (f"clause {clause['n']} applies only in auto mode, and it's "
                               "off")
            if problem:
                whose = "your" if who == req.human else f"{who}'s"
                self._ask_member(req, f"{manager} didn't decide it by {whose} bible: "
                                      f"{problem}", problem)
                notify = req
            else:
                notify = self._apply_judgement(req, manager, decision, clause, b["version"],
                                               (answer or {}).get("scope"), reason, quote)
        self._notify(notify)
        return notify

    def _apply_judgement(self, req, manager, decision, clause, version, scope, reason, quote):
        from ..policy import bible as BB
        t = now()
        record = {"clause": clause["n"], "version": version, "quote": quote,
                  "reason": reason, "tell": clause["tell"], "manager": manager}
        if decision == "deny":
            req.state = DECIDED
            req.decision = {"action": "deny", "by": f"manager:{manager}", "at": _iso(t),
                            "note": f"Denied by {manager} under clause {clause['n']} of "
                                    f"{self.bible_member(req) or req.human}'s permission bible"
                                    + (f": {reason}" if reason else "."), "bible": record}
            self._save(req)
            return req
        scope = BB.within(str(scope or "once"), clause["scope"])
        if not req.options or req.tool in ONE_OFF_ONLY:
            scope = "once"          # nothing to grant, or a long run: this one, approved
        record["scope"] = scope
        decision = {"action": "once", "by": f"manager:{manager}", "at": _iso(t),
                    "note": None, "bible": record}
        if scope != "once":
            until = (t + TASK_GRANT_MAX if scope == "task" else t + ALWAYS
                     if scope == "always" else t + dt.timedelta(hours=int(scope.split()[0])))
            grants = [{**o, "expires": _iso(until), "granted_by": f"{manager} (bible clause "
                       f"{clause['n']})", "task_id": req.task_id if scope == "task" else None,
                       "request": req.id, **({"always": True} if scope == "always" else {})}
                      for o in req.options]
            self._add_grants(req.agent, grants)
            decision.update(action="task" if scope == "task" else "hour", grants=grants)
        req.state, req.decision = DECIDED, decision
        self._save(req)
        return req

    def _waiting(self):
        """The requests still waiting for a judgement (the index, checked against the files:
        one decided or withdrawn meanwhile drops out)."""
        out = []
        for rid in sorted(self._judging):
            try:
                r = self.get(rid)
            except BrokerError:
                r = None
            if r is None or r.state != PENDING or (r.judge or {}).get("state") != "waiting":
                self._judging.discard(rid)
            else:
                out.append(r)
        return out

    def _ask_member(self, req, reason, problem=None):
        """The member decides it after all: told `reason`; `problem` is the same for the
        agents (without "your bible"). Their timeout, if they have one, counts from now:
        the judging took none of their time."""
        t = now()
        req.judge = {**(req.judge or {}), "state": "asked", "reason": reason,
                     "problem": problem or reason, "asked": _iso(t)}
        timeout = self.timeout_for(req.human)[0]
        if req.expires and timeout:
            req.expires = _iso(t + dt.timedelta(seconds=int(timeout)))
        auto = self.auto_of(self.bible_member(req) or req.human)
        if auto:                # auto mode: not waiting for them; closed now, agent told why
            req.state = DECIDED
            req.decision = {"action": "auto", "by": None, "at": _iso(t), "note": None,
                            "auto": auto}
        self._save(req)
        self._judging.discard(req.id)

    def judge_expire(self):
        """Requests their manager didn't judge in time: asked of the member now."""
        out = []
        with self._lock:
            for req in self._waiting():
                j = req.judge or {}
                if now() >= dt.datetime.fromisoformat(j["until"]):
                    self._ask_member(req, f"{j.get('manager')} didn't decide it in time",
                                     "the manager didn't judge it in time")
                    out.append(req)
        for req in out:
            self._notify(req)
        return out

    def history(self, human=None, days=7, limit=500):
        """Requests of the past `days` (only `human`'s when given), newest first: what the
        approvals history page shows, decided by the member, under their bible or not."""
        since = f"r-{(now() - dt.timedelta(days=days)).strftime('%Y%m%d%H%M%S')}"
        out = []
        for name in sorted(os.listdir(self.req_dir), reverse=True):
            if not (name.startswith("r-") and name.endswith(".json")):
                continue
            if name[:-5] < since:
                break                   # ids begin with their time: the rest are older
            try:
                r = self.get(name[:-5])
            except (BrokerError, OSError, ValueError, TypeError):
                continue
            if human is None or r.human == human:
                out.append(r)
                if len(out) >= limit:
                    break
        return out

    def revoke(self, rid, by_slack_user=None, by_human=None) -> Request:
        """The member takes back the grants a request gave (e.g. one their manager gave
        under their bible). Their bible stays as it is. `by_slack_user`: who clicked in
        Slack; `by_human`: the member the approvals page identified (the secretary's)."""
        with self._lock:
            req = self.get(rid)
            if by_human is not None:
                if by_human != req.human:
                    raise BrokerError("only the person it was for can revoke it")
            else:
                expected = self.humans.get(req.human, {}).get("slack_user")
                if not expected or by_slack_user != expected:
                    raise BrokerError("only the person it was for can revoke it")
            if not (req.decision or {}).get("grants"):
                raise BrokerError("it granted nothing to revoke")
            if req.decision.get("revoked"):
                raise BrokerError("already revoked")
            try:
                with open(self._grant_path(req.agent)) as f:
                    all_grants = json.load(f)
            except FileNotFoundError:
                all_grants = []
            kept = [g for g in all_grants if g.get("request") != rid]
            if len(kept) != len(all_grants):
                self._write(self._grant_path(req.agent), kept)
            req.decision = {**(req.decision or {}), "revoked": _iso(now())}
            self._save(req)
        self._notify(req)
        return req

    def propose_bible(self, manager, member, text, why=None, default=False) -> Request:
        """A manager proposes a new version of its member's bible: a request to the member
        (the change in full), which takes effect only when they approve it. `default`: the
        lab's default bible instead of a text (it then follows lab.yaml's changes)."""
        from ..policy import bible as BB
        if (self.agents.get(manager) or {}).get("role") != "manager":
            raise BrokerError("only a manager has a bible")
        if member not in self.humans:
            raise BrokerError(f"unknown human {member!r}")
        self.check_access(manager, member)
        if not self.bible_on(member):
            raise BrokerError(f"permission bibles aren't switched on for {member} (lab.yaml: "
                              "humans.<id>.permission_bible)")
        cur = self.bible(manager, member)
        if default:
            if not self.default_bible:
                raise BrokerError("this lab has no default bible (lab.yaml: default_bible)")
            if cur.get("default"):
                raise BrokerError("the lab's default is the bible in force already")
            text = self.default_bible
        else:
            try:
                text = BB.normalize(text)
            except BB.BibleError as e:
                raise BrokerError(f"not a valid bible: {e}") from None
            if text == cur["text"] and not cur.get("default"):
                raise BrokerError("that's the bible already in force: no change")
        timeout = self.timeout_for(member)[0]
        t = now()
        why = (str(why or "").strip() or None)
        req = Request(
            id=f"r-{t.strftime('%Y%m%d%H%M%S%f')}{secrets.token_hex(3)}", agent=manager,
            task_id=None, human=member, tool=BIBLE_TOOL, detail=BB.diff(cur["text"], text),
            violations=[], options=[], created=_iso(t),
            expires=_iso(t + dt.timedelta(seconds=int(timeout))) if timeout else None,
            manager=manager, requester_confirmed=True,
            about={"what": "go back to the lab's default permission bible (it follows the "
                           "lab's changes)" if default else "change your permission bible",
                   "why": why and why[:500],
                   "bible": {"base": cur["version"], "text": text,
                             **({"default": True} if default else {})}})
        with self._lock:
            replaced = self._close_bible_proposals(manager, member, "replaced by a newer "
                                                   "proposal")
            self._save(req)
        for r in replaced:
            self._notify(r)
        self._notify(req)
        return req

    def _close_bible_proposals(self, manager, member, why, keep=None):
        """Withdraw the pending bible proposals for this manager and member (but `keep`)."""
        out = []
        for r in self.pending(member):
            if r.tool == BIBLE_TOOL and r.agent == manager and r.id != keep:
                r.state = DECIDED
                r.decision = {"action": "withdrawn", "by": None, "at": _iso(now()),
                              "note": why}
                self._save(r)
                out.append(r)
        return out

    def _apply_bible(self, req):
        """The member approved `req`: its text becomes the next version (if the bible is
        still the one it was proposed against). Returns the new version number."""
        b = (req.about or {}).get("bible") or {}
        cur = self.bible(req.agent, req.human)
        if b.get("base") != cur["version"]:
            raise BrokerError("the bible changed since this was proposed, so it can't be "
                              "approved: ask your manager for a new proposal")
        v = cur["version"] + 1
        versions = self._bible_versions(req.agent, req.human) + [{
            "version": v, "text": b.get("text") or "", "approved_by": req.human,
            **({"default": True} if b.get("default") else {}),
            "at": _iso(now()), "proposed_by": req.agent, "why": (req.about or {}).get("why"),
            "request": req.id}]
        path = self._bible_path(req.agent, req.human)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        self._write(path, {"versions": versions})
        return v

    def decide(self, rid, action, by_slack_user, note=None) -> Request:
        """Record a human's decision. `by_slack_user` must be the request's human: the
        channel passes the verified identity of whoever clicked or replied."""
        if action not in ACTIONS:
            raise BrokerError(f"unknown action {action!r}")
        with self._lock:
            req = self.get(rid)
            if req.state == PENDING and req.expires and now() >= dt.datetime.fromisoformat(
                    req.expires):
                self._time_out(req)         # past its deadline: a timeout, never a yes
                self._notify(req)           # (listeners only schedule their updates)
                raise BrokerError("it timed out before your answer, so it was denied")
            if req.state != PENDING:
                raise BrokerError("already decided")
            expected = self.humans.get(req.human, {}).get("slack_user")
            if not expected or by_slack_user != expected:
                raise BrokerError("only the person asked can decide this request")
            if req.tool == BIBLE_TOOL and action not in ("once", "deny"):
                raise BrokerError("a bible change is approved or denied")
            if action in ("hour", "task") and not req.options:
                raise BrokerError("nothing to grant for this request")
            if action != "deny" and TRUNCATED in req.detail:
                raise BrokerError("not shown in full, so it can only be denied")
            t = now()
            decision = {"action": action, "by": req.human, "at": _iso(t), "note": note}
            if self.humans.get(req.human, {}).get("approver"):     # decided for that seat
                decision["approver"] = self.humans[req.human]["approver"]
            if action in ("hour", "task"):
                until = t + (dt.timedelta(hours=1) if action == "hour" else TASK_GRANT_MAX)
                grants = [{**o, "expires": _iso(until), "granted_by": req.human,
                           "task_id": req.task_id if action == "task" else None,
                           "request": req.id} for o in req.options]
                self._add_grants(req.agent, grants)
                decision["grants"] = grants
            closed = []
            if req.tool == BIBLE_TOOL and action == "once":
                decision["bible_version"] = self._apply_bible(req)
                closed = self._close_bible_proposals(req.agent, req.human,
                                                     "the bible changed", keep=req.id)
            req.state, req.decision = DECIDED, decision
            self._save(req)
        for r in closed:
            self._notify(r)
        self._notify(req)
        return req

    def expire(self):
        """Deny every pending request past its deadline. Returns those it expired."""
        out = []
        with self._lock:
            for req in self.pending():
                if req.expires and now() >= dt.datetime.fromisoformat(req.expires):
                    self._time_out(req)
                    out.append(req)
        for req in out:
            self._notify(req)
        return out

    def _time_out(self, req):
        req.state = DECIDED
        req.decision = {"action": "timeout", "by": None, "at": _iso(now()), "note": None}
        self._save(req)

    def withdraw(self, rid, agent):
        """The agent that filed a request stops waiting for it (its task was cancelled):
        it's closed, so nobody is asked about it any more."""
        with self._lock:
            req = self.get(rid)
            if req.agent != agent:
                raise BrokerError(f"no request {rid!r}")
            if req.state != PENDING:
                return req
            req.state = DECIDED
            req.decision = {"action": "withdrawn", "by": None, "at": _iso(now()), "note": None}
            self._save(req)
        self._notify(req)
        return req

    def for_manager(self, manager):
        """Pending requests a manager may see: those of its tasks and its own."""
        return [r for r in self.pending() if r.manager == manager or r.agent == manager]

    def add_context(self, rid, text, manager=None):
        """A manager's note shown to the human with the request (it can't decide)."""
        with self._lock:
            req = self.get(rid)
            if manager is not None and req.manager != manager:
                raise BrokerError(f"no request {rid!r}")
            if req.state != PENDING:
                raise BrokerError("already decided")
            req.context = text[:1000]
            self._save(req)
        self._notify(req)
        return req

    def set_channel_ref(self, rid, ref):
        with self._lock:
            req = self.get(rid)
            req.channel_ref = ref
            self._save(req)

    # grants
    def _grant_path(self, agent):
        if not re.fullmatch(r"[a-z][a-z0-9-]*", agent):
            raise BrokerError(f"bad agent id {agent!r}")
        return os.path.join(self.grant_dir, agent + ".json")

    def _add_grants(self, agent, grants):
        current = self.grants(agent)
        self._write(self._grant_path(agent), current + grants)

    def _new_only(self, agent, options):
        """`options` without the hosts the agent can already reach: its sandbox's own (a
        URL in a command is offered even when it's allowed, e.g. the data bucket's
        endpoint), and its active grants."""
        have = set()
        if self.reachable is not None:
            try:
                have |= set(self.reachable(agent) or ())
            except Exception:
                logging.getLogger("agentic_lab.broker").exception("the hosts %s can reach", agent)
        have |= {g["value"] for g in self.grants(agent) if g.get("kind") == "domain"}
        return [o for o in options if not (o["kind"] == "domain" and allowed_host(o["value"], have))]

    def grants(self, agent, task_done=()):
        """The agent's active grants (expired ones and those of finished tasks dropped)."""
        try:
            with open(self._grant_path(agent)) as f:
                all_grants = json.load(f)
        except FileNotFoundError:
            return []
        t = now()
        return [g for g in all_grants if dt.datetime.fromisoformat(g["expires"]) > t
                and not (g.get("task_id") and g["task_id"] in task_done)]
