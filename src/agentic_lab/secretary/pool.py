"""Shared VMs: a pool of machines taken in turns, one member at a time (DESIGN.md §4.6).

A host with `pool: <name>` in lab.yaml is a shared VM. Every member who may use the pool has
their own worker on it (dedicated, `port:` of its own), and at any moment at most one of them
works there: the one of the member the secretary assigned the VM to.

- The assignments live in one file of the secretary's (`pool.json`), changed only under an
  exclusive lock (flock) with an atomic replace: a claim reads what's free and takes it in
  one step, so two claims (two Slack turns, the console) never get the same VM.
- The workers enforce it too: a worker on a shared VM accepts tasks only while it holds the
  VM's lease, which the secretary sets (`pool_lease`, its own token only) and keeps in line
  with the assignments every round (reconcile). A worker that doesn't know refuses: a fresh
  or restarted one holds no lease until the secretary says so.
- A VM is a member's while it's on: when it's stopped (idle stop, or powered off), it goes
  back to the pool. Releasing one stops it (it's idle: releasing a busy one needs `force`,
  which stops it with its work).
- A VM the secretary has just powered off counts as on its way down (STOPPING) until a
  snapshot shows it stopped: a claim right after a release takes another one, or says to
  try again in a minute, instead of a VM that's shutting down and won't be powered on.
- A VM whose disk was 95% full or more at its last reading (secretary/disks.py, kept while
  it's off) is given only when no other is free, with a warning naming whose files fill it.
"""
import contextlib
import datetime as dt
import fcntl
import json
import os


class PoolError(RuntimeError):
    pass


# a VM in one of these states can't be given out now: it's on its way down
NOT_NOW = ("STOPPING", "DELETED", "DELETING")
# a worker with tasks in these states has something in flight (worker/tasks.py)
IN_FLIGHT = ("queued", "running", "awaiting_approval", "waiting")
# ready at once (a claim prefers them: nothing to wait for, and they're billed anyway)
READY = ("RUNNING",)


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Assignments:
    """{host: {"member", "since", "by"}} in `path`, changed under an exclusive lock."""

    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            return dict(d.get("hosts") or {})
        except (OSError, ValueError, AttributeError):
            return {}

    def read(self):
        """The assignments now (a copy)."""
        with self._locked() as hosts:
            return {h: dict(v) for h, v in hosts.items()}

    @contextlib.contextmanager
    def _locked(self):
        """The assignments, read under the lock; written back (atomically) if changed."""
        with open(self.path + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                hosts = self._load()
                before = json.dumps(hosts, sort_keys=True)
                yield hosts
                if json.dumps(hosts, sort_keys=True) != before:
                    tmp = f"{self.path}.{os.getpid()}.tmp"
                    with open(tmp, "w") as f:
                        json.dump({"hosts": hosts, "saved": _now()}, f, indent=1)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, self.path)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def holder(self, host):
        return (self.read().get(host) or {}).get("member")

    def claim(self, lab, member, count=1, pool=None, by=None, power=None, full=()):
        """Give `member` `count` free shared VMs (of `pool`; any pool if they're all in one),
        all or none, in one locked step. `power`: host -> its power state, if known (running
        ones first; none on its way down). `full`: the hosts whose disk was (nearly) full at
        their last reading: given only when no other is free. Returns the hosts, in the
        order taken."""
        if count < 1:
            raise PoolError("ask for at least one shared VM")
        pools = lab.pools()
        if not pools:
            raise PoolError("this lab has no shared VMs (no host with pool: in lab.yaml)")
        mine = {p: [h for h in hosts if lab.pool_worker(h, member)] for p, hosts in pools.items()}
        mine = {p: hs for p, hs in mine.items() if hs}
        name = (lab.humans.get(member) or {}).get("name") or member
        if pool is None:
            if not mine:
                raise PoolError(f"{name} has no worker on any shared VM: an admin adds one per "
                                "VM (lab.yaml) first")
            if len(mine) > 1:
                raise PoolError(f"say which pool: {', '.join(sorted(mine))}")
            pool = next(iter(mine))
        if pool not in pools:
            raise PoolError(f"no pool {pool!r} (pools: {', '.join(sorted(pools))})")
        if pool not in mine:
            raise PoolError(f"{name} has no worker on the shared VMs of pool {pool}")
        power = power or {}
        with self._locked() as hosts:
            for h in list(hosts):           # a VM removed from the pool frees its entry
                if lab.pool_of(h) is None:
                    del hosts[h]
            free = [h for h in mine[pool] if h not in hosts
                    and (power.get(h) or "").upper() not in NOT_NOW]
            free.sort(key=lambda h: (h in full, (power.get(h) or "").upper() not in READY))
            took, short = free[:count], None
            if len(free) < count:       # all or none (the clean-up above is still saved)
                held = sum(1 for h in pools[pool] if (hosts.get(h) or {}).get("member") == member)
                took, short = [], (
                    f"only {len(free)} shared VM(s) of pool {pool} free for {name} now, "
                    f"{count} asked" + (f" ({name} already has {held})" if held else "")
                    + ": none given")
            for h in took:
                hosts[h] = {"member": member, "since": _now(), "by": by or member}
        if short:
            raise PoolError(short)
        return took

    def release(self, member, hosts):
        """Give `hosts` back, those `member` holds (None: any holder, e.g. an admin's or an
        idle stop). Returns the hosts actually released."""
        out = []
        with self._locked() as held:
            for h in hosts:
                v = held.get(h)
                if v and (member is None or v.get("member") == member):
                    del held[h]
                    out.append(h)
        return out

    def of(self, member):
        """The VMs `member` holds."""
        return [h for h, v in self.read().items() if v.get("member") == member]


