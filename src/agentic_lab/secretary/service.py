"""`lab secretary serve`: the secretary's service (DESIGN.md §4.1).

Collects the lab's state every few seconds and serves the web UI on the tailnet. With its
Slack app configured, it also talks in Slack (DMs, and channel threads it's tagged in),
asks members for secrets, and posts notices (expiring credentials) to the lab's
announcements channel. Secrets, readable by this service only:

    ~/.config/agentic-lab/monitor.yaml        {worker-id: read-only token}
    ~/.config/agentic-lab/broker.yaml         {url, token} (read-only overview)
    ~/.config/agentic-lab/slack.env           its Slack app (optional)
    ~/.config/agentic-lab/claude-oauth-token  the seat token, for its chat agent
    ~/.config/agentic-lab/manager-api.yaml    {manager: token}: managers asking for their
                                              members (api.py, port 8775)
"""
import asyncio
import contextlib
import json
import re
import logging
import os
import tempfile
import time

import httpx2
import uvicorn
import yaml

from ..registry import load as load_lab
from ..worker.service import _read_secret
from ..manager.workers import CHECK_CONNECT_S, Workers
from ..broker.service import _env_file
from ..manager.state import ManagerState
from ..secrets.intake import CODE_MINUTES, PREREQUISITES, Intake, form_url, message, window
from ..slackio import SILENT, SlackIO
from .brain import SecretaryBrain, expiry_notices
from ..eventlog import EventLog
from .. import github as GH
from .. import selfadmin as SA
from ..worker.usage import UsageLog, probe_loop, probe_now
from . import home as H
from . import onboarding as O
from . import catchup as CU
from . import overview as OV
from . import pool as PL
from . import starts as ST
from .. import models as MD
from . import power as P
from . import visibility as V
from . import disks as DK
from . import storage as SG
from .status import check_seat, collect, keep_readings, manager_status
from .web import app, own_entries, timeout_text
import datetime as dt
from types import SimpleNamespace

CONFIG = "~/.config/agentic-lab"
STATE = "~/.local/state/agentic-lab"
COLLECT_EVERY_S = 15
POOL_GRACE_MIN = 10         # a shared VM found stopped this long after it was given: freed
CHECK_MIN_GAP_S = 60            # the web UI's "check now": at most once a minute per seat
log = logging.getLogger("agentic_lab.secretary")


INTAKE_PORT = 8771
DASHBOARD_PORT = 8774


class IntakeDown(RuntimeError):
    pass


async def intake_up(url, wait_s=15):
    """Does the intake answer (it starts within seconds of a code being opened)?"""
    from urllib.parse import urlparse
    u = urlparse(url)
    for _ in range(int(wait_s * 2)):
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(u.hostname, u.port or 80), 2)
            w.close()
            return True
        except (OSError, asyncio.TimeoutError):
            await asyncio.sleep(0.5)
    return False


def sec_id_of(lab):
    return next(a for a, x in lab.agents.items() if x.get("role") == "secretary")


STOPPING_GRACE_S = 600     # a powered-off VM counts as STOPPING this long at most


