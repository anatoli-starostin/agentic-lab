"""The lab's web UI (DESIGN.md §9): monitoring only, on the tailnet.

One page, rendered on the server from the secretary's latest snapshot, refreshing itself.
Every reading shows when it was taken and which agent reported it. No external assets.

    GET /                 the page          } as the viewer may see them (visibility.py, #62):
    GET /state.json       the snapshot      } admins all; members the lab, not others' work;
                                            } anyone else machines, states and counts
    GET /logs/{agent}     an agent's event log, for whoever may see it (log_access): admins
                          all; a member their dedicated agents' logs, and their own
                          entries of shared agents (recognised by `tailscale whois`),
                          under "Right now": what it's doing (render_now)
    GET /logs/{agent}?live=1   the same for the last hour, refreshing every few seconds
    GET /approvals        the approvals history: every request of the viewer's agents (admins:
                          everyone's), decided by them, under their permission bible, in auto
                          mode or by a timeout; ?days=, ?kind=, ?member= (admins)
    POST /approvals/revoke/{rid}   the viewer takes back what one of their requests granted
"""
import asyncio
import base64
import datetime as dt
import hashlib
import html

from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

REFRESH_S = 20
CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--muted:#6b7280;--line:#e3e6eb;--ok:#1f8a4c;
--warn:#b7791f;--bad:#c53030;--bar:#3b82f6;--barbg:#e5e7eb;
--meter:#2a78d6;--good:#0ca30c;--warning:#b7791f;--critical:#d03b3b;
--hover:#f1f3f6;--c1:#2a78d6;--c2:#eb6834;--c3:#1baf7a;--c4:#eda100;--c5:#e87ba4;--c6:#008300}
@media (prefers-color-scheme:dark){:root{--bg:#12151b;--card:#1a1f27;--fg:#e6e9ef;
--muted:#9aa3b2;--line:#2a313c;--ok:#48bb78;--warn:#ecc94b;--bad:#fc8181;--bar:#60a5fa;
--barbg:#2a313c;--meter:#3987e5;--warning:#fab219;
--hover:#202631;--c1:#3987e5;--c2:#d95926;--c3:#199e70;--c4:#c98500;--c5:#d55181;--c6:#008300}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif}
header{padding:18px 24px;border-bottom:1px solid var(--line);display:flex;
justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:8px}
h1{font-size:18px;margin:0}h2{font-size:15px;margin:0 0 10px}
main{padding:20px 24px;display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(360px,1fr))}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px}
.muted{color:var(--muted)}.small{font-size:12px}.ok{color:var(--ok)}.warn{color:var(--warn)}
.bad{color:var(--bad)}table{width:100%;border-collapse:collapse}
td,th{text-align:left;padding:5px 6px;border-top:1px solid var(--line);vertical-align:top}
th{font-weight:600;color:var(--muted);font-size:12px;border-top:none}
.bar{height:8px;background:var(--barbg);border-radius:4px;overflow:hidden;margin:4px 0}
.bar>i{display:block;height:100%;background:var(--bar)}
a{color:inherit}h3{font-size:14px;margin:14px 0 6px}.account+.account{border-top:1px solid var(--line);
margin-top:14px;padding-top:6px}.mblock{margin:12px 0}.mhead{display:flex;
justify-content:space-between;gap:8px}.meter{height:10px;background:var(--barbg);
border-radius:5px;overflow:hidden;margin:6px 0 4px}.meter>i{display:block;height:100%;
border-radius:5px}.mfoot{font-size:13px}.mstatus{margin:6px 0 2px}.mstatus.good{color:var(--good)}
.mstatus.warning,.warning{color:var(--warning)}.mstatus.critical,.critical{color:var(--critical)}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;flex:none}
.tbar{display:flex;gap:2px;height:14px;margin:6px 0 8px}.tbar>i{display:block;height:100%}
.tbar>i:first-child{border-top-left-radius:4px;border-bottom-left-radius:4px}
.tbar>i:last-child{border-top-right-radius:4px;border-bottom-right-radius:4px}
.lrow{display:flex;align-items:baseline;gap:8px;margin:3px 0;flex-wrap:wrap}
.lname{min-width:120px}
a{color:inherit}.pill{display:inline-block;padding:1px 8px;border-radius:999px;border:1px solid var(--line);
font-size:12px}code{font-size:12px;word-break:break-all}
.ahead{display:flex;justify-content:space-between;align-items:center;gap:8px}
.ahead h3{margin-bottom:0}.check{margin:14px 0 0}.check button{font:12px system-ui,sans-serif;
padding:3px 10px;border-radius:6px;border:1px solid var(--line);background:var(--card);
color:var(--fg);cursor:pointer}.check button:hover{border-color:var(--meter)}
section.wide{grid-column:1/-1}
main.dash{display:block;max-width:1560px;margin:0 auto;padding:16px 24px 32px}
header .hbtn{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
header .hbtn button{font:12px system-ui,sans-serif;padding:4px 10px;border-radius:6px;
border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}
header .hbtn button:hover{border-color:var(--meter)}
.jsonly{display:none!important}.js .jsonly{display:inline-block!important}
.glance{display:grid;gap:10px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
margin-bottom:16px}
.tile{display:flex;flex-direction:column;gap:2px;padding:10px 12px;background:var(--card);
border:1px solid var(--line);border-radius:10px;text-decoration:none;min-width:0}
.tile:hover{border-color:var(--meter)}
.tile .tl{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.tile .tv{font-size:20px;font-weight:650;line-height:1.2}
.tile .ts{font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;
text-overflow:ellipsis}
.cols{display:grid;gap:16px;grid-template-columns:minmax(0,1.7fr) minmax(0,1fr);
align-items:start}
.col{display:flex;flex-direction:column;gap:16px;min-width:0}
details.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
min-width:0}
details.card>summary,details.sub>summary{display:flex;align-items:baseline;gap:6px 10px;
flex-wrap:wrap;cursor:pointer;list-style:none}
details.card>summary::-webkit-details-marker,details.sub>summary::-webkit-details-marker{
display:none}
details.card>summary{padding:14px 16px;border-radius:12px}
details.card>summary:hover,details.sub>summary:hover{background:var(--hover)}
details.card[open]>summary{border-bottom:1px solid var(--line);border-radius:12px 12px 0 0}
details.card>summary h2{margin:0;font-size:15px}
details.card>.cbody{padding:12px 16px 16px;overflow-x:auto}
.chev{flex:none;width:0;height:0;border:5px solid transparent;border-left:7px solid
var(--muted);border-right:0;transition:transform .15s;align-self:center}
details[open]>summary>.chev{transform:rotate(90deg)}
.csum{color:var(--muted);font-size:13px;min-width:0}.csum b{color:var(--fg)}
.csum b.ok{color:var(--ok)}.csum b.warn,.csum .warn{color:var(--warn)}
.csum b.bad,.csum .bad{color:var(--bad)}
details.sub{border-top:1px solid var(--line)}details.sub:first-child{border-top:none}
details.sub>summary{padding:9px 4px;border-radius:6px}
details.sub>summary h3{margin:0;font-size:14px}details.sub>summary h3 a{text-decoration:none}
details.sub>summary h3 a:hover{text-decoration:underline}
details.sub>.cbody{padding:2px 4px 12px 17px}
details.sub.inner{border-top:none;margin-top:6px}details.sub.inner>summary{padding:4px}
.csum .lead{color:var(--fg)}details[open]>summary .lead{display:none}
.mini{display:inline-block;width:46px;height:7px;border-radius:4px;background:var(--barbg);
overflow:hidden;vertical-align:middle}.mini>i{display:block;height:100%}
.mini.wide{width:100%;height:5px;margin:3px 0 1px}
.lim{white-space:nowrap;margin-right:6px}
.offline{padding:8px 4px;border-top:1px solid var(--line)}
.offline .pill{margin-right:6px}.quiet{padding:8px 4px;border-top:1px solid var(--line)}
@media (max-width:1100px){.cols{grid-template-columns:1fr}}
@media (max-width:600px){main.dash{padding:12px 16px 24px}
.glance{grid-template-columns:repeat(2,minmax(0,1fr))}details.card>summary{padding:12px}
details.card>.cbody{padding:10px 12px 12px}details.sub>.cbody{padding-left:8px}}
.machines td:first-child{width:22%}.machines td:nth-child(2){width:18%}
.agent+.agent{margin-top:6px;padding-top:6px;border-top:1px dashed var(--line)}
.check.inline{display:inline;margin:0 0 0 4px}
.tasks td.what{width:62%}.tasks .tid{font-size:11px;word-break:normal}
.tasks details summary{cursor:pointer;list-style:none}.tasks details summary::-webkit-details-marker{display:none}
.tasks details summary .more{color:var(--meter);font-size:12px;white-space:nowrap}
.tasks details[open] summary .more{display:none}
.tasks .full{white-space:pre-wrap;word-break:break-word;margin:6px 0 2px;font-size:13px}
.tasks .st{white-space:nowrap}.tasks .detail{font-size:12px;color:var(--muted);margin-top:2px;
word-break:break-word}
@media (max-width:420px){main{padding:12px;grid-template-columns:1fr}header{padding:14px 16px}
.tasks td.what{width:auto}}
"""

LIMIT_NAMES = {"five_hour": "5-hour window", "seven_day": "weekly", "seven_day_opus":
               "weekly (Opus)", "seven_day_sonnet": "weekly (Sonnet)", "overage": "overage"}
STATE_CLASS = {"done": "ok", "running": "", "queued": "muted", "awaiting_approval": "warn",
               "waiting": "",
               "failed": "bad", "cancelled": "muted"}


def e(x):
    return html.escape("" if x is None else str(x))


def ago(iso, now=None):
    """'3 min ago' for an ISO timestamp."""
    if not iso:
        return "never"
    try:
        t = dt.datetime.fromisoformat(iso)
    except ValueError:
        return iso
    now = now or dt.datetime.now(dt.timezone.utc)
    s = int((now - t).total_seconds())
    if s < 90:
        return f"{max(s, 0)} s ago"
    if s < 5400:
        return f"{s // 60} min ago"
    if s < 172800:
        return f"{s // 3600} h ago"
    return f"{s // 86400} days ago"


WINDOWS = [("five_hour", "Current session", "5-hour window"),
           ("seven_day", "Weekly", "all models"),
           ("seven_day_opus", "Weekly", "Opus"),
           ("seven_day_sonnet", "Weekly", "Sonnet")]
STATUS = {"allowed": ("✓", "Within limit", "good"),
          "allowed_warning": ("⚠", "Close to the limit", "warning"),
          "rejected": ("⛔", "Limit reached", "critical")}


def resets_in(iso, now=None):
    """'2 h 52 min' until an ISO time."""
    if not iso:
        return None
    try:
        t = dt.datetime.fromisoformat(iso)
    except ValueError:
        return None
    s = int((t - (now or dt.datetime.now(dt.timezone.utc))).total_seconds())
    if s <= 0:
        return "now"
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d} d {h} h" if d else (f"{h} h {m} min" if h else f"{m} min")


def human(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else (f"{n / 1e3:.0f}k" if n >= 1e3 else str(n))


def _meter(kind, lim):
    title, sub = next(((t, s) for k, t, s in WINDOWS if k == kind), (kind, ""))
    icon, word, role = STATUS.get(lim.get("status"), ("", lim.get("status") or "", "good"))
    util = lim.get("utilization")
    left = resets_in(lim.get("resets_at"))
    head = (f"<div class='mhead'><span><b>{e(title)}</b> <span class='muted small'>{e(sub)}"
            f"</span></span><span class='small'>{f'resets in {e(left)}' if left else ''}</span></div>")
    if util is None:
        # only the status came with this reading: no percentage to draw
        body = (f"<div class='mstatus {role}'>{icon} {e(word)} "
                f"<span class='muted small'>(no percentage reported)</span></div>")
    else:
        pct = max(0, min(100, round(100 * util)))
        fill = "var(--meter)" if role == "good" else f"var(--{role})"
        body = (f"<div class='meter' role='meter' aria-valuenow='{pct}' aria-valuemin='0' "
                f"aria-valuemax='100' title='{pct}% used'><i style='width:{pct}%;background:{fill}'>"
                f"</i></div><div class='mfoot'><b>{pct}% used</b>"
                + (f" <span class='{role}'>{icon} {e(word)}</span>" if role != "good" else "")
                + "</div>")
    seen = (f"<div class='muted small'>as of "
            f"{e(ago(lim.get('utilization_at') or lim.get('observed_at')))}, "
            f"from {e(lim.get('from'))}"
            + (" (last reading: no agent on this seat is running now)" if lim.get("kept")
               else "") + "</div>")
    return f"<div class='mblock'>{head}{body}{seen}</div>"


SLOTS = 6     # categorical slots; beyond that, agents fold into "other"


def _tokens(state, acc):
    """Today's tokens of the whole account, one bar split by agent: a share of the seat's
    use, not of its limit. An agent's colour follows its place in lab.yaml, never its rank."""
    rows = acc["tokens_today"]
    if not rows:
        return "<p class='muted small'>No tokens used today.</p>"
    norm = {a: (v if isinstance(v, dict) else {"new": v, "cached": 0}) for a, v in rows.items()}
    order = [a for a in acc["agents"] if a in norm] + [a for a in norm if a not in acc["agents"]]
    slots, other = order[:SLOTS], order[SLOTS:]
    parts = [(a, norm[a], f"var(--c{k + 1})") for k, a in enumerate(slots)]
    if other:
        parts.append(("other", {"new": sum(norm[a]["new"] for a in other),
                                "cached": sum(norm[a]["cached"] for a in other)}, "var(--muted)"))
    total = sum(v["new"] + v["cached"] for _, v, _ in parts) or 1
    segs, legend = [], []
    for aid, v, color in parts:
        n = v["new"] + v["cached"]
        if not n:
            continue
        name = state["agents"].get(aid, {}).get("name", aid)
        pct = 100 * n / total
        tip = f"{name}: {n:,} tokens ({v['new']:,} new, {v['cached']:,} cache reads)"
        segs.append(f"<i style='width:{pct:.2f}%;background:{color}' title='{e(tip)}'></i>")
        legend.append(f"<div class='lrow' title='{e(tip)}'><i class='sw' style='background:"
                      f"{color}'></i><span class='lname'>{e(name)}</span><b>{human(n)}</b>"
                      f"<span class='muted small'>{pct:.0f}% · {human(v['new'])} new, "
                      f"{human(v['cached'])} cache reads</span></div>")
    return (f"<h3>Tokens today <span class='muted small'>{human(total)} on this account, "
            f"by agent</span></h3><div class='tbar'>{''.join(segs)}</div>"
            f"<div class='tlegend small'>{''.join(legend)}</div>"
            f"<div class='muted small'>Cache reads are re-reads of context: cheap, and they "
            f"inflate totals.</div>")


def _limit_pct(lim):
    u = (lim or {}).get("utilization")
    return None if u is None else max(0, min(100, round(100 * u)))


def _account_line(acc):
    """The seat's limits, small: a mini meter for each window ("session 11% · weekly 9%")."""
    bits = []
    for kind, title, sub in WINDOWS:
        lim = acc["limits"].get(kind)
        pct = _limit_pct(lim)
        if pct is None:
            continue
        role = STATUS.get(lim.get("status"), ("", "", "good"))[2]
        level = {"good": "ok", "warning": "warn", "critical": "bad"}.get(role, "ok")
        if role == "good" and pct >= 90:
            level = "warn"
        name = "session" if kind == "five_hour" else (
            "weekly" if kind == "seven_day" else f"weekly {sub}")
        bits.append(f"<span class='lim'>{_mini(pct, level)} {e(name)} <b>{pct}%</b></span>")
    return " ".join(bits) or "<span class='muted'>no reading</span>"


def _accounts(state):
    """Claude usage, one fold per seat: folded, its windows as mini meters; open, the full
    meters, the Check now button and today's tokens by agent."""
    cards, quiet, top = [], [], []
    for hid, acc in state["accounts"].items():
        if not acc["limits"] and not any((acc.get("tokens_today") or {}).values()):
            quiet.append((hid, acc))        # nothing to show: one line below
            continue
        agents = ", ".join(e(state["agents"][a]["name"]) for a in acc["agents"]
                           if a in state["agents"]) or "—"
        order = [k for k, _, _ in WINDOWS]
        meters = [_meter(k, acc["limits"][k]) for k in sorted(
            acc["limits"], key=lambda k: order.index(k) if k in order else 99)]
        if not meters:
            meters = ["<p class='muted small'>No limit readings yet: they arrive while an "
                      "agent on this seat is running, or press <i>Check now</i>.</p>"]
        check = (f"<form method='post' action='/usage/check/{e(hid)}' class='check'>"
                 f"<button title='Ask an agent on this seat to read its limits now (one tiny "
                 f"request; may start a 5-hour window if none is open)'>Check now</button>"
                 f"</form>") if acc["agents"] else ""
        note = state.get("checks", {}).get(hid)
        note = (f"<div class='small {'bad' if note.get('error') else 'muted'}'>"
                f"{e(note.get('error') or 'checked ' + ago(note.get('at')))}</div>") if note else ""
        pcts = [(p, k) for k, lim in acc["limits"].items() if (p := _limit_pct(lim)) is not None]
        if pcts:
            p, k = max(pcts)
            top.append((p, acc["name"], "session" if k == "five_hour" else "weekly"))
        cards.append(_fold(
            f"acct-{hid}", f"<h3>{e(acc['name'])}</h3>", _account_line(acc),
            f"<div class='ahead'><div class='muted small'>seat used by: {agents}</div>{check}"
            f"</div>{note}{''.join(meters)}{_tokens(state, acc)}", open_=False, cls="sub"))
    if quiet:
        cards.append("<div class='muted small quiet'>No readings yet for "
                     + ", ".join(
                         f"{e(acc['name'])}"
                         + (f" <form method='post' action='/usage/check/{e(hid)}' class='check "
                            f"inline'><button>Check now</button></form>" if acc["agents"] else "")
                         for hid, acc in quiet)
                     + ": they arrive while an agent on the seat runs.</div>")
    top.sort(reverse=True)
    summary = (" · ".join(f"{e(n)} {e(w)} <b>{p}%</b>" for p, n, w in top[:3])
               if top else "no readings yet")
    tile = _tile("usage", "Claude usage", f"{top[0][0]}%" if top else "—",
                 f"highest: {top[0][1]}, {top[0][2]}" if top else "no readings yet",
                 _level(top[0][0], 75, 90) if top else "muted")
    return _fold("usage", "<h2>Claude usage</h2>", summary, "".join(cards)), tile


def _gpu_line(a):
    """'NVIDIA H100 80GB HBM3: 87% · 61/80 GB · 2 processes', one part per GPU."""
    if not a.get("gpus"):
        return a.get("gpu") or "none"
    parts = [f"{g['name']}: {g.get('util')}% · {round((g.get('mem_used_mb') or 0) / 1024)}/"
             f"{round((g.get('mem_total_mb') or 0) / 1024)} GB" for g in a["gpus"]]
    n = len(a.get("gpu_processes") or [])
    return "; ".join(parts) + (f" · {n} process{'es' if n > 1 else ''}" if n else "")


ACTIVE = ("running", "awaiting_approval", "waiting", "queued")


def _first_line(text, n=110):
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line if len(line) <= n else line[:n - 1] + "…"


def _gpu_short(a):
    """'GPU 87%' (the busiest of its GPUs), or ''."""
    us = [g.get("util") for g in a.get("gpus") or [] if g.get("util") is not None]
    return f"GPU {max(us)}%" if us else ""


def _task_table(tasks, empty="no tasks yet"):
    rows = "".join(_task_row(t) for t in tasks)
    return (f"<table class='tasks'><tr><th>Task</th><th>State</th><th>For</th></tr>"
            f"{rows or f'<tr><td class=muted colspan=3>{empty}</td></tr>'}</table>")


def _worker(aid, a):
    """One worker, folded to its status and the task it's on; open: its long runs, GPUs,
    its unfinished tasks, and its finished ones (folded again)."""
    q = a.get("queue") or {}
    busy = q.get("running", 0) + q.get("awaiting_approval", 0) + q.get("waiting", 0)
    why = ", ".join(f"{q[k]} {k.replace('_', ' ')}" for k in ACTIVE if q.get(k))
    pill = (f"<span class='pill warn'>busy</span>" if busy else
            "<span class='pill ok'>idle</span>")
    recent = a.get("recent") or []
    active = [t for t in recent if t.get("state") in ACTIVE]
    done = [t for t in recent if t.get("state") not in ACTIVE]
    lead = next((t for s in ("running", "awaiting_approval", "waiting", "queued")
                 for t in active if t.get("state") == s), None)
    bits = [pill]
    if lead is not None:
        text = _first_line(lead.get("instruction")) or "(details hidden)"
        bits.append(f"<span class='lead'>{e(text)}</span> "
                    f"<span class='{STATE_CLASS.get(lead.get('state'), '')} small'>"
                    f"{e(_when(lead))}</span>")
        if len(active) > 1:
            bits.append(f"<span class='muted small'>+{len(active) - 1} more ({e(why)})</span>")
    elif done:
        bits.append(f"<span class='muted small'>last task {e(_when(done[0]))}</span>")
    if _gpu_short(a):
        bits.append(f"<span class='muted small'>{e(_gpu_short(a))}</span>")
    body = ("".join(f"<div class='small warn'>kept awake by {e(h['user'])}"
                    f"{' (' + e(h['note']) + ')' if h.get('note') else ''} "
                    f"(~/.lab-keep-awake): never stopped while it's there</div>"
                    for h in a.get("keep_awake") or []) +
            "".join(f"<div class='small'>long run <code>{e(r.get('id'))}</code> "
                    f"{e(r.get('name'))} for task <code>{e(r.get('task'))}</code>, "
                    f"since {e(ago(r.get('started')) if r.get('started') else '…')}</div>"
                    for r in a.get("runs") or []) +
            f"<div class='small muted'>GPU: {e(_gpu_line(a))} · disk free "
            f"{e(a.get('disk_free_gb'))} GB · <a href='/logs/{e(aid)}'>log</a></div>"
            + (_task_table(active) if active else "")
            + (_fold(f"done-{aid}", f"<span class='small'>{len(done)} finished "
                     f"task{'s' if len(done) != 1 else ''}</span>", "", _task_table(done),
                     open_=False, cls="sub inner") if done else "")
            + ("" if recent else "<p class='muted small'>no tasks yet</p>"))
    title = f"<h3><a href='/logs/{e(aid)}'>{e(a['name'])}</a></h3>"
    return _fold(f"w-{aid}", title, " ".join(bits), body, open_=bool(active), cls="sub"), busy


def _workers(state):
    """Workers, busy first; the ones not running in a few lines at the end."""
    from .pool import switched_out
    hidden = switched_out(state)
    on, off, counts = [], {}, {}
    for aid, a in state["agents"].items():
        if a.get("role") != "worker" or aid in hidden:
            continue
        if not a.get("up"):
            st = _st(a)
            word = st["word"] if st["word"] != "—" else "down"
            off.setdefault((word, st.get("hint") or a.get("error") or "", st.get("level")),
                           []).append((aid, a["name"]))
            continue
        for k, n in (a.get("queue") or {}).items():
            counts[k] = counts.get(k, 0) + (n or 0)
        html_, busy = _worker(aid, a)
        on.append((not busy, len(on), html_))
    rows = [h for _, _, h in sorted(on)]
    for (word, hint, level), names in off.items():
        links = ", ".join(f"<a href='/logs/{e(aid)}'>{e(n)}</a>" for aid, n in names)
        rows.append(f"<div class='offline'><span class='pill {e(level or 'bad')}'>{e(word)}"
                    f"</span> {links}" + (f"<div class='muted small'>{e(hint)}</div>"
                                          if hint else "") + "</div>")
    n_busy = sum(1 for idle, _, _ in on if not idle)
    n_off = sum(len(v) for v in off.values())
    tasks = ", ".join(f"{counts[k]} {k.replace('_', ' ')}" for k in ACTIVE if counts.get(k))
    summary = (f"<b>{n_busy}</b> busy · {len(on) - n_busy} idle"
               + (f" · {n_off} not running" if n_off else "")
               + (f" · tasks: {e(tasks)}" if tasks else ""))
    tile = _tile("workers", "Workers", f"{n_busy} busy",
                 f"of {len(on)} up" + (f" · {counts.get('running', 0)} running" if on else ""),
                 "warn" if counts.get("awaiting_approval") else "")
    return _fold("workers", "<h2>Workers</h2>", summary,
                 "".join(rows) or "<p class=muted>no workers</p>"), tile


SHORT = 140         # a task's instruction before "more": the whole of it is one click away


def _clock(iso):
    """'16:03 UTC' (today) or 'Oct 26 16:03 UTC'."""
    import datetime as dt
    try:
        t = dt.datetime.fromisoformat(iso).astimezone(dt.timezone.utc)
    except (TypeError, ValueError):
        return ""
    today = dt.datetime.now(dt.timezone.utc).date()
    return f"{t:%H:%M} UTC" if t.date() == today else f"{t:%b %d %H:%M} UTC"


def _for(iso):
    """'14 min' for how long since `iso`."""
    return ago(iso).replace(" ago", "") if iso else "…"


def _when(t):
    """What a task's state means for it right now, in words."""
    st, w = t.get("state"), t.get("waiting") or {}
    if st == "running":
        return f"running for {_for(t['started'])}" if t.get("started") else "running"
    if st == "awaiting_approval":
        return "waiting for a human's approval (Slack)"
    if st == "waiting":
        bits = [f"waiting since {ago(w['since'])}" if w.get("since") else "waiting for its runs"]
        if w.get("wake_at"):
            bits.append(f"check-in {_clock(w['wake_at'])}")
        if w.get("runs"):
            bits.append("runs " + ", ".join(w["runs"]))
        return "; ".join(bits)
    if st == "queued":
        return f"queued {ago(t.get('created'))}"
    if st in ("done", "failed", "cancelled"):
        return f"{st} {ago(t.get('finished'))}" if t.get("finished") else st
    return st or ""


def _task_row(t):
    """One task: what it is (all of it on a click), what its state means now, and who for.
    The id is small: it's for logs and `lab debug`, not for reading."""
    text = (t.get("instruction") or "").strip()
    first, rest = text[:SHORT], text[SHORT:]
    what = (f"<details><summary>{e(first)}{'… <span class=more>more</span>' if rest else ''}"
            f"</summary><div class='full'>{e(text)}</div></details>" if rest else e(first)) \
        if text else "<span class='muted'>(details hidden)</span>"
    extra = ""
    if t.get("state") == "waiting" and (t.get("waiting") or {}).get("note"):
        extra = f"<div class='detail'>{e(t['waiting']['note'])}</div>"
    elif t.get("state") == "failed" and t.get("error"):
        extra = f"<div class='detail bad'>{e(t['error'])}</div>"
    if t.get("last_progress") and t.get("state") in ("running", "awaiting_approval", "waiting"):
        extra += (f"<div class='detail'>latest: {e(t['last_progress'])}"
                  f"{' (' + e(ago(t['last_progress_at'])) + ')' if t.get('last_progress_at') else ''}"
                  "</div>")
    return (f"<tr><td class='what'>{what}<div class='muted tid'><code>{e(t.get('id'))}</code>"
            f"</div></td>"
            f"<td><span class='st {STATE_CLASS.get(t.get('state'), '')}'>{e(t.get('state'))}"
            f"</span><div class='detail'>{e(_when(t))}</div>{extra}</td>"
            f"<td>{e(t.get('requester'))}<div class='muted small'>via {e(t.get('manager'))}"
            f"</div></td></tr>")


def timeout_text(t, tz=None):
    """A member's approval timeout in words, the same in Slack and on this page: the value,
    where it comes from, and an override's end in the member's own time zone (`tz`, a
    tzinfo or a zone name) and UTC. `t`: the broker's {timeout_s, by, until}."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    s = (t or {}).get("timeout_s")
    value = f"{s // 60} minutes" if s else "none"
    if not (t or {}).get("by"):
        return f"{value} (lab.yaml)"
    until = ""
    if t.get("until"):
        utc = dt.datetime.fromisoformat(t["until"]).astimezone(dt.timezone.utc)
        try:
            zone = ZoneInfo(tz) if isinstance(tz, str) else tz
        except (ValueError, KeyError, OSError):
            zone = None
        if zone is None:
            until = f", until {utc:%Y-%m-%d %H:%M} UTC; their Slack time zone isn't known"
        else:
            local = utc.astimezone(zone)
            until = f", until {local:%Y-%m-%d %H:%M} {local.tzname()} ({utc:%H:%M} UTC)"
    return f"{value} (set by {t['by']}{until})"


def _timeouts(state):
    """Members' approval timeouts (#77): how long their requests wait before a timeout."""
    ts = (state.get("approvals") or {}).get("timeouts")
    if not ts:
        return ""
    rows = "".join(f"<tr><td>{e(h)}</td><td>{e(timeout_text(t, t.get('tz')))}</td></tr>"
                   for h, t in sorted(ts.items()))
    return _fold("ap-timeouts", "<h3>Approval timeouts</h3>", "", (
        "<table><tr><th>Member</th><th>Waits, then a timeout (denied)</th></tr>" + rows
        + "</table>"), open_=False, cls="sub")


def _approvals(state):
    ap = state.get("approvals") or {}
    if ap.get("error"):
        return (_fold("approvals", "<h2>Approvals</h2>", "<span class='muted'>unavailable"
                      "</span>", f"<p class='muted'>{e(ap['error'])}</p>"),
                _tile("approvals", "Approvals", "—", "unavailable", "muted"))
    pending = ap.get("pending") or []
    pend = "".join(f"<tr><td>{e(r['agent'])}</td><td><code>{e(r['detail'][:120])}</code></td>"
                   f"<td>{e(r['human'])}</td><td class='muted small'>until "
                   f"{e(r['expires'][11:16]) + ' UTC' if r.get('expires') else 'no timeout'}</td></tr>"
                   for r in pending)
    groups = _grouped(ap.get("grants") or {})
    grants = "".join(
        f"<tr><td>{e(agent)}</td><td>{e(kind)} <b>{e(value)}</b>"
        + (f" <span class='muted small'>×{len(gs)}</span>" if len(gs) > 1 else "")
        + f"</td><td>{e(', '.join(sorted({g.get('granted_by') or '?' for g in gs})))}</td>"
        + ("<td class='muted small'>always (revocable)</td></tr>" if any(
            g.get("always") for g in gs) else
           f"<td class='muted small'>until {e(_clock(max(g['expires'] for g in gs)))}</td></tr>")
        for (agent, kind, value), gs in groups)
    summary = ((f"<b class='warn'>{len(pending)} waiting for a human</b>" if pending
                else "nothing pending") + f" · {len(groups)} active grant"
               + ("s" if len(groups) != 1 else ""))
    body = ("<div class='ahead'><h3>Pending</h3><a class='small' href='/approvals'>history →"
            "</a></div><table><tr><th>Agent</th><th>Asks</th><th>Who decides</th><th></th>"
            "</tr>" + (pend or "<tr><td class=muted colspan=4>nothing pending</td></tr>")
            + "</table>"
            + _fold("ap-grants", f"<h3>Active grants</h3>", f"{len(groups)}",
                    "<table><tr><th>Agent</th><th>Grant</th><th>Given by</th><th></th></tr>"
                    + (grants or "<tr><td class=muted colspan=4>none</td></tr>") + "</table>",
                    open_=False, cls="sub")
            + _timeouts(state) + _bibles(state))
    tile = _tile("approvals", "Approvals", f"{len(pending)} pending",
                 f"{len(groups)} active grant{'s' if len(groups) != 1 else ''}",
                 "warn" if pending else "")
    return _fold("approvals", "<h2>Approvals</h2>", summary, body), tile


def _bibles(state):
    """Managers' permission bibles (#133): the member's own, or every one for admins."""
    bs = (state.get("approvals") or {}).get("bibles") or {}
    rows = "".join(
        f"<tr><td>{e(m)}</td><td>{e(h)}</td><td>v{e(b.get('version'))}</td>"
        f"<td class='muted small'>approved by {e(b.get('approved_by'))} "
        f"{e(_clock(b['at'])) if b.get('at') else ''}</td></tr>"
        f"<tr><td colspan=4><details><summary class='small'>the rules</summary>"
        f"<pre class='small'>{e(b.get('text') or '')}</pre></details></td></tr>"
        for m, d in sorted(bs.items()) for h, b in sorted(d.items()))
    if not rows:
        return ""
    n = sum(len(d) for d in bs.values())
    return _fold("ap-bibles", "<h3>Permission bibles</h3>", f"{n}", (
        "<table><tr><th>Manager</th><th>Member</th><th>Version</th><th></th></tr>" + rows
        + "</table>"), open_=False, cls="sub")


def _grouped(grants):
    """Grants as ((agent, kind, value), [grants]) sorted by agent and value: the same grant
    given several times is one row."""
    out = {}
    for agent, gs in grants.items():
        for g in gs:
            out.setdefault((agent, g.get("kind"), g.get("value")), []).append(g)
    return sorted(out.items(), key=lambda kv: (kv[0][0], str(kv[0][1]), str(kv[0][2])))


def _machines(state):
    """Every machine with what runs on it: its power and idle policy, and each agent there
    with its status (one status for all views, secretary/overview.py)."""
    hosts, agents = state.get("hosts") or {}, state.get("agents") or {}
    names = list(dict.fromkeys(list(hosts) + [a.get("host") for a in agents.values()
                                             if a.get("host")]))
    homeless = [aid for aid, a in agents.items() if not a.get("host")]
    if not names and not homeless:
        return "", None
    from .pool import switched_out
    rows, hidden = [], switched_out(state)
    words, stale, bad = {}, 0, []
    for h in names:
        v = hosts.get(h) or {}
        st = _st(v)
        words[st["word"]] = words.get(st["word"], 0) + 1
        stale += 1 if v.get("stale") else 0
        if st.get("level") == "bad":
            bad.append(h)
        policy = (f"idle stop {v['idle_stop_min']} min" if v.get("idle_stop_min")
                  else "no idle stop")
        if v.get("idle_since"):
            policy += f" · idle since {ago(v['idle_since'])}"
        here = "".join(_agent_line(aid, a) for aid, a in agents.items()
                       if a.get("host") == h and aid not in hidden)
        out_n = sum(1 for aid, a in agents.items() if a.get("host") == h and aid in hidden)
        if out_n:               # a shared VM: the other members' workers, switched out
            whose = "member's worker" if out_n == 1 else "members' workers"
            here += (f"<div class='muted small'>{out_n} other {whose} here, switched out "
                     "(see Shared VMs)</div>")
        rows.append(
            f"<tr><td><b>{e(h)}</b><div class='muted small'>{e(policy)}</div>"
            + (f"<div class='small {'bad' if v['stale'].get('gave_up') else 'warn'}'>"
               f"{e(stale_text(v['stale']))}</div>" if v.get("stale") else "")
            + f"</td><td><span class='{e(st['level'])}'>{e(st['word'])}</span>"
            + (f"<div class='muted small'>{e(st['hint'])}</div>" if st.get("hint") else "")
            + f"</td><td>{here or '<span class=muted>no agents</span>'}</td></tr>")
    if homeless:                # never left out: an agent whose machine isn't known
        rows.append("<tr><td class='muted'>(machine unknown)</td><td></td><td>"
                    + "".join(_agent_line(aid, agents[aid]) for aid in homeless) + "</td></tr>")
    on = sum(n for w, n in words.items() if w in ("running", "always on"))
    summary = (" · ".join(f"{n} {e(w)}" for w, n in sorted(words.items(), key=lambda x: -x[1]))
               + (f" · <span class='warn'>{stale} behind on deploys</span>" if stale else "")
               + (f" · <b class='bad'>⚠ {e(', '.join(bad))}</b>" if bad else ""))
    tile = _tile("machines", "Machines", f"{on} on", f"of {len(names)}"
                 + (f" · {len(bad)} with a problem" if bad else ""), "bad" if bad else "")
    return _fold("machines", "<h2>Machines and agents</h2>", summary, (
        "<table class='machines'><tr><th>Machine</th><th>Power</th><th>Agents</th></tr>"
        + "".join(rows) + "</table>"), open_=False), tile


def _storage(state):
    """The lab's bucket against its quota (secretary/storage.py)."""
    v = state.get("storage")
    if not v:
        return "", None
    from . import storage as ST
    title = "<h2>Storage</h2>"
    if v.get("used") is None:
        return (_fold("storage", title, f"<span class='bad'>couldn't measure the bucket</span>",
                      f"<p class='bad small'>Couldn't measure it: {e(v.get('error'))}</p>"),
                _tile("storage", "Storage", "?", "couldn't measure", "bad"))
    pct = max(0, min(100, round(v["pct"])))
    fill = {"ok": "var(--meter)", "warn": "var(--warning)", "bad": "var(--critical)"}[v["level"]]
    head, _ = ST.line(v)
    split = "".join(f"<div class='lrow'><span class='lname'>{e(x['name'])}</span>"
                    f"<b>{e(ST.tb(x['bytes']))}</b></div>" for x in v["by"])
    body = (f"<div class='muted small'>bucket {e(v['bucket'])} against its quota</div>"
            f"<div class='meter' role='meter' aria-valuenow='{pct}' aria-valuemin='0' "
            f"aria-valuemax='100' title='{pct}% of the quota'><i style='width:{pct}%;"
            f"background:{fill}'></i></div><div class='mfoot'><b class='{v['level']}'>"
            f"{v['pct']:.0f}% used</b> · {e(head)}</div>"
            + (f"<div class='small' style='margin-top:8px'>{split}</div>" if split else "")
            + f"<div class='muted small'>measured {e(ago(v.get('at')))}"
            + (f", {v['objects']:,} objects" if v.get("objects") else "")
            + (f" · the latest try failed: {e(v['error'])}" if v.get("error") else "")
            + "</div>")
    summary = f"{_mini(v['pct'], v['level'])} <b class='{v['level']}'>{pct}%</b> · {e(head)}"
    return (_fold("storage", title, summary, body),
            _tile("storage", "Storage", f"{pct}%", head, v["level"], meter=v["pct"]))


def _disks(state):
    """Each machine's disk (its latest scan, while it's up): how full, and whose files fill
    it; then each member's total over the machines (secretary/disks.py)."""
    from . import disks as DK
    rows = state.get("disks") or []
    if not rows:
        return "", None
    pct = state.get("disk_alert_pct") or DK.DEFAULT_PCT
    out = []
    for r in rows:
        level = "bad" if r["pct"] >= pct else "warn" if r["pct"] >= pct - DK.STEP else "ok"
        split = ", ".join(f"{e(x['name'])} {e(DK.gb(x['bytes']))}" for x in r["by"])
        if r.get("unmeasured"):
            split += (f" <span class='muted'>(not measured: "
                      f"{e(', '.join(r['unmeasured']))})</span>")
        out.append(f"<tr><td><b>{e(r['host'])}</b><div class='muted small'>measured "
                   f"{e(ago(r['at']))}</div></td><td>{_mini(r['pct'], level)} "
                   f"<span class='{level}'>{r['pct']:.0f}%</span><div class='muted small'>"
                   f"{e(DK.gb(r['used']))} of {e(DK.gb(r['total']))}</div></td>"
                   f"<td class='small'>{split}</td></tr>")
    ms = state.get("disk_members") or {}
    mrows = "".join(
        f"<tr><td><b>{e(m['name'])}</b></td><td>{e(DK.gb(m['bytes']))}</td>"
        f"<td class='small'>{e(', '.join(f'{h} {DK.gb(n)}' for h, n in m['hosts'].items()))}"
        "</td></tr>" for m in ms.values())
    full = [r for r in rows if r["pct"] >= pct]
    top = rows[0]
    level = "bad" if top["pct"] >= pct else "warn" if top["pct"] >= pct - DK.STEP else "ok"
    summary = (f"fullest {e(top['host'])} {_mini(top['pct'], level)} "
               f"<b class='{level}'>{top['pct']:.0f}%</b>"
               + (f" · <span class='bad'>{len(full)} at {pct}% or more</span>" if full else ""))
    body = (f"<div class='muted small'>machines that are on; at {pct}% or more it's "
            "announced</div><table class='machines'><tr><th>Machine</th><th>Full</th>"
            "<th>By member</th></tr>" + "".join(out) + "</table>"
            + (_fold("disk-members", "<h3>Disk use by member</h3>", "", (
                "<table><tr><th>Member</th><th>Total</th><th>Where</th></tr>" + mrows
                + "</table>"), open_=False, cls="sub") if mrows else ""))
    return (_fold("disks", "<h2>Disks</h2>", summary, body, open_=False),
            _tile("disks", "Fullest disk", f"{top['pct']:.0f}%", top["host"], level,
                  meter=top["pct"]))


def _pools(state):
    """The shared VMs (secretary/pool.py): each one's pool, power, and whose it is now."""
    rows = state.get("pools") or []
    if not rows:
        return "", None
    free = sum(1 for r in rows if not r.get("member"))
    out, whose_n = [], {}
    for r in rows:
        if r.get("member"):
            n = r.get("member_name") or r.get("member")
            whose_n[n] = whose_n.get(n, 0) + 1
        whose = (f"<b>{e(r.get('member_name') or r.get('member'))}</b>"
                 + (f" <span class='muted small'>since {e(ago(r['since']))}</span>"
                    if r.get("since") else "")
                 if r.get("member") else "<span class='ok'>free</span>")
        worker = (f"<a href='/logs/{e(r['worker'])}'>{e(r['worker'])}</a>" if r.get("worker")
                  else "<span class='muted'>—</span>")
        members = ", ".join(sorted(r.get("workers") or {}))
        out.append(f"<tr><td><b>{e(r.get('host'))}</b><div class='muted small'>pool "
                   f"{e(r.get('pool'))}</div></td><td>{e((r.get('power') or '').lower())}</td>"
                   f"<td>{whose}</td><td>{worker}</td>"
                   f"<td class='muted small'>{e(members)}</td></tr>")
    summary = (f"<b>{free} of {len(rows)} free</b>"
               + "".join(f" · {e(n)} {k}" for n, k in sorted(whose_n.items(),
                                                              key=lambda x: -x[1])))
    body = ("<div class='muted small'>members ask the secretary for one</div>"
            "<table class='machines'><tr><th>VM</th><th>Power</th><th>Whose</th>"
            "<th>Working</th><th>Workers there</th></tr>" + "".join(out) + "</table>")
    return (_fold("shared", "<h2>Shared VMs</h2>", summary, body),
            _tile("shared", "Shared VMs", f"{free} free", f"of {len(rows)}",
                  "warn" if not free else ""))


def _agent_line(aid, a):
    """One agent on its machine: name (its log), role and seat, status and why."""
    st = _st(a)
    from ..models import label
    who = " · ".join(x for x in (a.get("role"), f"seat {a['human']}" if a.get("human") else "",
                                 aid if a.get("name") and a.get("name") != aid else "",
                                 label(a.get("model"))) if x)
    why = " · ".join(x for x in (st.get("hint"), st.get("reason"),
                                 f"since {ago(st['since'])}" if st.get("since") else "") if x)
    q = a.get("queue") or {}
    queue = ", ".join(f"{q[k]} {k.replace('_', ' ')}" for k in
                      ("running", "awaiting_approval", "waiting", "queued") if q.get(k))
    return (f"<div class='agent'><b><a href='/logs/{e(aid)}'>{e(a.get('name') or aid)}</a></b> "
            f"<span class='muted small'>{e(who)}</span> "
            f"<span class='{e(st['level'])}'>{e(st['word'])}</span>"
            + (f"<div class='muted small'>{e(why)}</div>" if why else "")
            + (f"<div class='small'>tasks: {e(queue)}</div>" if queue else "")
            + "".join(f"<div class='small bad'>⚠ GitHub {e(n)}: {e(p)}</div>"
                      for n, p in (a.get("github") or {}).items())
            + "</div>")


def stale_text(s):
    """'stale: config 3 commits behind, framework older' for a host that missed deploys."""
    n = s.get("config_behind")
    parts = [f"config {n} commit{'s' if n != 1 else ''} behind" if n else
             "config differs" if n is None else "",
             "framework differs" if s.get("framework_differs") else ""]
    return ("stale: " + ", ".join(p for p in parts if p)
            + (" · catch-up gave up: deploy by hand" if s.get("gave_up") else "")
            + (f" · catch-up blocked: {s['blocked']}" if s.get("blocked") else ""))


def _st(x):
    """A host's or agent's one status (secretary/overview.py), or a neutral one."""
    return x.get("status") or {"word": "—", "level": "muted"}


def _fold(cid, title, summary, body, open_=True, cls="card"):
    """A block that folds: its title and summary line always show, the rest on a click.
    The viewer's choice is kept in their browser across refreshes (FOLD_JS); `open_` is
    how it starts until they choose."""
    return (f"<details class='{cls}' id='{e(cid)}' data-fold{' open' if open_ else ''}>"
            f"<summary><span class='chev' aria-hidden='true'></span>{title}"
            f"<span class='csum'>{summary}</span></summary><div class='cbody'>{body}</div>"
            "</details>")


def _mini(pct, level="ok"):
    """A small inline meter (a summary line's)."""
    fill = {"ok": "var(--meter)", "warn": "var(--warning)", "bad": "var(--critical)"}.get(
        level, "var(--muted)")
    w = max(0, min(100, round(pct or 0)))
    return (f"<span class='mini' title='{w}%'><i style='width:{w}%;background:{fill}'></i>"
            "</span>")


def _level(pct, warn, bad):
    return "bad" if pct >= bad else "warn" if pct >= warn else "ok"


def _tile(target, label, value, sub, level="", meter=None):
    """One figure of the glance row at the top; a click opens its block."""
    return (f"<a class='tile' href='#{e(target)}'><span class='tl'>{e(label)}</span>"
            f"<span class='tv {e(level)}'>{e(value)}</span>"
            + (_mini(meter, level or "ok").replace("class='mini'", "class='mini wide'")
               if meter is not None else "")
            + f"<span class='ts'>{e(sub)}</span></a>")


FOLD_JS = ("document.documentElement.classList.add('js');(function(){var K='lab-folds',s={};"
           "try{s=JSON.parse(localStorage.getItem(K)||'{}')||{}}catch(x){}"
           "function save(){try{localStorage.setItem(K,JSON.stringify(s))}catch(x){}}"
           "document.querySelectorAll('details[data-fold]').forEach(function(d){"
           "if(Object.prototype.hasOwnProperty.call(s,d.id))d.open=!!s[d.id];"
           "d.addEventListener('toggle',function(){s[d.id]=d.open;save()})});"
           "document.querySelectorAll('a.tile').forEach(function(a){a.addEventListener("
           "'click',function(){var d=document.getElementById(a.getAttribute('href').slice(1));"
           "if(d)d.open=true})});"
           "document.querySelectorAll('[data-folds]').forEach(function(b){b.addEventListener("
           "'click',function(){var o=b.getAttribute('data-folds')==='open';"
           "document.querySelectorAll('details.card').forEach(function(d){d.open=o})})})})();")
FOLD_HASH = "sha256-" + base64.b64encode(hashlib.sha256(FOLD_JS.encode()).digest()).decode()


def render(state):
    if state is None:
        body = "<main class='dash'><p class='muted'>Collecting the lab's state…</p></main>"
        title, when = "Agentic Lab", ""
    else:
        title = f"{state['lab']} · Agentic Lab"
        ap = state.get("applied") or {}
        when = f"updated {ago(state['at'])}" + (
            f" · config {str(ap.get('config_commit'))[:7]}"
            f"{' (UNREVIEWED)' if ap.get('unreviewed') else ''}"
            f" · framework {str(ap.get('framework_commit'))[:7]}" if ap.get("config_commit") else "")
        work, wt = _workers(state)
        approvals, at = _approvals(state)
        usage, ut = _accounts(state)
        machines, mt = _machines(state)
        pools, pt = _pools(state)
        disks, dt_ = _disks(state)
        storage, st = _storage(state)
        tiles = "".join(t for t in (wt, at, mt, pt, st, dt_, ut) if t)
        # the work and where it runs on the left; what waits for a human, usage, the bucket
        # on the right (one column on a narrow screen)
        body = (f"<main class='dash'><nav class='glance'>{tiles}</nav><div class='cols'>"
                f"<div class='col'>{work}{machines}{pools}{disks}</div>"
                f"<div class='col'>{approvals}{usage}{storage}</div></div></main>")
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{e(title)}</title>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<meta http-equiv='refresh' content='{REFRESH_S}'><style>{CSS}</style></head>"
            f"<body><header><div><h1>{e(title)}</h1><div class='muted small'>{e(when)} · "
            f"monitoring only; approvals happen in Slack</div></div><div class='hbtn'>"
            f"<a class='small' href='/approvals'>approvals history</a>"
            f"<button class='jsonly' data-folds='closed'>Fold all</button>"
            f"<button class='jsonly' data-folds='open'>Unfold all</button></div></header>"
            f"{body}<script>{FOLD_JS}</script></body></html>")


