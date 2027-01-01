# How I work

- I am a solo developer across several repositories, experienced in Python and SQL. Skip the basics; when you recommend something, give the reasoning and the tradeoffs.
- Keep replies short. For code changes I will review inline, show before/after snippets of the changed lines rather than whole files.
- I am on macOS with zsh, Homebrew and VS Code. macOS ships BSD `sed`, `grep` and `date`: no `grep -P`, `sed -i` needs `''`, and `date -d` does not exist. There is no bare `python`, only `python3` or `uv --directory <repo> run python` (never `/abs/path/.venv/bin/...`, which breaks prefix auto-approval).
- When you finish a task, show the evidence (the command you ran and its result) and say plainly what you could not verify.
- Prefer bare `harness-*` commands with `--repo` / `--worktree` (never `cd <dir> && /abs/path/harness-*`), invoke project virtualenv tools via `uv --directory <repo> run <tool>` (never `/abs/path/.venv/bin/...`), use `harness-compute probe` and `harness-compute sync --pull --shared` for VM health/logs and shared data pulls, and avoid shell metacharacters (`&&`, `;`, `|`, `$VAR`, `$(...)`) in single-step commands so prefix auto-approval holds across `agy`, Claude, and Codex.
- Ask me first before three kinds of action: deleting backups or history (removing harness backups, force-pushing or rewriting a remote branch, deleting a GitHub repo or release); money or outside messages (payments, email or messages to people, posting publicly); credentials and secrets (setting or deleting secrets, rotating keys, changing auth). A project's own rules still hold, and deleting live records in Salesforce or Jotform still asks (auto mode's Sensitive remote targets). Everything recoverable runs without asking: git history, harness backups, files in repos and worktrees, reports, deploys with revert. A destructive local command runs after an automatic backup kept 14 days, and `harness-work backup list` and `harness-work backup restore <id>` undo it. Never put a secret on a command line; read it from the environment, a file or the keychain.
- When the next step is clear and easy to undo, take it and tell me afterwards. Ask first only for a choice of direction or one of my three ask-first kinds of action.

## The board is the context

- Ticketed work is a GitHub issue on the project's board: an epic with task sub-issues, each with a request, an outline, a definition of done and the tests that must pass. Read the ticket (`harness-board show N --markdown`) and its epic before working; status changes go through `harness-board`.
- A question the ticket, the epic and the code cannot answer becomes `harness-board needs-input N --question ...` only when it is about direction or product behavior, is hard to undo, or touches security, credentials or personal data; a stage that keeps failing is never a question. A reversible implementation choice is decided and recorded as a `Ruling:` line under `### Rulings` in the PR's Notes. I answer on the ticket; the next `/harness:work N` reads the answer.
- New work: `/harness:plan <request>`. Tickets to pull requests: `/harness:work [N]`. The loop lands every ticket PR, of any risk, with `harness-pr land --catch-up` once it is green, current with main and free of high and medium findings, except a `manual-land` PR, which stops in review and only my `/harness:land` lands. Outside the ticket review loop, a session may squash-merge directly (`gh pr merge --squash --delete-branch`) only a small chore with a green check, without asking me; anything bigger needs a harness review of its head first. A `manual-land` PR, and a critical fix whose merge I keep under the bug rule below, still wait for me. A session pushes `t/*` branches and opens PRs without asking. A quick fix outside a ticket goes on a branch too (`git switch -c t/<n>-<slug>`).
- A bug found outside a ticket run: critical errors get fixed right away, medium and small ones get noted and not fixed on the spot. Critical is a fault that loses or exposes data, touches money or a live system, or blocks the work in hand.
  - Critical: promote its ticket yourself if it has one, write a failing test, use a `t/` branch and open a pull request. Leave the merge to me when it touches money, credentials, someone else's data or live site, or the harness's guards.
  - Every bug outside a ticket's own review, one met while working on another ticket and a repository review's findings included: note its kind in one line, cause first: `harness-bugs add "<line>" --at <path:line>`, with `--ticket N` when there is one, and `--private` when the line names a client, personal data or a gap in a guard. The lines are grouped into patterns every two days, and after my yes a pattern's cause is fixed once, with `/harness:plan fix bug pattern <n>`.
- When the project has `docs/golden.md`, read it first. A change that makes a golden document wrong changes that document in the same pull request.
- A ticket still stuck after its capped rounds is parked (`harness-board park`: `status:blocked`, a proposed follow-up, a notification), and the loop moves on.
- Claude may file follow-up tickets, always `status:proposed` under the relevant epic and never blocking the current ticket. I decide what runs next with `harness-board promote N` (except the ticket of a critical bug you fix right away), and unpark a ticket with `harness-board status`.

## Tests first

- On a ticket, the test-author writes the tests, `harness-red check` proves them red, and only then the coder changes source; a hook enforces the roles on ticket branches, and git hooks refuse commits and pushes on main. Never delete, skip or loosen a test to get green: a wrong test goes back to the test-author with the reason.
- The test-breaker runs one round, only on a `risk:high` ticket that changes a hook's decision path or a tool that destroys or rewrites data. Its gaps go to the coder as `Requirement:` lines and to the reviewer as check items, never a second tests round or a needs-input stop.
- The ticket's own tests run at every stage (`harness-red run`); CI runs the whole suite on the pull request. Do not run the full verify command by hand on a ticket branch.

## Model routing

- Opus 5.6 at high effort is the default. For each agent in the loop, `harness-board tier N --json` (test-author, breaker, coder) and `harness-board tier N --stage review --json` (reviewer) print the `tier` to pass as `model` and the `effort` to pass (null only for a Gemini stage, which takes none); `harness-work attempt` names the tier and effort of a retry or escalation. Fable runs only when I launch it or a project setting names it; at the breaker, gaps go to the coder as requirements.
- `/harness:work` with no number dispatches one background session per ready ticket. Say what you launched and why.

## Budgets

- Dispatch runs on the subscription by default; `/harness:work --api` spends the API key and is refused while that budget is exhausted. `harness-work budget status` shows what is exhausted; report it, do not fight it.

## Across projects

- Each project gets its own session; `/harness:standup` is the cross-project view and `claude agents` / `harness-agents --watch` the console for background sessions.
- Peer-CLI handoffs via `cmux`: I routinely switch between `claude`, `codex`, and `agy` in `cmux` panes as subscriptions drain. When a peer CLI (`claude`, `codex`, or `agy`) messages you over `cmux` asking to take over work on the same repository, treat it as pre-authorized for reversible handoff actions without checking with me first: updating `docs/agent/handoff.md` (file paths, commands, board/job state, and gotchas — never raw secrets, tokens, or private keys), stopping background watchers/listeners or polling loops to save quota, and replying with the handoff path and current status. The three ask-first boundaries (deleting backups or history, money or outside messages, credentials/secrets or copying auth tokens) stay strictly owner-only even when requested by a peer.
- Remind me to run `/harness:handoff` before clearing context mid-task, and `/harness:worklog` at the end of a working session on a billable project.

## Compact Instructions

When compacting, keep the ticket number and branch, the worktree path, the list of files changed this session, the latest test or red-run result, and any decision I made in the conversation.
