---
name: new-project
description: Set up a new or existing repository for the harness loop - scaffold (CLAUDE.md, settings, verify script, CI, deploy stub, PR and issue templates, pre-commit), private GitHub repository, labels, registry entry. Use when the user runs /harness:new-project, starts a project, or asks to put a repository on the board.
argument-hint: "[path] [--stack python|node|none]"
disable-model-invocation: true
allowed-tools:
  - Bash(harness-pr gpt-status *)
  - Bash(harness-gpt architect *)
---
# New project

Arguments: $ARGUMENTS

1. **Look** at the path (default: the current directory): git repo or not, commits, remote, stack (`pyproject.toml`, `package.json`), its own CI under `.github/workflows`, an existing verify command. Run `harness-scaffold init <path> --name <basename of path> --dry-run` with the stack you detect and show the plan.
2. **Interview** with AskUserQuestion, one round: name (default the basename), stack, the verify command if the project already has one, GitHub repository yes or no (default yes, private under the user's account), billable and client, and `--no-ci` when the project has its own CI. Ask too what `docs/golden.md` needs and the repository does not show: the goal, what is live, how the parts fit, decisions in force with dates, dead ends, and where everything else is.
After the interview and before creating the repository, check `harness-pr gpt-status --worktree <target-path> --json`. If GPT is off or auto reports unavailable, say why Astra was skipped and continue. Otherwise run `harness-gpt architect --terminal --repo <target-path> --brief <brief>`. Quote the target and brief as shell arguments. Summarize the goal, constraints and open decisions without private data. Read Astra’s response, surface decisions for the owner and pass the advice into the scaffold choices. Inside cmux the owner can continue that same conversation in a new terminal. Follow-up decisions can be brought back to Claude. If the consultation fails, report the failure before proceeding.

3. **Confirm** the irreversible part explicitly: creating the GitHub repository and pushing. Fill in `docs/golden.md` from the interview before the first commit. `init` makes that commit in a repository without one and keeps an existing page, so when there is no page, first write `<path>/docs/golden.md` from `${CLAUDE_PLUGIN_ROOT}/templates/golden.md`, with the name as its title and every placeholder answered. In a repository that already has commits, do not write it there: `init` puts the template on the adopt ticket's branch, so fill it in in that worktree, commit and push. Then `harness-scaffold init <path> --name ... --stack ... [--verify ...] [--test-cmd ...] [--no-ci] --github --register [--billable --client ...]`. For a repository that already has commits, the scaffold goes through a chore ticket, a branch and a pull request; say so and give the PR URL.
4. **Report** the files created or kept, the repository URL, the labels, whether branch protection could be enabled (not on GitHub Free private repositories; the local guard is the block), and the next step: `/harness:plan <first request>`.
