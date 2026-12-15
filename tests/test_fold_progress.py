"""Long progress lines folded (lab.yaml's fold_progress on a manager): the thread shows a
progress line's first line and a Details button; a click shows all of it (and Hide). The
message's text is always all of it (notifications, search, whoever reads the thread back),
and the click rebuilds the blocks from it, so nothing is kept per line."""
import asyncio

from agentic_lab import registry, slack_manifest
from agentic_lab.manager import followup as F
from agentic_lab.manager.state import ManagerState

from test_manager import EXAMPLE

LONG = ("Epoch 3 done: loss 0.412 (from 0.455), eval acc 81.2%. " + "Details: " +
        "the 4K screen finished, the 16K is next; " * 12 + "\n" + "line\n" * 5)


def _texts(blocks):
    return [e["text"] for b in blocks if b["type"] == "context" for e in b["elements"]]


def test_what_folds_and_how_it_shows():
    assert not F.folds("loading the dataset") and F.folds(LONG)
    assert F.folds("a\nb\nc\nd\ne") and not F.folds("a\nb")
    short = F.progress_blocks("w1", "loading the dataset")
    assert short == [{"type": "context", "elements": [
        {"type": "mrkdwn", "text": "🔧 _w1_ · loading the dataset"}]}]     # small, no button
    shut = F.progress_blocks("w1", LONG)
    (text,) = _texts(shut)
    assert text.startswith("🔧 _w1_ · Epoch 3 done") and text.endswith(" …") and len(text) < 230
    assert shut[-1]["elements"][0]["action_id"] == F.PROGRESS_MORE
    opened = F.progress_blocks("w1", LONG, open=True)
    assert "".join(_texts(opened)) == F.progress_text("w1", LONG)
    assert opened[-1]["elements"][0]["text"]["text"] == "Hide"
    huge = F.progress_blocks("w1", "x" * 7000, open=True)
    assert len(huge) == 4 and all(len(t) <= 3000 for t in _texts(huge))
    assert F.unfold(F.progress_text("ds-h100_a", LONG)) == ("ds-h100_a", LONG)
    assert F.unfold("✅ something else") is None
    # as Slack gives it back: the emoji as its shortcode
    assert F.unfold(":wrench: _w1_ · step 3 done") == ("w1", "step 3 done")


def _follow(tmp_path, message, post_folded):
    st = ManagerState(tmp_path)
    conv = st.conversation("C1", "1.0")
    st.track("t-1", "worker-a", conv.key, "alice")
    posts = []

    async def post(c, text):
        posts.append(text)

    class Workers:
        async def call(self, worker, tool, args=None):
            return {"state": "running", "progress": [{"message": "short one"},
                                                     {"message": message}],
                    "progress_total": 2}
    asyncio.run(F.check_once(st, Workers(), post, None, post_folded=post_folded))
    return posts


def test_the_follow_up_posts_small_and_folds_long_lines_only_when_on(tmp_path):
    folded = []

    async def post_folded(c, text, blocks):
        folded.append((text, blocks))
    posts = _follow(tmp_path / "on", LONG, post_folded)
    assert posts == []
    (t1, b1), (t2, b2) = folded
    assert t1 == "🔧 _worker-a_ · short one" and [b["type"] for b in b1] == ["context"]
    assert t2 == F.progress_text("worker-a", LONG) and b2[-1]["type"] == "actions"
    assert _follow(tmp_path / "off", LONG, None)[1] == F.progress_text("worker-a", LONG)


def test_a_click_opens_and_closes_it():
    from agentic_lab.manager.service import Manager
    m = Manager.__new__(Manager)
    edits = []

    class Slack:
        async def edit(self, channel, ts, text, blocks=None):
            edits.append((channel, ts, text, blocks))
    m.slack = Slack()
    text = F.progress_text("worker-a", LONG)
    text = text.replace("🔧", ":wrench:", 1)            # as Slack gives it back
    where = {"channel": "C1", "ts": "5.5", "thread_ts": "1.0", "text": text}
    asyncio.run(m.on_action("U-BOB", "bob", F.PROGRESS_MORE, None, where))
    ch, ts, t, blocks = edits[-1]
    assert (ch, ts, t) == ("C1", "5.5", text)
    assert blocks[-1]["elements"][0]["text"]["text"] == "Hide"
    asyncio.run(m.on_action("U-BOB", "bob", F.PROGRESS_LESS, None, where))
    assert edits[-1][3][-1]["elements"][0]["text"]["text"] == "Details"
    # not a progress line, or another button: nothing
    asyncio.run(m.on_action("U-BOB", "bob", F.PROGRESS_MORE, None, {**where, "text": "hi"}))
    asyncio.run(m.on_action("U-BOB", "bob", "deploy", None, where))
    assert len(edits) == 2


def test_slackio_posts_blocks_as_one_message_with_all_the_text():
    from agentic_lab.slackio import SlackIO
    io = SlackIO.__new__(SlackIO)
    calls = []

    class Web:
        async def chat_postMessage(self, **kw):
            calls.append(kw)
            return {"ts": "9.9"}
    io.web = Web()
    blocks = F.progress_blocks("w", "y" * 5000)
    assert asyncio.run(io.post("C1", "1.0", "y" * 5000, blocks=blocks)) == "9.9"
    (kw,) = calls
    assert kw["text"] == "y" * 5000 and kw["blocks"] == blocks


def test_lab_yaml_and_the_managers_manifest():
    lab = registry.load(EXAMPLE)
    mgr = next(a for a, v in lab.agents.items() if v.get("role") == "manager")
    lab.data["agents"][mgr]["fold_progress"] = True
    assert not [i for i in registry.check(lab) if i.level == "error"]
    lab.data["agents"][mgr]["fold_progress"] = "yes"
    assert [i for i in registry.check(lab) if i.level == "error"]
    m = slack_manifest.for_agent(registry.load(EXAMPLE), mgr)
    assert m["settings"]["interactivity"]["is_enabled"] is True
    assert m["features"]["app_home"]["home_tab_enabled"] is False
