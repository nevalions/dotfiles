#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent.parent / "agy/install.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("agy_install", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agy_install"] = mod
    spec.loader.exec_module(mod)
    return mod


inst = _load_module()


class AgyInstallTests(unittest.TestCase):
    def test_creates_settings_with_defaults_and_0600_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ok, changed, _msg = inst.merge_settings(home, check=True)
            self.assertTrue(ok)
            self.assertEqual(changed, ["editorMode", "vimInsertFirst", "altScreenMode"])
            settings = home / ".gemini/antigravity-cli/settings.json"
            self.assertFalse(settings.exists())

            ok, changed, _msg = inst.merge_settings(home, check=False)
            self.assertTrue(ok)
            self.assertEqual(changed, ["editorMode", "vimInsertFirst", "altScreenMode"])
            self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
            self.assertEqual(
                json.loads(settings.read_text(encoding="utf-8")),
                {"editorMode": "vim", "vimInsertFirst": True, "altScreenMode": "always"},
            )

    def test_merges_without_overwriting_existing_keys_or_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = home / ".gemini/antigravity-cli/settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(
                json.dumps(
                    {
                        "model": "Gemini Helium",
                        "vimInsertFirst": False,
                        "altScreenMode": "default",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            settings.chmod(0o640)

            ok, changed, _msg = inst.merge_settings(home)
            self.assertTrue(ok)
            self.assertEqual(changed, ["editorMode"])
            self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o640)
            self.assertEqual(
                json.loads(settings.read_text(encoding="utf-8")),
                {
                    "model": "Gemini Helium",
                    "vimInsertFirst": False,
                    "altScreenMode": "default",
                    "editorMode": "vim",
                },
            )

    def test_rejects_corrupt_json_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = home / ".gemini/antigravity-cli/settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text("{broken", encoding="utf-8")

            ok, _changed, msg = inst.merge_settings(home)
            self.assertFalse(ok)
            self.assertIn("Failed to read", msg)
            self.assertEqual(settings.read_text(encoding="utf-8"), "{broken")

    def test_creates_keybindings_with_defaults_and_0600_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ok, changed, _msg = inst.merge_keybindings(home, check=True)
            self.assertTrue(ok)
            self.assertEqual(changed, ["vim.insert.insert_newline", "vim.insert.submit"])
            keybindings = home / ".gemini/antigravity-cli/keybindings.json"
            self.assertFalse(keybindings.exists())

            ok, changed, _msg = inst.merge_keybindings(home, check=False)
            self.assertTrue(ok)
            self.assertEqual(changed, ["vim.insert.insert_newline", "vim.insert.submit"])
            self.assertEqual(stat.S_IMODE(keybindings.stat().st_mode), 0o600)
            self.assertEqual(
                json.loads(keybindings.read_text(encoding="utf-8")),
                {
                    "vim.insert.insert_newline": ["alt+enter", "ctrl+j", "shift+enter"],
                    "vim.insert.submit": ["ctrl+enter", "ctrl+s", "enter"],
                },
            )

    def test_merges_keybindings_without_overwriting_existing_keys_or_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            keybindings = home / ".gemini/antigravity-cli/keybindings.json"
            keybindings.parent.mkdir(parents=True, exist_ok=True)
            keybindings.write_text(
                json.dumps(
                    {
                        "cli.clear_screen": ["ctrl+l"],
                        "vim.insert.submit": ["enter"],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            keybindings.chmod(0o640)

            ok, changed, _msg = inst.merge_keybindings(home)
            self.assertTrue(ok)
            self.assertEqual(changed, ["vim.insert.insert_newline"])
            self.assertEqual(stat.S_IMODE(keybindings.stat().st_mode), 0o640)
            self.assertEqual(
                json.loads(keybindings.read_text(encoding="utf-8")),
                {
                    "cli.clear_screen": ["ctrl+l"],
                    "vim.insert.submit": ["enter"],
                    "vim.insert.insert_newline": ["alt+enter", "ctrl+j", "shift+enter"],
                },
            )

    def test_rejects_corrupt_keybindings_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            keybindings = home / ".gemini/antigravity-cli/keybindings.json"
            keybindings.parent.mkdir(parents=True, exist_ok=True)
            keybindings.write_text("{broken", encoding="utf-8")

            ok, _changed, msg = inst.merge_keybindings(home)
            self.assertFalse(ok)
            self.assertIn("Failed to read", msg)
            self.assertEqual(keybindings.read_text(encoding="utf-8"), "{broken")

    def test_main_applies_settings_and_keybindings_and_reports_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(inst.main(["--target", str(home), "--check"]), 0)
            self.assertFalse((home / ".gemini/antigravity-cli/settings.json").exists())
            self.assertFalse((home / ".gemini/antigravity-cli/keybindings.json").exists())

            self.assertEqual(inst.main(["--target", str(home)]), 0)
            self.assertTrue((home / ".gemini/antigravity-cli/settings.json").is_file())
            self.assertTrue((home / ".gemini/antigravity-cli/keybindings.json").is_file())

            (home / ".gemini/antigravity-cli/keybindings.json").write_text("{broken", encoding="utf-8")
            self.assertEqual(inst.main(["--target", str(home), "--check"]), 1)


if __name__ == "__main__":
    unittest.main()
