"""The portal's key-value store: pages read it, members write it from the browser, every
change says who made it, a page can ask what changed since its version, and it's copied daily."""
import os
import threading

from starlette.testclient import TestClient

from agentic_lab.portal import app as A
from agentic_lab.portal import kv as K

from test_portal import ME, as_, portal_lab

NS = "/kv/branch-map:our-repo"
JSON = {"Content-Type": "application/json"}


class _NoContent:
    def pages(self):
        return []


def store(tmp_path):
    kv = K.KV(str(tmp_path / "kv.sqlite"))
    return kv, TestClient(A.app(_NoContent(), portal_lab(), kv=kv), client=ME)


def alice(**h):
    return {**as_("alice@example.org"), **JSON, **h}


def test_set_read_and_who_changed_it(tmp_path):
    _, c = store(tmp_path)
    r = c.put(f"{NS}/branches/main", json={"sha": "abc", "n": 1}, headers=alice())
    assert r.status_code == 200 and r.json() == {"version": 1}
    assert c.put(f"{NS}/other", json=[1, 2], headers=as_("bob@example.org")).json() == {
        "version": 2}
    got = c.get(NS, params={"prefix": "branches/"}).json()      # reads need no login
    assert got["version"] == 2
    [item] = got["items"]
    assert item["key"] == "branches/main" and item["value"] == {"sha": "abc", "n": 1}
    assert item["by"] == "alice" and item["version"] == 1 and item["at"]
    assert len(c.get(NS).json()["items"]) == 2
    assert c.get("/kv/empty").json() == {"version": 0, "items": []}


def test_since_tells_what_changed_and_what_was_deleted(tmp_path):
    _, c = store(tmp_path)
    for k in ("a", "b", "c"):
        c.put(f"{NS}/{k}", json=k, headers=alice())
    assert c.delete(f"{NS}/b", headers=alice()).json() == {"version": 4}
    c.put(f"{NS}/c", json="c2", headers=alice())
    got = c.get(NS, params={"since": 3}).json()
    assert got["version"] == 5
    assert [(i["key"], i.get("deleted"), i.get("value")) for i in got["items"]] == [
        ("b", True, None), ("c", None, "c2")]
    assert c.get(NS, params={"since": 5}).json()["items"] == []     # nothing new: empty
    assert [i["key"] for i in c.get(NS).json()["items"]] == ["a", "c"]


def test_a_batch_is_applied_together_or_not_at_all(tmp_path):
    _, c = store(tmp_path)
    c.put(f"{NS}/old", json=1, headers=alice())
    r = c.post(NS, json={"set": {"x": 1, "y": {"z": True}}, "delete": ["old"]}, headers=alice())
    assert r.json() == {"version": 2}
    items = c.get(NS).json()["items"]
    assert {i["key"]: i["value"] for i in items} == {"x": 1, "y": {"z": True}}
    assert {i["version"] for i in items} == {2}
    big = "x" * (K.MAX_VALUE + 1)
    r = c.post(NS, json={"set": {"ok": 1, "too-big": big}}, headers=alice())
    assert r.status_code == 413
    assert c.get(NS).json()["version"] == 2 and "ok" not in [i["key"] for i in c.get(NS).json()[
        "items"]]


def test_delete_a_prefix(tmp_path):
    _, c = store(tmp_path)
    c.post(NS, json={"set": {"run/1": 1, "run/2": 2, "runner": 3, "keep": 4}}, headers=alice())
    assert c.delete(NS, params={"prefix": "run/"}, headers=alice()).json() == {"version": 2}
    assert [i["key"] for i in c.get(NS).json()["items"]] == ["keep", "runner"]
    # % and _ in a prefix are plain characters, not patterns
    c.post(NS, json={"set": {"a_b": 1, "axb": 2}}, headers=alice())
    assert [i["key"] for i in c.get(NS, params={"prefix": "a_"}).json()["items"]] == ["a_b"]