KIND_CLASS = {"message": "", "reply": "ok", "tool": "muted", "result": "muted",
              "approval": "warn", "task": "", "error": "bad"}
HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                      f"script-src '{FOLD_HASH}'",
           "Cache-Control": "no-store"}


def log_access(lab, member, agent):
    """What `member` may see of `agent`'s log: "all", "own" (only their own entries), or
    None. Admins: everything. A member: their dedicated agents' whole log (guest turns in
    their manager's conversations included); of shared agents and the secretary (whose logs
    hold other members' work), their own entries only."""
    if member is None or member not in lab.humans or agent not in lab.agents:
        return None
    if (lab.humans.get(member) or {}).get("admin"):
        return "all"
    a = lab.agents[agent]
    if a.get("role") in ("manager", "worker") and a.get("human") == member \
            and a.get("access", "dedicated") == "dedicated":
        return "all"
    if a.get("role") == "secretary" or a.get("access") == "shared":
        return "own"
    return None


def own_entries(events, member, task_ids=()):
    """A member's own entries of a shared log: their messages, and their tasks' events."""
    mine = set(task_ids)
    return [ev for ev in events if ev.get("member") == member or ev.get("task") in mine]


LIVE_REFRESH_S = 5
LIVE_HOURS = 1


def _secs(n):
    """'42 s', '3 min 5 s', '2 h 10 min' for a number of seconds."""
    n = int(n or 0)
    if n < 60:
        return f"{n} s"
    if n < 3600:
        return f"{n // 60} min {n % 60} s"
    return f"{n // 3600} h {n % 3600 // 60} min"


