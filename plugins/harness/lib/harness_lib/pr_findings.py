"""Review findings triage, GPT check, dismissal refresh, notes, and `harness-pr open` (#787)."""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

from harness_lib.bugs import sync_ticket
from harness_lib.pr_core import *
from harness_lib.pr_gates import *
from harness_lib.pr_review import *
from harness_lib.reviews import first_sentence, shortened

def touched_files(path, base):
    """The files the branch at `path` changed since `base`."""
    return set(nul_fields(git_ok(path, "diff", "--name-only", "-z", base, "HEAD")))


def split_findings(findings, touched):
    """(blocking, low, outside): high and medium on a touched file, low on one, anything on another path."""
    blocking, low, outside = [], [], []
    for f in findings:
        if f["path"] not in touched:
            outside.append(f)
        else:
            (low if f["severity"] == "low" else blocking).append(f)
    return blocking, low, outside


def ruling_lines(text):
    """The `Ruling:` lines of a rulings file (optionally bulleted with `- `), in order."""
    return [m.group(1).rstrip() for m in RULING_LINE.finditer(text or "")]


def notes_line(f, outside):
    """One notes bullet; the body on one line, so no heading can start a line of it."""
    line = f"- {where(f)} [{f.get('severity')}] {one_line(f.get('body') or '')}"
    return f"{line} {OUTSIDE_NOTE}" if outside else line


def set_aside_line(f):
    """One `### Set aside` bullet (#534): a Sol candidate Opus set aside, or a prior blocker whose call by Sol it
    overrode, with Opus's reason."""
    if f.get("sol"):
        return (f"- {where(f)} [{f.get('severity')}] {one_line(f.get('body') or '')} (Sol: {f['sol']}; Opus: "
                f"{f.get('verdict')}, {one_line(f.get('why') or '')})")
    return f"- {where(f)} {one_line(f.get('body') or '')} (set aside: {one_line(f.get('why') or '')})"


def notes_text(rounds, rulings, tickets=()):
    """notes.md from every round and every ruling: Low findings, Out of scope, Dismissed, Set aside, Rulings, Primary
    review, each once and each left out when empty. An out-of-scope line whose finding was ticketed ends in ` -> #<n>`;
    a dismissed one ends in `(dismissed: <why>)`."""
    numbers = {tuple(t["key"]): t["number"] for t in tickets}
    low, out_of_scope, gone, aside = [], [], [], []
    for rnd in rounds:
        aside += [set_aside_line(f) for f in as_findings(rnd.get("set_aside"))]
        low += [notes_line(f, False) for f in as_findings(rnd.get("low"))]
        for f in as_findings(rnd.get("outside")):
            if f.get("severity") == "low":
                low.append(notes_line(f, True))
                continue
            n = numbers.get(tuple(finding_key(f)))
            out_of_scope.append(notes_line(f, True) + (f" -> #{n}" if n else ""))
        gone += [f"{notes_line(f, False)} (dismissed: {one_line(f.get('why') or '')})" for f in round_dismissed(rnd)]
    sections = [("Low findings", low), ("Out of scope", out_of_scope), ("Dismissed", gone), ("Set aside", aside),
                ("Rulings", [f"- {r}" for r in rulings]),
                ("Primary review", [primary_line(rnd) for rnd in rounds if isinstance(rnd.get("primary"), dict)])]
    parts = [f"### {name}\n" + "\n".join(dict.fromkeys(lines)) for name, lines in sections if lines]
    parts.extend(dict.fromkeys(f"GPT review: off ({rnd['gpt_off']})" for rnd in rounds if rnd.get("gpt_off")))
    if any(rnd.get("primary", {}).get("driver") == "codex" and not rnd["primary"].get("receipt_sha256")
           for rnd in rounds):    # the Codex checkout run of #566
        parts.append("The Codex primary review ran in a fresh process. Its configured pairing uses a different model "
                     "for coding (Sol) and review (Astra), from the same provider (OpenAI).\nSol check: not run (Codex driver)")
    return "\n\n".join(parts) + "\n" if parts else ""


def primary_line(rnd):
    """A notes line for a round's primary review (#657): its run, family and provider, the model it ran (unknown
    unless the run observed one; a round from before #657 recorded only the requested one), the requested model
    and effort, and whether it is proven independent of the builder's family."""
    p = rnd["primary"]
    requested = p.get("requested_model") if "requested_model" in p else p.get("model")
    actual = p.get("model") if "requested_model" in p else None
    effort = f", effort {one_line(str(p['effort']))}" if p.get("effort") else ""
    return (f"- Round {rnd.get('round')}: run {one_line(str(p.get('run')))}, "
            f"{one_line(str(p.get('family') or p.get('driver') or 'unknown family'))} "
            f"({one_line(str(p.get('provider') or 'unknown provider'))}), "
            f"model {one_line(str(actual)) if actual else 'unknown'} "
            f"(requested {one_line(str(requested)) if requested else 'unknown'}{effort}); "
            + ("independent of the builder's family" if p.get("independent") is True
               else "independence from the builder's family not established"))


def primary_label(primary):
    """The reviewer named in a primary review's counts line: the requested model via Codex for the checkout run of
    #566 (as before #657), else the observed model via its family, or the family with the model unknown."""
    if not primary.get("receipt_sha256"):
        return f"{primary['requested_model']} via Codex"
    family = str(primary["family"]).capitalize()
    model = re.sub(r"[()]", "", one_line(primary["model"])) if primary.get("model") else ""
    return f"{model} via {family}" if model else f"{family}, model unknown"


def round_text(number, rnd):
    lines = [f"#{number} review round {rnd.get('round')} at {rnd.get('at')}: "
             + ", ".join(f"{len(as_findings(rnd.get(k)))} {k}" for k in ("blocking", "low", "outside")),
             f"head {rnd.get('head')}, base {rnd.get('base')}"]
    for k in ("blocking", "low", "outside"):
        lines += [f"{k}: {where(f)} [{f.get('severity')}] {one_line(f.get('body') or '')}"
                  for f in as_findings(rnd.get(k))]
    return "\n".join(lines)


def as_findings(value):
    """The finding dicts of a recorded list."""
    return [f for f in value if isinstance(f, dict)] if isinstance(value, list) else []


def branch_pr(repo, number, head):
    """The number of the open PR for the worktree's branch, or None (with a warning) when there is none. Problem,
    before anything is recorded, when gh cannot tell or the PR's head is not the worktree's HEAD."""
    branch = current_branch(repo.root)
    if not branch:
        warn("harness-pr", f"no branch checked out in {repo.root}; nothing posted")
        return None
    data = gh_json(["pr", "list", "--head", branch, "--state", "open", "--json", "number,url,headRefOid"], repo.root)
    prs = [p for p in as_list(data) if isinstance(p.get("number"), int)]
    if not prs:
        warn("harness-pr", f"no open PR for {branch}; nothing posted (harness-pr open {number} first)")
        return None
    pr, sha = prs[0]["number"], str(prs[0].get("headRefOid") or "")
    if sha != head:
        raise Problem(f"PR #{pr} is at {sha[:7] or 'no known commit'}, the worktree at {head[:7]}; push first")
    return pr


