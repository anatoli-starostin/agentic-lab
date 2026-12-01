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


def test_hosts_the_agent_can_already_reach_are_not_offered(tmp_path):
    from agentic_lab.broker import core as C
    allowed = ["storage.eu-north1.nebius.cloud", "github.com", "*.tailde93c4.ts.net"]
    b = C.Broker(tmp_path, {"alice": {"slack_user": "U", "timeout_s": 60}},
                 reachable=lambda agent: allowed)
    cmd = ("export AWS_ENDPOINT_URL_S3=https://storage.eu-north1.nebius.cloud; "
           "git clone https://github.com/a/b; curl https://huggingface.co/x "
           "http://box.tailde93c4.ts.net:8000/y")
    r = b.submit("worker-a", "alice", "Bash", {"command": cmd,
                                               "dangerouslyDisableSandbox": True},
                 task_id="t-1", violations=[refused("us.aws.cdn.hf.co")])
    assert [o["value"] for o in r.options] == ["us.aws.cdn.hf.co", "huggingface.co"]
    # granted for a while: not offered again either
    b._add_grants("worker-a", [{"kind": "domain", "value": "huggingface.co",
                                "expires": "2099-01-01T00:00:00+00:00"}])
    r = b.submit("worker-a", "alice", "Bash", {"command": cmd,
                                               "dangerouslyDisableSandbox": True},
                 task_id="t-1", violations=[refused("us.aws.cdn.hf.co")])
    assert [o["value"] for o in r.options] == ["us.aws.cdn.hf.co"]


def test_the_broker_service_knows_what_each_agent_reaches():
    from pathlib import Path
    from agentic_lab import registry
    lab = registry.load(Path(__file__).parent.parent / "examples" / "minimal" / "lab.yaml")
    net = lab.agent_settings("worker-a")["sandbox"]["network"]["allowedDomains"]
    assert "pypi.org" in net                   # what service.reachable() hands the broker
