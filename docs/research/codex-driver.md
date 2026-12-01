# Codex CLI 0.172.0 driver evidence

Partial results for #554 on 2026-12-01. Version and logged-in status were observed on the Mac. The remaining model and hook checks require a host terminal outside the managed Codex session.

## 2c. Headless hook trust

In a throwaway repository, `codex exec --help` exited 0 and listed both `--dangerously-bypass-hook-trust` and `--trust`. The help describes the first as accepting enabled hooks for one invocation. The second persists project trust even with `--ephemeral`. The headless test still needs to establish that the specific probe hook ran, by checking its log, and what changes invalidate saved hook trust.

## 2e. Tool controls

The commands below exited 0 in a throwaway repository on the Mac, inside the managed coding session. The table transcribes the matching rows from stdout for that configuration.

```sh
codex features list
codex --disable apps --disable multi_agent --disable multi_agent_v2 \
  --disable unified_exec --disable unified_exec_tty features list
```

| Feature | Stage | First command | Second command |
| --- | --- | --- | --- |
| `apps` | stable | true | false |
| `multi_agent` | deprecated | true | false |
| `multi_agent_v2` | stable | false | false |
| `unified_exec` | stable | true | true |
| `unified_exec_tty` | stable | true | false |

The CLI continued to report `unified_exec` enabled. The feature listing alone cannot establish which tools an exec turn receives or whether `write_stdin` works. Those checks require a live turn, including a shell command that outlasts the initial wait.

## 2i. Version and login

| Command | Trimmed output | Exit |
| --- | --- | --- |
| `codex --version` | `codex-cli 0.172.0` | 0 |
| `codex login status` | `Logged in using ChatGPT` | 0 |

With no stored login, the pinned source writes `Not logged in` to stderr and exits 1. Its ChatGPT branch exits 0, consistent with the observed status above. The logged-out result is from source inspection. [Login status implementation at rust-v0.172.0](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/cli/src/login.rs#L498-L546)

## 2g. Model and effort availability

In a disposable Git repository on the Mac, the installed CLI returned these catalog entries (exit 0).

```sh
codex debug models --bundled | jq '[.models[] | select(.slug == "gpt-6.2-sol" or .slug == "gpt-6-astra") | {slug, supported_reasoning_levels: [.supported_reasoning_levels[].effort]}]'
```

| Model in bundled output | `supported_reasoning_levels` in output order | Acceptance on this login |
| --- | --- | --- |
| `gpt-6.2-sol` | low, medium, high, xhigh, max, ultra | Awaiting the live matrix |
| `gpt-6-astra` | low, medium, high, xhigh, max, ultra | Awaiting the live matrix |

The working directory was a new temporary Git repository with one empty commit on `main`. In the command below, `$d` was the repository's absolute path.

```sh
codex exec --ephemeral -s read-only --json -m gpt-6.2-sol \
  -c 'model_reasoning_effort="low"' -o "$d/answer" \
  'Reply with OK. Use no tools.' > events 2> diagnostics
```

The command was nested inside the managed coding session. Its outer sandbox prevented app-server initialization. It exited 1, stdout and the specified output file measured zero bytes, and stderr ended with:

```text
Error: failed to initialize in-process app-server client: Operation not permitted (os error 1)
```

No model was contacted. This attempt provides no evidence about model access, allowed efforts, hook enforcement or a model failure’s output file.

## 2h. JSONL and usage limits

The tagged source defines a successful turn’s sequence as `thread.started` with a thread ID, `turn.started`, item events including an agent message, then `turn.completed` with usage. A host run still needs to supply an actual successful transcript and final-message file. [Exec event schema](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/exec_events.rs) · [JSONL processor](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L496-L545)

For a terminal usage refusal, the source emits an `error` event with `message` when it receives the server error notification, and a failed turn emits `turn.failed` with `error.message`. The primary turn exits 1. The account-wide usage-limit message begins with `You’ve hit your usage limit.` and has plan-dependent text after it. A model-specific limit names the model, and an owner-set spend cap has distinct wording. When the server supplies a reset time, the message gives local time, including the date for a different day. Otherwise it describes a later retry. These JSONL error records expose the reset in the message text. [JSONL error notification](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L430-L440) · [Exit status](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/lib.rs#L1484-L1552) · [Usage-limit and reset formatting](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/error.rs#L839-L965)

## CLI help

`codex exec --help` exited 0. It describes `--json` as “Print events to stdout as JSONL” and `-o, --output-last-message <FILE>` as the destination for the last agent message. Its descriptions establish the interface only.

## Terminal approval policy

`codex --help` lists `-a, --ask-for-approval <APPROVAL_POLICY>` as a global option and describes `never` as returning execution failures to the model. `codex --no-daemon -a never exec --help` exited 0 and printed the exec usage on this installation. This verifies argument placement. A live allowed shell command and a denied shell command still need to be exercised with an active Harness hook. The expected result is that the former succeeds, the latter returns its denial, and neither interrupts another terminal.

## Remaining runtime questions

- Hook denial, tool payloads, hook failure behavior and headless trust.
- Role binding and environment inheritance in the hook and the shell.
- Controls for hosted tools, subagents and interactive shell sessions, shell wait limits and detached process lifetime.
- Project instruction fallback, skill discovery, invocation, arguments and duplicate names.
- Plugin packaging, installation and discovery.

## Decisions for the build

Pin the driver evidence to `codex-cli 0.172.0`. For usage-limit detection, inspect the JSONL message fields documented in 2h and preserve the provider's reset text when supplied. An exit code of 1 also occurs for unrelated startup errors.

The shell and patch matchers, headless hook trust, role binding, tool restrictions, supported model/effort combinations and install layout remain open pending the host results. In particular, the feature listing in 2e gives no basis for treating interactive stdin as closed.
