# Planning council pilot against a single-advisor baseline (#669)

**Status: Blind procedure validated; council not tested.** Ryan assessed both plans blind on 2026-12-08. Only one of the three council members ran, so this is not a test of the council and does not count against it (owner's ruling, section 7). Downstream rework is not observed. This is not a completed council pilot.

Prepared on December 8, 2026 (JST) for #669 under epic #647, on branch `t/669-pilot-council-planning-against`, fast-forwarded to main at `b0f532ccd6306a8c9144262ac93078de9811be19` ("Deliver bounded bundle evidence through the verified tool-free Codex launch (#699) (#738)"). Both arms ran the tools on `PATH`, the main checkout's `plugins/harness/bin/harness-gpt` and `harness-work` at that same commit (the `harness-gpt` file's SHA-256 `831fe937b7a6be5a10ade54f3c7d0f71adcc0b17d38a18a43fa0a26bf36807f1` is identical in the main checkout and this branch), with Codex CLI 0.174.0 and Claude Code 2.1.339 (accepted by the Claude role driver since #733). Raw outputs, receipts and the arm mapping file stay in the local pilot folder `~/.claude/harness/pilot-669/retry-1/`, beside the first attempt's files in `~/.claude/harness/pilot-669/` (mode 700, outside every repository and outside `TMPDIR`); nothing raw from either is committed.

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

One participant, Codex `gpt-6-astra`; nothing skipped. Presented as plan B. The run exited 0 with empty stderr, and its audit shows one consultation that executed no command.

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
| Output tokens | 1,098, of which 276 reasoning (`retry-1/baseline/audit.jsonl`, `turn.completed` usage) |
| Output | 4,167 bytes on stdout, including the provider header line, SHA-256 `a0c1b2fc1ed68193511ad417cb7d9e69598d50b705e12dba7604f249e316863b`; plan B is this output without the header line (section 5) |
| Start, end, latency | 10:15:29–10:16:17 UTC, 47.814 s for the whole command (`retry-1/baseline/attempt-audit/receipt.json`) |
| Cost | Unknown: subscription route, no per-run price. Not zero |

## 4. Arm 2: council

One participant, Claude Fable, of the three approved members. Codex and Gemini were named and skipped by the council's own start, with the reasons below. Presented as plan A.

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
| Output tokens | 8,655, of which 6,358 thinking (`retry-1/council/council.stdout.json`, `usage.claude`) |
| Output | The Claude member's answer, 6,339 bytes, SHA-256 `f9f55907291a1a9bb856e84b1dcc0d341e995627399a7fa4d343ef0527f0cf8c`; plan A is this answer (section 5) |
| Start, end, latency | The `council` command ran 10:16:23–10:17:48 UTC, 84.538 s (`retry-1/council/council.timing.json`); the council's own timing is 84.397 s, the Claude member's latency 79.385 s, and its researcher run 10:16:29–10:17:48 UTC. Discovery (0.258 s) and release (0.069 s) are separate commands with their own timing files, not included in the 84.538 s |
| Cost | Unknown: subscription route, no per-run price. Not zero |

Each arm's instructions are its own tool's public prompt and differ by arm. Anything a plan cites from its instructions is not packet evidence.

## 5. Blind presentation

`retry-1/blind.py` removed only the baseline's provider header line ("GPT-6 Astra · new project · 0 files available, 0 excluded"), stripped surrounding whitespace from each output and ended it with one newline, assigned the labels A and B with `secrets.randbelow(2)`, and sealed the salt (16 random bytes, hex) and the mapping in a mode-600 file in the local pilot folder, created at 10:18:11 UTC. The commitment, published with the plans before the mapping was revealed, is SHA-256 of the salt's 32 hex characters followed by the canonical mapping JSON (`json.dumps(mapping, sort_keys=True, separators=(",", ":"))`):

`d670bf8e5448da8db907c9fca591f431ad945fc8ba59d178f14c380eb0d1a69c`

| Plan | Size | SHA-256 |
| --- | --- | --- |
| A | 6,340 bytes | `a7ed35b5a34b238ee2a5fd91bcc77cd2f3f462c2703e37e16c6d5956951c65ed` |
| B | 4,106 bytes | `1543145fccaf780d9aeab5a4fcbf279b008aa70469f1d3332b92c5e1d51700c3` |

Both plans were posted verbatim on the ticket at 2026-12-08 10:19:46 UTC ([comment](https://github.com/rjeskuri/Harness/issues/669#issuecomment-7513797219)), with the commitment. The questions followed in a separate **Needs your input** comment, because needs-input evidence keeps only 60 lines and the plans do not fit in it. They asked, for each plan:

- material omissions: missing or wrong things that would make the command wrong or cause rework;
- useful findings: things he would act on;

then which plan he would build from (A, B, a merge, or neither) and the tradeoffs that decide it, and whether the command should be built at all, which is the only way downstream rework can be observed. Stylistic preferences are recorded apart from material findings.

Ryan was blind to the mapping when he assessed the plans; his first message gives his preference and asks which plan was which. The orchestrating session knew the mapping, since it handled the outputs, so the blinding covered the assessor only. The plans' own wording or length may still have hinted at their arm; no plan text was changed to hide that. Values that would link a plan to an arm (each arm's output size and digest, output tokens, latency, start and end times) stayed in the local receipts while this document was on the public draft pull request before his answer; they are unsealed in sections 3, 4 and 7 now that he has answered.

The mapping was revealed to him in the session after he gave his preference: **A = council arm** (Claude Fable), **B = baseline** (Codex `gpt-6-astra`). Opening the commitment: the salt is `763a6e50fe2a17ce1989c2b915fe499e`, the canonical mapping is `{"A":"council","B":"baseline"}`, and SHA-256 of the salt followed by the mapping recomputes to `d670bf8e5448da8db907c9fca591f431ad945fc8ba59d178f14c380eb0d1a69c`, the value published with the plans. The sealed file's source digests match each arm's raw output (sections 3 and 4).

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
| 2026-12-08 10:26:00 | Request for the blind assessment (questions in section 5) | This session, `harness-board needs-input` ([comment](https://github.com/rjeskuri/Harness/issues/669#issuecomment-7513956499)) |
| 2026-12-08, by 10:49 | Assessment, before the reveal: prefers plan B, gives his reasons, asks which plan was which | Interactive work session; exact time not recorded |
| 2026-12-08, by 10:49 | Mapping revealed to him; his ruling that this was not a true council test and does not count against the council idea, only that the blind study worked | Interactive work session |
| 2026-12-08 10:49:47 | Both of his messages relayed verbatim, with the mapping and the unsealed values | Ticket [comment](https://github.com/rjeskuri/Harness/issues/669#issuecomment-7514547234) |

Eleven interactions in all. The pilot needed two owner answers, the approval and the blind assessment, and both were given. His latency: his answer reached the session by 10:49 UTC, within about 23 minutes of the question at 10:26:00 UTC and about 29 minutes after the plans were posted at 10:19:46 UTC. Both are upper bounds, because the exact time of his chat message was not recorded.

## 7. Results

Ryan's answer, verbatim, given in the interactive work session between the question (10:26:00 UTC) and 10:49 UTC on 2026-12-08, and relayed verbatim to the ticket at 10:49:47 UTC ([comment](https://github.com/rjeskuri/Harness/issues/669#issuecomment-7514547234)):

1. Before the mapping was revealed:
   > Plan B got the point quicker and was easier to understand the overall changes needs. A was organized a little bit better, but I would go with B as the better option, which was it?
2. After the mapping was revealed:
   > I mean this was not a true test, the council should have 3 agents from the different companies compare.  Don't mark this against the council idea, only that the blind study worked

His second message is his ruling on how this pilot reads, and this report follows it: the result is not evidence against the council idea.

What the pilot shows: the blind study procedure worked. The inputs were fixed and digested before either arm ran; the arms ran isolated, each with only the packet; the labels were assigned at random; the mapping was sealed under a salted commitment published with the plans, and the commitment was opened and verified (section 5); the values that would link a plan to an arm were held back from the public pull request until he answered; and he assessed both plans blind and gave his preference before the reveal.

What it does not show: anything about the council. Only one of the three companies' agents ran in the council arm (Claude Fable; Codex and Gemini were skipped, section 4), so the comparison was one advisor against another, not a council against a single advisor. His preference is between these two specific plans.

| Category | Baseline (plan B) | Council arm, one member (plan A) | Status |
| --- | --- | --- | --- |
| Material omissions or findings | None named by the owner | None named by the owner | Assessed blind, 2026-12-08 |
| Useful findings | None named specifically | None named specifically | Assessed blind, 2026-12-08 |
| Clarity and readability (his stated reasons) | "got the point quicker", "easier to understand the overall changes" | "organized a little bit better" | Stylistic, not material |
| Preference between these two plans | Preferred | Not preferred | One council member of three ran: not a test of the council (owner's ruling) |
| Actual downstream rework | Not observed | Not observed | The command has not been built, and the owner did not ask for it |
| Speculative benefits | — | — | None counted as a result |

Measurements:

| Measure | Baseline (plan B) | Council arm (plan A) |
| --- | --- | --- |
| Participants | 1 (Codex `gpt-6-astra`) | 1 of 3 (Claude Fable; Codex and Gemini skipped) |
| Input usage | 13,833 tokens (9,472 cached) | 2 + 4,773 cache creation + 649 cache read |
| Output tokens | 1,098 (276 reasoning) | 8,655 (6,358 thinking) |
| Output size | 4,167 bytes as produced (with the header line); 4,106 as presented | 6,339 bytes as produced; 6,340 as presented |
| Start–end (UTC) | 10:15:29–10:16:17 | 10:16:23–10:17:48 (`council` command) |
| Latency | 47.814 s, whole command | 84.538 s, `council` command (Claude member 79.385 s); discovery 0.258 s and release 0.069 s besides |
| Cost | Unknown | Unknown |

The token figures are not comparable across arms: the tokenizers differ, each input count includes its own tool's fixed instructions, which differ by arm, and the reasoning effort differs (high for Astra, xhigh for Fable). The latency compares one provider's call with another's, not a single advisor with a council.

## 8. Owner preference and tradeoffs

Ryan prefers plan B, the baseline, between these two plans. The tradeoff he names: B got to the point quicker and made the overall changes easier to understand; A was organized a little better. Both are clarity and readability judgments; he named no material omission or finding in either plan. His ruling after the reveal: this was not a true test of the council, which should compare three agents from different companies, and it does not count against the council idea; it shows only that the blind study worked.

Factual tradeoffs between the two arms as run:

- The baseline is one command to one provider, ready whenever Codex is logged in. The council is three commands (discover, council, release), and each member must pass its own readiness. On this day two of the three approved members could not run: Codex needs a hand-written verified tool-free launch record that does not exist yet, and Gemini's planning capability is unverified.
- Each arm sent the packet to one provider here (OpenAI for the baseline, Anthropic for the council). A full three-member council would send it to up to three.
- The council run needed no owner answer beyond the shared approval. Adding Codex to it needs an owner action (the verification record), which was not taken.
- The baseline answered in 47.8 s with 4,167 bytes and 1,098 output tokens; the one-member council round took 84.5 s for 6,339 bytes and 8,655 output tokens, 6,358 of them thinking. The plan he preferred was also the shorter one and the faster to produce. Cost is unknown for both.

## 9. Defaults

Nothing was changed. `HARNESS_PLAN_COUNCIL` stays unset: not in the environment, not in this repository's `.claude/settings.json`, not in `~/.claude/settings.json`; `docs/design.md` gives its default as "unset (no council: one Astra consultation when GPT allows)". No setting, size, risk or escalation enables the council or additional rounds. The pilot ran one round, no cross-examination and no followup. No code, setting, hook or default changed on this branch; this document is its only change on top of main.

## 10. Limitations

- The council arm had one participant of the three approved, Claude Fable. Codex refused (no verified tool-free launch record) and Gemini is unverified. It is a single advisor in the council's format: no cross-examination was possible, and nothing about deliberation across models can be concluded. By the owner's ruling it is not a test of the council and does not count against it.
- Arm and model are confounded: Astra against Fable, each with its own tool's instructions.
- One brief and one sample per arm (n = 1). No statistical claim.
- Both arms saw only three lines. Every source category a real "why is it waiting" command needs (board, code, run records and the rest) was missing in both, equally.
- The blinding covered the assessor only and is imperfect: wording and length may hint at the arm.
- His reasons were about clarity and readability, and he named no material omission or useful finding in either plan, so the pilot says nothing about material plan quality.
- The plan he preferred was also the shorter one (4,167 against 6,339 bytes as produced; 4,106 against 6,340 as presented). Length, clarity and arm are not separated.
- Same-day window: met. The plans were posted at 19:19 JST on 2026-12-08 and he answered by 19:49 JST the same day.
- Downstream rework is observable only if the command is built. Until then it is "not observed", never "none".
- Cost is unknown for both arms (subscription routes, no per-run price), never zero.

## 11. Rulings

- Ruling: The council's Codex member is recorded unavailable. #699 has landed, so it now runs only on the verified tool-free launch. It was named in `--members` so that the council's own start records its refusal, which happens before any executable runs. This session did not write `~/.claude/harness/codex/toolfree.json`, because an entry is a confinement attestation that `docs/design.md` says goes in by hand after a live signed-in capture passes `classify`, and it is not this pilot's to self-certify. The owner's 2026-12-08 comment allows recording that member unavailable.
- Ruling: The baseline runs through `harness-gpt architect` from an empty non-Git directory, as the owner's 2026-12-08 comment directs. This path's Codex permission profile (`:minimal` and `:workspace_roots` read, network off) is not a verified confinement (#699's tool-free launch covers bundle roles only), so the baseline's boundary rests on an empty workspace plus an audit of what it actually executed.
- Ruling: Gemini is named in `--members` only so the council's own readiness check records its skip; `harness-work provider-status gemini --purpose planning` says not ready ("Gemini planning capability is unverified"), so it receives no prompt.
- Ruling: The retry reruns both arms. The first attempt's baseline had already run when the park note (02:29:32 UTC) decided that a retry reruns both arms, but that decision came before any of the retry's outputs existed, so no choice between baseline samples was made after seeing the retry's. The first attempt's baseline output is kept locally and not presented.
- Ruling: Values that link a plan to an arm (each arm's output size, output digest, output tokens, latency, start and end times) stayed sealed in the local receipts until Ryan's assessment, because the draft pull request is public and they would have unblinded it. This update unseals them after his answer.
- Ruling: The plans were posted as their own ticket comment, because needs-input evidence keeps only 60 lines.
- Ruling: Ryan's answer came in the interactive work session, not as a reply on the ticket. It is relayed verbatim to the ticket (comment 7514547234, 10:49:47 UTC) and recorded here as his assessment, with his second message as his ruling on how the result reads.
- Ruling: The commitment's salt is published in section 5, because opening the commitment needs it and it carries nothing but randomness; the sealed file itself stays local.

## 12. What remains

- #743, "Rerun the council pilot with all three providers": `status:proposed` under epic #647, blocked by #739, which verifies the signed-in tool-free Codex launch. A true council test needs the Codex and Gemini members as well.
- Gemini planning verification, which #743 also needs: no ticket exists yet.
- Downstream rework, observable only if the command is ever built.

Nothing else is pending for this pilot.
