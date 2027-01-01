# Your Claude Code harness: first-run guide

Written 2026-10-13 for harness v2, Claude Code 2.1.296 and gh 2.99.0. The design and every contract live in [design.md](design.md).

## What you have now

The harness turns each project's GitHub issues into the context for every session. You describe work once, it becomes tickets, agents carry tickets to landed pull requests, and you decide what runs next. Each piece has one job.

| Piece | What it is | What it does for you |
| --- | --- | --- |
| Personal instructions, `~/.claude/CLAUDE.md` | A short file Claude reads at the start of every session | Carries your preferences and the loop's rules: read the ticket first, never work on main, tests first, route by tier |
| The board | GitHub Issues in each project's private repo: epics, task sub-issues, labels for status, size and risk | The single record of what is asked, what is in progress and what needs you. Agents read it before working and write status back |
| The `harness` plugin | Eight agents, ten skills and seven hooks, installed once for your user | Agents do the work, skills are the procedures you start with `/harness:<name>`, hooks enforce the rules whatever the model thinks |
| The `harness-*` tools | Command-line tools, on the Bash PATH in every session; each explains itself with `--help` | The deterministic parts: board edits, worktrees, the red proof, PRs, budgets, the bug list. Outside a session they live in `~/Projects/Harness/plugins/harness/bin/` |
| The digest | A launchd job that runs `harness-digest --scheduled` daily at 08:30 | One notification with PRs to review, tickets that need input and stale work (and the number of parked tickets), across every project; the digest itself lists the parked tickets and each project's three largest bug patterns. The notification also says in how many projects the bugs have not been grouped for more than four days. When most projects could not be read, it tries again for about 21 minutes, then the notification says how many it could not read. After the digest the job has Claude group each project's new bug lines, every two days; when that fails, one more notification says in how many projects |
| Hourly dispatch (opt-in) | A launchd job you install yourself, `harness-work dispatch --install-launchd` | Every hour, the ready tickets of the projects you opted in start in the background, up to 8 live runs across all projects (Hourly dispatch, below) |
| Nightly disk cleanup | One launchd job per repository at 03:30, `harness-deadcode daily --install-launchd --repo <path>` (add `--disk-only` outside Harness). Like every harness job it runs the released tool, `~/.claude/harness/active-plugin/bin/harness-deadcode`, and `sh scripts/install.sh` repairs an installed job that runs another file. After a project moved, the installer names its old job: install it again from the new folder and remove the old one | Removes ended sessions' venvs and caches, unused /tmp venvs older than 3 days and closed tickets' clean worktrees, and logs what it reclaimed to `~/.claude/harness/deadcode/launchd.log`; in Harness it then files the dead-code ticket |
| The Harness repo, `~/Projects/Harness` | The source of all of the above, under git | Edit a skill, an agent or a hook there, run `/reload-plugins`, and every project picks it up |

Each project keeps its own `CLAUDE.md`, hooks, rules and skills. The harness adds the board, the guards and the loop beside them, in every project including jotform-glow-sync.

## Day one

In a terminal, in this order.

1. **Install.** `sh ~/Projects/Harness/scripts/install.sh`. It installs the plugin, your `CLAUDE.md`, the model settings and the daily digest, and backs up what it replaces. `claude --version` should print 2.1.296 or newer.
2. **Store the API key.** `security add-generic-password -a "$USER" -s harness-anthropic -w` prompts for the key and keeps it in the keychain. Only `/harness:work --api` (or `--venue headless`) runs read it, from there, so it never appears on a command line or in the environment.
3. **Check GitHub.** `gh auth status` should show your account. The board needs it.
4. **Register your projects.** `harness-projects discover` lists repos with Claude Code sessions. Add each with `harness-projects add <path>`. Mark client work billable: `harness-projects add ~/Projects/jotform-glow-sync --billable --client "Global G.L.O.W."`.
5. **Put the first repo on the board.** `cd` into it, start `claude`, and trust the folder when asked. Run `/harness:new-project`. It interviews you, shows the scaffold plan, and asks before it creates the private GitHub repository and pushes. A repo that already has commits gets the scaffold through a chore ticket and a PR: the first PR to land.
6. **Plan once.** `/harness:plan <a small, real request>`. Answer the interview. `harness-board plan apply` publishes the epic and tasks on GitHub as proposed, with a table of them; read it, fix what is wrong on the board, then `harness-board promote <epic#>` makes them ready.
7. **Work one ticket here.** `/harness:work <n>` runs the whole loop in this session, so you see each stage. Later, `/harness:work` with no number dispatches every ready ticket in the background.
8. **Answer a ticket.** When a notification says `<repo> #N needs input`, open the issue, reply in a comment, then run `/harness:work N`. When one says `<repo> #N parked`, read the **Parked** comment on the issue and choose: promote its follow-up, unpark the ticket, or land its PR yourself (Your jobs, below).
9. **Land.** Every ticket's run lands its own PR, at any risk, through `harness-work finish` (which runs `harness-pr land --catch-up`) once CI is green, the branch is current with main, a harness review covers the head and no high or medium finding is open. Nothing waits for you but a `manual-land` ticket and a PR that touches one of your owner paths (Land, in the Glossary): read a landed PR on GitHub when you like. `/harness:land` lists the PRs of parked tickets, and `/harness:land <P>` lands one you choose.

## A working day

| Step | Command | What you get |
| --- | --- | --- |
| Digest | arrives at 08:30 (up to about 21 minutes later when most projects could not be read); `harness-digest` runs it now, without grouping any bug lines | PRs to review, tickets that need input, parked tickets, stale work, self-hosted CI without an online runner, the largest bug patterns, failed runs, budgets |
| Standup | `/harness:standup` | Per project: git state, board counts, PRs awaiting you, needs-input tickets, stale worktrees, self-hosted CI without an online runner, next steps, hours. Then a proposed order for the day |
| Start the manager | `harness-manager` or `harness-manager open` | In a cmux pane, opens `harness-manager list --watch` in a split to the right without taking focus (at most one per workspace) and starts `claude --agent harness:manager` in your pane. Outside cmux, or if the split cannot open, prints one line telling you to run `harness-manager list --watch` in another terminal and still starts the chat. Refused inside a Claude session. The `manager` agent uses only Bash, edits no code, keeps no state across `/clear`, and runs one plain `harness-manager` or reading `harness-board` (`show`, `ready`, `board`, `answers`) command at a time without asking |
| One list | `harness-manager list` | Over all projects, numbered: what needs you, each with a suggested answer, the command to type and how many tickets a yes frees; what runs, under Claude, Codex and Gemini, with its last stage (`code passed 12 min ago`) or the time its usage limit resets; the ten tickets that are next; and the last ten ticket runs of the past 24 hours, each with how it ended and the ticket's state. One more line names the started tickets that have no run. A run that waits for you is under what needs you, with `harness-manager watch <number>`. So is a background chat that waits for you, with its question, or with the word that it waits for a permission; a chat that ended in the past 24 hours is under Done with the first line of its last answer. A session you opened by hand is not listed: press `←` on an empty prompt to move an open chat to the background, and so into the list. It only prints; you type the command, or answer a question in a comment. A project that it cannot read within 10 seconds is one line with the reason, and it sees a ticket's last 20 comments only. An item keeps its number until it is gone, and no other item gets that number for 24 hours after; a new question on the same ticket, or in the same chat, has a new number. At the end is the footer: `4.5 hours of work for one worker` (the approved tickets that can start and those they free, times how long a ticket took in the last 20 good runs), `1 of 2 workers`, the age of the GitHub data, and what is left of each subscription, as in `Left: Claude 30% (59 min ago)`. The subscriptions are read in the background, at most once an hour, so the first list has none yet; one that could not be read is not there. `list` and `show` run without asking in Claude, Codex and Gemini |
| Keep the list open | `harness-manager list --watch` | The same list in a pane, drawn again every five seconds: a run or a chat that starts or ends shows at once. GitHub is read every five minutes; `r` reads it now, `q` or Ctrl-C ends the pane. A pane that is too small shows what needs you first and the footer last, and says `N more` for the rest. A project that cannot be read keeps its last items, with one line that says how old they are |
| Small work for the evening | `harness-manager list` from 18:00, or `harness-manager list --evening` at any time, also with `--watch` | Up to ten proposed tickets that are small, of low risk and blocked by nothing, the newest first, each with the `harness-board promote` command that approves it. A proposal keeps its number while its ticket is open and proposed; `show <number>` reads it while the block is shown |
| Read one item | `harness-manager show <number>` | The full text behind a number of the list, so you need not open a chat only to read it: the whole question or parking comment, the results of an `ops` ticket, a chat's last whole answer, or the body of any other ticket. In a Codex or Gemini session, `list`, `show` and `watch` leave out each project whose data may not go to that tool, and one line names them; only the consent that the project itself has committed counts |
| Give a new task | type it in the manager chat, with the name of the project; the chat runs `harness-manager add --project <project> (--code \| --task) --words "..."` | A background chat in that project that works on your own words: a change of code is planned with `/harness:plan`, any other task is done. Only what you typed in your newest message counts, word for word, not what you pasted and not the words after `not`, `never`, `no` or `without`. When no worker's place is free, the task is stored and comes first under Next; `harness-manager start` starts the stored tasks, the oldest first, once there is a place. A start that is not confirmed in five minutes is under Done as `not confirmed, please type it again`: look first whether its chat runs |
| Watch a worker | `harness-manager watch <number>` | Opens a cmux split to the right on a running or waiting worker: native `claude attach <id>` (skipping `cmux-cli-shims`) for a Claude background run or chat, or `tail -n 100 -f <log>` for a Codex, Gemini or headless run. Outside cmux, or if cmux fails, exits 1 and prints the command to type instead |
| Leave a project out | `harness-manager hold <project>`, later `harness-manager release <project>` | The list shows the project as one line, `On hold: <project>, 5 tickets`, and suggests nothing of it. That line also counts its chats that work, those that wait for you, and the runs that wait for you; its other runs stay under Running and Done, and its ended chats are not shown. After `release` its items are back with their old numbers. A hold only hides the project from the list: its tickets still run. If a line on stderr says that `holds.json` is damaged, every project is listed until you fix or remove that file and put the projects on hold again. Mutating `harness-manager` commands (`hold`, `release`, and later ones) are allowed only in the manager chat and your own terminal; every other session is refused by the guard |
| Plan | `/harness:plan <request>`, `/harness:plan --council codex,gemini <request>` or `/harness:plan fix bug pattern <n>` | New work on the board as an epic and tasks, with Astra's advice or the council's you named; for a bug pattern, one fix for all of it, with no interview or advice |
| Work | `/harness:work` or `/harness:work <n>` | Ready tickets dispatched, or one run here |
| Land | `/harness:land`, then `/harness:land <P>` | Only for a parked ticket's PR you choose to land, or one that waits for you (`manual-land`, or an owner path): merged with no question, worktree and branch cleaned up, ticket closed. Every other PR lands at the end of its run, at any risk |
| Handoff | `/harness:handoff`, then `/clear` | `docs/agent/handoff.md`, which the next session's brief reads |
| Worklog | `/harness:worklog` | The day's hours and a client note on billable projects |
| Invoice | `/harness:invoice [--month yyyy-mm]` | A month's hours by ticket and epic, as CSV and markdown, for the invoice |
| Cloud | `/harness:cloud <n>` | One ticket started in a Claude cloud session; review, the PR, CI and landing stay on this Mac |