def without_pattern(findings):
    """The findings as they may go to GitHub or GPT: without their `pattern` (#866)."""
    return [{name: value for name, value in f.items() if name != "pattern"} for f in findings]


def note_findings(repo, number):
    """Bring the ticket's review lines in bugs.md in step with its recorded rounds (#866). Whatever goes wrong there
    is one warning: the review is recorded and stands."""
    try:
        skipped = sync_ticket(repo.common_dir, number, load_rounds(repo.key, number))["skipped"]
    except Exception as err:
        warn("harness-pr", f"the findings of #{number} are not noted in bugs.md: {err}; "
                           "after the repair run harness-bugs sync")
        return
    if skipped:
        warn("harness-pr", f"not noted in bugs.md, for a secret-shaped value: {', '.join(skipped)}")


def ticket_title(f):
    """`<path>: <the body's first sentence>`, the sentence cut to at most 60 characters (at a word when it can)."""
    sentence = shortened(first_sentence(f.get("body") or "") or "(no body)", TITLE_SENTENCE)
    return f"{f.get('path') or '(no path)'}: {sentence}"


def ticket_body(f, pr, number):
    """An out-of-scope finding as a task in templates/ticket_task.md's headings; the finding quoted, so no line of
    it can start a heading."""
    sev = f.get("severity")
    quoted = "\n".join(f"> {line}".rstrip() for line in (f.get("body") or "(no body)").splitlines())
    return "\n".join([
        "## Request",
        f"A {sev} finding outside the files #{number} changed, found in the review of PR #{pr} for #{number}:",
        "", quoted, "",
        "## Outline",
        f"1. Confirm the finding at {where(f)}: reproduce the scenario it describes.",
        "2. Fix it, or close this ticket with the reason it does not hold.", "",
        "## Definition of done",
        "- [ ] The scenario the finding describes no longer fails.",
        "- [ ] The project's verify command passes.", "",
        "## Tests that must pass",
        "- A test that reproduces the scenario: red before the fix, green after.",
        "The existing suite stays green.", "",
        "## Context",
        f"- {where(f)}: where the review found it, severity {sev}.",
        f"- Found in the review of PR #{pr} for #{number}.", ""])


def create_ticket(repo, f, epic, pr, number):
    """One proposed bug ticket for an out-of-scope finding, under `epic` when there is one; its number, or None
    after a warning naming the finding. A ticket created whose linking failed still gives its number."""
    args = (["task", "create"] + (["--parent", str(epic)] if epic else [])
            + ["--proposed", "--type", "bug", "--size", "S", "--risk", "low", "--title", ticket_title(f),
               "--body-file", "-", "--json"])
    what = f"the out-of-scope finding at {where(f)}"
    try:
        done = board_run(repo, args, check=False, stdin=ticket_body(f, pr, number))
    except Problem as err:
        warn("harness-pr", f"no ticket for {what}: {err}")
        return None
    try:
        data = json.loads(done.stdout)
    except ValueError:
        data = None
    n = data.get("number") if isinstance(data, dict) else None
    n = n if isinstance(n, int) and not isinstance(n, bool) else None
    if done.returncode != 0:
        why = one_line(done.stderr) or f"exit {done.returncode}"
        warn("harness-pr", f"ticket #{n} for {what}: {why}" if n else f"no ticket for {what}: harness-board task "
                                                                       f"create failed: {why}")
    elif n is None:
        warn("harness-pr", f"no ticket for {what}: harness-board task create printed no ticket number")
    return n


def ticket_outside(repo, key, number, pr, held=()):
    """A ticket for each high or medium outside finding of any recorded round not ticketed yet (by path and body),
    so one whose create failed is tried again even when no later review repeats it; the new numbers. A finding whose
    key any round dismissed, or one of `held` (this call's dismissals' keys), gets none."""
    rounds = load_rounds(key, number)
    recorded = {tuple(t["key"]) for t in load_tickets(key, number)}
    recorded |= {tuple(finding_key(f)) for rnd in rounds for f in round_dismissed(rnd)}
    recorded |= {tuple(k) for k in held}
    wanted = []
    for f in (f for rnd in rounds for f in as_findings(rnd.get("outside"))):
        k = tuple(finding_key(f))
        if f.get("severity") in ("high", "medium") and k not in recorded:
            recorded.add(k)
            wanted.append(f)
    if not wanted:
        return []
    try:
        parent = show_ticket(repo, number).get("parent")
    except Problem as err:
        warn("harness-pr", f"no out-of-scope tickets this round: {err}")
        return []
    epic = parent.get("number") if isinstance(parent, dict) else None
    epic = epic if isinstance(epic, int) and not isinstance(epic, bool) else None
    made = []
    for f in wanted:
        n = create_ticket(repo, f, epic, pr, number)
        if n is not None:
            add_ticket(key, number, f, n)
            made.append(n)
    return made


def raised(rnd):
    """The findings a round's reviewers raised: its blocking, low and outside ones and the dismissed ones among them,
    not a prior blocker dismissed before Sol was sent it (`from` `prior`)."""
    return (as_findings(rnd.get("blocking")) + as_findings(rnd.get("low")) + as_findings(rnd.get("outside"))
            + [f for f in round_dismissed(rnd) if f.get("from") != "prior"])


def kept_snapshots(key, number, name):
    """The snapshots reviews/N/<name> keeps ([] when it holds none)."""
    older = read_json(os.path.join(reviews_dir(key, number), name))
    return older if isinstance(older, list) else []


def owner_dismissals(repo, number, pr, strict=False):
    """(dismissed, unmatched) as dismissals.resolve gives them (#517): the owner's `dismiss <path>:<line> <why>` and
    `dismiss <path> <why>` lines on ticket `number` and on PR `pr`, each resolved against the ticket's local rounds
    (each round's `at` with what it raised), the same-head rounds they replaced (replaced-snapshots.json) and
    github-snapshots.json, or, with no round recorded, the PR's harness reviews on GitHub, which that file keeps so
    a comment older than a rebuilt cache still resolves later. A failed read is one warning and dismisses nothing
    (Problem when `strict`); each request that dismisses nothing is one warning naming its selector, the reason and
    the comment's URL."""
    try:
        requests = read_dismissals(repo.root, [number], pr)
        if not requests:
            return [], []
        rounds = load_rounds(repo.key, number)
        kept = os.path.join(reviews_dir(repo.key, number), "github-snapshots.json")
        if rounds:
            snapshots = ([{"at": rnd.get("at"), "findings": raised(rnd)} for rnd in rounds]
                         + kept_snapshots(repo.key, number, "replaced-snapshots.json")
                         + kept_snapshots(repo.key, number, "github-snapshots.json"))
        else:
            snapshots = github_snapshots(repo.root, pr)
            write_json(kept, snapshots, prefix=".findings-")
    except Problem as err:
        if strict:
            raise Problem(f"PR #{pr}: cannot read the owner's dismissals ({err}); nothing refreshed") from None
        warn("harness-pr", f"PR #{pr}: cannot read the owner's dismissals ({err}); every finding counts")
        return [], []
    dismissed, unmatched = resolve_dismissals(requests, snapshots)
    for u in unmatched:
        warn("harness-pr", f"PR #{pr}: dismiss {u['selector']} on {u['source']} dismisses nothing: {u['reason']}"
                           + (f" ({u['url']})" if u.get("url") else ""))
    return dismissed, unmatched


