Under Antigravity (Gemini) this binding replaces the skill's Claude-specific mechanics (AskUserQuestion, Explore and planner agents); where the skill text below says otherwise, this binding wins.

- **Interview** (step 2): use `ask_question` or ask directly in chat and wait for the user's reply.
- **Read** (step 1) the codebase directly with file/search tools.
- **Advise** (step 3): check `HARNESS_PLAN_COUNCIL` from the environment or `.claude/settings.local.json` / `.claude/settings.json`; `--council` still wins.
- **Decompose** (step 4): run the planner role (`harness-work role start planner --brief-file <file>`, then `harness-work role wait <id>`) and create the proposed issues from its JSON output as written in step 5.
