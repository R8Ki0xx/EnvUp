"""Terminal output. In ``--json`` mode stdout carries exactly one JSON document."""

from __future__ import annotations

import json
import sys
from typing import Any

from rich.console import Console
from rich.markup import escape

from envup.errors import EnvUpError
from envup.i18n import t


def force_utf8() -> None:
    """Avoid mojibake / encode errors on Windows code pages."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def stdin_is_terminal() -> bool:
    """Is there a person who can answer a question?"""
    stream = sys.stdin
    if stream is None or not stream.isatty():
        return False
    if sys.platform == "win32":
        # Windows also reports the NUL device as a tty; only a console has a mode.
        import ctypes
        import msvcrt

        try:
            handle = msvcrt.get_osfhandle(stream.fileno())
        except (OSError, ValueError):
            return False
        mode = ctypes.c_uint32()
        kernel32 = ctypes.windll.kernel32
        return bool(kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))
    return True


class Output:
    def __init__(self, *, json_mode: bool = False, verbose: bool = False):
        self.json_mode = json_mode
        self.verbose = verbose
        # Human readable text moves to stderr when stdout is reserved for JSON.
        self.console = Console(stderr=json_mode, highlight=False, soft_wrap=True)

    def print(self, *objects: Any) -> None:
        self.console.print(*objects)

    def text(self, message: str, style: str | None = None) -> None:
        """Print a plain string; rich markup inside it is not interpreted."""
        self.console.print(escape(message), style=style, emoji=False)

    def info(self, message: str) -> None:
        self.text(message)

    def step(self, message: str) -> None:
        self.text(f"▶ {message}", "bold cyan")

    def success(self, message: str) -> None:
        self.text(f"✔ {message}", "green")

    def warn(self, message: str) -> None:
        self.text(f"! {message}", "yellow")

    def fail(self, message: str) -> None:
        self.text(f"✘ {message}", "red")

    def debug(self, message: str) -> None:
        if self.verbose:
            self.text(message, "dim")

    def stream(self, line: str) -> None:
        """Pass through one line of subprocess output."""
        self.text(line, "dim")

    def error(self, error: EnvUpError) -> None:
        self.fail(f"{t('common.what')}{error.what}")
        if error.why:
            self.text(f"  {t('common.why')}{error.why}")
        if error.next_step:
            self.text(f"  {t('common.next')}{error.next_step}", "cyan")

    @property
    def interactive(self) -> bool:
        return not self.json_mode and stdin_is_terminal()

    def confirm(self, question: str, *, default: bool = False) -> bool:
        """Ask a yes/no question. Without a terminal the answer is always no."""
        if not self.interactive:
            return False
        suffix = " [Y/n] " if default else " [y/N] "
        try:
            answer = self.console.input(escape(question + suffix)).strip().lower()
        except EOFError:
            return False
        if not answer:
            return default
        return answer in ("y", "yes", "是")

    def emit_json(self, payload: Any) -> None:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")
        sys.stdout.flush()
