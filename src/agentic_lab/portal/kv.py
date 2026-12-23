"""The portal's key-value store: small shared data for pages, in one SQLite file next to the
portal's state.

  namespace   a page's own space, e.g. `branch-map:our-repo` (letters, digits, - _ . :)
  key         a string of up to 255 characters (may contain /, for prefixes)
  value       any JSON, up to 64 KiB
  version     each namespace counts its writes; every entry keeps the version that last
              changed it, who changed it and when. A delete leaves a marker, so a page that
              asks what changed since its version also learns what was deleted.

Each write is one transaction: a batch of sets and deletes is applied together or not at all.
"""
import datetime as dt
import json
import os
import re
import sqlite3
import threading

MAX_KEY = 255
MAX_VALUE = 64 * 1024
MAX_KEYS = 10_000                # live keys per namespace
MAX_BATCH = 1000                 # operations in one batch
_NS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
  ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT, version INTEGER NOT NULL,
  by TEXT NOT NULL, at TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (ns, key)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS entries_since ON entries (ns, version);
CREATE TABLE IF NOT EXISTS namespaces (ns TEXT PRIMARY KEY, version INTEGER NOT NULL);
"""


class KVError(ValueError):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def check_ns(ns):
    if not _NS.match(ns or ""):
        raise KVError("a namespace is letters, digits and - _ . : (up to 128), e.g. "
                      "branch-map:our-repo")


def check_key(key):
    if not key or len(key) > MAX_KEY:
        raise KVError(f"a key is 1 to {MAX_KEY} characters")


def encode(value):
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if len(text.encode()) > MAX_VALUE:
        raise KVError(f"a value is at most {MAX_VALUE // 1024} KiB of JSON", 413)
    return text


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class KV:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    def version(self, ns):
        r = self._db.execute("SELECT version FROM namespaces WHERE ns=?", (ns,)).fetchone()
        return r[0] if r else 0

    def read(self, ns, prefix="", since=None):
        """{version, items}: the live entries under `prefix`; with `since`, every entry
        changed after that version, deleted ones as {key, deleted: true, ...}."""
        check_ns(ns)
        like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._lock:
            if since is None:
                rows = self._db.execute(
                    "SELECT key, value, version, by, at, deleted FROM entries WHERE ns=? AND "
                    "deleted=0 AND key LIKE ? ESCAPE '\\' ORDER BY key", (ns, like)).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT key, value, version, by, at, deleted FROM entries WHERE ns=? AND "
                    "version>? AND key LIKE ? ESCAPE '\\' ORDER BY version, key",
                    (ns, since, like)).fetchall()
            v = self.version(ns)
        items = []
        for key, value, ver, by, at, deleted in rows:
            item = {"key": key, "version": ver, "by": by, "at": at}
            if deleted:
                item["deleted"] = True
            else:
                item["value"] = json.loads(value)
            items.append(item)
        return {"version": v, "items": items}

    def write(self, ns, by, sets=None, deletes=(), prefix=None, if_match=None):
        """Apply sets {key: value} and deletes [key] (and everything under `prefix`, if
        given) together; the namespace's new version (an empty write changes nothing). `if_match` {key: version}: write only
        if each key is still at that version (0: it doesn't exist)."""
        check_ns(ns)
        sets, deletes = dict(sets or {}), list(deletes or ())
        if len(sets) + len(deletes) > MAX_BATCH:
            raise KVError(f"at most {MAX_BATCH} operations at once", 413)
        for k in [*sets, *deletes]:
            check_key(k)
        enc = {k: encode(v) for k, v in sets.items()}
        if not enc and not deletes and prefix is None:     # nothing to do: nothing changes
            with self._lock:
                return self.version(ns)
        at = _now()
        with self._lock:
            db = self._db
            db.execute("BEGIN IMMEDIATE")
            try:
                for k, want in (if_match or {}).items():
                    r = db.execute("SELECT version, deleted FROM entries WHERE ns=? AND key=?",
                                   (ns, k)).fetchone()
                    have = r[0] if r and not r[1] else 0
                    if have != want:
                        raise KVError(f"{k!r} has changed (it's at version {have})", 412)
                v = self.version(ns) + 1
                if prefix is not None:
                    like = (prefix.replace("\\", "\\\\").replace("%", "\\%")
                            .replace("_", "\\_") + "%")
                    db.execute("UPDATE entries SET value=NULL, deleted=1, version=?, by=?, at=? "
                               "WHERE ns=? AND deleted=0 AND key LIKE ? ESCAPE '\\'",
                               (v, by, at, ns, like))
                for k in deletes:
                    db.execute("UPDATE entries SET value=NULL, deleted=1, version=?, by=?, at=? "
                               "WHERE ns=? AND key=? AND deleted=0", (v, by, at, ns, k))
                for k, text in enc.items():
                    db.execute("INSERT INTO entries (ns, key, value, version, by, at, deleted) "
                               "VALUES (?,?,?,?,?,?,0) ON CONFLICT (ns, key) DO UPDATE SET "
                               "value=excluded.value, version=excluded.version, by=excluded.by,"
                               " at=excluded.at, deleted=0", (ns, k, text, v, by, at))
                if enc:
                    n = db.execute("SELECT count(*) FROM entries WHERE ns=? AND deleted=0",
                                   (ns,)).fetchone()[0]
                    if n > MAX_KEYS:
                        raise KVError(f"a namespace holds at most {MAX_KEYS} keys", 413)
                db.execute("INSERT INTO namespaces (ns, version) VALUES (?, ?) ON CONFLICT (ns)"
                           " DO UPDATE SET version=excluded.version", (ns, v))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return v

    def backup(self, dest):
        """A consistent copy of the whole store at `dest` (written beside it, then renamed)."""
        tmp = dest + ".tmp"
        with self._lock:
            out = sqlite3.connect(tmp)
            try:
                self._db.backup(out)
            finally:
                out.close()
        os.replace(tmp, dest)
        return dest


def snapshot_loop(kv, folder, stop, keep=7, every_s=24 * 3600):
    """A daily copy of the store in `folder` (kv-<date>.sqlite), keeping the last `keep`:
    what the lab copies off the machine. The first one right away."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    while True:
        try:
            day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
            kv.backup(os.path.join(folder, f"kv-{day}.sqlite"))
            old = sorted(f for f in os.listdir(folder)
                         if f.startswith("kv-") and f.endswith(".sqlite"))
            for f in old[:-keep]:
                os.remove(os.path.join(folder, f))
        except (OSError, sqlite3.Error) as e:
            print(f"portal kv: snapshot failed: {e}", flush=True)
        if stop.wait(every_s):
            return