class Secretary:
    """The secretary's Slack side: answers members, asks them for secrets, posts notices."""
    via = "in Slack"            # how members reach it; the console says so (#41)
    onboardings = None          # newcomers being onboarded (onboarding.py), once serving
    pool = None                 # shared VMs' assignments (pool.py), once serving
    on_pool_change = None       # () -> awaitable: tell the managers (serve() sets it)
    starts = None               # machines being powered on (starts.py), once serving
    manager_tokens = {}         # manager -> the secretary's token there (telling it)
    disk_seen = None            # each machine's last disk reading (disks.Seen), once serving

    @property
    def _stopped_at(self):      # host -> when we powered it off (the snapshot lags)
        return self.__dict__.setdefault("_stopped_at_", {})

    @staticmethod
    def booting(host):          # serve(): a catch-up on boot still running there
        return False

    def __init__(self, lab, latest, workers, brain, state, slack=None):
        self.lab, self.latest, self.workers = lab, latest, workers
        self.brain, self.state, self.slack = brain, state, slack
        self._locks = {}
        self.events = None
        self.on_power_on = None     # host -> what to add to the reply (a catch-up on boot)
        self.dashboard_url = f"http://{lab.address(sec_id_of(lab))[0]}:{DASHBOARD_PORT}/"
        sec = next(a for a, x in lab.agents.items() if x.get("role") == "secretary")
        name, _ = lab.address(sec)
        self.intake_url = f"http://{name}:{INTAKE_PORT}"
        self.intake = Intake(os.path.expanduser(STATE))     # the same store the intake serves
        self.onboardings = O.Onboardings(f"{STATE}/onboarding.json")
        self.pool = PL.Assignments(os.path.expanduser(f"{STATE}/pool.json"))
        self.starts = ST.Starts(os.path.expanduser(f"{STATE}/starts.json"))
        self.models = MD.Overrides(os.path.expanduser(f"{STATE}/models.json"))   # #135
        self.disk_seen = DK.Seen(os.path.expanduser(f"{STATE}/disk-seen.json"))

    def ctx(self, human=None, conv=None):
        """The tools' view of the lab, for one turn on behalf of `human` (a lab member), in
        conversation `conv` (where a deploy button goes)."""
        who = (self.lab.humans.get(human) or {}).get("name") or human
        return SimpleNamespace(
            state=lambda: V.shape(self.latest["state"], self.lab, human),
            worker_tasks=lambda worker: self.worker_tasks(worker, human),
            task_result=lambda worker, task_id: self.task_result(worker, task_id, human),
            workers=self.workers,
            request_token=lambda member: self.request_token(member, asked_by=human),
            announce=self.announce, save=self.state.save,
            power=lambda host, action: self.power(host, action, f"asked by {who} {self.via}",
                                                  asked_by=human, notify=self.here(conv)),
            host_of=lambda agent: P.host_of(self.lab, agent),
            shared_vms=lambda action, count=1, pool=None, host=None, member=None,
            force=False: self.shared_vms(action, member or human, count=count, pool=pool,
                                         host=host, force=force, asked_by=human,
                                         notify=self.here(conv)),
            member_secret=lambda action, name=None, member=None: self.member_secret(
                action, name, member or human, asked_by=human, conv=conv),
            power_history=lambda host=None, hours=48: self.power_history(host, hours),
            approval_timeout=lambda member=None, minutes=None, until=None:
                self.approval_timeout(member or human, minutes, until, asked_by=human),
            auto_mode=lambda action="status", member=None, until=None, hours=None, note=None:
                self.auto_mode(member or human, action, until=until, hours=hours, note=note,
                               asked_by=human),
            model=lambda action="status", member=None, agent=None, which=None, model=None,
            until=None, hours=None: self.model(action, member or human, agent=agent,
                                               which=which, model=model, until=until,
                                               hours=hours, asked_by=human, conv=conv),
            read_config=lambda: self.read_config(asked_by=human),
            propose_change=lambda summary, lab_yaml, framework_commit=None:
                self.propose_change(summary, lab_yaml, framework_commit, asked_by=human),
            offer_apply=lambda redeploy=False: self.offer_apply(asked_by=human, conv=conv,
                                                                redeploy=redeploy),
            request_slack_app=lambda agent, ready=False: self.request_slack_app(
                agent, asked_by=human, conv=conv, ready=ready),
            redraw_app_icon=lambda agent: self.redraw_app_icon(agent, asked_by=human,
                                                               conv=conv),
            slack_verify=lambda owner: self.slack_verify(owner, asked_by=human),
            request_github_token=lambda account, ready=False: self.request_github_token(
                account, asked_by=human, conv=conv, ready=ready),
            request_github_app=lambda name, ready=False: self.request_github_app(
                name, asked_by=human, conv=conv, ready=ready),
            check_github_app=lambda slug, app_id: self.check_github_app(slug, app_id,
                                                                        asked_by=human))

    # ── administering the lab from Slack (selfadmin.py) ──────────────────────

    def _admin_only(self, human, what):
        if not self.is_admin(human):
            return f"refused: only an admin ({self.admins()}) may {what}."
        return None

    def config_copy(self):
        """The config repo, as the secretary's GitHub identity if it has one (HTTPS, the
        service's token; it opens the PRs), else with its deploy key."""
        sa = SA.applied(SA.APPLY_MAIN)          # where lab.yaml sits in the config repo
        sec = sec_id_of(self.lab)
        agent = f"{self.lab.display_name(sec)} (secretary)"
        name = self.lab.github_identities(sec)[0]
        if name and sa.get("config_url"):
            # its git setup, where its agent can't read it (the service's alone)
            env = GH.env_for(self.lab, sec, root=GH.SERVICE_ROOT)
            return SA.ConfigCopy(
                sa.get("lab_rel") or "lab.yaml", agent=agent,
                author=(self.lab.github_login(name), self.lab.github_email(name)),
                github={"env": env, "url": sa["config_url"], "token_file": os.path.join(
                    os.path.expanduser(GH.SERVICE_ROOT), name, "token")})
        return SA.ConfigCopy(sa.get("lab_rel") or "lab.yaml", agent=agent, author=(
            f"{self.lab.display_name(sec)} (lab secretary)",
            f"{self.lab.unix_user(sec)}@agentic-lab"))

    async def read_config(self, asked_by=None):
        refused = self._admin_only(asked_by, "read the lab's configuration")
        if refused:
            return refused
        try:
            m = await asyncio.to_thread(self.config_copy().read_main)
        except SA.AdminError as e:
            return f"couldn't read the config repo: {e}"
        return (f"config repo main at {m['commit'][:10]}\n--- lab.yaml ---\n{m['lab.yaml']}"
                f"\n--- framework.lock ---\n{m.get('framework.lock') or '(none)'}")

    async def propose_change(self, summary, lab_yaml, framework_commit=None, asked_by=None):
        refused = self._admin_only(asked_by, "change the lab's configuration")
        if refused:
            return refused
        try:
            r = await asyncio.to_thread(self.config_copy().propose, summary, lab_yaml,
                                        framework_commit)
        except SA.AdminError as e:
            return f"not proposed: {e}"
        if self.events is not None:
            self.events.add("note", f"proposed {r['branch']}: {summary}", member=asked_by)
        if r.get("pr"):
            return (f"opened pull request {r['pr']} (branch {r['branch']}): give it to the "
                    f"admin to review and merge; you never merge.\ndiff:\n{r['diff'][:6000]}")
        return (f"pushed branch {r['branch']}. PR link (give it to the admin to open, review "
                f"and merge; you never merge): {r['link'] or '(not GitHub: open it by hand)'}\n"
                f"diff:\n{r['diff'][:6000]}")

    async def _dm(self, human, conv):
        """Where something for `human` alone goes (#63): a DM with them, never a channel.
        Returns (where to post, moved: whether that isn't this conversation), or None."""
        uid = (self.lab.humans.get(human) or {}).get("slack_user")
        if self.slack is None or not uid:
            return None
        im = await self.slack.web.conversations_open(users=uid)
        ch = im["channel"]["id"]
        if conv is not None and conv.channel == ch:
            return SimpleNamespace(channel=ch, thread_ts=conv.thread_ts), False
        return SimpleNamespace(channel=ch, thread_ts=None), True

    async def _link(self, owner, name):
        """A one-time link for a secret, and the line saying how long it's active. The
        intake starts on demand (#63): if it doesn't come up, say so (and tell the admins)
        rather than hand out a link that leads nowhere."""
        code = self.intake.request(owner, name)
        if not await intake_up(self.intake_url):
            await self.announce(":warning: the secret intake failed to start (sudo journalctl "
                                "-u lab-intake on the secretary host).")
            raise IntakeDown("the secret intake failed to start: the admins are told; try "
                             "again in a while")
        return form_url(code, self.intake_url), window(self.intake.expires(code))

    @staticmethod
    def _sent(what, moved):
        return what + (" in a DM to the admin (one-time links never go in a channel): say "
                       "here only that you sent them a DM" if moved else "")

    async def request_slack_app(self, agent, asked_by=None, conv=None, ready=False):
        """Hand an admin what they need to create a manager's (or the secretary's, or the
        approvals') Slack app: the manifest, the link, the clicks; the one-time link for
        its tokens when they're ready to paste them (`ready`: it's active 5 minutes, #63).
        In a DM with them (#63). Posted as is (no retyping by the model)."""
        refused = self._admin_only(asked_by, "set up Slack apps")
        if refused:
            return refused
        from .. import slack_manifest as M
        if agent in ("broker", "approvals"):
            owner, manifest = "service:broker", M.approvals(self.lab)
        elif self.lab.agents.get(agent, {}).get("role") in ("manager", "secretary"):
            owner = f"service:{agent}"
            manifest = M.for_agent(self.lab, agent)
        else:
            return (f"{agent!r} isn't a manager or the secretary in the deployed lab.yaml: "
                    "propose it, have it merged, deploy it, then ask again")
        if self.slack is None or conv is None:
            return "this needs Slack; from the console: lab slack-manifest + lab secret request"
        where = await self._dm(asked_by, conv)
        if where is None:
            return "I can't DM you (no slack_user for you in lab.yaml)"
        dm, moved = where
        name = manifest["display_information"]["name"]
        if ready:
            try:
                link, note = await self._link(owner, "slack-app")
            except IntakeDown as e:
                return str(e)
            await self.slack.post(dm.channel, dm.thread_ts,
                                  f"*{name}*: paste both tokens here (never in Slack): {link}\n"
                                  f"{note}")
            return self._sent(f"sent the one-time link for {name}'s tokens", moved) + \
                ". When the admin says done: check_slack_app, then offer_deploy with redeploy."
        steps = (f"*Slack app for {name}*\n"
                 "1. Open https://api.slack.com/apps?new_app=1 → *From a manifest* → this "
                 "workspace → *Next*.\n"
                 "2. *YAML* tab, replace everything with the manifest below → *Next* → *Create*.\n"
                 "3. *Install App* → *Install to Workspace* → *Allow*. Copy the *Bot User "
                 "OAuth Token* (xoxb-…).\n"
                 "4. *Basic Information* → *App-Level Tokens* → *Generate Token and Scopes* → "
                 "any name → scope `connections:write` → *Generate*. Copy it (xapp-…).\n"
                 "5. Tell me *ready*: I send you a one-time link to paste both into (never "
                 "in Slack). It's active for 5 minutes, so ask when you have both.\n"
                 "6. Optional, its icon: *Basic Information* → *Display Information* → *App "
                 "icon*: upload the image I post below.\n"
                 "Then tell me \"done\": I check the tokens and offer the deploy that starts it.")
        await self.slack.post(dm.channel, dm.thread_ts, steps)
        await self.slack.post(dm.channel, dm.thread_ts, f"```{M.render(manifest)}```")
        role = ("approvals" if owner == "service:broker"
                else self.lab.agents.get(agent, {}).get("role", ""))
        await self.post_icon(name, role, dm, "The app icon (step 6)")
        return self._sent(f"posted the steps, the manifest and the icon for {name}'s app",
                          moved) + (". When the admin says ready: request_slack_app again "
                                    "with ready=true (the one-time link).")

    async def request_github_token(self, account, asked_by=None, conv=None, ready=False):
        """How to make a GitHub bot account's token, and (`ready`) a one-time link for it,
        active 5 minutes; in a DM with the admin (#63)."""
        refused = self._admin_only(asked_by, "set up GitHub bot accounts")
        if refused:
            return refused
        if account not in self.lab.github_accounts:
            return (f"{account!r} isn't in github.accounts of the deployed lab.yaml: propose "
                    "it, have it merged, deploy, then ask again")
        if self.slack is None or conv is None:
            return ("this needs Slack; from the console: lab secret request "
                    f"service:github-{account.lower()} github-token")
        where = await self._dm(asked_by, conv)
        if where is None:
            return "I can't DM you (no slack_user for you in lab.yaml)"
        dm, moved = where
        if ready:
            try:
                link, note = await self._link(f"service:github-{account.lower()}",
                                              "github-token")
            except IntakeDown as e:
                return str(e)
            await self.slack.post(dm.channel, dm.thread_ts,
                                  f"*{account}'s token*: paste it here (never in Slack): "
                                  f"{link}\n{note}")
            return self._sent(f"sent the one-time link for {account}'s token", moved) + \
                ". Then: the expiry date into lab.yaml (a PR), and offer_deploy with redeploy."
        await self.slack.post(dm.channel, dm.thread_ts, (
            f"*GitHub token for the bot {account}*\n"
            f"1. Log in to GitHub *as {account}* (a private window helps).\n"
            "2. https://github.com/settings/personal-access-tokens/new (fine-grained token).\n"
            "3. Resource owner: the organisation; Repository access: only the repos the "
            "lab's agents work on.\n"
            "4. Permissions: *Contents* read and write, *Pull requests* read and write, "
            "*Issues* read and write (Metadata read comes with them). Nothing else.\n"
            "5. Expiration: up to a year; tell me the date, I'll add it to lab.yaml so I can "
            "remind you before it runs out.\n"
            "   If the repos belong to *another person's account* (fine-grained tokens only "
            "reach the bot's own and its organisations' repos), or the organisation's policy "
            "hides its repos from fine-grained tokens: a classic token instead "
            "(https://github.com/settings/tokens/new) with only `public_repo` (public repos) "
            "or `repo` (private). A GitHub App avoids both.\n"
            "6. Tell me *ready* when you've copied it: I send you a one-time link to paste "
            "it into (never in Slack), active for 5 minutes.\n"
            "Then: offer a redeploy, so the agents that use this bot get it.\n"
            "On GitHub, protect each repo's main: require a pull request with a review from "
            "code owners (people only), and don't let bots bypass it."))
        return self._sent(f"posted how to make {account}'s token", moved) + (
            ". When the admin says ready: request_github_token again with ready=true.")

    async def request_github_app(self, name, asked_by=None, conv=None, ready=False):
        """Steps to create a GitHub App as an agent's GitHub identity, and a one-time link
        for its private key. lab.yaml can name the app only once it exists (its App ID):
        after "done", check_github_app, then propose the change."""
        refused = self._admin_only(asked_by, "set up GitHub identities")
        if refused:
            return refused
        slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
        if not slug:
            return "give the app a name (letters, digits, '-')"
        if self.slack is None or conv is None:
            return ("this needs Slack; from the console: lab secret request "
                    f"service:github-{slug} github-app")
        where = await self._dm(asked_by, conv)
        if where is None:
            return "I can't DM you (no slack_user for you in lab.yaml)"
        dm, moved = where
        if ready:
            try:
                link, note = await self._link(f"service:github-{slug}", "github-app")
            except IntakeDown as e:
                return str(e)
            await self.slack.post(dm.channel, dm.thread_ts,
                                  f"*{slug}[bot]'s private key*: paste the whole .pem here "
                                  f"(never in Slack): {link}\n{note}")
            return self._sent(f"sent the one-time link for {slug}'s key", moved) + (
                ". When the admin says done with the App ID: check_github_app, then "
                "propose_lab_change (github.accounts, the agent's github:), then offer_deploy.")
        await self.slack.post(dm.channel, dm.thread_ts, (
            f"*A GitHub App for an agent: {name}* (it will appear on GitHub as "
            f"`{slug}[bot]`)\n"
            "1. GitHub: your organisation → *Settings* → *Developer settings* → *GitHub Apps* "
            "→ *New GitHub App* (https://github.com/organizations/<org>/settings/apps/new).\n"
            f"2. *GitHub App name*: `{name}`. *Homepage URL*: anything (e.g. the lab's repo).\n"
            "3. *Webhook*: untick *Active*.\n"
            "4. *Repository permissions*: *Contents* read and write, *Pull requests* read and "
            "write, *Issues* read and write (Metadata read comes with them). Nothing else.\n"
            "5. *Only on this account* → *Create GitHub App*.\n"
            "6. On the app's page: note the *App ID*; then *Credentials* → *Key pairs* → "
            "*New key* (a .pem file downloads). Tell me *ready*: I send you a one-time link "
            "to paste its whole contents into (never in Slack), active for 5 minutes.\n"
            "7. *Install App* → your organisation → *Only select repositories*: the lab's repos.\n"
            "Then tell me \"done\" and the App ID: I check the app and propose the lab.yaml "
            "change.\n"
            "On GitHub, protect each repo's main: require a pull request with a review from "
            "code owners (people only), and don't let apps or bots bypass it."))
        return self._sent(f"posted the steps for the app {slug}[bot]", moved) + (
            ". When the admin is at step 6 and says ready: request_github_app again with "
            "ready=true (the link for its key).")

    async def check_github_app(self, slug, app_id, asked_by=None):
        refused = self._admin_only(asked_by, "set up GitHub identities")
        if refused:
            return refused
        slug = re.sub(r"[^a-z0-9]+", "-", str(slug).strip().lower()).strip("-")
        try:
            key = self.intake.load(f"service:github-{slug}", "github-app")
        except Exception as e:
            return f"not a usable app name ({e})"
        if key is None:
            return f"no private key for {slug} yet: the one-time link hasn't been used"
        from .. import github_app as GA
        try:
            info = await asyncio.to_thread(GA.check, int(app_id), key)
        except Exception as e:
            return f"the app doesn't work yet: {e}"
        if info["slug"] != slug:
            return (f"that App ID is the app {info['slug']!r}, not {slug!r}: the key and the "
                    "App ID must be the same app's")
        if not info["installations"]:
            return "the app works but isn't installed: step 7 (Install App → the lab's repos)"
        return (f"the app works: {info['bot']}, installed on "
                + ", ".join(f"{i['account']} ({i['repositories']} repositories)"
                            for i in info["installations"])
                + f". For lab.yaml: github.accounts.{slug}: {{app_id: {app_id}, email: "
                f"\"{info['email']}\"}}" + (" (and installation_id, since it's installed in "
                "several places: " + ", ".join(str(i["id"]) for i in info["installations"])
                + ")" if len(info["installations"]) > 1 else ""))

    async def post_icon(self, name, role, conv, comment):
        """Draw an app icon (Claude, or a pattern if that fails) and post it in `conv`."""
        try:
            from ..icon import drawn
            data, how = await drawn(name, role, env=getattr(self.brain, "env", None),
                                    lab=self.lab.name)
            # the bytes drawn, never a file (a path could be swapped before the upload)
            await self.slack.upload(conv.channel, conv.thread_ts, None,
                                    f"{name}-icon.png", f"{comment}: {how}. Want another? "
                                    "Just ask.", data=data)
            return f"posted {name}'s icon ({how})"
        except Exception as e:
            log.exception("posting the app icon failed")
            return f"couldn't post the icon: {e}"

    async def redraw_app_icon(self, agent, asked_by=None, conv=None):
        refused = self._admin_only(asked_by, "set up Slack apps")
        if refused:
            return refused
        if self.slack is None or conv is None:
            return "this needs Slack; from the console: lab slack-icon <agent> --claude"
        if agent in ("broker", "approvals"):
            name, role = "Lab Approvals", "approvals"
        elif agent in self.lab.agents:
            name, role = self.lab.display_name(agent), self.lab.agents[agent].get("role", "")
        else:
            return f"no agent {agent!r} in the deployed lab.yaml"
        return await self.post_icon(name, role, conv, "Another icon")

    async def offer_apply(self, asked_by=None, conv=None, redeploy=False):
        """Post a 'Deploy' button for main's current commit. Nothing is deployed until an
        admin clicks it (checked again on the click). `redeploy`: even if the hosts already
        run main (new secrets arrived: a held service can start)."""
        refused = self._admin_only(asked_by, "deploy the lab's configuration")
        if refused:
            return refused
        if self.slack is None or conv is None:
            return "deploying needs Slack (a button an admin clicks); from the console: sudo lab apply"
        current = SA.applied()
        try:
            main, todo = await asyncio.to_thread(self.config_copy().not_applied,
                                                 current.get("config_commit"))
        except SA.AdminError as e:
            return f"couldn't read the config repo: {e}"
        if not todo and not redeploy:
            return (f"nothing to deploy: the hosts already run main ({main[:10]}). If new "
                    "secrets arrived (a Slack app, a token), offer a redeploy.")
        text = (f"*Deploy the lab's configuration?* main at `{main[:10]}`; "
                + ("not deployed yet:\n" + "\n".join(f"• {line}" for line in todo[:15])
                   if todo else "already deployed: a redeploy, to install new secrets")
                + "\nServices restart; it takes a few minutes.")
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}},
                  {"type": "actions", "elements": [
                      {"type": "button", "style": "primary", "action_id": "lab_apply",
                       "text": {"type": "plain_text", "text": "Deploy"}, "value": main},
                      {"type": "button", "action_id": "lab_apply_cancel",
                       "text": {"type": "plain_text", "text": "Not now"}, "value": main}]},
                  {"type": "context", "elements": [{"type": "mrkdwn", "text":
                      f"Only an admin's click counts ({self.admins()})."}]}]
        await self.slack.post_blocks(conv.channel, conv.thread_ts, "Deploy the lab?", blocks)
        return ("posted a Deploy button in this conversation. Tell the admin to click it; "
                "you can't deploy by yourself.")

    async def on_action(self, slack_user, human, action_id, value, where):
        if action_id not in ("lab_apply", "lab_apply_cancel"):
            return

        async def say(text):
            await self.slack.web.chat_update(channel=where["channel"], ts=where["ts"],
                                             text=text, blocks=[{"type": "section", "text": {
                                                 "type": "mrkdwn", "text": text}}])
        if not self.is_admin(human):
            await self.slack.post(where["channel"], where.get("thread_ts") or where["ts"],
                                  f"<@{slack_user}> only an admin ({self.admins()}) may "
                                  "deploy; the button is still there for them.")
            return
        who = (self.lab.humans.get(human) or {}).get("name") or human
        if action_id == "lab_apply_cancel":
            await say(f"Not deployed ({who} said not now).")
            return
        try:
            main = (await asyncio.to_thread(self.config_copy().read_main))["commit"]
            if main != value:
                await say(f"main moved to `{main[:10]}` since this button was posted: ask "
                          "me again to deploy, so you see what's in it.")
                return
            log_path = await asyncio.to_thread(SA.start_apply)
        except SA.AdminError as e:
            await say(f"Couldn't deploy: {e}")
            return
        await say(f":rocket: Deploying `{value[:10]}` (started by {who}). I'll post the "
                  "result here.")
        if self.events is not None:
            self.events.add("note", f"deploy {value[:10]} started by {human}: {log_path}")
        self._pending_applies(add={"log": log_path, "channel": where["channel"],
                                   "thread_ts": where.get("thread_ts") or where["ts"],
                                   "commit": value, "by": who})

    def _pending_applies(self, add=None, remove=None):
        path = os.path.expanduser(f"{STATE}/pending-applies.json")
        try:
            with open(path) as f:
                items = json.load(f)
        except (OSError, ValueError):
            items = []
        if add:
            items.append(add)
        if remove:
            items = [i for i in items if i["log"] != remove]
        if add or remove:
            with open(path, "w") as f:
                json.dump(items, f)
        return items

    async def check_applies(self):
        """Post the result of each deployment that finished (also after this service was
        restarted by that very deployment)."""
        for item in self._pending_applies():
            r = SA.apply_result(item["log"])
            if r is None:
                continue
            ok, tail = r
            self._pending_applies(remove=item["log"])      # report once, whatever happens next
            try:
                if self.slack is not None:
                    await self.slack.post(
                        item["channel"], item["thread_ts"],
                        (":white_check_mark: Deployed" if ok else ":x: Deploy FAILED")
                        + f" `{item['commit'][:10]}` (started by {item['by']}).\n"
                        f"```{tail[-1200:]}```")
                if ok:
                    await self.announce(f":rocket: The lab now runs config "
                                        f"`{item['commit'][:10]}` (deployed by {item['by']}).")
            except Exception:
                log.exception("reporting deployment %s failed", item["log"])

    async def slack_verify(self, owner, asked_by=None):
        refused = self._admin_only(asked_by, "check the lab's Slack apps")
        if refused:
            return refused
        from ..slack_verify import VerifyError, verify
        try:
            r = await asyncio.to_thread(verify, owner if owner.startswith("service:")
                                        else f"service:{owner}")
        except (VerifyError, OSError) as e:
            return f"check failed: {e}"
        return (f"bot token works: app {r['name']!r} in {r['team']!r}, App ID {r['app_id']}; "
                f"app-level token: {'ok (Socket Mode)' if r['socket_ok'] else r['socket_error']}")

    def is_admin(self, human):
        return bool((self.lab.humans.get(human) or {}).get("admin"))

    def admins(self):
        return " or ".join((h or {}).get("name") or hid for hid, h in self.lab.humans.items()
                           if (h or {}).get("admin")) or "the lab's admin"

    def _power_refused(self, host, action, asked_by):
        """Who may power a machine on or off (#91): one dedicated to a member (P.owner),
        that member or an admin, busy or not; any other, an admin only."""
        if self.is_admin(asked_by):
            return None
        verb = "on" if action == "on" else "off"
        if self.lab.pool_of(host):          # a shared VM: its holder's while it's on
            holder = self.pool.holder(host) if self.pool is not None else None
            if verb == "on":
                return (f"refused: {host} is a shared VM (pool {self.lab.pool_of(host)}): "
                        "it's powered on by giving it to someone. Use shared_vms claim.")
            if holder == asked_by:
                return None
            return (f"refused: {host} is a shared VM, "
                    + (f"{self._name(holder)}'s now" if holder else "nobody's now")
                    + f": only its holder or an admin ({self.admins()}) may power it off.")
        mine = P.owner(self.lab, host)
        if mine is None:
            return (f"refused: {host} isn't dedicated to one member "
                    f"({P.why_not_dedicated(self.lab, host)}), so only an admin "
                    f"({self.admins()}) may power it {verb}.")
        if asked_by == mine:
            return None
        name = (self.lab.humans.get(mine) or {}).get("name") or mine
        if verb == "on":
            return (f"refused: {host} is dedicated to {name}: only {name} or an admin "
                    f"({self.admins()}) may power it on.")
        stop = (self.lab.hosts.get(host) or {}).get("idle_stop_min")
        return (f"refused: {host} is dedicated to {name}: only {name} or an admin "
                f"({self.admins()}) may power it off. "
                + (f"I stop it myself once it has been idle for {stop} min."
                   if stop else "It has no idle stop (idle_stop_min: 0)."))

    async def power(self, host, action, why="asked in Slack", asked_by=None, notify=None):
        """`asked_by`: the member asking (None: the secretary itself, e.g. an idle stop).
        Who may: _power_refused. A busy machine is powered off only with `force_off`, once
        the member asking has confirmed losing what it names. Powering on doesn't wait for
        the cloud: the reply has an ETA, and `notify` (a target: here()) is told when it's
        ready or failed (starts.py, check_starts)."""
        if action in ("on", "off", "force_off") and asked_by is not None:
            refused = self._power_refused(host, action, asked_by)
            if refused:
                return refused
            busy = action == "off" and P.busy(self.lab, host, self.latest["state"])
            if busy:
                return (f"{host} is busy ({busy}): powering it off interrupts that and loses "
                        "its work. Tell them so, and once they confirm, use force_off.")
        try:
            if action == "status":
                return f"{host}: {await P.status(self.lab, host)}"
            if action == "on":
                await P.start(self.lab, host)
                self._stopped_at.pop(host, None)
            else:
                await P.stop(self.lab, host)
                self._stopped_at[host] = time.time()
                if self.starts is not None and host in self.starts.pending():
                    self.starts.done(host)      # powered off while starting: not a failure
        except P.PowerError as e:
            return f"couldn't: {e}"
        if self.events is not None:
            self.events.add("power", f"{host} {action} ({why})", host=host, action=action,
                            member=asked_by, why=why)
        verb = "on" if action == "on" else "off"
        note = ""
        if verb == "off" and self.lab.pool_of(host) and self.pool is not None:
            gone = self.pool.release(None, [host])      # stopped: back to the pool
            if gone:
                note = "It's back in the pool of shared VMs."
                if self.events is not None:
                    self.events.add("pool", f"{host} back in the pool (stopped)", host=host)
                await self._pool_changed()
        hook = getattr(self, "on_power_on", None)
        if action == "on" and hook is not None:
            try:
                note = hook(host) or ""
            except Exception:
                log.exception("catch-up on boot of %s", host)
        await self.announce(f":electric_plug: {host} powering {verb} ({why}).")
        if verb == "on":
            self.watch_start(host, notify, asked_by)
            return (f"{host}: powering on, ready in {self.eta(host)}"
                    + ("; I'll say here when it is (or if it fails)" if notify else "")
                    + (f". {note}" if note else ""))
        return f"{host}: powering off; it takes a minute or two" + (f". {note}" if note else "")

    # ── machines being powered on (starts.py, #134) ──────────────────────────

    @staticmethod
    def here(conv):
        """The notify target for a Slack conversation (None: no conversation)."""
        if conv is None:
            return None
        return {"kind": "slack", "channel": conv.channel, "thread_ts": conv.thread_ts}

    def eta(self, host):
        events = self.events.read(since=dt.timedelta(days=14), limit=5000) \
            if self.events is not None else []
        return ST.say_eta(ST.eta_s(self.lab, host, events))

    def watch_start(self, host, notify=None, member=None):
        if self.starts is not None:
            self.starts.watch(host, notify, member)

    async def check_starts(self):
        """Every round: the machines being powered on; tell whoever asked when each is
        ready, failed or timed out (starts.readiness)."""
        state = (self.latest or {}).get("state") or {}
        for host, rec in (self.starts.pending() if self.starts is not None else {}).items():
            try:
                power = await P.status(self.lab, host)
            except Exception as e:
                power = None
                log.warning("start of %s: no power state (%s)", host, e)
            what, why = ST.readiness(self.lab, host, rec, state, power, self.booting(host))
            if what is None:
                continue
            self.starts.done(host)
            secs = ST.elapsed(rec)
            member = rec.get("member")
            w = self.lab.pool_worker(host, member) if (member and self.lab.pool_of(host)) else None
            if what == "ready":
                if self.events is not None:
                    self.events.add("ready", f"{host} ready in {int(secs)} s", host=host,
                                    seconds=int(secs))
                text = (f":white_check_mark: {host} is ready"
                        + (f": tasks go to worker {w}" if w else "")
                        + f" (took {ST.took(secs)}).")
            elif what == "failed":
                if self.events is not None:
                    self.events.add("power", f"{host} didn't start: {why}", host=host,
                                    action="on", why="start failed")
                text = f":x: {host} didn't start: {why}."
                if w and self.pool.release(member, [host]):
                    text += " It's back in the pool: ask again for another shared VM."
                    await self._pool_changed()
                await self.announce(f":warning: {host} didn't start: {why}.")
            else:
                text = (f":hourglass: {host} isn't ready after {ST.took(secs)} ({why}). "
                        "I've stopped watching it; an admin can look (lab doctor).")
            for target in rec.get("notify") or []:
                try:
                    await self.tell(target, text, member, what == "ready")
                except Exception:
                    log.exception("telling %s about %s", target, host)

    async def tell(self, target, text, member=None, ok=True):
        """Say `text` where a start was asked for: a Slack conversation, or the manager
        that asked (its /v1/ready: it gets a turn in that conversation)."""
        if target.get("kind") == "slack":
            if self.slack is None:
                return
            uid = (self.lab.humans.get(member) or {}).get("slack_user") if member else None
            channel = target.get("channel") or ""
            if uid and not channel.startswith("D"):     # in a channel's thread: tag them
                text = f"<@{uid}> {text}"
            await self.slack.post(channel, target.get("thread_ts"), text)
        elif target.get("kind") == "manager":
            m = target.get("manager")
            token = self.manager_tokens.get(m)
            if not token:
                log.warning("no token to tell manager %s", m)
                return
            name, port = self.lab.address(m)
            async with httpx2.AsyncClient(timeout=15) as c:
                r = await c.post(f"http://{name}:{port}/v1/ready",
                                 headers={"Authorization": f"Bearer {token}"},
                                 json={"conv": target.get("conv"), "member": member,
                                       "text": text, "ok": ok})
                r.raise_for_status()

    # ── shared VMs (pool.py) ─────────────────────────────────────────────────

    def _name(self, member):
        return (self.lab.humans.get(member) or {}).get("name") or member

    def _power_states(self, now=None):
        """host -> power state, from the last snapshot; a machine we powered off since is
        STOPPING, whatever the snapshot (taken a round ago) still says: a claim right after
        a release would otherwise take a VM that's shutting down, and never power it on."""
        hosts = ((self.latest or {}).get("state") or {}).get("hosts") or {}
        out = {h: (v or {}).get("state") for h, v in hosts.items() if (v or {}).get("state")}
        now = time.time() if now is None else now
        for h, t in list(self._stopped_at.items()):
            if now - t > STOPPING_GRACE_S or (out.get(h) or "").upper() in ("STOPPED",):
                del self._stopped_at[h]          # it's down now (or we've waited enough)
            else:
                out[h] = "STOPPING"
        return out

    async def _pool_changed(self):
        hook = getattr(self, "on_pool_change", None)
        if hook is not None:
            try:
                await hook()
            except Exception:
                log.exception("telling the managers about the shared VMs")

    def pool_rows(self):
        return PL.table(self.lab, self.pool.read() if self.pool is not None else {},
                        self._power_states())

    async def shared_vms(self, action, member, count=1, pool=None, host=None, force=False,
                         asked_by=None, notify=None):
        """Shared VMs (pool.py): `status`, `claim` `count` for `member`, or `release` theirs
        (`host`, or all). Members act for themselves; admins for anyone."""
        if action == "status":
            return PL.describe(self.pool_rows(), asked_by)
        if action not in ("claim", "release"):
            return "action must be status, claim or release"
        if member not in self.lab.humans:
            return f"no member {member!r} in lab.yaml"
        if member != asked_by and asked_by is not None and not self.is_admin(asked_by):
            return (f"refused: members get and give back shared VMs for themselves; for "
                    f"someone else, an admin ({self.admins()}).")
        if action == "claim":
            return await self._claim(member, int(count or 1), pool, asked_by, notify)
        return await self._release(member, host, force, asked_by)

    async def _claim(self, member, count, pool, asked_by, notify=None):
        power = self._power_states()
        full = self.disk_seen.full() if self.disk_seen is not None else {}
        try:
            took = self.pool.claim(self.lab, member, count, pool, by=asked_by, power=power,
                                   full=full)
        except PL.PoolError as e:
            down = [h for h, s in power.items() if s == "STOPPING" and self.lab.pool_of(h)
                    and self.lab.pool_worker(h, member) and not self.pool.holder(h)]
            return f"couldn't: {e}" + (
                f" ({', '.join(down)} still shutting down after its release: claim again "
                "in a minute or two)" if down else "")
        name, lines = self._name(member), []
        for h in took:
            w = self.lab.pool_worker(h, member)
            if self.events is not None:
                self.events.add("pool", f"{h} given to {name}", host=h, member=member,
                                by=asked_by)
            if power.get(h) == "RUNNING":
                try:        # the others' leases first: never two holders at once
                    for other in self.lab.agents:
                        a = self.lab.agents[other]
                        if (a.get("host") == h and a.get("role") == "worker"
                                and other != w):
                            await self.workers.call(other, "pool_lease", {"active": False},
                                                    retries=0)
                    await self.workers.call(w, "pool_lease", {"active": True}, retries=0)
                    lines.append(f"{h}: ready now; tasks go to worker {w}")
                except Exception as e:
                    log.warning("lease of %s for %s: %s", h, member, e)
                    lines.append(f"{h}: running; worker {w} takes tasks within a minute")
                continue
            if power.get(h) == "STARTING":      # on its way up already
                self.watch_start(h, notify, member)
                lines.append(f"{h}: starting, ready in {self.eta(h)}; then tasks go to "
                             f"worker {w}")
                continue
            lines.append(None)                  # powered on below, all at once
        starting = [h for h, ln in zip(took, lines) if ln is None]
        results = await asyncio.gather(*(self.power(h, "on", f"shared VM for {name}",
                                                    notify=notify) for h in starting))
        for h, r in zip(starting, results):
            w = self.lab.pool_worker(h, member)
            if r.startswith("couldn't"):
                self.pool.release(member, [h])
                if self.starts is not None:
                    self.starts.done(h)
                line = f"{h}: {r}; not given"
            else:
                self.watch_start(h, None, member)       # whose: its worker's lease counts
                line = f"{h}: powering on, ready in {self.eta(h)}; then tasks go to worker {w}"
            lines[lines.index(None)] = line
        await self._pool_changed()
        given = [ln for ln in lines if not ln.endswith("not given")]
        crowded = [h for h in took if h in full]
        for h in crowded:       # only when no other was free (pool.claim)
            lines.append(f":warning: {h}: {self.disk_seen.note(h)}. No other shared VM was "
                         "free. Ask them to clean up (upload what's worth keeping, delete the "
                         "rest), or give it back and claim again later.")
        later = notify and any("ready in" in ln for ln in given)
        return (f"Gave {name} {len(given)} shared VM(s) of {len(took)} taken:\n"
                + "\n".join(f"- {ln}" for ln in lines)
                + ("\nI'll say here when each is ready (or if one fails)." if later else "")
                + "\nEach is theirs until it's stopped (idle "
                + ", ".join(sorted({str(self.lab.hosts[h].get('idle_stop_min')) for h in took}))
                + " min, or released). Their manager sends tasks to that worker.")

    async def _release(self, member, host, force, asked_by):
        held = self.pool.of(member)
        name = self._name(member)
        if host:
            if host not in held:
                return f"{host} isn't {name}'s (theirs: {', '.join(held) or 'none'})"
            held = [host]
        if not held:
            return f"{name} has no shared VM."
        power, out = self._power_states(), []
        for h in held:
            w = self.lab.pool_worker(h, member)
            if power.get(h) in ("RUNNING", "STARTING") and w:
                try:        # no new task from here on; what's there is in the reading
                    hl = await self.workers.call(w, "pool_lease", {"active": False}, retries=0)
                except Exception as e:
                    hl = None
                    log.warning("taking the lease of %s from %s: %s", h, w, e)
                # judged by what's there now: no tasks, no long runs, nothing on the GPU and
                # 0% this moment. Not by the last readings, as the idle stop does: right
                # after a run they still show it, and the release was refused ("GPU was
                # 100% busy in the last 5 readings") though nothing was left to lose.
                why = hl and P.worker_busy(self.lab.display_name(w), {
                    "queue": hl.get("tasks"), "runs": hl.get("runs"),
                    "keep_awake": hl.get("keep_awake"), "gpus": hl.get("gpus"),
                    "gpu_processes": hl.get("gpu_processes")})
                # running, and its worker can't say what releasing it would interrupt
                # (a VM still starting has nothing on it yet)
                if hl is None and not force and power.get(h) == "RUNNING":
                    out.append(f"{h}: kept: I couldn't reach {w} to see whether it's busy. "
                               "Releasing it anyway stops it, with whatever runs there: "
                               "only once they confirm, release with force.")
                    continue
                if why and not force:
                    try:
                        await self.workers.call(w, "pool_lease", {"active": True}, retries=0)
                    except Exception:
                        log.exception("giving %s its lease back", w)
                    out.append(f"{h}: kept: it's busy ({why}). Releasing it stops it and loses "
                               "that work: only once they confirm, release with force.")
                    continue
            self.pool.release(member, [h])
            if self.events is not None:
                self.events.add("pool", f"{h} released by {name}", host=h, member=member,
                                by=asked_by)
            if power.get(h) in ("RUNNING", "STARTING"):
                r = await self.power(h, "off", f"shared VM released by {name}")
                out.append(f"{h}: released, {r}")
            else:
                out.append(f"{h}: released")
        await self._pool_changed()
        return "\n".join(out)

    async def member_secret(self, action, name, member, asked_by=None, conv=None):
        """A member's own keys for outside services (member_env.py): `list` (names and
        when received, never values), `set` (a one-time link in a DM to whoever asked, for
        the value), `delete`. A member manages their own; an admin anyone's. Delivered to
        the member's dedicated agents by the catch-up (a deploy of their hosts)."""
        from .. import member_env as ME
        if member not in self.lab.humans:
            return f"no member {member!r} in lab.yaml"
        if asked_by is not None and asked_by != member and not self.is_admin(asked_by):
            return (f"refused: only {member} themselves or an admin ({self.admins()}) may "
                    "manage their keys.")
        agents = ME.agents_of(self.lab, member)
        to = ", ".join(self.lab.display_name(a) for a in agents) or "no dedicated agents"
        if action == "list":
            have = self.intake.member_env_info(member)
            if not have:
                return f"{member} has no keys stored. They'd go to: {to}."
            return (f"{member}'s keys (values are never shown): "
                    + ", ".join(f"{n} (received {w or '?'})" for n, w in have)
                    + f". They go to: {to}.")
        if action not in ("set", "delete"):
            return "action must be list, set or delete"
        try:
            name = ME.check_name(name)
        except ME.MemberEnvError as e:
            return f"refused: {e}"
        delivery = (f"It reaches {to} with the next catch-up, in a few minutes (that "
                    "restarts those agents once they have nothing running); a stopped "
                    "machine gets it when it next starts.")
        own = [self.lab.display_name(a) for a in agents
               if self.lab.agents[a].get("host") == P.secretary_host_of(self.lab)]
        if own:                 # the catch-up never redeploys the secretary's own host
            delivery += (f" {', '.join(own)} run(s) on my own machine, which the catch-up "
                         "doesn't redeploy: an admin deploys it (offer_deploy).")
        if action == "delete":
            if not self.intake.delete_member_env(member, name):
                return f"{member} has no key {name}."
            if self.events is not None:
                self.events.add("member_env", f"{member}'s key {name} removed by {asked_by}",
                                member=member, by=asked_by)
            return f"removed {member}'s {name}. " + delivery.replace("It reaches", "Its removal reaches")
        if not agents:
            return (f"{member} has no dedicated agents, so a key would reach no one "
                    "(shared agents never get members' keys).")
        if self.slack is None or conv is None:
            return ("this needs Slack; from the console: lab secret request "
                    f"{member} env:{name}")
        where = await self._dm(asked_by or member, conv)
        if where is None:
            return "I can't DM you (no slack_user for you in lab.yaml)"
        dm, moved = where
        try:
            link, note = await self._link(member, f"env:{name}")
        except IntakeDown as e:
            return str(e)
        await self.slack.post(dm.channel, dm.thread_ts,
                              f"*{name}* for {member}'s agents ({to}): paste the value here "
                              f"(never in Slack): {link}\n{note}\nUse a key of its own for "
                              "the lab (one you can revoke), not a personal one.")
        if self.events is not None:
            self.events.add("member_env", f"{member}'s key {name}: link sent to {asked_by}",
                            member=member, by=asked_by)
        return (self._sent(f"sent the one-time link for {name}", moved)
                + ". Once it's submitted: " + delivery
                + " A key gives no network access by itself: if a sandboxed command needs "
                "to reach the service, that's a grant (an approval, or lab.yaml).")

    async def approval_timeout(self, member, minutes=None, until=None, asked_by=None,
                               call=None, tz_of=None):
        """A member's approval timeout (#77): shown, or set (`minutes`: a number, "none" or
        "default"; `until`: when the override ends). A member changes their own, an admin
        anyone's. It only ever denies, so it's changed here, not through lab.yaml."""
        if member not in self.lab.humans:
            return f"no member {member!r} in lab.yaml"
        body = None
        if until and minutes is None:
            return "`until` goes with `minutes`"
        if minutes is not None:
            if asked_by is not None and asked_by != member and not self.is_admin(asked_by):
                return (f"refused: only {member} themselves or an admin ({self.admins()}) may "
                        "change their approval timeout.")
            m = str(minutes).strip().lower()
            if m not in ("none", "default") and not m.isdigit():
                return "minutes must be a number, 'none' or 'default'"
            body = {"human": member, "by": asked_by or "the secretary", "until": None,
                    "timeout_s": None if m == "none" else m if m == "default" else int(m) * 60}
            if until:
                # the member's own time, from their Slack profile; the answer shows it in
                # both, so a mistake shows at once
                try:
                    u = dt.datetime.fromisoformat(until)
                except ValueError:
                    return "`until` must be a time like 2026-10-23T18:00"
                tz = await (tz_of or self.member_tz)(member)
                local = u if u.tzinfo else u.replace(tzinfo=tz or dt.timezone.utc)
                body["until"] = local.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
        try:
            r = await (call or _broker_timeouts)(body)
        except Exception as e:
            return f"couldn't: {e}"
        if "error" in r:
            return f"couldn't: {r['error']}"
        if body and self.events is not None:
            self.events.add("approval_timeout", f"approval timeout for {member} set to "
                            f"{minutes} by {body['by']}", member=member, by=body["by"])
        t = r.get(member) or {}
        tz = await (tz_of or self.member_tz)(member) if t.get("until") else None
        return (f"{member}'s approval timeout: {timeout_text(t, tz)}. It applies to new "
                "requests; pending ones keep theirs.")

    async def auto_mode(self, member, action="status", until=None, hours=None, note=None,
                        asked_by=None, via=None, call=None, tz_of=None):
        """A member's auto mode (#133): `status`; `on` or `off` (for good, or `until` in the
        member's own time / `hours` from now, then back to lab.yaml's); `default`
        (lab.yaml's now). In auto mode their manager decides by their permission bible on
        its own: its "auto" clauses apply, and a request it doesn't settle isn't run (the
        agent is told why) instead of waiting for them. A member changes their own, an admin
        anyone's; `via`: the manager that asked for them (the member is told at once)."""
        if member not in self.lab.humans:
            return f"no member {member!r} in lab.yaml"
        if action not in ("status", "on", "off", "default"):
            return "action must be status, on, off or default"
        body = None
        if action != "status":
            if asked_by is not None and asked_by != member and not self.is_admin(asked_by):
                return (f"refused: only {member} themselves or an admin ({self.admins()}) may "
                        "change their auto mode.")
            body = {"human": member, "by": via or asked_by or "the secretary",
                    "on": {"on": True, "off": False}.get(action, "default"),
                    "until": None, "note": note}
            if action != "default" and (until or hours is not None):
                if until:
                    try:
                        u = dt.datetime.fromisoformat(str(until))
                    except ValueError:
                        return "`until` must be a time like 2026-12-14T08:00"
                    tz = await (tz_of or self.member_tz)(member)
                    local = u if u.tzinfo else u.replace(tzinfo=tz or dt.timezone.utc)
                else:
                    try:
                        local = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
                            hours=float(hours))
                    except (TypeError, ValueError):
                        return "`hours` must be a number"
                body["until"] = local.astimezone(dt.timezone.utc).isoformat(
                    timespec="seconds")
        try:
            r = await (call or _broker_auto)(body)
        except Exception as e:
            return f"couldn't: {e}"
        if "error" in r:
            return f"couldn't: {r['error']}"
        d = r.get(member) or {}
        until_txt = ""
        if d.get("until"):
            tz = await (tz_of or self.member_tz)(member)
            u = dt.datetime.fromisoformat(d["until"])
            until_txt = (f" until {u.astimezone(tz):%a %H:%M} their time ({d['until'][11:16]} "
                         "UTC)" if tz else f" until {d['until'][11:16]} UTC on "
                         f"{d['until'][:10]}") + ", then lab.yaml's"
        src = "lab.yaml's default" if d.get("source") == "lab.yaml" else f"set by {d.get('by')}"
        if d.get("on"):
            text = (f"{self._name(member)}'s requests are in auto mode{until_txt} ({src}"
                    + (f"; {d['note']}" if d.get("note") else "") + "): their manager "
                    "decides by their permission bible, its \"auto\" clauses apply, and a "
                    "request it doesn't settle isn't run (the agent is told why; it shows in "
                    "Lab Approvals) instead of waiting for them.")
        else:
            text = (f"{self._name(member)}'s auto mode is off{until_txt} ({src}): a request "
                    "their bible doesn't settle waits for them in Lab Approvals.")
        if body:
            if self.events is not None:
                self.events.add("auto_mode", f"{member}: auto mode {action}"
                                + (f" until {body['until']}" if body["until"] else ""),
                                member=member, by=body["by"])
            if via:
                await self._tell_member(member, f"{via} changed this for you: {text}")
        return text

    # ── agents' models (#135, models.py) ─────────────────────────────────────

    def _model_targets(self, member, agent=None, which=None):
        """The agents a model request is about: `agent` (an id or name), else the member's
        workers ("workers"), managers ("manager") or both (default). Raises ValueError."""
        lab = self.lab
        if agent:
            want = agent.strip().lower()
            hit = [a for a in lab.agents if want in (a.lower(), lab.display_name(a).lower())]
            if not hit:
                raise ValueError(f"no agent {agent!r} in lab.yaml")
            if lab.agents[hit[0]].get("role") not in ("worker", "manager"):
                raise ValueError(f"{lab.display_name(hit[0])} is the "
                                 f"{lab.agents[hit[0]].get('role')}: only workers' and "
                                 "managers' models change here")
            return hit[:1]
        roles = {"workers": ("worker",), "worker": ("worker",), "manager": ("manager",),
                 "managers": ("manager",)}.get((which or "all").lower(), ("worker", "manager"))
        out = [a for a, x in lab.agents.items()
               if x.get("human") == member and x.get("role") in roles]
        if not out:
            raise ValueError(f"{self._name(member)} has no {' or '.join(roles)} in lab.yaml")
        return out

    def _model_refused(self, asked_by, agents):
        """Why `asked_by` may not change these agents' model (None if they may): their own
        agents only (a manager shared by the lab: admins only), an admin any."""
        if asked_by is None or self.is_admin(asked_by):
            return None
        for a in agents:
            x = self.lab.agents[a]
            if x.get("human") != asked_by or x.get("access") == "shared":
                return (f"refused: {self.lab.display_name(a)} isn't yours to change; only "
                        f"its member or an admin ({self.admins()}) may.")
        return None

    async def _push_model(self, aid, model):
        """Tell the agent its override now (None: back to lab.yaml's). Returns its report."""
        if self.lab.agents[aid].get("role") == "worker":
            h = await self.workers.call(aid, "set_model", {"model": model or ""}, retries=0,
                                        connect_timeout=5)
            return (h or {}).get("model")
        token = self.manager_tokens.get(aid)
        if not token:
            raise RuntimeError("no token to reach it")
        name, port = self.lab.address(aid)
        async with httpx2.AsyncClient(timeout=httpx2.Timeout(15, connect=5)) as c:
            r = await c.post(f"http://{name}:{port}/v1/model", json={"model": model},
                             headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            return r.json()

    def _model_line(self, aid, overrides, agents):
        lab = self.lab
        x, seen = lab.agents[aid], agents.get(aid) or {}
        o, d = overrides.get(aid), MD.default(lab, aid)
        line = f"- {lab.display_name(aid)} ({x.get('role')} on {x.get('host')}): "
        if o:
            line += (f"{MD.short(o['model'])}, chosen by {o.get('by')} at {o.get('since')}"
                     + (f" until {o['until']}" if o.get("until") else "")
                     + f" (lab.yaml: {MD.short(d)})")
            if not seen.get("up"):
                line += "; it's off: it gets it when it starts"
            elif (seen.get("model") or {}).get("override") != o["model"]:
                line += "; not applied yet (next round)"
        else:
            line += f"{MD.short(d)} (lab.yaml)"
        return line

    async def model(self, action, member, agent=None, which=None, model=None, until=None,
                    hours=None, asked_by=None, conv=None, tz_of=None):
        """The Claude model of a member's agents (#135): `status`, `set` (`model`, optional
        `until` in the member's own time or `hours`), `reset` (back to lab.yaml's)."""
        if member not in self.lab.humans:
            return f"no member {member!r} in lab.yaml"
        if action not in ("status", "set", "reset"):
            return "action must be status, set or reset"
        try:
            targets = self._model_targets(member, agent, which)
        except ValueError as e:
            return str(e)
        agents = ((self.latest or {}).get("state") or {}).get("agents") or {}
        if action == "status":
            o = self.models.read()
            return ("Models (they apply from each agent's next task or turn):\n"
                    + "\n".join(self._model_line(a, o, agents) for a in targets)
                    + f"\nAllowed: {', '.join(MD.allowed(self.lab))}.")
        refused = self._model_refused(asked_by, targets)
        if refused:
            return refused
        by = asked_by or "the secretary"
        if action == "set":
            try:
                model = MD.resolve(self.lab, model)
            except ValueError as e:
                return str(e)
            end = None
            if hours is not None:
                try:
                    h = float(hours)
                    assert 0 < h <= 24 * 90
                except (TypeError, ValueError, AssertionError):
                    return "`hours` must be a number of hours (up to 90 days)"
                end = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=h)
            elif until:
                try:
                    u = dt.datetime.fromisoformat(until)
                except ValueError:
                    return "`until` must be a time like 2026-10-23T18:00"
                tz = await (tz_of or self.member_tz)(member)
                end = (u if u.tzinfo else u.replace(tzinfo=tz or dt.timezone.utc))
            if end is not None:
                end = end.astimezone(dt.timezone.utc)
                if end <= dt.datetime.now(dt.timezone.utc):
                    return "that time has passed already"
                end = end.isoformat(timespec="seconds")
            self.models.set(targets, model, by, until=end)
            what = f"{MD.short(model)}" + (f" until {end}" if end else "")
        else:
            self.models.reset(targets)
            model, what = None, "lab.yaml's model"
        done, later = [], []
        for a in targets:
            try:
                await self._push_model(a, model)
                done.append(self.lab.display_name(a))
            except Exception as e:
                log.info("model of %s: not now (%s)", a, e)
                later.append(self.lab.display_name(a))
        names = ", ".join(self.lab.display_name(a) for a in targets)
        if self.events is not None:
            self.events.add("model", f"{names}: {what} (by {by})", member=member, by=by)
        out = (f"{names}: {what}. It applies from each one's next task or conversation turn; "
               "a running one keeps its model.")
        if later:
            out += f" Not reachable now ({', '.join(later)}): they get it when they're up."
        if model and "opus" in model:
            out += (" Opus uses the seat's limits faster than Sonnet: the usage meters "
                    "(dashboard, Home tab) show it.")
        if asked_by and asked_by != member:         # an admin changed someone else's
            await self._tell_member(member, f"{self._name(asked_by)} changed the model of "
                                            f"your {names}: {what}.")
        return out

    async def _tell_member(self, member, text):
        try:
            where = await self._dm(member, None)
            if where is not None:
                await self.slack.post(where[0].channel, None, text)
        except Exception as e:
            log.warning("couldn't tell %s: %s", member, e)

    async def models_round(self, state):
        """Each collector round: overrides whose time is up end (the member is told), and
        every reachable agent holds what it should (a stopped one, once it's back)."""
        for aid, v in self.models.expire().items():
            x = self.lab.agents.get(aid) or {}
            if self.events is not None:
                self.events.add("model", f"{self.lab.display_name(aid)}: back to lab.yaml's "
                                f"model ({v.get('model')} ended at {v.get('until')})",
                                member=x.get("human"))
            if x.get("human") in self.lab.humans:
                await self._tell_member(x["human"], (
                    f"{self.lab.display_name(aid)} is back on "
                    f"{MD.short(MD.default(self.lab, aid))} (lab.yaml's): your "
                    f"{MD.short(v.get('model'))} ended at {v.get('until')}."))
        overrides = self.models.read()
        for aid, want in MD.mismatches(self.lab, overrides, state):
            try:
                rep = await self._push_model(aid, want)
                state["agents"][aid]["model"] = rep
                log.info("model of %s: %s", aid, want or "lab.yaml's")
            except Exception as e:
                log.warning("model of %s (%s): %s", aid, want, e)
        state["models"] = overrides

    async def timeout_zones(self, state):
        """The members' Slack time zones beside their approval timeouts that end at a set
        time, for the web page (each looked up once)."""
        cache = self.__dict__.setdefault("_zones", {})
        for h, t in ((state or {}).get("approvals") or {}).get("timeouts", {}).items():
            if t.get("until"):
                if h not in cache:
                    z = await self.member_tz(h)
                    cache[h] = getattr(z, "key", None)
                t["tz"] = cache[h]

    async def member_tz(self, member):
        """A member's time zone from their Slack profile (users.info), or None."""
        from zoneinfo import ZoneInfo
        uid = (self.lab.humans.get(member) or {}).get("slack_user")
        if getattr(self, "slack", None) is None or not uid:
            return None
        try:
            tz = ((await self.slack.web.users_info(user=uid)).get("user") or {}).get("tz")
            return ZoneInfo(tz) if tz else None
        except Exception:
            return None

    def power_history(self, host=None, hours=48):
        """Recent power actions (who or what, when, why), oldest first: idle stops, members'
        requests in Slack or from the console, admins' force-offs."""
        if self.events is None:
            return "no event log here"
        rows = []
        for e in self.events.read(since=dt.timedelta(hours=hours), limit=2000):
            if e.get("kind") not in ("power", "ready"):     # and when each came up (#134)
                continue
            h = e.get("host") or (e.get("text") or "").split(" ", 1)[0]
            if host and h != host:
                continue
            rows.append(f"{e['at']}  {e.get('text')}")
        return "\n".join(rows) or f"no power actions{' on ' + host if host else ''} in the " \
                                   f"last {hours} h"

    async def worker_tasks(self, worker, human):
        """A worker's tasks as `human` may see them (#62): others' without their content."""
        tasks = await self.workers.call(worker, "list_tasks")
        if V.sees_all(self.lab, human):
            return tasks
        return [V.task_view(t, human) for t in tasks or []]

    async def task_result(self, worker, task_id, human):
        t = await self.workers.call(worker, "task_result", {"task_id": task_id})
        if V.sees_all(self.lab, human) or t.get("requester") == human:
            return t
        return {"error": f"task {task_id} is {t.get('requester')}'s: you can see its state "
                         f"({t.get('state')}) and owner, not its content"}

    async def request_token(self, member, asked_by=None):
        """A member's Claude-token command, by DM to them (#63). The member asking for it
        themselves gets it at once (active 5 minutes); asked by someone else (an admin, a
        notice), they get what to have ready and ask for the command when they are."""
        if member not in self.lab.humans:
            return f"no member {member!r} in lab.yaml"
        if asked_by is not None and asked_by != member and not self.is_admin(asked_by):
            return (f"refused: only {member} themselves or an admin ({self.admins()}) may "
                    "ask for their Claude token.")
        h = self.lab.humans[member] or {}
        name = h.get("name") or member
        if asked_by != member:
            text = (f"Hi {name}! Your lab agents need your Claude seat token. {PREREQUISITES} "
                    "When you have that, tell me *send my token command*: you get a one-time "
                    f"command, active for {CODE_MINUTES} minutes.")
            sent = "what to have ready; they ask for the command when they are"
        else:
            code = self.intake.request(member, "claude-token")
            if not await intake_up(self.intake_url):
                await self.announce(":warning: the secret intake failed to start (sudo "
                                    "journalctl -u lab-intake on the secretary host).")
                return "the secret intake failed to start: the admins are told; try again later"
            text = message(name, code, self.intake_url, until=self.intake.expires(code))
            sent = f"a one-time command (active {CODE_MINUTES} minutes)"
        if self.slack is None or not h.get("slack_user"):
            return f"no Slack for {member}; give them this message:\n{text}"
        im = await self.slack.web.conversations_open(users=h["slack_user"])
        await self.slack.post(im["channel"]["id"], None, text)
        return f"sent {member} a DM with {sent}"

    async def announce(self, text):
        channel = self.lab.data.get("announcements")
        if not channel or self.slack is None:
            return False
        await self.slack.post(channel.lstrip("#"), None, text)
        return True

    # ── onboarding a newcomer (onboarding.py) ───────────────────────────────────

    def onboarding_ctx(self, oid):
        """The onboarding tools' view: this one newcomer, nothing else of the lab."""
        def guard(fn):
            try:
                return fn()
            except O.OnboardingError as e:
                return f"refused: {e}"
        return SimpleNamespace(
            status=lambda: self.onboarding_status(oid),
            answer=lambda key, value: guard(lambda: (
                self.onboardings.answer(self.lab, oid, key, value),
                f"recorded {key}. " + self.onboarding_status(oid))[1]),
            confirm=lambda item: guard(lambda: (
                self.onboardings.confirm(self.lab, oid, item),
                f"confirmed {item}. " + self.onboarding_status(oid))[1]),
            skip_key=lambda name: guard(lambda: (
                self.onboardings.skip_key(self.lab, oid, name),
                f"skipped {name}. " + self.onboarding_status(oid))[1]),
            token=lambda: self.onboarding_secret(oid, "claude-token"),
            key=lambda name: self.onboarding_secret(oid, f"env:{name}"),
            save=self.state.save)

    def onboarding_status(self, oid):
        rec = self.onboardings.get(oid)
        if rec is None:
            return f"no onboarding {oid!r}"
        checklist = O.items(self.lab, rec, self.intake)
        left = [i for i in checklist if not i.done]
        # what the agent sees here it tells them itself: no "just received" turn after it
        if rec.get("greeted"):
            self.onboardings.update(oid, lambda r: r.__setitem__("seen", sorted(
                set(r.get("seen") or []) | {i.id for i in checklist if i.done})))
        return (O.table(rec, checklist) + "\n"
                + (f"Next: {left[0].what}" if left else "All done: the admins are told."))

    async def onboarding_secret(self, oid, name):
        """A one-time command (the Claude token) or link (a key on the checklist), by DM to
        the newcomer: stored under the lab id they'll have, ready for their deploy."""
        rec = self.onboardings.active().get(oid)
        if rec is None:
            return "this onboarding isn't active"
        c = O.config(self.lab)
        if name.startswith("env:") and name[4:] not in c["keys"] + c["optional_keys"]:
            return f"refused: {name[4:]} isn't on the checklist"
        if self.slack is None:
            return "no Slack: an admin runs lab secret request from the console"
        try:
            if name == "claude-token":
                code = self.intake.request(oid, name)
                if not await intake_up(self.intake_url):
                    await self.announce(":warning: the secret intake failed to start (sudo "
                                        "journalctl -u lab-intake on the secretary host).")
                    raise IntakeDown("the secret intake failed to start: the admins are "
                                     "told; try again in a while")
                text = message(rec.get("name") or oid, code, self.intake_url,
                               until=self.intake.expires(code))
            else:
                link, note = await self._link(oid, name)
                text = f"*{name[4:]}*: paste it here (never in Slack): {link}\n{note}"
        except IntakeDown as e:
            return str(e)
        im = await self.slack.web.conversations_open(users=rec["slack_user"])
        await self.slack.post(im["channel"]["id"], None, text)
        if self.events is not None:
            self.events.add("onboarding", f"{oid}: {name} link sent", member=oid)
        return "sent in this DM (a separate message): tell them to use it within 5 minutes"

    async def onboarding_turn(self, rec, conv, prompt):
        """One turn of the onboarding agent for this newcomer; returns its reply."""
        lock = self._locks.setdefault(conv.key, asyncio.Lock())
        async with lock:
            try:
                return await self.brain.turn(
                    self.onboarding_ctx(rec["id"]), conv, prompt,
                    onboarding=(rec.get("name") or rec["id"],
                                O.config(self.lab)["instructions"]))
            except Exception as e:
                log.exception("onboarding turn failed")
                return f"Sorry, something went wrong on my side ({type(e).__name__})."

    async def onboarding_tick(self):
        """Every round: greet newcomers just started, carry on when a secret arrives (it
        comes through the intake, not the chat), and tell the admins when one is done."""
        if self.slack is None:
            return
        for oid, rec in self.onboardings.all().items():
            if rec.get("dm") and (rec.get("finished") or rec.get("stopped")) and not rec.get(
                    "closed"):
                # their DM starts afresh: as a member later, not in the onboarding session
                self.state.conversation(rec["dm"], None).session_id = None
                self.state.save()
                self.onboardings.update(oid, lambda r: r.__setitem__("closed", True))
        active = self.onboardings.active()
        for u, h in list(self.slack.members.items()):
            if h not in self.lab.humans and h not in active:
                del self.slack.members[u]       # a stopped or finished onboarding: not a member
        for oid, rec in active.items():
            self.slack.members.setdefault(rec["slack_user"], oid)
            checklist = O.items(self.lab, rec, self.intake)
            done = {i.id for i in checklist if i.done}
            if rec.get("greeted") and done == set(rec.get("seen") or []) and not O.finished(
                    checklist):
                continue                        # nothing new: no Slack call, no write
            if not rec.get("dm"):
                im = await self.slack.web.conversations_open(users=rec["slack_user"])
                rec = self.onboardings.update(
                    oid, lambda r: r.__setitem__("dm", im["channel"]["id"]))
            conv = self.state.conversation(rec["dm"], None)
            arrived = [i for i in checklist if i.id in done - set(rec.get("seen") or [])
                       and (i.id == "claude-token" or i.id.startswith("key:"))]
            prompt = None
            if not rec.get("greeted"):
                prompt = ("[The onboarding just started. Greet them: who you are, that you'll "
                          "walk them through setting up, one step at a time, about 20 minutes "
                          "of their time; then the first step.]")
            elif arrived:
                prompt = ("[The lab just received: " + ", ".join(i.what for i in arrived)
                          + ". Tell them briefly it worked, then the next step. If you "
                          f"already told them, reply exactly {SILENT}.]")
            self.onboardings.update(oid, lambda r: (r.__setitem__("greeted", True),
                                                    r.__setitem__("seen", sorted(done))))
            if prompt:
                reply = await self.onboarding_turn(rec, conv, prompt)
                if reply and reply.strip() != SILENT:
                    await self.slack.post(conv.channel, None, reply)
            if O.finished(checklist):
                rec = self.onboardings.update(
                    oid, lambda r: r.__setitem__("finished", O._now()))
                await self.tell_admins(
                    f":white_check_mark: *{rec.get('name') or oid}* finished onboarding "
                    f"(lab id `{oid}`):\n```{O.table(rec, checklist)}```\nNext, for the "
                    f"admins: add them to lab.yaml, their machines and their manager's Slack "
                    f"app. Console: `lab onboarding status {oid}`.")
                if self.events is not None:
                    self.events.add("onboarding", f"{oid}: finished", member=oid)

    async def tell_admins(self, text):
        """A DM to every admin with a Slack user."""
        for hid, h in self.lab.humans.items():
            if (h or {}).get("admin") and (h or {}).get("slack_user") and self.slack:
                im = await self.slack.web.conversations_open(users=h["slack_user"])
                await self.slack.post(im["channel"]["id"], None, text)

    async def on_message(self, msg):
        rec = self.onboardings.active().get(msg.human) if self.onboardings else None
        if rec is not None and rec.get("slack_user") == msg.user:
            if not msg.private:
                reply = "Let's carry on in our DM :slightly_smiling_face:"
                if self.slack is not None:
                    await self.slack.post(msg.channel, msg.thread_ts, reply)
                return reply
            conv = self.state.conversation(msg.channel, msg.thread_ts)
            name = rec.get("name") or rec["id"]
            reply = await self.onboarding_turn(rec, conv, f"[{name}]: {msg.text}")
            if self.slack is not None:
                await self.slack.post(conv.channel, conv.thread_ts, reply)
            return reply
        conv = self.state.conversation(msg.channel, msg.thread_ts)
        lock = self._locks.setdefault(conv.key, asyncio.Lock())
        who = (self.lab.humans.get(msg.human) or {}).get("name") or msg.human
        prompt = "\n\n".join(filter(None, [
            P.layout(self.lab),         # never a remembered layout (#99)
            ("Earlier in this thread:\n" + "\n".join(msg.history)) if msg.history else "",
            f"[{who} ({msg.human})]: {msg.text}",
            "" if msg.mentioned else f"(Not addressed to you: answer only if useful from "
                                     f"you, otherwise reply exactly {SILENT}.)"]))
        async with lock:
            try:
                reply = await self.brain.turn(self.ctx(msg.human, conv), conv, prompt)
            except Exception as e:
                log.exception("secretary turn failed")
                reply = f"Sorry, something went wrong on my side ({type(e).__name__})."
        if self.slack is not None:
            await self.slack.post(conv.channel, conv.thread_ts, reply)
        return reply

    async def publish_home(self, slack_user):
        """Publish one person's Home tab."""
        if self.slack is None:
            return
        human_id = next((h for h, x in self.lab.humans.items()
                         if (x or {}).get("slack_user") == slack_user), None)
        if human_id is None:
            return
        if self.onboardings and human_id in self.onboardings.active():
            return                      # being onboarded: nothing of the lab until it's done
        admin = bool((self.lab.humans[human_id] or {}).get("admin"))
        try:
            await self.slack.web.views_publish(user_id=slack_user, view=H.view(
                V.shape(self.latest["state"], self.lab, human_id), human_id,
                self.dashboard_url, admin=admin))
        except Exception:
            log.exception("publishing the Home tab for %s failed", human_id)

    async def notices(self):
        """Once a day: credentials expiring within 14 days, and GitHub identities that
        don't work, announced."""
        today = dt.date.today().isoformat()
        path = os.path.expanduser(f"{STATE}/noticed.json")   # survives restarts (deploys)
        try:
            with open(path) as f:
                done = {k: v for k, v in json.load(f).items() if k.endswith(today)}
        except (OSError, ValueError):
            done = {}
        broken = {}                 # identity -> (its problem, the agents using it)
        for aid, a in ((self.latest.get("state") or {}).get("agents") or {}).items():
            for ident, problem in (a.get("github") or {}).items():     # #64
                broken.setdefault(ident, (problem, []))[1].append(a.get("name") or aid)
        for ident, (problem, users) in broken.items():
            key = f"github:{ident}:{today}"     # once a day per identity, however shared
            if not done.get(key):
                await self.announce(f":warning: GitHub identity *{ident}* (used by "
                                    f"{', '.join(users)}) doesn't work: {problem}")
                done[key] = True
        for cred, left in expiry_notices(self.lab):
            key = f"{cred['name']}:{today}"
            if done.get(key):
                continue
            when = "expired" if left < 0 else f"expires in {left} days"
            await self.announce(f":hourglass: *{cred['name']}* {when} ({cred['expires']}).")
            done[key] = True
        try:
            with open(path, "w") as f:
                json.dump(done, f)
        except OSError:
            log.exception("remembering today's notices failed")


