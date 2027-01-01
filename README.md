# Harness

Ryan's personal Claude Code harness, v2: one plugin installed once at user scope, applied to every project. The board is the context: every unit of work is a GitHub issue, an epic with task sub-issues, and agents read the ticket before they work and write status back to it. Tests come first and are proven to fail before any source changes. Nothing happens on main: each ticket gets its own branch and worktree, and work lands through a pull request. Your part is to plan, answer tickets that need input, and read the pull requests after they land: `/harness:work` lands every ticket's pull request itself, at any risk, once it is green, current with main and free of high and medium findings.

Built 2026-10-13 against Claude Code 2.1.296 and gh 2.99.0. New to the CLI? Start with the [first-run guide](docs/guide.md). The design and every contract live in [docs/design.md](docs/design.md).

## What is in here

| Path | What it is |
|---|---|
| `.claude-plugin/marketplace.json` | The marketplace `ryan`, with one plugin: `harness` |
| `plugins/harness/agents/` | planner, test-author, test-breaker, coder, reviewer, researcher, quick, manager |
| `plugins/harness/skills/` | cloud, handoff, invoice, land, learn, new-project, plan, standup, work, worklog |
| `plugins/harness/hooks/` | The hook scripts and `hooks.json` |
| `plugins/harness/bin/` | The nine `harness-*` tools, on the Bash PATH in every session |
| `plugins/harness/templates/` | Ticket, PR body and project scaffold templates |
| `plugins/harness/tests/` | Offline tests for the hooks and tools, with a fake `gh` |
| `user/CLAUDE.md` | Personal instructions for every project; installed at `~/.claude/CLAUDE.md` |
| `user/settings.snippet.json` | Model and effort settings merged into `~/.claude/settings.json` |
| `scripts/install.sh` | The installer |
| `docs/` | Design, first-run guide, verification report, research notes |

## Install

```sh
sh scripts/install.sh
```

It adds the marketplace, installs the plugin, copies `user/CLAUDE.md` to `~/.claude/CLAUDE.md` with a dated backup, merges the model settings into `~/.claude/settings.json` with a dated backup, installs the daily digest with `harness-digest --install-launchd` when it is not installed yet, and moves the harness LaunchAgents already installed to the published release. Safe to run again. The marketplace loads from this folder in place, so an edit here applies at the next session or after `/reload-plugins`.

Once, store the API key that `/harness:work --api` runs bill to. The command prompts for the key, so it never touches a command line:

```sh
security add-generic-password -a "$USER" -s harness-anthropic -w
```

Then register your projects: `harness-projects discover`, and `harness-projects add <path> [--billable --client <name>]` for each one.

## The loop

1. `/harness:new-project [path]` interviews you, scaffolds the repo, creates the private GitHub repository and labels, and registers it.
2. `/harness:plan <request>` interviews you, takes advice from Astra (or from the council you name with `--council`), has the planner propose an epic and tasks, and creates them on the board as proposed for you to read and `harness-board promote`.
3. `/harness:work` dispatches ready tickets on the subscription up to local worker capacity (`/harness:work --api` uses the API key). `/harness:work N` runs ticket N in this session.
4. A ticket that needs you gets a comment and a notification; reply in a comment, then `/harness:work N` picks up the answer.
5. Every PR lands at the end of its own run. `/harness:land` is only for a parked ticket's PR you choose to land: it lists PRs awaiting you, and `/harness:land P` squash-merges one with no question, cleans up and closes the ticket.

## Agents and routing

