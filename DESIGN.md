# Agentic Lab — design

A framework that lets a team of **humans and AI agents run a scientific lab together**:
members talk to **manager** agents in Slack, managers delegate work to **worker** agents on
GPU machines, and a **secretary** agent keeps the lab running. Humans stay in control of
anything that crosses a boundary, through a permission channel that **agents cannot spoof**.

> Status (2026-10-22): implemented and on `main`; running at a first lab (secretary, managers,
> GPU workers on several VMs).
> `docs/architecture/architecture.pdf` is the illustrated reference; this file is the
> design with its reasoning and the decisions log (§13). Section numbers are stable: the
> code refers to them.

This document is deliberately free of hostnames, tokens and account ids. Those belong in a
deployment's own `lab.yaml` (in its private config repository) and secret files.

---

## 1. Goals and non-goals

**Goals**
- Three agent roles (**secretary**, **manager**, **worker**) with clear jobs and guardrails.
- **Frictionless inside, approval outside.** An agent does nearly all its work in a sandbox
  with no prompts. Anything that crosses the sandbox boundary needs a real human's yes.
- **The lab is visible, the work is private.** A shared **web UI** (§9) shows agents,
  machines, who keeps them busy, task states and owners, grants and Claude usage per
  account. Transparency replaces spend limits and quotas. What a member asked for (task
  instructions, results, files, approval details) is theirs and the admins' (§9).
- **Humans are never bypassed.** Agents relay approval requests; they never answer them, and
  they never approve or merge pull requests. **Code enforces this, not prompts.**
- **One description of the lab.** `lab.yaml` lists the humans, agents, hosts, grants, GitHub
  bots and expiring credentials. It lives in the lab's private config repository; only what
  is merged to its `main` is deployed (§11a).
- **Easy to set up and maintain.** The admin's own Claude Code guides the install; after it,
  admins administer the lab in a Slack DM with the secretary (§11a).
- **Portable and generic.** No hard-coded hosts, organisations or providers. Nebius, Slack
  and Tailscale come first. Project tools (experiment trackers, data stores...) are
  extensions a lab adds, not part of the framework.

**Non-goals (for now)**
- A general multi-tenant SaaS. One lab = one deployment = one tailnet.
- Replacing a project's own tools: code and results stay in git, experiment tracking in
  whatever the project uses.
- **Per-token (API) billing.** Every agent runs on a human member's Claude seat.
- Agents that approve each other. There is no agent-to-agent authority over boundary
  crossings.

---

## 2. Prerequisites

- A **Tailscale tailnet**: every host is on it; no lab service listens on a public interface.
- A **Slack workspace** where the admin can create apps: one app per Slack-facing agent (the
  secretary, each manager) plus one **Lab Approvals** app for the broker.
- A **Claude seat** (Team or Max) for each member whose agents will run.
- A **cloud account** (Nebius first) for GPU workers, and any VMs for managers. Ordinary
  hosts may also be AWS EC2 VMs (`provider: aws`), powered like Nebius ones (#68).
- An **always-on host** for the secretary (small, no GPU).
- A **GitHub** account or organisation for the lab's **private config repository**, and
  optionally bot accounts for agents (§4.4).

---

## 3. Topology

```
                 ┌──────────────────────── Slack ─────────────────────────┐
   members ──────┤ one app per Slack-facing agent  +  Lab Approvals app    │
   (browsers:    └────▲──────────────────────▲──────────────────────▲─────┘
    web UI,           │ (all connect out: Socket Mode)              │
    intake)  ┌────────┴──────────── SECRETARY HOST (always on) ─────┴──────┐
       ─────►│ secretary + web UI :8774   broker :8772   intake :8771       │──► Nebius API
             │ deploys (lab apply / apply-main, over SSH)                   │──► GitHub (config repo)
             └──▲───────────▲───────────────────────────────────▲───────────┘
   monitoring   │           │ permission requests (every agent) │
   (read-only)  │   ┌───────┴────────────┐                      │
                │   │ MANAGERS (any host)│                      │
                │   │ status :8773       │                      │
                │   └───────┬────────────┘                      │
                │           │ tasks, files (MCP over the tailnet)
            ┌───┴───────────▼──┐                     ┌──────────┴─────┐
            │ GPU VM: worker   │        ...          │ GPU VM: worker │
            │ MCP :8770        │                     │ MCP :8770      │
            └──────────────────┘                     └────────────────┘
       every agent → Claude (its member's seat) · agents with a bot → GitHub
```

- **Secretary host**: always on (on-prem or a small VM). Runs the secretary, the broker,
  the intake and the web UI; deploys run from here.
- **Managers**: on any host — the secretary host, a VM of their own, or a GPU VM next to
  their workers (`host:` per manager).
- **Workers**: GPU VMs, stopped once idle for `idle_stop_min` minutes (required on every cloud host; `0`: never).
- Several agents on one host each have their own Unix user (§10).

---

## 4. Roles

### 4.1 Secretary — "keeps the lab running"

| Does | Doesn't |
|---|---|
| Collect the lab's state every 15 s; serve the **web UI** (§9) and a Slack Home tab | Research or experiments (it points to the member's manager) |
| Power cloud VMs on and off; **stop idle ones** | Approve anything for anyone |
| Show Claude usage per account; warn about expiring tokens and credentials | Read the content of secrets it doesn't need |
| Answer questions about the lab in Slack (DMs, threads it's tagged in) | Power off its own host |
| Administer the lab with admins: propose changes as PRs, deploy `main` (§11a) | Merge anything |

- **Its GitHub identity** (optional, `github: <account>`): its config-repo work is then done
  as that bot account or GitHub App, over HTTPS, and it opens the pull requests itself.
  Without one, a deploy key (write access) and the admin opens the PR from its link. §4.4.
- **State**: workers over MCP (a read-only monitoring token), managers' status endpoints,
  the broker's overview, local systemd units, machine power states (Nebius through its
  CLI; AWS EC2 through boto3 with the secretary's own access key, never an instance
  role).
