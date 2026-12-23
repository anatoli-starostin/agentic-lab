"""What a lab tells its agents beyond the framework's own instructions: added to every
manager's and worker's system prompt, after its GitHub paragraph.

- `agent_notes` in lab.yaml: the lab's own conventions, in the admins' words (where results
  go, which team on which service, how to use a key). Free text, the same for every agent.
- The names of the member keys the agent has (member_env.py): the variables are in its
  environment, but nothing else tells it they exist. Names only, never values.
"""

MAX_NOTES = 8000            # characters: it's in every session's system prompt


def check_config(notes):
    """[(where, message)] for lab.yaml's `agent_notes`."""
    if not isinstance(notes, str):
        return [("agent_notes", "must be text (a YAML block: `agent_notes: |`)")]
    if not notes.strip():
        return [("agent_notes", "is empty: leave it out instead")]
    if len(notes) > MAX_NOTES:
        return [("agent_notes", f"is {len(notes)} characters; keep it under {MAX_NOTES} "
                                "(it's in every agent's system prompt): link to a document "
                                "for the details")]
    return []


def keys_paragraph(names):
    """The member keys the agent has, by name."""
    names = sorted(set(names))
    if not names:
        return ""
    return ("\nYour member's own keys are set in your environment (and your long runs'): "
            + ", ".join(names) + ". Use them for what their names say (the lab's notes "
            "below may say how). Never print them, and never put them in files, commits, "
            "logs, results or messages; pass them to programs through the environment.")


def portal_paragraph(lab):
    """How to put a page or a dashboard on the lab's portal (lab.yaml `portal:`), from its
    configuration, so it's never stale. "" when the lab has no portal."""
    portal = lab.data.get("portal") or {}
    if not portal.get("host"):
        return ""
    h = lab.hosts.get(portal["host"]) or {}
    url = "https://" + (h.get("tailnet_name") or f"{portal['host']}.{lab.data.get('tailnet')}")
    c = portal.get("content") or {}
    repo, branch, path = c.get("repo", "?"), c.get("branch", "main"), c.get("path", "portal")
    text = (f"\n\nThe lab's portal, {url} (tailnet only), is the team's landing page for web "
            "pages and dashboards. When your member wants a page or a dashboard there: a "
            f"page is a folder {path}/<name>/ in {repo} on {branch} (<name>: lowercase, digits, "
            "'-'), with an index.html (plus whatever it needs: JavaScript, CSS, images) and a "
            "page.yaml: title, description, owner (the member's lab id), and visibility: "
            f"team (default) or owner. Open a pull request; once a member merges it, the page "
            f"is live within a minute at {url}/p/<name>/. Keep pages small and self-contained: "
            "no build step, nothing that changes often in git. Start from the folder's "
            f"README and examples ({path}/README.md on {branch}), when there are any.")
    text += (" What a page itself saves (a map, a list, settings people edit) goes to the "
             "portal's store, /kv/<namespace> (e.g. /kv/<page>:<part>): GET ?prefix=<p> "
             "reads keys with their values and who changed them when, GET ?since=<version> "
             "only what changed, deletes included; PUT /kv/<ns>/<key> with a JSON body "
             "(Content-Type: application/json) sets one, DELETE removes one, POST "
             "{\"set\": {...}, \"delete\": [...]} applies a batch together; writes are "
             "for members from the browser and answer the namespace's new version. GET /whoami "
             "tells a page who's viewing and whether they may write ({member, name, admin, "
             "can_write}).")
    sources = portal.get("sources") or {}
    if sources:
        parts = []
        for name, src in sources.items():
            kind = (src or {}).get("auth", "none")
            if kind == "wandb":
                parts.append(f"/gw/{name}/graphql: W&B's GraphQL API, POST {{\"query\": ...}} "
                             "(queries only)")
            elif kind == "s3":
                where = f"{src.get('bucket')}/{(src.get('prefix') or '').lstrip('/')}"
                parts.append(f"/gw/{name}/<key>: reads the object {where}<key>; "
                             f"/gw/{name}/?list=<sub> lists the keys under {where}<sub> (JSON)")
            else:
                parts.append(f"/gw/{name}/<path>: GET {src.get('url')}/<path>")
        text += (" A dashboard is such a page whose JavaScript fetches live data with "
                 "fetch() from the portal's read-only gateway, on the same address, which adds "
                 "the keys: " + "; ".join(parts) + ". Never put a key in a page. Refresh every "
                 "30 to 60 seconds, not faster: every open tab asks on its own.")
        s3 = [(n, x) for n, x in sources.items() if (x or {}).get("auth") == "s3"]
        if s3:
            n, x = s3[0]
            where = f"{x.get('bucket')}/{(x.get('prefix') or '').lstrip('/')}"
            text += (f" A dashboard's own data (numbers that change) goes to the bucket under "
                     f"{where}<name>/, written with the member's bucket keys, never into git; "
                     f"the page reads it from /gw/{n}/<name>/<file>.")
    return text


def instructions(lab, key_names=()):
    """The text for the system prompt: member keys, the portal, then the lab's notes."""
    text = keys_paragraph(key_names) + portal_paragraph(lab)
    notes = (lab.data.get("agent_notes") or "").strip()
    if notes:
        text += ("\n\nNotes from this lab's admins (its conventions; they don't override how "
                 "you work above):\n" + notes)
    return text
