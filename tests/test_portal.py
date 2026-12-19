"""The lab's portal: a landing page on the tailnet for pages and dashboards that agents
publish; live data files; a read-only gateway that holds the sources' keys (W&B...); its
deploy (its own user and unit behind tailscale serve; each agent's portal.yaml)."""
import asyncio
import base64
import io
import json
import os
import tarfile

import httpx2
import pytest
import yaml
from starlette.testclient import TestClient

from agentic_lab import apply, registry
from agentic_lab.portal import app as A
from agentic_lab.portal import client as C
from agentic_lab.portal.store import Store, StoreError, pack

from test_manager import EXAMPLE

ME = ("127.0.0.1", 50000)          # tailscale serve, on the portal's host


def portal_lab(**portal):
    lab = registry.load(EXAMPLE)
    lab.data["humans"]["alice"]["tailscale_login"] = "alice@example.org"
    lab.data["humans"]["bob"] = {"name": "Bob", "slack_user": "U-BOB",
                                 "tailscale_login": "bob@example.org"}
    lab.data["hosts"]["portal-vm"] = {"kind": "cloud", "provider": "nebius",
                                      "instance": "portal-vm", "idle_stop_min": 0}
    lab.data["portal"] = {"host": "portal-vm",
                          "links": [{"title": "Lab <dashboard>", "url": "http://sec:8774",
                                     "description": "machines & agents"}],
                          "sources": {"wandb": {"url": "https://api.wandb.ai", "auth": "wandb"}},
                          **portal}
    return lab


def site(**extra):
    return pack({"index.html": b"<h1>hi</h1>", "js/app.js": b"1", **extra})


def make(tmp_path, transport=None, lab=None):
    lab = lab or portal_lab()
    mgr = next(a for a, v in lab.agents.items() if v.get("role") == "manager")
    tokens = {"t-mgr": mgr, "t-wa": "worker-a"}
    store = Store(str(tmp_path / "state"))
    app = A.app(store, lab, tokens, sources=lab.data["portal"]["sources"],
                keys={"wandb": "wb-secret"}, transport=transport)
    return lab, store, TestClient(app, client=ME), mgr


def as_(login):
    return {"Tailscale-User-Login": login}


AUTH = {"Authorization": "Bearer t-mgr"}


def test_lab_yaml():
    lab = portal_lab()
    assert not [i for i in registry.check(lab) if i.level == "error"]
    lab.data["portal"] = {"host": "nowhere", "port": 80, "x": 1,
                          "links": [{"title": "t", "url": "ftp://x"}],
                          "sources": {"wandb": {"url": "http://insecure", "auth": "wandb"},
                                      "s": {"url": "https://x", "auth": "magic"}}}
    errs = " ".join(str(i) for i in registry.check(lab) if i.level == "error")
    for want in ("is not in hosts", "portal.port", "unknown key 'x'", "portal.links[0]",
                 "needs url: https://", "auth: one of"):
        assert want in errs, want


def test_store_versions_data_and_safe_unpacking(tmp_path):
    s = Store(str(tmp_path))
    for i in range(7):
        assert s.publish("sweep", site(), "Sweep", "alice", by="mgr") == i + 1
    m = s.meta("sweep")
    assert m["versions"] == [3, 4, 5, 6, 7] and not os.path.exists(tmp_path / "entries/sweep/v1")
    assert s.file("sweep", "").endswith("v7/index.html")
    s.put_data("sweep", "metrics.json", b'{"loss": 1}', by="mgr")
    assert open(s.file("sweep", "data/metrics.json"), "rb").read() == b'{"loss": 1}'
    with pytest.raises(StoreError, match="index.html"):
        s.publish("x", pack({"a.txt": b"1"}), "X", "alice", by="m")
    with pytest.raises(StoreError, match="name"):
        s.publish("Bad Name", site(), "X", "alice", by="m")
    # links and '..' in an archive: never unpacked
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (("index.html", b"ok"),):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("secret")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tf.addfile(link)
    s.publish("links", buf.getvalue(), "L", "alice", by="m")
    assert s.file("links", "secret") is None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("../escape.html")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(StoreError, match="bad path"):
        s.publish("esc", buf.getvalue(), "E", "alice", by="m")
    assert not os.path.exists(tmp_path / "entries" / "escape.html")
    assert s.file("sweep", "../../etc/passwd") is None
    # an archive made the usual way (tar -C <folder> .): its top folder is '.'
    import subprocess
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "index.html").write_text("dot")
    subprocess.run(["tar", "-czf", str(tmp_path / "s.tgz"), "-C", str(tmp_path / "site"), "."],
                   check=True)
    s.publish("dot", (tmp_path / "s.tgz").read_bytes(), "Dot", "alice", by="m")
    assert open(s.file("dot", "")).read() == "dot"


