#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import pty
import select
import stat
import subprocess
import sys
import tempfile
import termios
import time
import unittest

SCRIPT = Path(__file__).resolve().parent.parent / "agy/.gemini/antigravity-cli/agy_nav.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("agy_nav", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agy_nav"] = mod
    spec.loader.exec_module(mod)
    return mod


nav = _load_module()


class AgyNavTests(unittest.TestCase):
    def test_detect_nav_mode_menus_and_exclusions(self) -> None:
        cases = [
            (
                "trust_prompt",
                b"Do you trust the contents of this project?\r\n> Yes, I trust this folder\r\n  No, exit\r\n  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Confirm",
                (True, False),
            ),
            (
                "login_picker",
                b"Select login method:\r\n> 1. Continue with Google\r\n  2. Use enterprise SSO\r\n\xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Select",
                (True, False),
            ),
            (
                "model_picker",
                b"Models\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  \xe2\x86\x90/\xe2\x86\x92 Effort  enter Select  esc Go Back",
                (True, True),
            ),
            (
                "theme_picker",
                b"Themes\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  enter Save  esc Cancel",
                (True, False),
            ),
            (
                "help_panel",
                b"Help\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  \xe2\x86\x90/\xe2\x86\x92 Switch View  esc Close",
                (True, True),
            ),
            (
                "config_no_search",
                b"Settings\r\n> Agent Mode  auto\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  \xe2\x86\x90/\xe2\x86\x92 Change  enter Select  esc Clear Search/Exit",
                (True, True),
            ),
            (
                "config_submenu_arrow_enter",
                b"Settings\r\n> Usage Indicators  off\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  \xe2\x86\x92/enter Select  esc Clear Search/Exit",
                (True, True),
            ),
            (
                "config_active_search",
                b"Settings\r\nSearch: ed\r\n> Editor Mode  vim\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  \xe2\x86\x90/\xe2\x86\x92 Change  enter Select  esc Clear Search/Exit",
                (False, False),
            ),
            (
                "slash_popup",
                b"> /key\r\n  \xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Select \xc2\xb7 tab Complete",
                (False, False),
            ),
            (
                "agents_kill",
                b"Agents\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  enter Select / Toggle  k Kill Active Subagent  esc Go Back",
                (False, False),
            ),
            (
                "tasks_kill",
                b"Tasks\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  \xe2\x86\x90/\xe2\x86\x92 Page  enter View output  k Kill Task  x Remove Task From List",
                (False, False),
            ),
            (
                "resume_picker",
                b"Conversations\r\nKeyboard: \xe2\x86\x91/\xe2\x86\x93 Navigate  \xe2\x86\x90/\xe2\x86\x92 Page  enter Select  f2 Rename  f4 Delete  tab Switch Tab",
                (False, False),
            ),
            (
                "prompt_box_normal",
                b"dotfiles | Gemini Helium (XHigh) | [auto] [NORMAL] | 0/1048k",
                (False, False),
            ),
            (
                "ask_question_write_in",
                b"AskQuestion\r\n> Type your answer here\r\n\xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Confirm",
                (False, False),
            ),
            (
                "transcript_mentions_search_but_menu_active",
                b"We fixed the line discussing Search: foo earlier.\r\n> Allow once\r\n  Deny\r\n\xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Confirm",
                (True, False),
            ),
            (
                "trust_prompt_lowercase",
                b"Do you trust the contents of this project?\r\n> yes, i trust this folder\r\n  no, exit\r\n  \xe2\x86\x91/\xe2\x86\x93 navigate \xc2\xb7 enter confirm",
                (True, False),
            ),
            (
                "model_picker_lowercase",
                b"Models\r\nkeyboard: \xe2\x86\x91/\xe2\x86\x93 navigate  \xe2\x86\x90/\xe2\x86\x92 effort  enter select  esc go back",
                (True, True),
            ),
            (
                "config_submenu_arrow_enter_lowercase",
                b"Settings\r\n> usage indicators  off\r\nkeyboard: \xe2\x86\x91/\xe2\x86\x93 navigate  \xe2\x86\x92/enter select  esc clear search/exit",
                (True, True),
            ),
            (
                "slash_popup_lowercase",
                b"> /key\r\n  \xe2\x86\x91/\xe2\x86\x93 navigate \xc2\xb7 enter select \xc2\xb7 tab complete",
                (False, False),
            ),
            (
                "tasks_kill_lowercase",
                b"Tasks\r\nkeyboard: \xe2\x86\x91/\xe2\x86\x93 navigate  k kill task  x remove task from list",
                (False, False),
            ),
            (
                "resume_picker_lowercase",
                b"Conversations\r\nkeyboard: \xe2\x86\x91/\xe2\x86\x93 navigate  f2 rename  f4 delete  ctrl+f grouped",
                (False, False),
            ),
        ]
        for label, payload, expected in cases:
            with self.subTest(label):
                screen = nav.MiniScreen(rows=24, cols=120)
                screen.feed(payload)
                self.assertEqual(nav.detect_nav_mode(screen), expected)

    def test_miniscreen_altscreen_and_split_osc_and_decckm(self) -> None:
        screen = nav.MiniScreen(rows=10, cols=80)
        screen.feed(b"\x1b[?1049h\x1b[?1h\x1b[10;1H\xe2\x86\x91/\xe2\x86\x93 Navigate \xc2\xb7 enter Confirm")
        self.assertTrue(screen.decckm)
        self.assertEqual(nav.detect_nav_mode(screen), (True, False))
        screen.feed(b"\x1b]7577;pid=1:time=2")
        screen.feed(b":mac=abc\x1b\\\x1b[10;1H\x1b[2Kprompt ready")
        self.assertEqual(nav.detect_nav_mode(screen), (False, False))
        screen.feed(b"\x1b[?1l\x1b[?1049l")
        self.assertFalse(screen.decckm)

    def test_translate_input_and_paste_tracker(self) -> None:
        self.assertEqual(nav.translate_input(b"j", vertical=True, horizontal=False, decckm=False, in_paste=False), b"\x1b[B")
        self.assertEqual(nav.translate_input(b"k", vertical=True, horizontal=False, decckm=True, in_paste=False), b"\x1bOA")
        self.assertEqual(nav.translate_input(b"h", vertical=True, horizontal=False, decckm=False, in_paste=False), b"h")
        self.assertEqual(nav.translate_input(b"h", vertical=True, horizontal=True, decckm=False, in_paste=False), b"\x1b[D")
        self.assertEqual(nav.translate_input(b"l", vertical=True, horizontal=True, decckm=True, in_paste=False), b"\x1bOC")
        self.assertEqual(nav.translate_input(b"jk", vertical=True, horizontal=True, decckm=False, in_paste=False), b"jk")
        self.assertEqual(nav.translate_input(b"j", vertical=True, horizontal=True, decckm=False, in_paste=True), b"j")

        tracker = nav.PasteTracker()
        self.assertTrue(tracker.process(b"\x1b[200~"))
        self.assertTrue(tracker.process(b"j"))
        self.assertTrue(tracker.process(b"\x1b[201~"))
        self.assertFalse(tracker.process(b"j"))

    def test_should_wrap_guards(self) -> None:
        self.assertTrue(nav.should_wrap([], env={}, is_tty=True))
        self.assertTrue(nav.should_wrap(["--model", "gemini", "-c"], env={}, is_tty=True))
        self.assertFalse(nav.should_wrap([], env={"AGY_VIM_NAV": "0"}, is_tty=True))
        self.assertFalse(nav.should_wrap([], env={}, is_tty=False))
        for args in (
            ["-p", "hi"],
            ["-p=hi"],
            ["--print", "hi"],
            ["--print=hi"],
            ["--hub"],
            ["--hub-port", "4400"],
            ["--hub-port=4400"],
            ["--version"],
            ["models"],
            ["agentview"],
            ["--no-server", "models"],
        ):
            with self.subTest(args):
                self.assertFalse(nav.should_wrap(args, env={}, is_tty=True))
        for args in (
            ["--resume", "models"],
            ["-r", "help"],
            ["-i", "models"],
            ["--prompt-interactive", "usage"],
            ["--remote-control-name", "server"],
        ):
            with self.subTest(args):
                self.assertTrue(nav.should_wrap(args, env={}, is_tty=True))

    def test_end_to_end_pty_translation_and_osc7577_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_agy = Path(tmp) / "agy"
            fake_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys, termios, tty\n"
                "fd = sys.stdin.fileno()\n"
                "old = termios.tcgetattr(fd)\n"
                "tty.setraw(fd)\n"
                "try:\n"
                "    os.write(1, b'\\x1b[?1049h\\x1b]7577;ok=1\\x1b\\\\\\x1b[5;1H> Option 1\\r\\n\\xe2\\x86\\x91/\\xe2\\x86\\x93 Navigate \\xc2\\xb7 enter Confirm')\n"
                "    k1 = os.read(fd, 16)\n"
                "    k2 = os.read(fd, 16)\n"
                "    os.write(1, b'\\x1b[2J\\x1b[1;1Hprompt> ')\n"
                "    k3 = os.read(fd, 16)\n"
                "    os.write(1, b'GOT:' + repr((k1, k2, k3)).encode() + b'\\r\\n')\n"
                "finally:\n"
                "    termios.tcsetattr(fd, termios.TCSADRAIN, old)\n"
                "sys.exit(7)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(stat.S_IRWXU)

            master, slave = pty.openpty()
            proc = subprocess.Popen(
                [sys.executable, str(SCRIPT), str(fake_agy)],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
                start_new_session=True,
            )
            os.close(slave)

            buf = bytearray()

            def wait_for(needle: bytes, timeout: float = 3.0) -> None:
                deadline = time.time() + timeout
                while needle not in buf and time.time() < deadline:
                    ready, _, _ = select.select([master], [], [], 0.05)
                    if ready:
                        buf.extend(os.read(master, 65536))

            wait_for(b"Confirm")
            self.assertIn(b"\x1b]7577;ok=1\x1b\\", buf)
            os.write(master, b"j")
            time.sleep(0.05)
            os.write(master, b"k")
            wait_for(b"prompt> ")
            os.write(master, b"j")
            wait_for(b"GOT:")
            while True:
                ready, _, _ = select.select([master], [], [], 0.2)
                if not ready:
                    break
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                buf.extend(data)
            os.close(master)
            rc = proc.wait(timeout=3)
            self.assertEqual(rc, 7)
            self.assertIn(b"GOT:(b'\\x1b[B', b'\\x1b[A', b'j')", buf)


if __name__ == "__main__":
    unittest.main()
