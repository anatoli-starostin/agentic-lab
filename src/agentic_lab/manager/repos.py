"""GitHub repositories a request touches, as the lab's facts for its bible's judge (#133).

The judge has no tools and no network, so it can't tell a popular, maintained project from
a throwaway one. This looks each repository up on GitHub's API (code, not an agent: stars,
forks, archived, created, last push) so a clause can say e.g. "a GitHub repository with at
least 1,000 stars, not archived, pushed to in the past year". Public data only, no token;
answers are cached for an hour, and a repository that can't be looked up says so.
"""
import asyncio
import re
import time

import httpx2

API = "https://api.github.com/repos/"
MAX_REPOS = 5
TIMEOUT_S = 5
CACHE_S = 3600
_cache = {}

# github.com/<owner>/<repo>, raw.githubusercontent.com/<owner>/<repo>,
# codeload.github.com/<owner>/<repo>, git@github.com:<owner>/<repo>, api.github.com/repos/...
_REPO = re.compile(
    r"(?:github\.com[/:]|raw\.githubusercontent\.com/|codeload\.github\.com/|"
    r"api\.github\.com/repos/)([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]{1,100})")
_NOT_OWNERS = {"orgs", "users", "settings", "login", "about", "features", "topics",
               "marketplace", "sponsors", "apps", "search"}


def find(text):
    """The `owner/repo`s named in `text`, in order, at most MAX_REPOS."""
    out = []
    for owner, repo in _REPO.findall(text or ""):
        repo = re.sub(r"\.git$", "", repo).rstrip(".")
        name = f"{owner}/{repo}"
        if owner.lower() in _NOT_OWNERS or not repo or name.lower() in (
                x.lower() for x in out):
            continue
        out.append(name)
        if len(out) >= MAX_REPOS:
            break
    return out


def describe(name, d):
    """One line for the judge."""
    if not d or d.get("error"):
        return f"{name}: couldn't be looked up ({(d or {}).get('error') or 'no answer'})"
    bits = [f"{d['stars']:,} stars", f"{d['forks']:,} forks",
            f"created {str(d.get('created') or '?')[:7]}",
            f"last push {str(d.get('pushed') or '?')[:10]}",
            "ARCHIVED" if d.get("archived") else "not archived",
            "a fork" if d.get("fork") else None,
            f"owner: {d.get('owner_type')}" if d.get("owner_type") else None]
    if d.get("full_name") and d["full_name"].lower() != name.lower():
        bits.append(f"now {d['full_name']}")
    return f"{name}: " + ", ".join(b for b in bits if b)


async def _one(client, name):
    hit = _cache.get(name.lower())
    if hit and time.monotonic() - hit[0] < CACHE_S:
        return hit[1]
    try:
        r = await client.get(API + name, headers={"Accept": "application/vnd.github+json"})
        if r.status_code == 404:
            d = {"error": "not found, or private"}
        elif r.status_code >= 400:
            d = {"error": f"GitHub said {r.status_code}"}
        else:
            j = r.json()
            d = {"stars": int(j.get("stargazers_count") or 0),
                 "forks": int(j.get("forks_count") or 0),
                 "archived": bool(j.get("archived")), "fork": bool(j.get("fork")),
                 "created": j.get("created_at"), "pushed": j.get("pushed_at"),
                 "owner_type": (j.get("owner") or {}).get("type"),
                 "full_name": j.get("full_name")}
    except Exception as e:
        return {"error": type(e).__name__}
    _cache[name.lower()] = (time.monotonic(), d)
    return d


async def facts(text, client=None):
    """["owner/repo: N stars, ..."] for the repositories named in `text`."""
    names = find(text)
    if not names:
        return []
    own = client is None
    client = client or httpx2.AsyncClient(timeout=TIMEOUT_S, follow_redirects=True)
    try:
        found = await asyncio.gather(*(_one(client, n) for n in names))
    finally:
        if own:
            await client.aclose()
    return [describe(n, d) for n, d in zip(names, found)]
