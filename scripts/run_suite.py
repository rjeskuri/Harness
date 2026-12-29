#!/usr/bin/env python3
"""Run the harness test suite across warm persistent worker processes, several at a time.

    python3 scripts/run_suite.py [-j N] [-v] [--isolated] [MODULE ...]

Each test module under plugins/harness/tests runs via unittest from that directory (the same
imports `unittest discover -s plugins/harness/tests` gives it), largest modules first so the
last worker is not left with the biggest one. Warm workers reuse their Python interpreter,
`harness_lib` imports, and compiled CLI bytecode across modules while keeping bytecode in a
temporary PYTHONPYCACHEPREFIX outside the checkout and resetting environment, cwd, signals,
and test/support globals between modules; a worker that exits mid-module is respawned
automatically. Standard library only, Python 3.9+ compatible.
"""
from __future__ import annotations

import argparse
import ast
import functools
import io
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
TESTS = os.path.join(ROOT, "plugins", "harness", "tests")
LIB = os.path.join(ROOT, "plugins", "harness", "lib")
WEIGHTS_PATH = os.path.join(ROOT, "scripts", "suite_weights.json")
CHUNK_RE = re.compile(r"^([^.\[]+)\.([^.\[]+)\[(\d+)/(\d+)\]$")
RAN = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.M)
TALLY = re.compile(r"\b(failures|errors|skipped|expected failures|unexpected successes)=(\d+)")
SIGNALS = tuple(
    getattr(signal, name)
    for name in ("SIGALRM", "SIGTERM", "SIGHUP", "SIGINT")
    if hasattr(signal, name)
)


def default_jobs() -> int:
    cpus = os.cpu_count() or 2
    return min(16, max(2, cpus * 2))


def modules(names: list[str]) -> list[str]:
    if names:
        return [n[:-3] if n.endswith(".py") else os.path.basename(n) for n in names]
    found = [f[:-3] for f in os.listdir(TESTS) if f.startswith("test_") and f.endswith(".py")]
    # Largest file first: the best cheap guess at the longest run.
    return sorted(found, key=lambda m: -os.path.getsize(os.path.join(TESTS, m + ".py")))


def load_weights(path: str = WEIGHTS_PATH) -> dict[str, float]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return {str(k): float(v) for k, v in data.items() if isinstance(v, (int, float)) and v >= 0}
    except (OSError, ValueError):
        pass
    return {}


def _base_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


@functools.lru_cache(maxsize=None)
def _analyze_module_ast(mod_name: str) -> tuple[bool, list[tuple[str, list[str]]]]:
    """Inspect `<TESTS>/<mod_name>.py` via AST; return `(splittable, [(class_name, sorted_test_methods)])`."""
    path = os.path.join(TESTS, mod_name + ".py")
    try:
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), path)
    except (OSError, SyntaxError):
        return False, []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "load_tests":
            return False, []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "setUpModule":
            # Modules that run all scenarios once inside setUpModule (e.g. test_canary's ThreadPoolExecutor)
            # multiply total CPU time if chunked across workers; keep them as a single target.
            for sub in ast.walk(node):
                if isinstance(sub, ast.Attribute) and sub.attr in ("ThreadPoolExecutor", "ProcessPoolExecutor"):
                    return False, []
                if isinstance(sub, ast.Name) and sub.id in ("ThreadPoolExecutor", "ProcessPoolExecutor"):
                    return False, []

    # Reject dynamic test_* injection via setattr.
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "setattr":
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                if node.args[1].value.startswith("test_"):
                    return False, []

    class_nodes: dict[str, ast.ClassDef] = {}
    class_methods: dict[str, list[str]] = {}
    class_bases: dict[str, list[str]] = {}
    top_test_ids: set[int] = set()

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            class_nodes[node.name] = node
            meths = sorted(
                ch.name for ch in node.body
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) and ch.name.startswith("test_")
            )
            class_methods[node.name] = meths
            for ch in node.body:
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) and ch.name.startswith("test_"):
                    top_test_ids.add(id(ch))
            class_bases[node.name] = [b for b in (_base_name(x) for x in node.bases) if b]

    # Ensure no test_* function lives outside top-level ClassDefs.
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            if id(node) not in top_test_ids:
                return False, []

    # Find classes subclassed within the same file.
    subclassed_locally: set[str] = set()
    for bases in class_bases.values():
        for b in bases:
            if b in class_nodes:
                subclassed_locally.add(b)

    # If any locally-subclassed class defines test_* methods, keep module indivisible to avoid duplicate/missed runs.
    for b in subclassed_locally:
        if class_methods.get(b):
            return False, []

    leaves: list[tuple[str, list[str]]] = []
    for cname, meths in class_methods.items():
        if cname in subclassed_locally:
            continue
        if meths:
            leaves.append((cname, meths))
        else:
            # A leaf class with 0 direct test_* methods inheriting from an external base might inherit tests.
            external_bases = [b for b in class_bases[cname] if b not in class_nodes and b not in ("object", "TestCase")]
            if external_bases:
                return False, []

    return bool(leaves), leaves


