#!/bin/sh
# Install (or re-install) the harness on this machine: the marketplace, the plugin at user
# scope, the personal CLAUDE.md, the model settings (merged into ~/.claude/settings.json), the
# published release and the daily digest's LaunchAgent. Harness LaunchAgents that are already
# installed are moved to the release's stable link. Safe to run again; each step says what it did.
# With --codex it runs `harness-codex install`; with --gemini it runs `harness-gemini install`;
# with --all it runs both.
set -u
CODEX=0
GEMINI=0
for arg in "$@"; do
  case "$arg" in
    --codex) CODEX=1 ;;
    --gemini) GEMINI=1 ;;
    --all) CODEX=1; GEMINI=1 ;;
    *) echo "usage: sh scripts/install.sh [--codex] [--gemini] [--all]" >&2; exit 2 ;;
  esac
done
# The checkout's canonical path: sh's own pwd repeats the links and capitals the caller's shell came by, and the
# marketplace, the Codex hooks and the rules record this path and compare it as text.
HERE="$(cd "$(dirname "$0")/.." && /bin/pwd -P)"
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

python3 -B - "$HERE" "$HOME/.codex" <<'EOF' || exit 1
from pathlib import Path
import sys

checkout, codex_home = map(Path, sys.argv[1:])
sys.path.insert(0, str(checkout / "plugins/harness/lib"))
from harness_lib.driver_materials import RULES_PATH, MaterialError, install_rules

target = codex_home / RULES_PATH
try:
    status = install_rules(checkout / ".codex" / RULES_PATH, target)
except MaterialError as error:
    sys.exit(str(error))
except OSError as error:
    sys.exit(f"cannot install Codex rules: {error}")
print(f"{target}: {'already up to date' if status == 'unchanged' else 'installed Harness rules'}")
EOF

mkdir -p "$HOME/.claude"
if [ -f "$HOME/.claude/CLAUDE.md" ] && ! cmp -s "$HERE/user/CLAUDE.md" "$HOME/.claude/CLAUDE.md"; then
  backup="CLAUDE.md.bak-$(date +%Y-%m-%d)"
  [ -e "$HOME/.claude/$backup" ] && backup="$backup-$(date +%H%M%S)"      # never overwrite an earlier backup
  cp "$HOME/.claude/CLAUDE.md" "$HOME/.claude/$backup"
  echo "~/.claude/CLAUDE.md: existing file backed up ($backup)"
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

# Atomic versioned active-plugin snapshot (#786): keeps live hooks/tools insulated from branch checkouts.
python3 -B - "$HERE" "$HOME/.claude/harness" <<'EOF' || exit 1
from pathlib import Path
import subprocess
import sys

checkout, harness_root = map(Path, sys.argv[1:])
sys.path.insert(0, str(checkout / "plugins/harness/lib"))
from harness_lib.active_plugin import link_local_bin, publish_snapshot

sha = None
try:
    out = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--short=12", "HEAD"],
                         capture_output=True, text=True, timeout=15)
    if out.returncode == 0:
        sha = out.stdout.strip() or None
except (OSError, subprocess.SubprocessError):
    pass
publish_snapshot(checkout, harness_root=harness_root, commit_sha=sha)
print("~/.claude/harness/active-plugin: published")
link_local_bin(harness_root / "active-plugin" / "bin")
print("~/.local/bin: linked harness-* tools")
EOF

# The installed harness LaunchAgents run through active-plugin (#838); a failure here never fails the install.
python3 -B - "$HERE" <<'EOF' || echo "LaunchAgents: could not check the installed ones (see above)"
from pathlib import Path
import sys

sys.path.insert(0, str(Path(sys.argv[1]) / "plugins/harness/lib"))
from harness_lib.launch_agents import refresh_agents

refresh_agents()
EOF

# The daily digest at 08:30 (a LaunchAgent), only when it is not installed yet; a failure here never fails the
# install. The marker is launch_agents.py's: with it, the next run loads an agent that this one could not load.
digest_label=com.ryaneskuri.harness-digest
if [ ! -e "$HOME/Library/LaunchAgents/$digest_label.plist" ]; then
  reload="$HOME/.claude/harness/launchd-reload"
  mkdir -p "$reload" && : >"$reload/$digest_label"
  if "$HERE/plugins/harness/bin/harness-digest" --install-launchd; then
    rm -f "$reload/$digest_label"
  else
    echo "harness-digest: the LaunchAgent is not loaded; run $HERE/plugins/harness/bin/harness-digest --install-launchd again later"
  fi
fi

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

# --gemini: the Gemini (agy) side, after Claude (and optional Codex) steps; a failure here fails the install at the end.
gemini_status=0
if [ "$GEMINI" -eq 1 ]; then
  gemini_bin="$HOME/.claude/harness/active-plugin/bin/harness-gemini"
  if [ ! -x "$gemini_bin" ]; then
    gemini_bin="$HERE/plugins/harness/bin/harness-gemini"
  fi
  "$gemini_bin" install || gemini_status=$?
  if [ "$gemini_status" -eq 0 ]; then
    echo "Gemini: run harness-gemini canary and harness-gemini verify-writer --repo <checkout>"
  else
    echo "Gemini: harness-gemini install failed (see above); fix it and run $gemini_bin install"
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
if [ "$settings_status" -ne 0 ]; then
  exit "$settings_status"
fi
if [ "$codex_status" -ne 0 ]; then
  exit "$codex_status"
fi
exit "$gemini_status"
