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
            self.assertEqual(changed, ["editorMode", "altScreenMode"])
            settings = home / ".gemini/antigravity-cli/settings.json"
            self.assertFalse(settings.exists())

            ok, changed, _msg = inst.merge_settings(home, check=False)
            self.assertTrue(ok)
            self.assertEqual(changed, ["editorMode", "altScreenMode"])
            self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
            self.assertEqual(
                json.loads(settings.read_text(encoding="utf-8")),
                {"editorMode": "vim", "altScreenMode": "always"},
            )

    def test_merges_without_overwriting_existing_keys_or_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = home / ".gemini/antigravity-cli/settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(
                json.dumps({"model": "Gemini Helium", "altScreenMode": "default"}) + "\n",
                encoding="utf-8",
            )
            settings.chmod(0o640)

            ok, changed, _msg = inst.merge_settings(home)
            self.assertTrue(ok)
            self.assertEqual(changed, ["editorMode"])
            self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o640)
            self.assertEqual(
                json.loads(settings.read_text(encoding="utf-8")),
                {"model": "Gemini Helium", "altScreenMode": "default", "editorMode": "vim"},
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


if __name__ == "__main__":
    unittest.main()
