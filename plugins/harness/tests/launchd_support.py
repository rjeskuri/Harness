"""The published plugin in a temporary HOME, for the tests of every tool's `--install-launchd` (#838). Not collected.

`publish(home)` is what scripts/install.sh leaves there: a dated release, the active-plugin link to it and the
~/.local/bin links. `starts(home, tool)` lists the ways a published tool is started, none of which may show in the
LaunchAgent: its program is `linked(home, tool)`, whichever file ran.
"""
from __future__ import annotations

import os
import sys

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(PLUGIN))
LIB = os.path.join(PLUGIN, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

from harness_lib import active_plugin  # noqa: E402


def harness_root(home):
    return os.path.join(home, ".claude", "harness")


def linked(home, tool):
    """The one program a LaunchAgent of `tool` runs once a release is published, spelled through the link."""
    return os.path.join(harness_root(home), "active-plugin", "bin", tool)


def publish(home):
    """Release this checkout into `home`, with the link and ~/.local/bin; the dated release folder."""
    release = active_plugin.publish_snapshot(REPO, harness_root=harness_root(home), commit_sha="0" * 12)["release_dir"]
    active_plugin.link_local_bin(os.path.join(harness_root(home), "active-plugin", "bin"),
                                 local_bin=os.path.join(home, ".local", "bin"))
    return release


def starts(home, tool):
    """[(how it is started, the script)] for a checkout, the dated release and ~/.local/bin, after publishing."""
    release = publish(home)
    return [("the checkout", os.path.join(PLUGIN, "bin", tool)),
            ("a dated release", os.path.join(release, "bin", tool)),
            ("~/.local/bin", os.path.join(home, ".local", "bin", tool))]
