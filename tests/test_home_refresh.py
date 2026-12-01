"""Every member's Home tab is published again right after the secretary starts and every
~5 min, whether or not they opened it since: a restart (a deploy) never leaves one stale."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

from agentic_lab import registry
from agentic_lab.secretary.service import HOME_REFRESH_ROUNDS, Secretary

EXAMPLE = Path(__file__).parent.parent / "examples" / "minimal" / "lab.yaml"


def test_every_member_with_slack_is_republished():
    lab = registry.load(EXAMPLE)
    lab.humans["bob"] = {"name": "Bob", "slack_user": "U-BOB"}
    lab.humans["nobody"] = {"name": "No Slack"}
    sec = Secretary.__new__(Secretary)
    sec.lab, sec.onboardings = lab, None
    sec.latest = {"state": {"lab": "x", "at": "2026-12-01T00:00:00+00:00", "agents": {},
                            "accounts": {}, "approvals": {}}}
    sec.dashboard_url = "http://x/"
    published = []

    async def views_publish(**kw):
        published.append(kw["user_id"])
    sec.slack = SimpleNamespace(web=SimpleNamespace(views_publish=views_publish))
    asyncio.run(sec.refresh_homes())
    assert sorted(published) == ["U-BOB", lab.humans["alice"]["slack_user"]]


def test_the_first_round_after_a_start_refreshes():
    # the collector counts rounds from 1 after its first: round 1 refreshes, then every 20
    due = [n for n in range(1, 50) if n % HOME_REFRESH_ROUNDS == 1]
    assert due == [1, 21, 41]
