"""The approvals history (#133 follow-up), per member under humans.<id>.approvals_history:
what's decided without the member (their bible, auto mode) goes to a page on the dashboard,
not their DM; Lab Approvals' Home tab links to it; and the thread's "waiting for an
approval" note is edited in place once the request is decided."""
import asyncio
from types import SimpleNamespace

from starlette.testclient import TestClient

from agentic_lab import registry, slack_manifest
from agentic_lab.broker import core as C
from agentic_lab.broker.http import app as broker_app
from agentic_lab.broker.slack import SlackChannel, home_view
from agentic_lab.manager import followup as F
from agentic_lab.manager.state import ManagerState
from agentic_lab.secretary import web

from test_permission_bible import AGENTS2, HUMANS, Q1, ask
from test_manager import EXAMPLE

ON = {**HUMANS, "alice": {**HUMANS["alice"], "approvals_history": True}}


def lab(tmp_path, humans=ON):
    b = C.Broker(tmp_path, humans, AGENTS2)
    b.decide(b.propose_bible("mgr-alice", "alice",
                             "1. ALLOW (task): network access to pypi.org and "
                             "files.pythonhosted.org.").id, "once", "U-ALICE")
    b.register_task("mgr-alice", "worker-a", "t-1", "alice")
    return b


def approve(b, r):
    return b.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q1,
                                           "scope": "task"})


def test_history_and_revoke_by_the_member(tmp_path):
    b = lab(tmp_path)
    r1 = ask(b)
    approve(b, r1)
    r2 = b.submit("worker-c", "carol", "Bash", {"command": "ls /etc"})   # another member
    hist = b.history("alice")
    assert [r.id for r in hist][0] == r1.id and r2.id not in [r.id for r in hist]
    assert {r.id for r in b.history()} >= {r1.id}
    import pytest
    with pytest.raises(C.BrokerError, match="only the person"):
        b.revoke(r1.id, by_human="bob")
    assert b.revoke(r1.id, by_human="alice").decision["revoked"]
    assert b.grants("worker-a") == []
    # over the API: the secretary only
    tokens = {"t-sec-" + "x" * 30: "secretary", "t-mgr-" + "x" * 30: "mgr-alice"}
    c = TestClient(broker_app(b, tokens))
    sec = {"Authorization": "Bearer t-sec-" + "x" * 30}
    got = c.get("/v1/history", params={"human": "alice", "days": 1}, headers=sec).json()
    assert got["requests"][0]["id"] == r1.id
    assert c.get("/v1/history", headers={"Authorization": "Bearer t-mgr-" + "x" * 30}
                 ).status_code == 403
    assert c.post(f"/v1/requests/{r1.id}/revoke", json={"human": "alice"},
                  headers=sec).status_code == 400              # nothing left to revoke


class FakeWeb:
    def __init__(self):
        self.calls = []

    async def conversations_open(self, users):
        self.calls.append(("open", users))
        return {"channel": {"id": "D-" + users}}

    async def chat_postMessage(self, **kw):
        self.calls.append(("post", kw))
        return {"ts": "1.1"}

    async def chat_update(self, **kw):
        self.calls.append(("update", kw))

    async def views_publish(self, **kw):
        self.calls.append(("home", kw))


def channel(b):
    ch = SlackChannel.__new__(SlackChannel)
    ch.broker, ch.web, ch.loop, ch.history_url = b, FakeWeb(), None, "http://sec:8774/approvals"
    b.listeners.append(ch._on_change)
    return ch


def test_decided_without_them_stays_out_of_their_dm(tmp_path):
    for humans, posted in ((ON, False), (HUMANS, True)):
        b = lab(tmp_path / str(posted), humans)
        ch = channel(b)

        async def go():
            ch.loop = asyncio.get_running_loop()
            approve(b, ask(b))
            await asyncio.sleep(0.05)
            # asked of the member (the bible didn't settle it): their DM, as before
            r = ask(b)
            b.judgement(r.id, "mgr-alice", {"decision": "ask", "reason": "unsure"})
            await asyncio.sleep(0.05)
        asyncio.run(go())
        posts = [kw for k, kw in ch.web.calls if k == "post"]
        assert len(posts) == (2 if posted else 1)
        assert "asks for approval" in posts[-1]["text"]


def test_lab_approvals_home_tab_links_the_page(tmp_path):
    b = lab(tmp_path)
    approve(b, ask(b))
    ask(b)
    v = home_view(b, "alice", "http://sec:8774/approvals")
    text = str(v)
    assert "Waiting for you:* 1" in text and "1 without you" in text
    assert "http://sec:8774/approvals" in text
    ch = channel(b)
    asyncio.run(ch._publish_home("U-ALICE"))
    asyncio.run(ch._publish_home("U-NOBODY"))
    assert [k for k, _ in ch.web.calls] == ["home"]
    m = slack_manifest.approvals(SimpleNamespace(name="lab"))
    assert m["features"]["app_home"]["home_tab_enabled"] is True
    assert "app_home_opened" in m["settings"]["event_subscriptions"]["bot_events"]


