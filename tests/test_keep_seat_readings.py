"""A seat's Claude limits come from its agents that are up. With all of them off, its last
readings are kept (with their own as-of times, marked as such) instead of the seat showing
nothing; a window that has reset since is dropped."""
import datetime as dt

from agentic_lab.secretary.status import keep_readings

NOW = dt.datetime(2026, 11, 30, 23, 0, tzinfo=dt.timezone.utc)
WEEK = {"utilization": 0.4, "status": "allowed", "observed_at": "2026-11-30T20:00:00+00:00",
        "resets_at": "2026-12-03T00:00:00+00:00", "from": "mgr-forrest"}
FIVE_H = {"utilization": 0.9, "status": "allowed", "observed_at": "2026-11-30T17:00:00+00:00",
          "resets_at": "2026-11-30T21:00:00+00:00", "from": "mgr-forrest"}


def snap(limits):
    return {"accounts": {"forrest": {"name": "Forrest", "agents": [], "limits": limits}}}


def test_the_last_readings_are_kept_while_the_seats_agents_are_off():
    s = keep_readings(snap({}), snap({"seven_day": WEEK, "five_hour": FIVE_H}), now=NOW)
    lim = s["accounts"]["forrest"]["limits"]
    assert lim["seven_day"] == {**WEEK, "kept": True}       # its own as-of time, marked
    assert "five_hour" not in lim                           # reset at 21:00: says nothing


def test_a_fresh_reading_wins_and_nothing_is_kept_without_one():
    fresh = {**WEEK, "utilization": 0.5, "observed_at": "2026-11-30T22:59:00+00:00"}
    s = keep_readings(snap({"seven_day": fresh}), snap({"seven_day": WEEK}), now=NOW)
    assert s["accounts"]["forrest"]["limits"]["seven_day"] == fresh
    assert keep_readings(snap({}), None, now=NOW)["accounts"]["forrest"]["limits"] == {}


def test_a_kept_reading_carries_on_until_its_window_resets():
    s1 = keep_readings(snap({}), snap({"seven_day": WEEK}), now=NOW)
    s2 = keep_readings(snap({}), s1, now=NOW + dt.timedelta(hours=5))
    assert s2["accounts"]["forrest"]["limits"]["seven_day"]["kept"]
    s3 = keep_readings(snap({}), s2, now=dt.datetime(2026, 12, 3, 1, tzinfo=dt.timezone.utc))
    assert s3["accounts"]["forrest"]["limits"] == {}


def test_the_dashboard_says_it_is_a_last_reading():
    from agentic_lab.secretary import web
    html = web._meter("seven_day", {**WEEK, "kept": True})
    assert "last reading: no agent on this seat is running now" in html
    assert "last reading" not in web._meter("seven_day", WEEK)


def test_check_now_asks_running_agents_first_and_gives_up_fast_on_stopped_ones():
    import asyncio
    from pathlib import Path
    from agentic_lab import registry
    from agentic_lab.secretary import status as S
    lab = registry.load(Path(__file__).parent.parent / "examples" / "minimal" / "lab.yaml")
    asked = []

    class Workers:
        def known(self):
            return ["worker-a", "worker-b"]

        async def call(self, w, tool, args=None, retries=1, connect_timeout=None):
            asked.append((w, connect_timeout))
            if w == "worker-a":
                raise RuntimeError("no answer")
            return {}
    # worker-b is the one up: asked first, and the stopped worker-a never at all
    got = asyncio.run(S.check_seat(lab, "alice", Workers(), {}, up=["worker-b"]))
    assert got == "worker-b" and asked == [("worker-b", S.CONNECT_S)]
    asked.clear()           # nothing known up: lab.yaml order, a stopped machine skipped fast
    assert asyncio.run(S.check_seat(lab, "alice", Workers(), {})) == "worker-b"
    assert asked == [("worker-a", S.CONNECT_S), ("worker-b", S.CONNECT_S)]
