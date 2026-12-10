"""Portable regression tests for the vault RO/ write guard.

Run with::

    python3 -m unittest tests.test_vault_ro_guard

Each case spawns the hook as a subprocess with OBSIDIAN_VAULT_PATH pointed at a
throwaway vault built in ``tempfile``, so no absolute home paths are assumed.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = (
    Path(__file__).resolve().parent.parent
    / "hermes" / ".hermes" / "agent-hooks" / "vault-ro-guard.py"
)


class VaultRoGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vault = Path(tempfile.mkdtemp(prefix="vault-ro-guard-test-"))
        cls.ro = cls.vault / "RO"
        cls.rw = cls.vault / "RW"
        cls.ro.mkdir(parents=True)
        cls.rw.mkdir(parents=True)

        # A symlink alias whose name contains no "RO" substring, pointing into
        # RO/. Writes through it must still be caught via realpath resolution.
        cls.alias = cls.vault / "vlink"
        cls.alias.symlink_to(cls.ro, target_is_directory=True)

        cls.env = dict(os.environ)
        cls.env["OBSIDIAN_VAULT_PATH"] = str(cls.vault)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.vault, ignore_errors=True)

    def run_hook(self, tool_name=None, tool_input=None, raw_stdin=None):
        if raw_stdin is not None:
            data = raw_stdin
        else:
            data = json.dumps({"tool_name": tool_name, "tool_input": tool_input or {}})
        proc = subprocess.run(
            [sys.executable, str(HOOK)],
            input=data,
            capture_output=True,
            text=True,
            timeout=30,
            env=self.env,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = proc.stdout.strip() or "{}"
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            self.fail(f"hook produced non-JSON output: {out!r}")

    def assert_blocked(self, tool_name=None, tool_input=None, raw_stdin=None):
        decision = self.run_hook(tool_name, tool_input, raw_stdin)
        self.assertEqual(decision.get("decision"), "block", msg=decision)

    def assert_allowed(self, tool_name=None, tool_input=None, raw_stdin=None):
        decision = self.run_hook(tool_name, tool_input, raw_stdin)
        self.assertNotEqual(decision.get("decision"), "block", msg=decision)

    # --- write_file / path-based tools -------------------------------------
    def test_write_file_into_ro_blocked(self):
        self.assert_blocked("write_file", {"path": str(self.ro / "x.md")})

    def test_write_file_into_rw_allowed(self):
        self.assert_allowed("write_file", {"path": str(self.rw / "x.md")})

    def test_write_file_via_symlink_alias_blocked(self):
        self.assert_blocked("write_file", {"path": str(self.alias / "x.md")})

    def test_patch_into_ro_blocked(self):
        self.assert_blocked(
            "patch",
            {"path": str(self.ro / "x.md"), "old_string": "a", "new_string": "b"},
        )

    def test_read_tools_allowed(self):
        self.assert_allowed("read_file", {"path": str(self.ro / "x.md")})
        self.assert_allowed("search_files", {"path": str(self.ro), "pattern": "*.md"})

    # --- shell: symlink / realpath resolution ------------------------------
    def test_shell_tee_via_symlink_alias_blocked(self):
        # `vlink` has no "RO" substring; only realpath can catch this.
        self.assert_blocked("terminal", {"command": f"tee {self.alias}/page.md"})

    def test_shell_rm_via_bare_symlink_alias_blocked(self):
        self.assert_blocked("terminal", {"command": f"rm -rf {self.alias}"})

    def test_shell_cd_into_symlink_alias_blocked(self):
        self.assert_blocked(
            "terminal", {"command": f"cd {self.alias} && touch page.md"}
        )

    # --- shell: verbs and redirections -------------------------------------
    def test_shell_redirect_into_ro_blocked(self):
        self.assert_blocked("terminal", {"command": f"echo hi > {self.ro}/a.md"})
        self.assert_blocked("terminal", {"command": f"echo hi >> {self.ro}/a.md"})

    def test_shell_tee_into_ro_blocked(self):
        self.assert_blocked("terminal", {"command": f"echo x | tee {self.ro}/a.md"})

    def test_shell_rm_ro_blocked(self):
        self.assert_blocked("terminal", {"command": f"rm -f {self.ro}/*.md"})

    def test_shell_find_delete_blocked(self):
        self.assert_blocked("terminal", {"command": f"find {self.ro} -delete"})

    def test_shell_find_delete_via_symlink_blocked(self):
        self.assert_blocked("terminal", {"command": f"find {self.alias} -delete"})

    def test_shell_find_read_allowed(self):
        self.assert_allowed("terminal", {"command": f"find {self.ro} -name '*.md'"})

    def test_shell_ed_blocked(self):
        self.assert_blocked("terminal", {"command": f"ed {self.ro}/a.md"})

    def test_shell_ex_blocked(self):
        self.assert_blocked("terminal", {"command": f"ex {self.ro}/a.md"})

    def test_shell_awk_redirect_into_ro_blocked(self):
        self.assert_blocked(
            "terminal", {"command": f"awk '{{ print $0 > \"{self.ro}/a.md\" }}'"}
        )

    def test_shell_awk_append_into_ro_blocked(self):
        self.assert_blocked(
            "terminal",
            {"command": f"awk 'BEGIN {{ print \"x\" >> \"{self.ro}/a.md\" }}'"},
        )

    def test_shell_awk_read_allowed(self):
        self.assert_allowed(
            "terminal", {"command": f"awk '{{ print $0 }}' {self.ro}/a.md"}
        )

    # --- find -exec / xargs / awk system() -------------------------------
    def test_shell_find_exec_rm_blocked(self):
        self.assert_blocked(
            "terminal", {"command": f"find {self.ro} -name '*.md' -exec rm {{}} +"}
        )

    def test_shell_find_exec_sh_blocked(self):
        self.assert_blocked(
            "terminal",
            {"command": f"find {self.ro} -name '*.md' -exec sh -c 'echo x >> /dev/null' _ {{}} +"},
        )

    def test_shell_find_execdir_blocked(self):
        self.assert_blocked(
            "terminal", {"command": f"find {self.ro} -execdir rm {{}} +"}
        )

    def test_shell_xargs_rm_blocked(self):
        self.assert_blocked(
            "terminal", {"command": f"find {self.ro} -print0 | xargs -0 rm"}
        )

    def test_shell_xargs_sh_c_blocked(self):
        self.assert_blocked(
            "terminal",
            {"command": f"find {self.ro} -print0 | xargs -0 sh -c 'echo x > /dev/null' _"},
        )

    def test_shell_awk_system_blocked(self):
        self.assert_blocked(
            "terminal",
            {"command": f"awk 'BEGIN {{ system(\"rm -rf {self.ro}\") }}'"},
        )

    # --- interpreter -c / -e payloads -------------------------------------
    def test_shell_python_c_rmtree_blocked(self):
        self.assert_blocked(
            "terminal",
            {"command": f"python3 -c \"import shutil; shutil.rmtree('{self.ro}')\""},
        )

    def test_shell_python_c_os_remove_blocked(self):
        self.assert_blocked(
            "terminal",
            {"command": f"python3 -c \"import os; os.remove('{self.ro}/a.md')\""},
        )

    def test_shell_bash_c_rm_blocked(self):
        self.assert_blocked(
            "terminal", {"command": f"bash -c 'rm -rf {self.ro}'"}
        )

    def test_shell_sh_c_write_blocked(self):
        self.assert_blocked(
            "terminal", {"command": f"sh -c 'echo x > {self.ro}/a.md'"}
        )

    def test_shell_python_c_read_allowed(self):
        self.assert_allowed(
            "terminal",
            {"command": f"python3 -c \"import os; print(os.listdir('{self.ro}'))\""},
        )

    def test_shell_reads_allowed(self):
        self.assert_allowed("terminal", {"command": f"cat {self.ro}/a.md"})
        self.assert_allowed("terminal", {"command": f"grep -rn foo {self.ro}"})
        self.assert_allowed("terminal", {"command": f"grep -rn rm {self.ro}"})
        self.assert_allowed("terminal", {"command": f"ls -la {self.ro}"})
        self.assert_allowed("terminal", {"command": f"find {self.ro} -name '*.md' | xargs grep foo"})
        self.assert_allowed("terminal", {"command": "awk '$1 > 0 { print $0 }' a.md", "cwd": str(self.ro)})
        self.assert_allowed("terminal", {"command": "python3 -c 'if 2 > 0: print(1)'", "cwd": str(self.ro)})

    def test_chained_git_and_prefixed_interpreter_bypasses_blocked(self):
        self.assert_blocked("terminal", {"command": f"git status && git -C {self.ro} checkout -- ."})
        self.assert_blocked("terminal", {"command": f"python3 -u -c \"import shutil; shutil.rmtree('{self.ro}')\""})
        self.assert_blocked("terminal", {"command": f"/bin/rm -rf {self.ro}/a.md"})
        self.assert_blocked("terminal", {"command": f"dd if=/dev/zero of={self.ro}/a.md bs=1 count=1"})
        self.assert_blocked("terminal", {"command": f"cd {self.ro} && rm a.md"})

    def test_shell_write_outside_ro_allowed(self):
        self.assert_allowed("terminal", {"command": f"touch {self.rw}/x.md"})
        self.assert_allowed("terminal", {"command": "touch /tmp/vault-ro-guard-x"})

    # --- git read-only subcommands -----------------------------------------
    def test_git_readonly_subcommands_allowed(self):
        self.assert_allowed("terminal", {"command": f"git -C {self.ro} log"})
        self.assert_allowed(
            "terminal", {"command": "git status --porcelain", "cwd": str(self.ro)}
        )
        self.assert_allowed(
            "terminal", {"command": "git status --porcelain RO", "cwd": str(self.vault)}
        )

    def test_git_write_subcommands_blocked(self):
        self.assert_blocked(
            "terminal", {"command": "git checkout -- RO/", "cwd": str(self.vault)}
        )
        self.assert_blocked(
            "terminal", {"command": f"git -C {self.ro} checkout -- ."}
        )

    def test_git_add_allowed_outside_ro(self):
        self.assert_allowed(
            "terminal", {"command": "git add -A", "cwd": str(self.vault)}
        )

    # --- fail closed on malformed / unknown input --------------------------
    def test_malformed_json_blocked(self):
        self.assert_blocked(raw_stdin="this is not json")

    def test_non_object_json_blocked(self):
        self.assert_blocked(raw_stdin="[1, 2, 3]")

    def test_unknown_write_tool_blocked(self):
        self.assert_blocked("apply_edit", {"path": str(self.ro / "x.md")})

    def test_empty_tool_name_blocked(self):
        self.assert_blocked("", {"path": str(self.ro / "x.md")})

    def test_write_tool_non_object_input_blocked(self):
        self.assert_blocked(raw_stdin=json.dumps({"tool_name": "write_file", "tool_input": "oops"}))


if __name__ == "__main__":
    unittest.main()
