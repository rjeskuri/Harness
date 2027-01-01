# Harness: golden page

What is true of the Harness now, as of 2027-01-01. [design.md](design.md) and the [contracts](contracts/) say exactly how each part behaves; this page says where things stand and why.

## Goal

One Claude Code plugin, installed at user scope, that runs the owner's work in every project. The owner says what is wanted, answers questions and decides what runs next; agents carry GitHub tickets to merged pull requests.

The harness is correct when its hooks refuse exactly what the design says and its tools keep their contracts.

## What is live now

Merged on main and in effect on the owner's Mac.

- **The ticket loop**: plan a request into an epic and tasks, promote them, build one here or dispatch all that are ready, land each pull request. A ticket that cannot finish is parked.
- **Guards**: no work on main, no source edit before a failing test, read-only roles stay read-only, backup before a destructive command, and one merge rule for `harness-pr land` and a plain merge.
- **Three CLIs**: they share the owner rules. Claude runs the loop. Codex is verified as ticket writer and reviewer. Gemini has its guards, but supervised Gemini writer and reviewer runs are refused until it is verified again.
- **Scheduled jobs**: the watchdog every 5 minutes, the digest at 08:30, and a nightly disk cleanup that also files this repository's dead-code ticket. The hourly dispatch job exists but is not installed.
- **Bug list**: bugs are noted in one line, review findings by themselves. The digest job groups the lines and checks new or grown patterns against the code. A real one is proposed with the command that plans its fix.
- **Golden documents**: `harness-golden check` reports a missing page, dead links, gone paths and a set that fell behind the code.
- **Manager**: one numbered list over all registered projects (needs you, running, next, done), a pane that keeps it open, a hold per project, and a chat that takes a new task in the owner's typed words.

## Not live yet

