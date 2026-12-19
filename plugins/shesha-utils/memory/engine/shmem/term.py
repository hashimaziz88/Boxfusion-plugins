"""Terminal plumbing shared by every command: exit codes, safe output streams, one-line errors and the colour rule.

Standard library only. Hooks never come through here (adapters import engine modules directly), so nothing in this
file can slow a hook down or make one fail.
"""
from __future__ import annotations

import os
import sys

EXIT_OK = 0           # done
EXIT_FAIL = 1         # something to act on, or the command failed
EXIT_USAGE = 2        # the command line or the setup is wrong (no vault, a missing argument)
EXIT_INTERRUPTED = 130  # Ctrl+C


def is_console(stream) -> bool:
    """True only for a real terminal. On Windows isatty() is also True for the NUL device (`> NUL`, `> /dev/null` in
    Git Bash, subprocess DEVNULL), which is a character device but not a console, so ask the console itself."""
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        import msvcrt
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - no ctypes, no file number: trust isatty() as before
        return True


def setup_streams() -> None:
    """Make piped or redirected output UTF-8 so a note with non-ASCII text cannot crash a command.

    A console is left alone: Python writes to the Windows console through WriteConsoleW already, and forcing
    errors='replace' there would turn the status logo into question marks. A StringIO (tests) has no reconfigure."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if is_console(stream):
                continue
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError, AttributeError):
            pass


def fail(msg: str, hint: str | None = None, code: int = EXIT_FAIL) -> int:
    """Print 'shmem: msg' (and an indented hint) to stderr and return the exit code."""
    print(f"shmem: {msg}", file=sys.stderr)
    if hint:
        print(f"  {hint}", file=sys.stderr)
    return code


# ---------- colour ----------
STYLES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "warn": "1;33", "accent": "1;38;5;208",
          "logo": "38;5;208"}
_ansi_ready: bool | None = None


def _enable_windows_ansi() -> bool:
    """Turn on ANSI escape handling in the Windows console once per process. False if the console refused."""
    global _ansi_ready
    if _ansi_ready is None:
        _ansi_ready = True
        if os.name == "nt":
            try:
                import ctypes
                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
                mode = ctypes.c_uint32()
                if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    _ansi_ready = False
                elif not kernel32.SetConsoleMode(handle, mode.value | 0x0004):  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                    _ansi_ready = False
            except Exception:  # noqa: BLE001 - no ctypes, an odd console: plain text is always safe
                _ansi_ready = False
    return _ansi_ready


def color_enabled(stream=None, no_color: bool = False) -> bool:
    """The one colour rule: --no-color, then NO_COLOR, then FORCE_COLOR, then TERM=dumb, then 'is it a terminal'."""
    stream = stream if stream is not None else sys.stdout
    if no_color or os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    if os.environ.get("TERM") == "dumb":
        return False
    if not is_console(stream):  # a pipe, a file, or NUL on Windows
        return False
    return _enable_windows_ansi()


def paint(text: str, style: str, on: bool) -> str:
    """text wrapped in the ANSI code for style (a STYLES name or a raw SGR code) when on; text unchanged otherwise."""
    if not on:
        return text
    return f"\033[{STYLES.get(style, style)}m{text}\033[0m"