| Agent | Model | Job |
|---|---|---|
| `planner` | Opus, xhigh | Turns an interviewed request into an epic and tasks; creates nothing |
| `test-author` | tier | Writes the tests a ticket names and shows them red; may not edit source |
| `test-breaker` | tier | Tries to pass the new tests with a cheat in a scratch copy; may not edit tests |
| `coder` | tier | Makes the ticket's tests green, commits; may not edit tests |
| `reviewer` | Opus (xhigh for risk:high), unless the project sets `HARNESS_REVIEW_TIER` | Reviews the branch against the definition of done; findings go on the PR |
| `researcher` | Opus | Answers from primary sources |
| `quick` | Sonnet | Trivial mechanical tasks outside the ticket loop |
| `manager` | Opus | Interactive manager chat across all registered projects (`harness-manager [open]`): runs `harness-manager` and reads boards, Bash only, edits no code |

The main session runs Opus 5.6 at high effort. `harness-board tier N` picks the tier from the ticket's labels: `size:S` and `risk:low` on a non-bug gives Sonnet; anything else gives Opus, at effort xhigh for `size:L` or `risk:high`; every other route runs at high. A project can replace that rubric in its `.claude/settings.json`: `HARNESS_CODE_TIER` and `HARNESS_CODE_EFFORT` set the tier and effort of the test-author, breaker and coder, and `HARNESS_REVIEW_TIER` sets the reviewer's tier; the labels decide when they are unset. `harness-board tier N --json` says which decided and prints the effort, which the work loop passes on the Agent call. Reviews run on Opus: by the labels, `harness-board tier N --stage review` gives Opus at effort xhigh for a `risk:high` ticket, and the review stage is recorded with `harness-work attempt N review pass|fail --tier <tier> --effort <effort>`, so a second failure of an Opus review re-runs it at xhigh. Escalation is by failure, recorded with `harness-work attempt`: a stage's first failure retries at the same tier and effort, the second re-runs at the tier and effort it names (Sonnet to Opus at high, Opus to Opus at xhigh), and the third, or a second already at Opus xhigh, stops and asks on the ticket. Fable runs when you launch it yourself or a setting names it (`HARNESS_CODE_TIER` or `HARNESS_REVIEW_TIER` set to `fable`). The labels and escalation never pick Fable.

## Skills

| Skill | What it does |
|---|---|
| `/harness:new-project [path]` | Interview, scaffold, private GitHub repo, labels, registry entry |
| `/harness:plan [--council M,...] [request]` | Interview, advice (Astra, or the council you name), planner proposal, issues on the board as proposed until you promote them. `/harness:plan fix bug pattern <n>` checks the pattern in the code and plans one fix for all of it, with no interview or advice. `/harness:plan fix finding <n>` does the same for a finding of the daily review, unless it is private |
| `/harness:work [issue#]` | One ticket to a landed PR here, at any risk, or dispatch every ready ticket |
| `/harness:cloud N` | One ticket started in a Claude cloud session as a plain worker; review, the PR, CI and landing stay on this Mac |
| `/harness:land [PR#]` | A parked ticket's PR: the PRs awaiting you, or one PR merged with no confirmation question |
| `/harness:standup` | Every project: git state, board counts, PRs, needs-input tickets, stale worktrees, self-hosted CI without an online runner, budgets |
| `/harness:learn` | Lessons from the session become `chore` tickets, not edits |
| `/harness:handoff` | Writes `docs/agent/handoff.md` before `/clear` |
| `/harness:worklog` | Hours and a client note on a billable project; each ticket's hours on its issue |
| `/harness:invoice [--month yyyy-mm]` | A month's hours by ticket and epic, as CSV and markdown, for the invoice |

## Hooks