PRE = ("<pre style='margin:0;white-space:pre-wrap;font:12px/1.4 ui-monospace,monospace'>")


def render_now(now, error=None):
    """The 'right now' box of an agent's log page: its Claude turns (tools running and for
    how long, tokens), runs with their output's end, GPUs, the seat's limits, processes."""
    if error:
        return f"<section><h2>Right now</h2><p class='bad'>{e(error)}</p></section>"
    if now is None:
        return ""
    parts = []
    turns = now.get("turns") or []
    if not turns:
        parts.append("<p class='muted'>No Claude session working.</p>")
    for t in turns:
        who = t.get("task") or t.get("member") or ""
        head = (f"<p><b>Working for {e(_for(t.get('started_at')))}</b> "
                f"<span class='muted small'>{e(who)}{' (guest)' if t.get('guest') else ''} · "
                f"{e(t.get('tool_calls'))} tool calls · "
                f"{e(human(t.get('output_tokens') or 0))} tokens written"
                + (f" · context {e(human(t['context_tokens']))}" if t.get("context_tokens")
                   else "") + "</span></p>")
        tools = "".join(f"<li>running for <b>{e(_for(x.get('since')))}</b>: "
                        f"<code>{e(x.get('tool'))}</code></li>" for x in t.get("tools") or [])
        parts.append(head + (f"<ul>{tools}</ul>" if tools else
                             "<p class='muted small'>thinking or writing (no tool running)</p>")
                     + (f"<p class='small muted'>latest text:</p>{PRE}{e(t['text'])}</pre>"
                        if t.get("text") else ""))
    for r in now.get("runs") or []:
        parts.append(f"<p><b>Run {e(r.get('name'))}</b> <span class='muted small'>{e(r.get('id'))}"
                     f" · {e(r.get('state'))} · started {e(ago(r.get('started')))} · task "
                     f"{e(r.get('task'))}</span></p>{PRE}{e(r.get('log_tail') or '(no output yet)')}"
                     "</pre>")
    if now.get("gpus"):
        parts.append(f"<p class='small'>GPU: {e(_gpu_line(now))}</p>")
    limits = now.get("limits") or {}
    if limits:
        parts.append("<div class='small'>" + "".join(_meter(k, v) for k, v in limits.items()
                                                     if isinstance(v, dict)) + "</div>")
    procs = now.get("processes")
    if procs is not None:
        others = [p for p in procs if not p.get("service")]
        rows = "".join(f"<tr><td class='small'>{e(p['pid'])}"
                       f"{' (the service)' if p.get('service') else ''}</td><td class='small'>"
                       f"{e(_secs(p['seconds']))}</td><td class='small'>{e(p['cpu'])}%</td>"
                       f"<td class='small'>{e(p['mem_mb'])} MB</td><td>{PRE}{e(p['command'])}"
                       f"</pre></td></tr>" for p in procs)
        parts.append("<details><summary class='small'>Processes: "
                     + (f"{len(others)} besides the service" if others
                        else "only the service, nothing else running")
                     + "</summary><table>"
                     f"<tr><th>PID</th><th>For</th><th>CPU</th>"
                     f"<th>Memory</th><th>Command</th></tr>{rows}</table></details>")
    return "<section><h2>Right now</h2>" + "".join(parts) + "</section>"