def table(lab, assignments, power=None):
    """Every shared VM: its pool, power state, who has it (and since when, which worker)."""
    power = power or {}
    rows = []
    for pool, hosts in lab.pools().items():
        for h in hosts:
            a = assignments.get(h) or {}
            m = a.get("member")
            rows.append({"host": h, "pool": pool, "power": power.get(h) or "unknown",
                         "member": m,
                         "member_name": ((lab.humans.get(m) or {}).get("name") or m) if m else None,
                         "since": a.get("since"),
                         "worker": lab.pool_worker(h, m) if m else None,
                         "workers": {(lab.agents[w].get("human")): w for w in lab.agents
                                     if lab.agents[w].get("host") == h
                                     and lab.agents[w].get("role") == "worker"}})
    return rows


def describe(rows, member=None):
    """The table in words, for Slack and the agents (`member`: whose point of view)."""
    if not rows:
        return "This lab has no shared VMs."
    lines = []
    for r in rows:
        who = (("yours" if r["member"] == member else f"{r['member_name']}'s")
               + f" since {r['since']} (worker {r['worker']})") if r["member"] else "free"
        can = "" if r["member"] or member is None or member in r["workers"] else \
            " (you have no worker there)"
        lines.append(f"- {r['host']} (pool {r['pool']}, {r['power'].lower()}): {who}{can}")
    free = sum(1 for r in rows if not r["member"])
    return f"Shared VMs: {free} of {len(rows)} free.\n" + "\n".join(lines)


def switched_out(state):
    """The workers on shared VMs not worth listing as workers (the Home tab, the dashboard):
    every member's but the holder's, unless it still has something in flight (tasks not yet
    finished, long runs: past tasks don't count). They aren't idle, they're switched out:
    the Shared VMs table says whose each VM is. From the snapshot's `pools` rows, so the views need no lab.yaml."""
    agents = (state or {}).get("agents") or {}
    out = set()
    for r in (state or {}).get("pools") or []:
        for w in (r.get("workers") or {}).values():
            if w == r.get("worker"):
                continue
            a = agents.get(w) or {}
            q = a.get("queue") or {}        # counts by state: finished ones don't count
            if any(q.get(k) for k in IN_FLIGHT) or a.get("runs"):
                continue
            out.add(w)
    return out


def desired_leases(lab, assignments):
    """{worker: should it hold its VM's lease} for every worker on a shared VM."""
    out = {}
    for aid, a in lab.agents.items():
        if a.get("role") == "worker" and lab.pool_of(a.get("host")):
            out[aid] = (assignments.get(a["host"]) or {}).get("member") == a.get("human")
    return out


def mismatches(lab, assignments, snapshot):
    """[(worker, lease it should hold)] for the reachable workers on shared VMs whose lease
    (their health: `pool.active`) isn't what the assignments say."""
    agents = (snapshot or {}).get("agents") or {}
    out = []
    for w, want in desired_leases(lab, assignments).items():
        s = agents.get(w) or {}
        if not s.get("up"):
            continue
        have = (s.get("pool") or {}).get("active")
        if have is None or bool(have) != want:
            out.append((w, want))
    return out
