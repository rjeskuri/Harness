"""Command-line policy for Harness-launched Codex processes."""
from __future__ import annotations


def exec_prefix(executable="codex"):
    """Global CLI flags go before exec. Each caller supplies the permissions for its role."""
    return [executable, "--no-daemon", "-a", "never", "exec"]