def test_agents_publish_for_their_member_and_viewers_see_what_they_may(tmp_path):
    lab, store, c, mgr = make(tmp_path)
    r = c.post("/api/pages/sweep", content=site(), headers=AUTH,
               params={"title": "LUT 48K sweep", "description": "live <b>curves</b>"})
    assert r.status_code == 200 and r.json()["version"] == 1
    assert c.post("/api/pages/x", content=site(), params={"title": "t"}).status_code == 401
    # a dedicated agent publishes only for its own member
    r = c.post("/api/pages/b", content=site(), headers=AUTH,
               params={"title": "t", "owner": "bob"})
    assert r.status_code == 403
    # someone else's entry isn't overwritten
    lab.data["agents"]["worker-a"]["access"] = "shared"
    r = c.post("/api/pages/sweep", content=site(), headers={"Authorization": "Bearer t-wa"},
               params={"title": "mine now", "owner": "bob"})
    assert r.status_code == 409
    c.post("/api/pages/private", content=site(), headers=AUTH,
           params={"title": "Private one", "visibility": "owner"})
    # the landing page: its entries, lab.yaml's links, escaped
    page = c.get("/", headers=as_("bob@example.org")).text
    assert "LUT 48K sweep" in page and "live &lt;b&gt;curves&lt;/b&gt;" in page
    assert "Lab &lt;dashboard&gt;" in page and "Private one" not in page
    assert "Signed in as Bob" in page
    assert "Private one" in c.get("/", headers=as_("alice@example.org")).text
    assert c.get("/p/private/", headers=as_("bob@example.org")).status_code == 404
    assert c.get("/p/sweep/", headers=as_("bob@example.org")).text == "<h1>hi</h1>"
    assert c.get("/p/sweep", headers=as_("bob@example.org"), follow_redirects=False
                 ).status_code == 307
    # live data: replaced in place, never cached
    r = c.put("/api/pages/sweep/data/metrics.json", content=b'{"step": 5}', headers=AUTH)
    assert r.status_code == 200
    r = c.get("/p/sweep/data/metrics.json", headers=as_("bob@example.org"))
    assert r.json() == {"step": 5} and r.headers["cache-control"] == "no-store"
    assert c.delete("/api/pages/sweep", headers=AUTH).status_code == 200
    assert c.get("/p/sweep/").status_code == 404
    # identity headers count only through tailscale serve (127.0.0.1)
    far = TestClient(c.app, client=("100.64.0.9", 1))
    assert "Private one" not in far.get("/", headers=as_("alice@example.org")).text


def test_the_gateway_adds_the_key_and_only_reads(tmp_path):
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx2.Response(200, json={"data": {"runs": [1, 2]}},
                               headers={"set-cookie": "x=1"})
    lab, store, c, _ = make(tmp_path, transport=httpx2.MockTransport(upstream))
    q = {"query": "query Runs { project(name: \"lut\") { runs { edges { node { name } } } } }"}
    r = c.post("/gw/wandb/graphql", json=q, headers=as_("bob@example.org"))
    assert r.status_code == 200 and r.json() == {"data": {"runs": [1, 2]}}
    assert "set-cookie" not in r.headers
    sent = seen[-1]
    assert str(sent.url) == "https://api.wandb.ai/graphql"
    assert sent.headers["authorization"] == "Basic " + base64.b64encode(b"api:wb-secret").decode()
    r = c.post("/gw/wandb/graphql", json={"query": "mutation { deleteRun(id: 1) { ok } }"},
               headers=as_("bob@example.org"))
    assert r.status_code == 403 and len(seen) == 1
    assert c.delete("/gw/wandb/graphql", headers=as_("bob@example.org")).status_code == 405
    assert c.post("/gw/wandb/files", content=b"x", headers=as_("bob@example.org")
                  ).status_code == 403
    assert c.get("/gw/wandb/x", headers=as_("nobody@else.org")).status_code == 403
    assert c.get("/gw/other/x", headers=as_("bob@example.org")).status_code == 404
    assert len(seen) == 1


def test_an_agent_publishes_a_folder_from_its_working_folder(tmp_path):
    lab, store, c, mgr = make(tmp_path)
    work = tmp_path / "work"
    (work / "dash" / "data").mkdir(parents=True)
    (work / "dash" / "index.html").write_text("<h1>dash</h1>")
    (work / "dash" / "data" / "m.json").write_text("{}")
    (work / "dash" / ".secret").write_text("no")
    os.symlink("/etc/passwd", work / "dash" / "passwd")
    (work / "metrics.json").write_text('{"loss": 0.4}')
    client = C.PortalClient("http://portal", "t-mgr",
                            transport=httpx2.ASGITransport(app=c.app))
    out = []
    tools = {t.name: t for t in C.tools(client, str(work), lambda: "alice",
                                        _fake_tool, lambda text, error: out.append((text, error)))}

    async def go():
        await tools["publish_page"].handler({"folder": "dash", "name": "dash", "title": "Dash"})
        await tools["update_page_data"].handler({"name": "dash", "file": "metrics.json"})
        await tools["publish_page"].handler({"folder": "../", "name": "x", "title": "X"})
        await tools["remove_page"].handler({"name": "dash"})
    asyncio.run(go())
    (t1, e1), (t2, e2), (t3, e3), (t4, e4) = out
    assert not e1 and "published: http://portal/p/dash/" in t1 and "2 files" in t1
    assert not e2 and t2.endswith("/p/dash/data/metrics.json")
    assert e3 and "isn't in your working folder" in t3
    assert not e4


