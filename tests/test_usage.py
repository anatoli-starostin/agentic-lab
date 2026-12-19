"""Seat usage: the probe's header parsing, when it probes, keeping a measured percentage,
the per-account merge and the web UI's "check now"."""
import asyncio
import datetime as dt

from starlette.testclient import TestClient

from agentic_lab.secretary import web
from agentic_lab.worker import usage as U

NOW = dt.datetime(2026, 10, 17, 12, 0, tzinfo=dt.timezone.utc)
RESET = int((NOW + dt.timedelta(hours=3)).timestamp())
HEADERS = {"anthropic-ratelimit-unified-5h-utilization": "0.12",
           "anthropic-ratelimit-unified-5h-reset": str(RESET),
           "anthropic-ratelimit-unified-5h-status": "allowed",
           "anthropic-ratelimit-unified-7d-utilization": "0.07",
           "anthropic-ratelimit-unified-7d-reset": str(RESET + 86400),
           "Anthropic-Ratelimit-Unified-7d-Status": "allowed"}


def test_parse_headers():
    r = U.parse_headers(HEADERS)
    assert r["five_hour"]["utilization"] == 0.12 and r["five_hour"]["status"] == "allowed"
    assert r["seven_day"]["utilization"] == 0.07 and r["seven_day"]["status"] == "allowed"
    assert r["five_hour"]["resets_at"].startswith("2026-10-17T15:00")
    assert U.parse_headers({"content-type": "application/json"}) == {}


def test_should_probe(tmp_path):
    log = U.UsageLog(str(tmp_path / "usage.json"))
    assert not log.should_probe(NOW)                    # nothing known: never opens a window
    log.run("t1", {"m": {"inputTokens": 5}})            # the agent worked: a window is open
    assert log.should_probe()
    log.probed(U.parse_headers(HEADERS))
    assert not log.should_probe()                       # just probed
    later = dt.datetime.now(dt.timezone.utc) + U.PROBE_EVERY + dt.timedelta(seconds=1)
    data = log.load()
    data["limits"]["five_hour"]["resets_at"] = (later + dt.timedelta(hours=1)).isoformat()
    log._save(data)
    assert log.should_probe(later)                      # window still open: keep reading
    data["limits"]["five_hour"]["resets_at"] = (later - dt.timedelta(minutes=1)).isoformat()
    log._save(data)
    assert not log.should_probe(later)                  # window over, agent idle: stop


def test_status_only_event_keeps_the_percentage(tmp_path):
    log = U.UsageLog(str(tmp_path / "usage.json"))
    log.probed(U.parse_headers(HEADERS))
    log.rate_limit({"status": "allowed", "rate_limit_type": "five_hour", "resets_at": RESET})
    lim = log.load()["limits"]["five_hour"]
    assert lim["utilization"] == 0.12 and lim["utilization_at"]
    log.rate_limit({"status": "allowed", "rate_limit_type": "five_hour",
                    "resets_at": RESET + 18000})        # a new window: the old % is gone
    assert log.load()["limits"]["five_hour"]["utilization"] is None


def test_probe_loop(tmp_path, monkeypatch):
    log = U.UsageLog(str(tmp_path / "usage.json"))
    log.run("t1", {"m": {"inputTokens": 5}})
    seen = []
    monkeypatch.setattr(U, "probe", lambda seat: seen.append(seat) or U.parse_headers(HEADERS))

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(U.probe_loop(log, "seat", stop, every=0.01))
        await asyncio.sleep(0.1)
        stop.set()
        await task
    asyncio.run(go())
    assert seen == ["seat"]                             # once, then not before PROBE_EVERY
    assert log.load()["limits"]["five_hour"]["source"] == "probe"


def state(limits, checks=None):
    return {"lab": "t", "at": NOW.isoformat(), "checks": checks or {},
            "agents": {"mgr-a": {"name": "Flash", "role": "manager"}},
            "accounts": {"ana": {"name": "Ana", "agents": ["mgr-a"], "limits": limits,
                                 "tokens_today": {}}}}


def test_web_check_now():
    calls = []

    async def check(human):
        calls.append(human)
    lim = {"five_hour": {"status": "allowed", "utilization": 0.12, "from": "mgr-a",
                         "observed_at": NOW.isoformat()}}
    s = state(lim, {"ana": {"at": NOW.isoformat(), "error": "check failed: boom"}})
    async def viewer(ip):
        return "ana"
    client = TestClient(web.app(lambda: s, viewer=viewer, check_usage=check,
                                may_check=lambda m, h: m == h))
    page = client.get("/").text
    assert "12% used" in page and "/usage/check/ana" in page and "check failed: boom" in page
    r = client.post("/usage/check/ana", follow_redirects=False)
    assert r.status_code == 303 and calls == ["ana"]


def test_a_resumed_sessions_totals_count_once(tmp_path):
    """ResultMessage.model_usage is the session's running total, and a resumed session
    starts from all its earlier turns (seen live: a manager's 44M tokens a day shown as
    13,000M). Measured with Claude Code 2.1.301: three turns, then two resumes."""
    log = U.UsageLog(str(tmp_path / "usage.json"))
    m = "claude-haiku-5-5"

    def turn(read, write, out=4):
        return {"input_tokens": 2, "output_tokens": out, "cache_read_input_tokens": read,
                "cache_creation_input_tokens": write}

    def totals(n, read, write):
        return {m: {"inputTokens": 2 * n, "outputTokens": 4 * n,
                    "cacheReadInputTokens": read, "cacheCreationInputTokens": write}}
    log.run("conv:C1", totals(1, 11168, 9947), session="s1", turn=turn(11168, 9947))
    log.run("conv:C1", totals(2, 32282, 14853), session="s1", turn=turn(21114, 4906))
    log.run("conv:C1", totals(3, 58301, 14888), session="s1", turn=turn(26019, 35))
    got = log.load()["tasks"]["conv:C1"][m]
    assert got == {"inputTokens": 6, "outputTokens": 12, "cacheReadInputTokens": 58301,
                   "cacheCreationInputTokens": 14888}                # once, not 1+2+3 turns
    # resumed before its totals were kept (just after an upgrade): the turn's own
    log.run("conv:C2", totals(9, 900000, 50000), session="s2", turn=turn(30000, 100))
    assert log.load()["tasks"]["conv:C2"][m]["cacheReadInputTokens"] == 30000
    # totals lower than before: a session that started over
    log.run("conv:C2", totals(1, 5000, 10), session="s2", turn=turn(5000, 10))
    assert log.load()["tasks"]["conv:C2"][m]["cacheReadInputTokens"] == 35000
    # a subagent's model: its growth too
    two = totals(4, 60000, 15000)
    two["claude-sonnet-5-5"] = {"inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": 3,
                                "cacheCreationInputTokens": 4}
    log.run("conv:C1", two, session="s1", turn=turn(1699, 112))
    t = log.load()["tasks"]["conv:C1"]
    assert t[m]["cacheReadInputTokens"] == 60000 and t["claude-sonnet-5-5"]["outputTokens"] == 2
