---
name: plan
description: Turn a request into an epic and tasks on the project's GitHub board - interview the user, take advice from Astra or from a planning council the user named, have the planner decompose the work into tickets with definitions of done and the tests that must pass, create them as status:proposed and show them. Use when the user runs /harness:plan or asks to plan, spec or break down a piece of work.
argument-hint: "[--no-interview] [--council claude,codex,gemini] [what you want to build or fix]"
disable-model-invocation: true
allowed-tools:
  - Bash(harness-pr gpt-status *)
  - Bash(harness-gpt architect *)
  - Bash(harness-gpt discover *)
  - Bash(harness-gpt council *)
  - Bash(harness-gpt release *)
  - Bash(harness-gpt followup *)
---
# Plan

The request: $ARGUMENTS

Board today:
!`harness-board board 2>/dev/null | head -40`

You orchestrate; `harness:planner` (Opus, xhigh), the one canonical planner, decomposes; `harness-board` creates. This skill writes issues, never code.

1. **Read** enough of the code to ask informed questions: the modules this touches, how that area is tested, the verify and test commands (CLAUDE.md, `.claude/settings.json` env). List the sources the change must agree with: its contracts (`docs/design.md`, other docs), board and epic decisions, schemas and templates, and the generated or rendered consumers of what it changes; note any that are missing. If that means more than a handful of files, delegate the reading to an Explore agent and keep its conclusions.
2. **Interview** the user with AskUserQuestion (skip this step when the arguments carry `--no-interview`, for a small request), a few questions at a time. Skip what the code already answers. Spend the questions on what they may not have considered: data shapes and edge cases, failure behavior, what must not change, how they will know it works, what is out of scope, risk (data, money, live systems, credentials), and whether anything needs this Mac's files or credentials.
3. **Advise**, after the interview and before decomposing. A council runs only with the members the owner named: `--council` in the arguments, else `HARNESS_PLAN_COUNCIL` (the environment, else the project's settings `env`). `claude` is Claude Fable, `codex` Codex Astra, `gemini` the verified Gemini model. Never add, drop or swap a member.
   - **No council** (the default): check `harness-pr gpt-status --worktree <target-path> --json`. If GPT is off or auto reports unavailable, say why Astra was skipped and continue. Otherwise run `harness-gpt architect --repo <target-path> --brief <brief>`, adding `--terminal` only when the owner asked to continue with Astra in a cmux split. Quote the target and brief as shell arguments. Summarize the goal, constraints and open decisions without private data. Astra's response is the advice for the planner. If the consultation fails, report the failure before proceeding.
   - **Council**: write that brief to a file and the step 1 sources to a catalog (`paths`; `evidence` from the permitted fields of `harness-board show N --json`; `required` for each missing source with its reason; `relationships` of kind `code_design`, `template_schema` or `generated_consumer`). Run `harness-gpt discover --repo <target-path> --head <full HEAD sha> --brief-stdin --sources-file <catalog> --json < <brief-file>`, keep the receipt, then `harness-gpt council --bundle <bundle> --members <members> --json` once. Its readiness probes, then each member's wait of up to 540 s, can run past the Bash tool's 600 s, and a stopped council halts every member and leaves no advice, so launch it as a background Bash task and await its completion notification in this turn; never start it again because the tool yielded. Each member's own readiness gates it: one without consent (`HARNESS_GPT=off` declines codex), held, signed out or unauthorized is listed under `skipped` and sent nothing. Say why each was skipped and continue with whoever took part; never work around a skip. Note where the advice disagrees. Only for a disagreement that matters to the design, or when the owner asks, run the round's one `harness-gpt council --run <run> --cross-examine --questions-file <file> --json` the same way. Open a member's `harness-gpt followup --run <run> --member gemini|codex --terminal` only when the owner asks. After the planner returns, `harness-gpt release --bundle <bundle> --json`.
4. **Decompose**: hand the request, the answers, the code pointers and the step 1 sources to `harness:planner`, with one advisory report: Astra's advice, or the council's receipt (bundle path, head, digests, missing) with each member's advice, the skipped and omitted reasons, the disagreements and any unresolved cross-examination questions. Advice informs the planner; no member's vote, claimed consensus or ticket JSON replaces its proposal or an owner decision. It returns JSON: the epic, the tasks with bodies in the ticket templates, type, size, risk, flags, blocked_by indexes, and open questions (any material product, privacy or irreversible decision among them).
5. **Create** right after the planner returns, every issue as `status:proposed`, with no question first: write each body to a file in the scratchpad (the planner's open questions go under the epic's Decisions and open questions); `harness-board epic create --title ... --body-file ... --size ... --risk ... --proposed`; then each task with `harness-board task create --parent <epic#> --title ... --body-file ... --type ... --size ... --risk ... [--no-tests] [--needs-local] [--priority] [--blocked-by <real issue numbers>] --proposed`, in dependency order so the numbers exist. A task that depends on an open question is created with `--blocked-by` on the task that will answer it. `harness-board ready` and dispatch never list a proposed ticket, and `harness-work start` refuses one.
6. **Show** the created issues as a compact table (issue number, title, type, size, risk, tier, blocked by, number of tests), the epic URL and the open questions, then end the turn naming the user's next step: read the plan, change or close what is wrong on the board, then `harness-board promote <epic#>` makes the epic and its tasks ready.

If `harness-board` reports no remote or no `gh` login, stop and suggest `/harness:new-project`.