def _class_methods_for(mod_name: str, cls_name: str) -> list[str]:
    _, leaves = _analyze_module_ast(mod_name)
    for cname, meths in leaves:
        if cname == cls_name:
            return meths
    return []


def discover_targets(
    names: list[str],
    *,
    weights: dict[str, float] | None = None,
    split_classes: bool = False,
) -> list[str]:
    base_mods = modules(names)
    if not split_classes:
        return base_mods
    wmap = weights if weights is not None else load_weights()
    targets: list[str] = []
    for mod in base_mods:
        splittable, leaves = _analyze_module_ast(mod)
        if not splittable:
            targets.append(mod)
            continue
        mod_w = float(wmap.get(mod, 5.0))
        total_meths = sum(len(ms) for _, ms in leaves)
        for cls_name, meths in leaves:
            cls_key = f"{mod}.{cls_name}"
            cls_w = float(wmap.get(cls_key, mod_w * (len(meths) / max(1, total_meths))))
            if cls_w >= 28.0 and len(meths) >= 3:
                chunks = min(6, len(meths), max(2, math.ceil(cls_w / 20.0)))
                for idx in range(1, chunks + 1):
                    targets.append(f"{cls_key}[{idx}/{chunks}]")
            elif len(leaves) >= 2:
                targets.append(cls_key)
            else:
                targets.append(mod)
    return targets


def target_weight(target: str, weights: dict[str, float] | None = None) -> float:
    wmap = weights or {}
    if target in wmap:
        return float(wmap[target])
    m = CHUNK_RE.match(target)
    if m:
        mod, cls_name, _idx, total = m.group(1), m.group(2), int(m.group(3)), int(m.group(4))
        cls_key = f"{mod}.{cls_name}"
        if cls_key in wmap:
            return float(wmap[cls_key]) / max(1, total)
        _, leaves = _analyze_module_ast(mod)
        total_meths = sum(len(ms) for _, ms in leaves)
        cls_meths = next((len(ms) for c, ms in leaves if c == cls_name), 1)
        mod_w = float(wmap.get(mod, 5.0))
        return (mod_w * (cls_meths / max(1, total_meths))) / max(1, total)
    if "." in target:
        mod, cls_name = target.split(".", 1)
        _, leaves = _analyze_module_ast(mod)
        total_meths = sum(len(ms) for _, ms in leaves)
        cls_meths = next((len(ms) for c, ms in leaves if c == cls_name), 1)
        mod_w = float(wmap.get(mod, 5.0))
        return mod_w * (cls_meths / max(1, total_meths))
    return float(wmap.get(target, 5.0))


def parse_shard(spec: str) -> tuple[int, int]:
    parts = spec.strip().split("/")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"invalid --shard {spec!r}; expected K/N (e.g. 1/8)")
    idx, total = int(parts[0]), int(parts[1])
    if total < 1 or idx < 1 or idx > total:
        raise ValueError(f"invalid --shard {spec!r}; require 1 <= K <= N")
    return idx, total


