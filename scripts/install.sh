#!/bin/sh
# Install (or re-install) the harness on this machine: the marketplace, the plugin at user
# scope, the personal CLAUDE.md, the model settings (merged into ~/.claude/settings.json) and the
# daily digest's LaunchAgent. Safe to run again; each step says what it did. With --codex it then runs
# `harness-codex install` (the Codex guard hook, skills and AGENTS.md block); without it nothing needs Codex.
set -u
CODEX=0
for arg in "$@"; do
  case "$arg" in
    --codex) CODEX=1 ;;
    *) echo "usage: sh scripts/install.sh [--codex]" >&2; exit 2 ;;
  esac
done
HERE="$(cd "$(dirname "$0")/.." && pwd)"
CLAUDE="${CLAUDE_BIN:-$(command -v claude 2>/dev/null || echo "$HOME/.local/bin/claude")}"
if [ ! -x "$CLAUDE" ]; then
  echo "claude CLI not found; install it (the VS Code extension's bundled binary can: '<binary> install stable') or set CLAUDE_BIN" >&2
  exit 1
fi
echo "using $CLAUDE ($("$CLAUDE" --version 2>/dev/null))"
# Each run keeps its claude step output in its own temp file: a fixed shared path let concurrent
# installs read each other's output (#244).
LOG="$(mktemp "${TMPDIR:-/tmp}/harness-install.XXXXXX")" || exit 1
trap 'rm -f "$LOG"' EXIT

if "$CLAUDE" plugin marketplace add "$HERE" >"$LOG" 2>&1; then
  echo "marketplace ryan: added from $HERE"
else
  if grep -qi 'already' "$LOG"; then
    echo "marketplace ryan: already added"
  else
    echo "marketplace ryan: add failed:"; cat "$LOG"; exit 1
  fi
fi

for p in harness; do
  if "$CLAUDE" plugin install "$p@ryan" >"$LOG" 2>&1; then
    echo "plugin $p@ryan: installed (user scope)"
  elif grep -qi 'already' "$LOG"; then
    echo "plugin $p@ryan: already installed"
  else
    echo "plugin $p@ryan: install failed:"; cat "$LOG"; exit 1
  fi
done

python3 - "$HERE/.codex/rules/harness.rules" "$HOME/.codex/rules/harness.rules" <<'EOF' || exit 1
import fcntl
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

source, target = map(Path, sys.argv[1:])
try:
    policy = source.read_bytes()
    begin, end = policy.splitlines()[0], policy.splitlines()[-1]
    target.parent.mkdir(parents=True, exist_ok=True)
    # Serialize installers across the read/replace, including a first install with no target yet.
    directory = os.open(target.parent, os.O_RDONLY)
    fcntl.flock(directory, fcntl.LOCK_EX)
    before = target.read_bytes() if target.exists() else b""
    if begin in before or end in before:
        block = re.compile(b"^" + re.escape(begin) + b"\r?\n.*?^" + re.escape(end) + b"(?:\r?\n|$)", re.M | re.S)
        if before.count(begin) != 1 or before.count(end) != 1 or not block.search(before):
            sys.exit(f"{target}: ambiguous Harness rule markers; existing rules preserved")
        after = block.sub(lambda _: policy, before)
    else:
        after = before + (b"\n" if before and not before.endswith(b"\n") else b"") + policy
    if before == after:
        print(f"{target}: already up to date")
    else:
        if target.is_symlink():
            sys.exit(f"{target}: managed by a symlink; merge {source} at its source")
        tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
        try:
            with tmp:
                tmp.write(after)
                if target.exists():
                    os.fchmod(tmp.fileno(), stat.S_IMODE(target.stat().st_mode))
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        print(f"{target}: installed Harness rules")
except OSError as error:
    sys.exit(f"cannot install Codex rules: {error}")
EOF

mkdir -p "$HOME/.claude"
if [ -f "$HOME/.claude/CLAUDE.md" ] && ! cmp -s "$HERE/user/CLAUDE.md" "$HOME/.claude/CLAUDE.md"; then
  cp "$HOME/.claude/CLAUDE.md" "$HOME/.claude/CLAUDE.md.bak-$(date +%Y-%m-%d)"
  echo "~/.claude/CLAUDE.md: existing file backed up"
