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
