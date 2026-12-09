"""In-process CLI execution driver for `harness-work` and `harness-pr` (#803).

Loads each stock entrypoint once per worker process and invokes `harness_lib.cli.run_main`
directly inside an isolated env/cwd/argv/stdio/signal/cache frame, skipping per-invocation
subprocess forks and per-call `exec()` recompilation while falling back automatically to
real subprocess execution whenever process-level semantics are required.
"""
from __future__ import annotations

import builtins
import contextlib
import io
import os
import signal
import sys
import types
import warnings
from unittest import mock

import gitrepo_support

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
_LIB_DIR = os.path.join(_PLUGIN_DIR, "lib")
WORK_BIN = os.path.join(_PLUGIN_DIR, "bin", "harness-work")
PR_BIN = os.path.join(_PLUGIN_DIR, "bin", "harness-pr")

_STOCK_PROGS: dict[str, str] = {
    os.path.realpath(WORK_BIN): "harness-work",
    os.path.realpath(PR_BIN): "harness-pr",
}
_LOADED: dict[str, tuple[tuple[int, int], types.ModuleType]] = {}


def can_run_inproc(tool_path, args=(), env: dict | None = None, stdin: str | None = None) -> bool:
    """Return True iff `tool_path` with `args` and `env` can safely execute in-process."""
    del stdin  # reserved for future checks
    run_env = os.environ if env is None else env
    if run_env.get("HARNESS_TEST_SUBPROCESS"):
        return False
    real_path = os.path.realpath(str(tool_path))
    prog = _STOCK_PROGS.get(real_path)
    if prog is None:
        return False
    if run_env.get("PYTHONPATH"):
        return False
    if run_env.get("SMOKE_KILL") or run_env.get("LIVEGH_SCENARIO"):
        return False

    argv = [str(a) for a in args]
    if prog == "harness-work":
        if argv[:1] == ["cloud"] or argv[:2] == ["role", "start"]:
            return False
        if argv[:1] == ["dispatch"] and "--dry-run" not in argv:
            if any(
                a == "--api"
                or "headless" in a
                or a.startswith("--defer-after")
                or a == "--handoff-worker"
                for a in argv
            ):
                return False
            if run_env.get("HARNESS_DRIVER") in ("codex", "gemini"):
                return False
    return True


def _load_stock_module(real_path: str) -> types.ModuleType:
    st = os.stat(real_path)
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _LOADED.get(real_path)
    if cached is not None and cached[0] == stamp:
        return cached[1]

    if _LIB_DIR not in sys.path:
        sys.path.insert(0, _LIB_DIR)

    prog = _STOCK_PROGS[real_path]
    mod = types.ModuleType(f"_harness_inproc_{prog.replace('-', '_')}")
    mod.__dict__.update(
        __file__=real_path,
        __builtins__=builtins,
        __cached__=None,
        __loader__=None,
        __package__=None,
        __spec__=None,
    )
    code = gitrepo_support._code(real_path)
    exec(code, mod.__dict__)
    _LOADED[real_path] = (stamp, mod)
    return mod


def run_cli(tool_path, args=(), stdin: str = "", cwd=None, env: dict | None = None):
    """Run stock `harness-work` or `harness-pr` in-process with full state restoration."""
    path = str(tool_path)
    real_path = os.path.realpath(path)
    prog = _STOCK_PROGS.get(real_path)
    if prog is None:
        return gitrepo_support.run_in_process(path, args=args, stdin=stdin, cwd=cwd, env=env)

    if _LIB_DIR not in sys.path:
        sys.path.insert(0, _LIB_DIR)

    src_env = os.environ if env is None else env
    run_env = {
        str(k): os.fspath(v) if isinstance(v, os.PathLike) else str(v)
        for k, v in src_env.items()
    }
    argv = [path, *(str(a) for a in args)]

    gitrepo_support._clear_harness_lib_caches()
    gitrepo_support._install_inproc_hooks(import_if_needed=True)
    mod = _load_stock_module(real_path)
    from harness_lib.cli import run_main

    out, err = io.StringIO(), io.StringIO()
    stdin_file = io.TextIOWrapper(io.BytesIO((stdin or "").encode("utf-8")), encoding="utf-8")
    status = 0
    try:
        here = os.getcwd()
    except OSError:
        here = None
    handlers = {sig: signal.getsignal(sig) for sig in gitrepo_support._SIGNALS}
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, run_env, clear=True))
            stack.enter_context(mock.patch.object(sys, "stdin", stdin_file))
            stack.enter_context(mock.patch.object(sys, "argv", argv))
            for name, stream in (
                ("stdout", out),
                ("stderr", err),
                ("__stdout__", out),
                ("__stderr__", err),
            ):
                stack.enter_context(mock.patch.object(sys, name, stream))
            stack.enter_context(warnings.catch_warnings())
            warnings.resetwarnings()
            for action, category, module in reversed(gitrepo_support._STOCK_WARNINGS):
                warnings.filterwarnings(action, category=category, module=module)
            if cwd is not None:
                os.chdir(str(cwd))
            try:
                run_main(prog, mod.main)
            except SystemExit as exc:
                if exc.code is None or isinstance(exc.code, int):
                    status = exc.code or 0
                else:
                    err.write(f"{exc.code}\n")
                    status = 1
    finally:
        gitrepo_support._clear_harness_lib_caches()
        if here is not None and os.path.isdir(here):
            os.chdir(here)
        if hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)
        for sig, handler in handlers.items():
            if handler is not None:
                signal.signal(sig, handler)
    return types.SimpleNamespace(
        returncode=status, stdout=out.getvalue(), stderr=err.getvalue()
    )
