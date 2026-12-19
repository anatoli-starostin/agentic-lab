"""A manager's git workspaces stay bounded (manager/workspace.py): one clone per repository,
a worktree per branch held by one conversation at a time, removed by code once its pull
request is done (never with work that isn't on GitHub), a cap, and a note for a turn that
leaves unpushed changes."""
import asyncio
import os
import subprocess

import pytest

from agentic_lab import registry
from agentic_lab.manager import workspace as WS

from test_manager import EXAMPLE


def sh(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def github(tmp_path):
    """A local stand-in for github.com/acme/notes, and git told to use it."""
    remotes = tmp_path / "remotes"
    seed = tmp_path / "seed"
    sh("init", "-q", "-b", "main", str(seed))
    (seed / "README.md").write_text("notes\n")
    sh("-c", "user.name=t", "-c", "user.email=t@x", "add", ".", cwd=seed)
    sh("-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "first", cwd=seed)
    os.makedirs(remotes / "acme")
    sh("clone", "-q", "--bare", str(seed), str(remotes / "acme" / "notes.git"))
    env = {"GIT_CONFIG_COUNT": "3",
           "GIT_CONFIG_KEY_0": f"url.{remotes.as_uri()}/.insteadOf",
           "GIT_CONFIG_VALUE_0": "https://github.com/",
           "GIT_CONFIG_KEY_1": "user.name", "GIT_CONFIG_VALUE_1": "keeper",
           "GIT_CONFIG_KEY_2": "user.email", "GIT_CONFIG_VALUE_2": "k@x"}
    return env


def make(tmp_path, env, prs=None, **cfg):
    async def pr_state(repo, branch):
        return (prs or {}).get(branch)
    return WS.Workspaces(str(tmp_path / "work"), {"repos": ["acme/notes"], "min_free_gb": 0,
                                                  **cfg}, env=env,
                         pr_state=pr_state)


def commit(path, name, push=True):
    with open(os.path.join(path, name), "w") as f:
        f.write(name)
    sh("add", ".", cwd=path)
    sh("-c", "user.name=k", "-c", "user.email=k@x", "commit", "-qm", name, cwd=path)
    if push:
        env = {**os.environ}
        subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=path, check=True,
                       capture_output=True, env=env)


def test_read_open_hold_release_close(tmp_path, github, monkeypatch):
    for k, v in github.items():
        monkeypatch.setenv(k, v)
    ws = make(tmp_path, github)

    async def go():
        clone = await ws.sync("acme/notes")
        assert sh("show", "origin/main:README.md", cwd=clone) == "notes"
        with pytest.raises(WS.WorkspaceError, match="isn't one of your"):
            await ws.sync("acme/other")
        path, notes = await ws.open("acme/notes", "order/readme", "C1/1.0")
        assert notes == ["made from origin/main"] and os.path.isfile(f"{path}/README.md")
        with pytest.raises(WS.WorkspaceError, match="another of your conversations"):
            await ws.open("acme/notes", "order/readme", "C2")
        with pytest.raises(WS.WorkspaceError, match="never main"):
            await ws.open("acme/notes", "main", "C1/1.0")
        commit(path, "a.md", push=False)            # left unpushed: a note for next turn
        note = await ws.release("C1/1.0")
        assert "aren't on GitHub" in note and "order/readme" in note
        with pytest.raises(WS.WorkspaceError, match="push them first"):
            await ws.close("acme/notes", "order/readme", "C2")
        with pytest.raises(WS.WorkspaceError, match="belongs to another task"):
            await ws.open("acme/notes", "order/readme", "C2")   # free, but C1's task
        again, notes = await ws.open("acme/notes", "order/readme", "C2", resume=True)
        assert again == path and notes == []
        commit(path, "b.md")                        # pushed
        assert await ws.release("C2") is None
        assert "pushed" in await ws.listing()
        assert await ws.close("acme/notes", "order/readme", "C2") == "closed acme/notes order/readme"
        assert not os.path.exists(path) and ws.meta == {}
        # a branch already on GitHub: someone's work, only with resume, from there
        with pytest.raises(WS.WorkspaceError, match="already exists on GitHub"):
            await ws.open("acme/notes", "order/readme", "C3")
        path, notes = await ws.open("acme/notes", "order/readme", "C3", resume=True)
        assert notes == ["made from origin/order/readme"]
        assert os.path.isfile(f"{path}/b.md")
    asyncio.run(go())


def test_bounded_the_oldest_pushed_one_goes_never_unpushed_work(tmp_path, github, monkeypatch):
    for k, v in github.items():
        monkeypatch.setenv(k, v)
    clock = [1000.0]
    ws = make(tmp_path, github, max=2)
    ws.clock = lambda: clock[0]

    async def go():
        p1, _ = await ws.open("acme/notes", "one", "C1")
        commit(p1, "1.md")
        await ws.release("C1")
        clock[0] += 60
        p2, _ = await ws.open("acme/notes", "two", "C1")
        commit(p2, "2.md", push=False)
        await ws.release("C1")
        clock[0] += 60
        p3, _ = await ws.open("acme/notes", "three", "C1")     # 'one' (pushed) makes room
        assert not os.path.exists(p1) and os.path.exists(p2)
        await ws.release("C1")
        commit(p3, "3.md", push=False)
        with pytest.raises(WS.WorkspaceError, match="none can be removed safely"):
            await ws.open("acme/notes", "four", "C1")
        assert os.path.exists(p2) and os.path.exists(p3)
    asyncio.run(go())


def test_cleanup_removes_a_done_pull_requests_worktree_once_pushed(tmp_path, github,
                                                                    monkeypatch):
    for k, v in github.items():
        monkeypatch.setenv(k, v)
    prs = {}
    ws = make(tmp_path, github, prs=prs)

    async def go():
        p, _ = await ws.open("acme/notes", "fix", "C1")
        commit(p, "f.md")
        q, _ = await ws.open("acme/notes", "wip", "C1")
        commit(q, "w.md", push=False)
        assert await ws.cleanup() == []            # held by a turn: left alone
        await ws.release("C1")
        assert await ws.cleanup() == []            # no pull request yet
        prs["fix"] = {"state": "merged", "head": sh("rev-parse", "HEAD", cwd=p)}
        prs["wip"] = {"state": "closed", "head": "0" * 40}
        assert await ws.cleanup() == ["acme/notes fix"]
        assert not os.path.exists(p) and os.path.exists(q)   # unpushed work stays
    asyncio.run(go())


def test_lab_yaml():
    lab = registry.load(EXAMPLE)
    mgr = next(a for a, v in lab.agents.items() if v.get("role") == "manager")
    lab.data["agents"][mgr]["workspaces"] = {"repos": ["acme/notes"], "max": 8}
    assert not [i for i in registry.check(lab) if i.level == "error"]
    lab.data["agents"][mgr]["workspaces"] = {"repos": ["notes"], "max": 0, "x": 1}
    errs = " ".join(str(i) for i in registry.check(lab) if i.level == "error")
    assert "owner/repo" in errs and "workspaces.max" in errs and "unknown key 'x'" in errs
    w = next(a for a, v in lab.agents.items() if v.get("role") == "worker")
    lab = registry.load(EXAMPLE)
    lab.data["agents"][w]["workspaces"] = {"repos": ["acme/notes"]}
    assert any("managers only" in str(i) for i in registry.check(lab))


def test_the_turns_end_frees_them_and_notes_unpushed_work(tmp_path):
    from types import SimpleNamespace
    from agentic_lab.manager.service import Manager
    from agentic_lab.manager.state import ManagerState
    m = Manager.__new__(Manager)
    m.state = ManagerState(str(tmp_path))
    conv = m.state.conversation("C1", "1.0")
    released = []

    async def release(key):
        released.append(key)
        return "[lab] Your last turn here left changes that aren't on GitHub in: x"
    m.workspaces = SimpleNamespace(release=release)
    asyncio.run(m._release_workspaces(conv))
    assert released == ["C1/1.0"] and "aren't on GitHub" in conv.lab_notes[0]
    m.workspaces = None
    asyncio.run(m._release_workspaces(conv))            # none configured: nothing
    assert len(conv.lab_notes) == 1


def test_a_low_disk_is_said(tmp_path, github, monkeypatch):
    for k, v in github.items():
        monkeypatch.setenv(k, v)
    ws = make(tmp_path, github, min_free_gb=10**6)
    _, notes = asyncio.run(ws.open("acme/notes", "x", "C1"))
    assert any("GB free on this machine" in n for n in notes)


def test_two_tasks_two_branches_side_by_side(tmp_path, github, monkeypatch):
    for k, v in github.items():
        monkeypatch.setenv(k, v)
    ws = make(tmp_path, github)

    async def go():
        a, _ = await ws.open("acme/notes", "eugene-readme", "C-E", member="eugene")
        b, _ = await ws.open("acme/notes", "forrest-configs", "C-F", member="forrest")
        assert a != b
        commit(a, "e.md", push=False)
        assert not os.path.exists(os.path.join(b, "e.md"))     # their own files
        commit(b, "f.md")
        listing = await ws.listing()
        assert "for eugene" in listing and "for forrest" in listing
        again, _ = await ws.open("acme/notes", "eugene-readme", "C-E")   # its own: no resume
        assert again == a
    asyncio.run(go())