| Hook | When | What it enforces |
|---|---|---|
| notify | permission prompt, idle, a background agent needs input or finished | A macOS notification naming the repo |
| session brief | start, resume, compaction | Branch and last commit; on a ticket branch the ticket, its definition of done and the red run; otherwise the board counts; exhausted budgets |
| secret scan | after every edit and Bash call | Flags a high-confidence secret in a changed file so Claude removes it |
| verify on stop | when Claude ends a turn after edits on main or master | Runs `CLAUDE_VERIFY_CMD` and hands failures back, at most twice; a ticket branch is verified by its own tests and CI instead |
| branch guard | before edits and Bash | Refuses edits, commits and pushes on main or master and force pushes everywhere, in the session, with the way forward |
| git hooks (`.githooks/`, installed by the scaffold) | commit, push | `pre-commit` refuses a commit on main or master; `pre-push` refuses a push to either, a push that is not a fast-forward and a branch deletion, whatever the command was spelled as |
| tests first | before edits | On a `t/N-` branch, refuses source edits until a current red run exists; the test-author edits tests only, the coder and breaker never edit tests |
| read-only guard | before Bash | Keeps planner, reviewer and researcher from changing files; limits the `manager` chat to one plain `harness-manager` or reading `harness-board` command at a time; denies mutating `harness-manager` commands outside the manager chat and your own terminal |
| landing and subrole guard | before Bash | Reserves provider launches, role management, dispatch, `harness-work stop` and finish for main sessions. Only the owner lands a `manual-land` PR |
| Codex PreToolUse adapter (`codex_pretool.py`) | Codex Bash and apply_patch | Uses the launch-bound role when running the guards on shell commands and patch paths. A denial refuses the whole call. Hosted tools and interactive stdin need separate launch controls |
| Codex events adapter (`codex_events.py`) | Codex session start and resume; after Bash and apply_patch | Gives a Codex session the session brief, and runs the secret scan on the shell call's changed files and each patch path |

Hooks run outside the sandbox with your permissions. Point `CLAUDE_VERIFY_CMD` and `HARNESS_TEST_CMD` only at commands you trust.

## Tools

