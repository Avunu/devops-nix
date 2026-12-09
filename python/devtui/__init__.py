"""A development shell's TUI, shared by both products (docs/library.md,
Development shell): the shell's banner, devenv's processes, every command of
the product's command line, and a store for what the product can add.

    devtui SPEC.json [--vars-command PROGRAM] [--var NAME=VALUE]... [--only store]

The spec is devtui.spec's, written by the product at evaluation
(lib.tui.script). `--only store` shows the store alone, without the tabs: a
product's picker for what it adds (`odoo module add` with no arguments). The TUI is a front end: every change it makes is a command
line of the product's own, shown before it runs. It needs a terminal on
stdin and stdout, says so otherwise, and exits when that terminal goes away.

Runs on lib.python.textual, isolated (-I): never in, or with, the
application's environment.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path


def main(argv: Sequence[str], prog: str | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=prog, description="The development shell's TUI."
    )
    parser.add_argument("spec", type=Path, help="the TUI's JSON (devtui.spec)")
    parser.add_argument(
        "--vars-command",
        default="",
        metavar="PROGRAM",
        help="prints NAME=VALUE lines that fill @NAME@; run at start and whenever the stack starts",
    )
    parser.add_argument(
        "--var",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="fill @NAME@ in the spec's strings; repeatable",
    )
    parser.add_argument(
        "--only",
        choices=["store"],
        default="",
        help="show this view alone, without the tabs",
    )
    args = parser.parse_args(argv)
    variables = {}
    for item in args.var:
        name, sep, value = item.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            parser.error(f"--var takes NAME=VALUE, not {item!r}")
        variables[name] = value

    from devtui import spec

    try:
        data = json.loads(args.spec.read_text())
        parsed = spec.load(data, variables)
    except (OSError, ValueError) as exc:
        print(f"{parser.prog}: {args.spec}: {exc}", file=sys.stderr)
        return 1
    from devtui.app import DevTui

    try:
        app = DevTui(data, variables, vars_command=args.vars_command, only=args.only)
    except ValueError as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 2
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            f"{parser.prog}: the menu needs a terminal. Run `{parsed.cli} --help` for the commands.",
            file=sys.stderr,
        )
        return 2
    exit_when_gone(sys.stdin.fileno())
    return app.run() or 0


def exit_when_gone(terminal: int) -> None:
    """End the process once `terminal` is gone, checked every second.

    A terminal closed without its SIGHUP reaching the TUI (the shell went
    first) is hung up: every read returns nothing at once, and textual's input
    thread spins on it at a full core for as long as the app runs. A hung-up
    terminal is no longer a tty to isatty.

    The check is a thread of its own, because textual's event loop can be
    stuck by then: its writes go through a bounded queue, and the thread that
    empties it dies on the hung-up terminal. The process ends at once, without
    textual's shutdown, which only restores the terminal and writes through
    that same queue. The TUI has nothing else to clean up. A command it runs
    in its log screen is in a session of its own (devtui.run) and goes on
    until its next write fails, as it did when a SIGHUP ended the TUI; one it
    runs interactively shares the terminal, and meets the hangup itself.
    """

    def watch() -> None:
        while os.isatty(terminal):
            time.sleep(1)
        os._exit(1)

    threading.Thread(target=watch, name="devtui-terminal", daemon=True).start()
