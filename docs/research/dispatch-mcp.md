# Research notes: closing a dispatched session's MCP servers, and which model its agents ran

Gathered 2026-12-04 for #603 (outline steps 3 and 4) by harness:researcher, with Claude Code 2.1.336 installed. Sources: https://code.claude.com/docs/en/cli-reference, https://code.claude.com/docs/en/agent-view, https://code.claude.com/docs/en/mcp, https://code.claude.com/docs/en/chrome, the changelog (https://raw.githubusercontent.com/anthropics/claude-code/main/CHANGELOG.md), the binary `~/.local/share/claude/versions/2.1.336`, the cmux wrapper `/Applications/cmux.app/Contents/Resources/bin/cmux-claude-wrapper`, the 2026-12-04 session transcripts under `~/.claude/projects/`, and probes: `-p` runs with haiku, and five `--bg` haiku sessions, each stopped and removed. `harness-work dispatch`'s launch argv (docs/design.md, harness-work's `dispatch`) rests on this note.

## Where each MCP server comes from on this Mac

- **playwright**: user scope, the top-level `mcpServers` in `~/.claude.json` (not a plugin). `enabledPlugins` is `{"harness@ryan": true}`; no `projects[*].mcpServers`.
- **easel**: the built-in mod `cc-plugin-easel@builtin` (CHANGELOG 2.1.330: "Added easel, a built-in mod that draws charts…").
- **cmux-cua**: injected by the cmux wrapper (`claude` on PATH is a cmux shim for `cmux-claude-wrapper`). With `CMUX_SURFACE_ID` set it prepends `--mcp-config=$CMUX_COMPUTER_USE_CONFIG`; it skips that when the arguments contain `--strict-mcp-config` ("Respect explicit MCP isolation", about line 1448) or `CMUX_COMPUTER_USE_MCP_DISABLED=1` (about line 1445).
- **claude-in-chrome**: built in, on by default (`claudeInChromeDefaultEnabled: true` in `~/.claude.json`).
- **claude-artifacts**: built in, loaded in bg sessions (37 of the 47 sessions on 2026-12-04).
- **claude.ai connectors**: "claude.ai Claude Docs", "Global Glow SF", "Global Glow Full Access" (`claudeAiMcpEverConnected` in `~/.claude.json`).

## Verified

### What removes what

`-p`, read from the init event's `mcp_servers` (the tool count in brackets), probe `claude -p "hi" --model haiku --max-turns 1 --output-format stream-json --verbose <flags> | head -n 1`:
- no flags: playwright, Claude Docs, Global Glow Full Access, Global Glow SF (needs-auth) [72]. No Chrome, easel or artifacts in `-p`.
- `--strict-mcp-config --mcp-config '{"mcpServers":{}}'`: none [25].
- `--strict-mcp-config` alone: none [25].
- `ENABLE_CLAUDEAI_MCP_SERVERS=false`: playwright only [50] (CHANGELOG 2.1.63).
- `--settings '{"disableClaudeAiConnectors":true}'`: playwright only [50].
- `--chrome`: adds claude-in-chrome [92]; `--chrome` with strict and an empty config: claude-in-chrome only [45]. Strict does not remove Chrome: the binary merges the Chrome config into the dynamic config before the strict filter.

`--bg`, read from the transcript's `mcp_instructions_delta` and `deferred_tools_delta` records:
- baseline (the 2026-12-04 ticket sessions): playwright, claude-in-chrome, claude-artifacts, easel, the three claude.ai connectors, and cmux-cua when dispatched from a cmux terminal.
- strict + `--mcp-config={}`: claude-in-chrome and easel pending; no playwright, artifacts or claude.ai (binary: "Artifacts MCP server not added: …", case `managed_or_strict_mcp_config`).
- strict + `{}` + `--no-chrome`: easel only.
- strict + `{}` + `--no-chrome` + `--settings '{"enabledPlugins":{"cc-plugin-easel@builtin":false}}'`: no MCP servers; ToolSearch "chart" and "browser" found nothing; the 10 harness agents and skills were still listed.
- `ENABLE_CLAUDEAI_MCP_SERVERS=false` in the launching environment, no strict: the claude.ai connectors still loaded. The variable does not reach a bg session.