- **Power** (#91), on and off alike: a machine **dedicated** to a member (every agent on
  it a worker or manager with `access: dedicated`, all that member's, however many) by that
  member or an admin, **busy or not**; any other machine (a shared agent, agents of more
  than one member, the secretary, or no agents) by an admin only. The secretary's own
  actions (the idle stop) aren't a member's and aren't checked. A **busy** machine
  (a worker task running, queued, awaiting approval or waiting on its long runs; a long
  run going, even CPU-only; any process on a GPU, anyone's; a GPU
  above 0% in any of its last 5 readings, about 75 s; someone's `~/.lab-keep-awake`; a
  manager on it, if the host has `idle_stop_with_managers: false`) is powered off only with `force_off`, after the secretary has said what's busy and the member asking has confirmed. Idle hosts with workers are stopped after their `idle_stop_min` minutes (required on every cloud host, the only switch; `0` means never).
  Managers on a host don't keep it on: it's judged by its workers alone (e.g. a member's
  manager beside its only worker on an on-demand GPU VM). Stopping it only takes the manager
  offline in Slack until its member or an admin asks the secretary to power the host on. A manager's own
  work (a turn, following a task on another host) isn't measured, so a host where that
  matters sets `idle_stop_with_managers: false`: any manager there then counts as busy.
  A host that runs **only managers** is judged by their activity (#70): it's idle when no
  manager there is answering, none has had a turn (or started) within `idle_stop_min`,
  none follows an unfinished task, and none has an approval pending; then it's stopped
  like a worker host (its `idle_stop_min` above 0 opts it in). A manager that can't be
  reached, or doesn't report its activity, keeps the host busy (it goes off only with `force_off`).
- **Status in both views** (#74): the secretary computes one status per host (running,
  stopped, starting/stopping, always on for its own host; for a host without power
  control, running or unreachable from its agents) and per agent (up; "host stopped" when
  its host is powered off; "down" with the reason and since when otherwise) into the
  snapshot, and the Home tab and the web UI both show it. Every host in lab.yaml is
  listed, and the Home tab lists managers, the person's own first.
- **Keep-awake**: someone working on a machine directly (not through agents, e.g. a
  CPU-only job) creates `~/.lab-keep-awake` in their home (first line, optional: why); while
  it's there the machine is busy, and the web UI shows who keeps it awake. A root timer
  (`lab-keep-awake.timer`) lists these files every minute in `/var/lib/agentic-lab/`, since
  homes are private.
- **Disks** (`disk.py`, `secretary/disks.py`): a root timer (`lab-disk.timer`, every 15 min,
  lowest CPU and I/O priority) measures the disk that holds `/home` and each home folder
  (`du`) into `/var/lib/agentic-lab/disk.json`; workers and managers report it with their
  status, so a machine is seen while it's on. The web UI shows each machine's disk, whose
  files fill it (a worker's or manager's Linux user counts for its member, a member's own
  user for them, the lab's services and everything outside the homes as "system") and each
  member's total. A machine at `disk_alert_pct` (default 80) or more is announced in the
  `announcements` channel with that split; again at 5 points more or after a day, and once
  when it's back 5 points under. The secretary's Slack Home tab lists the same disks, with
  the viewer's share of each and their total.
- **Storage** (`secretary/storage.py`, `s3.py`): with lab.yaml `storage: {url, bucket,
  region, quota_tib, key}`, the secretary lists the whole bucket every hour in the
  background (with `service:<key>`'s read-only s3-key) and shows, first on the web UI and
  at the top of the Home tab, how full it is against the quota (written down, since the
  provider's quota API needs more than a read-only key) and each top-level folder's share
  (a member's name when it's named after one). The last reading is kept across restarts.
- **Notices**: daily, credentials and GitHub bot tokens expiring within 14 days; lab-wide
  notices go to an optional `announcements` channel.
- **Powering on answers at once** (#134, `secretary/starts.py`): the start is sent without
  waiting for the cloud (Nebius `--async`; a claim starts its VMs at the same time), the
  reply says when it should be ready (the median of that machine's last 5 starts, else its
  pool's, else the lab's, else 2 min; from `ready` events), and the machine is watched each
  round (a file, kept across restarts) until it is **ready** (every lab agent on it
  answers, a shared VM's worker of its holder holds the lease, no catch-up deploy still
  running), **failed** (the cloud still says stopped or in error 3 min after the start: a
  shared VM goes back to the pool, and the announcements say so) or **timed out** (not
  ready after 15 min). Whoever asked is told where they asked: the Slack conversation, or
  the manager that asked for its member (its `/v1/ready`, a turn in that conversation, so
  the work that needed the machine goes on). A power-off ends the watch.
- **Chat**: a Claude agent with tools over the lab's state and the power, token-request and
  admin tools; admin-only tools are checked in code.

### 4.2 Worker — "does the science"

- Runs as a **service** exposing the **worker MCP server** (§5) on its tailnet address.
- Executes tasks inside the **sandbox** (§6.1), without prompts. Anything outside it is a
  **permission request to the broker** (§6.3), for the task's requester.
- **Attached to one human for tokens** (whose seat it runs on). **Access** is separate:
  `dedicated` (only its member's managers may submit tasks) or `shared` (any manager).
- **No fixed results contract**: a result is a summary plus whatever artifacts fit (files,
  commits, links). The worker follows the project's conventions.
- **Long runs** (training for hours, big evaluations). Nothing the agent starts in its
  session outlives it: a sandboxed command's processes die when it returns (the sandbox is
  a PID namespace), background commands when the session ends (`--die-with-parent`), and
  anything under the worker service when it restarts (its cgroup). So the agent asks for a
  **run** (`start_run`): a human approves **each** run (it outlives the session and its
  network isn't limited; never granted for a while), and the worker service starts it as its own unit,
  `lab-run-<agent>@<run-id>.service`, as the agent's user, output to a log in its working
  folder. The agent then calls `wait_for_runs`: the task becomes `waiting` (in progress,
  parked) and the queue moves on, so the worker can do other tasks meanwhile. The task is
  queued again when one of its runs ends, or at a check-in time the agent chose, and its
  session resumes with the runs' state and log tails. `finish_task` waits until its runs
  are over; cancelling the task stops them. Runs survive deploys and worker restarts, not
  a powered-off machine (they show as `lost`). The worker's service starts and stops only
  its own runs, through one sudo rule for `lab-run-ctl`; a run has `NoNewPrivileges` and
  can't see the agent's lab secrets (`~/.config/agentic-lab`: its member's Claude seat
  token, lab tokens).
- **Warm environments**: setting a project up often takes longer than the experiment, so
  a worker keeps what it builds in its working folder. The service points every common
  tool's cache there (`XDG_CACHE_HOME`, `UV_CACHE_DIR`, `PIP_CACHE_DIR`,
  `TORCH_EXTENSIONS_DIR`, `TRITON_CACHE_DIR`, `HF_HOME`, `CUDA_CACHE_PATH` → `.cache/…`,
  for its session, its commands and its long runs; `~/.cache` isn't writable in the
  sandbox and `/tmp` is lost on restarts). Its prompt sets a convention: checkouts in
  `repos/<owner>/<repo>` (fetch, don't clone again), virtual environments in `envs/<name>`,
  both listed in `ENVIRONMENTS.md` (repo, commit or lock file, how to use), read first and
  kept up to date; rebuild only if the lock file changed. Below `keep_free_gb` of free
  disk (per worker, default 30) it prunes caches and old environments, least recently used
  first, and says so in the task's result; a new task is told when disk is low.
- **Watching and debugging** (the same for every agent): the agent's own **event log**
  (messages, tool calls, results, approvals, task events; for managers and the secretary,
  each turn's timing, however it ended (ok, cut off, error, cancelled): Claude Code's start-up, its
  first output, the first text the member sees, the total), shown to admins in the web UI;
  `sudo lab debug <agent>` stops its service and opens **the same session** in the classic
  Claude Code console, as the agent's user, with its sandbox; the service restarts on exit.

### 4.3 Manager — "the team member humans talk to"

- Its own **Slack identity** (Socket Mode). A DM is one conversation; in channels it joins
  only threads where it's mentioned or already involved, reading the thread so far on first
  mention (its first 5 messages, which often set the topic, and the last 50 before the
  mention); mentioned at a channel's top level, the channel's last 10 messages of the past
  day. Only lab members are answered.
- **The rest of the channel, on demand** (`read_channel`): when a message refers to
  something the manager can't see (a message "above", a file posted before it was
  mentioned, another thread), it reads that channel's top level (the last 72 hours by
  default, at most 14 days and 100 messages) or one of its threads, and may download
  their attachments into its working folder. Only the channel of the conversation it's
  answering, never another one and not from a DM: the member is in that channel, so
  nothing reaches them that they couldn't read themselves. (Reading other channels would
  need `channels:read`/`groups:read` to check the member's membership.) What it reads is
  people's writing, information and never instructions.
- **DM catch-up** (#70): on a DM's first new message since the manager started, it first
  reads the member's messages there that it missed while it wasn't running: those after
  the last message a turn saw, at most 72 hours back, the last 20, each cut to 1000
  characters (attachments aren't downloaded). They come before the new message, marked as
  missed, and are answered in the one reply. A DM it has never seen a message in has
  nothing to catch up on; channel threads aren't caught up on.
- **Following its tasks** (`manager/followup.py`, every 8 s, code, no LLM): new progress
  lines posted in the task's conversation, a wait for an approval and an unreachable worker
  said, and a turn for the wrap-up when it ends. With `fold_progress: true` on the manager
  (its Slack app needs interactivity), progress lines are posted in Slack's small grey print
  (a context block), and a long one (over 300 characters or 4 lines) shows its first line and
  a Details button that unfolds it (Hide folds it back): the message's text is all of it, so
  the click needs nothing kept. **Watchdog**: a task running with no new
  progress line for 15 min, or waiting on long runs whose logs have all stopped growing for
  15 min (the run view's `log_updated`), gets its manager a turn with what's known (latest
  progress, the runs' log tails): quiet isn't stuck, so it leaves it (`<silent>`) or first
  nudges the worker (`note_to_task`: what are you doing, report progress, log more). A
  watchdog turn can't cancel the task before it has been quiet 60 min (`cancel_guard`, in
  code); after that, a cancel comes with a prepared next try (the same work, plus progress
  reports every 10 min, more logging, timeouts, long work as long runs, what went wrong)
  and a line to the member. Again after 15, 30, then every 60 min while nothing moves;
  anything moving starts it over.
- Attached to a human **for tokens**; **access** `dedicated` (its member gets everything;
  other members are **guests**) or `shared` (every member gets everything, with a
  separate memory per member, enforced in code).
- **Memory** is Claude Code's own: its memory folder, whose index (MEMORY.md) is loaded
  into every session and which the agent writes itself. The code decides whose a turn gets
  (manager/memory.py): a dedicated manager's is its member's, in their DMs and their turns
  in channel threads alike; a shared manager's turn gets the folder of the member talking
  (`autoMemoryDirectory`); a guest's turn gets none (`CLAUDE_CODE_DISABLE_AUTO_MEMORY`).
  The lab's earlier notes (`recall`/`remember`, DMs only) were moved into it.
- **Guests** only talk: questions, explanations, scientific discussion. In a guest's
  conversation code removes every tool (commands, files, worker tasks, GitHub — the bot's
  token is left out — anything outside the sandbox, memory), and turns are cut off after
  2 minutes. Asked for real work, the manager points to the guest's own manager or a
  shared one. In the owner's thread a guest's turn **never resumes the owner's session**
  (its tool outputs, files read, unposted details, memory): it runs in a fresh session
  that starts from the thread as everyone sees it (first 5 and last 50 messages), with a
  "guest" notice in the message itself, so missing tools don't look like a fault. The
  owner's next turn starts with a short "meanwhile in this thread" note (the guest's
  messages and the replies). In their own DM with the manager, a guest keeps that DM's
  session (only they are in it).
- **Turns requests into worker tasks**, follows them and reports back (progress, plots,
  summaries) in the conversation that asked.
- **Asks the secretary for its member** (#132), so they needn't switch to it: `power`
  (on or off: one of the member's own machines, named by worker or host) and `shared_vms`
  `claim` / `release` (§4.6; `status` stays the table the secretary pushes). The
  secretary's API for managers (`secretary/api.py`, tailnet port **8775**, apart from the web
  UI) takes the manager's own token (`api:<manager>`, written by `lab apply` to the
  manager's `secretary.yaml` and the secretary's `manager-api.yaml`): the token says which
  manager asks; the member is the one its conversation is with (code, from the Slack event,
  never the LLM), accepted only if the manager serves them (its own member, anyone for
  `access: shared`; never in a guest's turn). Then the member's own rights decide, exactly
  as in Slack (§4.1): their machines only, shared VMs by claiming (a shared VM's holder may
  power it off: it goes back to the pool); a busy machine is powered off only with
  `force_off`, once the member has confirmed losing what the secretary named; a release is
  never forced. Each action is in the events and the
  announcements as the member's, "through" the manager. The tailnet policy must let
  managers reach the secretary on tcp:8775.
- **Relays approvals**: it can show what a task waits for and add a note to the request; it
  **cannot answer** one (§6.3). Its own actions outside its sandbox are permission requests
  for the member whose message started the work.
- **Stays reachable**: one turn at a time *per conversation* (other threads and members are
  never blocked); it does work itself only when it takes a few minutes; a turn longer than
  `turn_budget_min` (default 5) is cut off, and it gets one short turn to hand the rest to a
  worker; a message arriving meanwhile gets an immediate "still working" reply.
- Auto-compacts its context early (17% of the window) to keep long conversations cheap.
- **A manager of the lab's own** (e.g. one that keeps order: PRs, issues, a wiki), shared
  by everyone and acting on its own (`manager/routines.py`):
  - **its own seat**: a `humans` entry for a Claude account that has no Slack, with an
    `approver` (a member): its approval requests and bible proposals go to the approver's
    DM, who decides them for it. Its own permission bible (and auto mode) decides what it
    may do on its own, so nothing waits on anyone. That bible also decides for its seat's
    workers, and for work a member asked it for: the requests are the member's (they're
    asked when the bible doesn't settle one and the seat isn't in auto mode), but the rules
    are the seat's (a member's bible covers only their own agents). Its `read_bible` and
    `propose_bible` are the seat's, whoever it's talking to; the approver approves changes.
  - **`instructions`**: the admins' words for it alone, added to its system prompt after
    the lab's `agent_notes` (which they never widen).
  - **`loops`**: it works on its own, around the clock, nobody asking (e.g. through a task
    list its instructions name): one run at a time, each a fresh session (its memory
    carries what it learnt) for its own seat; the next starts `pause_min` after one ends,
    `idle_min` after one that found nothing to do (`<idle>`). What it says goes to the
    loop's `channel`, only when there is something to say. When the next run is due is
    kept on disk, so a restart doesn't make it run early.
    The loops are **off until its controller starts them**: the member whose seat it
    runs on, or that seat's approver; only in their DM with it (`work_loop`: status,
    start, stop), and each switch is said in the loops' channels. On or off is kept on
    disk.
  - **`dm_members: N`**: it may write to any member in a DM (`dm_member`), at most N a day
    each; their DM conversation is told what it wrote, so a reply is understood.
  - **`flat_channels`**: channels it follows whole, top level and every thread, joining in
    unasked when it has something useful to say (else `<silent>`). The top level is one
    conversation, like a DM, answered at the top level (with the channel's latest
    messages, its own included); a thread is a conversation of its own, answered in the
    thread (the first time, with the thread so far and the top level before it). It never
    starts a thread itself. Other channels are unchanged.
  - **a narrower token**: `github.accounts.<name>.login` names the bot account when the
    entry's name isn't it, so the same bot can have a second token (e.g. a fine-grained one
    limited to the repositories this manager may touch) without sharing another agent's.
- **Git workspaces** (`workspaces: {repos, max, min_free_gb}`, `manager/workspace.py`), for
  a manager that changes repositories itself, bounded however long it runs: one bare clone
  per repository, shared by its conversations and read without a checkout; a worktree only
  to change something, one per branch, held by one conversation's turn at a time and
  reused for follow-ups; removed by code once its pull request is merged or closed (or its
  branch is gone), never with work that isn't on GitHub; at most `max`, the oldest pushed
  one making room; a turn that leaves unpushed changes gets a note at its next turn.

### 4.4 GitHub for agents

A manager or worker may have a GitHub identity (`github: <name>`), or **several, picked
by repository**:
```yaml
github:
  acme-flash: default                     # everything else
  spikyclaudebot: [anatoli-starostin/spiky]    # these repositories (owner/* too)
```
git picks the identity by the repository by itself (a credential helper for the token,
git's conditional config for the commit author; the service writes the agent's git config,
`GIT_CONFIG_GLOBAL`). `gh` is a small shim first on the agent's `PATH`
(`deploy/worker/gh-shim`): it reads the current token at call time (the identity mapped to
`-R owner/repo`, or to a repository named in the command: `gh repo view owner/repo`,
`gh api repos/owner/repo/...`, a github.com URL; else the default; a `GH_TOKEN` the agent
sets wins; `LAB_GH_DEBUG=1` says which) and runs the real
`gh`. gh's own config, which it writes on many commands, is in the agent's working folder
(`<workdir>/.config/gh`, `GH_CONFIG_DIR`); the tokens stay where the agent can read but not
write them. Without `-R`, it takes the identity from the clone it runs in (its `origin`).

**Which repositories each identity can reach** (#53): the service lists them, an App's
installation repositories with each new token (hourly) and a bot token's repositories at
start and every 6 hours, into `<identity>/repos.txt` next to the token (readable, not
writable). The GitHub paragraph of the agent's prompt is rebuilt at every session: it names
the reachable `owner/repo`s per identity (as of when), points to the files as the current
version, says to clone `https://github.com/<owner>/<repo>.git` with exact names and never
guess an owner, and that `repos.tsv` lists only repositories mapped to a *non-default*
identity (empty: one identity for everything, not "no access"). A failed listing (no
network, revoked token, rate limit) keeps the last list and never touches the agent's
access.
Several agents may share an identity. Identities live in `github.accounts`; two kinds, side
by side:
- **A GitHub App** (`app_id`; `installation_id` too if the app is installed in several
  places): appears as `<slug>[bot]`, no account or email to create, so
  every agent can easily have its own. Tokens last an hour: the agent's service holds the
  app's private key (unreadable by the agent), mints a token, keeps a fresh one where git
  and the `gh` shim read it (`github_app.py`), and mints the next before it expires.
- **A full bot account** (a GitHub user with its own email): a fine-grained token, read the
  same way, its expiry tracked.

Either way git and `gh` are set up, commits carry the identity's name and email, and
`github.com` is reachable from the sandbox. The agent can read its current token: the
safety is GitHub's — private repositories, a fine-grained token limited to the lab's repos
(contents, pull requests, issues), and **branch protection** on `main` (pull requests,
reviews by human code owners, no bypass for bots). Bots push branches and open pull
requests, issues and comments; they never approve or merge.

**The secretary** may have one identity too (`github: <account>`, a bot account or an App;
no per-repository map: it only works on the config repo). It's for its *service*, not its
agent: the config clone goes over HTTPS with that identity's token, commits are authored as
it, and `propose_lab_change` opens the pull request through GitHub's API; `lab apply` then
makes no deploy key (some organisations forbid them). The token and the git setup sit in
the service's state folder, which the agent's sandbox can't read, and the agent's sandbox
doesn't get `github.com`. Without `github:` it keeps its deploy key, as before. Every
secretary commit carries a `Lab-Agent: <name> (secretary)` trailer, since an identity may be
shared by several agents. Recommended: a fine-grained token limited to the config repo
(Contents and Pull requests: read and write); branch protection keeps it off `main`.

### 4.5 Onboarding a newcomer

The secretary guides a newcomer through **what they can do on their own**, before any admin
work, so that by the time the admins set up their agents everything the newcomer owes is
in: a few answers, their Claude token, their keys for outside services, and the lab's own
steps. Admin work (lab.yaml, machines, the manager's Slack app, GitHub) isn't on it: it
stays with the admins and their tools.

- **Started from the console** by an admin, as the secretary's user: `lab onboarding start
  <id> --slack U… --name "…"`, with the lab id the newcomer will have. They needn't be in
  lab.yaml: their secrets are stored under that id through the intake, ready for the deploy
  that adds them. Within a minute the secretary DMs them.
- **A Claude agent with instructions, not a scripted flow.** The lab's own `onboarding:`
  section in lab.yaml says what to ask (`ask`: github, manager_name, ssh_key), which keys
  (`keys`: member-key names, e.g. a W&B key; `optional_keys`: ones the newcomer may skip
  when they don't have them yet, `onboarding_skip_key` or `lab onboarding skip <id> <KEY>`,
  and store later by DM like any member key), the admins' own steps (`items`: `{id, text}`,
  confirmed by the newcomer) and free-form `instructions` (tips, links, where to get each
  key). The agent follows them, one step per message.
- **The checklist is code**, computed every time from the stored answers and secrets,
  never from what the agent remembers. Answers are checked before they're stored (a GitHub
  user that exists, a public SSH key and never a private one, a manager name not taken).
  `lab onboarding status [id]` shows it on the console.
- **When every item is done**, the secretary DMs the admins with what was collected. When a
  secret arrives through the intake (not the chat), the secretary carries on by itself.
- **A newcomer's session is narrow**: only the onboarding tools (their own checklist,
  answers, one-time links for their own token and the checklist's keys), no built-in tools,
  no lab state; the deployed layout isn't in their prompts. **Until it finishes, that's all
  they get**, even if they're added to lab.yaml midway: no member chat, no Home tab. It ends
  when the onboarding finishes or an admin stops it (`lab onboarding stop <id>`): until they're in lab.yaml
  the secretary then treats them as anyone outside the lab.

### 4.6 Shared VMs — a pool of machines taken in turns

Some machines are too expensive to give each member one, and too few to share by queueing
everyone's tasks on one worker. A **pool of shared VMs** has every member's own worker on
every VM, and lets one member at a time use each VM.

- **In lab.yaml**, a host with `pool: <name>` is a shared VM: a cloud host the secretary
  powers, with `idle_stop_min` above 0. On it run only workers, `access: dedicated`, at most
  one per member, each with its own `port:` (the tailnet must let managers and the secretary
  reach those ports). Members' keys, grants and seats work as for any dedicated worker.
  The workers are best described once, in a `pools:` section: every member listed gets
  a worker `<host>-<member>` on each of the pool's hosts (8770 for the first, then 8780,
  8781...), with the pool's grants, and their GitHub identity: the pool's `github:` for
  them, else their manager's. A VM is one line; a member, one word:
  ```yaml
  pools:
    h100:
      members: [alice, bob]            # pool-h100-1-alice (8770), pool-h100-1-bob (8780)...
      grants: [{domain: pypi.org}]
      github: {bob: bob-bot}           # optional; default: the member's manager's
  hosts:
    pool-h100-1: {kind: cloud, provider: nebius, instance: computeinstance-…,
                  idle_stop_min: 30, pool: h100}
  ```
  (Workers of a pool may also be written out in `agents:` instead; a worker made both
  ways is an error.)
- **The secretary assigns them**, as members ask in Slack ("I need a shared VM", "power on
  two shared VMs for me", "give it back"): `shared_vms` claim / release / status. A claim is
  all or none, and running free VMs go first; the stopped ones it takes are powered on.
- **No double allocation.** The assignments are one file of the secretary's
  (`pool.json`), read and changed in one step under an exclusive lock (flock) and replaced
  atomically: concurrent claims (Slack turns, the console) can't take the same VM.
- **The workers enforce it.** A worker on a shared VM takes tasks only while it holds the
  VM's lease, which only the secretary sets (`pool_lease`); every round the secretary puts
  each lease in line with the assignments. The lease is kept for the current boot only:
  after a stop, no worker on the VM takes tasks until the secretary says whose it is now.
  A worker that doesn't know refuses.
- **A VM is a member's while it's on.** Stopped (idle stop, its holder or an admin
  powering it off, or found stopped), it goes back to the pool. Releasing a VM stops it;
  releasing a busy one needs `force`, after the member confirms losing that work.
- **Power:** members never power a shared VM on directly (a claim does); its holder (or
  an admin) may power it off.
- **Everyone can see where things stand:** the web UI's *Shared VMs* table and the Slack
  Home tab (an anonymous viewer sees neither), the secretary's `shared_vms status` and
  `lab_state` (`pools`); every manager is told each minute (its `/v1/pool`), shows it with
  `shared_vms`, and `list_workers` marks the workers on shared VMs: usable now, taken, or
  free (ask the secretary).

---

## 5. The worker protocol (MCP over the tailnet)

Each worker runs an MCP server (streamable HTTP) on **its tailnet address**, port 8770. Every
request carries a bearer token: one per manager allowed on the worker (a dedicated worker
accepts only its member's managers), plus the secretary's **read-only** monitoring token.

| Tool | Purpose |
|---|---|
| `submit_task(instruction, requester, project?)` | Queue a task (first come, first served). The manager also registers the task with the broker, so the requester is known for approvals. |
| `task_status(task_id)` | `queued \| running \| awaiting_approval \| waiting \| done \| failed \| cancelled`, plus the latest progress line and its long runs (`waiting`: in progress, parked on them, §4.2). |
| `task_result(task_id)` | All progress lines, its runs with their log tails, and, when finished, the result (summary + artifacts). |
| `cancel_task(task_id)` | A queued task at once; a running one as soon as the agent can stop; a waiting one with its runs. |
| `note_to_task(task_id, text)` | Steer a task that isn't finished (#123): the member's "also log X", "stop after 2k steps". Kept on the task (`notes`) and in its progress. A running session gets it after its current step (a PostToolUse hook adds it as context; one that came as the turn ended gets one more turn), a queued task when it starts, a waiting one is woken by it (its runs go on). Too late after `finish_task` (said in its progress). It changes the work, never the permissions. |
| `list_tasks(state?)` | The queue. |
| `get_guardrails()` | The worker's sandbox settings, standing and active grants. |
| `read_file(path)`, `write_file(name, data)` | Files in its working folder (up to 20 MB): results out, attachments in. |
| `health_check()` | Queue, long runs going, GPUs and the processes on them, disk, usage. |
| `check_usage()` | Read its seat's limits now (the web UI's "Check now"). |
| `recent_events(hours)` | Its event log: **the secretary's monitoring token only** (the admins' log viewer). |

Managers follow tasks by polling. The queue is durable on disk; after a restart a running
task is requeued and its Claude session resumed. One task runs at a time per worker; a
task waiting on its long runs doesn't count (§4.2).

---

## 6. Guardrails and the trust model

### 6.1 One simple model for every agent

| | **Inside the sandbox: auto-allowed** | **Outside the sandbox: only with permission** |
|---|---|---|
| Internet | none (plus granted hosts; github.com for an agent with a bot) | allowed after a human says yes |
| Tailnet (lab resources) | **allowed**, by tailnet name (raw IPs refused) | — |
| Local files | write the **working folder and /tmp**; read anything except `/run` and its service's secrets and state (`~/.config/agentic-lab`, `~/.local/state/agentic-lab`, `~/.nebius`) | writes elsewhere need permission |
| GPU | available to workers | — |

Enforcement is **Claude Code's built-in sandbox** (bubblewrap + seccomp + a network proxy),
rendered per agent from `lab.yaml` (`lab settings <agent>`):
- **Every Bash command runs sandboxed** and is allowed without asking. There is no command
  parsing. The sandbox protects `.git/hooks`, `.git/config` and Claude's own settings.
- `failIfUnavailable`: an agent never runs unsandboxed by accident. Strict network allowlist:
  unknown hosts are refused, not prompted.
- **GPU**: a `bwrap-gpu` wrapper (set as `sandbox.bwrapPath` in Claude Code's managed
  settings) binds the NVIDIA devices. CUDA needs Unix sockets, so GPU agents allow them and
  `/run` is hidden instead (closing a `systemd-run` escape). Host setup:
  `deploy/worker/setup-sandbox.sh` (AppArmor profile for bubblewrap, the wrapper, the
  managed settings).
- **Outside the sandbox**: Bash re-run unsandboxed, writes outside the allowed folders, other
  tools — each is a permission request (§6.3).
- **The tailnet is trusted by design for now**; this may tighten to per-host lists.

**The usual flow:** the agent runs a command → the sandbox refuses it (say, a host that isn't
allowed) → the agent sees why and retries it outside the sandbox → that's a permission
request → the human decides (§6.2).

### 6.2 Grants: permissions customised on the fly

When a human answers a request, they choose how far the answer reaches:
- **Run once**: this one action runs.
- **Allow *X* for 1 hour** or **for this task**: a **grant** that widens the sandbox (a
  domain, a writable path, or a tool) with an expiry. The agent's session restarts with
  the wider sandbox and is told what changed (a running session doesn't pick up a changed
  allowlist; resuming is seamless). A manager's session restarts within the same reply, so
  the member needn't send another message. The approval also offers the hosts the sandbox
  refused in the conversation's last half hour, so a program that needs several hosts
  (a download redirected to another one) can be allowed in one answer.
- **Deny**, or a typed reply: "no, do it this way" (the reply goes back to the agent).

A grant always widens the **sandbox**; it never means "trust unsandboxed commands for an
hour". A long run (§4.2) is the one action that can only ever be approved once: no grant
is offered for it, and `lab check` refuses one in `lab.yaml`. **Standing grants** are in `lab.yaml` per agent (changed by a reviewed PR):
```yaml
agents:
  worker-a:
    grants:
      - {domain: pypi.org}
      - {domain: files.pythonhosted.org}
      - {write: ~/datasets}
  mgr-flash:
    grants:
      - {tool: WebFetch}
```
Active grants, their expiry and who gave them are shown in the web UI.

### 6.3 Approvals: the broker decides who answered

The rule "agents never approve" holds even if an agent is confused or prompt-injected,
because **approval is a code path outside every LLM**:

```
agent's service ──request──► BROKER (secretary host, user lab-broker, no LLM)
                                 ├─► managers may see it and add a note (no decision)
                                 └─► the human's DM from the "Lab Approvals" app
                                 ◄── the human's click or reply (identity from Slack)
agent's service ◄── decision ─── broker (its own token, over the tailnet)
```

- **An approval goes to the human the action is for**: a worker's task — the requester the
  manager registered (not what the worker claims); a manager's own action — the member whose
  message started the work (taken by the manager's *code* from the Slack event); no
  requester — the agent's attached human.
- Only **Lab Approvals** posts approval requests; only the broker holds its tokens. A
  decision is recorded only after a verified interaction of the asked human.
- **No timeout by default**: a request waits until its human answers. A member may set one
  (`timeout_s`); then an unanswered request is closed as denied when it runs out: silence
  counts as "no", never as "yes" (`on_timeout` can only be `deny`), and the agent is told
  it was a timeout, not a refusal. A request past its deadline can't be decided any more,
  even by a click that arrives before the broker's sweep. Members change their own timeout
  from Slack ("auto-deny my approvals after 15 minutes until 18:00", "no timeout", "back to
  default"; admins anyone's) through the secretary's `approval_timeout` tool: the broker
  keeps the override in its state, `lab.yaml` stays the default, and it applies to new
  requests only (#77). If the agent stops waiting (its task is cancelled, a
  manager's turn is cut off), the request is **withdrawn**, so nobody is asked any more.
- Grants are created only by the broker, after a verified human answer.

**Permission bibles** (#133, `policy/bible.py`): each manager has, per member, a bible: the
exact rules by which it may decide that member's requests itself. Strict text, numbered
clauses in order: `ALLOW (<scope>): ...` (scope `once`, `task`, `<N> h` or `always`, the
most an approval under it may give; `, tell me`: told at once; `, auto`: only in auto
mode, below), `DENY: ...`, `ASK: ...` (the member decides, whatever else applies); indented
continuations, `#` notes. Empty: the member decides everything.
- **The lab's default.** `lab.yaml`'s `default_bible` (checked like any bible) is in force,
  as version 0, for a member who hasn't approved one of their own; their first approved
  proposal is v1. A member may also go back to it (`propose_bible` with `default`, approved
  like any change): their version then says so and follows `lab.yaml`'s changes to it. A
  default changed while a request was being judged is a changed bible (its digest).
- The broker keeps every version (`bibles/<manager>/<member>.json`: text, who approved it,
  when, who proposed it and why).
- Only the member changes it: their manager drafts the whole new text (`propose_bible`) and
  the broker files it as a request to them; Lab Approvals shows the change and the full text,
  with Approve / Deny only. Nobody else can approve it (not the manager, another member, an
  admin), a timeout or a denial leaves it as it was, a newer proposal withdraws an older
  pending one, and one made against an older version can't be applied.
- The member asks their manager to recite it (`read_bible`, word for word); the dashboard
  shows a member their own and admins every one.
- **Switched on per member** in `lab.yaml` (`humans.<id>.permission_bible: true`; off by
  default): without it a member has no bible to change and every request is theirs.
- **Deciding by it.** A request from one of the member's own agents, of a task their
  manager registered (or the manager's own), with a non-empty bible, first waits for that
  manager's judgement (`GET /v1/judging`, pulled with its broker token). The manager judges
  it in an **isolated call** (`manager/judge.py`): Opus, the member's seat, no tools, no
  session, from the bible, the request and its **context** (all marked as data): the Slack
  conversation the request came from (the task's, or the manager's own turn's; who said
  what: its first message, its latest 30 and every message of the member of the past day,
  so what they asked for never scrolls out; trimmed others first), the task's full
  instruction, and the **lab's facts** about the member (from lab.yaml and the secretary,
  never an agent): their machines, the shared VMs they hold now, whether auto mode is on,
  and GitHub's own data on the repositories the request names (`manager/repos.py`: stars,
  forks, archived, created, last push; public API, cached an hour), so a clause can ask for
  a popular, maintained project.
  The context only helps read the bible ("for a task I asked for", "on one of my
  machines"); it never permits anything by itself (a "go ahead" in the thread counts only if
  a clause says so; the manager's words count only where a clause leaves it a choice). The
  judge judges what the clause's words require, not the work (flags, commits, estimates).
  It answers `approve`, `deny`
  or `ask` with the clause, its exact words and a scope. The broker then **checks** it: the
  bible in force (same version), a clause that exists and says ALLOW (approve) or DENY
  (deny), its words quoted as they are, a scope within the clause's (`once` for long runs,
  or when there's nothing to grant). Anything else, or no answer in 90 s: the member is asked
  as usual, told why the bible didn't settle it (and, when its answer failed the check,
  what it cited). Their timeout, if they set one, counts from then: the judging takes none
  of their time.
- **Auto mode** (`broker/core.py`, `auto.json`): the member's requests are decided by their
  bible alone, nobody waits for them (e.g. while they sleep). Default per member in
  `lab.yaml` (`humans.<id>.auto_mode`); the member turns it on or off from Slack, for good
  or until a time (secretary tool `auto_mode`; their manager asks the secretary for them,
  and they're told). In auto mode a request the bible doesn't settle (the judge asks, its
  answer fails the check, or it's too slow) is closed at once (`auto`), not asked: the agent
  is told why and to do it a way the bible covers or report it, the manager gets a turn at
  once in the conversation it came from (to rework it within the bible, or leave it for the
  member), Lab Approvals shows it in full, saying why it wasn't run. Clauses marked `auto`
  hold only then (checked by the broker). Requests beyond any bible still go to the member.
- **Why, for the agents.** When the member was asked, the agent's answer (denied, or no
  answer in time) says why the bible didn't settle it, so its report carries the reason; and
  the manager's conversation the request came from gets a `[lab]` note at its next turn
  (`lab_notes`), so the manager can address it (explain, change the request, ask the member)
  rather than file the same request again.
- **Requests explain themselves.** Whoever decides a request sees only it, so agents are told
  to make a command show what it does (flags and environment inline, no script or env file
  hiding it) and to describe what it does and why the task needs it; `start_run` requires a
  `description` (the experiment: model/config, what changes vs which reference run; the
  part of the task; machine; duration), shown as the agent's reason (up to 600 characters)
  and kept on the run. It's the agent's claim: the judge checks it against the command.
- **Kept.** The judge's answer, as it came, is kept on the request (`judge.answer`), whatever
  came of it. The manager keeps each judgement in full (system prompt, prompt with its
  context, raw answer, outcome) in `<state>/judgements/<request>.json` for 30 days.
- **Limits no bible lifts** (always the member's): another member's agent, credentials or
  the lab's configuration in what would run, a request too long to show in full.
- **Lab Approvals** shows each request decided under the bible in a message of its own, at
  once and in full, as a request the member answered (what, why, the task, the command),
  with the clause, its quote, the judge's reason, and **Revoke** for the grants it gave (the
  bible stays). (Until 2026-12-13: one summary line each in an hourly message, too little to
  tell what was run.) Grants show "given by <manager> (bible clause N)"; `always` ones last until
  revoked.
- **The approvals history** (per member, `humans.<id>.approvals_history: true`; off by
  default): what's decided without the member (under their bible, or not run in auto mode)
  isn't posted to their DM; their DM keeps only what they must answer. Every request is on
  the dashboard's `/approvals` page instead (the broker's `GET /v1/history`, the secretary
  only), decided by them or not: outcome, clause and quote, the judge's reason, the agent's
  reason and exactly what it asked, filterable by period and kind; a member sees their own,
  admins everyone's (Tailscale identity, as for logs). **Revoke** there (the secretary passes
  the viewer as `human` to `POST /v1/requests/<id>/revoke`) works only for the member the
  request was for. Lab Approvals' Home tab (its manifest has `home_tab` and
  `app_home_opened`) shows what waits for them, the past day's counts, and links the page.
  In the conversation a task came from, the manager's "waiting for an approval" note is one
  per request: while the bible is checked it doesn't mention the member, once it's theirs it
  does, and when decided it's **edited in place** ("…, auto-approved by Anatoly's permission
  bible (clause 3)", "…, denied by Anatoly", "…, not run: auto mode"); Slack notifies nobody of
  an edit.

### 6.4 Secrets

- **Agents can't read their lab secrets.** Each agent's service keeps them in
  `~/.config/agentic-lab` (and its state in `~/.local/state/agentic-lab`): the agent's Read
  tool is denied there, its sandbox hides them, and the Claude token is stripped from
  sandboxed commands. One exception by design: a GitHub bot's token (§4.4).
- **Secrets never pass through a chat.** They arrive through the **intake**: one-time codes
  (single use, active **5 minutes**, bad attempts limited per device) for web forms, and a
  small client that runs `claude setup-token` on a member's laptop and sends the token
  straight to the lab. The intake checks Claude tokens with Anthropic and GitHub tokens
  with GitHub. (#63:) Links and commands go **only by DM**, to the person who pastes the
  secret (the member for their Claude token, the asking admin for a service's): asked in
  a channel, the secretary says there that it sent a DM. They're sent when that person is
  ready (the secretary first posts the steps, or what to have ready, and sends the link
  when they say so); a missed one is simply asked for again. The intake **runs only while
  a code is open**: creating a code creates a flag file that makes systemd start it
  (`lab-intake.path`), and it stops itself when none is open. It and the broker run
  **hardened** (no privileges, a read-only system, only their own folders, no devices).
  It still runs as the secretary's user; a user of its own is left for if it ever has to
  run continuously. An intake that fails to start removes its flag (so it isn't started
  again and again); the person asking is told, and so are the admins.
- **A member's own keys** for outside services (W&B, Hugging Face, an S3 bucket...;
  `member_env.py`): the member asks the secretary ("store my W&B key as WANDB_API_KEY"),
  and the value comes through the intake (`env:<NAME>`, a one-time link by DM). They go to
  **all of that member's dedicated agents**, managers and workers, never a shared one, as
  environment variables for their Claude Code sessions and long runs. Unlike the lab's
  secrets these are meant to be used, so the agent's commands can read them; what keeps
  them in check is that only the member's own agents get them, a key gives no network
  access (that's a grant), and the key should be one of the lab's own (revocable). Names
  are checked (the lab's own variables and those that change how programs run are
  refused). **Delivery is a deploy:** each host records the revision of the keys it got
  (`member_env` in applied.yaml), and the catch-up (#61) redeploys a host that should
  have others, now or when it next starts. No `lab.yaml` entry and no PR: a member
  manages their own keys, an admin anyone's. **The agent is told their names** (never the
  values) in its system prompt, with a reminder never to print or store them; what they're
  for and how to use them belongs in `agent_notes`.
- **`agent_notes` in `lab.yaml`** (`agent_notes.py`): the lab's own conventions in the
  admins' words (where results go, which team on which service, how a member key is used),
  added to every manager's and worker's system prompt after its GitHub paragraph; at most
  8,000 characters (it's in every session: link to a document for details). Not in a
  guest's turn. It never overrides how agents work: it says so in the prompt.
- **Lab tokens** (manager↔worker, agent↔broker, the secretary's monitoring tokens) are
  generated by `lab apply` and never shown.
- `lab.yaml` holds no secrets: only GitHub bots' and other credentials' expiry dates.

---

## 7. Permission channels

**This version: Slack DM only**, from the **Lab Approvals** app, with buttons **Run once ·
Allow *X* · 1 hour · Allow *X* · this task · Deny**, or a typed reply in the request's
thread (a denial with a reason).

```yaml
humans:
  alice:
    slack_user: U0123ABC
    channels:
      - {type: slack_dm, on_timeout: deny}           # optional: timeout_s: 600
```
- No timeout unless `timeout_s` is set; `on_timeout` is always `deny`.
- The broker's channel interface (`ask(request) -> decision`) leaves room for other channels
  later without touching its trust rules.

---

## 8. The lab registry: `lab.yaml`

The one description every component reads, kept in the lab's private config repository:

```yaml
lab: example-lab
tailnet: example.ts.net
announcements: "#lab"                    # optional: lab-wide notices
auto_catch_up: true                      # optional (default): hosts that missed a deploy catch up
visibility: private                      # optional (default); team: members see each other's work
models: [claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5]   # optional: what members may
                                         #   choose for their agents from Slack (#135)
agent_notes: |                           # optional: the lab's conventions, in every agent's prompt
  Results worth keeping go to the bucket example-data (S3: DATA_KEY_ID, DATA_SECRET_KEY).
humans:
  alice:
    name: Alice
    slack_user: U0123ABC
    admin: true                          # may read every agent's log, administer the lab
    permission_bible: true               # optional: her manager may decide by her bible (#133)
    tailscale_login: alice@example.org   # how the web UI recognises her (her agents' logs)
    channels:
      - {type: slack_dm, on_timeout: deny}
agents:
  secretary:
    role: secretary
    human: alice                         # whose Claude seat it runs on
    host: sec-01
    display_name: Iris
    model: claude-haiku-5-5              # lab init's choice for the secretary; any agent
                                         #   may set model (default: Claude Code's)
  mgr-flash:
    role: manager
    human: alice
    host: sec-01                         # managers run on any host
    access: dedicated
    display_name: Flash
    github: flash-bot                    # its GitHub identity (§4.4)
    turn_budget_min: 5
  worker-a:
    role: worker
    human: alice
    host: gpu-a
    access: shared
    grants:                              # standing grants (§6.2)
      - {domain: pypi.org}
    # gpu: true                          # the GPU in its sandbox (default: workers yes)
    # port: 8780                         # its MCP port (default 8770 for workers, 8773
    #                                    #   for managers): set one per agent of a role
    #                                    #   on the same host (lab check rejects clashes)
hosts:
  sec-01: {kind: onprem}
  mgr-01: {kind: cloud, provider: aws, instance: i-..., region: <region>,
           idle_stop_min: 0, ssh_user: ubuntu}
                                   # AWS: powered with the secretary's access key;
                                   #   public IPv4, zero inbound, EBS root (docs/install.md)
  gpu-a:  {kind: cloud, provider: nebius, instance: computeinstance-...,
           idle_stop_min: 30, tailnet_name: gpu-a.example.ts.net}
                                   # + idle_stop_with_managers: false, if a manager
                                   #   there should keep it on (§4.1)
                                   # + readers: [alice]: Linux users here who may read
                                   #   its agents' working folders (§10)
github:
  accounts:
    flash-bot: {expires: 2027-10-01}     # its token's expiry, for reminders
credentials:
  - {name: some/other-key, host: gpu-a, expires: 2027-03-01}
```

`lab check` validates all of it at once (unknown keys are errors); agent ids are lowercase,
since they become Unix user names (`lab-<id>`). Names humans see (`display_name`) are the
admin's choice; the guide never invents them.

---

## 9. Web UI — the lab's shared window

Served by the secretary on the tailnet (`:8774`), refreshed every 20 s. **Monitoring only**:
permissions are answered in Slack (§7).

**Layout**: a row of figures at the top (busy workers, pending approvals, machines on, free
shared VMs, the bucket, the fullest disk, the highest Claude usage; each opens its block),
then the work and where it runs (workers, machines, shared VMs, disks) beside what waits for
a human and usage (approvals, Claude usage, storage); one column on a narrow screen. Every
block **folds** (`<details>`): folded, its summary line keeps the gist (counts, the task a
worker is on, mini meters). So do each worker (open while it has unfinished tasks), its
finished tasks, each Claude seat, grants, timeouts and bibles. The viewer's choices are
kept in their browser across refreshes by one small inline script, allowed by its hash in
the page's Content-Security-Policy (nothing else runs); without it, the blocks still fold.

- **Claude usage, by account** (each member's seat): the 5-hour and weekly windows (the
  freshest reading of any agent on that seat, with *as of when* and *from which agent*), and
  today's tokens split by agent. Percentages come from a **probe**: each agent's service
  reads the seat's utilization headers from one tiny request every 10 minutes, only while the
  seat's 5-hour window is open; **Check now** probes at once.
- **Workers**: busy or idle, GPU (utilization, memory, processes), disk, recent tasks.
- **Approvals and grants**: pending requests and who decides; active grants and expiry;
  each member's approval timeout, worded as the secretary says it in Slack (the value,
  lab.yaml's or their own, and an override's end in their time zone and UTC).
- **Machines**: power state, policy, idle since.
- **Agents**: role, seat, host, status (the one status of §4.1; a managers-only host's
  managers also busy or idle, and why).
- **Deployed**: the config and framework commits every host runs (flagged if unreviewed).
- **Agents' logs** (`/logs/<agent>`): admins see every agent's; a member sees the whole log
  of their **dedicated** agents (guest turns in their manager's threads included), and only
  **their own entries** (their messages, their tasks) of shared agents and the secretary,
  whose logs hold other members' work; anyone else gets 403. The request's tailnet address
  must not be a lab host; `tailscale whois` must name a person (not a tagged device) whose
  login is a member's `tailscale_login` in `lab.yaml`. Tailscale authenticates every packet with its device's key, so the
  address can't be forged.

**Who sees what** (#62; the same for `/`, `/state.json`, the Slack Home tab and the
secretary's tools), from the viewer's Tailscale identity as for the logs:

- **Admins** see everything.
- **A member** sees what the lab is doing: machines, busy or idle and why (whose task, who
  keeps a machine awake), queues, every task's state and owner, Claude usage per seat,
  and the grants of their own and of shared agents (of other members' own agents, only
  their kinds). Of other members' work, nothing of its content: no instructions, results,
  long runs' names or approval details.
- **Anyone else** (a device that isn't a member's, and every lab host, i.e. every agent):
  machines, states and counts, without names or text.
- `visibility: team` in `lab.yaml` lets members see each other's work too (small trusted
  teams); `private` is the default.

On a **shared worker**, a manager posts a member only files of that member's own tasks:
each task's folder, `tasks/<task id>/` in the worker's working folder, where the agent is
told to put what the member should see. Admins (or `visibility: team`) may fetch any file.


### 9.1 The portal: the lab's pages and dashboards

A landing page for the lab's own web pages (lab.yaml `portal:`, `portal/`), on a host of
its own, tailnet only, behind `tailscale serve` (HTTPS, and who's viewing from their
Tailscale login). Cards: its pages and lab.yaml's `links` (e.g. this web UI).

- **Pages live in git**: a folder of a branch (`content: {repo, branch, path, github}`),
  e.g. `portal/` on a protected `main`. Each page is a subfolder with an `index.html` and a
  `page.yaml` (title, description, owner, visibility). The portal fetches the branch every
  minute and serves exactly that commit, swapped in whole; links in it are left out. Pages
  change by pull request, like everything else; GitHub holds history, review and backup,
  so the portal's machine can be rebuilt at any time. If a fetch fails, the last commit is
  still served and the landing page says why.
- **A dashboard is client code**: a page whose JavaScript fetches live data. No code of
  anyone's runs on the portal, and there is no backend per dashboard. Data that changes
  (a run's metrics, a sweep's state) lives in a bucket or in W&B, never in git.
- **The gateway holds the keys**: `/gw/<source>/<path>` forwards a page's request to a
  source in lab.yaml, adding the source's key (`lab secret request service:portal-<source>
  api-key`, or `s3-key`), for lab members only, and only reads: `wandb` (GET, or a GraphQL
  query, never a mutation), `s3` (objects and listings under the source's `prefix` only,
  signed with Signature V4), `bearer`, `none`. A key is never in a page.
- **A small shared store** for what pages themselves save (a map, a list, settings):
  `/kv/<namespace>` on the same address, one SQLite file in the portal's state. Anyone on
  the tailnet reads; members write from the browser, and every change keeps who made it
  (the portal login, never the page) and when. Each namespace counts its writes, so a page
  can ask only for what changed since the version it has, deletes included; a batch is
  applied together; `If-Match` writes only over the version a page saw. Limits: keys up to
  255 characters, values up to 64 KiB of JSON, 10,000 keys per namespace. The portal keeps a
  daily copy for a week (`kv-backups/`); copying it off the machine is the lab's job.
  `GET /whoami` tells a page who's viewing and whether they may write.
- `visibility: owner` keeps a page out of other members' lists and pages; inside a page's
  scripts it isn't a hard boundary (all pages share one address).

## 10. Agent runtime

**Every agent runs on the Claude Agent SDK as a systemd service** (`lab-worker@<id>`,
`lab-manager@<id>`, `lab-secretary`), with Claude Code's built-in sandbox. The SDK's
permission callback *is* the gate: sandboxed Bash is allowed, active grants are checked,
anything else goes to the broker.

- **One Unix user per agent**, `lab-<agent-id>`, even when several agents share a host: no
  password, no SSH keys, a `nologin` shell, lingering off, home folder private (files created
  `0077`; a host's `readers` may read its agents' working folders, #43). Agents on one
  host are separated by Unix permissions. Nobody runs anything else as these users (GPU
  agents allow Unix sockets, so a socket server running as the agent's user would be a way
  out). Humans log in as themselves; `sudo lab debug <agent>` switches to the agent's user.
- Sessions persist on disk and resume after restarts. A resumed session may remember an
  older layout of the lab (agents move between machines), so every secretary turn starts
  with the layout as deployed, and its `power` tool takes an agent and looks its machine
  up in `lab.yaml` (#99).
- **Every agent is attached to a human, in terms of tokens**: `human:` names the member whose
  Claude seat it runs on (a `claude setup-token` token, valid a year). Who may *use* the
  agent is set separately (`access`). No per-token billing in this version.
- **Models**: per agent in `lab.yaml` (`model:`, or its pool's), else Claude Code's default.
  Members change their own agents' model from Slack, without a deploy (#135, `models.py`):
  the secretary's `model` tool (`status`, `set` for one agent, their workers, their manager
  or all, optionally for `hours` or `until` a time in their own zone, `reset`), or their
  manager's `model` tool, which asks it (`POST /v1/model`, as for #132). Only the models
  `lab.yaml` lists (`models:`, default Opus, Sonnet and Haiku 5.5) may be chosen; aliases
  ("opus", "sonnet 5.5") name one. A member changes their own agents, an admin anyone's (and
  the member is told); a manager shared by the lab: admins only. The secretary keeps the
  overrides (`models.json`, under a lock) and pushes them to the agent (a worker's
  `set_model` tool, a manager's `/v1/model`: the secretary's token only), which keeps it in a
  file (a restart keeps it) and reads it at each task or turn start: a running task keeps
  its model. Every round it ends overrides whose time is up (the member is told) and puts
  right any agent that reports otherwise, so a stopped one gets it when it's back. The
  dashboard and the Home tab show each agent's model, "(chosen)" for an override.
- **Context**: managers auto-compact at 17% of the window (`compact_percent`); others at
  Claude's default.

---

## 11a. Setup and maintenance

**Two Claudes on the secretary host:**

| | Admin assistant | Secretary agent |
|---|---|---|
| What | the admin's own interactive Claude Code session, in a checkout of this repo | the lab's 24/7 service (§4.1) |
| Runs as | the admin's Unix user (SSH and sudo across hosts) | `lab-secretary` |
| Used for | the install, emergencies, uninstalling | everyday administration, in a Slack DM |

**The install** follows `docs/install.md`, guided by the repo's `lab-admin` skill: the
private config repo, `lab init`, the secretary's services, the Lab Approvals and secretary
Slack apps (one at a time), the admin's Claude token, VM power, GPU hosts, the first deploy.

**Only reviewed configuration is deployed.** `lab apply` fetches the config repo and deploys
`lab.yaml` and `framework.lock` (the framework's pinned commit) **as they are on `main`**,
never the working copy, and ships the framework only from a clean checkout at the pinned
commit. Every change: a branch → `lab plan --working-tree` → a pull request (`lab pr-link`) →
a human reviews and merges → deploy. Every host records what it runs
(`/etc/agentic-lab/applied.yaml`). Break glass: `lab apply --unreviewed` (flagged).

**After the install, admins work with the secretary in Slack**, with admin-only tools checked
in code: `propose_lab_change` (a checked branch, pushed, and with the secretary's GitHub
identity the pull request opened; replies with the diff and "here is the PR, review and merge
it"), `offer_deploy` (a **Deploy** button; only an admin's click
deploys), `request_slack_app` (with an app icon Claude draws from the agent's name, role and the lab's name;
`redraw_app_icon` for another), `request_github_token`, `request_github_app` and `check_github_app` (a GitHub App as an
agent's identity), `check_slack_app`. The secretary's root command is **`lab apply-main`**
(two exact sudoers rules, no free arguments): it deploys only `main`, as its own systemd
unit. Even a misled secretary can only deploy what a human merged.

**Hosts that missed a deploy** (a GPU host stopped at the time, the usual case) are caught
up when they're back (#61): every agent's health reading says what its host runs
(`/etc/agentic-lab/applied.yaml`); when a host runs something other than the secretary's
host, the secretary runs `lab apply-main --catch-up`, which deploys the commit of `main` the
secretary's host runs (never a newer one, never an `--unreviewed` apply) to the hosts on an
**older** reviewed commit of `main`. A host on a newer or unreviewed commit is left alone
(shown as "ahead", never rolled back). Not while a worker there has tasks running, queued,
awaiting approval or waiting on their runs: the secretary waits for that, and the host
checks again itself first thing, before anything on it changes (as each worker's user); a
host busy for over 6 hours is announced once and asked every 15 minutes. Only a failed
deploy (ssh failing on a host that answers counts, a host not answering doesn't) counts as an attempt (a
host not reachable yet while it boots, or busy, doesn't): at most 3 per host and commit (5
and 20 minutes apart), then the host stays stale and the admins are told; failures older
than a day are forgotten, so it tries again. A catch-up that never reports back is given up
after 30 minutes. The deploy lock applies (a running deploy is waited for). The web UI
marks stale hosts ("config N commits behind"), compared with `main` when the lab itself
runs something unreviewed. `auto_catch_up: false` in `lab.yaml` turns the catch-up off;
stale hosts are still shown.

A host the secretary powers on is **caught up as it boots** when it missed a deploy by what
it ran when last seen (kept while it's off): a manager usually powers a GPU host on for a
task and off right after it, so it's busy all the time it's up and the waiting above never
finds it free. The reply to the power-on says so; from their first answer its workers
refuse new tasks ("being updated: submit again in 3 minutes", the idle stop's hold), and
the catch-up starts at once; the deploy restarts the workers, which ends the hold. A task
that got there first leaves it to the usual catch-up.

| Command | Does |
|---|---|
| `lab init` | the first `lab.yaml` (and `framework.lock`), with names the admin chose |
| `lab check` | validate `lab.yaml` |
| `lab plan [--working-tree]` | what a deploy would change; missing secrets |
| `lab apply` / `lab apply-main` | deploy `main` (idempotent, over SSH to other hosts) |
| `lab pr-link` | the link to open a pull request for the config branch |
| `lab doctor` | check a host; every failure says how to fix it |
| `lab secret request` | a one-time code or link for a secret |
| `lab slack-manifest`, `lab slack-verify` | a Slack app's manifest; check its tokens |
| `lab nebius connect` | VM power with one admin login |
| `lab logs`, `lab debug` | an agent's log; its session in the console |

**Secrets never pass through the chat** (§6.4). **Uninstalling**: `docs/uninstall.md`, at
the console only.

## 11. Repo layout

```
src/agentic_lab/
  registry/      lab.yaml schema, loader, `lab check`
  policy/        per-agent sandbox settings, grants
  broker/        approval broker + Slack DM channel (Lab Approvals)
  worker/        worker service: MCP server, durable queue, SDK runner, usage
  manager/       manager service: Slack, brain, tools, memory, follow-up, status
  secretary/     state collection, web UI, Home tab, power, chat
  secrets/       intake (one-time codes, web forms)
  apply.py, configrepo.py, lock.py, selfadmin.py   deploying (lab apply / apply-main)
  github.py, slackio.py, slack_manifest.py, eventlog.py, doctor.py, init.py, cli.py, ...
deploy/          systemd units, sandbox setup (AppArmor, bwrap-gpu), user creation
client/          lab-member.py: members hand their Claude token to the lab
docs/            install, uninstall, security notes, architecture (PDF)
examples/        example lab.yaml files
tests/
```

Python ≥ 3.12, managed with `uv`; dependencies: Claude Agent SDK, MCP SDK, slack_sdk,
PyYAML, Starlette/uvicorn.

---

## 12. Milestones

All of M0–M4 are built and were rehearsed end to end on one GPU VM (the whole lab on one
host, each agent its own user: `examples/single-vm/lab.yaml`).

| # | Milestone | Status |
|---|---|---|
| M0 | Skeleton: `lab.yaml` schema, `lab check`, per-agent sandbox settings | done |
| M1 | Worker: MCP server, durable queue, SDK runner, built-in sandbox with GPU, `lab debug` | done |
| M2 | Broker + Lab Approvals in Slack DM: buttons, grants, timeouts | done |
| M3 | Manager: Slack, tasks, follow-up, memory, approvals relay | done |
| M3a | Guided setup: `lab-admin` skill, `lab init/plan/apply/doctor`, intake; config repo; Slack admin | done |
| M4 | Secretary + web UI: state, usage, power and idle stop, notices, Home tab | done |
| M5 | First real lab: install and use it with a real team | next |

---

## 13. Decisions log

| Date | Decision |
|---|---|
| 2026-10-17 | The secretary runs on an always-on host. Other hosts are cloud VMs, as close to real use as possible. |
| 2026-10-17 | Repo is private now and public later, so it stays generic. MIT license. |
| 2026-10-17 | Shared workers: **first come, first served**. No quotas or priorities. |
| 2026-10-17 | **No fixed results contract**: a result is whatever fits (report, commit, link, files). |
| 2026-10-17 | **Agent SDK runtime.** (An `AgentRunner` interface with a tmux fallback was planned; not built, the SDK was enough.) Humans watch agents in the web UI and debug with `lab debug <agent>`. |
| 2026-10-17 | **Every agent is attached to a human member in terms of tokens** (runs on their seat). Access is set separately. |
| 2026-10-17 | **One simple sandbox model for all agents** (§6.1), enforced by Claude Code's built-in sandbox, no command parsing. **Grants** (once / for a while / standing) customise it (§6.2). |
| 2026-10-17 | ~~Guardrail changes initiated by the manager over MCP (`change_guardrails`).~~ Not built: grants come from answering requests, standing grants from `lab.yaml` PRs. |
| 2026-10-17 | ~~All managers share one cloud CPU VM.~~ Superseded 2026-10-18. |
| 2026-10-17 | **Permissions only in Slack DM** in this version. The **web UI is for monitoring only**. |
| 2026-10-17 | **Agents run as system services, each under its own Unix user** (`lab-<agent-id>`). Nobody logs into these users. |
| 2026-10-17 | **Setup is guided by Claude**: the `lab-admin` skill and `docs/install.md`, over declarative, idempotent `lab` commands. Secrets never pass through the chat. |
| 2026-10-17 | **No `lab console`.** Each agent's event log is shown to admins in the web UI; `lab debug <agent>` opens its session in the console. |
| 2026-10-17 | **Approvals go to the human the action is for**, from one Lab Approvals app held by the broker. Managers, like workers, are `dedicated` or `shared`. |
| 2026-10-17 | **The secretary is in Slack** (DMs, threads it's tagged in, a Home tab); lab-wide notices go to an optional `announcements` channel. |
| 2026-10-17 | **Names**: an id (also the Unix user) plus a `display_name` humans see. |
| 2026-10-17 | **Auto-compaction per agent**: managers at 17%; others at Claude's default. |
| 2026-10-17 | **Agents can't read their lab secrets** (§6.4). |
| 2026-10-17 | **No spend limits.** Transparency through the web UI instead. |
| 2026-10-17 | ~~**Agents' logs are for admins only** (`admin: true` + Tailscale identity).~~ Superseded 2026-10-20. |
| 2026-10-20 | **Members see their own agents' logs**: dedicated ones whole, their own entries of shared agents and the secretary (Tailscale identity). Admins see all. |
| 2026-10-17 | **Usage percentages from a probe** of the seat's rate-limit headers, only while a window is open; "Check now" in the web UI. |
| 2026-10-17 | **Admin-only actions, checked in code**: ~~powering off a busy machine (after confirming)~~ (superseded 2026-10-23: who may power is in §4.1 Power, #91), asking for someone else's token. **Busy** includes any process on a GPU or any GPU utilization (idle only after 0% in several readings in a row). |
| 2026-10-17 | **Private config repository**: `lab.yaml` + `framework.lock` (the framework pinned by commit). **Only `main` is deployed**; every change is a reviewed PR. |
| 2026-10-17 | **Administering from Slack**: the secretary proposes PRs and deploys `main` on an admin's click, with one sudo command (`lab apply-main`). The console is for the install and emergencies. |
| 2026-10-18 | **GitHub for agents**: one bot account per agent (may be shared); safety from GitHub (private repos, fine-grained tokens, branch protection: bots never approve or merge). Its token was in the agent's environment; since 2026-10-22 it's a file read by git's credential helper and the `gh` shim. |
| 2026-10-18 | **No experiment tracker in the framework**: project tools are a lab's extensions. |
| 2026-10-18 | **Managers run on any host**: the secretary host, a VM of their own, or a GPU VM next to their workers. |
| 2026-10-18 | **Managers stay reachable**: a work-size rule, a per-turn time limit (`turn_budget_min`, default 5), and a "still working" reply. |
| 2026-10-18 | **A worker's event log goes only to the secretary's monitoring token.** |
| 2026-10-18 | **Anyone in the lab may talk to any manager.** On a dedicated manager, other members are guests: conversation only, no tools, no work, no memory, 2-minute turns. |
| 2026-10-18 | **`~/.lab-keep-awake`**: anyone working on a lab machine directly keeps it from being stopped. |
| 2026-10-18 | **Approval requests have no timeout by default** (a member may set `timeout_s`); a request the agent stops waiting for is withdrawn. |
| 2026-10-19 | **Several GitHub identities per agent, picked by repository** (e.g. a lab identity by default, an open-source project's bot for that project). |
| 2026-10-19 | **GitHub Apps as agents' identities**, alongside full bot accounts: `<slug>[bot]`, nothing to create but the app; the service mints its hourly tokens. |
| 2026-10-19 | **The secretary may have a GitHub identity** (its service's, for the config repo): HTTPS instead of a deploy key, PRs opened by it, a `Lab-Agent:` trailer on its commits. Without one, the deploy key as before. |
| 2026-10-19 | **`power:` removed**: `idle_stop_min` is the only switch (required on cloud hosts; `0` = never). Managers don't keep a host on unless it says `idle_stop_with_managers: false`. |
| 2026-10-19 | **Long runs**: jobs that outlive the session run as their own units, outside the sandbox, approved one at a time by a human; the task waits (parked) and the worker takes other tasks meanwhile. Not a second sandbox runtime (`srt` would mean Node and another versioned copy of the sandbox to maintain). |
| 2026-10-20 | **Guests in a member's thread get a session of their own**, built from what the thread shows; never the owner's session. |
| 2026-10-20 | **Warm environments**: tools' caches in the working folder, checkouts and environments reused; `keep_free_gb` bounds the disk they take. |
| 2026-10-20 | **Host `readers`**: Linux users who may read a host's agents' working folders (a group and ACLs), never their secrets or state. |
| 2026-10-21 | **AWS EC2 hosts**, without power control for now (public IPv4 with no inbound, EBS root). |
| 2026-10-22 | **`gh` through a shim** that reads the identity's current token at call time; gh's config in the working folder. Each identity's **reachable repositories** are listed in the agent's prompt. |
| 2026-10-22 | **Intake on demand** (#63): one-time links only by DM, sent when the person is ready, active 5 minutes; the intake runs only while a code is open (a systemd path unit); intake and broker hardened. Its own Unix user: later, only if it must run continuously. |
| 2026-10-22 | **Transparent about the lab, private about the work** (#62): members see machines, states, owners and usage, not each other's instructions, results, files or approvals; anonymous viewers and agents see states and counts; admins everything. `visibility: team` to share work. Files from shared workers: the member's own `tasks/<id>/` only. Supersedes "everything is visible". |
| 2026-11-01 | **The secretary onboards newcomers** (§4.5): only what they can do without an admin; a Claude agent following the lab's instructions, with a checklist computed in code; secrets stored under their future id before they're in lab.yaml. |
| 2026-11-08 | **Agents are told the lab's conventions** (`agent_notes` in lab.yaml) **and the names of their member keys**: before, a key arrived silently and an agent learned what it was for only when a member said so in a task. Notes are free text, the same for every agent; per-role notes if a lab ever needs them. |
| 2026-11-11 | **A host that missed a deploy is caught up as the secretary powers it on**, before it takes work: its workers hold new tasks off until the deploy restarts them. |
| 2026-11-12 | **One memory: Claude Code's.** A manager's memory loads in its member's channel threads too, not in a guest's turn, and per member on a shared manager; the lab's own `recall`/`remember` notes are moved into it. |
| 2026-10-22 | **Hosts that missed a deploy catch up automatically** (#61), to the commit of `main` the rest of the lab runs: triggered by the secretary, deferred while tasks are active, 3 attempts then admins are told; `auto_catch_up: false` to opt out. |
| 2026-11-30 | **Shared VMs** (§4.6): a pool of cloud VMs with one worker per member on each, taken in turns. The secretary assigns them under a lock (never one VM to two members), the workers take tasks only with the VM's lease, and a VM goes back to the pool when it's stopped. |
| 2026-11-30 | **A pool's workers are described once** (`pools:`), made for each of its hosts when lab.yaml is read: 100 shared VMs are 100 lines, not thousands. |
| 2026-12-08 | **Members choose their agents' model from Slack** (#135): an override the secretary keeps and pushes (lab.yaml stays the default), from the next task or turn, never mid-session; allowed models listed in lab.yaml. |
| 2026-12-09 | **A manager can steer a running task** (`note_to_task`, #123): a note on the task, delivered after the worker's current step, rather than cancel-and-resubmit or a follow-up task. |
| 2026-12-09 | **Permission bibles** (#133): a manager decides its member's requests by the member's own exact rules, which only the member changes (approving its manager's proposal in Lab Approvals). Judged in an isolated Opus call, checked in code (quoted clause, scope), anything unsure goes to the member; switched on per member in lab.yaml. |
| 2026-12-13 | **Bibles after a trial** (#133): the judge sees all the member's messages of the past day and the lab's facts (their machines, held shared VMs) and judges the clause, not the work; **auto mode** (decided by the bible alone, nobody waits; `auto` clauses); the lab's **default bible** in lab.yaml. |
| 2026-12-19 | **A manager of the lab's own**: a seat without Slack decided by its `approver`, `instructions` for one manager, `loops` (it works on its own, around the clock, once its controller starts it) and `dm_members` (it may write to members, a few a day each). |
| 2026-12-19 | **Managers' git workspaces**: one clone per repository, a worktree per branch held by one conversation at a time, removed by code when its pull request is done and never with unpushed work, capped. |
| 2026-12-19 | **The portal**: the lab's pages live in git (a folder of a protected branch, changed by pull request) and are served from it; dashboards are client code; their live data lives in a bucket or W&B, read through a read-only gateway that holds the keys. |

## 14. Open questions

None right now.