| Tool | What it does |
|---|---|
| `harness-board` | The board: labels, epics, tasks, `plan apply`, status, comments, needs-input, tier |
| `harness-work` | Start a ticket's branch and worktree, record attempts, finish a reviewed PR, dispatch runs, restart failed runs with the watchdog (at most 3 counted tries per ticket in 7 days), stop a ticket's run and hold the ticket until you release it (`stop N`), budgets, worktrees |
| `harness-red` | Prove the branch's tests fail before the implementation; the breaker's scratch copy |
| `harness-codex` | Install Codex guard hooks and check whether a project is ready for a writable Codex run |
| `harness-pr` | Open, review, check, mark ready and land pull requests |
| `harness-gpt` | Prepare source bundles with `discover` and `release`, run read-only GPT consultations, run one blind planning `council` round, or open one member's `followup` |
| `harness-scaffold` | Set up a new or existing repo for the harness |
| `harness-digest` | The daily digest across projects, with each project's three largest bug patterns and whether their grouping has stopped, what is wrong with its golden documents, and its five newest findings of the daily review; installs its launchd job, which then also groups the bug lines and checks the patterns that are due (`--scheduled`) |
| `harness-perms` | The shared command permissions of the three CLIs: `allow PREFIX` and `forget PREFIX` change them everywhere, `sync` writes them, `status` names a rule only one tool holds |
| `harness-projects` | The project registry |
| `harness-standup` | The cross-project standup behind `/harness:standup` |
| `harness-manager` | `harness-manager` or `harness-manager open` opens `list --watch` in a right cmux split (at most one per workspace) and starts `claude --agent harness:manager` in your pane (refused inside a Claude session). `list` prints one numbered list over all registered projects: what needs you, with a suggested answer and the command to type, what runs (ticket runs and background Claude chats that work), what is next, and the ticket runs and background chats that ended in the last 24 hours. Background chats that wait for you are under what needs you. Its footer has the hours of approved work that can start, the workers in use and what is left of the Claude, Gemini and Codex subscriptions, read in the background at most once an hour. From 18:00, or with `--evening`, it offers up to ten small proposals, each with the command that approves it. `list --watch` keeps the list open in a pane: it draws it again every five seconds, reads GitHub every five minutes and at the key `r`, and ends at `q`. `show <number>` prints the full text behind a number: the question, the parking comment, the results of an `ops` ticket, a chat's last answer or the ticket. `watch <number>` opens a cmux split on a running or waiting worker (native `claude attach` for Claude sessions, `tail -f` on the log for Codex, Gemini and headless runs). In a Codex or Gemini session `list`, `show` and `watch` leave out the projects whose data may not go there. An item keeps its number until it is gone, and no other item gets that number for 24 hours after. `hold <project>` shows a project as one line without its tickets, `release <project>` lists them again. `move <item> first\|last\|before <item>\|after <item>` puts a ticket or a stored task, by its number or as `alpha#21`, at its place in one order over all projects, which the list shows under what is next; `drop <item>` forgets the place of a ticket, which stays approved, or removes a stored task. `queue on\|off` is the switch of the queue, off at first: while it is on, the watchdog (`harness-work watchdog`) is the one starter and works through that order over all projects, while a worker's place is free. In the manager chat, `add --project <project> (--code \| --task) --words "..."` takes a new task in the words you just typed there, and starts a background chat for it: `--code` plans it with `/harness:plan`, `--task` does it. When no place is free the task is stored and listed under what is next; `start` starts the stored tasks and the tickets that wait for a start, the oldest first, or in the order of the queue while that is on. Such a chat cannot approve a ticket itself. Once it has created its plan, the task has ended: code approves a plan of a `--code` task with at most three tickets and no open question, unless the project is on hold, and its first ticket starts as soon as a worker's place is free and `start` runs; any other plan is under what needs you until you approve or close it. `list` and `show` run without asking in Claude, Codex and Gemini; mutating subcommands are restricted to the manager chat and your own terminal |
| `harness-worklog` | Hours from session transcripts for invoicing |
| `harness-runner` | Self-hosted CI runners on the Mac for private projects: add, list, upgrade, remove |
| `harness-bugs` | Note a bug in one line (`add`), in one `bugs.md` per project, kept inside `.git` and shared by its worktrees; `list` prints the patterns and the lines, `show` one pattern, `path` the file; `group` lets Claude say which open lines are the same kind and puts them into patterns, once its answer is checked; `harness-bugs check` lets Claude look a pattern up in the code, or stores what another look found, `harness-bugs planned` notes the ticket its fix is planned in, and `harness-bugs fixed` the day it was fixed; every review finding gets its line by itself, and `sync` brings those lines back in step with the recorded reviews |
| `harness-golden` | `check` tells whether the project's golden page, `docs/golden.md`, is there and keeps up with the code: dead links, named paths that are gone, and how many source commits came after the last change to the documents (stale from 10). `--all-projects` reads the main branch of every registered project. `check` reads committed files only and changes nothing. `review` lets Claude compare the documents with the code, once and without tools, and stores the findings whose quotes stand in the code, in one file per project, kept inside `.git`; with `--due` it asks Claude only when the main branch has changed since the last review. `review --all-projects` does that for every registered project, the one reviewed longest ago first, for at most five projects (`--max`) and one hour (`--budget`); `review --install-launchd` installs the job that runs it daily at 05:30, which nothing else installs. `review --print` prints everything that Claude is sent, without private files and secrets, and starts no model. `review --answer` stores an answer from elsewhere in the same way; `list` prints the open findings, `show` one with its proof, `planned` notes the ticket its fix is planned in, and `drop` ends one for good. [What the page holds](docs/guide.md#the-golden-page) |
| `harness-compute` | Shared Azure Linux compute box across repositories: Osaka quota check, VM lifecycle (`up`, `down`, `destroy`, `status`, `ssh`), credit ledger (`budget`: $20 warn / $5 floor), cross-repo leases & keep-warm (`lease`, `hold`, `idle-check`, `watchdog`), remote `sync`/`exec`, and VM Harness `bootstrap`/`dispatch` |