def select_shard(
    targets: list[str],
    shard_index: int,
    shard_count: int,
    weights: dict[str, float] | None = None,
) -> list[str]:
    if shard_count < 1 or shard_index < 1 or shard_index > shard_count:
        raise ValueError(f"invalid shard {shard_index}/{shard_count}")
    wmap = weights if weights is not None else load_weights()
    scored = sorted(
        ((target_weight(t, wmap), t) for t in targets),
        key=lambda item: (-item[0], item[1]),
    )
    loads = [0.0] * shard_count
    buckets: list[list[str]] = [[] for _ in range(shard_count)]
    for w, target in scored:
        best = min(range(shard_count), key=lambda i: (loads[i], i))
        buckets[best].append(target)
        loads[best] += w
    return buckets[shard_index - 1]


def expand_target_names(target: str) -> list[str]:
    m = CHUNK_RE.match(target)
    if not m:
        return [target]
    mod, cls_name, idx, total = m.group(1), m.group(2), int(m.group(3)), int(m.group(4))
    meths = _class_methods_for(mod, cls_name)
    chunk = meths[idx - 1 :: total]
    return [f"{mod}.{cls_name}.{meth}" for meth in chunk]


def load_target_suite(target: str) -> unittest.TestSuite:
    names = expand_target_names(target)
    if len(names) == 1:
        return unittest.defaultTestLoader.loadTestsFromName(names[0])
    return unittest.defaultTestLoader.loadTestsFromNames(names)


def _worker_env(pycache_dir: str) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env["PYTHONPYCACHEPREFIX"] = pycache_dir
    return env


def run_module_isolated(module: str, verbose: bool, pycache_dir: str) -> dict:
    started = time.monotonic()
    names = expand_target_names(module)
    argv = [sys.executable, "-m", "unittest"] + (["-v"] if verbose else []) + names
    env = _worker_env(pycache_dir)
    try:
        proc = subprocess.run(argv, cwd=TESTS, capture_output=True, text=True, errors="replace", env=env)
        output, code = proc.stdout + proc.stderr, proc.returncode
    except OSError as exc:
        output, code = f"{module}: could not run: {exc}\n", 1
    ran = RAN.search(output)
    tally = {k: int(v) for k, v in TALLY.findall(output)}
    ok = code == 0 and ran is not None
    return {
        "module": module,
        "ok": ok,
        "output": output,
        "seconds": time.monotonic() - started,
        "tests": int(ran.group(1)) if ran else 0,
        "tally": tally,
    }


def _reset_between_modules(tests_real: str, pycache_dir: str) -> None:
    gs = sys.modules.get("gitrepo_support")
    if gs is not None:
        fakegh_exes = getattr(gs, "_FAKEGH_EXES", None)
        if isinstance(fakegh_exes, dict):
            fakegh_exes.clear()
        inproc_tools = getattr(gs, "_INPROC_TOOLS", None)
        if isinstance(inproc_tools, dict):
            inproc_tools.clear()
            reg_defaults = getattr(gs, "_register_default_inproc_tools", None)
            if callable(reg_defaults):
                reg_defaults()
            else:
                real_board = getattr(gs, "_REAL_BOARD_BIN", None)
                board_runner = getattr(gs, "_run_real_board_inproc", None)
                if real_board and board_runner:
                    inproc_tools[os.path.realpath(real_board)] = board_runner
                    inproc_tools[os.path.abspath(real_board)] = board_runner
        clear_fn = getattr(gs, "_clear_harness_lib_caches", None)
        if callable(clear_fn):
            clear_fn()
        install_fn = getattr(gs, "_install_inproc_hooks", None)
        if callable(install_fn):
            install_fn(import_if_needed=False)

    for name, mod in list(sys.modules.items()):
        if name in ("gitrepo_support", "inproc_runner") or name == "harness_lib" or name.startswith("harness_lib."):
            continue
        mfile = getattr(mod, "__file__", None)
        if isinstance(mfile, str):
            real_m = os.path.realpath(mfile)
            if real_m == tests_real or real_m.startswith(tests_real + os.sep):
                del sys.modules[name]
        elif name.startswith("test_"):
            del sys.modules[name]

    sys.pycache_prefix = pycache_dir
    sys.dont_write_bytecode = False


def leave_with_the_runner(runner: int, me: int, getppid=os.getppid, killpg=os.killpg, sleep=time.sleep) -> None:
    """A worker's watch, in a thread of its own: a runner killed outright ends no worker, and a module can take minutes.
    The functions are bound here because a test may replace them in their modules."""
    signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())  # signals are for the thread that runs the module
    while getppid() == runner:
        sleep(1)
    killpg(me, signal.SIGTERM)
    sleep(2)
    killpg(me, signal.SIGKILL)