fi
cp "$HERE/user/CLAUDE.md" "$HOME/.claude/CLAUDE.md" && echo "~/.claude/CLAUDE.md: installed"

# Settings: model and effortLevel come from the snippet, modelSettings is merged per model id (the snippet's
# entries set or override theirs, other model ids stay), permissions.allow, permissions.ask,
# autoMode.environment and autoMode.allow gain each snippet entry they lack (their own entries stay, in order;
# "$defaults" leads each autoMode list exactly once) and lose every copy of each string the snippet's "retired"
# lists under them; in autoMode.environment the first entry sharing a label (the text before its first ":") with
# a snippet entry becomes that entry and later ones with the label go; every other key stays (permissions.deny,
# permissions.defaultMode and autoMode.soft_deny included), and the retired companion plugin is dropped. A dated
# backup is kept when anything changes. A failure (an unreadable file, or a wrong-typed object or list) leaves
# the file unchanged; the remaining steps still run and the installer exits with the failure at the end.
python3 - "$HERE/user/settings.snippet.json" "$HOME/.claude/settings.json" <<'EOF'
import datetime
import json
import os
import shutil
import sys

snippet_path, target = sys.argv[1], sys.argv[2]
name = "~/.claude/settings.json"
try:
    with open(snippet_path, encoding="utf-8") as fh:
        snippet = json.load(fh)
except (OSError, ValueError) as err:
    sys.exit(f"{name}: left unchanged, cannot read {snippet_path} ({err})")
try:
    with open(target, encoding="utf-8") as fh:
        settings = json.load(fh)
    existed = True
except FileNotFoundError:
    settings, existed = {}, False
except (OSError, ValueError) as err:
    sys.exit(f"{name}: left unchanged, cannot read it ({err}); merge user/settings.snippet.json by hand")
if not isinstance(settings, dict) or not isinstance(snippet, dict):
    sys.exit(f"{name}: left unchanged, expected a JSON object in it and in {snippet_path}")
changed, models = [], []
for key in ("model", "effortLevel", "modelSettings"):
    if key not in snippet:
        continue
    if key == "modelSettings" and isinstance(snippet[key], dict):
        current = settings.get(key)
        if not isinstance(current, dict):
            current = settings[key] = {}
        for model_id, entry in snippet[key].items():
            if current.get(model_id) != entry:
                current[model_id] = entry
                models.append(model_id)
    elif settings.get(key) != snippet[key]:
        settings[key] = snippet[key]
        changed.append(key)
LISTS = (("permissions", "allow"), ("permissions", "ask"), ("autoMode", "environment"), ("autoMode", "allow"))
DEFAULTS = "$defaults"
for obj, key in LISTS:                      # checked before anything changes: a wrong type is the user's to fix
    if obj in settings and not isinstance(settings[obj], dict):
        sys.exit(f"{name}: left unchanged, {obj} is not a JSON object; merge user/settings.snippet.json by hand")
    current = settings.get(obj, {})         # an explicit null is a wrong type, only an absent key is fine
    entries = current.get(key)
    if key in current and not (isinstance(entries, list) and all(isinstance(e, str) for e in entries)):
        sys.exit(f"{name}: left unchanged, {obj}.{key} is not a list of strings; "
                 "merge user/settings.snippet.json by hand")


def label(entry):                           # the text before the first ":" ("$defaults" has none)
    return entry.split(":", 1)[0] if ":" in entry else None


