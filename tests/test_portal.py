"""The lab's portal: pages from a folder of a branch (git holds them), a landing page on the
tailnet, and a read-only gateway that holds the sources' keys (W&B, an S3 bucket's prefix).
Its deploy: its own user and unit behind tailscale serve."""
import base64
import datetime as dt
import os
import subprocess

import httpx2
import pytest
import yaml
from starlette.testclient import TestClient

from agentic_lab import apply, registry
from agentic_lab.portal import app as A
from agentic_lab.portal.content import Content

from test_manager import EXAMPLE

ME = ("127.0.0.1", 50000)          # tailscale serve, on the portal's host


def sh(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def portal_lab():
    lab = registry.load(EXAMPLE)
    lab.data["humans"]["alice"]["tailscale_login"] = "alice@example.org"
    lab.data["humans"]["bob"] = {"name": "Bob", "slack_user": "U-BOB",
                                 "tailscale_login": "bob@example.org"}
    lab.data["hosts"]["portal-vm"] = {"kind": "cloud", "provider": "nebius",
                                      "instance": "portal-vm", "idle_stop_min": 0}
    lab.data["portal"] = {
        "host": "portal-vm",
        "content": {"repo": "acme/general", "branch": "main", "path": "portal",
                    "github": "flash-bot"},
        "links": [{"title": "Lab <dashboard>", "url": "http://sec:8774",
                   "description": "machines & agents"}],
        "sources": {"wandb": {"url": "https://api.wandb.ai", "auth": "wandb"},
                    "data": {"url": "https://storage.example", "auth": "s3", "bucket": "lab-data",
                             "prefix": "portal/", "region": "eu-north1"}}}
    return lab


def commit(r, msg):
    sh("add", "-A", cwd=r)
    sh("-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", msg, cwd=r)
    return sh("rev-parse", "HEAD", cwd=r)


@pytest.fixture
def repo(tmp_path):
    """A local stand-in for the pages' repository: two pages and other things."""
    r = tmp_path / "general"
    sh("init", "-q", "-b", "main", str(r))
    (r / "portal" / "sweep" / "js").mkdir(parents=True)
    (r / "portal" / "sweep" / "index.html").write_text("<h1>sweep</h1>")
    (r / "portal" / "sweep" / "js" / "app.js").write_text("1")
    (r / "portal" / "sweep" / "page.yaml").write_text(yaml.safe_dump(
        {"title": "LUT 48K sweep", "description": "live <b>curves</b>", "owner": "alice"}))
    (r / "portal" / "mine").mkdir()
    (r / "portal" / "mine" / "index.html").write_text("private")
    (r / "portal" / "mine" / "page.yaml").write_text(yaml.safe_dump(
        {"title": "Alice only", "owner": "alice", "visibility": "owner"}))
    (r / "portal" / "notapage").mkdir()                 # no index.html: not a page
    (r / "portal" / "notapage" / "x.txt").write_text("x")
    os.symlink("/etc/passwd", r / "portal" / "sweep" / "passwd")
    (r / "wiki").mkdir()
    (r / "wiki" / "secret.md").write_text("not served")
    commit(r, "pages")
    return r


def content_of(tmp_path, repo):
    return Content(str(tmp_path / "state"), f"file://{repo}", "main", "portal")


def client(tmp_path, repo, transport=None):
    lab = portal_lab()
    c = content_of(tmp_path, repo)
    c.sync()
    keys = {"wandb": "wb-secret", "data": {"access_key_id": "AKID", "secret_access_key": "SK"}}
    web = A.app(c, lab, sources=lab.data["portal"]["sources"], keys=keys, transport=transport)
    return c, TestClient(web, client=ME)


def as_(login):
    return {"Tailscale-User-Login": login}


def test_lab_yaml():
    lab = portal_lab()
    assert not [i for i in registry.check(lab) if i.level == "error"]
    lab.data["portal"] = {"host": "nowhere", "port": 80, "x": 1,
                          "content": {"repo": "bad", "github": "nobody"},
                          "links": [{"title": "t", "url": "ftp://x"}],
                          "sources": {"wandb": {"url": "http://insecure", "auth": "wandb"},
                                      "s": {"url": "https://x", "auth": "magic"},
                                      "b": {"url": "https://s3", "auth": "s3", "bucket": "b",
                                            "region": "r"}}}
    errs = " ".join(str(i) for i in registry.check(lab) if i.level == "error")
    for want in ("is not in hosts", "portal.port", "unknown key 'x'", "owner/name",
                 "'nobody' is not in github.accounts", "portal.links[0]",
                 "needs url: https://", "auth: one of", "needs a prefix"):
        assert want in errs, want


def test_pages_come_from_the_branch_and_follow_it(tmp_path, repo):
    c = content_of(tmp_path, repo)
    first = c.sync()
    assert first == sh("rev-parse", "HEAD", cwd=repo) and c.problem is None
    assert [p["name"] for p in c.pages()] == ["mine", "sweep"]
    assert open(c.file("sweep", "")).read() == "<h1>sweep</h1>"
    assert c.file("sweep", "js/app.js") and c.file("sweep", "passwd") is None   # no links
    assert c.file("sweep", "../../wiki/secret.md") is None
    # a merged change is served after the next fetch, as a whole
    (repo / "portal" / "sweep" / "index.html").write_text("<h1>v2</h1>")
    (repo / "portal" / "new").mkdir()
    (repo / "portal" / "new" / "index.html").write_text("new")
    second = commit(repo, "v2")
    assert c.sync() == second
    assert open(c.file("sweep", "")).read() == "<h1>v2</h1>" and c.page("new")
    # the branch can't be fetched: the last snapshot is still served, and it says why
    c.repo = f"file://{tmp_path}/gone"
    assert c.sync() == second and "fetch" in c.problem and c.page("new")


def test_viewers_see_what_they_may(tmp_path, repo):
    _, c = client(tmp_path, repo)
    page = c.get("/", headers=as_("bob@example.org")).text
    assert "LUT 48K sweep" in page and "live &lt;b&gt;curves&lt;/b&gt;" in page
    assert "Lab &lt;dashboard&gt;" in page and "Alice only" not in page
    assert "Signed in as Bob" in page and "notapage" not in page
    assert "Alice only" in c.get("/", headers=as_("alice@example.org")).text
    assert c.get("/p/mine/", headers=as_("bob@example.org")).status_code == 404
    assert c.get("/p/mine/", headers=as_("alice@example.org")).text == "private"
    assert c.get("/p/sweep/", headers=as_("bob@example.org")).text == "<h1>sweep</h1>"
    assert c.get("/p/sweep", headers=as_("bob@example.org"),
                 follow_redirects=False).status_code == 307
    far = TestClient(c.app, client=("100.64.0.9", 1))    # not through tailscale serve
    assert "Alice only" not in far.get("/", headers=as_("alice@example.org")).text


def test_the_gateway_adds_wandbs_key_and_only_reads(tmp_path, repo):
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx2.Response(200, json={"data": {"runs": [1, 2]}},
                               headers={"set-cookie": "x=1"})
    _, c = client(tmp_path, repo, transport=httpx2.MockTransport(upstream))
    q = {"query": "query Runs { project(name: \"lut\") { runs { edges { node { name } } } } }"}
    r = c.post("/gw/wandb/graphql", json=q, headers=as_("bob@example.org"))
    assert r.status_code == 200 and r.json() == {"data": {"runs": [1, 2]}}
    assert "set-cookie" not in r.headers
    assert str(seen[-1].url) == "https://api.wandb.ai/graphql"
    assert seen[-1].headers["authorization"] == "Basic " + base64.b64encode(
        b"api:wb-secret").decode()
    r = c.post("/gw/wandb/graphql", json={"query": "mutation { deleteRun(id: 1) { ok } }"},
               headers=as_("bob@example.org"))
    assert r.status_code == 403
    assert c.post("/gw/wandb/files", content=b"x", headers=as_("bob@example.org")
                  ).status_code == 403
    assert c.get("/gw/wandb/x", headers=as_("nobody@else.org")).status_code == 403
    assert c.get("/gw/other/x", headers=as_("bob@example.org")).status_code == 404
    assert len(seen) == 1


def test_the_gateway_reads_the_buckets_prefix_only(tmp_path, repo):
    seen = []

    def upstream(request):
        seen.append(request)
        if request.url.params.get("list-type") == "2":
            return httpx2.Response(200, content=(
                b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                b"<Contents><Key>portal/sweep/metrics.json</Key><Size>12</Size>"
                b"<LastModified>2026-12-19T10:00:00Z</LastModified></Contents>"
                b"</ListBucketResult>"))
        return httpx2.Response(200, json={"loss": 0.4})
    _, c = client(tmp_path, repo, transport=httpx2.MockTransport(upstream))
    r = c.get("/gw/data/sweep/metrics.json", headers=as_("bob@example.org"))
    assert r.json() == {"loss": 0.4}
    sent = seen[-1]
    assert str(sent.url) == "https://storage.example/lab-data/portal/sweep/metrics.json"
    assert sent.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKID/")
    r = c.get("/gw/data/", params={"list": "sweep/"}, headers=as_("bob@example.org"))
    assert r.json()["keys"] == [{"key": "sweep/metrics.json", "size": 12,
                                 "modified": "2026-12-19T10:00:00Z"}]
    assert seen[-1].url.params["prefix"] == "portal/sweep/"
    for bad in ("../secrets/key", "a/../../b"):
        assert c.get(f"/gw/data/{bad}", headers=as_("bob@example.org")).status_code in (400, 404)
    assert c.post("/gw/data/x", content=b"x", headers=as_("bob@example.org")).status_code == 403
    assert len(seen) == 2


def test_s3_signing_matches_awss_published_examples():
    now = dt.datetime(2013, 5, 24, tzinfo=dt.timezone.utc)
    ak, sk = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    for url, want in (
            ("https://examplebucket.s3.amazonaws.com/?lifecycle",
             "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
            ("https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J",
             "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7")):
        auth = A.sigv4_headers(url, "us-east-1", ak, sk, now=now)["Authorization"]
        assert auth.endswith("Signature=" + want)


def test_deploy_the_portal(tmp_path):
    lab = portal_lab()
    tokens = apply.Tokens(str(tmp_path))
    got = {"service:github-flash-bot": "ghp_x\n", "service:portal-wandb": "wb\n"}

    def intake(owner, name):
        return got.get(owner)
    plan = apply.host_plan(lab, "portal-vm", tokens, intake=intake, member_env=lambda h: {})
    assert "lab-portal" in plan["users"] and ("lab-portal.service", "lab-portal") in plan["units"]
    f = plan["files"]
    assert f["/home/lab-portal/.config/agentic-lab/github-token"][2] == "ghp_x\n"
    assert yaml.safe_load(f["/home/lab-portal/.config/agentic-lab/sources.yaml"][2]) == {
        "wandb": "wb"}
    assert any("service:portal-data s3-key" in x for x in plan["later"])
    script = apply.script(plan)
    assert "tailscale serve --bg --https=443 http://127.0.0.1:8790" in script
    assert "deploy/portal/lab-portal.service" in script
    assert os.path.isfile(os.path.join(os.path.dirname(apply.__file__), "..", "..",
                                       "deploy", "portal", "lab-portal.service"))
    wa = lab.agents["worker-a"]["host"]         # other hosts: nothing of the portal's
    other = apply.host_plan(lab, wa, tokens, intake=intake, member_env=lambda h: {})
    assert not any("portal" in p for p in other["files"])


def test_the_service_starts(tmp_path, repo, monkeypatch):
    """The path `lab portal serve` takes, up to uvicorn (#162's lesson)."""
    from agentic_lab import cli
    from agentic_lab.portal import service
    data = portal_lab().data
    data["portal"]["content"]["repo"] = f"file://{repo}"
    lab_path = tmp_path / "lab.yaml"
    lab_path.write_text(yaml.safe_dump(data))
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "github-token").write_text("\n")
    (cfg / "sources.yaml").write_text(yaml.safe_dump(
        {"wandb": "k", "data": '{"access_key_id": "A", "secret_access_key": "S"}'}))
    web, content, _kv = service.build(str(lab_path), config=str(cfg), state=str(tmp_path / "st"))
    content.sync()
    assert "LUT 48K sweep" in TestClient(web, client=ME).get("/").text
    assert service.keys_of((cfg / "sources.yaml").read_text())["data"]["access_key_id"] == "A"
    ran = {}
    monkeypatch.setattr(service, "serve", lambda *a: ran.setdefault("args", a))
    assert cli.main(["--lab", str(lab_path), "portal", "serve", "--port", "8790"]) == 0
    assert ran["args"] == (str(lab_path), "127.0.0.1", 8790)


def test_a_world_clock_beside_the_cards(tmp_path, repo):
    lab = portal_lab()
    lab.data["portal"]["clocks"] = [{"city": "San Diego", "tz": "America/Los_Angeles"},
                                    {"city": "Tel <Aviv>", "tz": "Asia/Jerusalem"}]
    assert not [i for i in registry.check(lab) if i.level == "error"]
    c = content_of(tmp_path, repo)
    c.sync()
    page = TestClient(A.app(c, lab), client=ME).get("/").text
    assert 'data-tz="America/Los_Angeles"' in page and "San Diego" in page
    assert "Tel &lt;Aviv&gt;" in page and 'class="layout with-clocks"' in page
    no_clock = TestClient(A.app(c, portal_lab()), client=ME).get("/").text
    assert '<aside class="clocks"' not in no_clock and 'class="layout"' in no_clock
    lab.data["portal"]["clocks"] = [{"city": "Atlantis", "tz": "Ocean/Atlantis"}, "x"]
    errs = " ".join(str(i) for i in registry.check(lab) if i.level == "error")
    assert "portal.clocks[0]" in errs and "portal.clocks[1]" in errs


def test_the_viewers_address_isnt_rewritten_by_x_forwarded_for(tmp_path, repo, monkeypatch):
    """tailscale serve sends X-Forwarded-For; with uvicorn's proxy_headers on, the client
    became the viewer's tailnet address and every viewer was anonymous (gateway 403)."""
    import threading
    import uvicorn
    from agentic_lab.portal import service
    data = portal_lab().data
    data["portal"]["content"]["repo"] = f"file://{repo}"
    lab_path = tmp_path / "lab.yaml"
    lab_path.write_text(yaml.safe_dump(data))
    got = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: got.update(kw))
    monkeypatch.setattr(threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})())
    real_build = service.build
    monkeypatch.setattr(service, "build", lambda p: real_build(
        p, config=str(tmp_path / "cfg"), state=str(tmp_path / "st")))
    service.serve(str(lab_path), "127.0.0.1", 8790)
    assert got["proxy_headers"] is False and got["host"] == "127.0.0.1"


def test_serve_starts_the_store_and_its_daily_copy(tmp_path, repo, monkeypatch):
    """serve() itself, with uvicorn replaced: the store answers and the first copy is made."""
    import sys
    import time
    import types
    from agentic_lab.portal import service
    data = portal_lab().data
    data["portal"]["content"]["repo"] = f"file://{repo}"
    lab_path = tmp_path / "lab.yaml"
    lab_path.write_text(yaml.safe_dump(data))
    build = service.build
    monkeypatch.setattr(service, "build", lambda p: build(p, config=str(tmp_path / "cfg"),
                                                          state=str(tmp_path / "st")))
    seen = {}

    def run(web, **kw):
        c = TestClient(web, client=ME)
        seen["put"] = c.put("/kv/n/k", json=1, headers=as_("alice@example.org")).json()
        seen["get"] = c.get("/kv/n").json()["items"][0]["by"]
    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=run))
    service.serve(str(lab_path))
    assert seen == {"put": {"version": 1}, "get": "alice"}
    folder = tmp_path / "st" / "kv-backups"
    for _ in range(50):
        if folder.is_dir() and os.listdir(folder):
            break
        time.sleep(0.05)
    assert [f for f in os.listdir(folder) if f.startswith("kv-")]
