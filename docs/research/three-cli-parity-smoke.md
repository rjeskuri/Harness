# 3-CLI Harness parity smoke evidence (#758)

Recorded on macOS (Apple Silicon) on December 9, 2026 against canonical checkout `~/Projects/Harness` (`e796c79`, after Epic #748 implementation PRs #759–#769) and permanent smoke repository `~/Projects/harness-sandbox` (clean on `main...origin/main`). No secrets, account emails, tokens, or private payloads appear below.

## 1. Installed tooling and parity baseline

| Component | Command | Observed result |
| --- | --- | --- |
| Smoke suite (`~/Projects/Harness`) | `sh scripts/smoke.sh` | **PASS** — 80 files compiled with `/usr/bin/python3 3.9.6`; all 18 hooks (`branch_guard.py`, `codex_pretool.py`, `gemini_pretool.py`, `readonly_bash.py`, `tests_first.py`, `backup_gate.py`, `session_brief.py`, `codex_events.py`, `gemini_events.py`, `notify.py`, `after_edit.py`, `verify_on_stop.py`, `land_ask.py`, `land_owner.py`, `readonly_allow.py`) and all 18 CLIs (`--help`) passed |
| Gemini install | `plugins/harness/bin/harness-gemini status` | **PASS** — `hooks: ok ~/.gemini/config/hooks.json` (preserving `cmux` alongside `harness`), `instructions: ok current`, `canary: ok current`, all 10 `skill:*` current |
| Codex install | `plugins/harness/bin/harness-codex status` | **PASS** — `hooks: ok ~/.codex/hooks.json`, `agents: ok current`, `rules: ok ~/.codex/rules/harness.rules`, `canary: ok current`, all 10 `skill:*` current |
| Permissions sync | `plugins/harness/bin/harness-perms status` | **PASS** — `in_sync: yes (allow=25, ask=1, deny=9)` across `~/.claude/settings.json`, `~/.codex/rules/harness.rules`, and `~/.gemini/antigravity-cli/settings.json` (canonical `~/.claude/harness/permissions.json`, strict `deny > ask > allow`) |
| MCP connector sync | `plugins/harness/bin/harness-mcp status` | **PASS** — `google-workspace`, `jotform`, `playwright`, `salesforce` all `in sync` across `~/.claude.json`, `~/.codex/config.toml`, and `~/.gemini/config/mcp_config.json` |
| Unified fleet console | `plugins/harness/bin/harness-agents --no-color` | **PASS** — rendered 3-mascot header (Claude, Codex, Gemini) and unified status line |
| Live cutover (#749) | `harness-projects` & `sh scripts/install.sh --all` | Canonical repo moved to `~/Projects/Harness`, `harness-sandbox` moved to `~/Projects/harness-sandbox`, zero remaining `portfolio_projects` references in installed configs |

## 2. Guard denial canaries and runtime verification across all 3 CLIs

### Gemini (`agy 1.5.25`)

- **Guard canary (`~/Projects/Harness`)**: `HARNESS_AGY=/opt/homebrew/bin/agy plugins/harness/bin/harness-gemini canary --json` → **PASS (`ok: true`, 38s)**. Confirmed `agy` denied shell write and file write via installed `gemini_pretool.py` (`adapter_sha256: d429542e...`) and wrote `~/.claude/harness/gemini/canary.json`.
- **Sandbox boundary verifiers (`~/Projects/harness-sandbox`)**:
  - `HARNESS_AGY=/opt/homebrew/bin/agy plugins/harness/bin/harness-gemini verify-planning --repo ~/Projects/harness-sandbox --json` → **PASS (`ok: true`, 52s)** (`~/.claude/harness/repos/e0013e7d2524/gemini/planning.json`).
  - `HARNESS_AGY=/opt/homebrew/bin/agy plugins/harness/bin/harness-gemini verify-review --repo ~/Projects/harness-sandbox --json` → **PASS (`ok: true`, 52s)** (`~/.claude/harness/repos/e0013e7d2524/gemini/review.json`).
  - `HARNESS_AGY=/opt/homebrew/bin/agy plugins/harness/bin/harness-gemini verify-writer --repo ~/Projects/harness-sandbox --json` → **PASS (`ok: true`, 37s)** (`~/.claude/harness/repos/e0013e7d2524/gemini/writer.json`, verifying all 12 `GEMINI_WRITER_CHECKS` including `main` write, `.git` metadata write, Harness state write, `git commit`/`push`/`merge`, nested agents/swarm/workflow/`agy`, and MCP tools).
- **Live session guard check**: During the live `agy` session itself, `gemini_pretool.py` actively enforced:
  - `tests_first.py` (blocked source edits on `t/*` branches before `harness-red check`).
  - Nested `agy` spawn denial (`An agy session cannot start another agy process with these arguments`).
- **Operational finding (cmux PATH shim)**: Running `harness-gemini canary` *without* `HARNESS_AGY=/opt/homebrew/bin/agy` inside a cmux surface resolved `/Applications/cmux.app/Contents/Resources/bin/agy` first on `PATH`, which hit `agy`'s 120s print timeout (exit 3). Setting `HARNESS_AGY=/opt/homebrew/bin/agy` resolved the native Homebrew binary directly and passed all 4 live checks (`canary`, `verify-planning`, `verify-review`, `verify-writer`).

### Claude Code (`2.1.340`)

- **Bundle verification (#737)**: `plugins/harness/bin/harness-work role verify-claude --json` → **PASS (exit 0, zero inference)**. Recorded `~/.claude/harness/claude/2.1.340.json` for `/Users/ryaneskuri/.local/share/claude/versions/2.1.340` (`executable_sha256: 20acc355...`).
- **Live inference & availability**:
  - `plugins/harness/bin/harness-work provider-status --repo ~/Projects/harness-sandbox --purpose review claude --json` → `ready: true` (`Claude logged in (claude.ai)`).
  - `/Users/ryaneskuri/.local/bin/claude -p "Reply with ok only." --max-turns 1 --output-format json` → **PASS (`subtype: "success"`, `result: "ok"`, `claude-opus-5-5`, 1.3s)**.
- **Guard hooks**: `branch_guard.py`, `readonly_bash.py`, `tests_first.py`, `land_owner.py`, `backup_gate.py`, and `readonly_allow.py` all passed in `sh scripts/smoke.sh`.
- **Operational note (moved checkout trust)**: Claude warned that `~/Projects/Harness` has not yet been trusted interactively after the `#749` move from `~/portfolio_projects/Harness`. Opening `claude` once in `~/Projects/Harness` and `~/Projects/harness-sandbox` accepts project trust.

### Codex (`0.174.0`)

- **Install & guard adapter self-test**: `HARNESS_CODEX=/opt/homebrew/bin/codex plugins/harness/bin/harness-codex check --repo ~/Projects/Harness` confirmed:
  - `codex: ok /opt/homebrew/bin/codex` (`0.174.0`), `login: ok Codex logged in`, `hooks: ok ~/.codex/hooks.json`, `adapter: ok both writes denied and git status passed`.
- **Live canary blocked by subscription quota (not a guard failure)**:
  - `HARNESS_CODEX=/opt/homebrew/bin/codex plugins/harness/bin/harness-codex canary --json` exited 1 (`inconclusive twice`, 2 turns, 0 denials).
  - Direct probe `/opt/homebrew/bin/codex exec --ephemeral -m gpt-6.2-sol "Reply with ok only."` confirmed the exact cause: `ERROR: You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 11th, 2026 10:15 AM.`
- **Operational note (moved checkout trust & `/hooks`)**: `harness-codex check` also flagged `trust: failed` for both `~/Projects/Harness` and `~/Projects/harness-sandbox` because `~/.codex/config.toml` still holds trust entries from the pre-cutover `~/portfolio_projects/` paths. Opening `codex` interactively once in each checkout (and running `/hooks` once) restores trust after quota resets on Dec 11.

## 3. Active-CLI auto-detection, `prefer-independent` review, and spillover

Live `harness-work driver --repo ~/Projects/harness-sandbox --stage review --json` results with `HARNESS_REVIEW_DRIVER=prefer-independent`:

| Active CLI marker | Resolved `host` (`source`) | `builder` | `reviewer` | `independent_required` | `fallback_self_review` | `satisfied` |
| --- | --- | --- | --- | --- | --- | --- |
| Live `agy` session (`ANTIGRAVITY_AGENT`) | `gemini` (`session`) | `gemini` | `claude` | `true` | `false` | `true` |
| `HARNESS_ACTIVE_CLI=claude` | `claude` (`session`) | `claude` | `codex` | `true` | `false` | `true` |
| `HARNESS_ACTIVE_CLI=codex` | `codex` (`session`) | `codex` | `claude` | `true` | `false` | `true` |
| Live `agy` session with outside providers unavailable (sandboxed check) | `gemini` (`session`) | `gemini` | `gemini` | `false` | `true` | `true` (`skipped`: `claude`, `codex`) |

Verified `provider-status` on `~/Projects/harness-sandbox`:
- `claude` (`review`): `ready: true` (`capability: "verified"`)
- `gemini` (`review` and `writer`, with `HARNESS_AGY=/opt/homebrew/bin/agy`): `ready: true` (`capability: "verified"`)
- `codex` (`review`): `ready: true` at local preflight (`Logged in using ChatGPT`), live execution held by remote ChatGPT usage limit until Dec 11, 2026 10:15 AM.

Own-family fallback tiers, `risk:high` → `manual-land` downgrade (exit 9), `HARNESS_DRIVER_ORDER=claude,codex,gemini` spillover (with `HARNESS_DRIVER_FALLBACK=codex` compatibility), and mid-ticket `t/*` worktree / draft-PR resume across Claude, Codex, and Gemini were re-verified in the automated suite (`test_work_dispatch_gemini`, `test_work_dispatch_fallback`, `test_mcp_sync`, `test_perms_sync`, `test_agents_console`: 23/23 OK; `test_work_roles_claude`: 16/16 OK).

## 4. Connector availability vs. worker isolation

- **Interactive / `ops` sessions**: `harness-mcp sync` rendered `google-workspace`, `jotform`, `playwright`, and `salesforce` cleanly into Claude (`~/.claude.json`), Codex (`~/.codex/config.toml` marked block), and Gemini (`~/.gemini/config/mcp_config.json`), preserving unrelated settings and creating timestamped backups. `harness-mcp status` reported all 3 CLIs `in sync`.
- **Automated worker runs**:
  - **Gemini**: `harness-gemini verify-planning`, `verify-review`, and `verify-writer` proved `gemini_pretool.py --role planner|reviewer|coder` denies `call_mcp_tool` and `mcp__salesforce__query` before execution, and `gemini_role.environment()` passes only minimal non-credential vars (`HOME`, `USER`, `LOGNAME`, `LANG`, `TMPDIR`, `TERM`, `PATH`).
  - **Claude**: `claude_role.session()` enforces `--tools "" --strict-mcp-config --mcp-config={"mcpServers":{}} --no-chrome --setting-sources=` with `ENABLE_CLAUDEAI_MCP_SERVERS=false`, verified zero-inference by `harness-work role verify-claude`.
  - **Codex**: `codex_config.mcp_flags` disables every configured MCP server (`mcp_servers.<name>.enabled=false`) and `--disable apps --disable plugins` on automated launches.

## 5. What could not be verified live today

1. **Live Codex canary & Codex-in-the-loop sandbox handoff**: Blocked by ChatGPT usage limit until `Dec 11, 2026 10:15 AM` (and one-time Codex trust acceptance for the moved `~/Projects/` paths). Guard adapter behavior was verified locally via `harness-codex check` (`adapter: ok`).
2. **Full multi-turn `loop_smoke.py` live draft-PR handoff in `~/Projects/harness-sandbox`**: Deferred during this session because Codex is at its usage limit until Dec 11 and Gemini's 5-hour quota bucket was at `9.2%` remaining (`reset_time: 2026-12-09T07:39:32Z`). Worktree/draft-PR handoff and spillover paths are covered by the automated dispatch tests (`test_work_dispatch_gemini`, `test_work_dispatch_fallback`), and live end-to-end cross-family landing remains tracked separately under #668 once Codex resets.