def worker_loop(pycache_dir: str, runner: int) -> int:
    """Persistent warm worker reading JSON requests on duplicated fd 0 and writing JSON results on duplicated fd 1."""
    in_fd = os.dup(0)
    out_fd = os.dup(1)
    os.set_inheritable(in_fd, False)
    os.set_inheritable(out_fd, False)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    proto_in = os.fdopen(in_fd, "r", encoding="utf-8")
    proto_out = os.fdopen(out_fd, "w", encoding="utf-8", buffering=1)
    threading.Thread(target=leave_with_the_runner, args=(runner, os.getpid()), daemon=True).start()

    tests_real = os.path.realpath(TESTS)
    os.chdir(TESTS)
    sys.pycache_prefix = pycache_dir
    sys.dont_write_bytecode = False
    base_path = [TESTS] + ([LIB] if os.path.isdir(LIB) and LIB not in sys.path else []) + [
        p for p in sys.path if p != TESTS
    ]
    sys.path[:] = list(base_path)
    base_env = dict(os.environ)
    base_handlers = {sig: signal.getsignal(sig) for sig in SIGNALS}

    # Pre-warm gitrepo_support and harness_lib if present.
    try:
        if os.path.isfile(os.path.join(TESTS, "gitrepo_support.py")):
            import gitrepo_support  # noqa: F401
    except Exception:
        pass

    for line in proto_in:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        module_name = req["module"]
        verbose = bool(req.get("verbose"))
        started = time.monotonic()

        cap_fd, cap_path = tempfile.mkstemp(prefix="harness-worker-cap-")
        os.dup2(cap_fd, 1)
        os.dup2(cap_fd, 2)
        os.close(cap_fd)

        buf = io.StringIO()
        saved_streams = (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__, sys.stdin)
        stdin_empty = io.StringIO("")
        sys.stdout = sys.stderr = sys.__stdout__ = sys.__stderr__ = buf
        sys.stdin = stdin_empty

        code = 0
        try:
            _reset_between_modules(tests_real, pycache_dir)
            os.chdir(TESTS)
            os.environ.clear()
            os.environ.update(base_env)
            sys.path[:] = list(base_path)

            suite = load_target_suite(module_name)
            runner = unittest.TextTestRunner(stream=buf, verbosity=2 if verbose else 1)
            res = runner.run(suite)
            code = 0 if res.wasSuccessful() else 1
        except SystemExit as exc:
            if exc.code is None or exc.code == 0:
                code = 0
            else:
                if not isinstance(exc.code, int):
                    buf.write(f"{exc.code}\n")
                code = exc.code if isinstance(exc.code, int) else 1
        except BaseException:
            buf.write(traceback.format_exc())
            code = 1
        finally:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os.dup2(devnull, 1)
            os.dup2(devnull, 2)
            sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__, sys.stdin = saved_streams
            os.chdir(TESTS)
            os.environ.clear()
            os.environ.update(base_env)
            sys.path[:] = list(base_path)
            sys.pycache_prefix = pycache_dir
            sys.dont_write_bytecode = False
            if hasattr(signal, "setitimer"):
                signal.setitimer(signal.ITIMER_REAL, 0)
            for sig, handler in base_handlers.items():
                if handler is not None:
                    try:
                        signal.signal(sig, handler)
                    except (OSError, ValueError):
                        pass

        try:
            with open(cap_path, encoding="utf-8", errors="replace") as fh:
                fd_out = fh.read()
        except OSError:
            fd_out = ""
        finally:
            try:
                os.unlink(cap_path)
            except OSError:
                pass

        output = fd_out + buf.getvalue()
        ran = RAN.search(output)
        tally = {k: int(v) for k, v in TALLY.findall(output)}
        ok = code == 0 and ran is not None
        reply = {
            "module": module_name,
            "ok": ok,
            "output": output,
            "seconds": time.monotonic() - started,
            "tests": int(ran.group(1)) if ran else 0,
            "tally": tally,
        }
        proto_out.write(json.dumps(reply) + "\n")
        proto_out.flush()

    os.close(devnull)
    return 0