One session per project. `claude agents` in a terminal lists every session, including the background ones dispatch starts.

## How a ticket flows

| Stage | Who | What happens |
| --- | --- | --- |
| Start | `harness-work start N` | Branch `t/N-<slug>`, a worktree under `.claude/worktrees/`, label `status:in-progress`, a comment on the ticket |
| Tests | `test-author` at the ticket's tier | Writes the tests the ticket names and runs the canonical red check |
| Red proof | `harness-red check --reuse` | Confirms the author’s proof against the current inputs and runs the check if they changed |
| Break | `test-breaker` | In a scratch copy, tries once to pass the tests with a cheat, only on a risk:high ticket that changes a hook's decision path or a tool that destroys or rewrites data. Its gaps go to the coder as requirements and to the reviewer as check items |
| Code | `coder` at the tier | Changes source only, until the new tests and the ticket's own tests pass, and commits |
| Draft | `harness-pr open` | Pushes the green commit and opens the draft so PR-triggered CI can run during review |
| Review | `reviewer` at the review tier | Checks the pushed head against the definition of done. `harness-pr findings --head` posts the review and prepares the fix list and notes. `harness-work stage` selects the next stage |
| CI, Ready, Land | `harness-work finish N --pr <P> --json` | One command, launched once and awaited, at any risk and with no question to you: waits for CI, checks that the latest harness review covers the head, marks the PR ready (`status:in-review`, a notification), then lands it with `harness-pr land <P> --catch-up --loop` (main merged into a branch behind it when that merge is clean, the PR merged, the worktree and branch removed, the ticket closed, the canary run). It keeps its own wait and land counts and records CI results itself. Red checks go to a fresh coder, a head no review covers (CI, revise or conflict fixes) to a fresh reviewer, a conflict with main to a fresh coder (after `harness-red reprove` on a branch with no red record, such as one from the cloud); each then runs finish again. A `manual-land` ticket stops at ready for your `/harness:land <P>`, and so does a PR that touches one of your owner paths: ready puts the `manual-land` label on it and on its ticket. A merged PR whose canary or cleanup did not finish is reported, not landed again. When GitHub never started the failed jobs, the ticket is parked with the jobs' names and pages, and no coder starts. A cap reached (each wait for checks ends after about 91 minutes) or a refusal the loop cannot handle parks the ticket |

A script that finishes a PR uses two options. `harness-pr checks <P> --head <H> --json` reports checks only for commit `H`: its JSON adds `requested_head`, `head` (the commit GitHub showed with those checks) and `outcome` (`success`, `failure`, `not-started`, `pending`, `none` or `head-changed`). A head that moved off `H` is `head-changed`, exit 1, never a success or failure of `H`. `not-started`, exit 1, means GitHub never started any of the failed jobs, for example at a spending limit: `not_started` names them. The job's page gives the reason, and you can start the job again there. `harness-pr land <P> --catch-up --loop --json` prints one JSON result, its `outcome` one of `landed`, `pending`, `ci-failure`, `not-started`, `uncovered-review`, `conflict`, `manual-land`, `refused` or `post-merge` (exits 0, 8, 9, else 1). It also gives the evidence: the head and its checks, the reviewed commit, the catch-up merge, the merge commit, and the cleanup and canary results. A receipt in `~/.claude/harness/repos/<key>/lands/<P>.json` makes a repeat return the same result with nothing done again. A land interrupted after the merge returns `post-merge` and is not replayed. A plain `harness-pr land <P>` finishes it. Without these options both commands behave as before.

`harness-work finish <N> --pr <P> --json`, the work loop's route after review under Claude and Codex alike, run from the main checkout, takes a started, reviewed ticket from its pushed head to the land with no model launched. It waits for the checks (up to 13 windows of 420 s, about 91 minutes, and the same again for the checks of a merge of main the land pushed, so one pull request can wait up to about three hours), requires the latest harness review to cover the head with no high or medium finding left, readies the PR once and runs `harness-pr land <P> --catch-up --loop --json` until it lands. It stops with one JSON result: `landed` (exit 0); `manual-land` (exit 9: the PR is ready and waits for your `/harness:land <P>`); `ci-fix` (the failed checks and their logs), `not-started` (GitHub never started the failed jobs: their names and pages; once they have run, run it again), `review` (the head needs a fresh review), `conflict` (the conflicted paths), `owner-input` (the ticket waits in needs-input), `park` (a cap reached), `refused` (it would not start, or a read failed) or `post-merge` (merged, but the cleanup or canary did not finish; nothing is repeated), each exit 1. Run it again after the fix, review or answer it asks for: its counters stay, and a CI failure it already recorded is not recorded twice. Only the main session, Claude's or Codex's, runs it; a read-only role, a Codex role and a subagent on a `manual-land` PR are refused.

`harness-work advance <N> [--dry-run] [--json]` validates a clean worktree, unchanged head, current red proof, and role state for routine `tests`/`breaker` -> `code` and `code` -> `review` handoffs, writes a bounded brief, and launches or idempotently reconciles the next routed role.

Every stage reports pass or fail to `harness-work attempt`. A first failure retries at the same tier and effort. A second re-runs one step up: Sonnet goes to Opus, Opus goes to Opus at effort xhigh, and a second failure already at Opus xhigh (or max), or on an explicitly named Fable run, parks the ticket instead. A third parks it: `status:blocked`, a **Parked** comment with the stage, the reason and the evidence, a proposed follow-up, and a notification; then the loop launches the next ready ticket. A land that hits its caps, or a refusal the loop cannot handle, parks the same way. No escalation goes to Fable.

The hooks enforce these rules before a tool call.

| Hook | Refuses | Why |
| --- | --- | --- |
| Branch guard | Edits, commits, merges, resets and pushes to main in a repo on main or master. Force pushes on any branch | GitHub Free does not protect branches on private repos. The git hooks the scaffold installs (`.githooks/pre-commit`, `pre-push`) are the block git enforces; this hook refuses earlier, in the session, with the way forward. `docs/agent/` and gitignored files stay editable on main |
| Tests first | On a `t/N-` branch: any source edit before a current red run; the test-author editing source; the coder or breaker editing tests | The tests are the contract, written and proven before the code. A `no-tests` ticket is exempt; a `refactor` ticket accepts a green record |
| Read-only guard | Writes from the planner, reviewer and researcher; anything other than one plain `harness-manager` or reading `harness-board` command from the `manager` chat; mutating `harness-manager` commands from any other session (Claude, Codex, Gemini, subagents) | Advisory roles never change files; the manager chat runs only its own tools, and manager state changes belong to the manager chat or your own terminal |
| Landing and subrole guard | Provider launches, role management, dispatch, `harness-work stop` and finish from subroles. Landing or merging a PR that waits for you (`manual-land`, or an owner path) without your own `/harness:land <P>`. A plain `gh pr merge` that `harness-pr land` would refuse: no check run succeeded, one failed or still runs, or a review is missing | A plain merge skips the gates of `harness-pr land`, so in Claude, Codex and Gemini the hook holds it to the same rule (Land, in the Glossary). It judges the checkout's own project only, and asks for a retry when GitHub or git does not answer. The main sessions can finish a PR that waits for you and leave it ready. No hook runs in your own terminal, so you can merge anything there |

On GitHub you see the work in two places. The ticket gets comments as it moves: started on its branch, the PR link, ready for review, landed with the merge commit. The PR body carries the red proof, and the reviewer's findings arrive as a review titled `Harness review (<model>): <n> findings`, inline on the changed lines, with any finding outside the diff listed in the review body.

## Your jobs

