"""The portal's pages: a folder of a git repository's branch (lab.yaml `portal.content`),
fetched every minute. GitHub holds them (history, review, backup); the portal keeps only
snapshots of the branch, so its machine can be rebuilt at any time.

    <content path>/<page>/index.html      a page (and anything next to it)
    <content path>/<page>/page.yaml       its card: title, description, owner, visibility

A snapshot is the folder at one commit, unpacked as plain files and folders (links left
out), swapped in whole: a page never shows half of a commit.
"""
import base64
import io
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time

import yaml

log = logging.getLogger("agentic_lab.portal")

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_PATH = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
VISIBILITY = ("team", "owner")
SYNC_EVERY_S = 60
MAX_BYTES = 500 * 2**20         # a snapshot, unpacked


def check_path(path):
    if not _PATH.match(path or "") or any(p in (".", "..") for p in path.split("/")):
        raise ValueError(f"bad path {path!r}")
    return path


class Content:
    def __init__(self, root, repo, branch="main", path="portal", token=None, run=subprocess.run):
        """`repo`: owner/name on GitHub; `token`: a GitHub token that can read it."""
        self.root, self.repo, self.branch = root, repo, branch
        self.path = path.strip("/")
        self.token, self.run = token, run
        self.git_dir = os.path.join(root, "repo.git")
        self.snaps = os.path.join(root, "snapshots")
        os.makedirs(self.snaps, mode=0o750, exist_ok=True)
        self._lock = threading.Lock()
        self.problem = None             # the last sync's error, for the landing page
        self.synced_at = None

    # ── fetching ─────────────────────────────────────────────────────────────

    def _git(self, *args, check=True):
        env = {"GIT_TERMINAL_PROMPT": "0", "HOME": self.root, "PATH": os.environ.get("PATH", ""),
               "GIT_CONFIG_NOSYSTEM": "1"}
        if self.token:                  # never on the command line: in the environment only
            basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
            env.update({"GIT_CONFIG_COUNT": "1",
                        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"})
        r = self.run(["git", f"--git-dir={self.git_dir}", *args], env=env, capture_output=True,
                     timeout=300)
        if check and r.returncode != 0:
            raise RuntimeError(f"git {args[0]}: {(r.stderr or b'').decode(errors='replace')[-300:]}")
        return r

    def url(self):
        return self.repo if "://" in self.repo else f"https://github.com/{self.repo}.git"

    def current(self):
        """The commit being served (None before the first sync)."""
        try:
            with open(os.path.join(self.root, "current")) as f:
                sha = f.read().strip()
            return sha if os.path.isdir(os.path.join(self.snaps, sha)) else None
        except FileNotFoundError:
            return None

    def sync(self):
        """Fetch the branch; a new commit becomes a new snapshot. Returns the commit."""
        with self._lock:
            try:
                if not os.path.isdir(self.git_dir):
                    self.run(["git", "init", "-q", "--bare", self.git_dir], check=True,
                             capture_output=True)
                self._git("fetch", "-q", "--depth", "1", self.url(),
                          f"+refs/heads/{self.branch}:refs/heads/{self.branch}")
                sha = self._git("rev-parse", f"refs/heads/{self.branch}").stdout.decode().strip()
                if sha != self.current():
                    self._snapshot(sha)
                self.problem, self.synced_at = None, time.time()
                return sha
            except Exception as e:      # keep serving the last snapshot
                self.problem = str(e)[:300]
                log.warning("portal: fetching %s %s failed: %s", self.repo, self.branch, e)
                return self.current()

    def _snapshot(self, sha):
        r = self._git("archive", "--format=tar", sha, self.path, check=False)
        tmp = tempfile.mkdtemp(dir=self.snaps, prefix=".new-")
        try:
            if r.returncode == 0:       # no such folder at this commit: an empty snapshot
                _unpack(r.stdout, self.path, tmp)
            os.replace(tmp, os.path.join(self.snaps, sha))
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        before = self.current()
        fd, t = tempfile.mkstemp(dir=self.root, prefix=".tmp-")
        with os.fdopen(fd, "w") as f:
            f.write(sha + "\n")
        os.replace(t, os.path.join(self.root, "current"))
        for old in os.listdir(self.snaps):      # the one before stays, for pages being read
            if old not in (sha, before) and not old.startswith("."):
                shutil.rmtree(os.path.join(self.snaps, old), ignore_errors=True)

    def loop(self, stop, every_s=SYNC_EVERY_S):
        while not stop.is_set():
            self.sync()
            stop.wait(every_s)

    # ── reading ──────────────────────────────────────────────────────────────

    def _base(self):
        sha = self.current()
        return os.path.join(self.snaps, sha) if sha else None

    def pages(self):
        """[{name, title, description, owner, visibility}] of the pages being served."""
        base = self._base()
        if base is None:
            return []
        out = []
        for name in sorted(os.listdir(base)):
            d = os.path.join(base, name)
            if not NAME.match(name) or not os.path.isfile(os.path.join(d, "index.html")):
                continue
            meta = {}
            try:
                with open(os.path.join(d, "page.yaml")) as f:
                    meta = yaml.safe_load(f) or {}
            except (OSError, yaml.YAMLError):
                pass
            if not isinstance(meta, dict):
                meta = {}
            vis = meta.get("visibility", "team")
            out.append({"name": name, "title": str(meta.get("title") or name)[:120],
                        "description": str(meta.get("description") or "")[:500],
                        "owner": meta.get("owner"),
                        "visibility": vis if vis in VISIBILITY else "team"})
        return out

    def page(self, name):
        return next((p for p in self.pages() if p["name"] == name), None)

    def file(self, name, path):
        """The file to serve for /p/<name>/<path>, or None."""
        base = self._base()
        if base is None or not NAME.match(name or ""):
            return None
        path = path or "index.html"
        if path.endswith("/"):
            path += "index.html"
        try:
            check_path(path)
        except ValueError:
            return None
        full = os.path.join(base, name, *path.split("/"))
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        return full if os.path.isfile(full) and not os.path.islink(full) else None


def _unpack(tar_bytes, prefix, dest):
    """The files under `prefix/` in a git archive, as plain files and folders only."""
    total = 0
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        for m in tf:
            if not m.name.startswith(prefix + "/"):
                continue
            rel = m.name[len(prefix) + 1:].rstrip("/")
            if not rel:
                continue
            try:
                check_path(rel)
            except ValueError:
                continue
            out = os.path.join(dest, *rel.split("/"))
            if m.isdir():
                os.makedirs(out, mode=0o750, exist_ok=True)
            elif m.isfile():            # links, submodules...: left out
                total += m.size
                if total > MAX_BYTES:
                    raise RuntimeError(f"portal/ is over {MAX_BYTES // 2**20} MB: keep data "
                                       "in the bucket, not in git")
                os.makedirs(os.path.dirname(out), mode=0o750, exist_ok=True)
                with open(out, "wb") as f:
                    shutil.copyfileobj(tf.extractfile(m), f)


def describe(content):
    """For the landing page: what's served."""
    sha = content.current()
    return {"commit": sha[:10] if sha else None, "problem": content.problem,
            "repo": content.repo, "branch": content.branch, "path": content.path}