def render_logs(state, agent, hours, events, error=None, scope="all", now=None,
                now_error=None, live=False):
    name = (state or {}).get("agents", {}).get(agent, {}).get("name", agent)
    picks = " · ".join(f"<a href='/logs/{e(agent)}?hours={h}'>{label}</a>"
                       for h, label in ((1, "1 h"), (24, "24 h"), (168, "7 days")))
    picks += (" · <b>live</b> (refreshes every " f"{LIVE_REFRESH_S} s)" if live else
              f" · <a href='/logs/{e(agent)}?live=1'>live</a>")
    rows = "".join(
        f"<tr><td class='muted small' style='white-space:nowrap'>{e(ev.get('at', '')[5:16].replace('T', ' '))}</td>"
        f"<td class='{KIND_CLASS.get(ev.get('kind'), '')} small'>{e(ev.get('kind'))}"
        f"{' ⚠' if ev.get('error') else ''}</td>"
        f"<td class='small muted'>{e(ev.get('task') or ev.get('member') or '')}</td>"
        f"<td>{PRE}{e(ev.get('text'))}</pre></td></tr>"
        for ev in reversed(events))
    body = (f"<main style='display:block'><p class='small'><a href='/'>← the lab</a> · {picks}</p>"
            + render_now(now, now_error)
            + f"<section><h2>{e(name)}: the last {e(hours)} h</h2>"
            + (f"<p class='bad'>{e(error)}</p>" if error else "") +
            f"<table><tr><th>When (UTC)</th><th>What</th><th>Task / member</th><th></th></tr>"
            f"{rows or '<tr><td class=muted colspan=4>nothing in this period</td></tr>'}</table>"
            f"</section></main>")
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{e(name)} · logs</title>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            + (f"<meta http-equiv='refresh' content='{LIVE_REFRESH_S}'>" if live else "") +
            f"<style>{CSS}</style></head><body><header><h1>{e(name)} · log</h1>"
            f"<span class='muted small'>{'all entries' if scope == 'all' else 'your entries only'}"
            f"</span></header>{body}</body></html>")