Per server: user, local and project servers, and the claude.ai connectors, are removed by strict. easel is not; `enabledPlugins` false for `cc-plugin-easel@builtin` removes it. Chrome is not; `--no-chrome` removes it (chrome docs: "To start one CLI session without Chrome and leave the setting on, run `claude --no-chrome`.").

### What `--bg` honors

- **`--model`**: the assistant messages were `claude-haiku-5-5` and the respawn flags keep `--model haiku`. agent-view docs: "From the shell, pass `--model` with `claude --bg`."
- **`--strict-mcp-config`, `--mcp-config`, `--no-chrome`, `--settings` (a JSON string)**: confirmed by the probes, all kept in the respawn flags. agent-view docs: "Configuration flags from the original launch carry through to the backgrounded session… `--mcp-config` and `--strict-mcp-config`, `--settings`…"
- **Trap: `--mcp-config` is variadic.** `--mcp-config <json> "prompt"` failed: `"Reply with…" was read as a value of --mcp-config, not as a prompt… put a prompt before --mcp-config or after --`. Dispatch passes the single token `--mcp-config=<path>`: `claude --help` says the flag loads "MCP servers from JSON files or strings", and a file (`runs/<id>.mcp.json`, mode 0600) keeps a kept server's `env` and `headers` secrets off the command line (#603 review).
- **The environment**: arbitrary variables do not reach a bg session. The binary keeps an allowlist (`CLAUDE_CONFIG_DIR`, the `ANTHROPIC_*MODEL*` aliases, `CLAUDE_CODE_USE_*`, `AWS_*`, `GOOGLE_*`, `CLAUDE_BG_SESSION_CREDENTIAL` and a few more) and logs "not kept for background sessions" for the rest. A flag, not a variable, has to carry anything the session must honor.

### Keeping named servers

- **Where definitions live** (mcp docs): local scope `~/.claude.json` `projects[<absolute path>].mcpServers`; project scope `.mcp.json` at the project root; user scope the top-level `mcpServers` in `~/.claude.json`; plugins a `.mcp.json` at the plugin root or inline in `plugin.json`. Precedence: local, project, user, plugin, claude.ai.
- **`--mcp-config` takes a JSON string** as well as a file: strict with the playwright definition as a JSON string gave playwright only [50].

### Model routing on 2026-12-04 (the ticket's question)

- 141 Agent calls with the description `#N (tests|code|review|fix|breaker)`: `input.model` opus 139, sonnet 2, missing 0. `effort` was passed in 66 calls (all xhigh) and absent in 75.
- Every call matched a subagent `.meta.json` through its `toolUseId`: opus ran `claude-opus-5-5` ×139, sonnet `claude-sonnet-5-5` ×2.
- 75 `harness-board tier` outputs: 74 opus from the labels, 1 sonnet from the labels. All 36 sessions that spawned agents ran `tier` first.
- **Answer**: the sessions did not omit `model`. They passed opus because the labels gave opus: those tickets were not `size:S` + `risk:low`.

## The launch rule (as implemented in #603)

- Every bg and headless launch passes `--model <code route tier>` and, when the route has one, `--effort`.
- `--strict-mcp-config` and one `--mcp-config={"mcpServers": {...}}` token with the servers `HARNESS_DISPATCH_MCP` names, each defined by the first of the Claude config file's (`$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json`) `projects[<main>].mcpServers`, `<main>/.mcp.json`, then the config file's top-level `mcpServers`, as the precedence above.
- bg adds `--no-chrome` and `--settings '{"enabledPlugins":{"cc-plugin-easel@builtin":false}}'`, since strict keeps both; the names `claude-in-chrome` and `easel` in `HARNESS_DISPATCH_MCP` leave the matching flag out. headless needs neither (`-p` loads no Chrome or easel).
- An ops ticket keeps the account's connectors: no MCP flags, since the claude.ai connectors cannot be named back under strict (below).

## Not verified

- Keeping a claude.ai connector or a plugin-root server through `--mcp-config` under strict (a `claudeai-proxy` type exists in the schema, but no url or id is stored locally).
- The `--bg` path with strict and no `--mcp-config` at all (only tested with `-p`).
- cmux-cua dropped by strict on a real dispatch from a cmux terminal (this rests on reading the wrapper's source).
