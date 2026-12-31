"""The pane of harness-manager, `list --watch` (#915): it draws the list again every few seconds from what this Mac
knows, over a reading of GitHub that a thread makes anew every few minutes and at the key `r`. `q` and Ctrl-C end it.

In a terminal it has a screen of its own and reads single keys. When its output is no terminal it prints one draw after
the other, in the size that LINES and COLUMNS give. HARNESS_MANAGER_WAITS has the seconds between two draws and between
two readings; those waits are real time, while each age comes from work_core's now(). Contract:
docs/contracts/bin-tools.md, harness-manager.

Standard library only; works with the python3 from Xcode's command line tools (3.9) or newer.
"""

from __future__ import annotations

import contextlib
import io
import os
import select
import signal
import sys
import termios
import threading
import time
import tty

from harness_lib import manager
from harness_lib.cli import Problem
from harness_lib.registry import load_registry
from harness_lib.text import parse_iso

WAITS = "5,300"     # seconds between two draws, and between two readings of GitHub
ENDS = (signal.SIGHUP, signal.SIGQUIT, signal.SIGTERM)


def waits():
    text = os.environ.get("HARNESS_MANAGER_WAITS") or WAITS
    try:
        between_draws, between_readings = map(float, text.split(","))
    except ValueError:
        raise Problem(f"HARNESS_MANAGER_WAITS must be two numbers of seconds, as in {WAITS}, not {text!r}") from None
    return between_draws, between_readings


def write(text):
    sys.stdout.write(text)
    sys.stdout.flush()


@contextlib.contextmanager
def terminal():
    """The terminal with single keys, another screen and no cursor, where there is one. It is as before after every
    exit: an exception, Ctrl-C and the signals that end a program too."""
    def end(number, _):
        sys.exit(128 + number)
    for number in ENDS:
        signal.signal(number, end)
    modes, screen = termios.tcgetattr(0) if os.isatty(0) else None, sys.stdout.isatty()
    try:
        if modes:
            tty.setcbreak(0)
        if screen:
            write("\x1b[?1049h\x1b[?25l")
        yield
    finally:
        for number in (signal.SIGINT, *ENDS):       # nothing stops this half way
            signal.signal(number, signal.SIG_IGN)
        if modes:
            with contextlib.suppress(termios.error):        # the terminal is gone
                termios.tcsetattr(0, termios.TCSADRAIN, modes)
        if screen:
            with contextlib.suppress(OSError):
                write("\x1b[?25h\x1b[?1049l")


def size():
    """(lines, columns), None for one without a limit."""
    if sys.stdout.isatty():
        columns, lines = os.get_terminal_size(sys.stdout.fileno())
    else:
        lines, columns = (int(os.environ.get(name) or 0) for name in ("LINES", "COLUMNS"))
    return lines or None, columns or None


def draw(text):
    write(f"\x1b[H\x1b[J{text}" if sys.stdout.isatty() else f"{text}\n\n")


def read_beside(tool, done):
    """Read GitHub in a thread. The list returned gets the reading, or the error that ended it, and then the pipe `done`
    a byte."""
    found = []

    def read():
        try:
            found.append(manager.read_github(load_registry(), tool, keep=True))
        except Exception as err:
            found.append(err)
        os.write(done, b".")
    threading.Thread(target=read, daemon=True).start()
    return found


def next_key(inputs, seconds):
    """`q` or `r` as soon as it is typed; None after so many seconds, or once a reading is done. `inputs` are the
    standard input, until it ends, and the pipe of the readings."""
    limit = time.monotonic() + seconds
    while True:
        ready = select.select(inputs, [], [], max(0, limit - time.monotonic()))[0]
        if not ready:
            return None
        for source in ready:
            typed = os.read(source, 1024)
            if source != 0:
                return None
            if not typed:
                inputs.remove(0)
            for key in ("q", "r"):
                if key.encode() in typed:
                    return key


def watch(evening):
    """Draw the list until `q` or Ctrl-C."""
    (draw_wait, read_wait), tool, (woken, done) = waits(), manager.asking_tool(), os.pipe()
    reading, key, inputs, said = None, None, [0, woken], io.StringIO()
    # A warning would move the list on the screen, so it becomes a line of it.
    with contextlib.suppress(KeyboardInterrupt), contextlib.redirect_stderr(said), terminal():
        github, since = manager.saved_github(load_registry(), tool, read_wait), time.monotonic()
        if github is None:
            draw("Reading GitHub")
        while key != "q":
            if reading:
                github, reading, since = reading[0], None, time.monotonic()
                if isinstance(github, Exception):
                    raise github
            # The Mac's clock counts too: the other one stands still while the Mac sleeps.
            if reading is None and (key == "r" or github is None or time.monotonic() - since >= read_wait
                                    or manager.seconds_since(parse_iso(github["at"])) >= read_wait):
                reading = read_beside(tool, done)
            if github:
                data = manager.listing(evening, github)
                draw(manager.render(data, *size(), notes=filter(None, manager.clean_lines(said.getvalue()))))
                said.seek(0)
                said.truncate()
            key = next_key(inputs, draw_wait)
