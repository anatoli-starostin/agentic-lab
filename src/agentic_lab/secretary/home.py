"""The secretary's Home tab in Slack: the lab at a glance, for the person looking.

Slack's Home tab isn't a web page: the app publishes a view made of Slack's own blocks
(`views.publish`). So this is a Slack-native digest of the web UI, personalised (their
account's usage and their tasks first), with a button to the full dashboard.
"""
import datetime as dt

from ..models import label
from .web import LIMIT_NAMES, STATUS, WINDOWS, human, resets_in


def when(iso, fmt="{date_short_pretty} at {time}"):
    """A moment as Slack renders it, in the viewer's own time zone ("today at 00:41"):
    unlike "3 min ago", it stays true however long Slack keeps showing the page (it shows
    the last one pushed until the next). The fallback is UTC."""
    try:
        t = dt.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return "?"
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return f"<!date^{int(t.timestamp())}^{fmt}|{t.astimezone(dt.timezone.utc):%Y-%m-%d %H:%M} UTC>"

BAR = 10                    # characters in a text meter
MAX_TASKS = 4


def text_meter(fraction):
    full = round(max(0.0, min(1.0, fraction)) * BAR)
    return "▰" * full + "▱" * (BAR - full)


def _section(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}


def _context(text):
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text[:2900]}]}


def _usage(state, human_id):
    acc = (state.get("accounts") or {}).get(human_id)
    if not acc:
        return [_section("_No agents run on your Claude seat._")]
    lines = []
    order = [k for k, _, _ in WINDOWS]
    for kind in sorted(acc["limits"], key=lambda k: order.index(k) if k in order else 99):
        lim = acc["limits"][kind]
        title = next((f"{t} ({s})" for k, t, s in WINDOWS if k == kind), LIMIT_NAMES.get(kind, kind))
        icon, word, _ = STATUS.get(lim.get("status"), ("", lim.get("status") or "", ""))
        left = resets_in(lim.get("resets_at"))
        if lim.get("utilization") is None:
            value = f"{icon} {word}"
        else:
            pct = round(100 * lim["utilization"])
            value = f"`{text_meter(lim['utilization'])}` *{pct}%*" + (
                f" {icon} {word}" if lim.get("status") != "allowed" else "")
        lines.append(f"*{title}*  {value}"
                     + (f"  ·  resets {when(lim['resets_at'])}" if left else "")
                     + f"\n_as of {when(lim.get('utilization_at') or lim.get('observed_at'))}, "
                       f"from {lim.get('from')}_")
    if not lines:
        lines.append("_No limit readings yet: they arrive while one of your agents runs._")
    tokens = acc.get("tokens_today") or {}
    total = sum((v.get("new", 0) + v.get("cached", 0)) if isinstance(v, dict) else v
                for v in tokens.values())
    if total:
        parts = ", ".join(
            f"{state['agents'].get(a, {}).get('name', a)} {human((v.get('new', 0) + v.get('cached', 0)) if isinstance(v, dict) else v)}"
            for a, v in sorted(tokens.items(), key=lambda x: -((x[1].get('new', 0) + x[1].get('cached', 0)) if isinstance(x[1], dict) else x[1])))
        lines.append(f"*Tokens today*  {human(total)}  ({parts})")
    return [_section("\n\n".join(lines))]


ICON = {"ok": "🟢", "warn": "🟡", "bad": "🔴", "muted": "⚪"}


def _status_line(name, st):
    """An agent's or host's one status (secretary/overview.py), as the web UI says it."""
    st = st or {"word": "—", "level": "muted"}
    extra = [x for x in (st.get("hint"), st.get("reason"),
                         f"since {when(st['since'])}" if st.get("since") else "") if x]
    return f"{ICON.get(st.get('level'), '⚪')} *{name}*  {st.get('word')}" + (
        "  ·  " + "  ·  ".join(extra) if extra else "")


def _workers(state, human_id):
    from .pool import switched_out
    blocks, hidden = [], switched_out(state)
    for aid, a in (state.get("agents") or {}).items():
        if a.get("role") != "worker" or aid in hidden:
            continue
        if not a.get("up"):
            blocks.append(_section(_status_line(a["name"], a.get("status"))))
            continue
        q = a.get("queue") or {}
        busy = q.get("running", 0) + q.get("awaiting_approval", 0) + q.get("waiting", 0)
        head = f"{'🟡' if busy else '🟢'} *{a['name']}*  {'busy' if busy else 'idle'}"
        if q.get("queued"):
            head += f"  ·  {q['queued']} queued"
        if a.get("runs"):
            head += f"  ·  {len(a['runs'])} long run(s)"
        if label(a.get("model")):
            head += f"  ·  {label(a['model'])}"
        recent = sorted(a.get("recent") or [], key=lambda t: t.get("requester") != human_id)
        rows = [f"`{t['state']}`  {(t.get('instruction') or '')[:70]}"
                f"  _({t.get('requester')}, {when(t.get('finished') or t.get('created'))})_"
                for t in recent[:MAX_TASKS]]
        blocks.append(_section(head + ("\n" + "\n".join(rows) if rows else "")))
    return blocks or [_section("_No workers._")]


def _inert(text):
    """Agent-provided text in mrkdwn: no formatting, links or mentions from inside."""
    return ("‘" + text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("`", "ˋ").replace("*", "∗").replace("_", "＿").replace("~", "∼")
            .replace("\n", " ") + "’")