Two `harness-pr` options let a script finish a PR. `harness-pr checks P --head H [--wait] [--json]` counts only the checks of commit `H`. If the PR's head moves to another commit, it stops with `head-changed` and exit 1, and never reports success or failure for `H`. When GitHub never started any of the failed jobs, its JSON `outcome` is `not-started`, exit 1. `harness-pr land P --catch-up --loop --json` prints one JSON result on stdout and sends its progress to stderr. Its outcome is `landed`, `pending`, `ci-failure`, `not-started`, `uncovered-review`, `conflict`, `manual-land`, `refused` or `post-merge`, with land's usual exits. It keeps a receipt per PR, so running it again on a landed PR returns the same result without a second merge, cleanup, canary or dispatch. A land interrupted after the merge comes back as `post-merge`; finish it with a plain `harness-pr land P`.

`harness-work finish N --pr P --json` runs the rest of a reviewed ticket's loop in one foreground command that launches no model: it waits for CI, checks that the latest harness review covers the head, readies the PR and lands it with `harness-pr land P --catch-up --loop`. It prints one JSON result whose `outcome` is `landed` (exit 0), `manual-land` (exit 9), or `ci-fix`, `not-started`, `review`, `conflict`, `owner-input`, `park`, `refused` or `post-merge` (exit 1), with the evidence and the next action. It waits up to about 91 minutes for the checks, and as long again when the land merged a newer main into the branch, so one pull request can wait up to about three hours. When GitHub never started any of the failed jobs, it answers `not-started`, and `/harness:work` parks the ticket with the jobs' names and pages and starts no coder. Its wait and land caps are kept per ticket, so running it again after a fix or a new review resumes without resetting them or repeating a ready or a land. It is how `/harness:work` finishes every ticket after review, under Claude and Codex alike: the session launches it once, waits for it to exit, and hands CI failures, uncovered heads and conflicts to fresh agents before running it again.

`harness-work advance N [--dry-run] [--json]` runs routine `tests`/`breaker` -> `code` and `code` -> `review` stage handoffs deterministically (checking clean worktree, unchanged HEAD, current red proof, and role state; reconciling replays idempotently; writing a bounded brief).

