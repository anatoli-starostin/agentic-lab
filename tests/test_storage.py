"""The lab's bucket against its quota (secretary/storage.py): measured by listing the bucket
(agentic_lab/s3.py), kept across restarts, and shown at the top of both dashboards."""
import datetime as dt
import json
import urllib.parse

from agentic_lab import s3
from agentic_lab.registry.lab import Lab, check
from agentic_lab.secretary import home, web
from agentic_lab.secretary import storage as SG

NOW = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)
CFG = {"url": "https://storage.example", "bucket": "b", "region": "r", "quota_tib": 16,
       "key": "portal-data"}
LAB = Lab("lab.yaml", {"lab": "t", "humans": {"alice": {"name": "Alice"}, "bob": {}},
                       "agents": {}, "hosts": {}, "storage": CFG})
KEY = json.dumps({"access_key_id": "AK", "secret_access_key": "SK"})
TB = 10**12


def listing(objs, token=None):
    rows = "".join(f"<Contents><Key>{k}</Key><Size>{n}</Size></Contents>" for k, n in objs)
    more = (f"<IsTruncated>true</IsTruncated><NextContinuationToken>{token}"
            "</NextContinuationToken>" if token else "<IsTruncated>false</IsTruncated>")
    return (f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{rows}{more}'
            "</ListBucketResult>").encode()


def test_the_whole_bucket_is_added_up_page_by_page():
    pages = {None: listing([("alice/a", 3 * TB), ("bob/x/y", TB)], token="p2"),
             "p2": listing([("alice/b", 2 * TB), ("README", 5), ("carol/z", 7)])}
    asked = []

    def get(url, headers):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        asked.append(q)
        assert url.startswith("https://storage.example/b/?")
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/")
        return pages[q.get("continuation-token")]
    got = SG.measure(CFG, KEY, now=NOW, get=get)
    assert got == {"at": NOW.isoformat(), "bytes": 6 * TB + 12, "objects": 5,
                   "by": {"alice": 5 * TB, "bob": TB, "": 5, "carol": 7}}
    assert [q.get("continuation-token") for q in asked] == [None, "p2"]
    assert all(q["list-type"] == "2" for q in asked)


def test_a_missing_key_is_said_not_guessed():
    for bad in (None, "", "not json", json.dumps({"access_key_id": "AK"})):
        try:
            SG.measure(CFG, bad, get=lambda u, h: b"")
            raise AssertionError("measured without a key")
        except ValueError as e:
            assert "service:portal-data" in str(e)


def test_the_reading_is_kept_and_measured_again_hourly(tmp_path):
    r = SG.Reading(str(tmp_path / "s.json"))
    assert r.data is None and r.due(NOW)
    r.save({"at": NOW.isoformat(), "bytes": TB, "objects": 1, "by": {"alice": TB}})
    again = SG.Reading(str(tmp_path / "s.json"))
    assert again.data["bytes"] == TB
    assert not again.due(NOW + dt.timedelta(minutes=59))
    assert again.due(NOW + dt.timedelta(minutes=60))


def test_the_view_names_members_and_rates_the_level():
    v = SG.view(LAB, {"at": NOW.isoformat(), "bytes": 10_500_000_000_000, "objects": 9,
                      "by": {"alice": 6 * TB, "bob": 4 * TB, "tmp": 5 * 10**11, "": 0}})
    assert v["quota"] == 16 * 2**40 and v["pct"] == 59.7 and v["level"] == "ok"
    assert [x["name"] for x in v["by"]] == ["Alice", "bob", "tmp/"]    # by size; empty out
    assert SG.line(v) == ("10.5 TB of 17.6 TB", "Alice 6.0 TB, bob 4.0 TB, tmp/ 500 GB")
    full = SG.view(LAB, {"at": NOW.isoformat(), "bytes": int(0.95 * 16 * 2**40), "by": {}})
    assert full["level"] == "bad"
    assert SG.view(LAB, None) is None                              # nothing measured yet
    assert SG.view(LAB, None, "HTTP Error 403")["error"] == "HTTP Error 403"
    no = Lab("lab.yaml", {**LAB.data, "storage": None})
    assert SG.view(Lab("lab.yaml", {k: v for k, v in LAB.data.items() if k != "storage"}),
                   {"bytes": 1}) is None
    assert any(i.where == "storage" for i in check(no))


def test_the_config_is_checked():
    assert SG.check(CFG) == []
    bad = SG.check({**CFG, "quota_tib": 0, "url": "http://x", "extra": 1})
    assert {w for w, _ in bad} == {"storage", "storage.url", "storage.quota_tib"}
    assert {w for w, _ in SG.check({"quota_tib": 1.5})} >= {"storage.url", "storage.bucket",
                                                            "storage.region", "storage.key"}
    issues = check(Lab("lab.yaml", {**LAB.data, "storage": {**CFG, "quota_tib": "16"}}))
    assert any(i.where == "storage.quota_tib" for i in issues)


def state_with(v):
    return {"lab": "t", "at": NOW.isoformat(), "agents": {}, "accounts": {},
            "approvals": {"pending": [], "grants": {}}, "storage": v}


def test_both_dashboards_show_it_on_top():
    v = SG.view(LAB, {"at": NOW.isoformat(), "bytes": 15 * TB, "objects": 1200,
                      "by": {"alice": 15 * TB}})
    page = web.render(state_with(v))
    glance = page[page.index("class='glance'"):page.index("class='cols'")]
    assert "href='#storage'" in glance and "85%" in glance              # on top: a tile
    assert "85% used</b> · 15.0 TB of 17.6 TB" in page and "Alice</span><b>15.0 TB" in page
    assert "var(--warning)" in page and "1,200 objects" in page
    blocks = home.view(state_with(v), "alice", "http://d")["blocks"]
    assert "*Storage*" in blocks[2]["text"]["text"]                      # under the header
    assert "*85%* of the quota ⚠" in blocks[2]["text"]["text"]
    failed = SG.view(LAB, None, "HTTP Error 403: Forbidden")
    assert "Couldn't measure it: HTTP Error 403" in web.render(state_with(failed))
    assert "couldn't measure it" in home.view(state_with(failed), "alice",
                                              "http://d")["blocks"][2]["text"]["text"]
    assert "<h2>Storage" not in web.render(state_with(None))
    assert "*Storage*" not in json.dumps(home.view(state_with(None), "alice", "http://d"))


def test_signing_is_shared_with_the_portal():
    from agentic_lab.portal import app as A
    assert A.sigv4_headers is s3.sigv4_headers
