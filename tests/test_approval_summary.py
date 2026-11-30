"""Each Lab Approvals request says in plain words what the agent wants, why (in its own
words), which task it's for and how far it got, above the exact request. The plain words are
derived from the request itself, never written by a model; the agent's words are marked as
its own and shown as plain text (no markup, no links)."""
from types import SimpleNamespace

from agentic_lab.broker import core as C
from agentic_lab.broker.slack import request_blocks
from agentic_lab.worker.approver import about

HUMANS = {"alice": {"slack_user": "U-ALICE", "timeout_s": 120}}
CURL = {"command": "curl -L https://huggingface.co/x -o shard.bin",
        "description": "Download tokenizer shards from Hugging Face",
        "dangerouslyDisableSandbox": True}
REFUSED = ["deny network-outbound huggingface.co:443 (host is not on the allow list)"]


def test_what_why_and_what_blocked_it():
    s = C.summary("Bash", CURL, REFUSED, {"task": "train LUT nanochat", "progress": "env built"})
    assert s == {"what": "run a command outside its sandbox",
                 "why": "Download tokenizer shards from Hugging Face",
                 "blocked": ["huggingface.co"], "task": "train LUT nanochat",
                 "progress": "env built"}


def test_each_kind_of_request_in_words():
    S = lambda tool, inp: C.summary(tool, inp)["what"]          # noqa: E731
    assert S("Bash", {"command": "ls"}) == "run a command"
    assert S("WebFetch", {"url": "https://arxiv.org/abs/1", "prompt": "x"}) == \
        "open a page on arxiv.org"
    assert S("WebSearch", {"query": "lut networks"}) == "search the web for lut networks"
    assert S("Read", {"file_path": "/data/x"}) == "read /data/x"
    assert S("Edit", {"file_path": "/etc/hosts"}) == "change /etc/hosts"
    assert S("mcp__lab__start_run", {"name": "train-16k", "command": "python t.py"}) == \
        "start a long run (train-16k)"
    assert S("Monitor", {"ws": {"url": "wss://evil.example/s"}}) == \
        "open a live connection to evil.example"
    assert S("Workflow", {"script": "x"}).startswith("start a workflow of sub-agents")
    assert S("Something", {}) == "use Something"
    assert C.summary("WebFetch", {"url": "https://a.org", "prompt": "the abstract"})["why"] == \
        "the abstract"


def test_the_worker_sends_its_task_and_latest_progress():
    t = SimpleNamespace(instruction="train LUT nanochat 16k on vm3\nwith these settings: ...",
                        progress=[{"message": "cloned"}, {"message": "env built, blocked on data"}])
    assert about(t) == {"task": "train LUT nanochat 16k on vm3",
                        "progress": "env built, blocked on data"}
    assert about(SimpleNamespace(id=None, requester="alice")) == {}   # a manager's own ask


def test_the_message_says_it_in_words_above_the_exact_request(tmp_path):
    b = C.Broker(tmp_path, HUMANS)
    r = b.submit("worker-a", "alice", "Bash", CURL, task_id="t-1", violations=REFUSED,
                 about={"task": "train <!here> *now*", "progress": "env built"})
    assert b.get(r.id).about["why"] == CURL["description"]      # kept with the request
    blocks = request_blocks(b.get(r.id))
    head = blocks[0]["text"]["text"]
    assert head.startswith("*worker-a* wants to *run a command outside its sandbox*")
    assert "Its sandbox doesn't allow huggingface.co." in head
    words = next(x for x in blocks if x["type"] == "section"
                 and "Why: Download tokenizer" in x["text"]["text"])
    assert words["text"]["type"] == "plain_text"                # the agent's words: no markup
    assert "Task: train <!here> *now*" in words["text"]["text"]
    assert "In the agent's own words" in str(blocks)
    shown = "".join(e["text"] for x in blocks if x["type"] == "rich_text"
                    for e in x["elements"][0]["elements"])
    assert shown == r.detail                                     # the exact request, as before


def test_a_request_filed_before_has_no_about_and_still_shows():
    r = C.Request(id="r-1", agent="worker-a", task_id=None, human="alice", tool="WebFetch",
                  detail="fetch https://a.org", violations=[], options=[], created="x",
                  expires=None)
    assert "wants to *open a page on the web*" in request_blocks(r)[0]["text"]["text"]
