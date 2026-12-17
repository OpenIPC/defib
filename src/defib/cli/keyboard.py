"""Keystrokes for the serial terminal.

`defib burn -t` advertised a U-Boot console and delivered a viewer: the
terminal-mode loop read the port and wrote the screen, and nothing anywhere
read the keyboard. The reporter in OpenIPC/firmware#2381 reached a live
`OpenIPC #` prompt on a camera whose flash they still had to rewrite, and it
answered none of what they typed.

Both readers here are non-blocking on purpose. They are polled from the same
loop that drains the serial port, so no thread and no executor is involved and
nothing can stall the event loop -- which during a recovery is also holding the
serial link to the board.
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import contextmanager
from typing import Any, Iterator, Protocol

logger = logging.getLogger(__name__)

# Windows reports a special key (arrows, function keys, keypad) as a marker
# byte followed by a scan code. Neither means anything to U-Boot, and passing
# them through types garbage at the prompt.
_WINDOWS_SPECIAL_PREFIXES = (b"\x00", b"\xe0")

# Most one poll may collect before handing the loop back. A person types a
# few bytes; a pipe never stops, and draining it until it pauses would keep
# the serial read and the stop flag waiting for as long as the producer runs.
_MAX_BYTES_PER_POLL = 4096


class _HasFileno(Protocol):
    """Anything a terminal can be configured on -- in practice sys.stdin."""

    def fileno(self) -> int:
        ...


@contextmanager
def raw_terminal(stream: _HasFileno | None = None) -> Iterator[None]:
    """Send keystrokes as they are typed, not a line at a time.

    Also turns off local echo: a serial console echoes back what it received,
    so echoing locally as well shows every character twice.

    Ctrl-C is deliberately left as the interrupt (cbreak keeps ISIG), because
    that is how terminal mode has always been exited and the banner says so.
    A no-op where there is no terminal to configure -- Windows, a pipe, a
    captured stdin under pytest -- so callers need no platform branch.
    """
    stream = stream if stream is not None else sys.stdin
    if sys.platform == "win32":
        yield
        return
    try:
        import termios
        import tty

        fd = stream.fileno()
        saved = termios.tcgetattr(fd)
    except Exception:
        yield
        return
    try:
        tty.setcbreak(fd)
        yield
    finally:
        _restore_terminal(fd, saved)


def read_available_keys() -> bytes:
    """Whatever has been typed since the last call, or b"" if nothing has.

    Never waits. A caller polling this between serial reads keeps typing
    responsive without giving up the loop.
    """
    if sys.platform == "win32":
        return _read_windows()
    return _read_posix()


def _read_windows() -> bytes:
    """The console's keystrokes, or what a pipe or file on stdin holds.

    msvcrt.kbhit() only ever sees the console's keyboard, so with stdin
    redirected (`echo printenv | defib burn ... -t`) it is always false and
    nothing reached the board (#139). A redirected stdin is read as a stream
    instead, still without waiting.
    """
    try:
        console = sys.stdin.isatty()
    except (AttributeError, OSError, ValueError):
        return b""
    if not console:
        return _read_windows_stream()
    return _read_windows_console()


def _read_windows_console() -> bytes:
    try:
        import msvcrt
    except ImportError:  # pragma: no cover - only absent off Windows
        return b""

    out = bytearray()
    while len(out) < _MAX_BYTES_PER_POLL and msvcrt.kbhit():  # type: ignore[attr-defined]
        char = msvcrt.getch()  # type: ignore[attr-defined]
        if char in _WINDOWS_SPECIAL_PREFIXES:
            msvcrt.getch()  # type: ignore[attr-defined]  # drop the scan code
            continue
        out += char
    return bytes(out)


def _read_windows_stream() -> bytes:
    """What a pipe or file redirected to stdin holds, without waiting.

    A pipe's waiting byte count comes from PeekNamedPipe, so only what is
    there is read; a regular file never blocks, so a bounded read is safe.
    Anything else -- a broken pipe, a device -- reads as nothing.
    """
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return b""
    _binary_mode(fd)
    waiting = _windows_stream_waiting(fd)
    if waiting == 0:
        return b""
    want = _MAX_BYTES_PER_POLL if waiting is None else min(waiting, _MAX_BYTES_PER_POLL)
    try:
        return os.read(fd, want)
    except OSError:
        return b""


# The C runtime opens stdin in text mode on Windows: a read turns CRLF into
# LF and stops for good at a Ctrl-Z byte, so what was piped would not reach
# the board as written. Switched to binary once, before the first read.
_O_BINARY = getattr(os, "O_BINARY", 0x8000)
_binary_fds: set[int] = set()


def _binary_mode(fd: int) -> None:
    if fd in _binary_fds:
        return
    _binary_fds.add(fd)
    try:
        import msvcrt

        msvcrt.setmode(fd, _O_BINARY)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - a poll must never raise
        logger.debug("cannot put stdin in binary mode: %s", exc)


_FILE_TYPE_DISK = 0x0001
_FILE_TYPE_PIPE = 0x0003


def _windows_stream_waiting(fd: int) -> int | None:
    """Bytes a read of fd returns at once: the count in a pipe, None for a
    regular file (any read returns at once), 0 for anything else or on error.
    """
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        handle = msvcrt.get_osfhandle(fd)  # type: ignore[attr-defined]
        kernel32 = getattr(ctypes, "windll").kernel32
        kind = kernel32.GetFileType(handle)
        if kind == _FILE_TYPE_DISK:
            return None
        if kind != _FILE_TYPE_PIPE:
            return 0
        waiting = wintypes.DWORD()
        # Fails once the writer has closed its end: that is EOF, nothing to read.
        if not kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(waiting), None):
            return 0
        return int(waiting.value)
    except Exception as exc:  # noqa: BLE001 - a poll must never raise
        logger.debug("cannot peek redirected stdin: %s", exc)
        return 0


def _read_posix() -> bytes:
    import select

    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return b""

    out = bytearray()
    while len(out) < _MAX_BYTES_PER_POLL:
        try:
            ready, _, _ = select.select([fd], [], [], 0)
        except (OSError, ValueError):
            break
        if not ready:
            break
        try:
            chunk = os.read(fd, min(256, _MAX_BYTES_PER_POLL - len(out)))
        except OSError:
            break
        if not chunk:  # EOF on a pipe
            break
        out += chunk
    return bytes(out)


def _restore_terminal(fd: int, saved: Any) -> None:
    """Put the terminal back the way it was, and say so if that fails.

    This is the only thing between a failed restore and a shell with no echo
    and no line editing. Discarding the failure -- which is what this used to
    do -- leaves the operator with a broken terminal and nothing to explain it.

    TCSADRAIN waits for pending output and so can be the half that fails; it is
    the right first choice because it does not truncate what the board was
    printing, and TCSANOW is worth trying before giving up.

    Never raises. The body may already be unwinding with the error that
    actually matters, and a cleanup failure must not replace it.
    """
    import termios

    for when in (termios.TCSADRAIN, termios.TCSANOW):
        try:
            termios.tcsetattr(fd, when, saved)
            return
        except Exception as exc:  # noqa: PERF203 - the retry is the point
            logger.debug("tcsetattr(%s) failed: %s", when, exc)

    # stderr rather than logging alone: this has to reach someone whose
    # terminal has just stopped echoing, whatever their logging setup is.
    print(
        "defib could not restore your terminal settings. "
        "Run `stty sane` (you may have to type it blind) to get echo back.",
        file=sys.stderr,
    )
