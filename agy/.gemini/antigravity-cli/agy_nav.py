#!/usr/bin/env python3
from __future__ import annotations

import codecs
import errno
import fcntl
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import tty

NON_INTERACTIVE_FLAGS = frozenset({
    "-p",
    "--print",
    "--prompt",
    "--hub",
    "--hub-port",
    "-h",
    "--help",
    "-v",
    "--version",
})
NON_INTERACTIVE_SUBCOMMANDS = frozenset({
    "help",
    "models",
    "agents",
    "agent",
    "agentview",
    "mcp",
    "plugin",
    "plugins",
    "login",
    "logout",
    "install",
    "update",
    "changelog",
    "usage",
    "server",
    "remote-control",
    "mic-serve",
    "acp",
    "conversations",
})

VERTICAL_HINT_RE = re.compile(
    r"↑\s*/\s*↓.*\b(?:Navigate|Select|Confirm|Choose|Move)\b",
    re.IGNORECASE,
)
HORIZONTAL_HINT_RE = re.compile(r"←\s*/\s*→|→\s*/\s*enter", re.IGNORECASE)
FOOTER_EXCLUDE_RE = re.compile(
    r"\btab\s+Complete\b|\bk\s+Kill\b|\bf2\s+Rename\b|\bf4\s+Delete\b|\bctrl\+f\s+Grouped\b",
    re.IGNORECASE,
)
INPUT_ACTIVE_RE = re.compile(
    r"^\s*[│>❯]?\s*(?:Search:\s|Deny\s*[·-]\s*reason:|Rename:\s|"
    r"Add [Rr]ule|Edit [Rr]ule|Workforce Identity Federation URL|"
    r"Authorization code|Type your|Write your|Write-in|Other:\s)",
    re.IGNORECASE,
)

PASTE_START = b"\x1b[200~"
PASTE_END = b"\x1b[201~"

_STATE_TEXT = 0
_STATE_ESC = 1
_STATE_CSI = 2
_STATE_STRING = 3
_STATE_STRING_ESC = 4