async def _broker_auto(body=None):
    """GET (body None) or POST the broker's members' auto mode (#133), with the secretary's
    token."""
    import httpx2
    cfg = yaml.safe_load(_read_secret(f"{CONFIG}/broker.yaml") or "") or {}
    if not (cfg.get("url") and cfg.get("token")):
        raise RuntimeError("no broker configured for the secretary")
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {cfg['token']}"},
                                  timeout=10) as c:
        url = f"{cfg['url'].rstrip('/')}/v1/auto"
        r = await (c.post(url, json=body) if body else c.get(url))
        return r.json()


async def _broker_timeouts(body=None):
    """GET (body None) or POST the broker's members' timeouts, with the secretary's token."""
    import httpx2
    cfg = yaml.safe_load(_read_secret(f"{CONFIG}/broker.yaml") or "") or {}
    if not (cfg.get("url") and cfg.get("token")):
        raise RuntimeError("no broker configured for the secretary")
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {cfg['token']}"},
                                  timeout=10) as c:
        url = f"{cfg['url'].rstrip('/')}/v1/timeouts"
        r = await (c.post(url, json=body) if body else c.get(url))
        return r.json()


async def _broker_history(member, days):
    """The approvals history page's requests (`member`'s, or everyone's for None), from the
    broker with the secretary's token."""
    import httpx2
    cfg = yaml.safe_load(_read_secret(f"{CONFIG}/broker.yaml") or "") or {}
    if not (cfg.get("url") and cfg.get("token")):
        raise RuntimeError("no broker configured for the secretary")
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {cfg['token']}"},
                                  timeout=20) as c:
        r = await c.get(f"{cfg['url'].rstrip('/')}/v1/history",
                        params={"days": days, **({"human": member} if member else {})})
        if r.status_code >= 400:
            raise RuntimeError(r.json().get("error") or r.status_code)
        return r.json()["requests"]