def test_if_match_writes_only_over_the_version_it_saw(tmp_path):
    _, c = store(tmp_path)
    assert c.put(f"{NS}/k", json=1, headers=alice(**{"If-Match": "0"})).status_code == 200
    assert c.put(f"{NS}/k", json=2, headers=alice(**{"If-Match": "0"})).status_code == 412
    assert c.put(f"{NS}/k", json=2, headers=alice(**{"If-Match": "1"})).json() == {"version": 2}
    assert c.get(NS).json()["items"][0]["value"] == 2


def test_only_members_write_and_only_from_the_portals_pages(tmp_path):
    _, c = store(tmp_path)
    assert c.put(f"{NS}/k", json=1, headers=JSON).status_code == 403          # no login
    assert c.put(f"{NS}/k", json=1,
                 headers={**as_("stranger@example.org"), **JSON}).status_code == 403
    far = TestClient(c.app, client=("100.64.0.9", 1))       # not through tailscale serve
    assert far.put(f"{NS}/k", json=1, headers=alice()).status_code == 403
    # another site's page in a member's browser: no
    evil = alice(Origin="https://evil.example")
    assert c.put(f"{NS}/k", json=1, headers=evil).status_code == 403
    assert c.post(NS, content=b'{"set":{"k":1}}',
                  headers={**as_("alice@example.org"),
                           "Content-Type": "text/plain"}).status_code == 415
    ok = alice(Origin="http://testserver")
    assert c.put(f"{NS}/k", json=1, headers=ok).status_code == 200
    assert c.get(NS).json()["version"] == 1


def test_bad_requests(tmp_path):
    _, c = store(tmp_path)
    assert c.get("/kv/has space").status_code == 400
    assert c.put(f"{NS}/" + "k" * 256, json=1, headers=alice()).status_code == 400
    assert c.put(f"{NS}/k", content=b"{not json", headers=alice()).status_code == 400
    assert c.post(NS, json={"set": [1]}, headers=alice()).status_code == 400
    assert c.delete(NS, headers=alice()).status_code == 405      # a whole namespace: prefix=
    assert c.get(f"{NS}/k").status_code == 405
    nokv = TestClient(A.app(_NoContent(), portal_lab()), client=ME)
    assert nokv.get(NS).status_code == 503


def test_a_namespace_holds_at_most_max_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(K, "MAX_KEYS", 3)
    kv, _ = store(tmp_path)
    kv.write("n", "alice", sets={"a": 1, "b": 2, "c": 3})
    try:
        kv.write("n", "alice", sets={"d": 4})
        raise AssertionError("expected a refusal")
    except K.KVError as e:
        assert e.status == 413
    kv.write("n", "alice", sets={"d": 4}, deletes=["a"])        # replacing one is fine
    assert kv.version("n") == 2


def test_survives_a_restart_and_is_copied_daily(tmp_path):
    kv = K.KV(str(tmp_path / "kv.sqlite"))
    kv.write("n", "alice", sets={"k": {"v": 1}})
    again = K.KV(str(tmp_path / "kv.sqlite"))
    assert again.read("n")["items"][0]["value"] == {"v": 1}
    folder = tmp_path / "kv-backups"
    folder.mkdir()
    for d in ("2026-01-01", "2026-01-02", "2026-01-03"):
        (folder / f"kv-{d}.sqlite").write_text("old")
    stop = threading.Event()
    stop.set()                                  # one copy, then return
    K.snapshot_loop(kv, str(folder), stop, keep=2)
    files = sorted(os.listdir(folder))
    assert len(files) == 2 and files[0] == "kv-2026-01-03.sqlite"
    copy = K.KV(str(folder / files[1]))
    assert copy.read("n")["items"][0]["value"] == {"v": 1}


def test_whoami_and_an_empty_batch_changes_nothing(tmp_path):
    _, c = store(tmp_path)
    me = c.get("/whoami", headers=as_("alice@example.org")).json()
    assert me["member"] == "alice" and me["can_write"] is True and me["name"]
    assert c.get("/whoami").json() == {"member": None, "name": None, "admin": False,
                                       "can_write": False}
    c.put(f"{NS}/k", json=1, headers=alice())
    assert c.post(NS, json={}, headers=alice()).json() == {"version": 1}
    assert c.post(NS, json={"set": {}, "delete": []}, headers=alice()).json() == {"version": 1}
    assert c.get(NS).json()["version"] == 1