**Answer needs-input tickets.** The agents stop and ask only when the ticket, the epic and the code cannot answer a question that is about direction or product behavior, is hard to undo, or touches security, credentials or personal data. A ticket that keeps failing is parked, never asked about. A reversible implementation choice the ticket leaves open is decided and recorded as a `Ruling:` line under `### Rulings` in the PR's Notes; overrule one in a review comment on the PR. For a question, the ticket gets `status:needs-input` and a comment headed **Needs your input** with the question and the evidence, and you get a notification. Reply in a comment on the issue. `/harness:work N` reads your newest comment as the answer and carries on.

**Decide what runs next.** Plans, review findings outside a ticket's files, size-cap splits, park follow-ups, reverted PRs' bugs and `/harness:learn` chores all arrive as `status:proposed` tickets, under their epic and never blocking another ticket. Nothing runs them until you do: `harness-board promote <N>` makes a proposed task ready, or an epic and its proposed tasks. A chat that the manager started cannot do that, so promote what it planned from your own terminal.

**Unpark a ticket.** A parked ticket is `status:blocked` and keeps its branch, worktree and any PR. Its **Parked** comment names the stage, what still fails, the evidence and the follow-up. Promote the follow-up and let it land first, or fix the cause yourself, then unpark it. Then `harness-board status N ready`, and the next `/harness:work` dispatch, or `/harness:work N`, resumes from the branch and its PR: committed source work, the open PR's harness review findings, CI and the head review, then land, never the tests step again; a ticket with no branch work yet starts at the beginning. A stage's failure count is not reset, so one more failure of the stage that parked it parks the ticket again at once. When you left review comments on the PR, move it with `harness-board status N in-review` instead: `/harness:work N` then takes the PR from where it stands, as under **Review pull requests** below. When its PR is already right, `/harness:land <P>` lands it as it is.

**Dismiss a finding.** A high or medium review finding you judge wrong or not worth fixing can be dismissed instead of fixed. Post a comment of your own on the ticket or in the PR's conversation (not an inline review comment or a review's body) with one line per finding: `dismiss <path>:<line> <why>`, the keyword first on its line, the path and line as the review lists the finding (the line it was posted on), and a reason, which is required; a finding listed with no line takes `dismiss <path> <why>`. It matches only by exact path and line, against the newest harness review before your comment that lists a finding there. A `dismiss` inside a sentence or a quote is not a request; one with no reason, or that matches no finding or two, dismisses nothing (the tools warn), and the finding still counts. A dismissed finding stops blocking: the next fix round, or the resume after you unpark, first refreshes the latest round with your dismissals (no new review, no fix attempt counted) and goes on to CI, ready and land when no blocker is left; `harness-pr ready` and `harness-pr land` read your dismissals themselves, so one made while the PR waits needs no new review. The PR notes list it under Dismissed, and deleting the comment withdraws it. A ticket parked at the fix cap names the blockers left: dismiss the ones you accept, then `harness-board status N ready`. Only you dismiss; the agents never write a `dismiss` line.

**Review pull requests.** Agents open PRs under your GitHub account, so GitHub will not let you approve them, and nothing waits for your approval: every PR lands at the end of its own run, at any risk, once CI is green, the branch is current with main and the harness review's high and medium findings are fixed or you dismissed them (**Dismiss a finding** above). Read landed PRs when you like; `harness-pr revert <P>` undoes one, parks its ticket and files a proposed bug. On a PR that is still open, a parked ticket's, leave review comments where something should change, unpark the ticket with `harness-board status N in-review` and run `/harness:work N`: it gives the coder your unresolved threads, pushes and answers each thread with what changed, then `harness-work finish` waits for checks, has the reviewer review the new head (`harness-pr land` refuses a head no harness review covers) and lands the PR without waiting for you again (your comments were your review).

The PR body is laid out the same way every time:

| Section | What it holds |
| --- | --- |
| `Closes #N` | The ticket, so merging closes it |
| Summary | What changed |
| Definition of done | The ticket's checklist |
| Tests | The tests added, then the red run: its kind, exit code and the tail of the failing output |
| Verify | Empty unless a log was attached with `harness-pr open --verify-log`; CI runs the whole suite on the pull request |
| Review | Finding counts by severity and the high findings |
| Risks | Filled for `risk:high` tickets |

## Budgets and quota

| Work | Bills to | When it runs out |
| --- | --- | --- |
| Your interactive sessions, including `/harness:work N` | The Max subscription | Wait for the window; `/usage` shows the five-hour and seven-day limits |
| `/harness:work` dispatch (the default), and the hourly dispatch | The Max subscription: one background session per ticket | A background session that hits the usage limit marks the `subscription` budget exhausted until the reset its refusal names (else 5 hours after it), found by the next sweep. Until then background dispatch, the hourly one included, starts nothing and says until when (with `HARNESS_DRIVER_FALLBACK=codex`, a single-project dispatch launches under Codex instead); `--api` still runs |
| `/harness:work --api` (or `--venue headless`) dispatch | The API key in the keychain | A billing or auth failure marks the `api` budget exhausted for 24 hours. Until then `--api` and `--venue headless` are refused; dispatch without them still runs on the subscription |

`harness-work budget status` shows the budgets: `api`, `cloud` and `subscription` here, `codex` for Codex roles and `gemini` for Gemini. A Gemini usage limit holds Gemini only, and because Gemini names no reset time it holds until `harness-work budget reset gemini` (status shows it exhausted with no time). A Gemini sign-in failure is not a usage limit and holds nothing. After a top-up, `harness-work budget reset api` clears the mark; `harness-work budget reset subscription` clears the usage-limit hold early (the same refusal never marks it again; a new one does). `harness-work budget exhaust api --reason <text>` marks it exhausted by hand, which stops `--api` runs. The session brief and the standup name an exhausted budget.

## Selecting the dispatch driver

Run `harness-work driver` in a checkout to see which driver dispatch will use and where the selection came from. For example, `HARNESS_DRIVER=codex harness-work driver --json` previews a one-command override. To persist a choice, set `HARNESS_DRIVER` in the `env` object of the main checkout’s `.claude/settings.json` or your `~/.claude/settings.json`. Commit project settings on the main checkout for dispatch to pick them up. An exported value wins over both files, and the project wins over the machine setting. Blank values fall through to the next source.

`HARNESS_DRIVER` picks the host session only. Two more settings, read from the same sources in the same order, say who builds and who reviews: `HARNESS_BUILD_DRIVER` (`claude`, `codex` or `gemini`; unset means the host) and `HARNESS_REVIEW_DRIVER` (`claude`, `codex`, `gemini` or `auto`; unset means the builder's own family reviews, as today). Neither switches the host: dispatch still launches the session `HARNESS_DRIVER` names. Any configured reviewer asks for an independent review, from a family other than the builder's, that is permitted for the project, signed in, verified for review and not held by its budget. `auto` tries the other families in a fixed order: Codex then Gemini for a Claude builder, Claude then Gemini for a Codex builder, Claude then Codex for a Gemini builder. When none qualifies, or the one you named is the builder's own family or unavailable, the requirement is reported as unsatisfied; it never quietly becomes a self-review. Gemini needs an enabled review launch path to qualify. Run `harness-work driver --stage review --json` to see the result: `host`, `builder`, `reviewer`, each one's `source`, `independent_required`, `satisfied`, the `skipped` candidates with their reasons, and any `problem` (exit 1). The preview is the requested policy, not evidence of the provider or model that actually ran: that evidence is the run and attempt records.

A Claude session with `HARNESS_BUILD_DRIVER=codex` keeps the conversation and the work loop and hands the writing to Codex. `/harness:work N` runs each test-author, coder and breaker as `harness-work role start <role> --ticket N --stage <stage> --brief-file F` and waits with `harness-work role wait <id>`, which commits the role's changes on the ticket branch from outside Codex's sandbox before `harness-red check` or `harness-red run` looks at them. The review is the selected reviewer's run (a bundle run with `--driver claude` when you set `HARNESS_REVIEW_DRIVER=claude`), published with `harness-pr findings --review-run`, a fresh run for every changed head. A stage that another family runs is recorded only with that run, `harness-work stage N <stage> pass|fail --run <id>`, so the attempts name the provider and model that actually ran; without `--run` the command refuses, and it refuses a run of a provider not selected for the stage. Fix rounds, CI and conflict fixes and revise rounds go to Codex coder runs under the same caps, and finish, `manual-land` and park stay in the Claude session. The reverse, a Codex session with a Claude builder, has no Claude writer role yet and is not supported.

To spill over automatically across subscriptions as quotas run out, set `HARNESS_DRIVER_ORDER=claude,codex,gemini` (or any ordered subset; legacy `HARNESS_DRIVER_FALLBACK=codex` remains supported when `HARNESS_DRIVER_ORDER` is unset). When a verified usage-limit refusal holds the primary driver's budget on a single-project dispatch (without `--api` or `--venue`), dispatch walks the remaining providers in order, skips any that are held or unready, and launches on the first ready provider with `"driver_from": "fallback"` (exiting 1 naming every provider's blocker if all are unavailable). Manual holds set with `harness-work budget exhaust`, auth or billing failures, and crashes never spill over. Once a higher-priority provider's hold clears or resets, new launches return to it automatically while already-running sessions finish on the provider that started them. The hourly `--all-projects` dispatch never spills over, and an explicit `--venue bg` holds as before.

A reviewer reads the ticket’s cached worktree. A planner reads the main checkout and can take an optional ticket number. Write the brief outside the checkout, or use a committed file, so the checkout stays clean. Pass the full commit SHA with `--head` to require a specific revision.