class MiniScreen:
    def __init__(self, rows: int = 40, cols: int = 120) -> None:
        self.rows = max(1, rows)
        self.cols = max(1, cols)
        self._main = self._blank_grid()
        self._alt = self._blank_grid()
        self._in_alt = False
        self._grid = self._main
        self.row = 0
        self.col = 0
        self._saved_main = (0, 0)
        self._saved_alt = (0, 0)
        self.decckm = False
        self._state = _STATE_TEXT
        self._csi_buf = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")("ignore")

    def _blank_line(self) -> list[str]:
        return [" "] * self.cols

    def _blank_grid(self) -> list[list[str]]:
        return [self._blank_line() for _ in range(self.rows)]

    def resize(self, rows: int, cols: int) -> None:
        rows = max(1, rows)
        cols = max(1, cols)
        if rows == self.rows and cols == self.cols:
            return
        self._main = self._resize_grid(self._main, rows, cols)
        self._alt = self._resize_grid(self._alt, rows, cols)
        self._grid = self._alt if self._in_alt else self._main
        self.rows = rows
        self.cols = cols
        self.row = min(self.row, rows - 1)
        self.col = min(self.col, cols - 1)

    @staticmethod
    def _resize_grid(grid: list[list[str]], rows: int, cols: int) -> list[list[str]]:
        resized: list[list[str]] = []
        for line in grid[-rows:]:
            if len(line) >= cols:
                resized.append(line[:cols])
            else:
                resized.append(line + [" "] * (cols - len(line)))
        while len(resized) < rows:
            resized.append([" "] * cols)
        return resized

    def _save_cursor(self) -> None:
        if self._in_alt:
            self._saved_alt = (self.row, self.col)
        else:
            self._saved_main = (self.row, self.col)

    def _restore_cursor(self) -> None:
        row, col = self._saved_alt if self._in_alt else self._saved_main
        self.row = max(0, min(self.rows - 1, row))
        self.col = max(0, min(self.cols - 1, col))

    def _switch_alt(self, enable: bool) -> None:
        if enable and not self._in_alt:
            self._save_cursor()
            self._in_alt = True
            self._alt = self._blank_grid()
            self._grid = self._alt
            self.row = 0
            self.col = 0
        elif not enable and self._in_alt:
            self._in_alt = False
            self._grid = self._main
            self._restore_cursor()

    def _scroll_up(self, count: int = 1) -> None:
        for _ in range(max(1, count)):
            self._grid.pop(0)
            self._grid.append(self._blank_line())

    def _scroll_down(self, count: int = 1) -> None:
        for _ in range(max(1, count)):
            self._grid.pop()
            self._grid.insert(0, self._blank_line())

    def _put_char(self, ch: str) -> None:
        if ch == "\r":
            self.col = 0
        elif ch in ("\n", "\x0b", "\x0c"):
            if self.row >= self.rows - 1:
                self._scroll_up(1)
            else:
                self.row += 1
        elif ch == "\b":
            if self.col > 0:
                self.col -= 1
        elif ch == "\t":
            next_stop = ((self.col // 8) + 1) * 8
            self.col = min(self.cols - 1, next_stop)
        elif ord(ch) >= 32 and ord(ch) != 127:
            if self.col >= self.cols:
                self.col = 0
                if self.row >= self.rows - 1:
                    self._scroll_up(1)
                else:
                    self.row += 1
            self._grid[self.row][self.col] = ch
            self.col = min(self.cols, self.col + 1)

    @staticmethod
    def _parse_params(raw: str, default: int = 1) -> list[int]:
        if not raw:
            return [default]
        out: list[int] = []
        for part in raw.split(";"):
            if not part:
                out.append(0)
            elif part.isdigit():
                out.append(int(part))
            else:
                out.append(0)
        return out

    def _handle_csi(self, final: str) -> None:
        raw = self._csi_buf
        self._csi_buf = ""
        private = raw.startswith("?")
        body = raw[1:] if private else raw
        if private:
            if final in ("h", "l"):
                enable = final == "h"
                for code in self._parse_params(body, default=0):
                    if code == 1:
                        self.decckm = enable
                    elif code in (1049, 1047, 47):
                        self._switch_alt(enable)
            return

        if body.startswith((">", "<", "=", " ")):
            return

        params = self._parse_params(body, default=0)
        first = params[0] if params else 0
        count = first if first > 0 else 1

        if final in ("H", "f"):
            row = (params[0] if len(params) >= 1 and params[0] > 0 else 1) - 1
            col = (params[1] if len(params) >= 2 and params[1] > 0 else 1) - 1
            self.row = max(0, min(self.rows - 1, row))
            self.col = max(0, min(self.cols - 1, col))
        elif final == "A":
            self.row = max(0, self.row - count)
        elif final == "B":
            self.row = min(self.rows - 1, self.row + count)
        elif final == "C":
            self.col = min(self.cols - 1, self.col + count)
        elif final == "D":
            self.col = max(0, self.col - count)
        elif final == "E":
            self.row = min(self.rows - 1, self.row + count)
            self.col = 0
        elif final == "F":
            self.row = max(0, self.row - count)
            self.col = 0
        elif final == "G":
            self.col = max(0, min(self.cols - 1, count - 1))
        elif final == "d":
            self.row = max(0, min(self.rows - 1, count - 1))
        elif final == "J":
            if first in (2, 3):
                self._grid = self._blank_grid()
                if self._in_alt:
                    self._alt = self._grid
                else:
                    self._main = self._grid
            elif first == 0:
                line = self._grid[self.row]
                for c in range(min(self.col, self.cols), self.cols):
                    line[c] = " "
                for r in range(self.row + 1, self.rows):
                    self._grid[r] = self._blank_line()
            elif first == 1:
                for r in range(0, self.row):
                    self._grid[r] = self._blank_line()
                line = self._grid[self.row]
                for c in range(0, min(self.col + 1, self.cols)):
                    line[c] = " "
        elif final == "K":
            line = self._grid[self.row]
            if first == 0:
                for c in range(min(self.col, self.cols), self.cols):
                    line[c] = " "
            elif first == 1:
                for c in range(0, min(self.col + 1, self.cols)):
                    line[c] = " "
            elif first == 2:
                self._grid[self.row] = self._blank_line()
        elif final == "L":
            for _ in range(min(count, self.rows - self.row)):
                self._grid.insert(self.row, self._blank_line())
                self._grid.pop()
        elif final == "M":
            for _ in range(min(count, self.rows - self.row)):
                self._grid.pop(self.row)
                self._grid.append(self._blank_line())
        elif final == "P":
            line = self._grid[self.row]
            del_n = min(count, self.cols - min(self.col, self.cols))
            if del_n > 0:
                start = min(self.col, self.cols)
                del line[start : start + del_n]
                line.extend([" "] * del_n)
        elif final == "@":
            line = self._grid[self.row]
            ins_n = min(count, self.cols - min(self.col, self.cols))
            if ins_n > 0:
                start = min(self.col, self.cols)
                self._grid[self.row] = (line[:start] + [" "] * ins_n + line[start:])[: self.cols]
        elif final == "S":
            self._scroll_up(count)
        elif final == "T":
            self._scroll_down(count)
        elif final == "s":
            self._save_cursor()
        elif final == "u":
            self._restore_cursor()

    def feed(self, data: bytes) -> None:
        text = self._decoder.decode(data, final=False)
        for ch in text:
            state = self._state
            if state == _STATE_TEXT:
                if ch == "\x1b":
                    self._state = _STATE_ESC
                else:
                    self._put_char(ch)
            elif state == _STATE_ESC:
                if ch == "[":
                    self._csi_buf = ""
                    self._state = _STATE_CSI
                elif ch in ("]", "P", "_", "^"):
                    self._state = _STATE_STRING
                elif ch == "M":
                    if self.row == 0:
                        self._scroll_down(1)
                    else:
                        self.row -= 1
                    self._state = _STATE_TEXT
                elif ch == "7":
                    self._save_cursor()
                    self._state = _STATE_TEXT
                elif ch == "8":
                    self._restore_cursor()
                    self._state = _STATE_TEXT
                elif ch == "c":
                    self._in_alt = False
                    self._main = self._blank_grid()
                    self._alt = self._blank_grid()
                    self._grid = self._main
                    self.row = 0
                    self.col = 0
                    self.decckm = False
                    self._state = _STATE_TEXT
                elif ch in ("(", ")", "*", "+"):
                    self._state = _STATE_STRING_ESC
                else:
                    self._state = _STATE_TEXT
            elif state == _STATE_CSI:
                code = ord(ch)
                if 0x40 <= code <= 0x7E:
                    self._handle_csi(ch)
                    self._state = _STATE_TEXT
                elif len(self._csi_buf) < 64:
                    self._csi_buf += ch
            elif state == _STATE_STRING:
                if ch == "\x07":
                    self._state = _STATE_TEXT
                elif ch == "\x1b":
                    self._state = _STATE_STRING_ESC
            elif state == _STATE_STRING_ESC:
                self._state = _STATE_TEXT

    def non_empty_lines(self) -> list[str]:
        lines: list[str] = []
        for row in self._grid:
            text = "".join(row).rstrip()
            if text.strip():
                lines.append(text)
        return lines


class PasteTracker:
    def __init__(self) -> None:
        self.in_paste = False
        self._tail = b""

    def process(self, chunk: bytes) -> bool:
        was_in_paste = self.in_paste
        buf = self._tail + chunk
        idx = 0
        while True:
            marker = PASTE_END if self.in_paste else PASTE_START
            pos = buf.find(marker, idx)
            if pos == -1:
                break
            self.in_paste = not self.in_paste
            idx = pos + len(marker)
        keep = max(len(PASTE_START), len(PASTE_END)) - 1
        self._tail = buf[-keep:] if buf else b""
        return was_in_paste or self.in_paste or PASTE_START in chunk or PASTE_END in chunk


def detect_nav_mode(screen: MiniScreen) -> tuple[bool, bool]:
    lines = screen.non_empty_lines()
    if not lines:
        return (False, False)
    scan_start = max(0, len(lines) - 10)
    footer_idx = -1
    for i in range(len(lines) - 1, scan_start - 1, -1):
        if VERTICAL_HINT_RE.search(lines[i]):
            footer_idx = i
            break
    if footer_idx == -1:
        return (False, False)
    footer = lines[footer_idx]
    if FOOTER_EXCLUDE_RE.search(footer):
        return (False, False)
    for i, line in enumerate(lines):
        if i == footer_idx:
            continue
        if INPUT_ACTIVE_RE.search(line):
            return (False, False)
    return (True, bool(HORIZONTAL_HINT_RE.search(footer)))


def translate_input(
    chunk: bytes,
    *,
    vertical: bool,
    horizontal: bool,
    decckm: bool,
    in_paste: bool,
) -> bytes:
    if in_paste or not (vertical or horizontal) or len(chunk) != 1:
        return chunk
    prefix = b"\x1bO" if decckm else b"\x1b["
    if vertical:
        if chunk == b"j":
            return prefix + b"B"
        if chunk == b"k":
            return prefix + b"A"
    if horizontal:
        if chunk == b"h":
            return prefix + b"D"
        if chunk == b"l":
            return prefix + b"C"
    return chunk


def should_wrap(argv: list[str], *, env: dict[str, str] | None = None, is_tty: bool | None = None) -> bool:
    environ = os.environ if env is None else env
    if environ.get("AGY_VIM_NAV") == "0":
        return False
    tty_ok = (sys.stdin.isatty() and sys.stdout.isatty()) if is_tty is None else is_tty
    if not tty_ok:
        return False
    first_positional: str | None = None
    skip_next = False
    for arg in argv:
        if skip_next:
            skip_next = False
            continue
        if arg == "--":
            break
        if arg in NON_INTERACTIVE_FLAGS:
            return False
        if arg.startswith(("--print=", "--prompt=", "-p=", "--hub=", "--hub-port=")):
            return False
        if arg in ("--add-dir", "--model", "--effort", "--agent", "--mode", "--project", "--conversation", "-r", "--resume", "-i", "--prompt-interactive", "--remote-control-name", "--settings", "--log-file", "--output-format", "--input-format", "--json-schema", "--print-timeout"):
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        first_positional = arg
        break
    if first_positional in NON_INTERACTIVE_SUBCOMMANDS:
        return False
    return True


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            n = os.write(fd, view[written:])
        except OSError as exc:
            if exc.errno == errno.EINTR:
                continue
            return
        if n <= 0:
            return
        written += n


def _get_winsize(fd: int) -> tuple[int, int, int, int]:
    try:
        packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
        rows, cols, xpix, ypix = struct.unpack("HHHH", packed)
        if rows > 0 and cols > 0:
            return (rows, cols, xpix, ypix)
    except OSError:
        pass
    return (40, 120, 0, 0)


def _set_winsize(fd: int, winsize: tuple[int, int, int, int]) -> None:
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", *winsize))
    except OSError:
        pass


def _resolve_target(target: str) -> str:
    if "/" in target:
        return target
    found = shutil.which(target)
    return found if found else target


def run_wrapped(target: str, argv: list[str]) -> int:
    resolved = _resolve_target(target)
    if not should_wrap(argv):
        os.execvp(resolved, [resolved, *argv])

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    winsize = _get_winsize(stdin_fd)
    screen = MiniScreen(rows=winsize[0], cols=winsize[1])
    paste_tracker = PasteTracker()

    old_termios = None
    try:
        old_termios = termios.tcgetattr(stdin_fd)
    except termios.error:
        os.execvp(resolved, [resolved, *argv])

    master, slave = pty.openpty()
    _set_winsize(slave, winsize)
    proc = subprocess.Popen(
        [resolved, *argv],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave)

    def _on_winch(_signum: int, _frame: object) -> None:
        ws = _get_winsize(stdin_fd)
        _set_winsize(master, ws)
        screen.resize(ws[0], ws[1])
        try:
            os.killpg(proc.pid, signal.SIGWINCH)
        except OSError:
            pass

    def _forward_signal(signum: int, _frame: object) -> None:
        try:
            os.killpg(proc.pid, signum)
        except OSError:
            pass

    prev_winch = signal.signal(signal.SIGWINCH, _on_winch)
    prev_term = signal.signal(signal.SIGTERM, _forward_signal)
    prev_hup = signal.signal(signal.SIGHUP, _forward_signal)

    try:
        tty.setraw(stdin_fd)
        while True:
            watch_stdin = proc.poll() is None
            rfds = [master] + ([stdin_fd] if watch_stdin else [])
            try:
                ready, _, _ = select.select(rfds, [], [], 0.1 if watch_stdin else 0.05)
            except (InterruptedError, OSError):
                if proc.poll() is not None:
                    break
                continue
            if not ready and proc.poll() is not None:
                break
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        break
                    raise
                if not data:
                    break
                _write_all(stdout_fd, data)
                screen.feed(data)
            if stdin_fd in ready:
                try:
                    chunk = os.read(stdin_fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                in_paste = paste_tracker.process(chunk)
                vertical, horizontal = detect_nav_mode(screen)
                mapped = translate_input(
                    chunk,
                    vertical=vertical,
                    horizontal=horizontal,
                    decckm=screen.decckm,
                    in_paste=in_paste,
                )
                _write_all(master, mapped)
    finally:
        signal.signal(signal.SIGWINCH, prev_winch)
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGHUP, prev_hup)
        try:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_termios)
        except termios.error:
            pass
        try:
            os.close(master)
        except OSError:
            pass

    rc = proc.wait()
    return rc if rc >= 0 else 128 + (-rc)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        sys.stderr.write("usage: agy_nav.py <agy-binary> [args...]\n")
        return 2
    return run_wrapped(args[0], args[1:])


if __name__ == "__main__":
    raise SystemExit(main())
