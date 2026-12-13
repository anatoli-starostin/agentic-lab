"""A manager's permission bible (#133): the exact rules by which it may decide its member's
approval requests itself, and when it must ask them.

Plain text, strict format: numbered clauses, in order, each one of

    1. ALLOW (<scope>): <what, exactly>
    2. DENY: <what>
    3. ASK: <what: the member decides these, even if another clause would allow them>

`<scope>` (ALLOW only): the most an approval under it may give: `once` (this one action),
`task` (for the rest of the task), `<N> h` (N hours, 1 to 720) or `always`. A clause may add
`, tell me` (`ALLOW (task, tell me): ...`): its approvals are told to the member at once, and
`auto` (`ALLOW (task, auto): ...`, `DENY (auto): ...`): it applies only while the member's
requests are in auto mode (not waiting for them: e.g. they're asleep; the broker checks it,
not the judge).
A clause may go on over the following lines, indented. Lines starting with `#` are notes,
not rules. An empty bible: no rules, the member decides everything (as without one).

The broker keeps each bible, versioned (broker/bibles.py); a new version takes effect only
when the member approves it.
"""
import difflib
import re

MAX_CHARS = 8000
MAX_HOURS = 720
EFFECTS = ("ALLOW", "DENY", "ASK")

_HEAD = re.compile(r"^(\d+)\.\s+(ALLOW|DENY|ASK)\b\s*(?:\(([^)]*)\))?\s*:\s*(.*)$")
_HOURS = re.compile(r"^(\d+)\s*h$")


class BibleError(ValueError):
    pass


def _scope(raw, n):
    s = raw.strip().lower()
    if s in ("once", "task", "always"):
        return s
    m = _HOURS.match(s)
    if m and 1 <= int(m.group(1)) <= MAX_HOURS:
        return f"{int(m.group(1))} h"
    raise BibleError(f"clause {n}: scope must be once, task, <N> h (1 to {MAX_HOURS}) or "
                     f"always, not {raw.strip()!r}")


def parse(text):
    """[{"n", "effect", "scope", "tell", "auto", "text"}] in order; BibleError if it isn't
    one."""
    text = (text or "").replace("\r\n", "\n").strip("\n")
    if len(text) > MAX_CHARS:
        raise BibleError(f"too long: {len(text)} characters, at most {MAX_CHARS}")
    clauses = []
    for i, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _HEAD.match(line)
        if m:
            n, effect, paren, body = int(m.group(1)), m.group(2), m.group(3), m.group(4)
            if n != len(clauses) + 1:
                raise BibleError(f"line {i}: clause {n} out of order (expected "
                                 f"{len(clauses) + 1})")
            scope, tell, auto = None, False, False
            if paren is not None:
                parts = [p.strip() for p in paren.split(",")]
                tell = "tell me" in [p.lower() for p in parts]
                auto = "auto" in [p.lower() for p in parts]
                rest = [p for p in parts if p.lower() not in ("tell me", "auto")]
                if effect == "ALLOW":
                    if len(rest) != 1:
                        raise BibleError(f"clause {n}: ALLOW needs one scope, e.g. "
                                         "ALLOW (task): ...")
                    scope = _scope(rest[0], n)
                elif rest:
                    raise BibleError(f"clause {n}: only ALLOW takes a scope")
            elif effect == "ALLOW":
                raise BibleError(f"clause {n}: ALLOW needs a scope, e.g. ALLOW (once): ...")
            if not body.strip():
                raise BibleError(f"clause {n}: say what it covers")
            clauses.append({"n": n, "effect": effect, "scope": scope, "tell": tell,
                            "auto": auto, "text": body.strip()})
        elif line[:1] in (" ", "\t") and clauses:
            clauses[-1]["text"] += " " + line.strip()
        else:
            raise BibleError(f"line {i} isn't a clause (\"<n>. ALLOW (<scope>): ...\", "
                             "\"<n>. DENY: ...\" or \"<n>. ASK: ...\"), an indented "
                             f"continuation or a # note: {line.strip()[:80]!r}")
    return clauses


def _hours(scope):
    return int(scope.split()[0]) if scope.endswith(" h") else None


def within(asked, allowed):
    """The scope an approval gets: `asked` if the clause's `allowed` scope covers it, else
    the clause's own (never more than the clause allows)."""
    try:
        asked = _scope(asked, 0)
    except BibleError:
        asked = "once"
    if allowed == "always" or asked == "once" or asked == allowed:
        return asked
    if _hours(asked) and _hours(allowed) and _hours(asked) <= _hours(allowed):
        return asked
    return allowed


def normalize(text):
    """The text as kept: checked, trailing spaces and blank edges removed."""
    parse(text)
    return "\n".join(line.rstrip() for line in (text or "").replace("\r\n", "\n")
                     .strip("\n").split("\n"))


def diff(old, new):
    """The change from `old` to `new`, line by line (`- ` removed, `+ ` added)."""
    lines = list(difflib.unified_diff((old or "").split("\n"), (new or "").split("\n"),
                                      "now", "proposed", lineterm="", n=1))
    return "\n".join(lines[2:]) if lines else "(no change)"


EXAMPLE = """\
1. ALLOW (always): network access to pypi.org and files.pythonhosted.org (installing
   Python packages).
2. ALLOW (task): long runs (start_run) on my H100 worker for a task I asked for.
3. DENY: anything that writes outside the agent's own working folder.
4. ASK: anything involving W&B projects other than my team's."""
