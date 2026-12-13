"""GitHub repositories a request names, looked up on GitHub for its bible's judge (#133): the
judge has no network, so whether a project is popular and maintained comes to it as the
lab's facts (from GitHub, not an agent's claim)."""
import asyncio

from agentic_lab.manager import judge as J
from agentic_lab.manager import repos as R


def test_finds_the_repositories_a_command_names():
    text = ("git clone https://github.com/karpathy/nanoGPT.git && pip install "
            "git+https://github.com/huggingface/transformers@main && curl -sL "
            "https://raw.githubusercontent.com/karpathy/nanoGPT/master/README.md "
            "https://github.com/orgs/foo/people git@github.com:openai/tiktoken.git")
    assert R.find(text) == ["karpathy/nanoGPT", "huggingface/transformers", "openai/tiktoken"]
    assert R.find("pip install numpy") == []
    many = " ".join(f"https://github.com/o{i}/r{i}" for i in range(9))
    assert len(R.find(many)) == R.MAX_REPOS


class FakeClient:
    def __init__(self):
        self.asked = []

    async def get(self, url, headers=None):
        self.asked.append(url)
        name = url[len(R.API):]

        class Resp:
            pass
        r = Resp()
        if name == "someone/tiny":
            r.status_code = 404
            r.json = lambda: {}
        else:
            r.status_code = 200
            r.json = lambda: {"stargazers_count": 41234, "forks_count": 6100,
                              "archived": False, "fork": False,
                              "created_at": "2022-12-28T00:00:00Z",
                              "pushed_at": "2026-11-30T10:00:00Z",
                              "owner": {"type": "User"}, "full_name": name}
        return r


def test_looks_them_up_once_an_hour():
    R._cache.clear()
    c = FakeClient()
    out = asyncio.run(R.facts("git clone https://github.com/karpathy/nanoGPT "
                              "https://github.com/someone/tiny", client=c))
    assert out == ["karpathy/nanoGPT: 41,234 stars, 6,100 forks, created 2022-12, last push "
                   "2026-11-30, not archived, owner: User",
                   "someone/tiny: couldn't be looked up (not found, or private)"]
    asyncio.run(R.facts("https://github.com/karpathy/nanoGPT", client=c))
    assert len(c.asked) == 2                                    # cached
    assert asyncio.run(R.facts("nothing here", client=c)) == []


def test_a_failing_lookup_says_so():
    R._cache.clear()

    class Down:
        async def get(self, url, headers=None):
            raise OSError("no network")
    assert asyncio.run(R.facts("https://github.com/a/b", client=Down())) == [
        "a/b: couldn't be looked up (OSError)"]


def test_the_judge_reads_them_as_facts():
    p = J.prompt({"id": "r", "human": "alice", "bible": {"version": 1, "text": "1. ASK: x"},
                  "context": {"facts": {"machines": [], "shared_vms": [],
                                        "github": ["a/b: 12 stars, ARCHIVED"]}}})
    assert "GitHub repositories the request names (GitHub's own data, looked up now):\n" \
           "    a/b: 12 stars, ARCHIVED" in p
