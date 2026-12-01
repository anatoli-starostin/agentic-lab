"""An approval request shows (and offers as grants) only what the command being retried was
refused, not refusals from earlier, unrelated commands of the session: a Hugging Face
download's request listed releases.astral.sh from a uv run minutes before."""
import asyncio
from types import SimpleNamespace

from claude_agent_sdk import ToolResultBlock, UserMessage

from agentic_lab.manager import brain as B


def refused(host):
    return (f"Exit code 56\n<sandbox_violations>\ndeny network-outbound {host}:443 "
            "(host is not on the allow list)\n</sandbox_violations>")


class Client:
    def __init__(self, options):
        self.options = options

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        for i, text in enumerate((refused("releases.astral.sh"), "ok",
                                  refused("huggingface.co"))):
            yield UserMessage(content=[ToolResultBlock(tool_use_id=f"t{i}", content=text)])


def test_only_the_latest_commands_refusals_are_kept_for_its_retry():
    br = B.Brain("Flash", "lab", "/tmp", lambda grants: {}, turn_budget_s=5)
    br.client_factory = Client
    conv = SimpleNamespace(key="c", session_id=None)
    ctx = SimpleNamespace(conv=conv, requester="alice", guest=False, owner_name="Alice",
                          guest_name="Alice", state=SimpleNamespace(save=lambda: None))
    asyncio.run(br.turn(ctx, "download the shards"))
    _, kept = br._recent_violations["c"]
    assert kept == ["deny network-outbound huggingface.co:443 (host is not on the allow list)"]
