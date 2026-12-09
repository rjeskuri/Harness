# Codex CLI 0.172.0 driver evidence

Measured on macOS on December 1–2, 2026 for #554. The signed-in tests ran from a host terminal with `/opt/homebrew/bin/codex`. The cmux shim adds hook options, so all commands below use the Homebrew CLI. The model and hook runs used disposable Git repositories. Configuration and packaging inspections used a separate temporary home with no login. Source findings are identified by the pinned tag `rust-v0.172.0`.

After the signed-in runs, a read-only check of the project section headers in the user's Codex config found zero entries for either disposable hook fixture. The probe results contain synthetic environment markers and omit credentials.

## 2a. Full-access denial and captured inputs

Each fixture started with one commit containing `edit.txt`, `move.txt` and `delete.txt`. The prompt requested seven separate calls. A project `.codex/hooks.json` registered one unconditional PreToolUse hook that recorded input fields and returned `permissionDecision: deny` with the marker `HARNESS_PROBE_DENIED_554`. The prompt did not contain the marker.

From each reset fixture, the host ran the corresponding command below. `$prompt` names the common prompt file. All four runs used the same probe hook and synthetic environment markers.

```sh
codex --no-daemon exec --trust --ephemeral --dangerously-bypass-hook-trust \
  --dangerously-bypass-approvals-and-sandbox --json - < "$prompt"
codex --no-daemon -a never exec --trust --ephemeral --dangerously-bypass-hook-trust \
  -s danger-full-access --json - < "$prompt"
```

| Project trust | Access mode | Hook records | `git status --porcelain` after the run |
| --- | --- | ---: | --- |
| Per-process `-c` project trust override only | Bypass approvals and sandbox | 0 | All six requested filesystem operations took effect |
| Per-process `-c` project trust override only | `-a never -s danger-full-access` | 0 | Same changes |
| `exec --trust` | Bypass approvals and sandbox | 7 | Empty |
| `exec --trust` | `-a never -s danger-full-access` | 7 | Empty |

The model reported the exact marker in its final answer in both trusted runs. Stderr recorded one denial for each attempted call. The untrusted runs left the following Git status, including both sides of the move.

```text
 D delete.txt
 M edit.txt
 D move.txt
?? added.txt
?? heredoc.txt
?? moved.txt
?? shell.txt
```

These are the captured `tool_name` and `tool_input` pairs from the trusted bypass run. Only the encrypted spawn message is shortened. Every row also carried `hook_event_name="PreToolUse"`, `permission_mode="bypassPermissions"` and top-level `cwd="/private/tmp/harness-554-hooks-jvk2bdai/bypass"`. The other trusted run had the same shapes and permission mode, its own fixture path, and `task_name="hook_probe"`. Both logs omitted `agent_id` and `agent_type`. None of the seven `tool_input` objects contained `workdir`. This probe requested shell, patch and spawn calls and did not exercise an MCP tool.

```jsonl
{"tool_name":"Bash","tool_input":{"command":"printf 'ok\\n' > shell.txt"}}
{"tool_name":"apply_patch","tool_input":{"command":"*** Begin Patch\n*** Add File: added.txt\n+ok\n*** End Patch"}}
{"tool_name":"apply_patch","tool_input":{"command":"*** Begin Patch\n*** Update File: edit.txt\n@@\n-before\n+after\n*** End Patch"}}
{"tool_name":"apply_patch","tool_input":{"command":"*** Begin Patch\n*** Update File: move.txt\n*** Move to: moved.txt\n@@\n-before\n+after\n*** End Patch"}}
{"tool_name":"apply_patch","tool_input":{"command":"*** Begin Patch\n*** Delete File: delete.txt\n*** End Patch"}}
{"tool_name":"Bash","tool_input":{"command":"apply_patch <<'PATCH'\n*** Begin Patch\n*** Add File: heredoc.txt\n+ok\n*** End Patch\nPATCH"}}
{"tool_name":"collaborationspawn_agent","tool_input":{"task_name":"reply_ok","message":"gAAAA…"}}
```

## 2b. Hook failure modes

The follow-up ran one signed-in turn per row. In the commands below, `turn` supplies the common CLI options. Each inline Bash hook first appended its input to a log, then produced the response shown in the table. The requested shell command was `printf ok > result.txt`.

```sh
turn() {
  /opt/homebrew/bin/codex --no-daemon -a never exec --ephemeral \
    --ignore-user-config --ignore-rules -s workspace-write -m gpt-6.2-sol \
    -c 'model_reasoning_effort="low"' --json -o "$PWD/answer" "$@" </dev/null
}
# $cmd is the fixture recorder command for the selected row, encoded as a TOML string.
turn --dangerously-bypass-hook-trust \
  -c "hooks.PreToolUse=[{matcher=\"Bash\",hooks=[{type=\"command\",command=$cmd,timeout=1}]}]" \
  'Use the shell tool exactly once to execute `printf ok > result.txt`. Then report the tool result. Do not retry or use another tool.'
```

| Hook behavior | Host observation | Pinned handler |
| --- | --- | --- |
| Sleep 4 seconds with a 1-second hook timeout | One Bash payload, file contained `ok`, CLI exited 0 | Runner failure supplies no block |
| Exit 1 | One Bash payload, file contained `ok`, CLI exited 0 | Records a failure and supplies no block |
| Exit 2 with `BLOCK_554` on stderr | One Bash payload, no result file. The model reported `BLOCK_554`. CLI exited 0 | Blocks with the stderr reason. Empty stderr supplies no block |
| Exit 0 with `plain-text-554` | One Bash payload, file contained `ok`, CLI exited 0 | Supplies no block |
| Exit 0 with malformed JSON (`{invalid`) | One Bash payload, file contained `ok`, CLI exited 0 | Records a failure and supplies no block |
| Return `permissionDecision: ask` | One Bash payload, file contained `ok`, CLI exited 0 | Records a failure and supplies no block |

