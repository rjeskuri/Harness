# Planning council pilot against a single-advisor baseline (#669)

**Status: Pending owner assessment — not a completed pilot.** Ryan's blind assessment and the observation of downstream rework are both pending. No result below is claimed before he answers.

Prepared on December 8, 2026 (JST) for #669 under epic #647, on branch `t/669-pilot-council-planning-against`, fast-forwarded to main at `b0f532ccd6306a8c9144262ac93078de9811be19` ("Deliver bounded bundle evidence through the verified tool-free Codex launch (#699) (#738)"). Both arms ran the tools on `PATH`, the main checkout's `plugins/harness/bin/harness-gpt` and `harness-work` at that same commit (the `harness-gpt` file's SHA-256 `831fe937b7a6be5a10ade54f3c7d0f71adcc0b17d38a18a43fa0a26bf36807f1` is identical in the main checkout and this branch), with Codex CLI 0.174.0 and Claude Code 2.1.339 (accepted by the Claude role driver since #733). Raw outputs, receipts and the sealed arm mapping stay in the local pilot folder `~/.claude/harness/pilot-669/retry-1/`, beside the first attempt's files in `~/.claude/harness/pilot-669/` (mode 700, outside every repository and outside `TMPDIR`); nothing raw from either is committed.

This is the second attempt. The first, on 2026-12-08 at 02:28 UTC with the tools at `faf5466`, ran the baseline (exit 0) but the council had no verified member: Claude refused on the 2.1.337 version pin before any prompt, Codex was not named (waiting for #699) and Gemini was unverified. It was parked at 02:29:32 UTC with follow-up #733, and the park note said a retry reruns both arms the same day. #733 (Claude Code 2.1.339 for the Claude bundle driver, `6354f0a`, 05:51 UTC) and #699 (the tool-free Codex bundle launch, `b0f532c`, 07:14 UTC) landed afterwards. The ticket went back to `status:ready` at 10:12:35 UTC and this run started at 10:12:48 UTC; both arms ran within 10:15:29–10:17:48 UTC. Between `faf5466` and `b0f532c`, `harness-gpt` changed only the council followup (its Codex followup was removed); the architect prompt and `COUNCIL_BRIEF` are unchanged, and both prompt digests below were recomputed at `b0f532c` and match. The first attempt's baseline output stays in `~/.claude/harness/pilot-669/baseline/`, was never shown to anyone, and is superseded, not presented.

## 1. Approval and consent scope

The coordinating session recorded Ryan's approval on the ticket on 2026-12-07 (comment of 12:31 UTC), then fixed and narrowed the input in two comments (13:20 and 23:56 UTC) and set the Codex boundary condition on 2026-12-08 (01:26 UTC). The retry ran under the same approval and scope; nothing in it was widened.

| | In scope | Out of scope |
| --- | --- | --- |
| Brief | One: "Plan a read-only command that explains why a Harness ticket is waiting." | Any other brief |
| Evidence | Only public excerpts of revision `d8cf585fdc456d266774ce7d122ce5100d92cb80`: `README.md` line 139, `docs/design.md` lines 544 and 595 | Private files; the earlier `62a2ef55…` packet, rejected by offline discovery because its settings excerpts referred to private paths |
| Providers | The existing Codex single-advisor baseline (`harness-gpt architect`); a subscription-only council with Claude Fable, Codex/Astra, and Gemini when verified | Any paid API key fallback |
| Condition | Stop any arm whose approved input scope or subscription route cannot be established; never broaden one arm's access to compensate for another's exclusions; if Codex cannot be confined to the approved inputs, record that member unavailable or wait for #699 | Model voting on owner decisions |
| Window | Same-day assessment window; present both plans to Ryan and record his actual assessment and observed rework | |

## 2. Inputs common to both arms

| Item | Value |
| --- | --- |
| Revision | `d8cf585fdc456d266774ce7d122ce5100d92cb80` (2026-12-07 20:55 JST, "Validate primary review evidence across provider families (#657) (#718)") |
| Packet | `669-public-input.md`, 1,855 bytes, ASCII only, SHA-256 `07ea9913cc468b2cfdad7ee13f8eee33a66a35b73437e68c7e447744b223a05e`; re-verified before each arm of the retry |
| Packet content | The brief, the revision line, then three lines verbatim at that revision: `README.md:139` (dispatch memory-pressure hold), `docs/design.md:544` (`ready` ordering and `blocked_by`), `docs/design.md:595` (dispatch reservation, #552). Each line was checked byte for byte against `git show d8cf585:<path>` |
| Source catalog (council discovery) | `669-sources.json`, `{"paths": [], "evidence": [], "required": [], "relationships": []}`, SHA-256 `6b41b79e546b405f24e1cb699288c2254d979dfe590c2e2b5e53244b35be8cba`, the approved empty catalog |
| Credential variables | `OPENAI_API_KEY`, `CODEX_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY` checked unset (presence only) before each arm; the run scripts stop otherwise |
| Run scripts | `retry-1/run_baseline.py` and `retry-1/run_council.py`, copies of the first attempt's scripts with only the output folder, the audit-shim location and the council member list changed; `retry-1/blind.py` for the blind presentation |

Neither arm received a source file. Missing source coverage is the same in both: everything outside the three lines, including the board, ticket and run records a "why is it waiting" command would read.

Readiness at 10:13 UTC (`harness-work provider-status <provider> --purpose planning`):

| Provider | Status |
| --- | --- |
| claude | Ready: "Claude logged in (claude.ai)"; subscription budget not exhausted |
| codex | Ready for planning: "Logged in using ChatGPT"; consent "project data may go to Codex (HARNESS_CODEX_DATA=allow or no sensitive-data marker)"; codex budget not exhausted. This covers the architect consultation; a Codex council member also needs the verified tool-free launch record (section 4) |
| gemini | Not ready: "Gemini planning capability is unverified. The installed harness-gemini readiness check is unavailable" (consent and availability true) |

## 3. Arm 1: baseline (single advisor)

One participant, Codex `gpt-6-astra`; nothing skipped. The run exited 0 with empty stderr, and its audit shows one consultation that executed no command.

| Item | Value |
| --- | --- |
| Tool and command | `harness-gpt architect --repo <empty-dir> --brief-stdin < 669-public-input.md`, run from that directory; no `--terminal`, no `--attach` |
| Input directory | A new empty `mktemp -d` directory, `/private/tmp/harness-669-baseline-repo.CieTn2`, outside any Git work tree (`git rev-parse --show-toplevel` exit 128; `GIT_DIR` and `GIT_WORK_TREE` unset), so `run()` takes `head = None` and supplies no source file; still empty afterwards |
| Audit | Through the shim `retry-1/codex-audit/codex`, which adds `--json` after `exec`, logs Codex's event stream and otherwise execs the real `/opt/homebrew/bin/codex`. Events: 1 `thread.started`, 1 `turn.started`, 2 `agent_message` items, 1 `turn.completed`, 0 command executions |
| Provider and model requested | Codex CLI 0.174.0, `gpt-6-astra`, reasoning effort high, `--ephemeral` |
| Route | ChatGPT login (subscription); no API key variable set |
| Prompt actually sent (reconstructed from `run()` at `b0f532c`) | 2,278 bytes, SHA-256 `95bbd643eb92ab6772775737c189769844c080cfaae2e2c6b46e9d6f83561e18`: `PROMPTS["architect"]`, the fixed evidence boilerplate and `Revision: new project. 0 source files available; 0 excluded.` (423 bytes), then the packet, which is its suffix byte for byte |
| Sent to | OpenAI: the 2,278-byte prompt, with the packet as its only evidence |
| Input usage | 13,833 input tokens, 9,472 of them cached |
| Output tokens, output size and digest, latency, start and end | Measured; kept in the local receipts and sealed until the mapping is revealed (section 5) |
| Cost | Unknown: subscription route, no per-run price. Not zero |

## 4. Arm 2: council

One participant, Claude Fable, of the three approved members. Codex and Gemini were named and skipped by the council's own start, with the reasons below.

| Item | Value |
| --- | --- |
| Tools and commands | `harness-gpt discover --repo <worktree> --head d8cf585… --brief-stdin --sources-file 669-sources.json --json < 669-public-input.md`; then `harness-gpt council --bundle <bundle> --members claude,codex,gemini --repo <worktree> --json`; then `harness-gpt release --bundle <bundle> --json` |
| Discovery | Exit 0 in 0.258 s. Checks all true: head, `brief_sha256` equal to the packet digest, the bundle's `brief.txt` digest, no files, no evidence, no `source/`. The manifest lists all eight categories (board, code, decision, design, epic, generated_consumer, schema, template) as missing, "no source identified for this category"; nothing excluded |
| Council run | Exit 0, run `council-519cd432f516478f`, head `d8cf585…`, nothing omitted |
| Input digests | `brief_sha256` `fff1da83cf66a5ecee918363dd7d518947b6338af0db4149fef6724919b5b58d` (2,502 bytes: the 647-byte `COUNCIL_BRIEF`, then the packet; recomputed at `b0f532c` and matching); `manifest_sha256` `1e80027d2a8ba077cac053c79ab3ad4aeef232cdea60dec2876a3086519b2a5b`; `evidence_sha256` `4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945` |
| Claude member (participated) | Model `fable`, observed `claude-fable-5-2`; effort xhigh, observed xhigh; sandbox read-only; researcher run `20261208T101629Z-project-researcher-24d8931145e54406`, outcome ok. Its role record carries the same brief, manifest and evidence digests as the council's. `harness-work role start` starts the run's supervisor with only `HOME`, `TZ`, `HARNESS_NOW` and `CODEX_HOME` from the caller's environment, so no API key variable reaches it |
| Codex member (skipped) | "Codex bundle roles start only on the verified tool-free launch, and /Users/ryaneskuri/.claude/harness/codex/toolfree.json records none. Nothing in Harness writes it: a live signed-in `toolfree` capture that classify passes (docs/research/codex-driver.md 2r) must verify this executable first". Per `docs/design.md` (Supervised role runs, "Verified launch") this check comes before the executable runs at all, so no packet reached OpenAI through the council |
| Gemini member (skipped) | "Gemini planning capability is unverified. The installed harness-gemini readiness check is unavailable" |
| Release | `harness-gpt release`: exit 0, `{"released": true}` |
| Cross-examination, followup | None: one participant, nothing to cross-examine; a followup only on the owner's request |
| Sent to | Anthropic: the 2,502-byte council brief (header and packet) as the researcher run's brief, with the rendered public researcher role (`plugins/harness/agents/researcher.md`) as its instructions. No source file |
| Input usage | `input_tokens` 2, `cache_creation_input_tokens` 4,773, `cache_read_input_tokens` 649; web search 0, web fetch 0 |
| Output tokens, output size and digest, latency, start and end | Measured; kept in the local receipts and sealed until the mapping is revealed (section 5) |
| Cost | Unknown: subscription route, no per-run price. Not zero |

Each arm's instructions are its own tool's public prompt and differ by arm. Anything a plan cites from its instructions is not packet evidence.

## 5. Blind presentation

`retry-1/blind.py` removed only the baseline's provider header line ("GPT-6 Astra · new project · 0 files available, 0 excluded"), stripped surrounding whitespace from each output and ended it with one newline, assigned the labels A and B with `secrets.randbelow(2)`, and sealed the salt (16 random bytes, hex) and the mapping in a mode-600 file in the local pilot folder. The commitment, published before the mapping is revealed, is SHA-256 of the salt's 32 hex characters followed by the canonical mapping JSON (`json.dumps(mapping, sort_keys=True, separators=(",", ":"))`):

`d670bf8e5448da8db907c9fca591f431ad945fc8ba59d178f14c380eb0d1a69c`

| Plan | Size | SHA-256 |
| --- | --- | --- |
| A | 6,340 bytes | `a7ed35b5a34b238ee2a5fd91bcc77cd2f3f462c2703e37e16c6d5956951c65ed` |
| B | 4,106 bytes | `1543145fccaf780d9aeab5a4fcbf279b008aa70469f1d3332b92c5e1d51700c3` |

Both plans were posted verbatim on the ticket at 2026-12-08 10:19:46 UTC ([comment](https://github.com/rjeskuri/Harness/issues/669#issuecomment-7513797219)), with the commitment. The questions follow in a separate **Needs your input** comment, because needs-input evidence keeps only 60 lines and the plans do not fit in it. They ask, for each plan:

- material omissions: missing or wrong things that would make the command wrong or cause rework;
- useful findings: things he would act on;

then which plan he would build from (A, B, a merge, or neither) and the tradeoffs that decide it, and whether the command should be built at all, which is the only way downstream rework can be observed. Stylistic preferences are recorded apart from material findings.

Ryan is blind to the mapping. The orchestrating session knows it, since it handled the outputs, so the blinding covers the assessor only. The plans' own wording or length may still hint at their arm; no plan text was changed to hide that. Values that would link a plan to an arm (each arm's output size and digest, output tokens, latency, start and end times) stay in the local receipts until the mapping is revealed, because this document goes to a public pull request before Ryan answers.

## 6. Owner interactions

| When (UTC) | Interaction | Recorded by |
| --- | --- | --- |
| 2026-12-07 12:31 | Approval of brief, evidence, providers, window | Coordinating session, ticket comment |
| 2026-12-07 13:20 | Fixed input `62a2ef55…`, full revision, empty-directory baseline | Coordinating session, ticket comment |
| 2026-12-07 23:56 | Narrower public packet `07ea9913…` after the private-path rejection | Coordinating session, ticket comment |
| 2026-12-08 01:26 | Codex council member: confine to the approved inputs, or record unavailable, or wait for #699 | Coordinating session, ticket comment |
| 2026-12-08 02:29:32 | Park notification for the first attempt, follow-up #733; no answer required | `harness-board park` (`status:blocked` label; park comment 02:29:38) |
| 2026-12-08 10:12:35 | Ticket set back to `status:ready` | Ticket label event, actor `rjeskuri`; whether by Ryan's own hand or a coordinating session is not recorded |
| 2026-12-08 10:19:46 | Blind plans posted | This session, ticket comment |
| Immediately after this commit; see the ticket | Request for the blind assessment (questions in section 5) | This session, `harness-board needs-input` |

Owner answers the pilot needs so far: two. The approval was given; the assessment is pending. The owner's latency, from the plans comment to his answer, is measured when he answers.

## 7. Results

| Category | Baseline | Council | Status |
| --- | --- | --- | --- |
| Material omissions or findings | — | — | Pending owner assessment |
| Useful findings | — | — | Pending owner assessment |
| Actual downstream rework | — | — | Pending observation; no plan from this pilot has been implemented |
| Speculative benefits, stylistic preferences | — | — | Kept separate; none counted as a result |

Measurements:

| Measure | Baseline | Council |
| --- | --- | --- |
| Participants | 1 (Codex `gpt-6-astra`) | 1 of 3 (Claude Fable; Codex and Gemini skipped) |
| Input usage | 13,833 tokens (9,472 cached) | 2 + 4,773 cache creation + 649 cache read |
| Output tokens, latency | Measured, sealed | Measured, sealed |
| Cost | Unknown | Unknown |

The input figures are not comparable across arms: the tokenizers differ, and each count includes its own tool's fixed instructions, which differ by arm.

## 8. Owner preference and tradeoffs

Pending: Ryan's preference and the tradeoffs he names come with his assessment.

Known before his answer, independent of which plan he prefers:

- The baseline is one command to one provider, ready whenever Codex is logged in. The council is three commands (discover, council, release), and each member must pass its own readiness. On this day two of the three approved members could not run: Codex needs a hand-written verified tool-free launch record that does not exist yet, and Gemini's planning capability is unverified.
- Each arm sent the packet to one provider here (OpenAI for the baseline, Anthropic for the council). A full three-member council would send it to up to three.
- The council run needed no owner answer beyond the shared approval. Adding Codex to it needs an owner action (the verification record), which was not taken.
- Latency is measured for both arms and sealed until the mapping is revealed; cost is unknown for both.

## 9. Defaults

Nothing was changed. `HARNESS_PLAN_COUNCIL` stays unset: not in the environment, not in this repository's `.claude/settings.json`, not in `~/.claude/settings.json`; `docs/design.md` gives its default as "unset (no council: one Astra consultation when GPT allows)". No setting, size, risk or escalation enables the council or additional rounds. The pilot ran one round, no cross-examination and no followup. No code, setting, hook or default changed on this branch; this document is its only change on top of main.

## 10. Limitations

- The council arm had one participant of the three approved, Claude Fable. Codex refused (no verified tool-free launch record) and Gemini is unverified. It is a single advisor in the council's format: no cross-examination was possible, and nothing about deliberation across models can be concluded.
- Arm and model are confounded: Astra against Fable, each with its own tool's instructions.
- One brief and one sample per arm (n = 1). No statistical claim.
- Both arms saw only three lines. Every source category a real "why is it waiting" command needs (board, code, run records and the rest) was missing in both, equally.
- The blinding covers the assessor only and is imperfect: wording and length may hint at the arm.
- Same-day window: the plans were posted at 19:19 JST on 2026-12-08. Whether the assessment lands the same day depends on Ryan's answer and will be recorded as it happens.
- Downstream rework is observable only if the command is built. Until then it is "not observed", never "none".
- Cost is unknown for both arms (subscription routes, no per-run price), never zero.

## 11. Rulings

- Ruling: The council's Codex member is recorded unavailable. #699 has landed, so it now runs only on the verified tool-free launch. It was named in `--members` so that the council's own start records its refusal, which happens before any executable runs. This session did not write `~/.claude/harness/codex/toolfree.json`, because an entry is a confinement attestation that `docs/design.md` says goes in by hand after a live signed-in capture passes `classify`, and it is not this pilot's to self-certify. The owner's 2026-12-08 comment allows recording that member unavailable.
- Ruling: The baseline runs through `harness-gpt architect` from an empty non-Git directory, as the owner's 2026-12-08 comment directs. This path's Codex permission profile (`:minimal` and `:workspace_roots` read, network off) is not a verified confinement (#699's tool-free launch covers bundle roles only), so the baseline's boundary rests on an empty workspace plus an audit of what it actually executed.
- Ruling: Gemini is named in `--members` only so the council's own readiness check records its skip; `harness-work provider-status gemini --purpose planning` says not ready ("Gemini planning capability is unverified"), so it receives no prompt.
- Ruling: The retry reruns both arms. The first attempt's baseline output is kept locally and not presented; the park note committed to that before any output was seen, so no choice between baseline samples was made.
- Ruling: Values that link a plan to an arm (each arm's output size, output digest, output tokens, latency, start and end times) stay sealed in the local receipts until Ryan's assessment, because the draft pull request is public and they would unblind it.
- Ruling: The plans were posted as their own ticket comment, because needs-input evidence keeps only 60 lines.

## 12. What the next update fills in

- Ryan's answer, and his latency from the plans comment.
- The unsealed mapping, checked against the commitment `d670bf8e…`.
- The sealed per-arm values: output size and digest, output tokens, latency, start and end times.
- The results table in section 7.
- His preference and the tradeoffs he names (section 8).
- Downstream rework, if and when the command is built.
