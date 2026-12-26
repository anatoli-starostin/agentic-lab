"""The secretary's Slack Home tab shows the disks: how full each machine is, how much of it
is the viewer's, and their total."""
import datetime as dt

from agentic_lab.secretary import disks as DK
from agentic_lab.secretary import home

from test_disks import GB, LAB, NOW, scan, state


def test_the_home_tab_shows_disks_and_the_viewers_share():
    rows = DK.table(LAB, state(vm1=scan(85 * GB, {"lab-vm1-alice": 60 * GB,
                                                  "lab-vm1-bob": 5 * GB}),
                               vm2=scan(30 * GB, {"lab-mgr-keep": 10 * GB})))
    st = {"lab": "t", "at": NOW.isoformat(), "agents": {}, "accounts": {}, "approvals": {},
          "disks": rows, "disk_alert_pct": 80, "disk_members": DK.members(LAB, rows)}
    blocks = home.view(st, "alice", "http://x")["blocks"]
    [text] = [b["text"]["text"] for b in blocks if b.get("text", {}).get("text", "")
              .startswith("*Disks*")]
    assert "⚠ vm1  ·  *85%* full" in text and "*yours 60 GB*" in text
    assert "vm2  ·  *30%* full" in text and "⚠ vm2" not in text
    assert "Alice 60 GB" in text and "Your files: *60 GB* in all." in text
    bob = [b["text"]["text"] for b in home.view(st, "bob", "http://x")["blocks"]
           if b.get("text", {}).get("text", "").startswith("*Disks*")][0]
    assert "*yours 5 GB*" in bob and "Your files: *5 GB*" in bob
    none = home.view({**st, "disks": []}, "alice", "http://x")["blocks"]
    assert not any(b.get("text", {}).get("text", "").startswith("*Disks*") for b in none)