def _approvals(state, human_id):
    ap = state.get("approvals") or {}
    mine = [r for r in ap.get("pending") or [] if r.get("human") == human_id]
    if not mine:
        return [_context("No approvals waiting for you.")]
    rows = [f"• *{r['agent']}*: {_inert(r['detail'][:80])}"
            + (f" (until {r['expires'][11:16]} UTC)" if r.get("expires") else "")
            for r in mine]
    return [_section(f"*⏳ {len(mine)} waiting for you* (in your DM from the approvals app)\n"
                     + "\n".join(rows))]


def _managers(state, human_id):
    """Managers, the person's own first (#74): whether each is up, and where."""
    ms = sorted(((aid, a) for aid, a in (state.get("agents") or {}).items()
                 if a.get("role") == "manager"),
                key=lambda x: (x[1].get("human") != human_id, x[1].get("name") or x[0]))
    return [_section(_status_line(a.get("name") or aid, a.get("status"))
                     + (f"  ·  on {a['host']}" if a.get("host") else "")
                     + (f"  ·  {label(a.get('model'))}" if label(a.get("model")) else ""))
            for aid, a in ms]


def _machines(state):
    hosts = state.get("hosts") or {}
    rows = [_status_line(h, v.get("status")).replace("*", "", 2)
            + ("  ·  ⚠ stale (missed a deploy)" if v.get("stale") else "")
            for h, v in hosts.items()]
    return [_section("*Machines*\n" + "\n".join(rows))] if rows else []


def _disks(state, human_id):
    """Each machine's disk (while it's on): how full, and how much of it is the person's
    (secretary/disks.py); then their total."""
    from . import disks as DK
    rows = state.get("disks") or []
    if not rows:
        return []
    pct = state.get("disk_alert_pct") or DK.DEFAULT_PCT
    lines = []
    for r in rows:
        mine = next((x["bytes"] for x in r["by"] if x["who"] == human_id), 0)
        top = ", ".join(f"{x['name']} {DK.gb(x['bytes'])}" for x in r["by"][:3])
        lines.append(("⚠ " if r["pct"] >= pct else "")
                     + f"{r['host']}  ·  *{r['pct']:.0f}%* full ({DK.gb(r['used'])} of "
                     + f"{DK.gb(r['total'])})"
                     + (f"  ·  *yours {DK.gb(mine)}*" if mine else "")
                     + f"\n      _{top}_")
    me = (state.get("disk_members") or {}).get(human_id)
    total = f"\nYour files: *{DK.gb(me['bytes'])}* in all." if me else ""
    return [_section(f"*Disks* (machines that are on; {pct}% or more is announced)\n"
                     + "\n".join(lines) + total)]


def _shared_vms(state, human_id):
    """The shared VMs (secretary/pool.py): whose each is, the person's own marked."""
    rows = state.get("pools") or []
    if not rows:
        return []
    free = sum(1 for r in rows if not r.get("member"))
    lines = [f"{r.get('host')}  ·  {(r.get('power') or '').lower()}  ·  "
             + ("*yours*" if r.get("member") == human_id else
                (r.get("member_name") or r.get("member")) if r.get("member") else "free")
             for r in rows]
    return [_section(f"*Shared VMs* ({free} of {len(rows)} free; ask me for one)\n"
                     + "\n".join(lines))]


def _storage(state):
    """The lab's bucket against its quota (secretary/storage.py): one line, at the top."""
    v = state.get("storage")
    if not v:
        return []
    from . import storage as ST
    if v.get("used") is None:
        return [_section(f"*Storage* (bucket {v['bucket']})  ·  couldn't measure it: "
                         f"{v.get('error')}"), {"type": "divider"}]
    head, split = ST.line(v)
    mark = {"ok": "", "warn": " ⚠", "bad": " :rotating_light:"}[v["level"]]
    return [_section(f"*Storage* (bucket {v['bucket']})  `{text_meter(v['pct'] / 100)}` "
                     f"*{v['pct']:.0f}%* of the quota{mark}\n{head}"
                     + (f"  ·  _{split}_" if split else "")),
            _context(f"measured {when(v.get('at'))}"), {"type": "divider"}]


def view(state, human_id, dashboard_url, admin=False):
    """The Home tab for one person."""
    if not state:
        return {"type": "home", "blocks": [_section("Collecting the lab's state…")]}
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{state['lab']} · the lab"}},
        _context(f"updated {when(state.get('at'))} · switch tabs (Messages, then Home) for "
                 "a fresh page"),
        *_storage(state),
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Your Claude usage*"}},
        *_usage(state, human_id),
        {"type": "divider"},
        *([{"type": "section", "text": {"type": "mrkdwn", "text": "*Managers*"}}]
          + _managers(state, human_id) if _managers(state, human_id) else []),
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Workers*"}},
        *_workers(state, human_id),
        *_approvals(state, human_id),
        *([{"type": "divider"}] + _machines(state) if _machines(state) else []),
        *_disks(state, human_id),
        *_shared_vms(state, human_id),
        {"type": "divider"},
        {"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "Open the full dashboard"},
             "url": dashboard_url, "action_id": "open_dashboard"}]},
        _context("The dashboard opens on the lab's tailnet." +
                 (" As an admin you can open each agent's log there." if admin else "")),
    ]
    return {"type": "home", "blocks": blocks[:100]}