APPROVAL_KINDS = (("all", "all"), ("without", "without you (bible, auto mode)"),
                  ("member", "by you, or timed out"), ("waiting", "waiting"))


def approval_outcome(r):
    """(kind, icon, text) of a request for the approvals history: kind is "waiting",
    "without" (decided under the member's bible, or not run in auto mode) or "member"
    (theirs, a timeout or a withdrawal)."""
    d, j = r.get("decision") or {}, r.get("judge") or {}
    if r.get("state") == "pending":
        if j.get("state") == "waiting":
            return "waiting", "⏳", "being checked against their permission bible"
        return "waiting", "⏳", f"waiting for {r.get('human')} in Slack"
    act, by = d.get("action"), str(d.get("by") or "")
    b = d.get("bible") or {}
    if act == "auto":
        return ("without", "🤖", "not run: auto mode, and the bible didn't settle it"
                + (f" ({j['problem']})" if j.get("problem") else ""))
    if by.startswith("manager:"):
        verb = "denied" if act == "deny" else "approved"
        text = (f"{verb} by the permission bible, clause {b.get('clause')}"
                + (f" ({b.get('scope')})" if verb == "approved" and b.get("scope") else ""))
        return "without", "⛔" if act == "deny" else "✅", text
    words = {"once": "allowed once", "hour": "granted for 1 hour", "task":
             "granted for this task", "deny": "denied"}
    if act in words:
        return "member", "⛔" if act == "deny" else "✅", f"{words[act]} by {by or '?'}"
    if act == "timeout":
        return "member", "⌛", "not answered in time (denied)"
    return "member", "↩️", "withdrawn" + (f": {d['note']}" if d.get("note") else "")