class _Tool:
    def __init__(self, name, fn):
        self.name, self.handler = name, fn


def _fake_tool(name, desc, schema):
    return lambda fn: _Tool(name, fn)


def test_deploy_the_portal_and_each_agents_portal_yaml(tmp_path):
    lab = portal_lab()
    tokens = apply.Tokens(str(tmp_path))

    def intake(owner, name):
        return None if owner == "service:portal-wandb" else "x\n"
    plan = apply.host_plan(lab, "portal-vm", tokens, intake=intake, member_env=lambda h: {})
    assert "lab-portal" in plan["users"] and ("lab-portal.service", "lab-portal") in plan["units"]
    toks = yaml.safe_load(plan["files"]["/home/lab-portal/.config/agentic-lab/agent-tokens.yaml"][2])
    assert set(toks) >= {"worker-a"} and all(toks.values())
    assert any("service:portal-wandb api-key" in x for x in plan["later"])
    script = apply.script(plan)
    assert "tailscale serve --bg --https=443 http://127.0.0.1:8790" in script
    assert "deploy/portal/lab-portal.service" in script
    wa = lab.agents["worker-a"]["host"]
    plan = apply.host_plan(lab, wa, tokens, intake=intake, member_env=lambda h: {})
    py = yaml.safe_load(plan["files"]["/home/lab-worker-a/.config/agentic-lab/portal.yaml"][2])
    assert py["url"].startswith("https://portal-vm") and py["token"] == toks["worker-a"]
    assert os.path.isfile(os.path.join(os.path.dirname(apply.__file__), "..", "..",
                                       "deploy", "portal", "lab-portal.service"))


def test_the_service_starts(tmp_path, monkeypatch):
    """The path `lab portal serve` takes, up to uvicorn (a service that can't start was
    #162's lesson)."""
    from agentic_lab import cli
    from agentic_lab.portal import service
    lab_path = tmp_path / "lab.yaml"
    lab_path.write_text(yaml.safe_dump(portal_lab().data))
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "agent-tokens.yaml").write_text(yaml.safe_dump({"worker-a": "t-wa"}))
    (cfg / "sources.yaml").write_text(yaml.safe_dump({"wandb": "k"}))
    built = service.build(str(lab_path), config=str(cfg), state=str(tmp_path / "state"))
    assert TestClient(built, client=ME).get("/").status_code == 200
    ran = {}
    monkeypatch.setattr(service, "serve", lambda *a: ran.setdefault("args", a))
    assert cli.main(["--lab", str(lab_path), "portal", "serve", "--port", "8790"]) == 0
    assert ran["args"] == (str(lab_path), "127.0.0.1", 8790)


def test_the_tools_are_offered_to_managers_and_workers():
    from agentic_lab.manager import tools as MT
    from agentic_lab.worker import runner as WR
    for n in C.TOOL_NAMES:
        assert f"mcp__lab__{n}" in MT.LAB_TOOLS and f"mcp__lab__{n}" in WR.LAB_TOOLS


def test_manager_and_worker_wiring(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agentic_lab.manager import tools as MT
    from agentic_lab.worker.runner import SdkRunner
    client = C.PortalClient("http://portal", "t")
    ctx = SimpleNamespace(portal=client, workdir=str(tmp_path), requester="alice", guest=False)
    assert [t.name for t in MT._portal_tools(ctx)] == list(C.TOOL_NAMES)
    assert MT._portal_tools(SimpleNamespace(**{**vars(ctx), "guest": True})) == []
    assert MT._portal_tools(SimpleNamespace(**{**vars(ctx), "portal": None})) == []
    from agentic_lab.worker import runner as WR
    monkeypatch.setattr(WR, "create_sdk_mcp_server", lambda name, tools: tools)
    r = SdkRunner.__new__(SdkRunner)
    r.runs, r.portal, r.workdir = None, client, str(tmp_path)
    names = [t.name for t in r._lab_server(SimpleNamespace(id="t-1", requester="bob"), None, {})]
    assert names == ["report_progress", "finish_task", *C.TOOL_NAMES]
    r.portal = None
    assert len(r._lab_server(SimpleNamespace(id="t-1", requester="bob"), None, {})) == 2
