"""The lab's disks, as the secretary sees them (agentic_lab/disk.py scans each machine).

`table`: for every machine that reported a scan (its agents are up), how full its disk is and
whose files fill it: each home folder counts for its member (a worker's or manager's Linux
user, lab-<id>, for that agent's member; a member's own Linux user for them); the lab's
service users (secretary, broker, portal) and the rest of the used space (the system,
packages, shared caches) as "system". `members`: each member's total over the
machines. `Alerts`: a machine at or above the threshold (lab.yaml `disk_alert_pct`, 80 by
default) is announced with its per-member split; again only when it grows by STEP points
more or after a day, and once when it's back under the threshold by STEP points.
"""
import datetime as dt
import json
import os
import tempfile

DEFAULT_PCT = 80
STEP = 5                        # points: a new alert for the same machine, or "back under"
AGAIN_AFTER = dt.timedelta(hours=24)
FRESH = dt.timedelta(hours=1)   # an older scan isn't announced (its machine may be off)
SYSTEM, ADMIN, OTHER = "system", "admin", "other"
ADMIN_USERS = {"root", "ubuntu", "ds-admin", "admin", "ec2-user"}


def owner(lab, user):
    """The member a home folder counts for, or ADMIN / OTHER."""
    if user.startswith("lab-"):
        a = lab.agents.get(user[4:]) or {}
        if a.get("role") in ("worker", "manager") and a.get("human"):
            return a["human"]
        return SYSTEM               # the lab's services (secretary, broker, portal)
    if user in lab.humans:
        return user
    if user in ADMIN_USERS:
        return ADMIN
    return OTHER


def label(lab, who):
    if who in lab.humans:
        return (lab.humans.get(who) or {}).get("name") or who
    return {SYSTEM: "system and lab services", ADMIN: "admins", OTHER: "others"}.get(who, who)


def _parse(iso):
    try:
        return dt.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None


def table(lab, state):
    """[{host, at, total, used, free, pct, by: [{who, name, bytes}], unmeasured}], fullest
    first, from the freshest scan each machine's agents reported."""
    best = {}
    for a in ((state or {}).get("agents") or {}).values():
        d, host = a.get("disk"), a.get("host")
        if not d or not host or not d.get("total"):
            continue
        if host not in best or str(d.get("at", "")) > str(best[host].get("at", "")):
            best[host] = d
    rows = []
    for host, d in best.items():
        by, unmeasured, homes_sum = {}, [], 0
        for user, n in (d.get("homes") or {}).items():
            if n is None:
                unmeasured.append(user)
                continue
            who = owner(lab, user)
            by[who] = by.get(who, 0) + n
            homes_sum += n
        rest = max(0, int(d["used"]) - homes_sum)
        if rest:
            by[SYSTEM] = by.get(SYSTEM, 0) + rest
        split = sorted(({"who": w, "name": label(lab, w), "bytes": n} for w, n in by.items()
                        if n), key=lambda x: -x["bytes"])
        rows.append({"host": host, "at": d.get("at"), "total": d["total"], "used": d["used"],
                     "free": d.get("free"), "pct": round(100 * d["used"] / d["total"], 1),
                     "by": split, "unmeasured": unmeasured})
    return sorted(rows, key=lambda r: -r["pct"])


def members(lab, rows):
    """{member: {name, bytes, hosts: {host: bytes}}}: each member's files over the machines."""
    out = {}
    for r in rows:
        for x in r["by"]:
            if x["who"] not in lab.humans:
                continue
            m = out.setdefault(x["who"], {"name": x["name"], "bytes": 0, "hosts": {}})
            m["bytes"] += x["bytes"]
            m["hosts"][r["host"]] = x["bytes"]
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["bytes"]))


def gb(n):
    return f"{n / 1e9:,.0f} GB" if n >= 1e9 else f"{n / 1e6:,.0f} MB"


def split_text(row, limit=6):
    parts = [f"{x['name']} {gb(x['bytes'])}" for x in row["by"][:limit]]
    if len(row["by"]) > limit:
        parts.append(f"{len(row['by']) - limit} more")
    return ", ".join(parts)


def threshold(lab):
    try:
        return int(lab.data.get("disk_alert_pct", DEFAULT_PCT))
    except (TypeError, ValueError):
        return DEFAULT_PCT


CLAIM_MAX_PCT = 95              # a shared VM this full is given out only when no other is free


class Seen:
    """Each machine's latest disk reading, kept while it's off (a stopped shared VM reports
    nothing, but a claim should know it was full): {host: {pct, at, used, total, by}}."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.hosts = json.load(f) or {}
        except (OSError, ValueError):
            self.hosts = {}

    def update(self, rows):
        changed = False
        for r in rows:
            v = {"pct": r["pct"], "at": r.get("at"), "used": r["used"], "total": r["total"],
                 "by": [[x["name"], x["bytes"]] for x in r["by"][:4]]}
            if self.hosts.get(r["host"]) != v:
                self.hosts[r["host"]] = v
                changed = True
        if changed:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".")
            with os.fdopen(fd, "w") as f:
                json.dump(self.hosts, f)
            os.replace(tmp, self.path)

    def full(self, pct=CLAIM_MAX_PCT):
        """{host: its reading} for the machines at least `pct` full at their last reading."""
        return {h: v for h, v in self.hosts.items() if (v.get("pct") or 0) >= pct}

    def note(self, host):
        """"…'s disk was 100% full (371 GB of 371 GB, at …): Eugene 274 GB, …" or ""."""
        v = self.hosts.get(host)
        if not v:
            return ""
        who = ", ".join(f"{n} {gb(b)}" for n, b in v.get("by") or [])
        return (f"its disk was {v['pct']:.0f}% full at its last reading ({gb(v['used'])} of "
                f"{gb(v['total'])}, {v.get('at')})" + (f": {who}" if who else ""))


class Alerts:
    """Which machines were announced as full, and at what percentage (kept across restarts)."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.noted = json.load(f) or {}
        except (OSError, ValueError):
            self.noted = {}

    def _save(self):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".")
        with os.fdopen(fd, "w") as f:
            json.dump(self.noted, f)
        os.replace(tmp, self.path)

    def check(self, rows, pct, now=None):
        """The messages to announce now (each machine's latest scan, if fresh)."""
        now = now or dt.datetime.now(dt.timezone.utc)
        out, changed = [], False
        for r in rows:
            at = _parse(r.get("at"))
            if at is None or now - at > FRESH:
                continue
            h, p, seen = r["host"], r["pct"], self.noted.get(r["host"])
            if p >= pct:
                last = _parse((seen or {}).get("at"))
                if (seen is None or p >= seen["pct"] + STEP
                        or (last is not None and now - last >= AGAIN_AFTER)):
                    out.append(f":warning: *{h}* disk is {p:.0f}% full ({gb(r['used'])} of "
                               f"{gb(r['total'])}, {gb(r['free'] or 0)} free). By member: "
                               f"{split_text(r)}.")
                    self.noted[h] = {"pct": p, "at": now.isoformat(timespec="seconds")}
                    changed = True
            elif seen is not None and p < pct - STEP:
                out.append(f":white_check_mark: *{h}* disk is back to {p:.0f}% full.")
                del self.noted[h]
                changed = True
        if changed:
            self._save()
        return out
