"""How full each machine's disk is, and whose files fill it.

`lab disk-scan` runs as root every 15 minutes (lab-disk.timer, on every lab host): the size
of the disk that holds /home, and how much each home folder takes (`du`, at the lowest CPU
and I/O priority). It writes the result where the lab's services can read it (home folders
are private): /var/lib/agentic-lab/disk.json. Workers and managers report it with their
status; the secretary turns it into the dashboard's per-member view and the alerts
(secretary/disks.py).
"""
import datetime as dt
import json
import os
import pwd
import shutil
import subprocess
import tempfile

DISK_FILE = "/var/lib/agentic-lab/disk.json"
HOMES = "/home"
DU_TIMEOUT_S = 600              # per home folder: a huge tree is reported as unknown, not waited on


def _owner(path, name):
    try:
        return pwd.getpwuid(os.stat(path).st_uid).pw_name
    except (KeyError, OSError):
        return name


def du_bytes(path, timeout=DU_TIMEOUT_S):
    """Bytes `path` takes on its own disk (`du -sx`), or None if it couldn't be measured."""
    cmd = ["du", "-sx", "-B1", "--", path]
    if shutil.which("ionice"):
        cmd = ["ionice", "-c3"] + cmd
    if shutil.which("nice"):
        cmd = ["nice", "-n", "19"] + cmd
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        # du exits 1 when some files vanished or were unreadable meanwhile: the total stands
        first = (r.stdout.split() or [""])[0]
        return int(first) if first.isdigit() else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def scan(homes=HOMES, du=du_bytes, now=None):
    """{at, total, used, free, homes: {user: bytes or None}} for the disk that holds `homes`."""
    u = shutil.disk_usage(homes)
    out = {}
    for name in sorted(os.listdir(homes)):
        p = os.path.join(homes, name)
        if os.path.islink(p) or not os.path.isdir(p):
            continue
        who, n = _owner(p, name), du(p)
        # two folders of one owner add up; one that couldn't be measured stays unknown
        out[who] = n if out.get(who) is None else out[who] + (n or 0)
    at = (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")
    return {"at": at, "total": u.total, "used": u.used, "free": u.free, "homes": out}


def write(data, path=DISK_FILE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".disk.")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read(path=DISK_FILE):
    """The latest scan on this machine, or None."""
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) and d.get("total") else None
    except (OSError, ValueError):
        return None
