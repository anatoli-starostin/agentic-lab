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

    def view(self):
        return asdict(self)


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
    out = {"what": what, "why": _short(why, 200) if why else None, "note": note,
           "blocked": blocked[:5] or None,
           "task": _short(a.get("task"), 200) if a.get("task") else None,
           "progress": _short(a.get("progress"), 300) if a.get("progress") else None}
    return {k: v for k, v in out.items() if v}


# ── the broker ───────────────────────────────────────────────────────────────

class Broker:
    """Requests and grants as files under `root`. `humans` maps a human id to
    {"slack_user": ..., "timeout_s": ...}; `agents` maps an agent id to its lab.yaml entry
    (role, human, access). Both come from lab.yaml."""

    def __init__(self, root, humans, agents=None, reachable=None):
        """`reachable(agent)`: the hosts its sandbox already allows (lab.yaml's standing
        grants, its GitHub hosts, the tailnet): never offered as grants again."""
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
        with self._lock:
            self._save(req)
        self._notify(req)
        return req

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
            if action in ("hour", "task") and not req.options:
                raise BrokerError("nothing to grant for this request")
            if action != "deny" and TRUNCATED in req.detail:
                raise BrokerError("not shown in full, so it can only be denied")
            t = now()
            decision = {"action": action, "by": req.human, "at": _iso(t), "note": note}
            if action in ("hour", "task"):
                until = t + (dt.timedelta(hours=1) if action == "hour" else TASK_GRANT_MAX)
                grants = [{**o, "expires": _iso(until), "granted_by": req.human,
                           "task_id": req.task_id if action == "task" else None,
                           "request": req.id} for o in req.options]
                self._add_grants(req.agent, grants)
                decision["grants"] = grants
            req.state, req.decision = DECIDED, decision
            self._save(req)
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