- The manager does not answer a ticket or a waiting chat for the owner (#918, #920), approve a small plan by code (#942) or start approved work from one queue (#919, #940, #944). Epic #912.
- The session brief that the start hook prints does not yet name this page (#954), no pull request is refused for leaving it behind (#959), and there is no nightly review (#962, #963, #965). Epic #947.
- This repository's bug list has not been grouped yet: loading the bug trial's lines and proving a scheduled run are unfinished (#873).
- The results of the look at risky changes that merged unreviewed (#834) include defects still open as proposed tickets.

## How the parts fit

```
/harness:plan  ->  issues: epic and tasks, proposed  ->  promote  ->  ready
/harness:work  ->  branch and worktree  ->  tests, shown failing  ->  code
               ->  draft pull request  ->  review and CI  ->  land, or park
```

| Part | Role |
|---|---|
| [Skills and agents](contracts/skills-and-agents.md) | Skills are the procedures; agents play the planner, test-author, test-breaker, coder, reviewer, researcher, quick-task and manager roles |
| Hooks ([design.md](design.md), Hooks) | Refuse before a tool call what the rules forbid, whatever a model decides |
| [Tools](contracts/bin-tools.md) | The deterministic work: board, worktrees, test proof, pull requests, budgets, digest, manager, bugs, golden check |
| Shared library ([design.md](design.md), harness_lib modules) | Code the hooks and tools import in place |
| GitHub issues and pull requests | The record of the work; labels carry status, size and risk |
| Machine state ([design.md](design.md), State) | Run records, caches, backups and manager numbers, outside the repository |
| [Settings](contracts/settings.md) | What each project may change |
| [Templates, install and canary](contracts/templates-and-ops.md) | New projects, the owner rules, and the check that the live plugin works |

Sessions load the plugin from the main checkout, so a landing there is a deployment. A landing also publishes a copy of the plugin that the scheduled jobs and Gemini's hooks run, so a branch checkout cannot change them.

## Decisions in force

| Date | Decision | Source |
|---|---|---|
| 2026-10-13 | Work is tracked in GitHub issues, epics with task sub-issues, not in local files | [Interview decisions](contracts/templates-and-ops.md#interview-decisions-2026-10-13) |
| 2026-10-13 | A test must be shown failing before source changes, and a hook enforces it | [design.md](design.md), Principles |
| 2026-10-13 | One branch and worktree per ticket, never work on main; the block is local because it must also hold in private projects, where GitHub Free protects no branch | [design.md](design.md), Principles |
| 2026-10-13 | Python standard library only, 3.9 or newer | [design.md](design.md), Principles |
| 2026-10-13 | The harness adds to a project's own setup and replaces none of it | [design.md](design.md), Principles |
| 2026-10-13 | Hooks enforce and prompts advise; a hook that fails lets the call through, a guard denies only when sure | [design.md](design.md), Principles |
| 2026-10-14 | Runs use the subscription; the API key is spent only on request | #57 |
| 2026-10-14 | Reviews run on Opus | #67 |
| 2026-10-28 | CI runs on pull requests and by hand, not again on the push to main | #317 |
| 2026-11-17 | One test-breaker round, only for high-risk hook decisions or tools that destroy data; its gaps go to the coder | #375 |
| 2026-11-19 | The loop lands every pull request, at any risk; a stuck ticket is parked; the owner is asked only about direction, product behavior, what is hard to undo, or security, credentials and personal data | #383, #395 |
| 2026-11-24 | A `manual-land` pull request is landed only by the owner | #451 |
| 2026-12-28 | High effort by default for every Claude role, as one constant that may change | #847, #848 |
| 2026-12-29 | Opus 5.6 is the default model; labels and escalation never pick Fable | #874, [design.md](design.md), Principles |
| 2026-12-29 | A merge needs a check that really ran and, above a small chore, a review of that head; the owner can still merge by hand | #832, #845, [merge rule](contracts/bin-tools.md#the-merge-rule) |
| 2026-12-29 | Bug lines stay in `.git` on this Mac, only Claude reads them, and no bug ticket files itself | #863 |
| 2026-12-31 | The manager is one epic here; at most two local workers; a typed task counts as approved for up to three tickets (approval by code is not built) | #912 |
| 2027-01-01 | Critical faults are fixed at once; others are noted, and a pattern's cause is fixed once, after the owner's yes | #947, #948 |
| 2027-01-01 | Each project gets one golden page that links instead of copying; Claude writes the first one and only the owner lands it | #947 |
| 2027-01-01 | The nightly review will read only committed files that code chooses, never protected paths, and change nothing | #947 |

## Dead ends

| Tried or planned | Why it was left |
|---|---|
| A GitHub Projects board mirroring ticket status (#66) | The owner did not use it, and each update used much of the API quota (#486) |
| One pull request per epic ([proposal](proposals/kanban-board.md)) | Each review round found new lifecycle edge cases |
| A separate auto-lander and its scheduled job (#142, #144) | Sessions were to land their own pull requests, so it was no longer needed (#322, #325) |
| A permission prompt before a risky land (#330) | Retired when every pull request came to land without asking (#385) |
| A Fable pass when the test-breaker hit its round cap (#368) | One round with gaps as requirements left no cap to decide (#375) |
| One review per wave of dispatched tickets (#183) | It needs automatic Fable runs, which are off |
| Ultrareview as a step of the loop | It was always switched off (#443) |
| `harness-work run`, a whole ticket without a session | Started many times and never finished a stage (#849) |
| A triage skill and agent for incidents (#158) | A revert already parks the ticket and proposes its bug (#391) |
| A handoff forced at a context cap (#68) | Auto-compact covers it |
| A machine-wide pause on GitHub rate limits (#185) | The limits came from running many tickets on one account; replan if they return |
| Tickets shown as T and epics as E numbers (#315) | Cosmetic, and it would change every tool's output |
| A second blind trial of the planning council (#743) | The council was built and verified, and no study was needed |

## Where everything else is

| Looking for | Read |
|---|---|
| Install and overview | [README](../README.md) |
| First run, daily use, what to check when something breaks | [guide.md](guide.md) |
| Design, state and hook rules | [design.md](design.md) |
| Each tool, setting, skill and template | [contracts](contracts/) |
| Working on this repository: commands and conventions | [CLAUDE.md](../CLAUDE.md) |
| The owner's rules for every project | [user/CLAUDE.md](../user/CLAUDE.md) |
| The plugin and its tests | [plugins/harness](../plugins/harness/) |
| The installer and smoke checks | [scripts](../scripts/) |
| The starter kit the harness began from | [claude-code-starter-macos](../claude-code-starter-macos/README.md) |
| History, not kept current | [verification.md](verification.md), [research](research/), [proposals](proposals/) |
| Open work and open defects | The GitHub issues of this repository |
