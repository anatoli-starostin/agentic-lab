"""An agent's side of the portal: its service publishes from the agent's working folder.

`~/.config/agentic-lab/portal.yaml` ({url, token}, written by `lab apply`, readable by the
service, never the agent) says where the portal is. The files are read with safefs, so a
link the agent made in its folder never leads the service outside it.
"""
import os

import httpx2
import yaml

from .. import safefs
from .store import MAX_BYTES, MAX_FILES, StoreError, check_name, check_path, pack

CONFIG = "~/.config/agentic-lab/portal.yaml"


class PortalError(Exception):
    pass


class PortalClient:
    def __init__(self, url, token, transport=None):
        self.url, self.token, self.transport = url.rstrip("/"), token, transport

    @classmethod
    def from_config(cls, path=CONFIG):
        try:
            with open(os.path.expanduser(path)) as f:
                c = yaml.safe_load(f) or {}
        except FileNotFoundError:
            return None
        return cls(c["url"], c["token"]) if c.get("url") and c.get("token") else None

    async def _req(self, method, path, **kw):
        async with httpx2.AsyncClient(timeout=120, transport=self.transport,
                                      headers={"Authorization": f"Bearer {self.token}"}) as c:
            try:
                r = await c.request(method, self.url + path, **kw)
            except httpx2.HTTPError as e:
                raise PortalError(f"the portal didn't answer ({type(e).__name__})") from None
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400:
            raise PortalError(body.get("error") or f"portal: HTTP {r.status_code}")
        return body

    async def publish(self, archive, name, title, owner, description="", visibility="team"):
        return await self._req("POST", f"/api/pages/{name}", content=archive, params={
            "title": title, "description": description or "", "visibility": visibility,
            "owner": owner})

    async def put_data(self, name, path, data):
        return await self._req("PUT", f"/api/pages/{name}/data/{path}", content=data)

    async def remove(self, name):
        return await self._req("DELETE", f"/api/pages/{name}")

    async def pages(self):
        return (await self._req("GET", "/api/pages"))["pages"]


def folder_files(workdir, folder):
    """{relative path: bytes} of the plain files under `folder` in the agent's working
    folder (links and anything else left out), within the portal's limits."""
    real = safefs.pin(workdir)[0]
    rel = os.path.relpath(os.path.join(real, folder), real) if os.path.isabs(folder) else folder
    rel = os.path.normpath(rel)
    if rel.startswith("..") or os.path.isabs(rel):
        raise PortalError(f"{folder} isn't in your working folder")
    top = os.path.join(real, rel) if rel != "." else real
    if os.path.islink(top) or not os.path.isdir(top):
        raise PortalError(f"{folder} isn't a folder in your working folder")
    files, total = {}, 0
    for d, dirs, names in os.walk(top, followlinks=False):
        dirs[:] = [x for x in dirs if not os.path.islink(os.path.join(d, x))
                   and not x.startswith(".")]
        for n in names:
            full = os.path.join(d, n)
            if n.startswith(".") or os.path.islink(full) or not os.path.isfile(full):
                continue
            path = os.path.relpath(full, top).replace(os.sep, "/")
            try:
                check_path(path)
            except StoreError:
                continue
            data = safefs.read(workdir, os.path.relpath(full, real), limit=MAX_BYTES)
            total += len(data)
            files[path] = data
            if len(files) > MAX_FILES or total > MAX_BYTES:
                raise PortalError(f"too big: at most {MAX_FILES} files, {MAX_BYTES // 2**20} MB")
    if "index.html" not in files:
        raise PortalError("the folder needs an index.html (the page)")
    return files


def tools(client, workdir, owner, tool, result, base_url=None):
    """The portal tools for an agent (manager or worker), as SDK tools. `owner()`: the
    member the agent works for now. `tool`, `result(text, error)`: the SDK's decorator and
    a result builder."""
    where = base_url or (client.url if client else "")

    @tool("publish_page", "Publish a folder from your working folder on the lab's portal "
          "(the team's landing page for pages and dashboards) as a new version: it must "
          "have an index.html. A dashboard is a page whose JavaScript fetches live data: "
          "its own data files (update_page_data, read from ./data/<file>), or W&B and other "
          "sources through the portal's read-only gateway at /gw/<source>/<path>, which "
          "adds the keys (never put a key in a page). `name`: the address, e.g. "
          "lut-48k-sweep (only you can publish over your own entries). `visibility`: team "
          "(default) or owner.",
          {"type": "object", "properties": {
              "folder": {"type": "string"}, "name": {"type": "string"},
              "title": {"type": "string"}, "description": {"type": "string"},
              "visibility": {"type": "string", "enum": ["team", "owner"]}},
           "required": ["folder", "name", "title"]})
    async def publish_page(args):
        try:
            check_name(args.get("name"))
            files = folder_files(workdir, args["folder"])
            r = await client.publish(pack(files), args["name"], args["title"], owner(),
                                     args.get("description", ""),
                                     args.get("visibility") or "team")
        except (PortalError, StoreError, safefs.UnsafePath, OSError) as e:
            return result(f"not published: {e}", True)
        return result(f"published: {where}{r['path']} (version {r['version']}, "
                      f"{len(files)} files)", False)

    @tool("update_page_data", "Replace one live data file of your page on the portal "
          "(served at /p/<name>/data/<path>, never cached), from a file in your working "
          "folder, e.g. a dashboard's metrics.json. The page itself stays as it is.",
          {"type": "object", "properties": {
              "name": {"type": "string"}, "file": {"type": "string"},
              "path": {"type": "string"}}, "required": ["name", "file"]})
    async def update_page_data(args):
        try:
            path = check_path(args.get("path") or os.path.basename(args["file"]))
            data = safefs.read(workdir, args["file"], limit=20 * 2**20)
            r = await client.put_data(args["name"], path, data)
        except (PortalError, StoreError, safefs.UnsafePath, OSError) as e:
            return result(f"not updated: {e}", True)
        return result(f"updated: {where}{r['path']}", False)

    @tool("remove_page", "Remove one of your pages from the portal (all its versions).",
          {"type": "object", "properties": {"name": {"type": "string"}},
           "required": ["name"]})
    async def remove_page(args):
        try:
            await client.remove(args["name"])
        except PortalError as e:
            return result(f"not removed: {e}", True)
        return result(f"removed {args['name']}", False)

    return [publish_page, update_page_data, remove_page]


TOOL_NAMES = ("publish_page", "update_page_data", "remove_page")
