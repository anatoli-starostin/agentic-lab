"""The lab's default permission bible (#133): lab.yaml's default_bible is in force for a
member who hasn't approved one of their own, so switching bibles on for everyone needs no
bible written by each. A member may also choose it later (approving their manager's
proposal), and then follows lab.yaml's changes to it."""
import pytest

from agentic_lab import registry
from agentic_lab.broker import core as C
from agentic_lab.policy import bible as BB

from test_permission_bible import AGENTS2, HUMANS, LabBroker, ask  # noqa: F401
from test_manager import EXAMPLE

DEFAULT = ("1. ALLOW (once): network access to pypi.org and files.pythonhosted.org "
           "(installing Python packages).\n2. ALLOW (task, auto): network access to "
           "example.org.\n")
Q = "network access to pypi.org and files.pythonhosted.org"


def broker(tmp_path, default=DEFAULT):
    b = C.Broker(tmp_path, HUMANS, AGENTS2, default_bible=default)
    b.register_task("mgr-alice", "worker-a", "t-1", "alice")
    return b


def test_a_member_without_a_bible_has_the_labs_default(tmp_path):
    b = broker(tmp_path)
    cur = b.bible("mgr-alice", "alice")
    assert (cur["version"], cur["default"], cur["text"]) == (0, True, DEFAULT.rstrip("\n"))
    r = ask(b)
    item = b.for_judging("mgr-alice")[0]
    assert item["id"] == r.id and item["bible"]["default"] is True
    b.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q})
    assert b.get(r.id).decision["bible"] == {**b.get(r.id).decision["bible"],
                                             "clause": 1, "version": 0}
    # no default: as before, the member decides everything
    b0 = broker(tmp_path / "none", default=None)
    assert b0.bible("mgr-alice", "alice")["text"] == "" and b0.for_judging("mgr-alice") == []
    assert ask(b0).judge is None


def test_their_own_bible_replaces_it_and_they_can_go_back(tmp_path):
    b = broker(tmp_path)
    own = "1. ALLOW (once): network access to arxiv.org."
    p = b.propose_bible("mgr-alice", "alice", own)
    assert "-1. ALLOW (once): network access to pypi.org" in p.detail   # against the default
    b.decide(p.id, "once", "U-ALICE")
    assert b.bible("mgr-alice", "alice")["text"] == own
    assert not b.bible("mgr-alice", "alice").get("default")
    back = b.propose_bible("mgr-alice", "alice", "", why="test what everyone gets",
                           default=True)
    assert back.about["what"].startswith("go back to the lab's default")
    assert b.bible("mgr-alice", "alice")["text"] == own                 # until approved
    b.decide(back.id, "once", "U-ALICE")
    cur = b.bible("mgr-alice", "alice")
    assert (cur["version"], cur["default"], cur["text"]) == (2, True, DEFAULT.rstrip("\n"))
    with pytest.raises(C.BrokerError, match="in force already"):
        b.propose_bible("mgr-alice", "alice", "", default=True)
    # the lab changes its default: they follow it
    newer = "1. ALLOW (once): network access to huggingface.co."
    b2 = C.Broker(tmp_path, HUMANS, AGENTS2, default_bible=newer)
    assert b2.bible("mgr-alice", "alice")["text"] == newer
    with pytest.raises(C.BrokerError, match="no default bible"):
        C.Broker(tmp_path / "none", HUMANS, AGENTS2).propose_bible("mgr-alice", "alice",
                                                                   "", default=True)


def test_a_default_changed_while_judging_isnt_decided_by(tmp_path):
    b = broker(tmp_path)
    r = ask(b)
    b2 = C.Broker(tmp_path, HUMANS, AGENTS2, default_bible="1. ALLOW (once): other things.")
    b2.judgement(r.id, "mgr-alice", {"decision": "approve", "clause": 1, "quote": Q})
    assert b2.get(r.id).judge["problem"] == "the bible changed while it was being judged"


def test_lab_yaml_checks_the_default():
    lab = registry.load(EXAMPLE)
    lab.data["default_bible"] = DEFAULT
    assert not [i for i in registry.check(lab) if i.level == "error"]
    lab.data["default_bible"] = "Allow anything reasonable."
    assert [i for i in registry.check(lab) if i.where == "default_bible"]
    lab.data["default_bible"] = "# only a note"
    assert [i.message for i in registry.check(lab) if i.where == "default_bible"] == [
        "has no clauses: leave it out instead"]
    assert BB.parse(DEFAULT)[1]["auto"] is True


def test_read_bible_tells_the_manager_how_to_go_back_to_the_default(tmp_path):
    """Seen live: a member asked their manager to go back to the lab's default; its own
    bible was in force, read_bible didn't mention the default, and the manager said it
    couldn't."""
    from test_permission_bible import manager_tools, run

    b = broker(tmp_path)
    p = b.propose_bible("mgr-alice", "alice", "1. ALLOW (once): network access to arxiv.org.")
    b.decide(p.id, "once", "U-ALICE")

    class Fake:
        async def bible(self, member):
            return {**b.bible("mgr-alice", member), "on": True,
                    "lab_default": bool(b.default_bible)}

        async def propose_bible(self, member, text, why=None, default=False):
            return b.propose_bible("mgr-alice", member, text, why, default=default).view()
    t = manager_tools(Fake())
    out = run(t["read_bible"], {})["content"][0]["text"]
    assert out.startswith("Permission bible v1") and "arxiv.org" in out
    assert "propose_bible with default: true and no text" in out
    r = run(t["propose_bible"], {"default": True, "why": "go back"})["content"][0]["text"]
    assert "Proposed as v2" in r
    b.decide(b.pending("alice")[0].id, "once", "U-ALICE")
    out = run(t["read_bible"], {})["content"][0]["text"]
    assert out.startswith("The lab's default permission bible (v2: they chose the lab's "
                          "default, approved by alice")
    assert "pypi.org" in out and "propose_bible with default" not in out
    # no lab default: nothing said about one
    b0 = C.Broker(tmp_path / "none", HUMANS, AGENTS2)
    b0.decide(b0.propose_bible("mgr-alice", "alice", "1. ALLOW (once): x y z.").id, "once",
              "U-ALICE")

    class Fake0(Fake):
        async def bible(self, member):
            return {**b0.bible("mgr-alice", member), "on": True, "lab_default": False}
    assert "default" not in run(manager_tools(Fake0())["read_bible"], {})["content"][0]["text"]