async def _broker_revoke(member, rid):
    """The member the approvals page identified takes back what request `rid` granted."""
    import httpx2
    cfg = yaml.safe_load(_read_secret(f"{CONFIG}/broker.yaml") or "") or {}
    if not (cfg.get("url") and cfg.get("token")):
        raise RuntimeError("no broker configured for the secretary")
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {cfg['token']}"},
                                  timeout=10) as c:
        r = await c.post(f"{cfg['url'].rstrip('/')}/v1/requests/{rid}/revoke",
                         json={"human": member})
        if r.status_code >= 400:
            raise RuntimeError(r.json().get("error") or r.status_code)
        return r.json()


async def _activity(lab, manager, token):
    """A manager's activity right now (its status endpoint; #70)."""
    act = (await manager_status(lab, manager, token)).get("activity")
    if act is None:
        raise RuntimeError("it doesn't report its activity")
    return act


class _Quiet(uvicorn.Server):
    """A second server in the process (the managers' API): the web UI's server handles the
    signals, this one stops when told (`should_exit`)."""

    def capture_signals(self):
        return contextlib.nullcontext()


async def serve(lab_path, host, port):
    lab = load_lab(lab_path)
    mon = yaml.safe_load(_read_secret(f"{CONFIG}/monitor.yaml") or "") or {}
    role = lambda a: lab.agents.get(a, {}).get("role")     # noqa: E731
    workers = Workers({w: lab.worker_url(w) for w in mon if role(w) == "worker"},
                      {w: t for w, t in mon.items() if role(w) == "worker"}, timeout=15)
    managers = {m: t for m, t in mon.items() if role(m) == "manager"}
    bcfg = yaml.safe_load(_read_secret(f"{CONFIG}/broker.yaml") or "") or {}
    broker = (bcfg["url"], bcfg["token"]) if bcfg.get("url") and bcfg.get("token") else None
    events = EventLog(os.path.expanduser(f"{STATE}/events"))
    events.prune()
    usage = UsageLog(os.path.expanduser(f"{STATE}/usage.json"))
    sec_id = next(a for a, x in lab.agents.items() if x.get("role") == "secretary")
    logins = {(h or {}).get("tailscale_login"): hid for hid, h in lab.humans.items()
              if (h or {}).get("tailscale_login")}

    async def get_events(agent, hours, member=None):
        """An agent's events; with `member`, only theirs (their messages, their tasks)."""
        r = role(agent)
        if r == "worker":
            evs = (await workers.call(agent, "recent_events", {"hours": hours}))["events"]
        elif r == "manager" and agent in managers:
            evs = (await manager_status(lab, agent, managers[agent], hours))["events"]
        elif r == "secretary":
            import datetime as _dt
            evs = events.read(since=_dt.timedelta(hours=hours), limit=2000)
        else:
            raise ValueError(f"no log for {agent!r}")
        if member is None:
            return evs
        mine = set()
        if r == "worker":
            mine = {t["id"] for t in await workers.call(agent, "list_tasks", retries=0) or []
                    if t.get("requester") == member}
        return own_entries(evs, member, mine)

    async def get_now(agent, member=None):
        """What `agent` is doing right now (the log page's live view); with `member`, only
        their part: their turns and runs, no process list (it shows everyone's work)."""
        r = role(agent)
        if r == "worker":
            now = await workers.call(agent, "now", retries=0, connect_timeout=CHECK_CONNECT_S)
        elif r == "manager" and agent in managers:
            st = await manager_status(lab, agent, managers[agent], 0, now=True)
            if "now" not in st:     # an older manager ignores now=1: don't show it as idle
                raise ValueError("it runs an older version, without the live view")
            now = {**(st.get("now") or {}), "limits": (st.get("usage") or {}).get("limits")}
        else:
            return None
        # each reading says where it came from, as on the main page
        now["limits"] = {k: {**v, "from": v.get("from") or agent}
                         for k, v in (now.get("limits") or {}).items() if isinstance(v, dict)}
        if member is not None:
            now = {**now, "processes": None,
                   "turns": [t for t in now.get("turns") or [] if t.get("member") == member],
                   "runs": [x for x in now.get("runs") or [] if x.get("requester") == member]}
        return now

    def lab_host_ips():
        """The tailnet addresses of the lab's own hosts: agents run there, never admins."""
        import socket
        ips = set()
        for hid in lab.hosts:
            try:
                ips.add(socket.gethostbyname(lab.address_of_host(hid)))
            except OSError:
                pass
        return ips

    async def viewer(ip):
        """Who's behind this tailnet address? A person (not a tagged machine, not one of
        the lab's hosts) whose login is a member's tailscale_login in lab.yaml; else None."""
        if ip in lab_host_ips():
            return None
        try:
            p = await asyncio.create_subprocess_exec(
                "tailscale", "whois", "--json", ip, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), 10)
            who = json.loads(out or b"{}")
        except (OSError, ValueError, asyncio.TimeoutError):
            return None
        if (who.get("Node") or {}).get("Tags"):
            return None
        return logins.get((who.get("UserProfile") or {}).get("LoginName"))
    here = {aid for aid, a in lab.agents.items()
            if a.get("host") == next((x.get("host") for x in lab.agents.values()
                                      if x.get("role") == "secretary"), None)}
    units = {aid: {"worker": f"lab-worker@{aid}", "manager": f"lab-manager@{aid}"}.get(
        lab.agents[aid].get("role")) for aid in here}
    units = {k: v for k, v in units.items() if v}
    snapshot_path = os.path.expanduser(f"{STATE}/lab-state.json")
    os.makedirs(os.path.dirname(snapshot_path), mode=0o700, exist_ok=True)
    latest = {"state": None}
    try:
        with open(snapshot_path) as f:
            latest["state"] = json.load(f)
    except (OSError, ValueError):
        pass

    # uvicorn handles SIGTERM/SIGINT (a graceful shutdown); when it returns, the rest stops
    stop = asyncio.Event()

    idle = P.IdleWatch(os.path.expanduser(f"{STATE}/idle.json"))     # kept across restarts
    catch = CU.CatchUp(os.path.expanduser(f"{STATE}/catch-up.json"))  # missed deploys (#61)
    disk_alerts = DK.Alerts(os.path.expanduser(f"{STATE}/disk-alerts.json"))
    bucket = SG.Reading(os.path.expanduser(f"{STATE}/storage.json"))    # kept across restarts
    bucket_error = {"text": None}
    sec_host = lab.agents[sec_id].get("host")
    hosts_power = {}
    down_noted = {}                 # host -> the day its agents being down was announced
    rounds = {"n": 0}

    async def check_power():
        """Every few rounds: the power state of the machines the secretary may power, and
        stopping the on-demand ones that have been idle long enough."""
        for host in lab.hosts:
            if not P.powerable(lab, host)[0]:
                continue
            try:
                hosts_power[host] = {"state": await P.status(lab, host),
                                     "at": dt.datetime.now(dt.timezone.utc).isoformat(
                                         timespec="seconds")}
            except P.PowerError as e:
                hosts_power[host] = {"state": "unknown", "error": str(e)[:200]}
        power = {h: v.get("state") for h, v in hosts_power.items() if v.get("state")}
        await pool_check(power)
        for host in idle.candidates(lab, latest["state"] or {"agents": {}}, power=power):
            if hosts_power.get(host, {}).get("state") != "RUNNING":
                continue
            # still idle right now? (a task may have arrived since the snapshot, #60)
            why = await P.recheck(lab, host, workers, latest["state"], manager_activity=(
                lambda m: _activity(lab, m, managers.get(m))))
            if why:
                log.info("idle stop of %s called off: %s", host, why)
                idle.idle_since.pop(host, None)
                continue
            result = await sec.power(host, "off",
                                     f"idle for {lab.hosts[host]['idle_stop_min']} min")
            if result.startswith(("couldn't", "refused")):   # retried next round
                log.warning("idle stop of %s failed: %s", host, result)
                await P.release(lab, host, workers)
                if sec.events is not None:
                    sec.events.add("power", f"{host} off failed: {result}", host=host,
                                   action="off", why="idle stop")
                await sec.announce(f":warning: couldn't stop idle {host}: {result}")
            else:
                idle.idle_since.pop(host, None)
        today = dt.date.today().isoformat()
        for host in idle.down_too_long():           # billed, and nothing can tell if idle
            if (hosts_power.get(host, {}).get("state") == "RUNNING"
                    and down_noted.get(host) != today):
                down_noted[host] = today
                await sec.announce(
                    f":warning: {host} is running, but its agents have been down or unreachable "
                    f"since {idle.down_since[host]:%Y-%m-%d %H:%M} UTC: it can't be "
                    "idle-stopped like this. Check it (lab doctor), or its member or an admin "
                    "powers it off.")
        idle.save()
        try:                    # hosts back from a stop that missed a deploy (#61)
            await CU.step(catch, lab, latest["state"] or {}, sec_host,
                          lambda: SA.start_apply(catch_up=True), SA.apply_result, sec.announce,
                          repo=os.path.expanduser(SA.CLONE),
                          refresh=lambda c: sec.config_copy().ensure_commit(c),
                          keys=member_keys())
        except Exception:
            log.exception("catching up hosts failed")
        await intake_watch()

    async def pool_check(power):
        """Shared VMs found stopped (by anything: the provider's console, a crash) go back
        to the pool, a while after they were given (a claim starts a stopped VM); and the
        managers hear where things stand."""
        now = dt.datetime.now(dt.timezone.utc)
        for h, v in sec.pool.read().items():
            try:
                since = dt.datetime.fromisoformat(v.get("since"))
            except (TypeError, ValueError):
                since = now - dt.timedelta(hours=1)
            if (power.get(h) == "STOPPED" and now - since > dt.timedelta(minutes=POOL_GRACE_MIN)
                    and sec.pool.release(None, [h])):
                log.info("shared VM %s found stopped: back in the pool", h)
                if sec.events is not None:
                    sec.events.add("pool", f"{h} back in the pool (found stopped)", host=h)
        await push_pool()

    async def push_pool():
        """Every manager learns the shared VMs' state (its /v1/pool; an older one ignores
        it)."""
        if not lab.pools():
            return
        body = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "rows": sec.pool_rows()}

        async def one(m, token):
            name, port = lab.address(m)
            try:
                async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                              timeout=httpx2.Timeout(10, connect=3)) as c:
                    await c.post(f"http://{name}:{port}/v1/pool", json=body)
            except httpx2.HTTPError:
                pass                # off, or an older manager: it hears next round
        await asyncio.gather(*(one(m, t) for m, t in managers.items()))

    async def pool_reconcile(state):
        """Each worker on a shared VM holds the lease exactly when the VM is its member's."""
        for w, want in PL.mismatches(lab, sec.pool.read(), state):
            try:
                await workers.call(w, "pool_lease", {"active": want}, retries=0)
                state["agents"][w]["pool"] = {"active": want}
                log.info("lease of %s: %s", w, "given" if want else "taken")
            except Exception as e:
                log.warning("lease of %s (%s): %s", w, want, e)

    booting = {}                    # host -> its catch-up on boot (a task)

    def on_power_on(host):
        """Powered on by the secretary: if it missed a deploy while off, catch it up as it
        boots, before it takes work (catchup.on_boot)."""
        if not lab.data.get("auto_catch_up", True) or (
                booting.get(host) and not booting[host].done()):
            return None
        if not CU.missed(catch, latest["state"] or {}, sec_host, host,
                         os.path.expanduser(SA.CLONE), member_keys()):
            return None

        async def boot():
            r = await CU.on_boot(catch, lab, host,
                                 lambda aid, s: P.hold_for_update(workers, aid, s),
                                 lambda: P.release(lab, host, workers),
                                 lambda: SA.start_apply(catch_up=True),
                                 commit=(CU.target(latest["state"] or {}) or ("",))[0])
            log.info("catch-up on boot of %s: %s", host, r)
        booting[host] = asyncio.create_task(boot())
        return ("It missed a deploy while it was off: I update it as it starts (a few "
                "minutes more). Until then its workers refuse new tasks, saying so: send "
                "the task again once I say it's up.")

    def member_keys():
        """{host: the revision of the member keys it should run} (member_env.py)."""
        from .. import member_env as ME
        return {h: ME.revision(lab, h, sec.intake.member_env) for h in lab.hosts}

    intake_failed = {"said": False}

    async def intake_watch():
        """The intake dying while a code is open strands that code: say so, once."""
        try:
            p = await asyncio.create_subprocess_exec(
                "systemctl", "is-failed", "--quiet", "lab-intake",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            failed = await asyncio.wait_for(p.wait(), 10) == 0
        except (OSError, asyncio.TimeoutError):
            return
        if failed and not intake_failed["said"]:
            log.error("the secret intake failed")
            await sec.announce(":warning: the secret intake stopped with an error; one-time "
                               "links handed out just before don't work: ask for new ones "
                               "(admins: sudo journalctl -u lab-intake on the secretary host).")
        intake_failed["said"] = failed

    async def collector():
        while not stop.is_set():
            try:
                # the new snapshot is built whole, then swapped in at once: whatever reads
                # it meanwhile (a Home tab, the web UI, a secretary turn) never gets one
                # without its machines, shared VMs or statuses
                prev = latest["state"]
                new = keep_readings(await collect(
                    lab, workers, broker, units, managers, own=(sec_id, usage)), prev)
                await sec.timeout_zones(new)
                P.note_gpu(new)                 # a GPU is idle only after several 0% readings
                await pool_reconcile(new)       # shared VMs: leases follow the assignments
                await sec.models_round(new)     # agents' models follow the overrides (#135)
                stale = CU.stale_info(new, sec_host, os.path.expanduser(SA.CLONE),
                                      catch.gave_up, catch.blocked)
                new["hosts"] = {
                    h: {**(hosts_power.get(h) or {}), "idle_stop_min": (lab.hosts[h] or {}).get("idle_stop_min"),
                        "idle_since": (idle.idle_since.get(h).isoformat(timespec="seconds")
                                       if idle.idle_since.get(h) else None),
                        "stale": stale.get(h)}
                    for h in lab.hosts}
                new["pools"] = PL.table(lab, sec.pool.read(), {
                    h: v.get("state") for h, v in hosts_power.items() if v.get("state")})
                OV.annotate(new, lab, sec_host, prev)    # one status for all views
                new["disks"] = DK.table(lab, new)       # how full, and whose files
                new["disk_alert_pct"] = DK.threshold(lab)
                new["disk_members"] = DK.members(lab, new["disks"])
                new["storage"] = SG.view(lab, bucket.data, bucket_error["text"])
                if sec.disk_seen is not None:       # kept while a machine is off
                    sec.disk_seen.update(new["disks"])
                for text in disk_alerts.check(new["disks"], new["disk_alert_pct"]):
                    try:
                        await sec.announce(text)
                    except Exception:
                        log.exception("announcing a full disk failed")
                latest["state"] = new
                fd, tmp = tempfile.mkstemp(dir=os.path.dirname(snapshot_path))
                with os.fdopen(fd, "w") as f:
                    json.dump(new, f)
                os.replace(tmp, snapshot_path)
                if rounds["n"] % 4 == 0:        # power and idle stops: from the new snapshot
                    await check_power()
                rounds["n"] += 1
                if sec.starts is not None and sec.starts.pending():    # being powered on (#134)
                    await sec.check_starts()
            except Exception:
                log.exception("collecting the lab's state failed")
            try:
                await asyncio.wait_for(stop.wait(), COLLECT_EVERY_S)
            except asyncio.TimeoutError:
                pass

    sec_id = next(a for a, x in lab.agents.items() if x.get("role") == "secretary")
    sa = lab.agents[sec_id]
    env = {}
    seat = _read_secret(f"{CONFIG}/claude-oauth-token")
    if seat:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = seat
    workdir = os.path.expanduser(sa.get("workdir", "~/work"))
    os.makedirs(workdir, exist_ok=True)
    from .. import safefs
    safefs.pin(workdir)         # resolved once: its file operations stay there
    brain = SecretaryBrain(lab.display_name(sec_id), lab.name, workdir,
                           lab.agent_settings(sec_id), model=sa.get("model"), env=env,
                           events=events, usage=usage)
    sec = Secretary(lab, latest, workers, brain,
                    ManagerState(os.path.expanduser(f"{STATE}/chat")))
    sec.events = events
    sec.on_power_on = on_power_on
    sec.manager_tokens = managers           # telling a manager its member's machine is ready
    # being caught up: on_boot still going, or its deploy not yet seen through (#134)
    sec.booting = lambda h: CU.updating(catch, h, booting.get(h))
    sec.on_pool_change = push_pool
    slack_env = _env_file(_read_secret(f"{CONFIG}/slack.env"))
    if slack_env.get("SLACK_BOT_TOKEN") and slack_env.get("SLACK_APP_TOKEN"):
        members = {(h or {}).get("slack_user"): hid for hid, h in lab.humans.items()
                   if (h or {}).get("slack_user")}
        sec.slack = SlackIO(slack_env["SLACK_BOT_TOKEN"], slack_env["SLACK_APP_TOKEN"],
                            members, lambda human: (True, ""), sec.on_message,
                            os.path.join(workdir, "inbox"), engaged=sec.state.engaged,
                            on_home=sec.publish_home, on_action=sec.on_action)
        await sec.slack.start()

    async def notice_loop():
        while not stop.is_set():
            try:
                await sec.notices()
            except Exception:
                log.exception("notices failed")
            try:
                await asyncio.wait_for(stop.wait(), 3600)
            except asyncio.TimeoutError:
                pass

    checks = {}                     # human -> {at, agent | error}: the web UI's "check now"

    async def check_usage(human):
        last = checks.get(human)
        now = dt.datetime.now(dt.timezone.utc)
        if human not in lab.humans or (last and now - dt.datetime.fromisoformat(last["at"])
                                       < dt.timedelta(seconds=CHECK_MIN_GAP_S)):
            return
        at = now.isoformat(timespec="seconds")
        try:
            up = [a for a, x in ((latest["state"] or {}).get("agents") or {}).items()
                  if x.get("up")]
            agent = await check_seat(lab, human, workers, managers,
                                     own=(sec_id, lambda: probe_now(usage, seat)) if seat else None,
                                     up=up)
            checks[human] = {"at": at, "agent": agent}
        except Exception as e:
            checks[human] = {"at": at, "error": f"check failed: {str(e)[:300]}"}
        try:
            prev = latest["state"]
            new = keep_readings(await collect(
                lab, workers, broker, units, managers, own=(sec_id, usage)), prev)
            for key in ("hosts", "pools", "models", "disks", "disk_alert_pct",
                        "disk_members", "storage"):        # this round's: kept as they were
                if (prev or {}).get(key) is not None:
                    new[key] = prev[key]
            OV.annotate(new, lab, sec_host, prev)
            await sec.timeout_zones(new)
            latest["state"] = new
        except Exception:
            log.exception("collecting after a usage check failed")

    def state_with_checks():
        s = latest["state"]
        return {**s, "checks": checks} if s else s

    from .web import log_access
    server = uvicorn.Server(uvicorn.Config(app(state_with_checks, get_events, viewer,
                                               check_usage,
                                               access=lambda m, a: log_access(lab, m, a),
                                               shape=lambda st, m: V.shape(st, lab, m),
                                               get_now=get_now,
                                               get_history=_broker_history,
                                               revoke=_broker_revoke,
                                               sees_all=lambda m: V.sees_all(lab, m),
                                               members=[h for h, x in lab.humans.items()
                                                        if (x or {}).get("slack_user")],
                                               may_check=lambda m, h: m is not None and (
                                                   m == h or bool((lab.humans.get(m) or {})
                                                                  .get("admin")))),
                                           host=host, port=port, log_level="warning",
                                           access_log=False))
    log.info("secretary: watching %d worker(s), slack=%s, web UI on http://%s:%d/",
             len(workers.known()), sec.slack is not None, host, port)
    async def apply_watch():
        """Deployments started from Slack: post each one's result when it finishes."""
        while not stop.is_set():
            try:
                await sec.check_applies()
            except Exception:
                log.exception("checking deployments failed")
            try:
                await asyncio.wait_for(stop.wait(), 10)
            except asyncio.TimeoutError:
                pass

    async def onboarding_loop():
        """Newcomers being onboarded (onboarding.py): its own loop, since a greeting is an
        agent's turn and mustn't hold up collecting the lab's state."""
        while not stop.is_set():
            try:
                await sec.onboarding_tick()
            except Exception:
                log.exception("onboarding failed")
            try:
                await asyncio.wait_for(stop.wait(), COLLECT_EVERY_S)
            except asyncio.TimeoutError:
                pass

    async def storage_loop():
        """The lab's bucket against its quota (storage.py): measured every hour in the
        background (listing it takes a minute), when lab.yaml has `storage:`; after a
        failure, tried again in 5 minutes."""
        while not stop.is_set():
            cfg = SG.config(lab)
            if cfg is not None and bucket.due():
                try:
                    key = sec.intake.load(f"service:{cfg['key']}", "s3-key")
                    bucket.save(await asyncio.to_thread(SG.measure, cfg, key))
                    bucket_error["text"] = None
                except Exception as e:
                    bucket_error["text"] = str(e)[:200]
                    log.warning("measuring the bucket failed: %s", bucket_error["text"])
            try:
                await asyncio.wait_for(stop.wait(), 300)    # measured once it's due
            except asyncio.TimeoutError:
                pass

    tasks = [asyncio.create_task(collector()), asyncio.create_task(notice_loop()),
             asyncio.create_task(onboarding_loop()), asyncio.create_task(storage_loop()),
             asyncio.create_task(probe_loop(usage, seat, stop)),
             asyncio.create_task(apply_watch())]
    GH.env_for(lab, sec_id, root=GH.SERVICE_ROOT)   # its GitHub identity's git setup, if any
    tasks += GH.start(lab, sec_id, stop, root=GH.SERVICE_ROOT)  # an App: keep its token fresh
    api_tokens = yaml.safe_load(_read_secret(f"{CONFIG}/manager-api.yaml") or "") or {}
    api_server = None
    if api_tokens:      # managers asking for their members (api.py, #132)
        from . import api as API
        api_server = _Quiet(uvicorn.Config(API.app(sec, api_tokens), host=host,
                                           port=API.API_PORT, log_level="warning",
                                           access_log=False))
        tasks.append(asyncio.create_task(api_server.serve()))
        log.info("secretary: managers' API on http://%s:%d/", host, API.API_PORT)
    await server.serve()
    stop.set()
    if api_server is not None:
        api_server.should_exit = True
    if sec.slack is not None:
        await sec.slack.stop()
    for t in tasks:
        t.cancel()


def console_user():
    """Who ran the command: the admin behind sudo, else this user."""
    import getpass
    return os.environ.get("SUDO_USER") or getpass.getuser()


async def ask(lab_path, human, text):
    """One message to the secretary from the command line, as `human` (no Slack)."""
    from ..slackio import Incoming
    lab = load_lab(lab_path)
    mon = yaml.safe_load(_read_secret(f"{CONFIG}/monitor.yaml") or "") or {}
    role = lambda a: lab.agents.get(a, {}).get("role")     # noqa: E731
    workers = Workers({w: lab.worker_url(w) for w in mon if role(w) == "worker"},
                      {w: t for w, t in mon.items() if role(w) == "worker"}, timeout=15)
    try:
        with open(os.path.expanduser(f"{STATE}/lab-state.json")) as f:
            latest = {"state": json.load(f)}
    except (OSError, ValueError):
        latest = {"state": None}
    sec_id = next(a for a, x in lab.agents.items() if x.get("role") == "secretary")
    sa = lab.agents[sec_id]
    env = {}
    seat = _read_secret(f"{CONFIG}/claude-oauth-token")
    if seat:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = seat
    workdir = os.path.expanduser(sa.get("workdir", "~/work"))
    os.makedirs(workdir, exist_ok=True)
    from .. import safefs
    safefs.pin(workdir)         # resolved once: its file operations stay there
    # the same event log as the service: what's done from the console is on record (#41)
    events = EventLog(os.path.expanduser(f"{STATE}/events"))
    brain = SecretaryBrain(lab.display_name(sec_id), lab.name, workdir,
                           lab.agent_settings(sec_id), model=sa.get("model"), env=env,
                           events=events,
                           usage=UsageLog(os.path.expanduser(f"{STATE}/usage.json")))
    sec = Secretary(lab, latest, workers, brain,
                    ManagerState(os.path.expanduser(f"{STATE}/chat-cli")))
    sec.events = events
    sec.via = f"from the console (Unix user {console_user()})"
    print(await sec.on_message(Incoming("cli", None, "0", None, human, text, True, True)))
