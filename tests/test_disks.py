"""Disks: each machine measures its disk and home folders (disk.py); the secretary shows how
full each one is and whose files fill it, and announces the full ones (secretary/disks.py)."""
import datetime as dt
import json
import os

from agentic_lab import disk as D
from agentic_lab.registry.lab import Lab, check
from agentic_lab.secretary import disks as DK
from agentic_lab.secretary import web

NOW = dt.datetime(2026, 12, 27, 12, 0, tzinfo=dt.timezone.utc)
GB = 10**9
LAB = Lab("lab.yaml", {
    "lab": "t",
    "humans": {"alice": {"name": "Alice"}, "bob": {"name": "Bob"}, "keep": {"name": "Keep"}},
    "agents": {"vm1-alice": {"role": "worker", "human": "alice", "host": "vm1"},
               "vm1-bob": {"role": "worker", "human": "bob", "host": "vm1"},
               "mgr-keep": {"role": "manager", "human": "keep", "host": "vm2"}},
    "hosts": {"vm1": {}, "vm2": {}}})


def scan(used, homes, at=NOW, total=100 * GB):
    return {"at": at.isoformat(), "total": total, "used": used, "free": total - used,
            "homes": homes}


def state(**disks):
    return {"agents": {
        "vm1-alice": {"host": "vm1", "disk": disks.get("vm1")},
        "vm1-bob": {"host": "vm1", "disk": disks.get("vm1_old")},     # an older reading
        "mgr-keep": {"host": "vm2", "disk": disks.get("vm2")}}}


def test_scan_measures_the_disk_and_each_home(tmp_path):
    for u, n in (("alice", 3000), ("bob", 10)):
        (tmp_path / u).mkdir()
        (tmp_path / u / "f").write_bytes(b"x" * n)
    os.symlink(tmp_path / "alice", tmp_path / "link")       # a link isn't a home
    got = D.scan(str(tmp_path), now=NOW)
    assert got["at"] == NOW.isoformat() and got["total"] > got["used"] > 0
    # both folders belong to the test's own user here: one owner, their sizes added
    [(who, n)] = got["homes"].items()
    assert who == os.environ.get("USER", who) and n >= 3010
    D.write(got, str(tmp_path / "out" / "disk.json"))
    assert oct(os.stat(tmp_path / "out" / "disk.json").st_mode)[-3:] == "644"
    assert D.read(str(tmp_path / "out" / "disk.json")) == json.loads(json.dumps(got))
    assert D.read(str(tmp_path / "missing.json")) is None


def test_a_folder_du_couldnt_measure_is_unknown(tmp_path):
    (tmp_path / "x").mkdir()
    got = D.scan(str(tmp_path), du=lambda p: None)
    assert list(got["homes"].values()) == [None]


def test_whose_files_fill_each_machine():
    rows = DK.table(LAB, state(
        vm1=scan(90 * GB, {"lab-vm1-alice": 50 * GB, "lab-vm1-bob": 20 * GB, "alice": GB,
                           "ds-admin": GB, "lab-broker": 2 * GB, "nobody": None}),
        vm1_old=scan(10 * GB, {}, at=NOW - dt.timedelta(hours=2)),
        vm2=scan(40 * GB, {"lab-mgr-keep": 30 * GB})))
    assert [r["host"] for r in rows] == ["vm1", "vm2"]              # fullest first
    vm1 = rows[0]
    assert vm1["pct"] == 90.0 and vm1["unmeasured"] == ["nobody"]
    assert [(x["who"], x["bytes"] // GB) for x in vm1["by"]] == [
        ("alice", 51), ("bob", 20), ("system", 18), ("admin", 1)]
    ms = DK.members(LAB, rows)
    assert list(ms) == ["alice", "keep", "bob"]
    assert ms["alice"] == {"name": "Alice", "bytes": 51 * GB, "hosts": {"vm1": 51 * GB}}
    assert DK.table(LAB, {"agents": {"x": {"host": "vm1"}}}) == []     # nothing reported


def test_full_machines_are_announced_with_the_split(tmp_path):
    al = DK.Alerts(str(tmp_path / "a.json"))

    def rows(pct, at=NOW):
        return DK.table(LAB, state(vm1=scan(pct * GB, {"lab-vm1-alice": (pct - 10) * GB},
                                            at=at)))
    assert al.check(rows(79), 80, NOW) == []
    [msg] = al.check(rows(82), 80, NOW)
    assert "*vm1* disk is 82% full" in msg and "Alice 72 GB" in msg
    assert "system and lab services 10 GB" in msg
    assert al.check(rows(84), 80, NOW) == []                         # not again for +2
    assert len(al.check(rows(87), 80, NOW)) == 1                     # +5: again
    later = NOW + dt.timedelta(hours=25)
    assert len(al.check(rows(87, at=later), 80, later)) == 1         # a day later: again
    assert DK.Alerts(str(tmp_path / "a.json")).noted["vm1"]["pct"] == 87     # kept
    assert al.check(rows(77, at=later), 80, later) == []             # not yet back under 75
    [back] = al.check(rows(70, at=later), 80, later)
    assert "back to 70%" in back and "vm1" not in al.noted
    stale = NOW + dt.timedelta(hours=3)
    assert al.check(rows(95), 80, stale) == []                       # an old scan: not said


def test_the_dashboard_shows_disks_and_members():
    rows = DK.table(LAB, state(vm1=scan(85 * GB, {"lab-vm1-alice": 60 * GB,
                                                  "<b>x": None})))
    page = web.render({"lab": "t", "at": NOW.isoformat(), "agents": {}, "accounts": {},
                       "approvals": {"pending": [], "grants": {}}, "disks": rows,
                       "disk_alert_pct": 80, "disk_members": DK.members(LAB, rows)})
    assert "<h2>Disks" in page and "85%" in page and "Alice 60 GB" in page
    assert "Disk use by member" in page and "vm1 60 GB" in page
    assert "<b>x" not in page and "&lt;b&gt;x" in page
    assert "Disks" not in web.render({"lab": "t", "at": NOW.isoformat(), "agents": {},
                                      "accounts": {}, "approvals": {"pending": [],
                                                                     "grants": {}}})


def test_the_threshold_is_a_percentage():
    assert DK.threshold(LAB) == 80
    bad = Lab("lab.yaml", {**LAB.data, "disk_alert_pct": 150})
    assert any(i.where == "disk_alert_pct" for i in check(bad))
    assert DK.threshold(Lab("lab.yaml", {**LAB.data, "disk_alert_pct": 90})) == 90