class WarmWorker:
    def __init__(self, pycache_dir: str) -> None:
        self.pycache_dir = pycache_dir
        self.proc: subprocess.Popen | None = None
        self.stopped = False
        self.lock = threading.RLock()  # a signal can stop the workers while a pool thread starts one
        self._spawn()

    def _spawn(self) -> None:
        with self.lock:
            if self.stopped:
                return
            self.proc = subprocess.Popen(
                [sys.executable, os.path.realpath(__file__), "--worker", self.pycache_dir, str(os.getpid())],
                cwd=TESTS,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
                env=_worker_env(self.pycache_dir),
            )

    def run(self, module: str, verbose: bool) -> dict:
        started = time.monotonic()
        if not self.stopped and (self.proc is None or self.proc.poll() is not None):
            self.close()
            self._spawn()
        proc = None if self.stopped else self.proc
        line = ""
        if proc is not None:
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(json.dumps({"module": module, "verbose": verbose}) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
            except (OSError, ValueError):  # ValueError: stop_workers() has closed the pipe
                line = ""
        if line:
            try:
                return json.loads(line)
            except ValueError:
                pass
        # Worker crashed or exited (e.g. os._exit or SIGKILL inside module): harvest stderr & respawn for future tasks.
        err_tail = ""
        if proc is not None:
            try:
                proc.wait(timeout=2)
            except subprocess.SubprocessError:
                pass
            if proc.stderr is not None:
                try:
                    err_tail = proc.stderr.read()
                except (OSError, ValueError):
                    pass
            rc = proc.returncode
        else:
            rc = -1
        self.close()
        return {
            "module": module,
            "ok": False,
            "output": (err_tail or f"{module}: warm worker exited unexpectedly with status {rc}\n"),
            "seconds": time.monotonic() - started,
            "tests": 0,
            "tally": {},
        }

    def close(self) -> None:
        end_processes([self])
        self.proc = None


def signal_group(proc: subprocess.Popen, signum: int) -> None:
    """To the worker and what its module started in its process group, or else to the worker alone."""
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signum)
        except OSError:
            try:
                proc.send_signal(signum)
            except OSError:
                pass


def end_processes(workers: list[WarmWorker]) -> None:
    """End the workers' processes: SIGTERM to all of them, one wait for all, then SIGKILL to what is left."""
    procs = []
    for w in workers:
        with w.lock:  # held while a pool thread starts the process
            proc = w.proc  # read once: a pool thread may take it away
        if proc is not None:
            procs.append(proc)
            signal_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + 2
    for proc in procs:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            signal_group(proc, signal.SIGKILL)
    # The pipes come last: closing one that a pool thread is reading waits for that read, which ends with the worker.
    for proc in procs:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def stop_workers(workers: list[WarmWorker]) -> None:
    """End the workers for good: a module that still waits for one of them is not run."""
    for w in workers:
        w.stopped = True
    end_processes(workers)


def run_warm_pool(todo: list[str], jobs: int, verbose: bool, pycache_dir: str):
    if not todo:
        return
    n_workers = min(len(todo), max(1, jobs))
    workers = [WarmWorker(pycache_dir) for _ in range(n_workers)]
    stops = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP", "SIGINT") if hasattr(signal, name)]
    previous = {sig: signal.getsignal(sig) for sig in stops}
    stopping = False

    def _on_signal(signum, _frame):
        nonlocal stopping
        if stopping:
            return  # a second Ctrl-C must not cut the clean-up short
        stopping = True
        stop_workers(workers)
        raise SystemExit(128 + signum)

    for sig in stops:
        signal.signal(sig, _on_signal)
    available: queue.Queue[WarmWorker] = queue.Queue()
    for w in workers:
        available.put(w)
    results_q: queue.Queue[tuple[int, dict]] = queue.Queue()

    def _task(idx: int, mod: str) -> None:
        w = available.get()
        try:
            res = w.run(mod, verbose)
        finally:
            available.put(w)
        results_q.put((idx, res))

    try:
        threads = []
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            for idx, mod in enumerate(todo):
                threads.append(pool.submit(_task, idx, mod))
            delivered = 0
            pending_by_idx: dict[int, dict] = {}
            next_idx = 0
            while delivered < len(todo):
                idx, res = results_q.get()
                pending_by_idx[idx] = res
                delivered += 1
                while next_idx in pending_by_idx:
                    yield pending_by_idx.pop(next_idx)
                    next_idx += 1
    finally:
        stop_workers(workers)
        for sig, handler in previous.items():
            if handler is not None:
                signal.signal(sig, handler)


