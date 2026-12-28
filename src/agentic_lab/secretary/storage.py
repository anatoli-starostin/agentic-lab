"""The lab's bucket against its quota, at the top of the dashboards (web and Slack Home).

    storage:
      url: https://storage.eu-north1.nebius.cloud     # the S3 endpoint
      bucket: lab-data
      region: eu-north1
      quota_tib: 16          # the provider's quota for it (Nebius: storage.bucket.size.*)
      key: portal-data       # the service whose s3-key reads it (a read-only one will do)

The secretary lists the whole bucket every EVERY_MIN minutes, in the background (a
listing reads 1000 objects a request), and keeps the last reading across restarts: how
much it holds, and how much of it each top-level folder (a member's, when it's named after
one). The quota is the provider's number, written down here: its own quota API needs more
than the read-only key (a raised quota is a lab.yaml change).
"""
import datetime as dt
import json
import os
import tempfile

from .. import s3
from .disks import gb

EVERY_MIN = 60
WARN_PCT, BAD_PCT = 80, 90
TIB = 2**40
_KEYS = {"url", "bucket", "region", "quota_tib", "key"}


def check(cfg):
    """[(where, message)] for lab.yaml's `storage:`."""
    if not isinstance(cfg, dict):
        return [("storage", "a mapping {url, bucket, region, quota_tib, key}")]
    out = [("storage", f"unknown key {k!r}") for k in sorted(set(cfg) - _KEYS)]
    for k in ("url", "bucket", "region", "key"):
        if not isinstance(cfg.get(k), str) or not cfg.get(k):
            out.append((f"storage.{k}", "required (text)"))
    if isinstance(cfg.get("url"), str) and not cfg["url"].startswith("https://"):
        out.append(("storage.url", "an https:// endpoint"))
    q = cfg.get("quota_tib")
    if isinstance(q, bool) or not isinstance(q, (int, float)) or q <= 0:
        out.append(("storage.quota_tib", "the quota in TiB, a number above 0"))
    return out


def config(lab):
    cfg = lab.data.get("storage")
    return cfg if isinstance(cfg, dict) and not check(cfg) else None


def measure(cfg, key_text, now=None, get=None):
    """A reading: {at, bytes, objects, by: {folder: bytes}}; raises on a bad key or an
    unreachable bucket."""
    keys = s3.key_pair(key_text)
    if keys is None:
        raise ValueError(f"no usable s3-key for service:{cfg['key']}")
    kw = {"get": get} if get else {}
    got = s3.bucket_sizes(cfg["url"], cfg["bucket"], cfg["region"], keys, **kw)
    at = (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")
    return {"at": at, **got}


class Reading:
    """The last reading, kept in a file (a restart shows it at once, not an hour later)."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.data = json.load(f) or None
        except (OSError, ValueError):
            self.data = None

    def due(self, now=None, every=dt.timedelta(minutes=EVERY_MIN)):
        now = now or dt.datetime.now(dt.timezone.utc)
        try:
            return now - dt.datetime.fromisoformat(self.data["at"]) >= every
        except (TypeError, KeyError, ValueError):
            return True

    def save(self, data):
        self.data = data
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)


def view(lab, reading, error=None):
    """What the dashboards draw: {bucket, used, quota, pct, level, at, by: [{who, name,
    bytes}], error}, or None when there's no `storage:` or nothing measured yet."""
    cfg = config(lab)
    if cfg is None or (not reading and not error):
        return None
    quota = int(cfg["quota_tib"] * TIB)
    out = {"bucket": cfg["bucket"], "quota": quota, "error": error}
    if reading:
        used = int(reading.get("bytes") or 0)
        pct = round(100 * used / quota, 1)
        by = sorted(((w, n) for w, n in (reading.get("by") or {}).items() if n),
                    key=lambda x: -x[1])
        out.update(used=used, pct=pct, at=reading.get("at"), objects=reading.get("objects"),
                   level="bad" if pct >= BAD_PCT else "warn" if pct >= WARN_PCT else "ok",
                   by=[{"who": w, "bytes": n,
                        "name": ((lab.humans.get(w) or {}).get("name") or w) if w in lab.humans
                        else (f"{w}/" if w else "top level")} for w, n in by])
    return out


def line(v, limit=4):
    """("10.5 TB of 17.6 TB", "Anatoly 5.4 TB, Eugene 4.9 TB, …"), plain text."""
    head = f"{tb(v['used'])} of {tb(v['quota'])}"
    parts = [f"{x['name']} {tb(x['bytes'])}" for x in v["by"][:limit]]
    if len(v["by"]) > limit:
        parts.append(f"{len(v['by']) - limit} more")
    return head, ", ".join(parts)


def tb(n):
    return f"{n / 1e12:,.1f} TB" if n >= 1e12 else gb(n)