`harness-gpt discover --repo R --head H --brief-stdin --sources-file S --json` builds a local planning bundle from a filtered brief and a JSON catalog of selected paths, supplied evidence, missing sources and relationships. Keep the receipt for validation and run `harness-gpt release --bundle B --json` to delete the bundle, including after its one-hour validity window. [Source catalog and commands](docs/guide.md#prepare-a-planning-source-bundle)

`harness-gpt council --bundle B --members claude,codex,gemini --json` runs one blind planning round, the default and only round, over that bundle. Each member you name (Claude Fable, Codex `gpt-6-astra`, the verified Gemini planning model) that is consented, available and not held gets the same reduced copy of the bundle at once, and none sees another's answer. The JSON report gives each member's advice with its run, model, skipped reasons, timing and usage. It is advice, never a plan or a vote. The council opens no pane: `harness-gpt followup --run RUN --member gemini|codex --terminal` opens one cmux split for that member only, where Gemini resumes its council conversation and Codex starts a new one over the same evidence. Claude is unavailable for followups. `/harness:plan --council claude,codex,gemini REQUEST` (or `HARNESS_PLAN_COUNCIL`) runs discovery, one round and the release for you between the interview and the planner, which alone writes the epic and tasks. [Run a planning council](docs/guide.md#run-a-planning-council)

## Per-project settings

Under `env` in the project's `.claude/settings.json`; `.claude/settings.local.json` overrides it, and the process environment overrides both. The exception is `HARNESS_TEST_PATTERNS` and `HARNESS_SOURCE_EXEMPT`: they are read from the environment, then the main checkout's tracked `.claude/settings.json` only, never from a worktree or a `settings.local.json`. `harness-golden` reads these two, `HARNESS_GOLDEN_DOCS` and `HARNESS_GOLDEN_REVIEW` from the committed `.claude/settings.json` alone.

| Variable | Meaning | Default |
|---|---|---|
| `CLAUDE_VERIFY_CMD` | Whole suite plus lint; verify on stop runs it on main, CI on every pull request | none, verify on stop off |
| `HARNESS_TEST_CMD` | Runs named test files; `{files}` becomes the paths | detected from `uv.lock`, `pyproject.toml`, `package.json` |
| `HARNESS_TEST_PATTERNS` | Globs that mark a path as a test | `tests/**`, `test_*.py`, `*.test.js` and similar |
| `HARNESS_SOURCE_EXEMPT` | Globs tests-first never gates | docs, markdown, config, lock files |
| `HARNESS_GOLDEN_DOCS` | Globs of the project's golden documents; `docs/golden.md` is always one of them | `docs/golden.md` alone |
| `HARNESS_GOLDEN_REVIEW` | `off` turns `harness-golden review --due` and the nightly `review --all-projects` off for the project | on |
| `HARNESS_WORKTREE_SETUP` | Command run in a fresh worktree | `uv sync` or `npm ci`, then `.worktreeinclude` files copied |
| `HARNESS_DISPATCH_MAX` | Target repository's local ticket worker cap, including hourly dispatch | unset |
| `HARNESS_COMPUTE` | `1` opts this repository into `harness-compute idle-check` cross-repo lookahead so the shared VM stays warm while this repo has active or `compute`-labeled ready work | unset |
| `HARNESS_ALLOW_MAIN` | `1` turns the branch guard off for this project | unset |
| `HARNESS_PLAN_COUNCIL` | Council members for `/harness:plan`, such as `codex,gemini`; `--council` overrides it, and each member still needs its own consent and readiness | unset: no council, one Astra consultation when GPT allows |
| `HARNESS_TEST_TIMEOUT` | Seconds for a red run, or for each module of a parallel `harness-red run` | 300 |
| `HARNESS_TEST_JOBS` | Test modules all `harness-red run`s on the machine run at once (detected unittest command) | the CPU count |

Machine settings live under `env` in `~/.claude/settings.json`. `HARNESS_MACHINE_MAX` defaults to `2` local ticket workers across all checkouts; a working chat that `harness-manager` started counts as one. `HARNESS_MEM_GUARD=off` turns off the memory pressure hold (the caps stay). `HARNESS_SKIP_LOCAL=1` (or `harness-work dispatch --skip-local`) skips `needs-local` and `ops` tickets on a remote Linux VM. The same file holds `HARNESS_API_KEY_CMD` (which defaults to reading the keychain entry above), `HARNESS_NOTIFY_APP`, `HARNESS_NOTIFY_SOUND`, `HARNESS_SECRET_SCAN`, `CLAUDE_VERIFY_TIMEOUT`, and optional shared Azure compute overrides (`HARNESS_COMPUTE_LOCATION`, `HARNESS_COMPUTE_ZONE`, `HARNESS_COMPUTE_SIZE`, `HARNESS_COMPUTE_PRIORITY`, `HARNESS_COMPUTE_RG`, `HARNESS_COMPUTE_VM`, `HARNESS_COMPUTE_DISK_GB`, `HARNESS_COMPUTE_AUTOSHUTDOWN`, `HARNESS_COMPUTE_SSH_KEY`).

For a heavy repository, set `"HARNESS_DISPATCH_MAX": "1"` under `env` in its main checkout's `.claude/settings.json` or `.claude/settings.local.json`. This allows one local ticket worker there even when another checkout or the hourly dispatch starts it. `--max` can reduce the available slots for an invocation. A capacity hold leaves the ticket available. The post-land waiter polls for up to ten minutes, and the saved successor remains available for a later dispatch or `harness-work dispatch --after N` from the repository, where `N` is the landed ticket.

Dispatch also holds new local ticket workers while macOS reports critical memory pressure (warning admits) (`sysctl kern.memorystatus_vm_pressure_level`, which counts interactive sessions and other apps too). It reads the level when planning and again before each launch; running workers finish, held tickets stay available, and a held post-land successor launches once the level drops below critical. When the level cannot be read (another OS, a slow or failed probe), dispatch warns and only the numeric caps apply.

Run `harness-work driver` to see the primary driver for dispatch. `HARNESS_DRIVER` defaults to `claude`. Selecting `codex` currently stops dispatch until the Codex launcher is available.

To keep the Claude session and have Codex build a ticket, set `HARNESS_BUILD_DRIVER=codex` (and `HARNESS_REVIEW_DRIVER` for an independent reviewer). `/harness:work N` then runs the Codex test-author, coder and breaker as supervised `harness-work role` runs from the Claude session, publishes the selected reviewer's run, and records each of those stages with its run (`harness-work stage N <stage> pass|fail --run <id>`). `harness-work driver --stage code --json` previews the selection.

Launch a fresh read-only Codex review with `harness-work role start reviewer --ticket N --brief-file FILE`. For a plan in the main checkout, use `harness-work role start planner --brief-file FILE`. Both run in the Codex read-only sandbox and print a run ID. Use `harness-work role wait ID` for the output path or `harness-work role stop ID` to end the run.

Run `harness-work provider-status claude|codex|gemini --purpose planning|review|writer` to see, separately, whether project data may go to a provider (consent), whether its account is signed in (availability), whether Harness has a verified path for it (capability) and whether its budget is held. A project that sets `HARNESS_SENSITIVE_PATHS` or `HARNESS_GPT_OMIT_PRIVATE` needs `HARNESS_CODEX_DATA=allow` for Codex and `HARNESS_GEMINI_DATA=allow` for Gemini, each in the environment or the committed `.claude/settings.json`; consent to one never authorizes the other. `HARNESS_GPT=off` declines Codex for planning and review consultations. Gemini stays unverified, so `role start --provider gemini` is refused with its reason and nothing is sent. The status checks read local login and quota metadata only, never send a prompt, and ignore API keys.

## Budgets

| Work | Bills to |
|---|---|
| Interactive sessions, including `/harness:work N` | The Max subscription |
| Dispatched runs, `/harness:work` (the default) | The Max subscription |
| Codex roles started with `harness-work role start` | The ChatGPT account (`codex` budget) |
| Dispatched headless runs, `/harness:work --api` or `--venue headless` | The API key, read from the keychain |

When a headless run fails on billing or auth, the API budget is marked exhausted for 24 hours, and until then `--api` and `--venue headless` are refused; dispatch without them still runs on the subscription. `harness-work budget status` shows the state; `harness-work budget reset api` clears it after a top-up.

A Codex role that reports a usage limit on `harness-work role wait` holds new Codex roles until the provider’s reset, or for five hours after the run ended when no reset is available. Claude dispatch uses its own budget. Use `harness-work budget status` to see both holds and `harness-work budget reset codex` to clear the Codex hold.

The `gemini` budget holds Gemini alone. A Gemini usage limit names no reset time, so it holds until `harness-work budget reset gemini`, and `budget status` shows it exhausted with no time rather than a guessed one. A Gemini sign-in failure is not a usage limit and sets no hold.

## Troubleshooting

- `claude plugin validate .` checks the marketplace and the plugin.
- `python3 -m unittest discover -s plugins/harness/tests -v` runs the hook and tool tests.
- `claude --debug` logs every hook run with its exit code to `~/.claude/debug/<session-id>.txt`; nothing prints in the terminal. `/plugin` shows load errors on its Errors tab.
- `HARNESS_ALLOW_MAIN=1` under `env` in a project's `.claude/settings.local.json` turns the branch guard off there. It is the escape hatch, not a habit.
- `"disableAllHooks": true` in `.claude/settings.local.json` pauses every hook in that project.
