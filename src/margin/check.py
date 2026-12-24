"""The program that reads a file's text before margin publishes it (the `[check]` setting).

It gets the text on standard input and answers with its exit: 0 publishes the file, 3 keeps it back and what the program
printed is told to whoever writes the file, and every other end (another exit, a program that is not there, no answer in
time) means that the text was not read. margin knows nothing about what the program looks for. The usual one looks for
passwords and keys.

⭐ A PROGRAM THAT CANNOT RUN KEEPS NOTHING BACK, AND NEVER WITHOUT A WORD. Its files go out as they always did, margin says
that nobody read them, and each one is read as soon as the program answers again.
"""
from __future__ import annotations

import subprocess

KEEPS_BACK = 3
#: a busy machine takes seconds to start a program, and a pass must not wait for one for ever
TIMEOUT_S = 60


class TextCheck:
    """One program for one pass. After it could not run once, it is not started again in that pass."""

    def __init__(self, command: list[str], timeout: float = TIMEOUT_S):
        self.command, self.timeout = list(command), timeout
        self.down: str | None = None           # why it could not run, in words
        self.kind: str | None = None           # and which kind of failure that is, the same one on every pass
        self.answered = False                  # it ran and answered at least once
        self.unread: list[str] = []            # the files that went out without being read

    def read(self, path: str, text: str) -> tuple[str, str]:
        """("clean", ""), ("held", what the program said) or ("unread", why)."""
        if self.down:
            return "unread", self.down
        try:
            p = subprocess.run([a.replace("{path}", path) for a in self.command], input=text, text=True, encoding="utf-8",
                               errors="replace", capture_output=True, timeout=self.timeout)
        except (OSError, subprocess.SubprocessError) as e:
            self.kind = type(e).__name__
            self.down = ("it gave no answer in " + f"{self.timeout:g} s" if isinstance(e, subprocess.TimeoutExpired)
                         else f"{self.kind}: {e}")
            return "unread", self.down
        self.answered = p.returncode in (0, KEEPS_BACK)
        if p.returncode == 0:
            return "clean", ""
        if p.returncode == KEEPS_BACK:
            return "held", " ".join(p.stdout.split())[:900] or "the check named no line"
        why = " ".join((p.stderr or p.stdout).split())[-200:]
        self.kind = f"exit {p.returncode}"
        self.down = self.kind + (f", {why}" if why else "")
        return "unread", self.down
