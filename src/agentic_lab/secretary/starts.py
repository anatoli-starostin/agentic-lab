"""Machines being powered on (#134): answer at once with an ETA, say when each is ready.

A power-on (or a shared-VM claim) no longer waits for the cloud: the start is sent without
waiting (Nebius `--async`; EC2's start never waited), the reply says when it should be
ready (`eta_s`: this machine's own past starts, else its pool's, else the lab's, else
DEFAULT_ETA_S), and the machine is watched here until it is:

- **ready**: every lab agent on it (workers, managers) answers (on a shared VM, its
  holder's worker, which holds the lease: it can take tasks), and no catch-up deploy is
  still running on it (catchup.on_boot);
- **failed**: the cloud still says it's stopped (or in error) GRACE_S after the start: it
  never started (no capacity, a quota...). A shared VM is then given back to the pool;
- **timed out**: not ready after TIMEOUT_S; said, and no longer watched.

Whoever asked is told, where they asked (`notify` targets): the Slack conversation of a
request to the secretary, or the manager that asked for its member (secretary/api.py),
which then gets a turn in its conversation (e.g. to submit the task that needed it). The
watch list is a file, so a secretary restart (a deploy) doesn't drop it.
"""
import datetime as dt
import json
import os
import statistics

GRACE_S = 180           # the cloud says it's still stopped (or in error) after this: failed
TIMEOUT_S = 15 * 60     # not ready after this: said, and no longer watched
DEFAULT_ETA_S = 120     # no past start to go by
HISTORY = 5             # the last N ready times of a machine make its ETA
FAILED_STATES = ("STOPPED", "ERROR", "DELETED", "DELETING")


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _key(target):
    return json.dumps(target, sort_keys=True)


class Starts:
    """{host: {"since", "member", "notify": [target, ...]}} in `path`."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.data = dict(json.load(f).get("hosts") or {})
        except (OSError, ValueError, AttributeError):
            self.data = {}

    def save(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), mode=0o700, exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump({"hosts": self.data}, f, indent=1)
        os.replace(tmp, self.path)

    def watch(self, host, notify=None, member=None, now=None):
        """Watch `host` from now (a start already watched keeps its time); `notify`: who to
        tell (a target dict), added to those already waiting."""
        rec = self.data.setdefault(host, {"since": (now or _now()).isoformat(
            timespec="seconds"), "member": member, "notify": []})
        if member and not rec.get("member"):
            rec["member"] = member
        if notify and _key(notify) not in {_key(t) for t in rec["notify"]}:
            rec["notify"].append(notify)
        self.save()

    def done(self, host):
        self.data.pop(host, None)
        self.save()

    def pending(self):
        return dict(self.data)


def elapsed(rec, now=None):
    try:
        since = dt.datetime.fromisoformat(rec["since"])
    except (KeyError, TypeError, ValueError):
        return 0.0
    return ((now or _now()) - since).total_seconds()


def readiness(lab, host, rec, state, power=None, booting=False, now=None):
    """("ready" | "failed" | "timeout" | None, a short reason) for a watched start.
    `state`: the latest snapshot (agents up, leases); `power`: the cloud's word now."""
    agents = (state or {}).get("agents") or {}
    here = [a for a, x in lab.agents.items() if x.get("host") == host
            and x.get("role") in ("worker", "manager")]
    lease_ok = True
    if lab.pool_of(host):
        w = lab.pool_worker(host, rec.get("member")) if rec.get("member") else None
        lease_ok = w is None or bool(((agents.get(w) or {}).get("pool") or {}).get("active"))
        if w is not None:       # a shared VM: its holder's worker is the one that counts
            here = [w]
    down = [a for a in here if not (agents.get(a) or {}).get("up")]
    up = (power or "").upper() == "RUNNING" if not here else not down
    if up and lease_ok and not booting:
        return "ready", ""
    t = elapsed(rec, now)
    if (power or "").upper() in FAILED_STATES and t > GRACE_S:
        return "failed", f"the cloud says it's {power.lower()}, {_mins(t)} after the start"
    if t > TIMEOUT_S:
        why = ("still updating (a missed deploy)" if booting
               else f"{', '.join(down)} not answering" if down
               else "its worker doesn't hold the VM yet" if not lease_ok
               else f"the cloud says {(power or 'unknown').lower()}")
        return "timeout", why
    return None, ""


def eta_s(lab, host, events):
    """Seconds this machine should take to be ready: the median of its own last starts,
    else of its pool's machines, else of the lab's, else DEFAULT_ETA_S."""
    ready = [e for e in events if e.get("kind") == "ready" and e.get("seconds")]
    pool = lab.pool_of(host)
    for pick in (lambda e: e.get("host") == host,
                 lambda e: pool is not None and lab.pool_of(e.get("host")) == pool,
                 lambda e: True):
        xs = [float(e["seconds"]) for e in ready if pick(e)][-HISTORY:]
        if xs:
            return statistics.median(xs)
    return DEFAULT_ETA_S


def say_eta(s):
    """`about 1½ min`: rounded up to half minutes, at least 1 minute."""
    halves = max(2, -(-int(s) // 30))
    whole, half = divmod(halves, 2)
    return f"about {whole}{'½' if half else ''} min"


def _mins(s):
    s = int(round(s))
    return f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


def took(s):
    return _mins(s)