```sh
harness-work role start reviewer --ticket 12 --brief-file /tmp/review.txt --head "$(git rev-parse HEAD)"
harness-work role start planner --brief-file /tmp/plan.txt
harness-work role wait ID --timeout 60 --json
harness-work role stop ID
```

Ignored files copied into a ticket worktree by `.worktreeinclude` are readable by the reviewer. The main project’s sensitive-data settings also apply to the linked checkout.

Reviewer and planner shell commands run with `-s read-only`. Polling a running command with `write_stdin` stays within that sandbox (observed on Codex 0.174.0).

Each start prints its ID, PID, log and output paths, role, model and effort. Both roles use a fresh ChatGPT-authenticated Codex process in the read-only sandbox and default to `gpt-6-astra` at `high`. Set `--model` or `--effort` to override them, and `--stage` to label the record. Use `--repo PATH` to select the project from elsewhere. Wait exits 0 with the output path for a successful run, 8 when the timeout expires, or 1 with the failure. With `--json` it prints the record. Wait defaults to 540 seconds. Stop signals the whole process group and allows ten seconds for it to exit.

To limit a consultation to selected sources and captured evidence, run `harness-gpt discover` with the approved brief on stdin. Pass the returned bundle path and the same brief file to a bundle role.

```sh
harness-work role start reviewer --driver codex --bundle "$bundle" --brief-file "$brief" \
  --ticket 12 --head "$head" --stage review
harness-work role start researcher --driver codex --bundle "$bundle" --brief-file "$brief"
```

A review brief is JSON with `ticket`, `review.base` and `review.head` for that review or fix. A researcher without a ticket can use plain text and takes the bundle's pinned head. The same wait and stop commands work for both roles. `--run-timeout` limits the turn itself and defaults to 480 seconds. In the wait record, `model` is what you requested and `observed_model` is the model Codex started the thread on, or null when unavailable. After the run, release the discovery bundle with `harness-gpt release --bundle "$bundle"`.

Codex receives the bundle as text only, on the tool-free launch the 2r probe verified (docs/research/codex-driver.md): the role and your brief as the thread's instructions, the manifest, captures and sources quoted in one message, an empty working folder and no tools. Together they may be at most 1 MiB; discover a smaller bundle when start refuses a larger one. Start also refuses unless `~/.claude/harness/codex/toolfree.json` verifies this Codex executable, its version, the model catalog it generates and the `chatgpt` profile. Harness never writes that record, and it has no entry until a live signed-in `toolfree` capture passes, so Codex bundle roles are refused on this Mac for now and a council skips its Codex member with that reason. Point `HARNESS_CODEX` at the native executable the record names.

A successful bundle reviewer run also records `output_sha256`, and its run folder keeps the bundle's manifest as `manifest.json`. Publish it as the primary review with `harness-pr findings N --worktree W --head H --review-run ID --json`, from Claude, Codex or Gemini alike. Findings refuses the run, posting nothing, when its head, base, ticket, receipt, manifest or output does not match what the run recorded, or when the manifest misses a path changed since the review base. The base is the merge-base for a first review and the previous reviewed head for a fix. A full review from the merge-base is accepted in any round. The round and the PR notes name the run, the model the provider reported (or `unknown`) and the model you requested. When `HARNESS_REVIEW_DRIVER` is set, the reviewer's family must differ from the family recorded on the ticket's tests, code, fix and ci attempts. A builder that cannot be identified refuses the run.

Use `--driver claude` in either bundle command with a first-party subscription login. After a Claude Code update, the first bundle role checks the new executable once before it gets any material: the startup checks run from a disposable empty directory with zero inference, and the executable's version and SHA-256 are saved only after they pass. Later roles use the saved result until the executable changes. When the check fails, the role is refused and its error names the check. To run the same check yourself, use `harness-work role verify-claude` (add `--json` for the version, executable digest and paths).

Run verification and bundle roles from a shell that sets `USER`. The macOS CLI needs it to find its keychain login. The adapter skips cmux's PATH shims. Set `HARNESS_CLAUDE` to select the native executable explicitly for both commands. The reviewer uses Claude's review route and the researcher defaults to Opus. Select Fable with `--model fable` or `HARNESS_REVIEW_TIER=fable` for reviewers. Wait reports the model, effort and session ID emitted by Claude in `observed_model`, `observed_effort` and `observed_session_id`. Missing values are null.

Every run checks the subscription login again. Claude receives the approved material as text after the same process confirms it has zero tools, connectors and plugins, completes a synthetic frame with zero inference, and answers a follow-up connector check. The four stock agent names may still appear in the startup inventory and are non-callable with tools disabled. A conflicting managed policy, a failed verification or an executable that changes during the checks appears as a failed wait. A first-party token login without a reported subscription class is refused. The print session may report the plan name (such as `Claude Ultra`). The query turn may repeat the startup inventory unchanged. A changed inventory fails the run. The local checks and a live subscription turn were verified on 2.1.339 on 2026-12-08. Claude Code runs under the local user account.

Use `--driver gemini` in either bundle command once `harness-work provider-status gemini --purpose review` (or `planning` for a researcher) reports ready. It runs `agy` (`HARNESS_AGY`, else PATH) in plan mode, the only mode whose probes denied writes and shell, on the model of the execution tuple the installed checker verified. A changed executable, version, model, mode or saved configuration refuses the start until fresh verification, and an earlier successful run authorizes nothing. `--effort` is refused, and `--model` must name the verified model. The `gemini` hold and `HARNESS_GEMINI_DATA` apply; Codex and subscription holds do not. A failing Gemini writer check does not block a verified reviewer or researcher. Wait reports `observed_model` from agy's log label, mapped through `agy models`; a different model fails the run. A denied tool, blank or malformed answer is `invalid`, agy's own timeout `timed-out`, a quota error `usage-limit` (it holds Gemini until `budget reset gemini`), and a sign-in or other failure `unavailable`. Each run leaves its conversation under `~/.gemini/antigravity-cli/`; the record names its `conversation_id` for `agy conversations clean`. Gemini stage routing remains unavailable.

