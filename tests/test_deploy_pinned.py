"""A deploy is checked and planned by the pinned framework, not the one installed where it
runs: a lab.yaml that uses what the new framework adds (e.g. `portal:`) was refused by the
old one's `lab check`, and would have been planned without it. When the running code isn't
the source checkout's, deploy() runs in a child process on that code; the parent keeps the
deploy lock."""
import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import yaml

from agentic_lab import cli

HERE = os.path.dirname(os.path.abspath(cli.__file__))         # .../src/agentic_lab
REPO = os.path.dirname(os.path.dirname(HERE))


def other_checkout(tmp_path):
    """A second checkout of the framework (a copy of this one's src)."""
    co = tmp_path / "framework"
    shutil.copytree(os.path.join(REPO, "src"), co / "src",
                    ignore=shutil.ignore_patterns("__pycache__"))
    return str(co)


def test_when_to_hand_over(tmp_path, monkeypatch):
    monkeypatch.delenv(cli.PINNED_ENV, raising=False)
    assert cli.needs_pinned_code(REPO) is False                # running it already
    assert cli.needs_pinned_code(other_checkout(tmp_path)) is True
    assert cli.needs_pinned_code(str(tmp_path / "nothing")) is False   # not a checkout
    assert cli.needs_pinned_code(None) is False
    monkeypatch.setenv(cli.PINNED_ENV, "1")                    # the child: never again
    assert cli.needs_pinned_code(other_checkout(tmp_path / "b")) is False


def test_deploy_hands_over_with_everything_and_holds_the_lock(tmp_path, monkeypatch):
    monkeypatch.delenv(cli.PINNED_ENV, raising=False)
    source = other_checkout(tmp_path)
    calls, held = [], {"lock": False, "during": None}

    def fake_lock():
        held["lock"] = True
        return os.open(os.devnull, os.O_RDONLY)

    def run(cmd, input=None, text=None, env=None):
        calls.append((cmd, json.loads(input), env))
        held["during"] = held["lock"]
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(cli, "deploy_lock", fake_lock)
    monkeypatch.setattr(subprocess, "run", run)
    rc = cli.deploy("/etc/lab.yaml", {"config_commit": "abc"}, source, "ds-admin",
                    hosts=["h1"], allow_missing=True, self_admin={"lab_rel": "lab/lab.yaml"},
                    behind=("/cfg/lab.yaml", "abc"))
    assert rc == 0 and held["during"] is True            # the parent held it meanwhile
    cmd, args, env = calls[0]
    assert cmd[1:] == ["-m", "agentic_lab.cli", "_deploy-pinned"]
    assert env["PYTHONPATH"] == os.path.join(os.path.realpath(source), "src")
    assert env[cli.PINNED_ENV] == "1"
    assert args == {"lab_path": "/etc/lab.yaml", "info": {"config_commit": "abc"},
                    "admin": "ds-admin", "hosts": ["h1"], "allow_missing": True,
                    "self_admin": {"lab_rel": "lab/lab.yaml"},
                    "behind": ["/cfg/lab.yaml", "abc"], "locked": True, "source": source}


def test_the_child_really_runs_on_the_other_checkout(tmp_path, monkeypatch):
    """A real child process: the other checkout's code runs (a marker proves it) and its
    lab check refuses a bad lab.yaml, with a non-zero exit."""
    monkeypatch.delenv(cli.PINNED_ENV, raising=False)
    source = other_checkout(tmp_path)
    marker = tmp_path / "ran-here"
    cli_copy = os.path.join(source, "src", "agentic_lab", "cli.py")
    with open(cli_copy) as f:
        code = f.read()
    code = code.replace("def cmd_deploy_pinned(args):\n",
                        "def cmd_deploy_pinned(args):\n"
                        f"    open({str(marker)!r}, 'w').write(__file__)\n", 1)
    with open(cli_copy, "w") as f:
        f.write(code)
    bad = tmp_path / "lab.yaml"
    bad.write_text(yaml.safe_dump({"lab": "x", "humans": {}, "agents": {}, "hosts": {},
                                   "unknown_key": 1}))
    out = subprocess.run([sys.executable, "-c",
                          "import sys; from agentic_lab import cli; "
                          f"sys.exit(cli.deploy_pinned({source!r}, "
                          f"{{'lab_path': {str(bad)!r}, 'info': {{}}, 'admin': 'root', "
                          "'locked': True}))"],
                         capture_output=True, text=True, cwd=str(tmp_path),
                         env={k: v for k, v in os.environ.items() if k != cli.PINNED_ENV})
    assert out.returncode == 1, out.stderr[-500:]
    assert marker.read_text().startswith(os.path.join(os.path.realpath(source), "src"))
    assert "doesn't pass lab check" in out.stdout and "unknown_key" in out.stdout