def without_dismissed(splits, dismissed):
    """(kept, gone): each of the `splits` ({"blocking": [...], "low": [...], "outside": [...]}) without the findings
    a dismissal holds, and those findings, each with `from` (its split), `why` and `url`."""
    kept, gone = {}, []
    for name, found in splits.items():
        kept[name], dropped = apply_dismissals(found, dismissed)
        gone += [dict(f, **{"from": name}) for f in dropped]
    return kept, gone


def carried_dismissals(unresolved, origins, held):
    """Each dismissal of `held` whose key is an unresolved prior blocker's key before a rename carried it
    (`origins`, parallel to `unresolved`), again under the key the blocker carries now (#517), so a dismissal made
    at its old path holds it on a receipt replay too."""
    by_key = {tuple(d["key"]): d for d in held}
    out = []
    for f, origin in zip(unresolved, origins):
        d = by_key.get(tuple(origin)) if isinstance(origin, list) else None
        if d is not None and tuple(finding_key(f)) != tuple(origin):
            out.append(dict(d, key=list(finding_key(f))))
    return out


def flatten_brief(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for child in (value.values() if isinstance(value, dict) else value):
            yield from flatten_brief(child)


def omit_private(main):
    """HARNESS_GPT_OMIT_PRIVATE is 1 or true: the environment, else `env` in the main checkout's
    .claude/settings.json."""
    return (setting(OMIT_PRIVATE, settings_env(main, ("settings.json",))) or "").lower() in ("1", "true")


def gpt_brief(repo, number, ticket, rulings, review, prior_blockers):
    """Sol's brief, untrimmed: the ticket's binding sections and the owner's answers to every needs-input question
    on it, the supporting context (Context section, epic goal, the saved rulings then this call's, each once), what
    was left out, the review mode and the prior blockers. A failed read of the owner's login or the ticket's
    comments is a Problem; with HARNESS_GPT_OMIT_PRIVATE neither is read and the Context section is left out."""
    sections = ticket.get("sections") if isinstance(ticket.get("sections"), dict) else {}
    parent = ticket.get("parent") if isinstance(ticket.get("parent"), dict) else {}
    omitted, answers, ticket_context = [], [], sections.get("context") or ""
    if omit_private(repo.main):
        omitted = [f"context.ticket_context: left out ({OMIT_PRIVATE})",
                   f"binding.owner_answers: the owner's answers withheld by the project setting {OMIT_PRIVATE}"]
        ticket_context = ""
    else:
        try:
            login, comments = fetch_owner_comments(repo.root, [number])
        except Problem as err:
            raise Problem(f"cannot read the owner's answers on #{number}: {err}; GPT check incomplete") from None
        answers = answer_rounds(comments.get(number) or [], login)
    return {"binding": {"request": sections.get("request") or "", "outline": sections.get("outline") or "",
                        "definition_of_done": list(sections.get("definition_of_done") or []),
                        "tests": list(sections.get("tests") or []), "owner_answers": answers},
            "context": {"ticket_context": ticket_context, "epic_goal": parent.get("goal") or "",
                        "rulings": list(dict.fromkeys(load_rulings(repo.key, number) + rulings))},
            "omitted": omitted, "review": review, "prior_blockers": prior_blockers}


def secret_field(brief):
    """`<part>.<key>` of the first brief field holding a secret-shaped string, or None."""
    for part, value in brief.items():
        for key, child in (value.items() if isinstance(value, dict) else [("", value)]):
            if any(pattern.search(text) for text in flatten_brief(child) for _, pattern in COMPILED):
                return f"{part}.{key}" if key else part
    return None


def fitted_brief(brief, limit=BRIEF_LIMIT):
    """The brief as the compact JSON harness-gpt reads, at most `limit` characters: the oldest rulings dropped (the
    newest kept while it fits), then the ticket context and the epic goal cut, then the newest ruling dropped, each
    trim named in `omitted`. binding, review and prior_blockers are never trimmed; when they alone exceed the limit,
    a Problem naming the size."""
    context = brief["context"]
    rulings = context["rulings"]
    kept = dict(context)

    def encode():
        notes = list(brief["omitted"])
        dropped = len(rulings) - len(kept["rulings"])
        if dropped:
            notes.append(f"context.rulings: the {dropped} oldest of {len(rulings)} dropped")
        for key in ("ticket_context", "epic_goal"):
            if kept[key] != context[key]:
                notes.append(f"context.{key}: cut to its first {len(kept[key])} of {len(context[key])} characters")
        return json.dumps(dict(brief, context=dict(kept), omitted=notes), separators=(",", ":"))

    text = encode()
    while len(text) > limit and len(kept["rulings"]) > 1:
        kept["rulings"] = kept["rulings"][1:]
        text = encode()
    for key in ("ticket_context", "epic_goal"):
        while len(text) > limit and kept[key]:
            kept[key] = kept[key][:max(0, len(kept[key]) - (len(text) - limit))]
            text = encode()
    if len(text) > limit and kept["rulings"]:
        kept["rulings"] = []
        text = encode()
    if len(text) > limit:
        raise Problem(f"GPT check incomplete: the brief is {len(text)} characters with nothing left to trim but its "
                      f"binding part, review and prior blockers, over the {limit} harness-gpt reads")
    return text


def checked_but_dismissed(brief, receipt, held):
    """Did Sol check this brief but for prior blockers the owner has dismissed since (#517)? The receipt's prior
    blockers, less those `held` dismisses, are the brief's, and the brief with the receipt's has its digest."""
    sent, saved = receipt.get("prior_blockers"), receipt.get("brief_sha256")
    if not isinstance(sent, list) or not saved or apply_dismissals(sent, held)[0] != brief["prior_blockers"]:
        return False
    try:
        return text_sha256(fitted_brief(dict(brief, prior_blockers=sent))) == saved
    except Problem:
        return False


def triage_candidates(number, head, receipt):
    """The candidates file of a GPT check (#534): Sol's findings, unrated, and its call on each prior blocker sent
    to it, each numbered from 1 in Sol's (the brief's) order."""
    return {"ticket": number, "head": head,
            "candidates": [{"id": i, **c} for i, c in enumerate(receipt["candidates"], 1)],
            "prior": [{"id": i, **f, "sol": "fixed" if fixed else "unresolved"}
                      for i, (f, fixed) in enumerate(zip(receipt["prior_blockers"], receipt["prior_fixed"]), 1)]}


def triage_verdicts(path, receipt):
    """Opus's verdicts (#534) on the receipt's candidates and prior blockers: ({id: verdict}, {id: verdict}), one
    verdict per id; a Problem naming the first one missing, repeated, unknown or incomplete (an accept without a
    severity, a set-aside or an override of Sol's call without a reason). An accept's optional `pattern` is never
    a reason to refuse it."""
    try:
        data = json.loads(read_text(path, "verdicts file"))
    except ValueError:
        raise Problem(f"{path}: the verdicts are not JSON") from None
    if not isinstance(data, dict):
        raise Problem(f"{path}: the verdicts are not a JSON object")
    sol = ["fixed" if fixed else "unresolved" for fixed in receipt["prior_fixed"]]
    out = []
    for part, count, choices in (("candidates", len(receipt["candidates"]), ("accept", "set-aside")),
                                 ("prior", len(sol), ("fixed", "unresolved"))):
        given = data.get(part, [])
        if not isinstance(given, list):
            raise Problem(f"{path}: {part} is not a list")
        by_id = {}
        for v in given:
            i = v.get("id") if isinstance(v, dict) else None
            if type(i) is not int or not 1 <= i <= count or i in by_id:
                raise Problem(f"{path}: {part} verdict {one_line(json.dumps(v))[:80]} names no {part} id of the "
                              "candidates file, or one already judged")
            if v.get("verdict") not in choices:
                raise Problem(f"{path}: {part} id {i}: the verdict is not {' or '.join(choices)}")
            reason = v.get("reason")
            reasoned = isinstance(reason, str) and bool(reason.strip())
            if v["verdict"] == "accept" and v.get("severity") not in SEVERITIES:
                raise Problem(f"{path}: candidates id {i}: an accept needs a severity, high, medium or low")
            if v["verdict"] == "set-aside" and not reasoned:
                raise Problem(f"{path}: candidates id {i}: a set-aside needs a reason")
            if part == "prior" and v["verdict"] != sol[i - 1] and not reasoned:
                raise Problem(f"{path}: prior id {i}: overriding Sol's call ({sol[i - 1]}) needs a reason")
            by_id[i] = v
        missing = [str(i) for i in range(1, count + 1) if i not in by_id]
        if missing:
            raise Problem(f"{path}: no verdict for {part} id {', '.join(missing)}")
        out.append(by_id)
    return out


def triaged_findings(repo, receipt, verdicts, head, fork):
    """(findings, unresolved, origins, set_aside) after Opus's verdicts (#534): the Claude findings the check saved,
    then each prior blocker Opus calls unresolved (one renamed since the review base at its new path, its line
    unknown; origins: each one's key before that), then each candidate Opus accepts, at the severity it gave, one
    entry per finding_key (merged_findings). set_aside holds each candidate it set aside and each prior blocker whose
    call by Sol it overrode, with its reason (`why`)."""
    cands, prior = verdicts
    blockers, calls = receipt["prior_blockers"], receipt["prior_fixed"]
    unresolved = [dict(f) for i, f in enumerate(blockers, 1) if prior[i]["verdict"] == "unresolved"]
    origins = [finding_key(f) for f in unresolved]
    base = receipt["base"]
    if unresolved and base != fork:
        fields = nul_fields(git_ok(repo.root, "diff", "--find-renames", "--name-status", "--diff-filter=R", "-z",
                                   base, head))
        renames = dict(zip(fields[1::3], fields[2::3]))
        for f in unresolved:
            if f["path"] in renames:
                f["path"] = renames[f["path"]]
                f["line"] = None  # without a verified line mapping, include it in the review body
    accepted, set_aside = [], []
    for i, c in enumerate(receipt["candidates"], 1):
        v = cands[i]
        if v["verdict"] == "accept":
            pattern = finding_pattern(v)
            accepted.append({"path": c["path"], "line": c["line"], "severity": v["severity"], "body": c["body"],
                             **({"pattern": pattern} if pattern else {})})
        else:
            set_aside.append({"path": c["path"], "line": c["line"], "body": c["body"], "why": one_line(v["reason"])})
    findings = merged_findings([[dict(f) for f in receipt["findings"]], unresolved, accepted], unresolved)
    for i, (f, fixed) in enumerate(zip(blockers, calls), 1):
        sol = "fixed" if fixed else "unresolved"
        if prior[i]["verdict"] != sol:
            set_aside.append({**f, "sol": sol, "verdict": prior[i]["verdict"], "why": one_line(prior[i]["reason"])})
    return findings, unresolved, origins, set_aside


def round_files(key, number, k):
    """Round k's files under reviews/N: {"blocking", "review", "notes"}."""
    folder = reviews_dir(key, number)
    return {"blocking": os.path.join(folder, f"round-{k}-blocking.json"),
            "review": os.path.join(folder, f"round-{k}-review.json"),
            "notes": os.path.join(folder, "notes.md")}


def refresh_findings(args):
    """findings N --refresh (#518): the owner's dismissals applied again to the latest round at its head, with no
    review, no post, no ticket and no stage to record. The round keeps its number, `at`, head, base, pr, review_id,
    reviewers, fork, mode and set_aside; its blocking, low and outside are rebuilt from them plus its dismissed
    findings (each back in its `from` list, a `prior` one in blocking), less what the current dismissals hold."""
    number = args.number
    others = [flag for flag, given in (("--review", args.review), ("--gpt-check", args.gpt_check),
                                       ("--gpt-triage", args.gpt_triage), ("--head", args.head),
                                       ("--rulings", args.rulings), ("--model", args.model),
                                       ("--latest", args.latest)) if given]
    if others:
        raise Problem(f"--refresh takes no {', '.join(others)}")
    repo = open_repo(args.worktree)
    key = repo.key
    rnd = latest_round(key, number)
    if rnd is None:
        raise Problem(f"no review round recorded for #{number}")
    head = git_ok(repo.root, "rev-parse", "HEAD").strip()
    if rnd.get("head") != head:
        raise Problem(f"the latest round is of {str(rnd.get('head') or '')[:7] or 'no known commit'}, the worktree "
                      f"at {head[:7]}; record a review of this head instead")
    if dirty_files(repo.root):
        raise Problem("the working tree has uncommitted changes; commit or discard them first")
    pr = rnd.get("pr")
    pr = pr if isinstance(pr, int) and not isinstance(pr, bool) else branch_pr(repo, number, head)
    if pr is None:
        raise Problem(f"no PR to read the owner's dismissals on (harness-pr open {number} first)")
    owned, unmatched = owner_dismissals(repo, number, pr, strict=True)
    receipt = read_json(os.path.join(reviews_dir(key, number), f"gpt-{pr}-{head}.json"))
    carried = (carried_dismissals(as_findings(receipt.get("unresolved")), receipt.get("unresolved_keys") or [], owned)
               if isinstance(receipt, dict) else [])  # a prior blocker carried across a rename (the triage's)
    held = owned + carried
    splits = {name: as_findings(rnd.get(name)) for name in ("blocking", "low", "outside")}
    prior = []
    for f in round_dismissed(rnd):
        origin = f.get("from")
        f = {name: value for name, value in f.items() if name not in ("from", "why", "url")}
        (prior if origin == "prior" else splits.get(origin, splits["blocking"])).append(f)
    kept, dismissed = without_dismissed(splits, held)
    back, still = apply_dismissals(prior, held)
    kept["blocking"] += back
    dismissed += [dict(f, **{"from": "prior"}) for f in still]
    saved = {name: value for name, value in rnd.items() if name not in ("round", "dismissed")}
    saved.update(kept, **({"dismissed": dismissed} if dismissed else {}))
    k = save_round(key, number, saved)["round"]
    note_findings(repo, number)
    files = round_files(key, number, k)
    blocking, low, outside = kept["blocking"], kept["low"], kept["outside"]
    write_json(files["blocking"], blocking, prefix=".findings-")
    write_text(files["notes"], notes_text(load_rounds(key, number), load_rulings(key, number),
                                          load_tickets(key, number)), prefix=".findings-")
    out = {"ticket": number, "round": k, "head": head, "base": rnd.get("base"), "review_base": head,
           "blocking": blocking, "low": low, "outside": outside, "files": files, "record": None, "refreshed": True,
           "pr": pr, "review_id": rnd.get("review_id"), "tickets": [],
           **({"dismissed": dismissed} if dismissed else {}), **({"unmatched": unmatched} if unmatched else {})}
    lines = [f"#{number} review round {k} refreshed: {len(blocking)} blocking, {len(dismissed)} dismissed; "
             "no stage to record"]
    emit(args.json, out, "\n".join(lines + [f"{name}: {short_home(path)}" for name, path in files.items()]))
    return 0


def cmd_findings(args):
    if args.review_run is not None:
        for flag, value in (("--review", args.review), ("--model", args.model), ("--gpt-check", args.gpt_check),
                            ("--gpt-triage", args.gpt_triage), ("--latest", args.latest), ("--refresh", args.refresh)):
            if value is not None and value is not False:
                raise Problem(f"--review-run cannot be combined with {flag}")
        if not args.head:
            raise Problem("--review-run requires --head")
    if args.refresh:
        return refresh_findings(args)
    if not (args.head or args.gpt_check or args.gpt_triage) or args.latest:
        return record_findings(args)
    repo = open_repo(args.worktree)
    folder = Path(reviews_dir(repo.key, args.number))
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "gpt.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return record_findings(args, repo)


def record_findings(args, repo=None, fallback=None, fallback_pr=None):
    number = args.number
    if args.latest:
        if args.review or args.rulings or args.gpt_check or args.gpt_triage:
            raise Problem("--latest takes no --review or --rulings")
        repo = open_repo(args.worktree)
        rnd = latest_round(repo.key, number)
        if rnd is None:
            print(f"no review round recorded for #{number}", file=sys.stderr)
            return 1
        emit(args.json, rnd, round_text(number, rnd))
        return 0
    if args.gpt_check and args.gpt_triage:
        raise Problem("--gpt-check and --gpt-triage are two calls: the check, then Opus's triage of its candidates")
    if args.gpt_triage and args.review:
        raise Problem("--gpt-triage takes no --review: the --gpt-check call saved the Claude findings")
    if not args.review and not args.gpt_check and not args.gpt_triage and args.review_run is None:
        raise Problem("findings needs --review F, --review-run ID or --latest")
    repo = repo or open_repo(args.worktree)
    if (args.gpt_check or args.gpt_triage) and resolve_driver(repo.main)["driver"] == "codex":
        raise Problem("Sol check and triage are unavailable under the Codex driver; submit the primary reviewer run")
    rulings = ruling_lines(read_text(args.rulings, "rulings file")) if args.rulings else []
    primary = None
    findings = [] if not args.review else None
    if args.review_run is not None:
        branch = TICKET_BRANCH.match(current_branch(repo.root) or "")
        if not branch or int(branch.group(1)) != number:
            raise Problem("--review-run requires the pinned head of this ticket's branch")
        primary, findings = role_findings(repo, args)
    if args.review and read_text(args.review, "review file").strip():      # an empty file is a reviewer that wrote nothing
        try:
            findings = load_findings(args.review)
        except Problem:
            pass
    if findings is None:
        print(f"{args.review}: no findings array; the review stage failed", file=sys.stderr)
        return 1
    head = git_ok(repo.root, "rev-parse", "HEAD").strip()
    if args.head and (head != args.head or dirty_files(repo.root)):
        raise Problem("the reviewed head or working tree changed; review the clean pushed head again")
    fork = merge_base(repo.root)
    model, checked = args.model or DEFAULT_MODEL, DEFAULT_CHECKED
    reviewers, unresolved, origins = [], [], []        # origins: each unresolved blocker's key before a rename
    held, unmatched = None, []                          # the owner's dismissals, read once with an open PR
    set_aside = []                                      # what Opus's triage set aside of Sol's claims (#534)
    mode = None                                         # the GPT check's scope: full or fix (#519)
    state = gpt_status(repo.root) if not primary and (args.head or args.gpt_check or args.gpt_triage) else None
    if state and (state["mode"] == "off" or (state["mode"] == "auto" and not state["available"]
                                            and not args.gpt_triage)):
        fallback = state["reason"]
    elif state and not args.gpt_triage and sol_check_off():     # a triage's check already ran, so Sol did look
        fallback = SOL_CHECK_OFF
    if fallback:
        branch = TICKET_BRANCH.match(current_branch(repo.root) or "")
        if not args.head or not branch or int(branch.group(1)) != number:
            raise Problem("a Claude-only round requires the pinned head of this ticket's branch")
        if not args.review:
            emit(args.json, {"result": "claude-review", "head": head, "reason": f"{fallback}; no reviewer ran"},
                 f"GPT review: off ({fallback}); no reviewer ran; submit fresh Claude findings for this head")
            return 0
        args.gpt_check = False
        reviewers = [model]
        mode = "claude"
    gpt = args.gpt_check or bool(args.gpt_triage)
    if gpt:
        flag = "--gpt-check" if args.gpt_check else "--gpt-triage"
        branch = TICKET_BRANCH.match(current_branch(repo.root) or "")
        if not args.head or not branch or int(branch.group(1)) != number:
            raise Problem(f"{flag} requires the pinned head of this ticket's branch")
        field = secret_field({"context": {"rulings": rulings}})      # every path, a recovered post included
        if field:
            raise Problem(f"the brief's {field} holds a secret-shaped value; GPT check incomplete")
        pr = branch_pr(repo, number, head)
        if pr is None:
            raise Problem("open the draft PR before requesting the GPT check")
        expected_pr = pr
        receipt_path = str(Path(reviews_dir(repo.key, number)) / f"gpt-{pr}-{head}.json")
        receipt = read_json(receipt_path)
        if not (isinstance(receipt, dict) and type(receipt.get("policy")) is int and receipt["policy"] == GPT_POLICY
                and isinstance(receipt.get("candidates"), list)):
            receipt = None                     # none, or an older policy's check (#519, #534): Sol checks it again
        if args.gpt_triage:
            if receipt is None:
                raise Problem(f"no --gpt-check ran for {head[:7]} on PR #{pr}; run it before --gpt-triage")
            verdicts = triage_verdicts(args.gpt_triage, receipt)
        previous = latest_round(repo.key, number)
        recovering = receipt is not None
        if recovering:
            current = latest_harness_review(api_list(repo, f"repos/{repo.slug()}/pulls/{pr}/reviews"))
            if current and current.get("commit_id") == head and receipt["marker"] in current["body"]:
                receipt.update(posted=True, review_id=current.get("id"))
            elif receipt.get("posted") or (current and previous and current.get("commit_id") != previous.get("head")):
                recovering = False
            else:
                receipt.update(posted=False, review_id=None)
    if args.gpt_triage:
        if not recovering:
            raise Problem(f"PR #{pr}'s latest harness review is not the one this check saved; run --gpt-check again")
        held, unmatched = owner_dismissals(repo, number, pr)
        findings, unresolved, origins, set_aside = triaged_findings(repo, receipt, verdicts, head, fork)
        receipt.update(unresolved=unresolved, unresolved_keys=origins)   # what --refresh carries across a rename
        mode = receipt["mode"]
        if mode == "fix":                                  # a fix re-check judges what the fix changed (#519)
            rounds = load_rounds(repo.key, number)
            earlier = rounds[:-1] if rounds and rounds[-1].get("head") == head else rounds
            prior = {tuple(finding_key(f)) for f in as_findings(earlier[-1].get("blocking") if earlier else None)
                     + unresolved}
            findings = off_fix_demoted(findings, fix_lines(repo.root, receipt["base"], head), prior)
        reviewers = receipt["reviewers"]
        rulings = list(dict.fromkeys(receipt.get("rulings", []) + rulings))
    elif args.gpt_check:
        rounds_before = load_rounds(repo.key, number)
        same_head_round = rounds_before[-1] if rounds_before and rounds_before[-1].get("head") == head else None
        earlier_rounds = rounds_before[:-1] if same_head_round else rounds_before
        prior_round = earlier_rounds[-1] if earlier_rounds else None
        paired = prior_round and "gpt-6.2-sol" in prior_round.get("reviewers", [])
        refusal = None
        if same_head_round and "gpt-6.2-sol" not in same_head_round.get("reviewers", []) and not args.review:
            refusal = "previous review was local only; continue locally or obtain a fresh paired review"
        elif not args.review and not (prior_round or receipt):
            refusal = "a first review requires the Claude findings file; check --latest before retrying"
        elif prior_round and not paired and not args.review:
            refusal = "previous review was local only; continue locally or obtain a fresh paired review"
        if refusal and not recovering:
            raise Problem(refusal)
        held, unmatched = owner_dismissals(repo, number, pr)        # before the brief: no dismissed prior blocker
        ticket = show_ticket(repo, number)
        prior_blockers = without_pattern(apply_dismissals(prior_round.get("blocking", []), held)[0] if paired else [])
        review_base = fork
        if paired:
            prior = prior_round.get("head") or ""
            if re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", prior) and prior != head:
                base_covered = prior_round.get("fork") == fork or git(
                    repo.root, "merge-base", "--is-ancestor", fork, prior).returncode == 0
                if base_covered and git(repo.root, "merge-base", "--is-ancestor", prior, head).returncode == 0:
                    review_base = prior
        review = {"mode": "full" if review_base == fork else "fix", "base": review_base}
        brief = gpt_brief(repo, number, ticket, rulings, review, prior_blockers)
        field = secret_field(brief)
        if field:
            raise Problem(f"the brief's {field} holds a secret-shaped value; GPT check incomplete")
        text = fitted_brief(brief)
        digest = text_sha256(text)
        if recovering:
            same_brief = receipt.get("brief_sha256") == digest or checked_but_dismissed(brief, receipt, held)
            same_primary = (not args.review) or (findings == receipt.get("findings"))
            if not same_brief or not same_primary:
                if refusal:                                            # Sol checked other inputs: check again
                    raise Problem(refusal)
                recovering = False
        if not recovering:
            attempts = 2 if state["mode"] == "auto" else 1
            for attempt in range(attempts):
                reply = tool("harness-gpt", ["check", "--head", head, "--base", review_base, "--brief-stdin"],
                             repo.root, check=False, stdin=text, timeout=1080)
                if reply.returncode == 0:
                    break
                if reply.returncode != UNAVAILABLE or state["mode"] != "auto":
                    raise Problem(f"GPT check incomplete: {one_line(reply.stderr) or reply.returncode}")
                if attempt + 1 == attempts:
                    reason = "Codex unavailable after one retry"
                    Path(receipt_path).unlink(missing_ok=True)
                    if not args.review:
                        write_json(receipt_path + ".unavailable", {"reason": reason}, prefix=".gpt-")
                    return record_findings(args, repo, reason, pr)
            try:
                report = json.loads(reply.stdout)
                if report["head"] != head or report["model"] != "gpt-6.2-sol" or not isinstance(report["findings"], list):
                    raise ValueError()
                fixed = report["prior_fixed"]
                if (not isinstance(fixed, list) or len(fixed) != len(prior_blockers)
                        or any(type(value) is not bool for value in fixed)):
                    raise ValueError()
                candidates = []                    # Sol's findings, unrated: Opus's triage rates or sets aside each
                for f in report["findings"]:
                    c = {"path": f["path"], "line": f["line"], "body": f["body"]}
                    if c not in candidates:
                        candidates.append(c)
            except (AttributeError, KeyError, TypeError, ValueError):
                raise Problem("GPT check did not return findings for the requested head") from None
            reviewers = ([model] if args.review else []) + [report["model"]]
            receipt = {"findings": findings, "reviewers": reviewers, "candidates": candidates,
                       "prior_blockers": prior_blockers, "prior_fixed": fixed, "rulings": rulings,
                       "brief_sha256": digest, "mode": review["mode"], "base": review_base, "policy": GPT_POLICY,
                       "marker": f"<!-- harness-gpt-{uuid.uuid4()} -->"}
            write_json(receipt_path, receipt, prefix=".gpt-")
            Path(receipt_path + ".unavailable").unlink(missing_ok=True)
        if git_ok(repo.root, "rev-parse", "HEAD").strip() != head or dirty_files(repo.root):
            raise Problem("the reviewed head or working tree changed during the GPT check")
        cands = triage_candidates(number, head, receipt)
        cands_path = str(Path(reviews_dir(repo.key, number)) / f"gpt-{pr}-{head}-candidates.json")
        if cands["candidates"] or cands["prior"]:                      # Opus's triage comes next: nothing posted yet
            write_json(cands_path, cands, prefix=".gpt-")
            out = {"ticket": number, "head": head, "pr": pr, "result": "triage", "candidates_file": cands_path}
            emit(args.json, out, f"#{number} GPT check at {head[:7]}: {plural(len(cands['candidates']), 'candidate')} "
                                 f"and {plural(len(cands['prior']), 'prior blocker')} for the reviewer's triage; then "
                                 f"harness-pr findings {number} --head {head} --gpt-triage <verdicts>\n"
                                 f"candidates: {short_home(cands_path)}")
            return 0
        Path(cands_path).unlink(missing_ok=True)                       # #695: both empty -> publish paired review now
        findings, unresolved, origins, set_aside = triaged_findings(repo, receipt, ({}, {}), head, fork)
        receipt.update(unresolved=unresolved, unresolved_keys=origins)
        mode = receipt["mode"]
        if mode == "fix":
            rounds = load_rounds(repo.key, number)
            earlier = rounds[:-1] if rounds and rounds[-1].get("head") == head else rounds
            prior_keys = {tuple(finding_key(f)) for f in as_findings(earlier[-1].get("blocking") if earlier else None)
                          + unresolved}
            findings = off_fix_demoted(findings, fix_lines(repo.root, receipt["base"], head), prior_keys)
        reviewers = receipt["reviewers"]
        rulings = list(dict.fromkeys(receipt.get("rulings", []) + rulings))
    if gpt:
        model = " + ".join(reviewers)
        checked += f" (reviewed by {model})"
        if git_ok(repo.root, "rev-parse", "HEAD").strip() != head or dirty_files(repo.root):
            raise Problem("the reviewed head or working tree changed during the GPT check")
    blocking, low, outside = split_findings(findings, touched_files(repo.root, fork))
    blocker_keys = {tuple(finding_key(f)) for f in unresolved}
    for f in [f for f in outside if tuple(finding_key(f)) in blocker_keys]:
        outside.remove(f)
        blocking.append(f)
    pr = branch_pr(repo, number, head)                 # refuses before anything is posted or recorded
    if state and state["mode"] == "auto" and args.head and args.review and not gpt and not fallback:
        marker = Path(reviews_dir(repo.key, number)) / f"gpt-{pr}-{head}.json.unavailable"
        if marker.is_file():
            fallback, reviewers, mode = "Codex unavailable after one retry", [model], "claude"
    if (fallback or primary) and (git_ok(repo.root, "rev-parse", "HEAD").strip() != head or dirty_files(repo.root)):
        raise Problem("the reviewed head or working tree changed during the review")
    if fallback_pr is not None and pr != fallback_pr:
        raise Problem("the open PR changed during the GPT check")
    if gpt and pr != expected_pr:
        raise Problem("the open PR changed during the GPT check")
    if args.head and pr is None:
        raise Problem("open the draft PR before publishing the review")
    if pr is not None and held is None:                # the GPT check read them before its brief
        held, unmatched = owner_dismissals(repo, number, pr)
    held = (held or []) + carried_dismissals(unresolved, origins, held or [])
    kept, dismissed = without_dismissed({"blocking": blocking, "low": low, "outside": outside}, held)
    blocking, low, outside = kept["blocking"], kept["low"], kept["outside"]
    published = without_pattern(blocking + low)
    if args.head:
        published.extend(without_pattern(f for f in outside if f["severity"] == "low"))
    review_id = None
    inline, off = [], []
    if gpt:
        if receipt.get("posted"):
            review_id = receipt.get("review_id")
            if isinstance(receipt.get("published"), list) and receipt["published"] != published:
                try:                                   # the dismissals (or verdicts) changed: it shows what is left
                    update_review(repo, pr, review_id, published, receipt.get("inline") or [], model, checked,
                                  receipt["marker"])
                    receipt["published"] = published
                except Problem as err:
                    warn("harness-pr", f"PR #{pr}: cannot update review {review_id} to the findings the owner's "
                                       f"dismissals leave ({err}); it still shows the ones it posted")
        else:
            review_id, inline, off = post_review(repo, pr, published, model, checked, head, receipt["marker"])
            receipt.update(posted=True, review_id=review_id, published=published, inline=inline)
        write_json(receipt_path, receipt, prefix=".gpt-")
    elif primary:
        model = primary_label(primary)
        # Recover an interrupted post by this run, on this exact head, with these
        # findings after dismissals, before rebuilding the local record.
        digest = text_sha256(json.dumps(published, sort_keys=True))
        marker = f"<!-- harness-codex-review: {primary['run']} {digest} -->"
        current = latest_harness_review(api_list(repo, f"repos/{repo.slug()}/pulls/{pr}/reviews"))
        # A pending Claude/Sol triage or refresh must not apply the old receipt
        # over this independent round. Both publication paths hold gpt.lock.
        old_receipt = Path(reviews_dir(repo.key, number)) / f"gpt-{pr}-{head}.json"
        old_receipt.unlink(missing_ok=True)
        if current and current.get("commit_id") == head and marker in current["body"]:
            review_id = current.get("id")
        else:
            review_id, inline, off = post_review(repo, pr, published, model, checked, head, marker, named_summary=True)
    elif pr is not None:
        if fallback:
            # A later triage must never publish a saved pair over a new local review of the same head.
            old_receipt = Path(reviews_dir(repo.key, number)) / f"gpt-{pr}-{head}.json"
            old_receipt.unlink(missing_ok=True)
            checked += f" (reviewed by {model})"
        review_id, inline, off = post_review(repo, pr, published, model, checked, args.head)

    key = repo.key
    rounds = load_rounds(key, number)
    replaced = rounds[-1] if rounds and rounds[-1].get("head") == head else None
    earlier = rounds[:-1] if replaced else rounds
    base = earlier[-1].get("head") if earlier else fork
    if earlier and (primary or (gpt and earlier[-1].get("reviewers"))):  # prior blockers the owner dismissed
        seen = {tuple(finding_key(f)) for f in dismissed}
        seen |= {tuple(o) for f, o in zip(unresolved, origins) if tuple(finding_key(f)) in seen}
        for f in apply_dismissals(as_findings(earlier[-1].get("blocking")), held or [])[1]:
            if tuple(finding_key(f)) not in seen:
                seen.add(tuple(finding_key(f)))
                dismissed.append(dict(f, **{"from": "prior"}))
    if replaced is not None:        # its dated snapshot outlives it, for the dismissals made against what it raised
        snapshot = {"at": replaced.get("at"), "findings": raised(replaced)}
        older = kept_snapshots(key, number, "replaced-snapshots.json")
        if snapshot not in older:
            write_json(os.path.join(reviews_dir(key, number), "replaced-snapshots.json"), older + [snapshot],
                       prefix=".findings-")
    found = {"blocking": blocking, "low": low, "outside": outside, **({"dismissed": dismissed} if dismissed else {}),
             **({"set_aside": set_aside} if set_aside else {})}
    rnd = save_round(key, number, {"at": now_iso(), "head": head, "base": base, **found, "pr": pr,
                                   "review_id": review_id, **({"primary": primary} if primary else {}),
                                   **({"gpt_off": fallback} if fallback else {}),
                                   **({"reviewers": reviewers, "fork": fork, "mode": mode} if reviewers else {})})
    note_findings(repo, number)
    k = rnd["round"]
    files = round_files(key, number, k)
    write_json(files["blocking"], blocking, prefix=".findings-")
    write_json(files["review"], published, prefix=".findings-")
    all_rulings = add_rulings(key, number, rulings)
    tickets = ticket_outside(repo, key, number, pr, [d["key"] for d in held or []]) if pr is not None else []
    write_text(files["notes"], notes_text(load_rounds(key, number), all_rulings, load_tickets(key, number)),
               prefix=".findings-")

    stage, result = ("review", "pass") if k == 1 else ("fix", "fail" if blocking else "pass")
    out = {"ticket": number, "round": k, "head": head, "base": base, "review_base": head, "blocking": blocking,
           "low": low, "outside": outside, "files": files, "record": {"stage": stage, "result": result},
           "pr": pr, "review_id": review_id, "tickets": tickets,
           **({"dismissed": dismissed} if dismissed else {}), **({"unmatched": unmatched} if unmatched else {})}
    lines = [f"#{number} review round {k}: {len(blocking)} blocking, {len(low)} low, "
             f"{len(outside)} outside; record: harness-work stage {number} {stage} {result}"]
    if pr is not None:
        lines.append(f"PR #{pr}: review posted, " + (f"{plural(len(published), 'finding')} ({len(inline)} "
                                                     f"inline, {len(off)} in the body)" if published
                                                     else "no findings"))
    if tickets:
        lines.append("out-of-scope tickets: " + ", ".join(f"#{n}" for n in tickets))
    text = "\n".join(lines + [f"{name}: {short_home(path)}" for name, path in files.items()])
    emit(args.json, out, text)
    return 0


def branch_documents(repo, number):
    """documents_text of the branch checked out in `repo`, from what it changed since it left main; None when main has
    no golden page. Problem when the branch leaves the golden documents behind."""
    env = golden_env(repo)
    if env is None:
        return None
    base = merge_base(repo.root)
    paths = nul_fields(git_ok(repo.root, "diff", "--name-only", "--no-renames", "-z", base, "HEAD"))
    messages = nul_fields(git_ok(repo.root, "log", "-z", "--no-show-signature", "--encoding=UTF-8", "--format=%B",
                                 f"{base}..HEAD"))
    try:
        return documents_text(paths, messages, env)
    except Problem as err:
        raise Problem(f"{err}; then harness-pr open {number}") from None


def cmd_open(args):
    repo = open_repo(args.worktree)
    number = args.number
    branch = current_branch(repo.root)
    m = TICKET_BRANCH.match(branch or "")
    if not m:
        raise Problem(f"{repo.root} is on {branch or 'a detached HEAD'}, not a ticket branch (t/<N>-<slug>)")
    if int(m.group(1)) != number:
        raise Problem(f"{repo.root} is on {branch}, the branch of ticket #{m.group(1)}, not #{number}")
    dirty = dirty_files(repo.root)
    if dirty:
        raise Problem(f"uncommitted changes in {repo.root}: {listing(dirty)}; commit or remove them first")
    verify_text = read_text(args.verify_log, "verify log") if args.verify_log else None
    notes_text = read_text(args.notes, "notes file") if args.notes else None
    notes = notes_text.rstrip().strip("\n") if notes_text and notes_text.strip() else None
    heading = second_level_heading(notes)
    if heading is not None:
        named = f"a `## {heading}` heading" if heading else "a bare `## ` heading"
        raise Problem(f"notes file {args.notes} has {named}, which would end the Notes section early; "
                      "use `###` or put it in a code fence")
    findings = load_findings(args.review) if args.review else None
    documents = branch_documents(repo, number)
    ticket = show_ticket(repo, number)
    red = red_record(repo)
    title = f"{ticket.get('title') or f'Ticket {number}'} (#{number})"

    push = git(repo.root, "push", "-u", "origin", branch, timeout=PUSH_TIMEOUT)
    if push.returncode != 0:
        raise Problem(f"git push -u origin {branch} failed: {last_line(push.stderr) or f'exit {push.returncode}'}")
    existing = gh_json(["pr", "list", "--head", branch, "--state", "open", "--json", "number,url,body"], repo.root)
    existing = [p for p in existing if isinstance(p, dict) and p.get("number")] if isinstance(existing, list) else []
    if existing:
        pr, url = int(existing[0]["number"]), existing[0].get("url") or ""
        kept = body_sections(existing[0].get("body"))      # an absent --review / --notes keeps the PR's section
        review = None if args.review else kept.get("review") or None
        if not args.notes:
            notes = kept.get("notes") or None
        body = pr_body(number, ticket, red, verify_text, findings, notes, review, documents)
        gh(["pr", "edit", str(pr), "--body-file", "-"], repo.root, stdin=body)
    else:
        body = pr_body(number, ticket, red, verify_text, findings, notes, documents=documents)
        out = gh(["pr", "create", "--draft", "--base", "main", "--head", branch, "--title", title, "--body-file", "-"],
                 repo.root, stdin=body)
        pr, url = created_pr(out)
        try:
            board(repo, "comment", str(number), "--body", f"Pull request: {url}")
        except Problem as err:
            warn("harness-pr", f"PR #{pr} is open, but the ticket comment failed: {err}")
    if args.json:
        print(json.dumps({"number": pr, "url": url}))
    else:
        print(f"#{pr} {url}")
    return 0