def test_the_page_shows_each_their_own_and_revokes(tmp_path):
    b = lab(tmp_path)
    r1 = ask(b)
    approve(b, r1)
    r2 = ask(b)
    b.judgement(r2.id, "mgr-alice", {"decision": "ask", "reason": "unsure"})
    b.decide(r2.id, "deny", "U-ALICE", note="not now")
    asked = []

    async def history(member, days):
        asked.append(member)
        return [r.view() for r in b.history(member, days)]

    async def revoke(member, rid):
        b.revoke(rid, by_human=member)

    who = {"1": "alice", "2": "bob", "3": "root"}

    async def viewer(ip):
        return who.get(current[0])
    current = ["1"]
    c = TestClient(web.app(lambda: None, viewer=viewer, get_history=history, revoke=revoke,
                           sees_all=lambda m: m == "root", members=["alice", "bob"]))
    page = c.get("/approvals").text
    assert asked[-1] == "alice"
    assert "approved by the permission bible, clause 1 (task)" in page
    assert "denied by alice" in page and "not now" in page
    assert page.count(">Revoke<") == 1 and "Member:" not in page
    without = c.get("/approvals?kind=without").text
    assert "clause 1" in without and "denied by alice" not in without
    current[0] = "2"                                  # bob can't revoke alice's grant
    r = c.post(f"/approvals/revoke/{r1.id}", follow_redirects=False)
    assert "notrevoked" in r.headers["location"] and b.grants("worker-a")
    c.get("/approvals")
    assert asked[-1] == "bob"
    current[0] = "3"                                  # an admin: everyone's, or one member's
    assert "Member:" in c.get("/approvals").text and asked[-1] is None
    c.get("/approvals?member=alice")
    assert asked[-1] == "alice"
    current[0] = "1"
    r = c.post(f"/approvals/revoke/{r1.id}", follow_redirects=False)
    assert r.headers["location"] == "/approvals?done=revoked" and not b.grants("worker-a")
    assert "revoked" in c.get("/approvals").text
    current[0] = "nobody"
    assert c.get("/approvals").status_code == 403


def test_the_threads_note_is_edited_once_decided(tmp_path):
    b = lab(tmp_path)
    st = ManagerState(tmp_path / "m")
    conv = st.conversation("C1", "1.0")
    st.track("t-1", "worker-a", conv.key, "alice")
    posts, edits = [], []

    async def post(c, text):
        posts.append(text)
        return f"ts-{len(posts)}"

    async def edit(c, ts, text):
        edits.append((ts, text))

    class Broker:
        async def pending(self):
            return [r.view() for r in b.for_manager("mgr-alice")]

        async def get(self, rid):
            return b.get(rid).view()

    notes = F.ApprovalNotes(Broker(), post, edit, on=lambda h: h == "alice",
                            name=lambda h: h.capitalize())
    view = {"state": "awaiting_approval", "progress": [], "progress_total": 0}

    class Workers:
        async def call(self, worker, tool, args=None):
            return dict(view)

    def tick():
        asyncio.run(F.check_once(st, Workers(), post, None, mention=lambda h: "<@U-ALICE>",
                                 notes=notes))
    r = ask(b)
    tick()                                      # being judged: no mention
    assert posts == ["⏳ _worker-a_ needs an approval to " + F._what(r.view())
                     + ". Checking it against Alice's permission bible…"]
    approve(b, r)
    view["state"] = "running"
    tick()
    assert edits == [("ts-1", f"✅ _worker-a_: {F._what(r.view())}, auto-approved by Alice's "
                               "permission bible (clause 1).")]
    assert st.tasks["t-1"].approval_notes == {}
    # one the bible leaves to her: the mention, then her answer
    view["state"] = "awaiting_approval"
    r2 = ask(b)
    tick()
    b.judgement(r2.id, "mgr-alice", {"decision": "ask", "reason": "unsure"})
    tick()
    assert edits[-1][0] == "ts-2" and "waiting for an approval from <@U-ALICE>" in edits[-1][1]
    b.decide(r2.id, "deny", "U-ALICE")
    view["state"] = "running"
    tick()
    assert edits[-1] == ("ts-2", f"⛔ _worker-a_: {F._what(r2.view())}, denied by Alice.")
    assert len(posts) == 2


def test_without_the_flag_the_old_note(tmp_path):
    st = ManagerState(tmp_path)
    conv = st.conversation("C1", "1.0")
    st.track("t-1", "worker-a", conv.key, "bob")
    posts = []

    async def post(c, text):
        posts.append(text)

    class Workers:
        async def call(self, worker, tool, args=None):
            return {"state": "awaiting_approval", "progress": [], "progress_total": 0}
    notes = F.ApprovalNotes(None, post, None, on=lambda h: False, name=str)
    asyncio.run(F.check_once(st, Workers(), post, None, notes=notes))
    assert posts and "is waiting for an approval from bob" in posts[0]


def test_lab_yaml_takes_the_flag():
    lab_ = registry.load(EXAMPLE)
    h = next(iter(lab_.humans))
    lab_.data["humans"][h]["approvals_history"] = True
    assert not [i for i in registry.check(lab_) if i.level == "error"]
    lab_.data["humans"][h]["approvals_history"] = "yes"
    assert [i for i in registry.check(lab_) if i.level == "error"]


def test_the_home_tabs_link_button_isnt_a_decision(tmp_path, caplog):
    """Seen live: Slack reports a click on a link button too; it was taken for a decision
    with no request and logged as refused."""
    from test_broker import FakeSocketClient, FakeSocketRequest
    b = lab(tmp_path)
    ch = channel(b)
    asyncio.run(ch._on_socket(FakeSocketClient(), FakeSocketRequest("interactive", {
        "type": "block_actions", "user": {"id": "U-ALICE"},
        "actions": [{"action_id": "open_history", "type": "button"}]})))
    assert "refused" not in caplog.text