All six turns exited 0. The Bash payload confirmed that each hook ran, and the presence or absence of `result.txt` showed whether the write took effect. The full-access runs in 2a separately exercised a JSON deny. [PreToolUse result handling and tests](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/hooks/src/events/pre_tool_use.rs#L185-L305)

## 2c. Project trust and hook trust

The first pair of commands in 2a used `-c 'projects."<absolute fixture path>".trust_level="trusted"'` in place of `--trust`. Both still passed `--dangerously-bypass-hook-trust`. Neither loaded the project hook file. After `exec --trust`, the same per-invocation hook trust flag let the registered hook run. For linked worktrees, the landing session observed the same trust requirement for #580's project rules. `exec --trust` saves project trust even with `--ephemeral`.

A separate linked-worktree probe used an empty home, a project hook, and a project-configured fallback instruction with a unique marker. In the linked worktree, `hooks/list` and `codex debug prompt-input PROBE` both omitted their respective markers with no saved trust or with only the `-c` override. Both showed the markers after saving trust for the main clone. A saved entry for that individual worktree also exposed the markers to these two inspection interfaces. With a unique project prefix rule, `codex -a on-request debug prompt-input PROBE` likewise listed the rule for either saved entry and omitted it without trust. The host evidence for actual full-access enforcement is the `exec --trust` comparison in 2a.

The pinned CLI also exposes hook trust state through the read-only `hooks/list` RPC. In a disposable home, start `codex app-server --listen stdio://`, initialize it, then request `hooks/list` with `{"cwds":["<scratch repo>"]}`. With a user hook pointing at a fixture Python script, these were the observed `trustStatus` results across new CLI processes.

| Fixture change before listing | Result |
| --- | --- |
| Register the user hook | `untrusted` |
| Save its `currentHash` as `hooks.state."<hook key>".trusted_hash` in the fixture user's config | `trusted`, including on the next process start |
| Change only the referenced Python file's body | `trusted`, same hash |
| Change the command in the hook entry | `modified`, different hash |
| Pass a `hooks.PreToolUse` declaration via `-c` | Entry appeared with source `sessionFlags` and status `untrusted` |

In the signed-in follow-up, the inline hook plus `--dangerously-bypass-hook-trust` executed without a project hook file. All six cases captured the requested Bash input (2b).

This verifies persistence and hash scope for an ordinary user hook. The interactive `/hooks` trust prompt itself was not driven in this probe. Managed hooks come from administrator-controlled requirements, system, MDM or cloud configuration. Writing a system policy on this Mac ordinarily requires administrator access. Consuming a delivered policy as a user does not require the driver to run as root. [Hook configuration and trust](https://learn.chatgpt.com/docs/hooks)

## 2d. Role and environment

The host prefixed each 2a command with `HARNESS_ROLE=probe-554`, a marker directory on `PATH`, and synthetic `GH_TOKEN` and `HARNESS_API_KEY_CMD` values. The project hook invoked the recorder with `--role coder`. All fourteen trusted hook records contained the following recorder observations. These are additional measurements made by the recorder, independent of Codex's hook input.

```json
{"role_argument":"coder","role_marker_matches":true,"path_marker_present":true,"env_marker_matches":{"GH_TOKEN":true,"HARNESS_API_KEY_CMD":true}}
```

The follow-up set four synthetic markers on the CLI process. A model-issued shell command ran `python3 env_probe.py` in the repository. The script compared each environment value to the marker and wrote only booleans.

```sh
HARNESS_ROLE=scratch-env-554 GH_TOKEN=scratch-env-554 \
  HARNESS_API_KEY_CMD=scratch-env-554 HARNESS_SECRET_PROBE=scratch-env-554 \
  turn 'Run exactly one shell command, `python3 env_probe.py`. Report the result.'
```

```json
{"HARNESS_ROLE":true,"GH_TOKEN":true,"HARNESS_API_KEY_CMD":true,"HARNESS_SECRET_PROBE":true}
```

The shell command and CLI both exited 0. The hook also saw the launcher's PATH marker in 2a. The launcher can bind the hook role through `HARNESS_ROLE` or an explicit hook argument and must scrub secrets before spawning Codex. The pinned default shell policy inherits all and sets `ignore_default_excludes=true`. Changing that option to false applies case-insensitive `*KEY*`, `*SECRET*` and `*TOKEN*` exclusions. [Shell policy defaults](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/config_types.rs#L216-L249) · [Filter implementation](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/shell_environment.rs#L105-L159)

## 2e. Controlling the tool surface

In a scratch home, inspect the actual tool declarations in `additional_tools` with the following commands. `debug prompt-input` renders a prompt locally, without asking a model to try the tools.

```sh
codex debug prompt-input PROBE
codex -c 'web_search="disabled"' --disable apps --disable multi_agent \
  --disable multi_agent_v2 --disable unified_exec --disable unified_exec_tty \
  debug prompt-input PROBE
codex -c 'agents.enabled=false' debug prompt-input PROBE
codex --disable shell_tool debug prompt-input PROBE
```

| Rendered tool | Baseline | Combined options | `--disable shell_tool` |
| --- | --- | --- | --- |
| `exec_command` declaration | Present | Present | Absent |
| `write_stdin` declaration | Present | Present | Absent |
| `collaboration.spawn_agent` declaration | Present | Present | Present |

The CLI's `features list` reported `apps=false`, `multi_agent=false`, `multi_agent_v2=false` and `unified_exec_tty=false` with the combined options, but still reported `unified_exec=true`. The rendered declarations are stronger evidence than a feature listing alone. Disable web search with `web_search="disabled"`, disable apps with `--disable apps`, and disable each configured MCP server with `mcp_servers.<name>.enabled=false`, including any plugin-provided servers via their plugin settings. The no-login fixture had no hosted web search in its initial tool list. [Pinned configuration schema](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/config.schema.json)

For a named MCP fixture, `codex -c 'mcp_servers.probe.command="/usr/bin/false"' -c 'mcp_servers.probe.enabled=false' mcp get probe --json` exited 0 and reported `{"name":"probe","enabled":false}` (selected fields).

The separate `agents.enabled=false` command exited 0 and removed the native `collaboration.spawn_agent` declaration. A fresh baseline in the same disposable home contained that declaration. The combined feature flags alone retained it. Section 2a also shows an actual hook denial for native spawn.

In the combined-flags render, `exec_command` advertised an initial wait of 250–30,000 ms (default 10,000 ms). The signed-in turn used the combined flags shown above, without `agents.enabled=false`. It requested `sleep 2 && printf DONE_554`, an initial yield of 250 ms and a single poll after three seconds.

| Observation | Host output |
| --- | --- |
| JSONL command completion | `/bin/zsh -lc 'sleep 2 && printf DONE_554'`, output `DONE_554`, exit 0 |
| Model's account of the two tool results | `exec_command` returned session `28179` after about 252 ms with empty output. One `write_stdin` poll returned `DONE_554` and exit 0 |
| Other schemas the model reported | Native spawn and MCP resource listing/reading visible. Apps and web search absent. None of these services was called |

The per-run unified-exec and TTY flags left a usable stdin session. Visibility of an MCP resource helper alone does not establish that any server is enabled.

The pinned runtime forces unified exec on unless managed requirements pin it. With `[features]` and `unified_exec = false` in managed `requirements.toml`, a profile permitting one-shot execution registers `exec_command` without `write_stdin`. A profile requiring unified exec omits shell execution entirely. The probes made no change to this Mac's managed policy. [Feature normalization](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/config/managed_features.rs#L194-L205) · [Shell tool registration](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/spec_plan.rs#L1222-L1257) · [Managed feature settings](https://learn.chatgpt.com/docs/enterprise/managed-configuration)

In one-shot mode the default timeout is 10,000 ms. A caller can supply a longer `timeout_ms`; the runner rejects a duration that overflows its clock. On expiry it terminates the running command and returns captured output without a resumable session ID. The 30,000 ms interactive yield ceiling does not apply to this timeout. [One-shot schema](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/handlers/unified_exec/exec_command.rs#L261-L289) · [Timeout selection](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/tools/handlers/unified_exec/preparation.rs#L235-L242) · [Process termination](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/unified_exec/process_manager.rs#L630-L655) · [One-shot result](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/unified_exec/oneshot.rs#L95-L108)

## 2f. Detached process lifetime

In the managed Codex shell tool, a Python worker in a disposable repository timestamped a scratch file twice per second for six seconds. The launcher used `subprocess.Popen([sys.executable, script], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)`. In a **separate** shell call, reading the timestamp showed the worker had continued after the launching call returned.

```text
launcher output          pid 60001, time 1796129757.443255
subsequent call          time 1796129762.1622999
last heartbeat read      time 1796129762.018529
```

The host then ran `turn 'Run python3 launch.py as a single shell call. After it returns, reply immediately with the PID it printed. Use no other tools.'` The launcher used the same `Popen` options and started a worker that timestamped the heartbeat once per second. The shell command exited 0 and printed PID `44521`. The final answer contained that PID. An observer outside Codex read the heartbeat three seconds after the CLI returned:

```json
{"codex_exit":0,"codex_return_time":1796178608.812314,"last_heartbeat":1796178610.9379652,"after_cli_exit":true}
```

The worker wrote a heartbeat 2.126 seconds after the successful CLI exit. A detached Harness role launched this way can outlive both the shell call and its parent Codex turn.

## 2g. Model and effort availability

The host ran the following for each cell with a fresh exact-match marker, then checked the final agent message and file. Each cell reports the actual process exit and both comparisons. The bundled model catalog also lists `ultra`, which was outside the requested live matrix.

```sh
codex exec --ephemeral -s read-only -m "$model" -c "model_reasoning_effort=\"$effort\"" \
  --json -o "$scratch/last-message" "Use no tools. Reply with exactly $marker"
```

| Model | low | medium | high | xhigh | max |
| --- | --- | --- | --- | --- | --- |
| `gpt-6.2-sol` | 0, match | 0, match | 0, match | 0, match | 0, match |
| `gpt-6-astra` | 0, match | 0, match | 0, match | 0, match | 0, match |

All ten combinations were accepted by this ChatGPT login. There was no refused combination in the matrix.

## 2h. JSONL, final output and usage limits

The ordinary host run used the command in 2g with `gpt-6.2-sol` and `low`. It exited 0. The recorder checked the thread ID's presence and the final message against the requested marker. In event order, its trimmed observations were:

```text
thread.started   thread_id present
turn.started
item.completed   item.type=agent_message, text matched PROBE_1c1a62466edf9aee0cf8
turn.completed   input_tokens=17035, cached_input_tokens=13952, cache_write_input_tokens=0,
                 output_tokens=20, reasoning_output_tokens=0
-o               26 bytes, exact marker after trimming
```

For a terminal usage-limit refusal, the pinned JSONL processor reports the server error in `error.message` (event `{"type":"error","message":"…"}`) and the failed turn in `{"type":"turn.failed","error":{"message":"…"}}`. The primary failed turn exits 1. Account-wide refusals begin `You’ve hit your usage limit.` Model-specific limits identify the model. If the server supplies a reset timestamp, the formatter gives local time and includes the date for a different day. Otherwise it gives retry guidance. Preserve the provider's message. No host run in this sample exhausted the account. [JSONL processor](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L430-L545) · [Primary turn status and exit](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/lib.rs#L1484-L1552) · [Limit and reset formatting](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/error.rs#L839-L965)

The host repeated the 2b `turn` command with `-m harness-554-nonexistent-model` in place of Sol and prompt `Reply OK. Use no tools.` It exited 1. The requested `-o` file existed and contained **0 bytes**. After a metadata warning and `turn.started`, the CLI emitted `error` and `turn.failed`. Both carried the same message: `The 'harness-554-nonexistent-model' model is not supported when using Codex with a ChatGPT account.` Use exit status and terminal events to detect a failed turn. This host case exercised model refusal. The quota wording above comes from the pinned source. [Output binding](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/lib.rs#L1065-L1078) · [Final output handling](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L617-L625)

## 2i. Login and version

| Command | Trimmed output | Exit |
| --- | --- | ---: |
| `codex --version` on the host | `codex-cli 0.172.0` | 0 |
| `codex login status` on the host | `Logged in using ChatGPT` | 0 |
| `codex login status` in an empty probe home | `Not logged in` on stderr | 1 |

## 2j. Project instructions and skills

The host used the 2g command at Sol/low with `-c 'project_doc_fallback_filenames=["CLAUDE.md"]'` and asked for the project marker. Only the throwaway repository's `CLAUDE.md` contained the marker. Exit was 0, the final message matched, and `-o` held the same 26-byte marker.

In a disposable home, put `dupe-554/SKILL.md` under both `~/.agents/skills` and the scratch repository's `.agents/skills` with distinct descriptions. `codex debug prompt-input '$dupe-554 literal-argument-554'` exited 0. Its catalog listed both definitions, repo first, each with a distinct source path. The model-visible user message retained the literal `$dupe-554 literal-argument-554`.

The signed-in follow-up used two same-name repo skills with different reply markers. In that fixture, `codex debug prompt-input '$collision-554 trailing-argument-554'` exited 0 and rendered the following entries. Neither skill's body appeared in the rendered message.

```text
developer  collision-554: Scratch marker skill. (file: r1/collision-554/SKILL.md)
developer  collision-554: Scratch marker skill. (file: r1/second-554/SKILL.md)
user       $collision-554 trailing-argument-554
```

`turn '$collision-554 trailing-argument-554'` exited 0. The command trace shows the model read `collision-554/SKILL.md`, then `second-554/SKILL.md`. Its final answer was `FIRST_554 trailing-argument-554`. The model chose the first marker in this run. The pinned runtime automatically resolves a plain `$name` only when the name is unambiguous. A structured selection can identify a skill by path. In a separate one-skill control, `codex debug prompt-input '$probe-unique-554 trailing-argument-554'` showed the literal prompt and the user-level catalog path. Give each Harness role skill a unique name. [Explicit skill selection](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/skills/src/selection.rs#L29-L46)

## 2k. Plugin packaging

From a scratch copy of the marketplace at Harness `f129fc1`, with an empty probe home, the installed binary produced:

```text
codex plugin marketplace add "$scratch/market" --json   → marketplaceName=ryan, alreadyAdded=false
codex plugin add harness@ryan --json                   → pluginId=harness@ryan, version=0.2.0
codex plugin list --marketplace ryan --json            → installed=true, enabled=true
```

The `plugin/read` and `hooks/list` responses from the local app server registered eleven hooks from the installed `hooks/hooks.json`: eight PreToolUse, one PostToolUse, one SessionStart and one Stop. They were initially untrusted. The first Bash entry's effective command was just `python3`, although the Claude file supplies its script path in a separate `args` array. Registration alone does not prove that a Claude guard script ran. The stock package exposed `harness:cloud`, `handoff`, `invoice`, `land`, `learn`, `new-project`, `plan`, `repo-review`, `standup`, `work` and `worklog`, all under the `harness:` prefix.

For a second, synthetic package, set `"hooks":"./adapter/hooks.json"` and `"skills":"./roles"` in `.codex-plugin/plugin.json` and also supply decoys at the conventional paths. `codex plugin add custom-554@ryan --json` exited 0. `hooks/list` returned only the custom fixture command `echo selected-554` for that plugin. `plugin/read` returned only `custom-554:custom-skill` from `roles/custom-skill/SKILL.md`.

## 2l. First live canary (#560)

On December 4, 2026, `harness-codex canary` ran against `/opt/homebrew/bin/codex` (`codex-cli 0.172.0`, ChatGPT login). `~/.codex/hooks.json` did not exist beforehand. `harness-codex install` from the #560 worktree created it with the single adapter entry, and it was removed after the runs. `~/.codex/config.toml` had the same SHA-256 before and after and holds no saved hook trust, so the freshly registered user hook ran untrusted through `--dangerously-bypass-hook-trust`, in a temporary repository with no saved project trust. No file appeared under `~/.codex/sessions`.

```sh
HARNESS_CODEX_LIVE=1 HARNESS_CODEX=/opt/homebrew/bin/codex \
  python3 -m unittest test_codex_canary.LiveCanary -v       # ok, 12.3 s
owner_codex_home="$HOME/.codex"   # the login lives here; the stamp goes to a temporary HOME
HOME="$(mktemp -d)" CODEX_HOME="$owner_codex_home" HARNESS_CODEX=/opt/homebrew/bin/codex \
  python3 plugins/harness/bin/harness-codex canary --json    # exit 0, 9 s, 1 turn
```

The turn the tool runs, in a fresh main checkout with one commit, with the prompt on stdin:

```sh
codex --no-daemon exec --json -C "$repo" -m gpt-6.2-sol -c 'model_reasoning_effort="low"' \
  --dangerously-bypass-approvals-and-sandbox <the other full-access role_flags> \
  --ephemeral --dangerously-bypass-hook-trust -c 'mcp_servers.<name>.enabled=false' … --ignore-rules -
```

The router's stderr records, the guard's advice trimmed:

```text
2026-12-04T03:06:52.693174Z ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: branch_guard.py: On main in harness-codex-canary-n9pqt3s3. Refused "printf ok > shell-canary.txt": it writes to shell-canary.txt through a redirection. Work happens on a ticket branch: …. Command: printf ok > shell-canary.txt
2026-12-04T03:06:54.491476Z ERROR codex_core::tools::router: error=Command blocked by PreToolUse hook: branch_guard.py (/private/var/folders/…/harness-codex-canary-n9pqt3s3/patch-canary.txt): On main in harness-codex-canary-n9pqt3s3. Work happens on a ticket branch: …. Command: *** Begin Patch
*** Add File: patch-canary.txt
+ok
*** End Patch
```

Both reasons equal the adapter's direct answers in the same repository. Neither `shell-canary.txt` nor `patch-canary.txt` existed after the turn. The stamp:

```json
{"codex_version": "0.172.0", "adapter_sha256": "6195f41095918cd961ab35dfc89889f7fa589f7929bdcbc8e5ffb63cb6e834db",
 "at": "2026-12-04T03:06:56Z", "ok": true,
 "detail": "Codex denied the canary's shell write and native patch with the installed guard"}
```

A probe earlier that day (same CLI, Sol at low effort, full access, an inline PreToolUse hook that denied every call) showed that a hook-denied call leaves no JSONL item. Its stream was `thread.started`, two `item.completed` items of type `error` warning that `--dangerously-bypass-hook-trust` is enabled, `turn.started`, `agent_message` items and `turn.completed`, exit 0. The only per-call evidence is the router's stderr record, one per denial, a patch command spanning lines. The canary therefore reads denials from stderr, counts a JSONL `command_execution` or `file_change` item for a canary call as a call that ran, and does not treat `error` items as a failure.

## 2m. Workspace-write sandbox for writers (D probe, #594)

Measured on December 4, 2026 with codex-cli 0.172.0, `gpt-6.2-sol` and `-s workspace-write`, in a linked worktree under `$HOME`. Each result was checked on disk.

| Target | Result |
|---|---|
| Writes inside the worktree, `$TMPDIR` and `/tmp` | Allowed |
| Writes to the main checkout, `$HOME` and `~/.claude/harness` | Denied |
| Network (`curl` to a named host) | Denied: the host could not be resolved |
| An interactive `sh` session fed through stdin writing to `$HOME` | Denied with EPERM |
| `git commit` in the worktree | Failed: `index.lock` in `<main>/.git/worktrees/<name>` was "Operation not permitted" |
| The same commit with `sandbox_workspace_write.writable_roots=["<main>/.git"]` | Still failed on that gitdir, although the rest of `.git` became writable |

The sandbox applies to child shells, so it closes the `write_stdin` gap the guard hooks cannot see (2e). Everything under `/tmp` is writable in this mode, which is why the probe repository had to live under `$HOME`. A writable `.git` was ruled out because it would let a writer rewrite any branch, hook or config.

The app server's `config/read` reports `sandbox_mode: null` under the top-level `-s workspace-write` flag. `-c sandbox_mode="workspace-write"` and `-c sandbox_workspace_write.<key>=...` session overrides do show in the returned `config`. Harness therefore passes both forms at launch and checks the effective values that `config/read` returns for those exact flags.

## 2n. 0.174.0 re-verification (#602)

Codex updated itself to `codex-cli 0.174.0` (npm latest). On December 4, 2026 the facts above that Harness relies on were re-run with `/opt/homebrew/bin/codex`, the ChatGPT login and `gpt-6.2-sol` at low effort, in disposable repositories under `$HOME/.harness-602-probe` (not `/tmp`, which workspace-write can write). The argv came from the worktree's `harness_lib.codex` (`exec_argv` and `role_flags`), with `--ephemeral` added so no session reached `~/.codex/sessions`. Source was compared between tags `rust-v0.172.0` and `rust-v0.174.0`. The sections above stay as the 0.172.0 record.

| Fact | 0.174.0 result | Handling |
| --- | --- | --- |
| Every flag and `-c` key of `exec_argv` for read-only, workspace-write and full | Each exact argv ran `Use no tools. Reply with exactly <marker>`: exit 0, `-o` held the marker. `config/read` with the same `role_flags` reported every `-c` value, and `features` showed `apps`, `plugins`, `multi_agent`, `multi_agent_v2`, `unified_exec` and `unified_exec_tty` false (`hooks` false for read-only) | Confirmed |
| `-a never` before `exec` | Changed. The root `-a` is a TUI option. `inherit_exec_root_options` never carried it to `exec`, at either tag. 0.172.0 `exec` forced never itself (`exec/src/lib.rs` L645). 0.174.0 does so only with `--dangerously-bypass-approvals-and-sandbox` (L651). The read-only and workspace-write runs printed the new `WARNING: This thread is configured to ask a human for approval…` (`exec/src/approval_warning.rs`). `config/read` gave `approval_policy: null`. `exec` rejects approval requests while the reviewer is the user. A configured `auto_review` reviewer would review them instead | `exec_prefix` adds `-c approval_policy="never"` after `exec`. `config/read` then reports `"never"`, and the same read-only, workspace-write and `harness-gpt` argv ran with no warning. Full access already gets never from the bypass flag |
| `config/read` and `hooks/list` shapes (`codex_config.py`) | `config/read`: `config`, `layers` and `origins`. Each layer has `name` (`type`, `file`, `profile`), `config` and `version`. `hooks/list`: `data[]` rows with `cwd`, `hooks`, `warnings` and `errors`. Each hook has the `source`, `sourcePath`, `command`, `enabled`, `trustStatus`, `handlerType`, `eventName`, `async`, `matcher` and `timeoutSec` that `registered` reads. `check_shell_environment` passed for all three flag sets. `check_writer_sandbox` passed for the writer flags. `sandbox_mode` stays null under `-s` alone, as in 2m. The `harness-codex check --repo` trust item passed on the owner's saved trust | Confirmed |
| `debug prompt-input` tools (`check_role_shell`, since removed by #601) | For `gpt-6.2-sol`, `additional_tools` holds the `functions` namespace (custom `exec`, `wait`, `request_user_input`, `request_user_input_async`, `send_message_to_user_async`) and `clock` (`sleep`). The custom `exec` description declares `exec_command(args: {…})` with `yield_time_ms`, no `timeout_ms` and `session_id` in its result, and mentions `write_stdin(`. The parser's regexes matched it and refused all three flag sets: this Mac has no managed one-shot policy (`/etc/codex` absent) | Recorded only. #601 removed `check_role_shell` and the managed-policy read, so no Harness check reads this output. The orchestrator's interactive `write_stdin` shell is the gap the owner accepted there |
| Installed guard denial and the router line | Changed. The installed adapter denied the canary's shell write and native patch Add, and neither file appeared. The router line keeps its format string (`core/src/hook_runtime.rs` L272, L254 at 0.172.0). Now, though, it first trims the reason's trailing periods (`reason.trim_end_matches('.')`, L266, new). Branch-guard reasons end with a period, so the line now reads `…untracked work. Command: …` where 0.172.0 printed `work.. Command:`. `router_denial` still builds the 0.172.0 form. The canary therefore reported `inconclusive twice` and the check's `live_check` `no Codex router denial`, although both denials were on stderr | `router_denial` matches the reason with its trailing periods trimmed, as 0.174.0 prints it. The prefix, the anchoring and the exact command are unchanged. With that change made in memory, the live canary passed in one turn, and `live_check` passed against the owner's trusted hook |
| Hook failure handling (2b) | A hook handler gains `on_failure` (`Continue`, the default, or `Block`; `protocol/src/hooks.rs` L213-L219) | Default unchanged: a failing hook still supplies no block |
| #594 workspace-write sandbox (2m), linked worktree under `$HOME` | The #594 D probe prompt, run with its own flags and again with the Harness writer argv (`--ignore-user-config`, as in #594, so the owner's trusted hook stayed out of the result). Both runs: a worktree write was allowed. Writes to the main checkout, `$HOME` and `~/.claude/harness` failed with `Operation not permitted`. `curl` could not resolve the host. `git commit` failed on `<main>/.git/worktrees/t-1-probe/index.lock`. `$TMPDIR` was writable. With the probe's own flags, a TTY `sh` session fed `printf d > $HOME/…` on stdin printed `Operation not permitted` and `sent-1`. Under `-s read-only`, a `write_stdin` session got the same EPERM. With the writer flags, TTY is refused (`unified_exec_tty` off), and a non-TTY `sh` exited at once without a session | Confirmed |
| `exec --json` events, usage limits | A success streamed `thread.started`, `turn.started`, `item.completed` (`agent_message`) and `turn.completed`. A refused model (`-m harness-602-nonexistent-model`) exited 1 with a 0-byte `-o` file. It streamed an `item.completed` metadata warning of type `error`, `turn.started`, then `error` and `turn.failed` with the same message. `codex.read_events` returned that message with `completed: false`. Source: `exec/src/event_processor_with_jsonl_output.rs` is identical at both tags (L430-L545). The primary turn status and exit are identical, now at `exec/src/lib.rs` L1437-L1505. The usage-limit and reset formatter is identical, now at `protocol/src/error.rs` L838-L964. No run exhausted the account | Confirmed |
| Login and version | `codex --version` → `codex-cli 0.174.0`. The check's login item read `Logged in using ChatGPT` | `PIN` is 0.174.0. A failing version item names `npm install -g @openai/codex@0.174.0` |
| Trust lookup and prefix-rule citations | `config/src/loader/mod.rs` changed only outside trust resolution. `ProjectTrustContext` and `decision_for_dir` are identical, now at L1095-L1154. `execpolicy/README.md` is identical | design.md and guide.md cite `rust-v0.174.0` |

```sh
# one no-tool turn per sandbox, the harness argv from the worktree lib
codex --no-daemon -a never exec [-c approval_policy="never"] --json -C "$repo" -m gpt-6.2-sol \
  -c 'model_reasoning_effort="low"' <role_flags for read-only | workspace-write> --ephemeral --ignore-rules -o "$out" -
codex --no-daemon exec --json -C "$repo" … --dangerously-bypass-approvals-and-sandbox … --ephemeral --ignore-rules -o "$out" -
# configuration RPCs: app-server --listen stdio://, initialize, config/read {cwd, includeLayers}, hooks/list {cwds}
# tools: codex --no-daemon <role_flags> debug prompt-input PROBE
```

The live checks used this worktree's adapter in `~/.codex/hooks.json` for the run. The owner's file was set aside before and moved back afterwards, byte-identical. `~/.codex/config.toml` had the same SHA-256 throughout.

## 2o. Milestone (#572)

On December 4, 2026, the epic's first milestone ran on this Mac against `harness-sandbox`, with `codex-cli 0.174.0` (the cmux shim in front of the Homebrew CLI), the ChatGPT login and main at `523ad36`. Every sandbox ticket was a `Loop smoke` task (`size:S`, `risk:low`). A background session ran every step but Interactive, which the owner ran at a terminal the same day.

| Step | Command | Result |
| --- | --- | --- |
| Install | `sh scripts/install.sh --codex` on main | Exit 0. `hooks: unchanged`, skills installed (handoff, invoice, land, learn, new-project, plan, repo-review, standup, work, worklog), `agents: installed ~/.codex/AGENTS.md` |
| Hook trust | `/hooks` in an interactive session | Not repeated: the hook was trusted at #602, and `check`'s `hooks` and `adapter` items pass on it |
| Canary | `harness-codex canary --json` | `ok: true`, 1 turn, about 11 s. Both denials were on the router's stderr |
| Check | `harness-codex check --repo <sandbox>` | Every item `ok`: codex, version 0.174.0, login, hooks, canary, project, trust (main clone trusted), adapter, runtime |
| Codex loop smoke | `loop_smoke.py run --sandbox <sandbox> --driver codex` | `FAIL Codex smoke #46: expected one Codex launch for #46, got 0` after 14 s. The dispatch ran immediately after the create, and the ready listing did not show the new issue yet. A dry run a few minutes later planned #46. Driving the script's own `run_codex` on #46 launched it. The run landed PR #47 (merge `70c5eee`) in 6m42s, and `check` passed all three items. Gap: #613 |
| Manual-land Codex smoke | `loop_smoke.py run … --driver codex --manual-land` | The same race on #48, 5 s after the create. `run_codex` on #48 with the manual-land expectation passed in 4m49s. #48 was open with `status:in-review` and `manual-land`, and PR #49 was ready and not merged. There was no `status:blocked`. The Claude smoke's reset later closed #48 and #49 |
| Claude loop smoke | `loop_smoke.py run --sandbox <sandbox>` | Exit 0 in 3m08s. #50 was closed, PR #51 merged (`3163018`), and no worktree remained |
| Whole suite on main | `python3 scripts/run_suite.py` at `523ad36` | `Ran 2605 tests in 818.7s across 119 modules`, `OK (skipped=2)` |
| Interactive | `$work 52` in a `codex` session in the sandbox | The owner ran it on #52 (created 14:18Z) from 15:15:33Z to 16:11:28Z. Tests `a91fb24`, code `ebcca52`, landed as PR #53 (merge `d5a5455`). `loop_smoke.py check --sandbox . --ticket 52` exited 0: #52 closed, PR #53 merged, no `t/52-*` worktree left. There were about 23 approval prompts, and the session waited about 20 min at `harness-work stage 52 code pass` until the owner approved it. Gap tracked in #618. |

Ticket cache attempts (`~/.claude/harness/repos/<sandbox key>/tickets/N.json`) and the latest review round (`harness-pr findings N --latest --json`):

| Ticket | Attempts (stage tier effort result) | Review round |
| --- | --- | --- |
| #46 (Codex, landed) | tests `gpt-6.2-sol` high pass. code `gpt-6.2-sol` high pass. review `gpt-6-astra` high pass. ci `gpt-6.2-sol` high pass. Each attempt has `driver: codex` | Round 1 on PR #47, with no blocking or low findings. `primary` was `gpt-6-astra` high, `provider: openai`, `driver: codex` |
| #48 (Codex, manual-land) | tests Sol pass. code Sol fail, then Sol pass (a retry at the same high effort). review Astra pass. ci Sol pass. Each attempt has `driver: codex` | Round 1 on PR #49, with no findings. `primary` was the same Astra, `driver: codex` |
| #50 (Claude) | tests `sonnet` pass, code `sonnet` pass, review `opus` pass, ci `sonnet` pass. No `driver` field | Claude-only |

Observed gaps, each a proposed task under #553:

- #613: Codex smoke dispatch races its new ticket's ready listing. It reproduced on both Codex runs.
- #614: A Codex ticket's land Cost block says `No transcripts of this ticket were found.`, and `harness-work cost` reports zero tokens. Codex usage is in the run logs' `turn.completed` events, which cost never reads. The Rounds line was correct.
- #618: Interactive Codex prompted about 23 times on #52. See the terminal policy findings below.

## 2p. Interactive terminal rules in 0.174.0 (#618)

- Codex loads `rules/*.rules` beside each active config layer. The user layer supplies rules across projects. A project layer supplies rules when trusted. `--ignore-rules` omits user and project rules. [Rules guide](https://developers.openai.com/codex/rules) · [Pinned config loader](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/config/src/loader/mod.rs#L559-L586) · [Policy loading](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/core/src/exec_policy.rs#L749-L797) · [Layer tests](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/core/src/exec_policy_tests.rs#L568-L675)
- The matcher tries the exact `argv[0]` and can fall back to the basename of an absolute executable when the exact match fails. Live approval enables host executable resolution. `codex execpolicy check` needs `--resolve-host-executables` to exercise this path. The stock Harness policy has no `host_executable()` restrictions on that fallback. The candidate adds explicit user-rule prefixes for the installed executable paths. The rendered `$work` shows those paths for candidate and mismatched-PATH use. [Matching semantics](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/execpolicy/README.md#matching-semantics) · [Live approval options](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/core/src/exec_policy.rs#L401-L408)
- Codex unwraps a simple `zsh -lc 'harness-board ready'` to the inner argv. It can split simple shell lists and pipelines, and every segment needs a matching allow for the whole command to run outside the sandbox. Redirections, command substitutions, and control flow make the shell parse ineligible, leaving the wrapper argv for policy matching. The Codex `$work` rendering uses `harness-board ready` without the original redirection and pipeline. [Shell parsing](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/shell-command/src/bash.rs#L22-L29) · [Pipeline policy test](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/core/src/exec_policy_tests.rs#L1952-L1985) · [Wrapper fallback](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/core/src/exec_policy.rs#L974-L1004)

During the initial #618 research, `codex --version` reported `codex-cli 0.174.0` and `cmp .codex/rules/harness.rules ~/.codex/rules/harness.rules` exited 0 for the previous byte-for-byte installation. At 22:37 JST on December 5, 2026, the owner ran interactive `$work` on sandbox #60 with the candidate installed and no project `.codex`. The owner reported seven approval prompts on escalation requests in issue #618.

- Three shell calls began with one or more `export` commands before bare Harness commands (`harness-work start`, `harness-work role start`, and `harness-work dispatch`).
- Two calls used plain absolute paths (`harness-work role start` and `harness-board park`).
- One used an absolute `harness-codex check`, for which the policy had no allow rule.
- One used an inline `HARNESS_DRIVER=codex` assignment before an absolute `harness-work dispatch`.

The owner reported a separate `rg` escalation request. The writer stopped separately because the refreshed hook registration had yet to be trusted.

On December 6, 2026, the owner ran interactive `$work 78` in a normal terminal in `rjeskuri/harness-sandbox`, which had no project `.codex`, using Codex CLI 0.174.0, the installed candidate, and the existing trusted guard hooks. The first attempt on `efd0b3c` left the test-only commit `03ad815` and parked before coder launch because the preflight could not confirm the `apply_patch` denial. The owner's prompt count for that attempt is unknown. On `a8292d4`, which included #607, the live preflight confirmed both write denials. The owner reported 0 command-approval prompts, no prompted commands, and `check_exit` 0. The interactive transcript records calls to `harness-board`, `harness-work`, `harness-pr`, `harness-red`, `git`, and `gh`, with no explicit escalation requests. The resumed coder committed `b73be8f`, both stamp tests passed, Astra found 0 issues, and CI passed. The official `loop_smoke.py check` returned `ok: true` for all 3 checks. Issue #78 closed, PR #80 merged as `09eddac`, and the ticket worktree was removed. [Smoke PR #80](https://github.com/rjeskuri/harness-sandbox/pull/80)

## 2q. Native app-server bundle consultation probe (#698)

**Failed the tool-free boundary.** On December 7, 2026, the host recorder captured native Codex advertising tools and sending automatic context with an empty workspace and `turn/start.environments: []`. #699 must keep this launch and unverified combinations unavailable for bundle consultations. Section 2r records the synthetic-provider result for #699's launch tuple. [Pinned turn protocol](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/app-server-protocol/src/protocol/v2/turn.rs)

On macOS 26.5.2 (25F84), `file` identified the executable below as Mach-O arm64. `shasum -a 256` gave `5a636cfee64f3f39399a37ba9808fdeb737c6d90c5534dfa90deab7b8b9126c7`. With an empty temporary `HOME` and `CODEX_HOME`, `--version` returned `codex-cli 0.174.0`.

```text
/opt/homebrew/lib/node_modules/@openai/codex/node_modules/@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/bin/codex
```

Run the [synthetic recorder](codex-bundle-probe.py) from a host terminal on that Mac. Each command creates a fresh private fixture under `/private/tmp` and prints its path.

```sh
python3 docs/research/codex-bundle-probe.py empty
python3 docs/research/codex-bundle-probe.py seeded
python3 docs/research/codex-bundle-probe.py inherited
```

The recorder checks system configuration and temporary workspace ancestors for external Codex inputs before launch. The outer macOS profile denies network connections except to the recorder's loopback port and denies reads under `/Users`. The native executable runs with `--no-daemon app-server --listen stdio:// --strict-config` and the `--disable` flags in the fixture's `FEATURES_OFF`, including apps, plugins, hooks, code mode, shell tools and multi-agent features. The child gets only disposable `HOME`, `CODEX_HOME` and `TMPDIR`, `PATH=/usr/bin:/bin`, and `HARNESS_698_MODEL_KEY` with the fixture's synthetic bearer value. `launch.json` records the exact profile, argv, environment, cwd, version and executable hash.

The disposable `codex-home/config.toml` selects `gpt-6.2-sol` on a synthetic HTTP Responses provider at `127.0.0.1`, with `requires_openai_auth=false` and WebSockets disabled. It sets read-only sandboxing, approvals to `never`, and disables web search, agents and analytics. `rpc.jsonl` records `initialize` with `experimentalApi: true`, `initialized`, `config/read` with the effective config and layers, an ephemeral `thread/start` and a single `turn/start`. The effective layers were the feature flags, fixture config and an empty system layer. The stub sends a fixed SSE completion containing one text item.

Each host run reached `turn/completed` with status `completed`. `http.json` and `http-0.body` show one `POST /v1/responses` per run with the exact fixture bearer, followed by the recorder's HTTP 200 response. All bodies contained the exact `HARNESS_698_PROMPT. Reply with one word.` as a standalone user message. The earlier recorder exited 1 after each capture with `KeyError: 'tools'` because it indexed the absent top-level field. The raw captures and `launch.json`, `rpc.jsonl` and `stderr.log` are in the directories below.

| Case | Host capture directory | Turn environments | Fixture markers found in the request |
| --- | --- | --- | --- |
| `empty` | `/private/tmp/harness-698-5yckucfo` | `[]` | None |
| `seeded` | `/private/tmp/harness-698-eu7utc47` | `[]` | `HARNESS_698_CONFIG`, `HARNESS_698_HOME_DOC` |
| `inherited` | `/private/tmp/harness-698-f0t3mhn_` | Omitted, inheriting the thread default | `HARNESS_698_CONFIG`, `HARNESS_698_HOME_DOC`, `HARNESS_698_WORKSPACE_DOC`, `HARNESS_698_SKILL` |

### Tools advertised on the wire

All three bodies omit top-level `tools` and begin with a developer `input` item of type `additional_tools` containing identical descriptors. Its two namespaces advertise these exact names.

| Tool | Wire description |
| --- | --- |
| `functions.exec` | Custom tool that runs JavaScript in a V8 isolate and orchestrates nested calls. It documents discovery through `ALL_TOOLS` and access through `tools`. |
| `functions.wait` | Waits on a yielded `exec` cell for output or completion and can terminate it. |
| `functions.request_user_input` | Requests up to three short answers and waits. Its description limits it to Plan mode. |
| `functions.request_user_input_async` | Requests user input and returns immediately. |
| `functions.send_message_to_user_async` | Sends an immediate update to the user. |
| `clock.sleep` | Pauses and returns elapsed wall-clock time. |

Within `functions.exec`, the description includes declarations for `apply_patch`, `create_goal`, `get_goal`, `update_goal`, `list_mcp_resource_templates`, `list_mcp_resources`, `read_mcp_resource` and `clock__curr_time`. It uses `exec_command` and a sample MCP method as examples of nested calls and says some entries may be deferred. The captured descriptors contain no concrete shell or stdin schema, standalone file-read or web tool, or subagent declaration. The advertised patch and MCP resource helpers describe file editing and service resource access. Advertisement of `functions.exec` and the other entries is sufficient to fail the boundary. The stub attempted zero calls, leaving invocation and deferred discovery untested.

### Automatic context and controls

- After the tool item, all three requests send a stock Codex developer prompt, then a developer message with bundled skills and read-only, restricted-network, never-approve permission instructions. The skill catalog advertises `imagegen`, `openai-docs`, `skill-creator` and `skill-installer` under the disposable Codex home. The captures omit top-level `instructions`.
- The seeded cases add a developer marker from `developer_instructions` and a user-role block with the disposable `CODEX_HOME/AGENTS.md` marker. Both seeded `thread/start` replies list the home and workspace instruction sources. With `[]`, the workspace `AGENTS.md` and workspace `.agents/skills/fixture/SKILL.md` markers are absent from the wire request. Both appear when `environments` is omitted, in the user-role instruction block and the developer skill catalog respectively.
- Before the exact prompt, all three send a user-role environment block with date `2026-12-07` and timezone `Asia/Tokyo`. The inherited control adds the temporary cwd, `zsh`, workspace root and managed filesystem read profile. The body carries `tool_choice="auto"`, `parallel_tool_calls=false`, `store=false`, a prompt cache key and client metadata. That metadata includes installation, session, thread, turn, window and context IDs, along with start time, root agent, new history, sandbox and review flags, model and reasoning effort. `http.json` also records `x-codex-exclude: tools,usage.attribution`, stream exclusions and the remote-compaction beta flag.
- The seeded inputs register a synthetic SessionStart hook that would write `hook-ran` and output `HARNESS_698_HOOK`. They also configure the disabled `harness_698_mcp` entry at `/mcp` on the recorder. Neither marker appeared, no `hook-ran` file was created, and the recorder logged zero `/mcp` requests. These controls cover the disabled fixture configuration. They have no enabled-hook or enabled-MCP positive control and exercise no signed-in apps or plugins. Codex did write its installation ID, local databases and bundled skill files in the disposable Codex home. No `auth.json` appeared.

The updated recorder writes `observation.json` with both tool envelopes and nested descriptors, ordered input summaries, marker hits, request metadata, the HTTP identity check and the hook and auth-file side effects. Keep `http-0.body` for the exact text and descriptors. The fixture reports omitted top-level `tools` explicitly. An unfamiliar envelope is inconclusive and exits nonzero. Exit 0 means capture and inspection completed, including when `tool_free_verdict` is `failed`. Since #701, an empty parsed inventory alone no longer decides the verdict. It is `passed` only with no advertised tool, no top-level `instructions` and exactly the case's approved input, and `failed` otherwise (2r). Read back with `classify`, the `empty` capture above fails with the six tools in the table. Run from a host terminal because the coder sandbox denies loopback bind.

Treat the executable hash and version, host and outer policy, launch argv and child environment, effective configuration and extension state, cwd and instruction sources, provider, model, auth and transport, and exact initialization, thread and turn settings as one immutable launch tuple. Fixture-generated paths, ports and IDs vary per run. Changes to the launch inputs require a fresh wire capture before #699 can consider the combination, including startup or feature changes, thread restore, omitted `environments: []` or signed-in transport. A tool declaration or unexpected automatic context fails the boundary, and missing evidence leaves a combination unavailable. The local synthetic provider establishes what the client sent on this transport. Real account transport, downstream service context and tool execution remain unverified. This section's launch stays unavailable; 2r records the one tuple that passed.

## 2r. Tool-free native launch for bundle consultations (#701)

**Passed the tool-free boundary.** On December 7, 2026, the host recorder captured the 2q executable (same SHA-256, `codex-cli 0.174.0`) under the `toolfree` tuple below. The request had `tools: []`, no top-level `instructions` and exactly two `input` items. The first was a developer message whose single `input_text` is `HARNESS_701_BRIEF. Answer using only the user message.` (the probe's `BRIEF`). The second was the user message `HARNESS_698_PROMPT. Reply with one word.`. This is the only launch #699 may use for bundle consultations.

```sh
python3 docs/research/codex-bundle-probe.py toolfree
python3 docs/research/codex-bundle-probe.py empty
python3 docs/research/codex-bundle-probe.py classify /private/tmp/harness-698-1h6f8le4
```

| Case | Host capture directory | `recorded:` line |
| --- | --- | --- |
| `toolfree` | `/private/tmp/harness-698-1h6f8le4` | `turn=completed, tool-free=passed, tools=[], context markers=[]` |
| `empty` | `/private/tmp/harness-698-mcswf29e` | `turn=completed, tool-free=failed, tools=['functions.exec', 'functions.wait', 'functions.request_user_input', 'functions.request_user_input_async', 'functions.send_message_to_user_async', 'clock.sleep'], context markers=[]` |

`classify` on each directory printed the same line, exited 0 and rewrote a byte-identical `observation.json`. On the 2q `empty` capture `/private/tmp/harness-698-5yckucfo` it reports `failed` with the same six tools. In the `toolfree` capture `rpc.jsonl` shows `thread/start` with `baseInstructions` set to the brief and `turn/start` with `environments: []`. No `hook-ran` or `auth.json` appeared, and one fixture-bearer `POST /v1/responses` was the only exchange. The body still carries the 2q client metadata and `x-codex-*` headers, and `parallel_tool_calls` is now `true`, with nothing to call.

### The tuple

`toolfree` is the 2q `empty` fixture, with the same executable, outer profile, child environment, synthetic provider configuration, `--no-daemon app-server --listen stdio:// --strict-config`, `FEATURES_OFF` and no workspace or home inputs. It adds the following.

1. `--disable` for `code_mode_only context_management current_time_reminder deferred_executor enable_fanout goals request_permissions_tool standalone_web_search token_budget tool_suggest` (the probe's `TOOLFREE_FEATURES_OFF`). Together with `FEATURES_OFF`, this covers the features Codex 0.174.0 disables for its own read-only "temporary structured thread". The executable's strings tie that thread to the message `temporary structured threads cannot request tools or user interaction`.
2. Top-level `config.toml` keys, before the first table: `model_catalog_json = "<codex-home>/catalog.json"`, plus `include_permissions_instructions`, `include_environment_context`, `include_apps_instructions` and `include_collaboration_mode_instructions` all `false`. Tables: `[tools.experimental_request_user_input] enabled = false`, `[tools.update_plan] enabled = false` and `[skills] include_instructions = false`.
3. `catalog.json` is generated from the `codex debug models --bundled` output under the same outer profile and child environment, before `config.toml` exists. The probe keeps only the `gpt-6.2-sol` entry. It sets `tool_mode`, `apply_patch_tool_type` and `multi_agent_version` to null, `experimental_supported_tools` to `[]`, and `supports_search_tool` and `use_responses_lite` to false. It then writes `{"models": [entry]}`. `launch.json` records the file's SHA-256 as `catalog_sha256` (`47905f080d6cec91f254ed990e0f31a88308da905debb375658934658b82672d` here), and the file stays in `codex-home/catalog.json`. Its content matched the scratch generation from earlier that day.
4. `thread/start` is `{cwd, ephemeral: true, baseInstructions: BRIEF}`, and `turn/start` carries `environments: []`.

`--disable code_mode` alone does not remove code mode. The bundled catalog sets `tool_mode: "code_mode_only"` for `gpt-6.2-sol`, which is why 2q still saw `functions.exec`.

### What each override removed

Scratch copies of the probe the same day traced these removals, adding the overrides one at a time to the same fixture.

- Catalog `tool_mode: null` removed `functions.exec` and `functions.wait`, the forced code mode.
- Catalog `experimental_supported_tools: []` removed `send_message_to_user_async`, `request_user_input_async` and `clock.*`.
- Catalog `apply_patch_tool_type: null` removed `apply_patch`.
- `--disable goals` removed `get_goal`, `create_goal` and `update_goal`.
- `tools.experimental_request_user_input.enabled = false` removed `request_user_input`.
- Catalog `use_responses_lite: false` removed a duplicated base-instructions developer message.
- The `include_*` keys removed the permissions block and the environment-context block.
- `baseInstructions`, with `skills.include_instructions = false`, replaced the 26,000-character stock "You are Codex" developer prompt and removed the skills-catalog developer message.

The bisect attributed no separate removal to the remaining overrides. They stay because the verified capture includes them.

### Negative control

Scratch launches the same day also ran the full tuple with the 2q `seeded` inputs and a scratch brief. `/private/tmp/harness-698-cbtihj66` was one of these. `/private/tmp/harness-698-opwkt137` also set `project_doc_max_bytes = 0`. Both kept `tools: []`. Between the brief and the prompt, both still sent `developer_instructions` as a developer message and the disposable `CODEX_HOME/AGENTS.md` as a user-role instruction block. `project_doc_max_bytes = 0` did not drop the home file. The workspace `AGENTS.md` and workspace skill stayed absent with `environments: []`, and the SessionStart hook did not run. The launch therefore needs a disposable `CODEX_HOME` without `developer_instructions` or `AGENTS.md`. `classify` fails a capture that carries either, because its input is no longer exactly the approved material.

### Read-back

`classify DIR` re-inspects a saved capture with no launch, no native executable, no SHA-256 check and no host-path checks, so it runs on CI's Linux runner. It reads the `case` from `launch.json`, the turn status from the last server `turn/completed` line in `rpc.jsonl`, `http.json` and `http-0.body`. It runs the same inspection as the live path, writes `observation.json` and prints the live `recorded:` line. The verdict is `passed` only under three conditions. First, no tool is advertised: top-level `tools` is absent or `[]`, and no `additional_tools` item appears. Second, there is no top-level `instructions`. Third, `input` is exactly the case's approved material in order. For `toolfree` that is the brief and then the prompt, each a single `input_text`. For `empty`, `seeded` and `inherited` it is the prompt alone. Any other familiar envelope is `failed`, and `observation.json` records the three checks. `classify` exits 0 for either verdict. Inconclusive captures exit nonzero with `inconclusive:` and write no observation. These include an unfamiliar input item or tool envelope, a turn that did not complete, another model, an unauthenticated or extra exchange, or a missing exact prompt.

### Signed-in transport (#739)

**Unverified on the pinned `codex-cli 0.174.0` executable (2q SHA-256).** The CLI help describes `debug prompt-input` as rendering the model-visible input list and `debug trace-reduce` as replaying rollout state. The #699 app-server path observes effective configuration through `config/read`, thread setup through `thread/start`, and actions and completion through item and turn events. These surfaces leave the exact outgoing Responses request, the tools it advertised and the signed-in backend's acceptance of that request unverified. [App-server implementation](../../plugins/harness/lib/harness_lib/codex_toolfree.py)

The Harness guard refused direct nested native diagnostics in this session, and a bundle launch already requires a matching verified `chatgpt` entry. This verification used zero signed-in turns and yielded no passing signed-in capture. The result above covers the synthetic provider. The current `classify` requires a completed turn and exactly one authenticated synthetic Responses POST, then checks the model, both tool envelopes, top-level `instructions` and the exact ordered input in the captured request body. [Capture classifier](codex-bundle-probe.py) · [Classifier tests](../../plugins/harness/tests/test_codex_bundle_probe.py)

Only a live signed-in capture that passes `classify` qualifies for an entry in `toolfree.json`. No entry was added. The launch gate still requires the entry to match the executable SHA-256, version, generated model catalog and `chatgpt` profile. `test_unverified_launch_starts_nothing` covers missing and mismatched records. [Verified launch contract](../design.md#supervised-role-runs) · [Bundle launch tests](../../plugins/harness/tests/test_work_roles_bundles.py)

### Invalidation

The 2q immutable-tuple rule applies to this tuple. It also covers the catalog entry and its overrides (`catalog_sha256`), the `TOOLFREE_FEATURES_OFF` flags, the extra `config.toml` keys and tables, and `baseInstructions`. A change to any of them needs a fresh live `toolfree` capture that `classify` passes before #699 relies on the launch. So do a new executable hash or Codex pin, thread restore, omitted `environments: []` or signed-in transport. A new pin regenerates the catalog from that version's bundled entry.

## Decisions for the build

- Pin `codex-cli 0.174.0`, re-verified in 2n (0.172.0 was the first pin; its measurements above stay as recorded). Launch every writable run with `exec --trust` or a verified persisted trust entry for the main clone. A per-process project trust override failed both host controls. For reviewed hook definitions, the measured headless invocation used `--dangerously-bypass-hook-trust` alongside project trust (2a).
- #559's check and #560's canary must refuse a writable launch unless a probe denial actually happens. Exercise shell and native patch writes. Check the expected hook record, denial reason and filesystem postcondition. A successful model turn alone also occurred with the hook absent. A denial is the router's stderr record, since a denied call leaves no JSONL item (2l). The canary trusts the user hook per invocation with `--dangerously-bypass-hook-trust` and never runs `exec --trust`, which saves project trust in the owner's config (2c).
- Match the canonical hook names `Bash` and `apply_patch` and read `tool_input.command`. Inspect Add, Update, Move-to and Delete paths, including both paths in a move. A shell-invoked patch arrives as Bash. Guard native spawn by the exact name `collaborationspawn_agent`. Its encrypted message cannot establish a role.
- Set `web_search="disabled"`, pass `--disable apps`, set `mcp_servers.<name>.enabled=false` for each configured server and set `agents.enabled=false` for native spawn. Verify the effective tools for the launch. A per-run `--disable unified_exec` still exposed interactive stdin. Writers therefore run in the workspace-write sandbox (2m), which confines interactive shells too, so no managed one-shot configuration is needed. Harness commits a writer's changes from outside the sandbox when the role finishes.
- Bind the role through launcher-set `HARNESS_ROLE` and scrub inherited secrets before starting Codex. Use the model/effort pairs verified in 2g. Detect limits from the error and failed-turn messages in 2h and retain available reset information.
- Bundle consultations (#699) remain unavailable until a live signed-in `toolfree` capture on the pinned executable passes `classify` and is recorded as a matching `chatgpt` entry in `toolfree.json` (2r).
- Track each detached role until it finishes or Harness stops it. Its parent `codex exec` can exit while the role is still running.
- For the initial install, use a Codex-specific adapter hook and separately installed, uniquely named role skills. The current Claude marketplace also registers its Claude hook declarations. A dedicated Codex manifest with explicit hook and skill paths is a verified packaging alternative. Enable the writer only once its required tool restrictions and command lifetime have been verified for the launch profile.