def _grants_line(d):
    gs = d.get("grants") or []
    if not gs:
        return ""
    what = ", ".join(f"{g.get('kind')} {g.get('value')}" for g in gs)
    return (f"<div class='small muted'>granted: {e(what)}"
            + (" · <b>revoked</b>" if d.get("revoked") else
               f" · until {e(_clock(max(g.get('expires') or '' for g in gs)))}") + "</div>")


def render_approvals(reqs, viewer, everyone, days, kind="all", member=None, members=(),
                     error=None, note=None):
    """The approvals history page: one row per request, newest first, its outcome at a
    glance and the rest (the agent's reason, exactly what it asked, the clause and the
    judge's reason) folded; Revoke on the viewer's own grants."""
    rows = []
    shown = 0
    for r in reqs:
        k, icon, text = approval_outcome(r)
        if kind != "all" and k != kind:
            continue
        shown += 1
        d, j, ab = r.get("decision") or {}, r.get("judge") or {}, r.get("about") or {}
        a = j.get("answer") or {}
        b = d.get("bible") or {}
        what = ab.get("what") or (r.get("detail") or "")[:120]
        more = []
        for key, label_ in (("why", "Why (the agent's words)"), ("task", "Task"),
                            ("progress", "Latest progress")):
            if ab.get(key):
                more.append(f"<div class='small'><b>{label_}:</b> {e(ab[key])}</div>")
        if b.get("quote") or a.get("quote"):
            more.append(f"<div class='small'><b>Clause {e(b.get('clause') or a.get('clause'))}:"
                        f"</b> \u201c{e(b.get('quote') or a.get('quote'))}\u201d</div>")
        if b.get("reason") or a.get("reason") or j.get("reason"):
            more.append(f"<div class='small'><b>The judge:</b> "
                        f"{e(b.get('reason') or a.get('reason') or j.get('reason'))}</div>")
        if d.get("note") and not str(d.get("by") or "").startswith("manager:"):
            more.append(f"<div class='small'><b>Note:</b> {e(d['note'])}</div>")
        if r.get("context"):
            more.append(f"<div class='small'><b>Note from the manager:</b> {e(r['context'])}</div>")
        more.append(f"<div class='small'><b>Exactly what it asked to do:</b></div>{PRE}"
                    f"{e(r.get('detail'))}</pre>")
        revoke = ""
        if (viewer == r.get("human") and d.get("grants") and not d.get("revoked")):
            revoke = (f"<form class='check inline' method='post' action='/approvals/revoke/"
                      f"{e(r.get('id'))}'><button>Revoke</button></form>")
        cls = "bad" if icon == "⛔" else "warn" if k == "waiting" else ""
        rows.append(
            f"<tr><td class='muted small' style='white-space:nowrap'>"
            f"{e(str(r.get('created') or '')[5:16].replace('T', ' '))}</td>"
            f"<td class='small'>{e(r.get('agent'))}"
            + (f"<div class='muted tid'>{e(r.get('task_id'))}</div>" if r.get("task_id") else "")
            + (f"<div class='muted'>for {e(r.get('human'))}</div>" if everyone else "")
            + f"</td><td class='what'><details><summary>{e(what)} <span class='more'>details"
            f"</span></summary><div class='full'>{''.join(more)}</div></details></td>"
            f"<td class='st {cls}'>{icon} {e(text)}{_grants_line(d)}{revoke}</td></tr>")
    q = lambda **kw: "?" + "&".join(                                   # noqa: E731
        f"{k_}={v}" for k_, v in {"days": days, "kind": kind, "member": member or "",
                                  **kw}.items() if v not in ("", None))
    picks = " · ".join((f"<b>{lbl}</b>" if n == days else f"<a href='{q(days=n)}'>{lbl}</a>")
                       for n, lbl in ((1, "24 h"), (7, "7 days"), (30, "30 days")))
    kinds = " · ".join((f"<b>{e(lbl)}</b>" if k_ == kind else
                        f"<a href='{q(kind=k_)}'>{e(lbl)}</a>") for k_, lbl in APPROVAL_KINDS)
    who = ""
    if everyone and members:
        who = " · ".join([("<b>everyone</b>" if not member else f"<a href='{q(member='')}'>"
                           "everyone</a>")] +
                         [(f"<b>{e(m)}</b>" if m == member else f"<a href='{q(member=m)}'>"
                           f"{e(m)}</a>") for m in members])
        who = f"<p class='small'>Member: {who}</p>"
    body = (f"<main style='display:block'><p class='small'><a href='/'>← the lab</a> · {picks}"
            f"</p><p class='small'>Show: {kinds}</p>{who}"
            + (f"<p class='ok small'>{e(note)}</p>" if note else "")
            + f"<section class='tasks'><h2>Approvals: the last {e(days)} "
            f"{'day' if days == 1 else 'days'} ({shown})</h2>"
            + (f"<p class='bad'>{e(error)}</p>" if error else "")
            + "<table><tr><th>When (UTC)</th><th>Agent</th><th>Asked</th><th>Outcome</th></tr>"
            + ("".join(rows) or "<tr><td class=muted colspan=4>nothing in this period</td></tr>")
            + "</table><p class='small muted'>Revoking takes back what a request granted; the "
            "permission bible stays as it is (ask your manager to change it).</p>"
            "</section></main>")
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>Approvals history"
            f"</title><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<meta http-equiv='refresh' content='{REFRESH_S * 3}'><style>{CSS}</style></head>"
            f"<body><header><h1>Approvals history</h1><span class='muted small'>"
            f"{'everyone' if everyone else 'your agents'} · decided by you, by your "
            f"permission bible, in auto mode or by a timeout</span></header>{body}</body></html>")


