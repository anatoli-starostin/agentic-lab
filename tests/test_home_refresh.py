"""Slack shows a Home tab as last pushed, until the next push (when the member opens the
tab). So its times are moments Slack renders itself ("today at 00:41", in the viewer's
time zone), never "3 min ago", which would stay "3 min ago" for as long as it's shown."""
from agentic_lab.secretary import home


def test_moments_are_rendered_by_slack_with_a_utc_fallback():
    assert home.when("2026-12-01T00:41:00+00:00") == \
        "<!date^1796085660^{date_short_pretty} at {time}|2026-12-01 00:41 UTC>"
    assert home.when(None) == "?"


def test_the_page_has_no_relative_times():
    state = {"lab": "lab", "at": "2026-12-01T00:41:00+00:00", "agents": {
        "w": {"role": "worker", "name": "w", "up": True, "queue": {},
              "recent": [{"id": "t", "state": "done", "instruction": "x", "requester": "a",
                          "created": "2026-12-01T00:00:00+00:00",
                          "finished": "2026-12-01T00:30:00+00:00"}]}},
        "accounts": {"a": {"name": "A", "agents": ["w"], "tokens_today": {}, "limits": {
            "seven_day": {"utilization": 0.1, "status": "allowed",
                          "observed_at": "2026-12-01T00:40:00+00:00",
                          "resets_at": "2099-12-01T00:00:00+00:00", "from": "w"}}}},
        "approvals": {}}
    text = str(home.view(state, "a", "http://x/"))
    assert " ago" not in text and "resets in" not in text
    assert "updated <!date^" in text and "as of <!date^" in text and "resets <!date^" in text
    assert "switch tabs" in text
