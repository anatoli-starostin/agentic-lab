"""A manager's git workspaces (lab.yaml `workspaces` on a manager): repositories it works in
by itself, kept bounded however long it runs and however many conversations it has.

    workspaces:
      repos: [owner/repo, ...]   # the only ones it may clone here
      max: 8                     # worktrees at once (default 8)
      min_free_gb: 5             # below this free disk, it's told (default 5)

- **One clone per repository** (bare, `ws/<owner>__<repo>.git`), shared by all its
  conversations and fetched when asked. Reading needs no checkout: `git grep origin/main`,
  `git show origin/main:<path>`, `git log` on the clone.
- **A worktree only to change something**, one per branch (`ws/<repo>/<branch>`), reused
  by every turn on that branch (e.g. a pull request's follow-up).
- **One conversation at a time per worktree**: it's held by the conversation whose turn
  opened it until that turn ends; another is told it's busy.
- **A branch belongs to the task that started it**: the conversation (and member) that
  made it are kept. Another conversation, or a branch that already exists on GitHub, is
  refused unless it asks to continue that work: two tasks that happen to pick the same
  name never mix.
- **Removed by code, never with unpushed work**: once its pull request is merged or closed,
  or its branch is gone from GitHub, and everything in it is on GitHub. At the cap, the one
  unused longest goes, if it's pushed; if none can go, opening another is refused.
- **Push before the turn ends**: a turn that leaves a worktree with changes not on GitHub
  gets a note at its conversation's next turn.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import time

log = logging.getLogger("agentic_lab.manager")

DEFAULT_MAX, DEFAULT_MIN_FREE_GB = 8, 5
CLEANUP_EVERY_S = 600
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")


def check_config(ws):
    """[(where, message)] for a manager's `workspaces`."""
    out = []
    if not isinstance(ws, dict):
        return [("workspaces", "must be a mapping {repos, max, min_free_gb}")]
    for k in set(ws) - {"repos", "max", "min_free_gb"}:
        out.append(("workspaces", f"unknown key {k!r}"))
    repos = ws.get("repos")
    if not (isinstance(repos, list) and repos
            and all(isinstance(r, str) and _REPO.match(r) for r in repos)):
        out.append(("workspaces.repos", "a list of owner/repo"))
    for k, lo, hi in (("max", 1, 50), ("min_free_gb", 0, 10000)):
        v = ws.get(k)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool)
                              or not lo <= v <= hi):
            out.append((f"workspaces.{k}", f"a number from {lo} to {hi}"))
    return out


class WorkspaceError(Exception):
    pass


def _branch_ok(branch):
    return bool(_BRANCH.match(branch or "")) and ".." not in branch and not branch.endswith(
        (".lock", "/", ".")) and "//" not in branch