def app(get_state, get_events=None, viewer=None, check_usage=None, access=None,
        may_check=None, shape=None, get_now=None, get_history=None, revoke=None,
        sees_all=None, members=()):
    """`get_events(agent, hours, member)` (async) -> events (only `member`'s own entries
    when given); `viewer(client_ip)` (async) -> the member behind that address, or None;
    `access(member, agent)` -> "all" | "own" | None (log_access); `check_usage(human)`
    (async): read that seat's limits now; `shape(state, member)`: the state as that viewer
    (None: anonymous) may see it; `get_now(agent, member)` (async): what it's doing right
    now (only `member`'s part when given)."""
    async def seen(request):
        state = get_state()
        if shape is None:
            return state
        member = await viewer(request.client.host) if viewer is not None else None
        return shape(state, member)

    async def check(request):
        """Read a seat's limits now: only for the member themselves (or an admin), whom
        the request's Tailscale identity names (#62); it spends a request on that seat."""
        human = request.path_params["human"]
        member = await viewer(request.client.host) if viewer is not None else None
        if may_check is None or not may_check(member, human):
            return HTMLResponse("<!doctype html><p>Only that member (or an admin) can check "
                                "their seat.</p>", status_code=403, headers=HEADERS)
        if check_usage is not None:
            await check_usage(human)
        return RedirectResponse("/", status_code=303)

    async def icon(request):
        """An agent's generated Slack app icon (or 'approvals'), to download and upload."""
        from ..icon import png
        agent = request.path_params["agent"]
        if agent in ("approvals", "broker"):
            name = "Lab Approvals"
        else:
            name = ((get_state() or {}).get("agents") or {}).get(agent, {}).get("name")
            if not name:
                return HTMLResponse("unknown agent", status_code=404, headers=HEADERS)
        return Response(png(name), media_type="image/png", headers={
            "Content-Disposition": f'attachment; filename="{agent}-icon.png"'})

    async def page(request):
        return HTMLResponse(render(await seen(request)), headers=HEADERS)

    async def state_json(request):
        return JSONResponse(await seen(request) or {}, headers=HEADERS)

    async def logs(request):
        agent = request.path_params["agent"]
        member = await viewer(request.client.host) if viewer is not None else None
        scope = access(member, agent) if access is not None and member else None
        if get_events is None or scope is None:
            return HTMLResponse("<!doctype html><p>You can see the logs of your own agents "
                                "(admins: every agent's). Your Tailscale login must be in "
                                "lab.yaml (tailscale_login).</p>",
                                status_code=403, headers=HEADERS)
        live = bool(request.query_params.get("live"))
        try:
            hours = min(max(float(request.query_params.get(
                "hours", LIVE_HOURS if live else 24)), 0.1), 336)
        except ValueError:
            hours = 24
        own = member if scope == "own" else None

        async def events_():
            try:
                return await get_events(agent, hours, own), None
            except Exception as ex:
                return [], f"couldn't fetch the log: {ex}"

        async def now_():
            if get_now is None:
                return None, None
            try:
                return await get_now(agent, own), None
            except Exception as ex:
                return None, f"couldn't ask it: {ex}"

        (events, error), (now, now_error) = await asyncio.gather(events_(), now_())
        return HTMLResponse(render_logs(get_state(), agent, hours, events, error, scope,
                                        now, now_error, live), headers=HEADERS)

    async def approvals(request):
        """The approvals history (#133 follow-up): a member their own requests, an admin
        everyone's; anyone else (an unknown device, an agent) nothing."""
        member = await viewer(request.client.host) if viewer is not None else None
        if member is None or get_history is None:
            return HTMLResponse("<!doctype html><p>The approvals history shows your own "
                                "requests (admins: everyone's). Your Tailscale login must be "
                                "in lab.yaml (tailscale_login).</p>",
                                status_code=403, headers=HEADERS)
        qp = request.query_params
        everyone = bool(sees_all and sees_all(member))
        try:
            days = int(qp.get("days", 7))
        except ValueError:
            days = 7
        days = min(max(days, 1), 90)
        kind = qp.get("kind") if qp.get("kind") in dict(APPROVAL_KINDS) else "all"
        who = (qp.get("member") or None) if everyone else member
        try:
            reqs, error = await get_history(who, days), None
        except Exception as ex:
            reqs, error = [], f"couldn't ask the broker: {ex}"
        note = {"revoked": "Revoked.", "notrevoked": "Not revoked: "
                + (qp.get("why") or "")}.get(qp.get("done") or "")
        return HTMLResponse(render_approvals(reqs, member, everyone, days, kind, who,
                                             list(members), error, note), headers=HEADERS)

    async def approvals_revoke(request):
        member = await viewer(request.client.host) if viewer is not None else None
        if member is None or revoke is None:
            return HTMLResponse("<!doctype html><p>Only the member it was for can revoke it."
                                "</p>", status_code=403, headers=HEADERS)
        from urllib.parse import quote
        try:
            await revoke(member, request.path_params["rid"])
            return RedirectResponse("/approvals?done=revoked", status_code=303)
        except Exception as ex:
            return RedirectResponse(f"/approvals?done=notrevoked&why={quote(str(ex)[:200])}",
                                    status_code=303)

    return Starlette(routes=[Route("/", page), Route("/state.json", state_json),
                             Route("/logs/{agent}", logs),
                             Route("/approvals", approvals),
                             Route("/approvals/revoke/{rid}", approvals_revoke,
                                   methods=["POST"]),
                             Route("/usage/check/{human}", check, methods=["POST"]),
                             Route("/icon/{agent}.png", icon)])
