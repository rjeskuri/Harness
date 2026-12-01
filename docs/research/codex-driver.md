# Codex CLI 0.172.0 driver evidence

Partial results for #554, collected on the Mac on 2026-12-01. The read-only probe exited before it emitted a thread or model response. Writable-driver enforcement remains unverified.

## Version and login

| Command | Trimmed output | Exit |
| --- | --- | --- |
| `codex --version` | `codex-cli 0.172.0` | 0 |
| `codex login status` | `Logged in using ChatGPT` | 0 |

Both commands also warned that the CLI could not create PATH aliases. Logged-out behavior remains unverified.

## Model, JSONL events and last-message file

The working directory was a new temporary Git repository with one empty commit on `main`. In the command below, `$d` was the repository's absolute path.

```sh
codex exec --ephemeral -s read-only --json -m gpt-6.2-sol \
  -c 'model_reasoning_effort="low"' -o "$d/answer" \
  'Reply with OK. Use no tools.' > events 2> diagnostics
```

The command exited 1. Both `events` and `answer` existed and contained zero bytes. The last line of stderr was:

```text
Error: failed to initialize in-process app-server client: Operation not permitted (os error 1)
```

The result leaves acceptance of this model and effort unknown. The other efforts and `gpt-6-astra` were untested. No usage-limit response occurred. Successful JSONL events, model refusals, usage-limit events and reset times still need evidence.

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