async def run_git(args, cwd=None, env=None, timeout=300):
    """git, in a subprocess: (exit code, output)."""
    p = await asyncio.create_subprocess_exec(
        "git", *args, cwd=cwd, env={**os.environ, **(env or {}), "GIT_TERMINAL_PROMPT": "0"},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "timed out"
    return p.returncode, out.decode(errors="replace").strip()


class Workspaces:
    def __init__(self, workdir, config, env=None, git=run_git, pr_state=None, clock=time.time):
        """`pr_state(repo, branch)` -> {"state": open|merged|closed, "head": sha} or None
        (no pull request): a coroutine."""
        self.root = os.path.join(workdir, "ws")
        os.makedirs(self.root, exist_ok=True)
        self.repos = list(config.get("repos") or [])
        self.max = int(config.get("max") or DEFAULT_MAX)
        self.min_free_gb = config.get("min_free_gb", DEFAULT_MIN_FREE_GB)
        self.env, self.git, self.pr_state, self.clock = env or {}, git, pr_state, clock
        self.held = {}                  # worktree path -> the conversation holding it
        self._lock = asyncio.Lock()
        self._meta_path = os.path.join(self.root, "worktrees.json")
        try:
            with open(self._meta_path) as f:
                self.meta = json.load(f)
        except (FileNotFoundError, ValueError):
            self.meta = {}              # path -> {repo, branch, used}

    # ── paths and state ──────────────────────────────────────────────────────────────

    def _repo(self, repo):
        match = next((r for r in self.repos if r.lower() == (repo or "").lower()), None)
        if match is None:
            raise WorkspaceError(f"{repo!r} isn't one of your workspace repositories: "
                                 + ", ".join(self.repos))
        return match

    def clone_path(self, repo):
        return os.path.join(self.root, repo.replace("/", "__") + ".git")

    def worktree_path(self, repo, branch):
        return os.path.join(self.root, repo.split("/")[1], branch.replace("/", "__"))

    def _save(self):
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-")
        with os.fdopen(fd, "w") as f:
            json.dump(self.meta, f, indent=1)
        os.replace(tmp, self._meta_path)

    def free_gb(self):
        return shutil.disk_usage(self.root).free / 2**30

    async def _g(self, args, cwd=None):
        code, out = await self.git(args, cwd=cwd, env=self.env)
        if code != 0:
            raise WorkspaceError(f"git {' '.join(args[:2])}: {out[-500:]}")
        return out

    # ── the clone ────────────────────────────────────────────────────────────────────

    async def sync(self, repo):
        """The repository's clone, made if need be and fetched. Returns its path."""
        repo = self._repo(repo)
        path = self.clone_path(repo)
        if not os.path.isdir(path):
            await self._g(["clone", "--bare", f"https://github.com/{repo}.git", path])
            await self._g(["config", "remote.origin.fetch",
                           "+refs/heads/*:refs/remotes/origin/*"], cwd=path)
        await self._g(["fetch", "--prune", "origin"], cwd=path)
        return path

    # ── worktrees ────────────────────────────────────────────────────────────────────

    async def pushed(self, path):
        """Is everything in this worktree on GitHub? (clean, every commit on a remote
        branch, or the head of its pull request)."""
        code, status = await self.git(["status", "--porcelain"], cwd=path, env=self.env)
        if code != 0 or status:
            return False
        code, extra = await self.git(["rev-list", "HEAD", "--not", "--remotes=origin"],
                                     cwd=path, env=self.env)
        if code == 0 and not extra:
            return True
        m = self.meta.get(path) or {}
        pr = await self.pr_state(m.get("repo"), m.get("branch")) if self.pr_state else None
        if pr and pr.get("head"):
            code, head = await self.git(["rev-parse", "HEAD"], cwd=path, env=self.env)
            if code == 0 and head == pr["head"]:
                return True             # merged by squash: its commits were the PR's
        return False

    async def _remove(self, path):
        m = self.meta.get(path) or {}
        clone = self.clone_path(m["repo"]) if m.get("repo") else None
        if clone and os.path.isdir(clone):
            await self.git(["worktree", "remove", "--force", path], cwd=clone, env=self.env)
            await self.git(["worktree", "prune"], cwd=clone, env=self.env)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        self.meta.pop(path, None)
        self._save()

    async def open(self, repo, branch, conv, member=None, resume=False):
        """A worktree on `branch` for conversation `conv` (made from GitHub's branch if it
        exists, else from main), held by it until its turn ends. A branch started by
        another conversation, or found on GitHub, only with `resume`. Returns (path,
        notes)."""
        repo = self._repo(repo)
        if not _branch_ok(branch) or branch in ("main", "master"):
            raise WorkspaceError("name a new or existing feature branch (letters, digits, "
                                 "'-', '_', '.', '/'); never main: read main on the clone")
        async with self._lock:
            path = self.worktree_path(repo, branch)
            holder = self.held.get(path)
            if holder is not None and holder != conv:
                raise WorkspaceError(f"{repo} {branch} is being used by another of your "
                                     "conversations right now: try again after its turn")
            notes = []
            clone = await self.sync(repo)
            known = self.meta.get(path) if os.path.isdir(path) else None
            if known and known.get("conv") not in (None, conv) and not resume:
                raise WorkspaceError(
                    f"{repo} {branch} belongs to another task (started in conversation "
                    f"{known.get('conv')}, for {known.get('member') or 'someone'}). For a "
                    "new task, choose a branch name of its own; to continue that work, "
                    "open it with resume.")
            if known is None or not os.path.isdir(path):
                if len(self.meta) >= self.max:
                    await self._make_room()
                code, _ = await self.git(["rev-parse", "--verify", f"origin/{branch}"],
                                         cwd=clone, env=self.env)
                if code == 0 and not resume:
                    raise WorkspaceError(
                        f"{branch} already exists on GitHub in {repo}: someone's work. For "
                        "a new task, choose a branch name of its own; to continue that "
                        "branch, open it with resume.")
                start = f"origin/{branch}" if code == 0 else "origin/main"
                os.makedirs(os.path.dirname(path), exist_ok=True)
                await self._g(["worktree", "add", "-B", branch, path, start], cwd=clone)
                if code == 0:
                    await self._g(["branch", "--set-upstream-to", f"origin/{branch}"],
                                  cwd=path)
                notes.append(f"made from {start}")
            owner = {"conv": conv, "member": member} if known is None else {
                "conv": known.get("conv"), "member": known.get("member")}
            self.meta[path] = {"repo": repo, "branch": branch, "used": self.clock(), **owner}
            self._save()
            self.held[path] = conv
            free = self.free_gb()
            if free < self.min_free_gb:
                notes.append(f"only {free:.1f} GB free on this machine: close worktrees you "
                             "don't need")
            return path, notes

    async def _make_room(self):
        for path in sorted(self.meta, key=lambda p: self.meta[p].get("used") or 0):
            if path in self.held:
                continue
            if await self.pushed(path):
                await self._remove(path)
                return
        raise WorkspaceError(
            f"you have {len(self.meta)} worktrees (the most: {self.max}) and none can be "
            "removed safely: each has work not on GitHub or is in use. Push or close one "
            "first (workspace list).")

    async def close(self, repo, branch, conv, discard=False):
        repo = self._repo(repo)
        path = self.worktree_path(repo, branch)
        async with self._lock:
            if path not in self.meta:
                raise WorkspaceError(f"no worktree for {repo} {branch}")
            if self.held.get(path) not in (None, conv):
                raise WorkspaceError("another of your conversations is using it right now")
            if not discard and not await self.pushed(path):
                raise WorkspaceError("it has changes not on GitHub: push them first, or "
                                     "close with discard (they're lost)")
            self.held.pop(path, None)
            await self._remove(path)
        return f"closed {repo} {branch}"

    async def release(self, conv):
        """A turn of `conv` ended: its worktrees are free again. Returns a note for its
        next turn when one of them has changes not on GitHub (or None)."""
        left = []
        for path in [p for p, c in self.held.items() if c == conv]:
            del self.held[path]
            if path in self.meta and os.path.isdir(path) and not await self.pushed(path):
                m = self.meta[path]
                left.append(f"{m['repo']} {m['branch']} ({path})")
        if not left:
            return None
        return ("[lab] Your last turn here left changes that aren't on GitHub in: "
                + "; ".join(left) + ". Commit and push them (a WIP commit on the branch is "
                "fine), or close the worktree with discard if they're not wanted.")

    async def listing(self):
        rows = []
        for path, m in sorted(self.meta.items(), key=lambda x: -(x[1].get("used") or 0)):
            ago = int((self.clock() - (m.get("used") or 0)) // 60)
            state = "pushed" if await self.pushed(path) else "NOT all on GitHub"
            busy = f", in use by {self.held[path]}" if path in self.held else ""
            who = f", for {m['member']}" if m.get("member") else ""
            rows.append(f"- {m['repo']} {m['branch']}: {path} (used {ago} min ago{who}, "
                        f"{state}{busy})")
        clones = [f"- {r}: {self.clone_path(r)}" for r in self.repos
                  if os.path.isdir(self.clone_path(r))]
        return ("Worktrees " + f"({len(self.meta)} of at most {self.max}):\n"
                + ("\n".join(rows) or "(none)") + "\nClones (for reading):\n"
                + ("\n".join(clones) or "(none yet: workspace read makes one)")
                + f"\nFree disk: {self.free_gb():.1f} GB")

    async def cleanup(self):
        """Remove worktrees whose pull request is merged or closed, or whose branch is gone
        from GitHub, once everything in them is on GitHub. Returns what it removed."""
        removed = []
        async with self._lock:
            for repo in {m.get("repo") for m in self.meta.values()}:
                if repo and os.path.isdir(self.clone_path(repo)):
                    await self.git(["fetch", "--prune", "origin"], cwd=self.clone_path(repo),
                                   env=self.env)
            for path, m in list(self.meta.items()):
                if path in self.held:
                    continue
                if not os.path.isdir(path):
                    self.meta.pop(path, None)
                    self._save()
                    continue
                pr = await self.pr_state(m["repo"], m["branch"]) if self.pr_state else None
                clone = self.clone_path(m["repo"])
                code, _ = await self.git(["rev-parse", "--verify", f"origin/{m['branch']}"],
                                         cwd=clone, env=self.env)
                done = (pr is not None and pr.get("state") in ("merged", "closed")) or (
                    code != 0 and pr is None and (self.clock() - (m.get("used") or 0)) > 3600)
                if done and await self.pushed(path):
                    await self._remove(path)
                    removed.append(f"{m['repo']} {m['branch']}")
        return removed


async def keep_clean(ws, stop, every_s=CLEANUP_EVERY_S):
    while not stop.is_set():
        try:
            gone = await ws.cleanup()
            if gone:
                log.info("workspaces removed: %s", ", ".join(gone))
        except Exception:
            log.exception("workspace cleanup failed")
        try:
            await asyncio.wait_for(stop.wait(), every_s)
        except asyncio.TimeoutError:
            pass


def gh_pr_state(env):
    """pr_state through the agent's `gh` (its identity's token)."""
    async def state(repo, branch):
        p = await asyncio.create_subprocess_exec(
            "gh", "pr", "list", "-R", repo, "--head", branch, "--state", "all", "--limit", "1",
            "--json", "state,headRefOid", env={**os.environ, **env},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await p.communicate()
        try:
            rows = json.loads(out or b"[]")
        except ValueError:
            return None
        if not rows:
            return None
        return {"state": rows[0]["state"].lower(), "head": rows[0].get("headRefOid")}
    return state