def main() -> int:
    if len(sys.argv) >= 4 and sys.argv[1] == "--worker":
        return worker_loop(sys.argv[2], int(sys.argv[3]))

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("modules", nargs="*", help="test modules to run (default: every test_*.py)")
    parser.add_argument("-j", "--jobs", type=int, default=default_jobs(), help="modules at a time")
    parser.add_argument("-v", "--verbose", action="store_true", help="pass -v to unittest")
    parser.add_argument("--isolated", action="store_true", help="run each module in its own cold subprocess")
    parser.add_argument("--shard", metavar="K/N", help="run shard K of N (1-indexed) using timing-balanced class splitting")
    parser.add_argument("--list-targets", action="store_true", help="print selected test targets and exit 0")
    parser.add_argument("--dump-timings", metavar="PATH", help="write measured per-target timings JSON to PATH")
    args = parser.parse_args()

    weights = load_weights()
    if args.shard:
        try:
            shard_idx, shard_total = parse_shard(args.shard)
        except ValueError as exc:
            sys.stderr.write(f"run_suite.py: {exc}\n")
            return 2
        all_targets = discover_targets(args.modules, weights=weights, split_classes=True)
        todo = select_shard(all_targets, shard_idx, shard_total, weights)
    else:
        todo = discover_targets(args.modules, weights=weights, split_classes=False)

    if args.list_targets:
        for t in todo:
            print(t)
        return 0
    started = time.monotonic()
    results = []
    pycache_dir = tempfile.mkdtemp(prefix="harness-suite-pycache-")
    try:
        if args.isolated:
            with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
                stream = pool.map(lambda m: run_module_isolated(m, args.verbose, pycache_dir), todo)
                for result in stream:
                    results.append(result)
                    _print_module_result(result)
        else:
            for result in run_warm_pool(todo, max(1, args.jobs), args.verbose, pycache_dir):
                results.append(result)
                _print_module_result(result)
    finally:
        shutil.rmtree(pycache_dir, ignore_errors=True)

    if args.dump_timings:
        timings = {r["module"]: round(r["seconds"], 2) for r in results}
        with open(args.dump_timings, "w", encoding="utf-8") as fh:
            json.dump(timings, fh, indent=2, sort_keys=True)
            fh.write("\n")

    total = sum(r["tests"] for r in results)
    counts: dict[str, int] = {}
    for r in results:
        for k, v in r["tally"].items():
            counts[k] = counts.get(k, 0) + v
    failed = [r["module"] for r in results if not r["ok"]]
    print()
    print(f"Ran {total} tests in {time.monotonic() - started:.1f}s across {len(results)} modules, {args.jobs} at a time")
    if failed:
        parts = [f"{k}={v}" for k, v in counts.items() if k in ("failures", "errors") and v]
        broken = [
            m for m in failed
            if not any(k in ("failures", "errors") for k in next(r for r in results if r["module"] == m)["tally"])
        ]
        if broken:
            parts.append("could not run=" + ",".join(broken))
        print(f"FAILED ({', '.join(parts)})")
        return 1
    skipped = counts.get("skipped", 0)
    print("OK" + (f" (skipped={skipped})" if skipped else ""))
    return 0


def _print_module_result(result: dict) -> None:
    if result["ok"]:
        skipped = result["tally"].get("skipped", 0)
        extra = f", {skipped} skipped" if skipped else ""
        print(f"{result['module']:44s} {result['tests']:5d} tests {result['seconds']:7.1f}s  ok{extra}", flush=True)
    else:
        print(f"{result['module']:44s} {result['tests']:5d} tests {result['seconds']:7.1f}s  FAILED", flush=True)
        print(result["output"].rstrip(), flush=True)
        print("-" * 70, flush=True)


if __name__ == "__main__":
    sys.exit(main())