`harness-work role start test-author|coder|test-breaker --driver gemini --ticket N --brief-file F [--head H] [--scratch S]` is a conditional Gemini writer (#662). It runs only when `harness-work provider-status gemini --purpose writer` reports ready, that is when the installed checker verifies a writer tuple, which no shipped checker does yet, so Gemini writers stay unavailable until one does. On a verified tuple it runs `agy` in that tuple's mode and model in the ticket worktree (the breaker in its harness-red scratch), with the canonical role rendered with Gemini's bindings, under the same writer lease as a Codex writer. `--effort` and `--run-timeout` are refused. Follow it with `role wait` or `role stop` as for a Codex writer: wait commits a test-author's test files or a coder's source on the ticket branch from outside, once, and commits nothing for a cross-role edit, a moved branch, HEAD or Git link, a model other than the verified one, a stop or a breaker. Nothing agy left in the worktree is reset or deleted. Finish the ticket from the main session with `harness-work finish` as usual.

Claude is the default. Selecting Codex makes single-project dispatch start one Codex session per ticket (see [Running on Codex](#running-on-codex)). The hourly tick skips projects set to Codex.

Before using Codex to write code, run `harness-codex install` from the Harness installation you intend to use. Follow its stderr guidance to review and trust newly registered or updated hooks in `/hooks`. From the project checkout, run `harness-codex check --repo .`. It checks the saved trust for the main clone and requires both a current canary and a fresh denial of two disposable writes. The output names each failed check. A `never run` canary means the full-access canary has yet to record a result.

The owner controls trust for each clone. See [Codex terminal approvals](#codex-terminal-approvals) for the saved project setting. To check the current session directly, ask Codex to run `harness-codex probe`. An active guard denies the tool call. If the command itself runs, it prints a diagnostic and exits 1.

## Running on Codex

Claude stays the default; Codex is something you opt into, per project or per session.

1. **Install.** `sh scripts/install.sh --codex` runs the usual Claude steps, then `harness-codex install` (also available on its own from `plugins/harness/bin`). It registers the guard and events hooks in `hooks.json` for shell and patch checks, session briefs, and secret scans. It installs your instructions and the Codex binding in a marked block of `AGENTS.md` and the Harness rules block in `rules/harness.rules`. These files use the Codex home selected by `--codex-home`, `CODEX_HOME`, or the default `~/.codex`, in that order. Codex loads user rules across projects. The rest of both files stays yours. Supported skills (work, plan, land, standup, handoff, worklog, invoice, learn, new-project, repo-review) go to `~/.agents/skills/harness-<name>/`. A folder without the `.harness-generated` marker stays yours. An AGENTS.md that would grow past Codex's 32 KiB limit stops the install. After pulling a change to the rules, skills, or instructions, run `harness-codex status` to see which items need reinstalling. Missing or stale rules show the destination path.
2. **Select the tools.** For routine interactive use with main, add `export PATH="$HOME/Projects/Harness/plugins/harness/bin:$PATH"` to `~/.zprofile` and open a new terminal. A Claude session and a dispatched Codex session set PATH themselves. When `harness-board` on PATH is missing or belongs to another checkout, `harness-codex install` and `status` print the selected bin directory and the shell profile line for that checkout. Run them from a plain terminal to check your login PATH. For candidate installs and mismatched PATH, use the absolute Harness executable paths shown in the installed `$work` skill. Both installers include literal prefixes for the selected bin directory in the user rules.
3. **Trust the hook.** Start an interactive `codex` session, open `/hooks`, review the `codex_pretool.py` entry and the two `codex_events.py` entries (SessionStart, PostToolUse) and trust them. Codex does not run an untrusted hook.
4. **Prove it.** `harness-codex canary` runs one full-access Codex turn whose shell write and patch the guard must deny, and records the result. From the project checkout, `harness-codex check --repo .` then checks everything a writable launch needs. Any Codex version is accepted once its own canary has passed, so run the canary again after a Codex upgrade or a change to the adapter; `status` and `check` both show when it is stale and name the command.
5. **Switch.** Select `HARNESS_DRIVER=codex` in project or machine settings, or start a fresh interactive session from your terminal with `HARNESS_DRIVER=codex codex`. Start it in the project after installing so it loads the new rules. Then type `$work 12`, `$plan <request>`, `$land 12` or `$standup`. Inside `$work`, the probe and `harness-board ready` run as standalone commands. Select the target checkout through the shell tool's `workdir`. Keep environment assignments, exports, redirects, pipes, and shell wrappers out of in-session Harness calls. Unset the driver selection to return to the default Claude dispatch. [Selecting the dispatch driver](#selecting-the-dispatch-driver) · [Codex terminal approvals](#codex-terminal-approvals)

What differs on Codex:

- **Reviews:** a fresh Astra reviewer run publishes each review; there is no Sol check or triage.
- **manual-land:** Codex runs a `manual-land` ticket through the same `harness-work finish`, which waits for the checks and the review, readies the PR and stops at `manual-land`, and never lands it. Land it yourself from a terminal with `harness-pr land P --catch-up`; `$land` names that command.
- **Not available:** the cloud venue, `--api` and `--venue` (refused), and `ops` tickets, which need Claude's connectors (dispatch skips them). The hourly tick skips Codex projects.

The guardrail is narrower than Claude's. The guard judges shell commands and native patches before they run. Hosted tools, input typed into an already running command (`write_stdin`) and writes inside programs whose targets it cannot read sit outside it. See [Codex shell and patch guards](#codex-shell-and-patch-guards).

## Running on Antigravity (Gemini)

Harness installs its guards, skills, and personal instructions into `~/.gemini/config/` for `agy` alongside any existing hook groups such as `cmux`.

1. **Install.** Run `sh scripts/install.sh --gemini` (or `sh scripts/install.sh --all` for Claude, Codex, and Gemini together, or `harness-gemini install` on its own). It registers `gemini_pretool.py` and `gemini_events.py` under the `"harness"` group in `~/.gemini/config/hooks.json` without disturbing `"cmux"`, through `~/.claude/harness/active-plugin/hooks/` so that they follow each new release, renders the Harness skills into `~/.gemini/config/skills/harness-<name>/` with `.harness-generated` markers, and updates the marked Harness block in `~/.gemini/config/GEMINI.md` (capped at agy's 24,000-byte per-file rule limit). Run `harness-gemini status` after pulls to see what is stale; when it names a registered hook that is missing or in a dated release, run `harness-gemini install` again, because `agy` runs without that guard once the file is gone.
2. **Prove it.** Run `harness-gemini canary` to prove live guard denials in a disposable fixture, `harness-gemini verify-planning --repo <checkout>` / `harness-gemini verify-review --repo <checkout>` for read-only planning/review boundaries, or `harness-gemini verify-writer --repo <checkout>` to verify the writer boundary (requiring installed hooks, passing canary, trusted checkout, and non-`plan` mode). Failed checks record no observations.
3. **Dispatch & resume.** Inside an `agy` session, Harness auto-detects `gemini` when `HARNESS_DRIVER` is unset (or set `HARNESS_DRIVER=gemini` explicitly). Dispatched Gemini workers share the same worktrees, ticket cache, capacity caps, and mid-ticket draft-PR resume as Claude and Codex; `harness-gemini probe` confirms the active session's guard hooks.
4. **Mirror permissions across all 3 CLIs.** Run `harness-perms sync` to write the shared list `~/.claude/harness/permissions.json` to Claude (`~/.claude/settings.json`), Codex (`~/.codex/rules/harness.rules`), and Antigravity (`~/.gemini/antigravity-cli/settings.json`), strict `deny > ask > allow`, with dated backups on change. The shared list decides what is allowed: `harness-perms allow 'make lint'` adds a command prefix everywhere (an `ask` rule in every tool) and `harness-perms forget 'make lint'` removes it everywhere (a default rule is refused). An `ask` or `deny` of plain words in any one tool reaches all three; an allow you write into one tool, and an `ask` or `deny` the others cannot hold (`Bash(x y*)`, an absolute path, a shell operator), stays there, and `harness-perms status` names it.
5. **Unified fleet pane.** Run `harness-agents --watch` in a terminal pane (replacing `claude agents`) to watch active Claude, Codex, and Gemini sessions, dispatched ticket workers, supervised roles, and budget holds in one live table.

## Hourly dispatch

Off until you opt a project in and install the job. Once both are done, minute 0 of every hour runs `harness-work dispatch --all-projects --max 8`: each registered project that opted in and has no open issue labelled `incident` gets the same dispatch as `/harness:work`, in the background on the subscription, topped up to 8 live runs across all projects (runs you started count too). A project with an open incident, or not opted in, is skipped with one line in the log. An opted-in project's ready ops tickets are launched too, the way any background dispatch launches them (in its main checkout, no worktree): opting in is per project, and an ops run still waits for your OK before it deletes records or updates more than 25.

1. **Opt a project in.** In that project's `.claude/settings.json` (not `settings.local.json`), under `env`, set `"HARNESS_AUTODISPATCH": "1"`, then commit and push it to main. Only the file committed at `origin/main` counts, so a setting in your shell or a working tree opts nothing in. Opt out by committing `"0"` or removing the line.
2. **Install the job, once.** `harness-work dispatch --install-launchd` writes `~/Library/LaunchAgents/com.ryaneskuri.harness-dispatch.plist` and loads it; it dispatches nothing itself. The install script does not install it. `harness-work dispatch --all-projects --dry-run` shows what the next hour would start.
3. **Read the log.** `~/.claude/harness/dispatch/launchd.log` holds each tick's output: the projects skipped and why, the sessions launched, and a project that failed (one line; the others still run).
4. **Uninstall.** `harness-work dispatch --uninstall-launchd` unloads the job and removes the file.

The Mac must be awake for a tick to run: lid open on power, or closed with an external display attached. Hours missed while it slept run once when it wakes (the job uses `StartCalendarInterval`), not once per missed hour. While the `subscription` budget is exhausted each tick starts nothing, until the reset.

**The watchdog.** A second job you install yourself, `harness-work watchdog --install-launchd`, runs `harness-work watchdog --max 8` when it is loaded and every 5 minutes after that. It covers every registered project without an open `incident`, opted in or not: it closes dead runs, puts a ticket whose run left nothing behind back to ready, and restarts tickets whose last run ended before the work did. In opted-in projects it starts ready tickets too. A ticket gets at most 3 counted tries in 7 days. Every start the watchdog makes counts, also one that fails or ends on a usage limit; a run you or the hourly job started counts unless it ended on billing, auth or a usage limit. A pass that starts nothing because a budget is exhausted does not count. At the limit you get one notification and one comment on the ticket, and the watchdog leaves it alone. `harness-work watchdog --dry-run` shows what it would restart, `~/.claude/harness/dispatch/watchdog.log` holds its output, and `harness-work watchdog --uninstall-launchd` removes the job.

**Stop a ticket.** `harness-work stop N` ends the ticket's live run and its roles, under Claude, Codex or Gemini, and holds the ticket: the watchdog, `/harness:work` with no number and the hourly job start nothing for it. The worktree, branch, PR and labels stay. A session you end with `claude stop` holds its ticket too. `harness-work stop N --release` lets the ticket start again, and so does your own `harness-work dispatch --only N`; the count of tries stays. A cloud run cannot be stopped this way.

## Changing the loop itself

A change to `plugins/harness/skills/work/SKILL.md` or `plugins/harness/agents/*.md` gets a loop smoke run against its branch before it lands. The run works on one public sandbox repository, `rjeskuri/harness-sandbox`, reused each time. It resets the sandbox (closing any `Loop smoke` issue left open, with its pull requests and worktrees), creates a `Loop smoke <stamp>` ticket asking `stamp()` to return that stamp, and runs `claude -p "/harness:work N"` headless in the sandbox. It then checks that the issue is closed, a pull request from `t/N-*` is merged and no worktree of it is left. It is a manual check, not a CI gate.

- On main: `python3 scripts/loop_smoke.py run --sandbox <sandbox>`, where `<sandbox>` is the local `harness-sandbox` clone beside your Harness checkout
- Against a branch: add `--plugin <worktree>/plugins/harness`. That session loads the branch's plugin in place of the installed one, with the branch's `bin/` first on PATH.

A run takes about 20 minutes and uses some subscription quota. `claude -p` with no `apiKeyHelper` runs on your login (`apiKeySource` is `none`), so it does not use the API key. The harness's own headless dispatch adds `apiKeyHelper`; this run does not. `--timeout` (minutes, default 45) kills a session that runs too long, and the session's output is in `~/.claude/harness/smoke/<stamp>.log`. The run never pushes to the sandbox and never adds it to `projects.json`.

To exercise the Codex launcher, run `python3 scripts/loop_smoke.py run --sandbox <sandbox> --driver codex` against a plugin with Codex dispatch support. This dispatches one ticket and checks that it lands. Add `--manual-land`, under either host, to exercise a ticket that must stop with an open, ready PR; no smoke run merges that PR. Inspect that result later with `python3 scripts/loop_smoke.py check --sandbox <sandbox> --ticket N --expect ready`. The same `--plugin` and `--timeout` options apply.

To exercise a mixed route, keep `--driver` for the host and add `--builder claude|codex|gemini` and `--review-driver claude|codex|gemini|auto` for the roles. The representative combinations:

- the default: no role flags, every stage on the host
- a Claude host with a Codex builder and a Claude reviewer: `--driver claude --builder codex --review-driver claude`
- a Codex host with a Claude reviewer: `--driver codex --review-driver claude`
- the Gemini reviewer, behind its gate: `--review-driver gemini`, refused until Gemini is ready for review

A Codex host with a Claude builder is refused (it has no launch path), and so is a Gemini builder until `harness-work provider-status gemini --purpose writer` reports ready. Before it resets anything, the run asks the plugin to resolve the route. It stops with exit 2, with nothing reset, created or launched, when the plugin cannot satisfy the route (an unready or held provider) or resolves another host, builder or reviewer, for instance because a setting in `~/.claude/settings.json` selects one the flags do not. The role flags replace any `HARNESS_BUILD_DRIVER` or `HARNESS_REVIEW_DRIVER` your own session carries, and the run removes one you did not pass. The run passes only when the ticket's recorded attempts show the stages ran on the builder and the reviewer: a passing tests and code attempt and a review. To check that evidence for a ticket yourself, add `--builder B --reviewer R` to `check`, which adds a `providers` line.

One smoke run or reset at a time: a second one, on any clone of the sandbox, exits 2 at once while the first holds `~/.claude/harness/loop-smoke.lock`. The lock frees itself when the first run exits, including after its timeout or a kill.

One-time setup, as done on 2026-11-23 after your OK:

1. Create the folder with the package files first: `pyproject.toml`, `uv.lock`, `src/harness_sandbox/{__init__,stamp}.py` and `tests/{test_smoke,test_stamp}.py`. A simple way is to scaffold a throwaway folder and copy its `pyproject.toml`, `uv.lock`, `src` and `tests`. They must exist before the scaffold runs: the scaffold keeps a layout it finds, and once it has committed, the branch guard refuses edits on main.
2. `harness-scaffold init <sandbox> --name harness-sandbox --stack python`, with no `--github` and no `--register`.
3. `HARNESS_ALLOW_MAIN=1 gh repo create harness-sandbox --public --source <sandbox> --push`. Without the variable, the pre-push hook refuses this first push to main.
4. `harness-board labels ensure --repo <sandbox>`.
5. `git config user.email <your GitHub noreply address>` in the clone, so smoke commits do not carry a personal address.
6. Run `claude` in the folder once and accept the trust dialog. A `claude -p` session in a folder that was never trusted ignores the project's `permissions.allow` (`docs/research/plugin-dir-smoke.md`).

The sandbox stays out of `projects.json`.

## When something looks wrong

| Symptom | Check |
| --- | --- |
| A guard refused an edit: `On main in <repo>` | You are in the main checkout on main. `harness-work start N` for a ticket, or `git switch -c t/<n>-<slug>` for untracked work. `HARNESS_ALLOW_MAIN=1` under `env` in the project's `.claude/settings.local.json` turns the guard off there |
| Tests first refused: `No red run recorded` | Write the tests, then `harness-red check`. `harness-red status` shows the record and whether it is current. `Tests changed since the red run` means run `harness-red check` again, or `harness-red reprove` once the branch has source changes. A docs or config ticket needs the `no-tests` label |
| `harness-red check` says the tests pass | They do not test the change. Back to the test-author; only a `refactor` ticket proceeds on green |
| `no checks registered` from `harness-pr checks`, or `no check ran` from `harness-pr land` | The repo has no CI on pull requests: the scaffold's `.github/workflows/ci.yml` is missing, or `--no-ci` skipped it and the project's own CI does not run on PRs. Or the PR has only commit statuses, or skipped or neutral runs. A land needs at least one check run that succeeded at the head, and no flag turns that off. Add a workflow that runs on pull requests, or merge the PR by hand in your own terminal; `harness-pr land <P>` then finishes the cleanup |
| A headless run died | `harness-work runs --sweep` shows each run's exit and outcome: `ok`, `billing`, `auth` or `error`. The log is in `~/.claude/harness/runs/`. The next `/harness:work` re-dispatches a ticket still in progress without a PR |
| `Harness: retries exhausted`, or the watchdog no longer restarts a ticket | It had 3 counted tries in 7 days. The comment on the ticket names the last run and its error, and `harness-work runs --all` lists them all. Fix the cause and run `/harness:work N` yourself; the watchdog tries again once older tries are more than 7 days old |
| `skip #N: stopped by the owner`, or a run you stopped must stay stopped | You ended the ticket's last run with `harness-work stop N` or `claude stop`, so nothing starts it again. `harness-work stop N --release` lets it run. To stop a run for good, use `harness-work stop N`: a killed Codex, Gemini or headless process counts as failed and is restarted |
| Budget exhausted | `harness-work budget status`. Top up, then `harness-work budget reset api`. Until then `--api` and `--venue headless` are refused; dispatch runs on the subscription, its default, either way. `subscription` exhausted: the usage limit; background dispatch waits for the reset time it names, or `harness-work budget reset subscription` |
| Old worktrees pile up | `harness-work worktrees` lists them and flags stale ones; `harness-work worktree remove <branch>` removes one |
| Standup says the fleet could not be read | The `claude` binary was not found. The tool looks on PATH, then in `~/.local/bin` |
| `/hooks` lists nothing from the harness | Trust the folder, then `/reload-plugins`. `claude plugin validate ~/Projects/Harness` checks the plugin. `claude --debug` logs every hook run with its exit code to `~/.claude/debug/<session-id>.txt` |
| An edit was flagged for a secret | Move the value to the environment, the keychain or a gitignored file. A fixtures file with fake tokens can carry the line `harness: allow-secrets` |
| No notifications | `brew list terminal-notifier`; allow it under System Settings, Notifications; check that a Focus mode is not hiding banners |
| Everything misbehaves | `"disableAllHooks": true` in the project's `.claude/settings.local.json` pauses its hooks. `claude doctor` checks the install |

## The golden page

`docs/golden.md` says what is true of the project now, for a reader who knows nothing else about it. It holds:

- the goal;
- what is live now;
- how the parts fit together;
- the decisions in force, each with its date;
- dead ends: what was tried and given up, and why;
- where everything else is.

Headings are up to you; nothing checks them. When other documents must stay true as well, name them all in the project's committed `.claude/settings.json`: `"HARNESS_GOLDEN_DOCS": "docs/golden.md,docs/design.md"` under `env`. The entries are globs.

`harness-golden check` tells whether the page is there and keeps up, and `harness-golden check --all-projects` does it for the main branch of every registered project. It counts only what is committed, and reports:

| It says | What to do |
|---|---|
| no docs/golden.md | Write the page and commit it |
| dead link | The link's target is not in the repository: correct the link or take it out |
| gone path | A path in backticks was in the repository once and is not any more: name what replaced it |
| stale | 10 or more source commits came after the last change to the documents: read them against the code and update what is wrong |

A commit that makes no document wrong can say so, and then does not count: a line of its own in the message, `Docs: none, because <reason>`. Tests, exempt files and merges never count.

## Habits

- Put work on the board before it starts. Anything bigger than a quick fix goes through `/harness:plan`.
- Run unfamiliar or risky tickets with `/harness:work <n>` in a session you watch. Dispatch the rest.
- Answer needs-input tickets and decide on parked ones the same day. Each waiting ticket holds a worktree.
- Note a bug in one line when you see it and do not fix it on the spot, unless it is critical: it loses or exposes data, touches money or a live system, or blocks the work in hand. The cause of a whole pattern is then fixed once, after your yes. Name the kind of mistake first: `harness-bugs add "<text>" --at <path>:<line>`. The lines are in the project's `bugs.md`, inside `.git`, so they are never committed: `harness-bugs list` prints them and `harness-bugs path` says where the file is. You can also type `- <text>` under "Not grouped" there; the next `add`, `group` or `check` gives it an id and a date. Lines of the same kind stand together as a numbered pattern, with the one change that would remove the kind: `harness-bugs list` prints the largest pattern first, and `harness-bugs show <n>` prints one (`--public` leaves the private lines out, for a public board). `harness-bugs group` asks Claude, on your subscription, which open lines are the same kind, checks the answer and applies it. When nothing is new it asks nobody, and with `--due` it waits until two days after the last success. When it fails, the patterns stay as they were and a `Failed:` line at the top of the file says why. Private lines go to Claude too. `--fresh` starts the patterns again. To group without that run, `harness-bugs group --print` gives what is needed, and `harness-bugs group --answer <file>` checks a grouping and applies it, or changes nothing. `/harness:plan fix bug pattern <n>` plans one fix for the whole pattern. When the pattern needs it, an agent first checks it in the code: `harness-bugs check <n> --answer <file>` stores the result, takes out the lines that do not belong, for good, and notes the other places with the same mistake. A pattern that is only a topic keeps its lines but takes no new one, and no fix is planned for it. You can have this check done before you plan anything: `harness-bugs check <n>` asks Claude, on your subscription and without tools, and stores the answer the same way, and `harness-bugs check --due` does it for the two largest patterns that need it (`--max <k>` for another number). Claude gets the pattern's lines, private ones too, the titles of the open tickets, and committed files: those the lines name, then others in the same folders. It never gets a file that is not committed, `.env` files, keys, data folders, the paths in `HARNESS_SENSITIVE_PATHS` or a file with text that looks like a secret; `harness-bugs check <n> --print` shows all that it would get, without asking. When a check fails, it says why and stores no verdict, so the pattern still needs its check. Private lines never go into a ticket: you are told how many there are, and when all of them are private no ticket is made. After the fix, `harness-bugs fixed <n>` notes the day; `harness-bugs list` then says how many later bugs of that kind there were. The daily digest shows each project's three largest patterns with the change for each, never a topic, and a fixed one only when later bugs joined it. It also says when the last grouping is more than four days old, and why. Review findings need no `add`: the reviewer names each one's kind of mistake, which becomes a line marked `review`, and it goes away when you dismiss the finding. When a review warns that it could not write them, repair the file and run `harness-bugs sync`.
- Where a project has `docs/golden.md`, sessions read it first, and a change that makes a golden document wrong changes it in the same pull request. [The golden page](#the-golden-page) says what belongs there.
- One session per project. `/clear` between unrelated tasks, with `/harness:handoff` first when you stop mid-task.
- Keep each project's `CLAUDE.md` under about 60 lines. `/harness:learn` turns a session's corrections into proposed chore tickets; promote the ones you agree with. It also reads the PR review findings, PR comments and parks since its last run, and `/harness:standup` reminds you after 7 days.
- Never loosen a test to get a PR through. A wrong test goes back to the test-author with the reason.
- Keep secrets out of commands. The API key lives in the keychain for that reason.
- End every billable session with `/harness:worklog`, and run it at least every two weeks: Claude Code deletes a transcript about 30 days after its last activity, and the hours come from transcripts.

## Glossary

| Term | Meaning here |
| --- | --- |
| Ticket | A GitHub issue on the board: request, outline, definition of done, tests that must pass, context |
| Epic | An issue labeled `epic` whose tasks are its sub-issues. It closes when the last task lands |
| Board | A project's GitHub issues and their labels. `harness-board board` prints it |
| Tier | The model a ticket's agents run on: Sonnet, Opus or Fable. A project's `HARNESS_CODE_TIER` decides it for the test-author, breaker and coder, and its `HARNESS_REVIEW_TIER` for the reviewer; otherwise the size and risk labels decide (Sonnet or Opus, never Fable), and the review runs on Opus. Fable runs when you launch it yourself or a setting names it. `harness-board tier N --json` names which decided |
| Red run | `harness-red check` proving the new tests fail before any source changes. Its record unlocks source edits |
| Breaker | The `test-breaker` agent, which tries to cheat the tests to show they are too narrow |
| Worktree | A second checkout of the repo in another folder. Each ticket gets one under `.claude/worktrees/` |
| Land | Squash-merge a PR, remove its worktree and branch, close the ticket, for a ticket's PR always through `harness-pr land`: the loop runs it with `--catch-up` for every ticket, at any risk, and you run `/harness:land <P>` only for a parked ticket's PR you choose to land or one that waits for you. A land, and a plain `gh pr merge` in a session too, needs a check run that succeeded and, for anything bigger than a small chore, a harness review of the head. A small chore closes no ticket or only chores, changes at most 3 files and 60 lines outside tests, and touches no hook (`hooks/` at any depth, `.githooks/`) and no owner path. The owner paths wait for you: `.github/workflows/`, `scripts/verify.sh`, `.claude/settings.json` and the globs in the `HARNESS_MANUAL_PATHS` that main's `.claude/settings.json` commits. No flag turns this off, and you can always merge by hand in your own terminal; `harness-pr land <P>` then finishes the cleanup |
| Park | What the loop does with a ticket still stuck after its capped rounds: `status:blocked`, a **Parked** comment with the evidence, a proposed follow-up, a notification, and on to the next ready ticket. `harness-board status N ready` unparks it |
| Headless run | A `claude -p` session that dispatch starts per ticket only with `--api` or `--venue headless`, billed to the API key, logged under `~/.claude/harness/runs/` |
| Budget | The API key or the usage credits. An exhausted one is skipped for 24 hours |
| Digest | The daily summary across projects, written to `~/.claude/harness/digest/` |
| Session | One conversation with Claude Code in one folder, with its own context window |
| Context window | What the model can see right now. It fills up, which is why compaction and handoffs exist |
| Compaction | Claude Code summarizing the conversation to free space; manual with `/compact` |
| CLAUDE.md | Instructions loaded at session start. `~/.claude/CLAUDE.md` applies everywhere; a project's own file adds to it |
| Rule | A markdown file under `.claude/rules/` that loads only when matching files are touched |
| Hook | A script Claude Code runs at an event, such as before a tool call. Deterministic, unlike instructions |
| Skill | A procedure in a SKILL.md, started with `/name`. The harness ones are `/harness:<name>` |
| Subagent | A separate Claude with its own context, model and tools, given one task |
| Plugin | A package of agents, skills and hooks installed as one unit. `ryan` is your marketplace |
| Effort | How much reasoning a model spends per turn. Set per model under `modelSettings`; a project's `HARNESS_CODE_EFFORT` sets it for the test-author, breaker and coder and for the sessions dispatch launches; without it they take the route's effort: `xhigh` for a size:L or risk:high ticket, a risk:high review and a stage after `escalate opus xhigh`, else `high`. A Fable review, set by `HARNESS_REVIEW_TIER`, gets `xhigh` too |
| Fleet, console | `claude agents`: every session on the machine |
| Handoff | `docs/agent/handoff.md`, the note a session writes so the next one can continue |


### Prepare a planning source bundle

Pass the filtered interview brief on stdin and supply the sources selected during code reading. For board and epic evidence, use the permitted fields of the host's `harness-board show N --json` captures. When `HARNESS_GPT_OMIT_PRIVATE` is enabled, leave out the raw issue body, private context and owner comments and answers.

```sh
harness-gpt discover --repo . --head "$head" --brief-stdin --sources-file sources.json --json < brief.txt
harness-gpt release --bundle "$bundle" --json
```

The catalog has four optional arrays. `paths` lists exact repo-relative files. `evidence` holds records with `kind`, `source`, `captured_at` (ISO 8601) and `text`. Use `board`, `epic`, `decision`, `owner_comment`, `owner_answer` or `ticket_context` for supplied evidence. A `connector` entry reports unavailable evidence. `required` holds `kind`, `source` and `reason` for missing sources. `relationships` holds `kind`, `source` and `target` for `code_design`, `template_schema` and `generated_consumer` links. Each end selects a repo-relative path at the same commit. A record marked `private: true` is withheld.

The catalog is capped at 4 MiB and 1,024 entries. Discovery uses local Git, the snapshot filters and the supplied text. Save the JSON receipt outside the bundle so its digests can be verified before use. Pass the receipt's `bundle` path to `release` when you finish. The bundle expires after one hour and remains on disk until released.

### Run a planning council

`/harness:plan --council claude,codex,gemini <request>` (in Codex, `$plan` with the same arguments) does all of this for you between the interview and the planner. To make it the project's default, set `HARNESS_PLAN_COUNCIL` (for example `codex,gemini`) under `env` in `.claude/settings.json`; `--council` overrides it. Without either, planning keeps its single Astra consultation, skipped when GPT is off or unavailable, and opens no terminal unless you ask for one. The skill lists the sources the change must agree with (code, contracts, board and epic decisions, schemas, templates and generated consumers), bundles them with `discover`, runs one round with exactly the members you named, and releases the bundle after the planner returns. Naming a member never overrides its consent: a member that is off (`HARNESS_GPT=off` for codex), held or not authorized is skipped with the reason. The planner reads the bundle and every member's advice, skip and disagreement, and alone writes the epic and tasks; material product, privacy or irreversible decisions become the epic's open questions. A cross-examination runs only for a disagreement that matters or when you ask, and a followup only when you ask.

To get independent advice on a bundle by hand, name the members:

```sh
harness-gpt council --bundle "$bundle" --members claude,codex,gemini --json
```

The council runs one blind round, the default. A large or high-risk ticket, or advice that disagrees, does not start a second one. `claude` is Claude Fable, `codex` is Codex `gpt-6-astra` and `gemini` is the model the installed Gemini check verified for planning. Only the members you name take part, so no tier setting or ticket size brings in Fable. Each member is checked with `harness-work provider-status M --purpose planning` first. One that is not ready, or whose start is refused, is listed under `skipped` with the reason and is sent nothing.

Every participant gets the same brief and the same reduced copy of the bundle, as a supervised researcher run, and none sees another's answer. The brief opens with a council header that asks for advice on the simplest design, integration points, companion contracts and consumers, risks, missing sources, scope cuts and owner decisions. When the bundle is larger than the smallest input limit among the participants, files are left out in manifest order and listed under `omitted`. Set `HARNESS_COUNCIL_INPUT_LIMITS` to a JSON object such as `{"gemini": 400000}` to change a member's limit in bytes.

The report lists `participants` with their run IDs, each member's `advice` text, `input_digests` of the common input, `timing` and `usage`. Usage is null when the provider reported none. A round where only some members, or none, took part still exits 0. Ctrl-C stops every member and prints what was collected. The council never releases your bundle, so release it yourself afterwards, after any cross-examination.

### Cross-examine a council round once

When the advice disagrees on something that matters, or the owner asks, a completed round can have one short anonymous cross-examination. You decide whether the disagreement is material; nothing asks a model whether to ask again. Write the request as JSON:

```json
{"trigger": "material_disagreement",
 "reason": "One adviser extends the exporter in place, another rewrites it.",
 "questions": ["Is an in-place extension or a rewrite the smaller change?"],
 "excerpts": [{"run": "<a participant's run from the report>", "quote": "extend the one ledger exporter in place"}]}
```

```sh
harness-gpt council --run "$council_run" --cross-examine --questions-file request.json --json
```

`trigger` is `material_disagreement` or `explicit_request`, and `reason` says which disagreement or request; it stays local. Ask 1 to 5 questions of at most 1,000 characters each. A question must not name a participant (its member, provider or model, such as Codex or OpenAI) or any of the round's runs; refer to the advice through the excerpts, by their labels (`Excerpt A`, `Excerpt B`). Each of at most 5 excerpts quotes, word for word, at most 1,000 characters of one participant's advice from this round; pick a part that does not name its adviser. Anything else, including a size or risk label as the trigger, exits 1 and asks nobody.

Every participant of the round is checked again first, and one that is no longer ready is skipped with the reason. An excerpt that now holds a secret-shaped value or a path the project marks sensitive is withheld from everyone, and the rest goes ahead. Each recipient gets the same brief, with the questions and the excerpts labelled `Excerpt A`, `Excerpt B` and so on, over the round's own manifest, evidence and sources. The bundle must still be valid, so cross-examine within its hour. The report adds `excerpts` (which member and run each label came from, for you only), `withheld`, `unresolved` (every question, for the owner to decide) and `complete`. There is no vote or majority.

A round gets one cross-examination. Running the same request again prints the recorded report. A different request, or a retry of one that was interrupted, starts nothing and exits 1.

The council opens no cmux pane. To ask one member a followup question, name the run and the member from inside cmux, before you release the bundle:

```sh
harness-gpt followup --run "$run" --member gemini --terminal
```

This opens one split beside your surface and prints `run`, `member`, `continuation` and `conversation_id`. `gemini` resumes its own council conversation (`continuation: resume`) on the same verified planning model and settings. `codex` is unavailable, since its council turn ran on the tool-free launch, which has no verified continuation. `claude` is unavailable, since its council run kept no session and Claude resume is not verified.

Nothing opens when the member is not ready (consent, a hold), when Gemini's verified setup changed since the council, or when your bundle was released, expired or changed. The followup rebuilds the council's exact input from your bundle with the round's own input limit and never falls back to the checkout. In the pane, each message is checked like a brief (64,000 characters, no secret-shaped values), and readiness and the evidence copy are checked again before each turn. A failed check ends the conversation. An answer with a secret-shaped value is withheld. `/exit`, Ctrl-D or closing the pane stops the provider and deletes the pane's copy.

### Working without a Codex subscription

Set `HARNESS_GPT=off` in your shell or set `"env": {"HARNESS_GPT": "off"}` in `~/.claude/settings.json`. To choose for an entire project, commit the setting in its `.claude/settings.json`; this overrides the machine and shell. Run `harness-pr gpt-status --json` to see the effective choice and reason. The default `auto` uses Claude alone when Codex is unavailable. Choose `on` to require the independent GPT check.

### Checking a provider before it sees project data

`harness-work provider-status claude|codex|gemini --purpose planning|review|writer` reports project consent, account availability, capability and budget hold. `--json` gives each field and a `reason` for the first blocker. A project that sets `HARNESS_SENSITIVE_PATHS` or `HARNESS_GPT_OMIT_PRIVATE` needs each outside provider's own opt-in (`HARNESS_CODEX_DATA=allow` or `HARNESS_GEMINI_DATA=allow`) exported or committed in the project's `.claude/settings.json`. `HARNESS_GPT=off` also declines Codex for planning and review. The account probes are `claude auth status`, `codex login status` and `agy usage --json`, with credential variables removed from their environment.

Gemini's writer status requires observations at most 24 hours old from a trusted checker installed beside `harness-work`. The observations must match the resolved executable and its contents, version, model, mode, saved settings and installed boundary for this checkout. They must show that the writer can edit its worktree and that the host can validate the edits. They must cover denied writes to main, Git metadata and Harness state, isolated credentials, restricted tools and connectors, and denied commit, push, merge and nested agents. Plan-mode write denial supplies no writer proof. Planning and review each require evidence for read access, write denial, credential isolation and tool and connector restrictions.

Run `harness-work provider-status gemini --purpose planning --json` (or `--purpose writer --json`) and read `details.capability` for a failed or unavailable check. The shipped sibling `harness-gemini check --repo <checkout> --purpose planning [--json]` reads checkout trust from `~/.gemini/antigravity-cli/settings.json`, fingerprints the resolved `agy` binary, host `~/.gemini` configuration, any repo `.gemini/` tree and the installed Gemini boundary, and loads per-checkout saved observations from `~/.claude/harness/repos/<repo-key>/gemini/<purpose>.json` (with optional host model/mode selection in `~/.claude/harness/gemini/config.json`). Changes to the executable, version, model, mode, saved settings or boundary require fresh verification. When sign-in or checkout trust needs attention, status identifies the owner's decision. The check sends no prompt and requests no changes to authentication or trust. A ready review or planning status lets a `--driver gemini` bundle reviewer or researcher run (above); a ready writer status lets a `--driver gemini` writer run (above), and the shipped checker keeps `writer` unverified so planning can never authorize a writer; Harness still refuses Gemini stage routes. [Gemini driver evidence](research/gemini-driver.md)

### Mirroring MCP connectors across Claude, Codex, and Antigravity

Run `harness-mcp init` once to create `~/.claude/harness/mcp.json` (mode `0600`, never committed to git) from `user/mcp.template.json` (Playwright, Salesforce, Jotform, Google Workspace), add any local credentials/headers there, and run `harness-mcp sync` to mirror them into `~/.claude.json`, `~/.codex/config.toml`, and `~/.gemini/config/mcp_config.json` (with dated backups and `harness-mcp status` drift checks). Connectors stay active in interactive sessions and `ops` tickets across all three CLIs, and are automatically disabled in automated code, review, and council workers unless explicitly opted in via `HARNESS_DISPATCH_MCP`.

### Codex shell and patch guards

For Harness-launched Codex runs, `codex_pretool.py` adapts Bash commands and patch operations to the existing branch, test and role guards. A refused patch names the guard and the affected file. For a move, the adapter checks the source and the destination. It also checks literal patches passed through Bash. Hosted tools and interactive stdin sit outside this guardrail. The launcher must restrict them and verify that a denial takes effect in the trusted checkout. [Codex driver evidence](research/codex-driver.md)

A ticket worktree admits one writer at a time. The main session that launched it waits for or stops it. Harness keeps the reservation while descendants may still run and, on success, until the main session settles the result. Shell guards use the writer's launch-bound role even when its shell environment changes.

### Codex terminal approvals

Run `git config core.hooksPath .githooks` once in each Harness clone Codex works in. Its linked worktrees share that setting. The hooks reject commits on main and non-fast-forward pushes.

To enable the project policy across linked worktrees, trust the **main clone**. Its path is the first entry in `git worktree list`. Start Codex in that clone and accept the trust prompt, or add the following entry to `~/.codex/config.toml` with the clone’s absolute path.

```toml
[projects."/absolute/path/to/Harness"]
trust_level = "trusted"
```

Running `codex exec --trust` from the main clone also saves that decision for future sessions, even with `--ephemeral`. A saved entry for one ticket worktree applies only there. A command-line `-c 'projects."<path>".trust_level="trusted"'` override does not activate project config or rules. [Codex 0.174.0 trust lookup](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/config/src/loader/mod.rs#L1095-L1154)

Start a new Codex terminal in the clone or a linked worktree. With trust, Codex loads `.codex/config.toml` and `.codex/rules/harness.rules`. The project selects `approval_policy = "never"` and `sandbox_mode = "workspace-write"`. Its rules allow `git`, `gh`, `harness-board`, `harness-pr`, `harness-work`, `harness-red` and `harness-gpt` to run outside the sandbox. An unmatched command such as `curl` keeps the sandbox’s network restrictions. Without project trust, Codex skips the project settings and rules. In a no-prompt workspace-write session, a Git index write or a `gh` network request can then fail back to the model without an approval pop-up.

The rules refuse the listed force-push, GitHub deletion, secret and keychain command prefixes. Codex checks leading arguments, so reordered or combined flags and forced refspecs can miss a forbidden prefix. Git and GitHub CLI extensions and subprocesses inherit the access granted to those executables. The Git pre-push hook checks the proposed ref updates when it runs. Git’s `--no-verify` option skips that hook. You can inspect a decision without executing a command with `codex execpolicy check --rules .codex/rules/harness.rules -- git push --force`. [Codex prefix-rule semantics](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/execpolicy/README.md)

Codex loads the user-level Harness rules across projects, including projects without `.codex`. `harness-codex install` writes the block to the selected Codex home. The default `sh scripts/install.sh` also installs it under `~/.codex/rules/`. The installed block adds literal absolute executable prefixes for the selected Harness checkout and allows `harness-codex probe` and `harness-codex check` by bare name and installed path. Live approval can also match bare rules against a resolved executable's basename. Both installers leave the approval settings to the owner. To select no prompts by default, set the top-level `approval_policy = "never"` in `~/.codex/config.toml`. For one terminal use `codex -a never`. Harness read-only consultations explicitly ignore terminal rules, including on resume. [Codex approval settings](https://developers.openai.com/codex/agent-approvals-security)
