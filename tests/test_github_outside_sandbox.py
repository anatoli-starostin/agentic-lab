"""An approved command outside the sandbox runs without the agent's GitHub credentials (the
lab covers its identity folders: policy/confine.py). Agents are told so, so they never take
"could not read Username" outside the sandbox for an expired token; and the human approving
such a git command is told it will fail, and what works instead."""
from agentic_lab.broker import core as C
from agentic_lab.policy.confine import confined


def test_the_identity_folders_are_covered_outside_the_sandbox(tmp_path):
    for name in ("deepstar-bot", "other-bot"):
        (tmp_path / ".local/share/agentic-lab/github" / name).mkdir(parents=True)
    cmd = confined("git push", home=str(tmp_path))
    for name in ("deepstar-bot", "other-bot"):
        assert f"--tmpfs {tmp_path}/.local/share/agentic-lab/github/{name}" in cmd


def test_agents_are_told():
    from agentic_lab.manager.brain import system_prompt
    from agentic_lab.worker.runner import _system_prompt
    from agentic_lab.worker import tasks as T
    import tempfile
    t = T.TaskStore(tempfile.mkdtemp()).submit("x", "alice", "mgr-alice")
    for p in (_system_prompt("w", t, 50), system_prompt("Flash", "lab")):
        assert "never retry a GitHub command" in p and "could not read Username" in p
    assert "e.g. to GitHub" not in system_prompt("Flash", "lab")    # it misled managers


def test_the_human_is_told_a_git_command_outside_wont_reach_github():
    out = {"dangerouslyDisableSandbox": True}
    for cmd in ("git push origin main", "cd repo && git pull --rebase",
                "export PATH=x; gh pr create -t t", "timeout 60 git fetch"):
        assert "no GitHub credentials" in C.summary("Bash", {**out, "command": cmd})["note"]
    for cmd in ("pip install digit", "ls ~/github-notes", "echo legit"):
        assert "note" not in C.summary("Bash", {**out, "command": cmd})
    assert "note" not in C.summary("Bash", {"command": "git push"})     # inside: it works


def test_the_note_is_in_the_message(tmp_path):
    from agentic_lab.broker.slack import request_blocks
    b = C.Broker(tmp_path, {"alice": {"slack_user": "U", "timeout_s": 60}})
    r = b.submit("worker-a", "alice", "Bash",
                 {"command": "git push", "dangerouslyDisableSandbox": True}, task_id="t-1")
    assert "Note: Outside the sandbox this command gets no GitHub credentials" in \
        str(request_blocks(b.get(r.id)))