retired = snippet.get("retired") or {}      # {"obj.key": [string, ...]}: the merge's own, never copied
added, removed, replaced, sentinel = [], [], [], []
for obj, key in LISTS:
    wanted = (snippet.get(obj) or {}).get(key) or []
    gone = retired.get(f"{obj}.{key}") or []    # retired even when the snippet adds nothing to this list
    before = settings.get(obj, {}).get(key, [])
    after = [e for e in before if e not in gone]                      # every copy, exact match
    cut = len(before) - len(after)
    if DEFAULTS in wanted:                  # the sentinel leads the list exactly once, the rest keeps its order
        after = [DEFAULTS] + [e for e in after if e != DEFAULTS]
    swapped = 0
    if (obj, key) == ("autoMode", "environment"):   # one entry per snippet label: the snippet's, where the first stood
        for entry in wanted:
            tag = label(entry)
            at = [i for i, e in enumerate(after) if tag is not None and label(e) == tag]
            if not at:
                continue
            swapped += after[at[0]] != entry
            after[at[0]] = entry
            for i in reversed(at[1:]):
                del after[i]
            cut += len(at) - 1
    new = [e for e in wanted if e not in after]
    after += new
    if after == before:
        continue
    settings.setdefault(obj, {})[key] = after
    for counted, n in ((added, len(new)), (removed, cut), (replaced, swapped)):
        if n:
            counted.append(f"{n} {obj}.{key}")
    if not (new or cut or swapped):         # only "$defaults" moved
        sentinel.append(f"{obj}.{key}")
plugins = settings.get("enabledPlugins")
dropped = isinstance(plugins, dict) and "companion@ryan" in plugins
if dropped:
    del plugins["companion@ryan"]
if not (changed or models or added or removed or replaced or sentinel or dropped):
    print(f"{name}: already up to date (model, effortLevel, modelSettings, "
          f"{', '.join(f'{obj}.{key}' for obj, key in LISTS)})")
    sys.exit(0)
backup = None
if existed:
    backup = f"{target}.bak-{datetime.date.today().isoformat()}"
    if os.path.exists(backup):              # never overwrite an earlier backup
        backup = f"{backup}-{datetime.datetime.now():%H%M%S}"
    shutil.copy2(target, backup)
with open(target, "w", encoding="utf-8") as fh:          # in place: a symlinked settings.json stays a symlink
    json.dump(settings, fh, indent=2, ensure_ascii=False)
    fh.write("\n")
what = [f"set {', '.join(changed)}"] if changed else []
what += [f"set modelSettings for {', '.join(models)}"] if models else []
what += [f"added {', '.join(added)}"] if added else []
what += [f"removed {', '.join(removed)}"] if removed else []
what += [f"replaced {', '.join(replaced)}"] if replaced else []
what += [f"put $defaults first in {', '.join(sentinel)}"] if sentinel else []
what += ['removed enabledPlugins["companion@ryan"]'] if dropped else []
print(f"{name}: {'; '.join(what)}" + (f" (backup {os.path.basename(backup)})" if backup else " (created)"))
EOF
settings_status=$?

# The daily digest at 08:30 (a LaunchAgent); a failure here never fails the install.
"$HERE/plugins/harness/bin/harness-digest" --install-launchd ||
  echo "harness-digest: the LaunchAgent is not loaded; run $HERE/plugins/harness/bin/harness-digest --install-launchd again later"

# --codex: the Codex side, after every Claude step; a failure here fails the install once the rest is done.
codex_status=0
if [ "$CODEX" -eq 1 ]; then
  "$HERE/plugins/harness/bin/harness-codex" install || codex_status=$?
  if [ "$codex_status" -eq 0 ]; then
    echo "Codex: in an interactive codex session trust the hook (/hooks), then run harness-codex canary and check"
  else
    echo "Codex: harness-codex install failed (see above); fix it and run $HERE/plugins/harness/bin/harness-codex install"
  fi
fi

echo
if [ "$settings_status" -eq 0 ]; then
  echo "Done. Start a new session (or run /reload-plugins in an open one), then:"
else
  echo "Done, except the settings merge, which failed (see above): ~/.claude/settings.json is unchanged."
  echo "Fix it, or merge user/settings.snippet.json by hand, then run this again. Meanwhile start a new session"
  echo "(or run /reload-plugins in an open one), then:"
fi
echo "  harness-projects discover      # find your repos"
echo "  /harness:standup               # the cross-project brief"
echo "  claude agents                  # the fleet console, in a terminal"
echo
echo "Once, for /harness:work --api runs billed to the API key: store the API key in your login keychain with"
echo '  security add-generic-password -a "$USER" -s harness-anthropic -w'
echo "It prompts for the key, so the key never touches a command line or your shell history."
echo "Outside Claude Code the tools are in $HERE/plugins/harness/bin (harness-projects discover, for one)."
if [ "$settings_status" -eq 0 ]; then
  exit "$codex_status"
fi
exit "$settings_status"
