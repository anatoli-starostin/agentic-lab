"""The portal's entries on disk.

    <root>/entries/<name>/meta.json        title, description, owner, visibility, versions
    <root>/entries/<name>/v<N>/...         each published version's files (the last KEEP)
    <root>/entries/<name>/data/...         live data files, replaced one at a time

A version is a tar.gz of the page's folder, unpacked as plain files and folders only.
"""
import datetime as dt
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import threading

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
VISIBILITY = ("team", "owner")
KEEP = 5                         # versions kept per entry
MAX_BYTES = 100 * 2**20          # unpacked size of one version
MAX_FILES = 5000
MAX_DATA_BYTES = 20 * 2**20      # one data file
_PATH = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")


class StoreError(Exception):
    pass


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def check_name(name):
    if not NAME.match(name or ""):
        raise StoreError("name: lowercase letters, digits and '-', at most 63, e.g. lut-48k-sweep")
    return name


def check_path(path):
    """A relative path of plain names (no '..', no leading '/')."""
    if not _PATH.match(path or "") or any(p in (".", "..") for p in path.split("/")):
        raise StoreError(f"bad path {path!r}")
    return path


class Store:
    def __init__(self, root):
        self.root = os.path.join(root, "entries")
        os.makedirs(self.root, mode=0o750, exist_ok=True)
        self._lock = threading.Lock()

    def _dir(self, name):
        return os.path.join(self.root, check_name(name))

    def meta(self, name):
        try:
            with open(os.path.join(self._dir(name), "meta.json")) as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return None

    def _save_meta(self, name, m):
        d = self._dir(name)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
        with os.fdopen(fd, "w") as f:
            json.dump(m, f, indent=1)
        os.replace(tmp, os.path.join(d, "meta.json"))

    def entries(self):
        out = []
        for name in sorted(os.listdir(self.root)):
            m = self.meta(name) if NAME.match(name) else None
            if m:
                out.append({"name": name, **m})
        return out

    def publish(self, name, archive, title, owner, by, description="", visibility="team"):
        """A new version of entry `name` from `archive` (tar.gz bytes). Only its owner (or
        an admin, checked by the caller) may publish over an existing entry."""
        check_name(name)
        if visibility not in VISIBILITY:
            raise StoreError(f"visibility: {' or '.join(VISIBILITY)}")
        if not (title or "").strip():
            raise StoreError("a title, please")
        with self._lock:
            d = self._dir(name)
            os.makedirs(d, mode=0o750, exist_ok=True)
            m = self.meta(name) or {"created": _now(), "owner": owner, "versions": []}
            n = (max(m["versions"]) if m["versions"] else 0) + 1
            target = os.path.join(d, f"v{n}")
            tmp = tempfile.mkdtemp(dir=d, prefix=".new-")
            try:
                _unpack(archive, tmp)
                if not os.path.isfile(os.path.join(tmp, "index.html")):
                    raise StoreError("the folder needs an index.html")
                os.replace(tmp, target)
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
            m.update({"title": title.strip()[:120], "description": (description or "")[:500],
                      "visibility": visibility, "updated": _now(), "by": by,
                      "versions": m["versions"] + [n]})
            for old in m["versions"][:-KEEP]:
                shutil.rmtree(os.path.join(d, f"v{old}"), ignore_errors=True)
            m["versions"] = m["versions"][-KEEP:]
            self._save_meta(name, m)
            return n

    def put_data(self, name, path, data, by):
        """Replace one live data file of an entry (served at /p/<name>/data/<path>)."""
        check_path(path)
        if len(data) > MAX_DATA_BYTES:
            raise StoreError(f"a data file may be at most {MAX_DATA_BYTES // 2**20} MB")
        with self._lock:
            m = self.meta(name)
            if m is None:
                raise StoreError(f"no entry {name!r}: publish its page first")
            full = os.path.join(self._dir(name), "data", *path.split("/"))
            os.makedirs(os.path.dirname(full), mode=0o750, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(full), prefix=".tmp-")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, full)
            m["updated"], m["by"] = _now(), by
            self._save_meta(name, m)

    def remove(self, name):
        with self._lock:
            d = self._dir(name)
            if not os.path.isdir(d):
                raise StoreError(f"no entry {name!r}")
            shutil.rmtree(d)

    def file(self, name, path):
        """The file to serve for /p/<name>/<path> (None if there's none)."""
        m = self.meta(name)
        if m is None or not m.get("versions"):
            return None
        path = path or "index.html"
        if path.endswith("/"):
            path += "index.html"
        try:
            check_path(path)
        except StoreError:
            return None
        parts = path.split("/")
        base = os.path.join(self._dir(name), "data" if parts[0] == "data" else
                            f"v{m['versions'][-1]}")
        full = os.path.join(base, *(parts[1:] if parts[0] == "data" else parts))
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if os.path.islink(full) or not os.path.isfile(full):
            return None
        return full


def _unpack(archive, dest):
    """Plain files and folders only; no links, devices, absolute paths or '..'."""
    total, count = 0, 0
    try:
        tf = tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz")
    except (tarfile.TarError, OSError) as e:
        raise StoreError(f"not a tar.gz archive ({e})") from None
    with tf:
        for member in tf:
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            name = name.rstrip("/")
            if name in ("", "."):       # the archive's own top folder (tar -C dir .)
                continue
            check_path(name)
            if member.isdir():
                os.makedirs(os.path.join(dest, name), mode=0o750, exist_ok=True)
                continue
            if not member.isfile():
                continue            # links, devices...: left out
            count += 1
            total += member.size
            if count > MAX_FILES or total > MAX_BYTES:
                raise StoreError(f"too big: at most {MAX_FILES} files, "
                                 f"{MAX_BYTES // 2**20} MB")
            out = os.path.join(dest, name)
            os.makedirs(os.path.dirname(out), mode=0o750, exist_ok=True)
            src = tf.extractfile(member)
            with open(out, "wb") as f:
                shutil.copyfileobj(src, f)


def pack(files):
    """A tar.gz of {relative path: bytes}."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, data in sorted(files.items()):
            info = tarfile.TarInfo(check_path(path))
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()
