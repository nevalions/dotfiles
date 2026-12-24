from __future__ import annotations

from contextlib import redirect_stdout
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
FACTORY_LIB_PARENT = REPO_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL_PATH = REPO_ROOT / "factory" / ".local" / "bin" / "factory-ctl"

if str(FACTORY_LIB_PARENT) not in sys.path:
    sys.path.insert(0, str(FACTORY_LIB_PARENT))

from lib import beads as beads_mod
from lib import controller as controller_mod
from lib import kube_watch as kube_watch_mod
from lib.herdr_backends import HerdrError
from lib.ledger import FactoryLedger


def _load_factory_ctl_module() -> object:
    loader = importlib.machinery.SourceFileLoader("factory_ctl_beads_dolt_test", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _make_cp(
    args: list[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


def _create_embedded_db(beads_dir: Path, name: str, *, valid_state: bool = True, has_manifest: bool = True) -> Path:
    db_dir = beads_dir / "embeddeddolt" / name
    dolt_dir = db_dir / ".dolt"
    noms_dir = dolt_dir / "noms"
    noms_dir.mkdir(parents=True, exist_ok=True)
    if valid_state:
        (dolt_dir / "repo_state.json").write_text(json.dumps({"head": "abc123"}), encoding="utf-8")
    if has_manifest:
        (noms_dir / "manifest").write_text("5:main:deadbeef", encoding="utf-8")
    return db_dir


class TestBeadsErrorClassification(unittest.TestCase):
    def test_classify_bd_error_and_warnings(self) -> None:
        err_1105 = "Error 1105 (HY000): Merge conflict detected, @autocommit transaction rolled back"
        self.assertTrue(beads_mod.is_embeddeddolt_conflict_error(err_1105))
        self.assertEqual(beads_mod.classify_bd_error(err_1105), "merge_conflict_1105")
        self.assertEqual(beads_mod.classify_bd_error("issue kube-rznx2 is already closed"), "already_closed")
        self.assertEqual(beads_mod.classify_bd_error("workspace gate acquisition failed: lock busy"), "lock_busy")
        self.assertEqual(beads_mod.classify_bd_error("incomplete database directory .beads/embeddeddolt/beads/.dolt/repo_state.json"), "incomplete_db")
        self.assertEqual(beads_mod.classify_bd_error("command timed out", timed_out=True), "timeout")

        stderr = (
            "WARN[0000] incomplete database directory: .beads/embeddeddolt/beads/.dolt/repo_state.json\n"
            "WARN[0000] incomplete database directory: .beads/embeddeddolt/beads/.dolt/repo_state.json\n"
            "NOTE: bd --json output format will change in v2.0\n"
        )
        warnings = beads_mod.extract_bd_warnings("", stderr)
        self.assertEqual(len(warnings), 1)
        self.assertIn("incomplete database directory", warnings[0])

        json_with_warn_fields = (
            json.dumps(
                [
                    {
                        "id": "dotfiles-dtr",
                        "title": "Fix warning on repo_state.json",
                        "description": "warning: incomplete database directory repo_state.json",
                    }
                ]
            )
            + "\nNOTE: bd --json output format will change in v2.0\n"
        )
        self.assertEqual(beads_mod.extract_bd_warnings(json_with_warn_fields, ""), [])


class TestEmbeddedDoltLayoutAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.lock_dir = self.tmp_path / "locks"
        self._old_lock_dir = os.environ.get("FACTORY_BEADS_LOCK_DIR")
        os.environ["FACTORY_BEADS_LOCK_DIR"] = str(self.lock_dir)

    def tearDown(self) -> None:
        if self._old_lock_dir is None:
            os.environ.pop("FACTORY_BEADS_LOCK_DIR", None)
        else:
            os.environ["FACTORY_BEADS_LOCK_DIR"] = self._old_lock_dir
        self._tmp.cleanup()

    def test_inspect_embeddeddolt_layout_fixtures(self) -> None:
        repo = self.tmp_path / "kube-lvl47"
        beads_dir = repo / ".beads"
        beads_dir.mkdir(parents=True)
        (beads_dir / "metadata.json").write_text(
            json.dumps({"dolt_mode": "embedded", "dolt_database": "kube", "backend": "dolt"}),
            encoding="utf-8",
        )
        _create_embedded_db(beads_dir, "kube", valid_state=True, has_manifest=True)
        _create_embedded_db(beads_dir, "beads", valid_state=False, has_manifest=False)
        (beads_dir / "embeddeddolt.gate.lock").write_text("", encoding="utf-8")

        layout = beads_mod.inspect_embeddeddolt_layout(repo)
        self.assertTrue(layout["active_database_healthy"])
        self.assertFalse(layout["incomplete_active"])
        self.assertEqual(layout["incomplete_inactive_dirs"], ["beads"])
        self.assertEqual(len(layout["lock_files"]), 1)

        (beads_dir / "embeddeddolt" / "kube" / ".dolt" / "noms" / "manifest").unlink()
        layout_bad_active = beads_mod.inspect_embeddeddolt_layout(repo)
        self.assertFalse(layout_bad_active["active_database_healthy"])
        self.assertTrue(layout_bad_active["incomplete_active"])

        redirect_repo = self.tmp_path / "redirected"
        (redirect_repo / ".beads").mkdir(parents=True)
        (redirect_repo / ".beads" / "redirect").write_text(str(beads_dir), encoding="utf-8")
        layout_redirect = beads_mod.inspect_embeddeddolt_layout(redirect_repo)
        self.assertEqual(layout_redirect["beads_dir"], str(beads_dir.resolve()))

        no_meta_repo = self.tmp_path / "no-meta"
        _create_embedded_db(no_meta_repo / ".beads", "stray", valid_state=False, has_manifest=False)
        layout_no_meta = beads_mod.inspect_embeddeddolt_layout(no_meta_repo)
        self.assertEqual(layout_no_meta["incomplete_inactive_dirs"], [])
        self.assertEqual(layout_no_meta["databases"][0]["classification"], "incomplete_unknown")

    def test_recover_beads_dolt_dry_run_quarantine_and_conflicts(self) -> None:
        repo = self.tmp_path / "kube-lvl47"
        beads_dir = repo / ".beads"
        beads_dir.mkdir(parents=True)
        (beads_dir / "metadata.json").write_text(
            json.dumps({"dolt_mode": "embedded", "dolt_database": "kube", "backend": "dolt"}),
            encoding="utf-8",
        )
        kube_dir = _create_embedded_db(beads_dir, "kube", valid_state=True, has_manifest=True)
        extra_dir = _create_embedded_db(beads_dir, "extra", valid_state=True, has_manifest=True)
        stray_dir = _create_embedded_db(beads_dir, "beads", valid_state=False, has_manifest=False)

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if "conflicts" in cmd and "list" in cmd:
                return _make_cp(cmd, stdout=json.dumps([]))
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "merging": True, "dirty": False}))
            return _make_cp(cmd, stdout="{}")

        dry = beads_mod.recover_beads_dolt(repo, quarantine_incomplete=True, dry_run=True, run_fn=fake_run)
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["status"], "would_recover")
        self.assertTrue(stray_dir.exists())
        self.assertFalse(any("resolve" in c for c in calls))

        calls.clear()
        res = beads_mod.recover_beads_dolt(repo, quarantine_incomplete=True, dry_run=False, run_fn=fake_run)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "recovered")
        self.assertTrue(kube_dir.exists())
        self.assertTrue(extra_dir.exists())
        self.assertFalse(stray_dir.exists())
        quarantined = list((beads_dir / ".quarantine").glob("embeddeddolt-beads-*"))
        self.assertEqual(len(quarantined), 1)
        self.assertIn(["bd", "conflicts", "resolve", "--conclude"], calls)

        def dirty_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if "conflicts" in cmd and "list" in cmd:
                return _make_cp(cmd, stdout=json.dumps([]))
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "has_uncommitted": True}))
            return _make_cp(cmd, stdout="{}")

        calls.clear()
        res_dirty = beads_mod.recover_beads_dolt(repo, run_fn=dirty_run)
        self.assertTrue(res_dirty["ok"])
        self.assertIn(["bd", "dolt", "commit", "-m", "factory: commit pending beads working set"], calls)

        conflict_count = {"n": 2}

        def conflict_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if "conflicts" in cmd and "list" in cmd:
                payload = [{"table": "issues"}, {"table": "labels"}] if conflict_count["n"] > 0 else []
                return _make_cp(cmd, stdout=json.dumps(payload))
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "merging": conflict_count["n"] > 0}))
            if "resolve" in cmd and "--theirs" in cmd:
                conflict_count["n"] = 0
                return _make_cp(cmd, stdout="resolved")
            return _make_cp(cmd, stdout="ok")

        calls.clear()
        fail_closed = beads_mod.recover_beads_dolt(repo, conflict_strategy=None, run_fn=conflict_run)
        self.assertFalse(fail_closed["ok"])
        self.assertEqual(fail_closed["status"], "conflicts_require_strategy")
        self.assertIn("issues", fail_closed["error"])

        calls.clear()
        resolved = beads_mod.recover_beads_dolt(repo, conflict_strategy="theirs", run_fn=conflict_run)
        self.assertTrue(resolved["ok"])
        self.assertIn(["bd", "conflicts", "resolve", "--all", "--theirs"], calls)

        bad_active_repo = self.tmp_path / "bad-active"
        bad_beads = bad_active_repo / ".beads"
        bad_beads.mkdir(parents=True)
        (bad_beads / "metadata.json").write_text(json.dumps({"dolt_database": "kube"}), encoding="utf-8")
        _create_embedded_db(bad_beads, "kube", valid_state=False, has_manifest=False)
        stray2 = _create_embedded_db(bad_beads, "beads", valid_state=False, has_manifest=False)
        res_refused = beads_mod.recover_beads_dolt(bad_active_repo, quarantine_incomplete=True, run_fn=fake_run)
        self.assertTrue(stray2.exists())
        self.assertFalse(res_refused["ok"])
        self.assertEqual(res_refused["status"], "refused_unhealthy_active")
        self.assertIn("not healthy", res_refused["error"])
        self.assertTrue(any(a.get("skipped") for a in res_refused["actions"]))

    def test_live_bd_131_conflicts_schema_and_lock_timeout_and_collision(self) -> None:
        repo = self.tmp_path / "kube-131"
        beads_dir = repo / ".beads"
        beads_dir.mkdir(parents=True)
        (beads_dir / "metadata.json").write_text(json.dumps({"dolt_database": "kube"}), encoding="utf-8")
        _create_embedded_db(beads_dir, "kube", valid_state=True, has_manifest=True)

        def bd_131_conflicts(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "conflicts" in cmd and "list" in cmd:
                return _make_cp(
                    cmd,
                    stdout=json.dumps(
                        {
                            "blockers": {"merging": True},
                            "conflicts": 2,
                            "schema_version": 1,
                            "tables": ["issues"],
                        }
                    ),
                )
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "commit": "abc", "schema_version": 1}))
            return _make_cp(cmd, stdout="{}")

        diag = beads_mod.diagnose_beads_dolt(repo, run_fn=bd_131_conflicts)
        self.assertEqual(diag["status"], "conflicts")
        self.assertEqual(diag["probe"]["conflicts"], 2)
        self.assertTrue(diag["probe"]["merging"])
        self.assertEqual(diag["probe"]["conflicted_tables"], ["issues"])

        rec_fail = beads_mod.recover_beads_dolt(repo, conflict_strategy=None, run_fn=bd_131_conflicts)
        self.assertFalse(rec_fail["ok"])
        self.assertEqual(rec_fail["status"], "conflicts_require_strategy")
        self.assertIn("issues", rec_fail["error"])

        def bd_131_unconcluded(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "conflicts" in cmd and "list" in cmd:
                return _make_cp(
                    cmd,
                    stdout=json.dumps({"blockers": {"merging": True}, "conflicts": 0, "schema_version": 1, "tables": []}),
                )
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "commit": "abc"}))
            if "resolve" in cmd and "--conclude" in cmd:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=30.0)
            return _make_cp(cmd, stdout="{}")

        rec_to = beads_mod.recover_beads_dolt(repo, run_fn=bd_131_unconcluded)
        self.assertFalse(rec_to["ok"])
        self.assertEqual(rec_to["status"], "error")
        self.assertIn("conclude", rec_to["error"])

        with mock.patch("lib.beads._repo_bd_lock", side_effect=TimeoutError("lock busy")):
            rec_lock = beads_mod.recover_beads_dolt(repo, run_fn=bd_131_conflicts)
            self.assertFalse(rec_lock["ok"])
            self.assertEqual(rec_lock["status"], "error")
            self.assertIn("lock busy", rec_lock["error"])

            with mock.patch("lib.beads.list_dolt_remotes", return_value=([{"name": "origin"}], None)):
                sync_lock = beads_mod.sync_local_repo_dolt(repo)
            self.assertFalse(sync_lock["ok"])
            self.assertEqual(sync_lock["status"], "error")
            self.assertIn("lock busy", sync_lock["error"])

        _create_embedded_db(beads_dir, "beads", valid_state=False, has_manifest=False)
        q_dir = beads_dir / ".quarantine"
        q_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch("lib.beads.datetime") as mock_dt:
            mock_dt.now.return_value.strftime.return_value = "20261215T000000Z"
            (q_dir / "embeddeddolt-beads-20261215T000000Z").mkdir()
            rec_col = beads_mod.recover_beads_dolt(
                repo,
                quarantine_incomplete=True,
                run_fn=lambda cmd, **kw: _make_cp(cmd, stdout=json.dumps({"conflicts": 0, "tables": []})),
            )
        self.assertTrue(rec_col["ok"])
        self.assertEqual(rec_col["status"], "recovered")
        self.assertTrue((q_dir / "embeddeddolt-beads-20261215T000000Z-1").is_dir())


class TestMutationRecoveryAndReadonly(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.repo = self.tmp_path / "kube-lvl47"
        beads_dir = self.repo / ".beads"
        beads_dir.mkdir(parents=True)
        (beads_dir / "metadata.json").write_text(
            json.dumps({"dolt_mode": "embedded", "dolt_database": "kube", "backend": "dolt"}),
            encoding="utf-8",
        )
        _create_embedded_db(beads_dir, "kube", valid_state=True, has_manifest=True)
        _create_embedded_db(beads_dir, "beads", valid_state=False, has_manifest=False)
        self._old_lock_dir = os.environ.get("FACTORY_BEADS_LOCK_DIR")
        os.environ["FACTORY_BEADS_LOCK_DIR"] = str(self.tmp_path / "locks")

    def tearDown(self) -> None:
        if self._old_lock_dir is None:
            os.environ.pop("FACTORY_BEADS_LOCK_DIR", None)
        else:
            os.environ["FACTORY_BEADS_LOCK_DIR"] = self._old_lock_dir
        self._tmp.cleanup()

    def test_close_bead_transient_1105_and_push_no_adopt(self) -> None:
        calls: list[list[str]] = []
        close_attempts = {"n": 0}

        def fake_subproc(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[:2] == ["bd", "close"]:
                close_attempts["n"] += 1
                if close_attempts["n"] == 1:
                    return _make_cp(
                        cmd,
                        returncode=1,
                        stderr=(
                            "WARN[0000] incomplete database directory: .beads/embeddeddolt/beads/.dolt/repo_state.json\n"
                            "Error 1105 (HY000): Merge conflict detected, @autocommit transaction rolled back"
                        ),
                    )
                return _make_cp(cmd, returncode=0, stdout="Closed kube-rznx2")
            if "conflicts" in cmd and "list" in cmd:
                return _make_cp(cmd, stdout=json.dumps([]))
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "merging": False, "dirty": False}))
            if cmd[:3] == ["bd", "dolt", "push"]:
                return _make_cp(cmd, returncode=0, stdout="pushed")
            return _make_cp(cmd, returncode=0, stdout="{}")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_subproc):
            res = beads_mod.close_bead(self.repo, "kube-rznx2", reason="verified stale", sleep_fn=lambda _: None)

        self.assertTrue(res["ok"])
        self.assertTrue(res["dolt_pushed"])
        self.assertIn("backoff_retry_1105", res["recovery_actions"])
        self.assertTrue(any("incomplete database directory" in w for w in res["warnings"]))
        self.assertIn(["bd", "dolt", "push", "--no-adopt"], calls)

    def test_close_bead_auto_conclude_and_dirty_commit(self) -> None:
        merging_flag = {"val": True}
        close_attempts = {"n": 0}

        def fake_conclude(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["bd", "close"]:
                close_attempts["n"] += 1
                if close_attempts["n"] == 1:
                    return _make_cp(cmd, returncode=1, stderr="Error 1105 (HY000): Merge conflict detected, @autocommit transaction rolled back")
                return _make_cp(cmd, returncode=0, stdout="Closed kube-d667o")
            if "conflicts" in cmd and "list" in cmd:
                return _make_cp(cmd, stdout=json.dumps([]))
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "merging": merging_flag["val"]}))
            if "resolve" in cmd and "--conclude" in cmd:
                merging_flag["val"] = False
                return _make_cp(cmd, returncode=0, stdout="concluded")
            return _make_cp(cmd, returncode=0, stdout="{}")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_conclude):
            res = beads_mod.close_bead(self.repo, "kube-d667o", reason="verified stale", push_dolt=False, sleep_fn=lambda _: None)
        self.assertTrue(res["ok"])
        self.assertIn("auto_conclude_clean_merge", res["recovery_actions"])

        dirty_flag = {"val": True}
        close_attempts["n"] = 0

        def fake_dirty(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["bd", "close"]:
                close_attempts["n"] += 1
                if close_attempts["n"] == 1:
                    return _make_cp(cmd, returncode=1, stderr="Error 1105 (HY000): Merge conflict detected, @autocommit transaction rolled back")
                return _make_cp(cmd, returncode=0, stdout="Closed kube-d667o")
            if "conflicts" in cmd and "list" in cmd:
                return _make_cp(cmd, stdout=json.dumps([]))
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "has_uncommitted": dirty_flag["val"]}))
            if cmd[:3] == ["bd", "dolt", "commit"]:
                dirty_flag["val"] = False
                return _make_cp(cmd, returncode=0, stdout="committed")
            return _make_cp(cmd, returncode=0, stdout="{}")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_dirty):
            res_dirty = beads_mod.close_bead(self.repo, "kube-d667o", reason="verified stale", push_dolt=False, sleep_fn=lambda _: None)
        self.assertTrue(res_dirty["ok"])
        self.assertIn("auto_commit_dirty_working_set", res_dirty["recovery_actions"])

    def test_close_bead_persistent_conflicts_and_already_closed_and_timeout(self) -> None:
        conflicts = {"n": 2}
        close_attempts = {"n": 0}

        def fake_conflicts(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["bd", "close"]:
                close_attempts["n"] += 1
                if conflicts["n"] > 0:
                    return _make_cp(cmd, returncode=1, stderr="Error 1105 (HY000): Merge conflict detected, @autocommit transaction rolled back")
                return _make_cp(cmd, returncode=0, stdout="Closed kube-rznx2")
            if "conflicts" in cmd and "list" in cmd:
                payload = [{"table": "issues"}, {"table": "issues"}] if conflicts["n"] > 0 else []
                return _make_cp(cmd, stdout=json.dumps(payload))
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main", "merging": conflicts["n"] > 0}))
            if "resolve" in cmd and "--theirs" in cmd:
                conflicts["n"] = 0
                return _make_cp(cmd, returncode=0, stdout="resolved")
            return _make_cp(cmd, returncode=0, stdout="{}")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_conflicts):
            with self.assertRaises(RuntimeError) as ctx:
                beads_mod.close_bead(self.repo, "kube-rznx2", reason="verified", push_dolt=False, sleep_fn=lambda _: None)
        self.assertIn("factory-ctl bead doctor", str(ctx.exception))
        self.assertIn("issues", str(ctx.exception))

        close_attempts["n"] = 0
        with mock.patch("lib.beads.subprocess.run", side_effect=fake_conflicts):
            res = beads_mod.close_bead(
                self.repo,
                "kube-rznx2",
                reason="verified",
                push_dolt=False,
                conflict_strategy="theirs",
                sleep_fn=lambda _: None,
            )
        self.assertTrue(res["ok"])
        self.assertIn("resolved_conflicts_theirs", res["recovery_actions"])

        with mock.patch("lib.beads.subprocess.run", return_value=_make_cp(["bd", "close"], returncode=1, stderr="issue kube-rznx2 is already closed")):
            with self.assertRaises(RuntimeError) as ctx2:
                beads_mod.close_bead(self.repo, "kube-rznx2", reason="verified", push_dolt=False)
        self.assertIn("already closed", str(ctx2.exception).lower())

        attempt_num = {"n": 0}

        def retry_already_closed(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["bd", "close"]:
                attempt_num["n"] += 1
                if attempt_num["n"] == 1:
                    return _make_cp(cmd, returncode=1, stderr="workspace gate acquisition failed: lock busy")
                return _make_cp(cmd, returncode=1, stderr="issue kube-rznx2 is already closed")
            if "show" in cmd:
                return _make_cp(cmd, returncode=0, stdout=json.dumps([{"id": "kube-rznx2", "status": "closed"}]))
            return _make_cp(cmd, returncode=0, stdout="{}")

        with mock.patch("lib.beads.subprocess.run", side_effect=retry_already_closed):
            res_ac = beads_mod.close_bead(self.repo, "kube-rznx2", reason="verified", push_dolt=False, sleep_fn=lambda _: None)
        self.assertTrue(res_ac["ok"])
        self.assertIn("verified_already_closed_after_retry", res_ac["recovery_actions"])

        with mock.patch("lib.beads.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["bd", "close"], timeout=30.0)):
            with self.assertRaises(RuntimeError) as ctx_to:
                beads_mod.close_bead(self.repo, "kube-rznx2", reason="verified", push_dolt=False)
        self.assertIn("incomplete_inactive_dirs=['beads']", str(ctx_to.exception))

    def test_inspect_bead_context_and_controller_read_beads_issue(self) -> None:
        noisy_stdout = (
            "WARN[0000] incomplete database directory: .beads/embeddeddolt/beads/.dolt/repo_state.json\n"
            + json.dumps([{"id": "kube-rznx2", "title": "Stale kube alert", "status": "open"}])
            + "\nNOTE: bd --json output format will change in v2.0\n"
        )

        def fake_inspect(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["git", "-C"]:
                return _make_cp(cmd, returncode=0, stdout="main\n")
            if "show" in cmd:
                return _make_cp(cmd, returncode=0, stdout=noisy_stdout)
            if "list" in cmd:
                return _make_cp(cmd, returncode=0, stdout=json.dumps([]))
            return _make_cp(cmd, returncode=0, stdout="")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_inspect):
            ctx = beads_mod.inspect_bead_context(self.repo, "kube-rznx2")
            issue_dict = controller_mod._read_beads_issue(self.repo, "kube-rznx2")

        self.assertEqual(ctx["bead"]["id"], "kube-rznx2")
        self.assertEqual(issue_dict["id"], "kube-rznx2")
        self.assertTrue(any("incomplete database directory" in w for w in ctx["bead_warnings"]))
        self.assertEqual(ctx["dolt_diagnostics"]["incomplete_inactive_dirs"], ["beads"])

        list_calls = {"n": 0}

        def fake_timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["git", "-C"]:
                return _make_cp(cmd, returncode=0, stdout="main\n")
            if "show" in cmd:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=30.0)
            if "list" in cmd:
                list_calls["n"] += 1
                return _make_cp(cmd, returncode=0, stdout="[]")
            return _make_cp(cmd, returncode=0, stdout="")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_timeout):
            ctx_to = beads_mod.inspect_bead_context(self.repo, "kube-rznx2", timeout=30.0)

        self.assertEqual(list_calls["n"], 0)
        self.assertEqual(ctx_to["bead_error_kind"], "timeout")
        self.assertEqual(ctx_to["dolt_diagnostics"]["incomplete_inactive_dirs"], ["beads"])

        show_calls: list[list[str]] = []

        def fake_fallback_and_lock(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            show_calls.append(list(cmd))
            if "--readonly" in cmd:
                return _make_cp(cmd, returncode=1, stderr="Error: unknown flag: --readonly")
            if len([c for c in show_calls if "show" in c]) == 2:
                return _make_cp(cmd, returncode=1, stderr="workspace gate acquisition failed")
            return _make_cp(cmd, returncode=0, stdout=json.dumps([{"id": "kube-rznx2", "title": "Recovered"}]))

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_fallback_and_lock):
            detail, err = beads_mod.get_bead_detail(self.repo, "kube-rznx2", sleep_fn=lambda _: None)

        self.assertIsNone(err)
        assert detail is not None
        self.assertEqual(detail.title, "Recovered")
        self.assertIn(["bd", "show", "kube-rznx2", "--json"], show_calls)

        neg_calls: list[list[str]] = []

        def fake_readonly_not_unknown(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            neg_calls.append(list(cmd))
            return _make_cp(cmd, returncode=1, stderr="cannot open database in --readonly mode")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_readonly_not_unknown):
            neg_detail, neg_err = beads_mod.get_bead_detail(self.repo, "kube-rznx2")
        self.assertIsNone(neg_detail)
        self.assertIn("--readonly mode", neg_err or "")
        self.assertEqual(neg_calls, [["bd", "--readonly", "show", "kube-rznx2", "--json"]])

    def test_label_create_file_bead_error_1105_and_lock_timeout(self) -> None:
        with mock.patch("lib.beads._repo_bd_lock", side_effect=TimeoutError("repo lock held")):
            with self.assertRaises(RuntimeError) as lock_ctx:
                beads_mod.close_bead(self.repo, "kube-rznx2", reason="verified", push_dolt=False)
        self.assertIn("repo lock held", str(lock_ctx.exception))

        attempts = {"label": 0, "create": 0}

        def fake_mut(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["bd", "label"]:
                attempts["label"] += 1
                if attempts["label"] == 1:
                    return _make_cp(cmd, returncode=1, stderr="Error 1105 (HY000): Merge conflict detected, @autocommit transaction rolled back")
                return _make_cp(cmd, returncode=0, stdout="labeled")
            if cmd[:2] == ["bd", "create"]:
                attempts["create"] += 1
                if attempts["create"] == 1:
                    return _make_cp(cmd, returncode=1, stderr="Error 1105 (HY000): Merge conflict detected, @autocommit transaction rolled back")
                return _make_cp(cmd, returncode=0, stdout=json.dumps({"id": "kube-999", "title": "New", "status": "open"}))
            if "conflicts" in cmd and "list" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"conflicts": 0, "tables": []}))
            if "vc" in cmd and "status" in cmd:
                return _make_cp(cmd, stdout=json.dumps({"branch": "main"}))
            return _make_cp(cmd, returncode=0, stdout="{}")

        with mock.patch("lib.beads.subprocess.run", side_effect=fake_mut):
            lbl_res = beads_mod.label_bead(self.repo, "kube-rznx2", add=["stale"], push_dolt=False, sleep_fn=lambda _: None)
            file_res = beads_mod.file_bead(self.repo, "New", push_dolt=False, sleep_fn=lambda _: None)
        self.assertTrue(lbl_res["ok"])
        self.assertIn("backoff_retry_1105", lbl_res["recovery_actions"])
        self.assertTrue(file_res["ok"])
        self.assertIn("backoff_retry_1105", file_res["recovery_actions"])


class TestRepoAdvisoryLockAndCliAndKubeWatch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.repo = self.tmp_path / "kube-lvl47"
        beads_dir = self.repo / ".beads"
        beads_dir.mkdir(parents=True)
        (beads_dir / "config.yaml").write_text("prefix: kube\n", encoding="utf-8")
        (beads_dir / "metadata.json").write_text(
            json.dumps({"dolt_mode": "embedded", "dolt_database": "kube", "backend": "dolt"}),
            encoding="utf-8",
        )
        _create_embedded_db(beads_dir, "kube", valid_state=True, has_manifest=True)
        _create_embedded_db(beads_dir, "beads", valid_state=False, has_manifest=False)
        self.lock_dir = self.tmp_path / "locks"
        self._old_lock_dir = os.environ.get("FACTORY_BEADS_LOCK_DIR")
        os.environ["FACTORY_BEADS_LOCK_DIR"] = str(self.lock_dir)

    def tearDown(self) -> None:
        if self._old_lock_dir is None:
            os.environ.pop("FACTORY_BEADS_LOCK_DIR", None)
        else:
            os.environ["FACTORY_BEADS_LOCK_DIR"] = self._old_lock_dir
        self._tmp.cleanup()

    def test_repo_bd_lock_reentrant_and_cross_process_contention(self) -> None:
        with beads_mod._repo_bd_lock(self.repo, timeout=2.0) as lock_path:
            self.assertIsNotNone(lock_path)
            assert lock_path is not None
            self.assertTrue(str(lock_path).startswith(str(self.lock_dir)))
            self.assertFalse((self.repo / ".beads" / lock_path.name).exists())
            with beads_mod._repo_bd_lock(self.repo, timeout=2.0) as inner_path:
                self.assertEqual(lock_path, inner_path)

            hold_code = (
                "import sys, time; "
                f"sys.path.insert(0, {str(FACTORY_LIB_PARENT)!r}); "
                "from lib import beads; "
                f"beads._repo_bd_lock({str(self.repo)!r}, timeout=0.15).__enter__()"
            )
            proc = subprocess.run(
                [sys.executable, "-c", hold_code],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Timed out", proc.stderr)

        with beads_mod._repo_bd_lock(self.repo, timeout=1.0) as reacquired:
            self.assertIsNotNone(reacquired)

    def test_kube_watch_best_effort_dolt_sync_uses_no_adopt_and_lock(self) -> None:
        calls: list[list[str]] = []

        def fake_kw_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            return _make_cp(cmd, returncode=0)

        with mock.patch("lib.kube_watch.subprocess.run", side_effect=fake_kw_run):
            kube_watch_mod._best_effort_dolt_sync(self.repo, "push")

        self.assertEqual(calls, [["bd", "dolt", "push", "--no-adopt"]])

    def test_cli_bead_doctor_repair_close_inspect_end_to_end(self) -> None:
        bin_dir = self.tmp_path / "bin"
        bin_dir.mkdir(parents=True)
        state_file = self.tmp_path / "bd_state.json"
        state_file.write_text(
            json.dumps({"close_attempts": 0, "merging": True, "conflicts": 0}),
            encoding="utf-8",
        )
        fake_bd = bin_dir / "bd"
        fake_bd.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

state_path = Path({str(state_file)!r})
state = json.loads(state_path.read_text())
args = sys.argv[1:]
if "--readonly" in args:
    args = [a for a in args if a != "--readonly"]

if args[:2] == ["conflicts", "list"]:
    print(json.dumps([]))
    sys.exit(0)
if args[:2] == ["vc", "status"]:
    print(json.dumps({{"branch": "main", "merging": state["merging"], "dirty": False}}))
    sys.exit(0)
if args[:3] == ["conflicts", "resolve", "--conclude"]:
    state["merging"] = False
    state_path.write_text(json.dumps(state))
    print("concluded")
    sys.exit(0)
if args[:1] == ["show"]:
    print("WARN[0000] incomplete database directory: .beads/embeddeddolt/beads/.dolt/repo_state.json", file=sys.stderr)
    print(json.dumps([{{"id": args[1], "title": "Verified alert", "status": "open"}}]))
    print("NOTE: bd --json output format will change in v2.0")
    sys.exit(0)
if args[:1] == ["list"]:
    print(json.dumps([]))
    sys.exit(0)
if args[:1] == ["close"]:
    state["close_attempts"] += 1
    state_path.write_text(json.dumps(state))
    if state["merging"]:
        print("Error 1105 (HY000): Merge conflict detected, @autocommit transaction rolled back", file=sys.stderr)
        sys.exit(1)
    print(f"Closed {{args[1]}}")
    sys.exit(0)
if args[:3] == ["dolt", "push", "--no-adopt"]:
    print("pushed")
    sys.exit(0)
print(json.dumps({{"id": "kube-new1", "title": "Created", "status": "open"}}))
""",
            encoding="utf-8",
        )
        fake_bd.chmod(0o755)

        ctl_mod = _load_factory_ctl_module()
        db_path = str(self.tmp_path / "factory.db")
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_doc = ctl_mod.main(["--db", db_path, "bead", "doctor", "--repo", str(self.repo), "--json"])
            self.assertEqual(rc_doc, 1)
            doc_out = json.loads(buf.getvalue())
            self.assertEqual(doc_out["status"], "conflicts")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_rep = ctl_mod.main(["--db", db_path, "bead", "repair", "--repo", str(self.repo), "--quarantine-incomplete", "--json"])
            self.assertEqual(rc_rep, 0)
            rep_out = json.loads(buf.getvalue())
            self.assertTrue(rep_out["ok"])
            self.assertEqual(rep_out["layout"]["incomplete_inactive_dirs"], [])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_ins = ctl_mod.main(["--db", db_path, "bead", "inspect", "--repo", str(self.repo), "kube-rznx2", "--timeout", "30", "--json"])
            self.assertEqual(rc_ins, 0)
            ins_out = json.loads(buf.getvalue())
            self.assertEqual(ins_out["bead"]["id"], "kube-rznx2")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_cls = ctl_mod.main(["--db", db_path, "bead", "close", "--repo", str(self.repo), "kube-rznx2", "--reason", "verified stale"])
            self.assertEqual(rc_cls, 0)
            cls_out = json.loads(buf.getvalue())
            self.assertTrue(cls_out["ok"])
            self.assertTrue(cls_out["dolt_pushed"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_lbl = ctl_mod.main(
                    ["--db", db_path, "bead", "label", "--repo", str(self.repo), "kube-rznx2", "--add", "verified", "--conflict-strategy", "theirs", "--timeout", "25", "--no-push"]
                )
            self.assertEqual(rc_lbl, 0)
            lbl_out = json.loads(buf.getvalue())
            self.assertTrue(lbl_out["ok"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_crt = ctl_mod.main(
                    ["--db", db_path, "bead", "create", "--repo", str(self.repo), "--title", "Followup", "--conflict-strategy", "ours", "--timeout", "25", "--no-push"]
                )
            self.assertEqual(rc_crt, 0)
            crt_out = json.loads(buf.getvalue())
            self.assertTrue(crt_out["ok"])
        finally:
            os.environ["PATH"] = old_path


class TestBeadsPythonHooksDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.repo = self.tmp_path / "uploader"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        beads_dir = self.repo / ".beads"
        beads_dir.mkdir(parents=True)
        (beads_dir / "metadata.json").write_text(
            json.dumps({"dolt_mode": "embedded", "dolt_database": "uploader", "backend": "dolt"}),
            encoding="utf-8",
        )
        _create_embedded_db(beads_dir, "uploader", valid_state=True, has_manifest=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _healthy_bd_run(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "conflicts" in cmd and "list" in cmd:
            return _make_cp(cmd, stdout=json.dumps({"conflicts": 0, "tables": []}))
        if "vc" in cmd and "status" in cmd:
            return _make_cp(cmd, stdout=json.dumps({"branch": "main", "commit": "abc"}))
        return _make_cp(cmd, stdout="{}")

    def test_detects_corrupted_python_hook_and_ignores_backups_and_shell_hooks(self) -> None:
        hooks_dir = self.repo / ".beads" / "hooks"
        hooks_dir.mkdir(parents=True)
        corrupted = (
            "#!/usr/bin/env python3\n"
            "print('freshness')\n"
            "# --- BEGIN BEADS INTEGRATION v1.3.1 ---\n"
            "case \"$x\" in *[!0-9]*|'') _bd_timeout_invalid=1 ;; esac\n"
            "# --- END BEADS INTEGRATION v1.3.1 ---\n"
        )
        post_checkout = hooks_dir / "post-checkout"
        post_checkout.write_text(corrupted, encoding="utf-8")
        post_checkout.chmod(0o755)
        (hooks_dir / "post-checkout.backup").write_text(corrupted, encoding="utf-8")
        (hooks_dir / "post-merge").write_text(corrupted, encoding="utf-8")
        (hooks_dir / "post-merge").chmod(0o755)
        (hooks_dir / "pre-push").write_text("#!/bin/sh\n# --- BEGIN BEADS INTEGRATION v1.3.1 ---\nexit 0\n", encoding="utf-8")
        (hooks_dir / "commit-msg").write_text("#!/usr/bin/env python3\nprint('clean')\n", encoding="utf-8")
        subprocess.run(
            ["git", "config", "--local", "core.hooksPath", str(hooks_dir)],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            check=True,
        )

        hooks = beads_mod.inspect_beads_python_hooks(self.repo)
        names = [item["name"] for item in hooks["corrupted_python_hooks"]]
        self.assertEqual(names, ["post-checkout", "post-merge"])
        by_name = {item["name"]: item for item in hooks["corrupted_python_hooks"]}
        self.assertTrue(by_name["post-checkout"]["is_active_hooks_path"])
        self.assertTrue(by_name["post-checkout"]["has_backup"])
        self.assertTrue(by_name["post-merge"]["is_active_hooks_path"])
        self.assertFalse(by_name["post-merge"]["has_backup"])

        diag = beads_mod.diagnose_beads_dolt(self.repo, run_fn=self._healthy_bd_run)
        self.assertEqual(diag["status"], "warning")
        self.assertEqual(diag["hooks"]["corrupted_python_hooks"], hooks["corrupted_python_hooks"])
        self.assertTrue(any("BEGIN BEADS INTEGRATION" in issue and "post-checkout" in issue for issue in diag["issues"]))
        self.assertTrue(any("py_compile" in action for action in diag["recommended_actions"]))

    def test_detects_local_hooks_path_outside_beads_and_ignores_global_hooks_path(self) -> None:
        global_hooks = self.tmp_path / "global-hooks"
        global_hooks.mkdir()
        (global_hooks / "post-checkout").write_text(
            "#!/usr/bin/env python3\n# --- BEGIN BEADS INTEGRATION v1.3.1 ---\n",
            encoding="utf-8",
        )
        global_cfg = self.tmp_path / "gitconfig"
        global_cfg.write_text(f"[core]\n\thooksPath = {global_hooks}\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_cfg)}, clear=False):
            clean = beads_mod.inspect_beads_python_hooks(self.repo)
        self.assertEqual(clean["local_hooks_path"], "")
        self.assertEqual(clean["corrupted_python_hooks"], [])
        self.assertEqual(clean["scanned_dirs"], [])

        custom_hooks = self.repo / ".custom-hooks"
        custom_hooks.mkdir()
        (custom_hooks / "pre-commit").write_text(
            "#!/usr/bin/python3\n# --- BEGIN BEADS INTEGRATION v1.3.1 ---\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "config", "--local", "core.hooksPath", ".custom-hooks"],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            check=True,
        )
        found = beads_mod.inspect_beads_python_hooks(self.repo)
        self.assertEqual([item["name"] for item in found["corrupted_python_hooks"]], ["pre-commit"])
        self.assertTrue(found["corrupted_python_hooks"][0]["is_active_hooks_path"])

    def test_clean_python_hooks_report_healthy_status(self) -> None:
        hooks_dir = self.repo / ".beads" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "post-checkout").write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        subprocess.run(
            ["git", "config", "--local", "core.hooksPath", str(hooks_dir)],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            check=True,
        )

        diag = beads_mod.diagnose_beads_dolt(self.repo, run_fn=self._healthy_bd_run)
        self.assertEqual(diag["status"], "healthy")
        self.assertEqual(diag["hooks"]["corrupted_python_hooks"], [])
        self.assertEqual(diag["issues"], [])

    def test_controller_hint_and_spawn_locked_enrichment(self) -> None:
        hooks_dir = self.repo / ".beads" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "post-checkout").write_text(
            "#!/usr/bin/env python3\n"
            "# --- BEGIN BEADS INTEGRATION v1.3.1 ---\n"
            "*[!0-9]*|'') _bd_timeout_invalid=1 ;;\n"
            "# --- END BEADS INTEGRATION v1.3.1 ---\n",
            encoding="utf-8",
        )
        (hooks_dir / "post-checkout").chmod(0o755)
        subprocess.run(
            ["git", "config", "--local", "core.hooksPath", str(hooks_dir)],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            check=True,
        )

        hinted = controller_mod._append_corrupted_python_hook_hint(self.repo, "worktree failed")
        self.assertIn("post-checkout", hinted)
        self.assertIn("BEGIN BEADS INTEGRATION", hinted)
        self.assertIn(f"factory-ctl bead doctor --repo {self.repo.resolve()}", hinted)

        with mock.patch("lib.controller.inspect_beads_python_hooks", side_effect=RuntimeError("boom")):
            self.assertEqual(
                controller_mod._append_corrupted_python_hook_hint(self.repo, "orig error"),
                "orig error",
            )

        class FailingHerdr:
            def worktree_create(self, **kwargs: object) -> dict[str, object]:
                raise HerdrError("herdr worktree add failed: SyntaxError", returncode=2, stderr="SyntaxError")

        ledger = FactoryLedger(db_path=self.tmp_path / "factory.db")
        ctl = controller_mod.FactoryController(
            ledger=ledger,
            herdr=FailingHerdr(),
            prompts_dir=REPO_ROOT / "factory" / ".config" / "factory" / "prompts",
            dry_run=False,
        )
        wt_base = self.tmp_path / "worktrees"
        wt_base.mkdir()

        with (
            mock.patch.object(ctl, "_herdr_ready_for_worktree", return_value=True),
            mock.patch.object(ctl, "_rollback_uncommitted_spawn"),
            mock.patch("lib.controller._read_beads_issue", return_value={"id": "up-1", "title": "Test", "description": ""}),
        ):
            with self.assertRaises(HerdrError) as herdr_ctx:
                ctl._spawn_locked(
                    self.repo,
                    "up-1",
                    title="Test",
                    worktree_base_dir=wt_base,
                    use_herdr_worktree=True,
                    focus=False,
                )
        self.assertEqual(herdr_ctx.exception.returncode, 2)
        self.assertEqual(herdr_ctx.exception.stderr, "SyntaxError")
        self.assertIn("post-checkout", str(herdr_ctx.exception))
        self.assertIn("BEGIN BEADS INTEGRATION", str(herdr_ctx.exception))

        (hooks_dir / "post-checkout").chmod(0o755)
        with (
            mock.patch.object(ctl, "_herdr_ready_for_worktree", return_value=False),
            mock.patch.object(ctl, "_rollback_uncommitted_spawn"),
            mock.patch("lib.controller._read_beads_issue", return_value={"id": "up-2", "title": "Test", "description": ""}),
        ):
            with self.assertRaises(RuntimeError) as rt_ctx:
                ctl._spawn_locked(
                    self.repo,
                    "up-2",
                    title="Test",
                    worktree_base_dir=wt_base,
                    use_herdr_worktree=False,
                    focus=False,
                )
        self.assertIn("git worktree add failed:", str(rt_ctx.exception))
        self.assertIn("post-checkout", str(rt_ctx.exception))
        self.assertIn("BEGIN BEADS INTEGRATION", str(rt_ctx.exception))

        (hooks_dir / "post-checkout").write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        (hooks_dir / "post-checkout").chmod(0o755)
        self.assertEqual(
            controller_mod._append_corrupted_python_hook_hint(self.repo, "clean error"),
            "clean error",
        )


class TestReadOnlySandboxSupport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.repo), capture_output=True, text=True, check=True)
        self._locked_dirs: list[tuple[Path, list[Path]]] = []

    def tearDown(self) -> None:
        for d, files in reversed(self._locked_dirs):
            if d.exists():
                d.chmod(0o755)
            for f in files:
                if f.exists():
                    f.chmod(0o644)
        self._tmp.cleanup()

    def _lock_dir(self, directory: Path) -> list[Path]:
        files = [p for p in directory.iterdir() if p.is_file()]
        for f in files:
            f.chmod(0o444)
        directory.chmod(0o555)
        self._locked_dirs.append((directory, files))
        return files

    def _seed_wal_ledger(self, db_dir: Path) -> Path:
        db_dir.mkdir(parents=True, exist_ok=True)
        db_path = db_dir / "state.db"
        ledger = FactoryLedger(db_path=db_path)
        ledger.create_lane(
            lane_id="repo-inh",
            issue_id="repo-inh",
            repo_root=str(self.repo.resolve()),
            repo_name="repo",
            worktree_path=str(self.repo.resolve()),
            branch="factory/repo-inh",
            base_branch="main",
            base_sha="abc123",
            delivery_mode="deliver",
            delivery_style="local_squash_no_ci",
            lane_count=2,
            builder_model="gemini-helium-high",
        )
        ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:TestAlert:monitoring:pod-1",
            source_type="alert",
            cluster="bay",
            repo_name="repo",
            repo_root=str(self.repo.resolve()),
            title="TestAlert",
            severity="warning",
            bead_id="repo-inh",
        )
        ledger.create_release(
            release_id="rel-1",
            repo_root=str(self.repo.resolve()),
            repo_name="repo",
            commit_sha="deadbeef1234",
            status="deployed",
            ci_state="success",
        )
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        for sidecar in (db_dir / "state.db-shm", db_dir / "state.db-wal"):
            if sidecar.exists():
                sidecar.unlink()
        return db_path

    def test_ledger_readonly_wal_in_ro_dir_falls_back_to_immutable(self) -> None:
        ro_dir = self.tmp_path / "ro-db"
        db_path = self._seed_wal_ledger(ro_dir)
        self._lock_dir(ro_dir)
        before_entries = sorted(p.name for p in ro_dir.iterdir())

        ro_ledger = FactoryLedger(db_path=db_path, read_only=True)
        lanes = ro_ledger.list_lanes(active_only=True)
        self.assertEqual([ln.lane_id for ln in lanes], ["repo-inh"])
        self.assertEqual(sorted(p.name for p in ro_dir.iterdir()), before_entries)
        self.assertFalse((ro_dir / "state.db-shm").exists())

    def test_ledger_readonly_live_wal_visibility_on_writable_dir(self) -> None:
        rw_dir = self.tmp_path / "rw-db"
        db_path = self._seed_wal_ledger(rw_dir)
        ro_ledger = FactoryLedger(db_path=db_path, read_only=True)
        self.assertEqual(len(ro_ledger.list_lanes(active_only=True)), 1)

        rw_conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            rw_conn.execute("PRAGMA journal_mode=WAL")
            rw_conn.execute(
                """
                INSERT INTO lanes (
                    lane_id, issue_id, repo_root, repo_name, worktree_path, branch,
                    base_branch, base_sha, delivery_mode, delivery_style, lane_count,
                    builder_model, stage, status, created_at, updated_at
                ) VALUES ('repo-2', 'repo-2', ?, 'repo', ?, 'factory/repo-2',
                    'main', 'abc123', 'deliver', 'local_squash_no_ci', 1,
                    'gemini-helium-high', 'IMPLEMENT', 'active', 9999999999.0, 9999999999.0)
                """,
                (str(self.repo.resolve()), str(self.repo.resolve())),
            )
            rw_conn.commit()
            self.assertEqual([ln.lane_id for ln in ro_ledger.list_lanes(active_only=True)], ["repo-inh", "repo-2"])
        finally:
            rw_conn.close()

    def test_ledger_readonly_non_readonly_error_is_not_swallowed(self) -> None:
        rw_dir = self.tmp_path / "err-db"
        db_path = self._seed_wal_ledger(rw_dir)
        ro_ledger = FactoryLedger(db_path=db_path, read_only=True)
        seen_uris: list[str] = []
        real_connect = sqlite3.connect

        def fake_connect(database: str, *args: object, **kwargs: object) -> sqlite3.Connection:
            seen_uris.append(database)
            if "immutable=1" in database:
                return real_connect(database, *args, **kwargs)
            raise sqlite3.OperationalError("database is locked")

        with mock.patch("lib.ledger.sqlite3.connect", side_effect=fake_connect):
            with self.assertRaises(sqlite3.OperationalError) as ctx:
                with ro_ledger._connect():
                    pass
        self.assertIn("database is locked", str(ctx.exception))
        self.assertEqual(len(seen_uris), 1)
        self.assertNotIn("immutable=1", seen_uris[0])

    def test_run_bd_readonly_proactive_and_reactive_dolt_root_fallback(self) -> None:
        ro_home = self.tmp_path / "ro-home"
        ro_home.mkdir()
        self._lock_dir(ro_home)
        captured_temp_dirs: list[Path] = []

        def fake_run_proactive(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            env = kwargs.get("env")
            self.assertIsInstance(env, dict)
            dolt_root = Path(str(env["DOLT_ROOT_PATH"]))
            self.assertTrue(dolt_root.is_dir())
            captured_temp_dirs.append(dolt_root)
            return _make_cp(cmd, returncode=0, stdout="[]")

        with (
            mock.patch.dict(os.environ, {"HOME": str(ro_home)}, clear=False),
            mock.patch.object(Path, "home", return_value=ro_home),
        ):
            os.environ.pop("DOLT_ROOT_PATH", None)
            proc = beads_mod._run_bd_readonly(self.repo, ["list", "--json"], timeout=10.0, run_fn=fake_run_proactive)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(captured_temp_dirs), 1)
        self.assertFalse(captured_temp_dirs[0].exists())

        calls: list[dict[str, object]] = []
        reactive_dirs: list[Path] = []

        def fake_run_reactive(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(dict(kwargs))
            if len(calls) == 1:
                self.assertNotIn("env", kwargs)
                return _make_cp(
                    cmd,
                    returncode=1,
                    stderr="failed to load database configuration: mkdir /home/linroot/.dolt: read-only file system",
                )
            env = kwargs.get("env")
            self.assertIsInstance(env, dict)
            dolt_root = Path(str(env["DOLT_ROOT_PATH"]))
            self.assertTrue(dolt_root.is_dir())
            reactive_dirs.append(dolt_root)
            return _make_cp(cmd, returncode=0, stdout="[]")

        with (
            mock.patch("lib.beads.os.access", return_value=True),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("DOLT_ROOT_PATH", None)
            proc = beads_mod._run_bd_readonly(self.repo, ["list", "--json"], timeout=10.0, run_fn=fake_run_reactive)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(reactive_dirs), 1)
        self.assertFalse(reactive_dirs[0].exists())

        ro_dolt = self.tmp_path / "rw-home" / ".dolt"
        ro_dolt.mkdir(parents=True)
        self._lock_dir(ro_dolt)
        dolt_dirs: list[Path] = []

        def fake_run_ro_dolt(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            env = kwargs.get("env")
            self.assertIsInstance(env, dict)
            dolt_root = Path(str(env["DOLT_ROOT_PATH"]))
            self.assertTrue(dolt_root.is_dir())
            dolt_dirs.append(dolt_root)
            return _make_cp(cmd, returncode=0, stdout="[]")

        with (
            mock.patch.object(Path, "home", return_value=ro_dolt.parent),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("DOLT_ROOT_PATH", None)
            proc = beads_mod._run_bd_readonly(self.repo, ["show", "x", "--json"], timeout=10.0, run_fn=fake_run_ro_dolt)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(dolt_dirs), 1)
        self.assertFalse(dolt_dirs[0].exists())

    def test_cli_bead_inspect_readonly_and_degraded_paths(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        fake_ctx = {
            "issue_id": "repo-inh",
            "repo_root": str(self.repo.resolve()),
            "bead": {"id": "repo-inh", "title": "Test RO", "status": "open"},
            "recent_commits": [],
            "grep_matches": [],
        }
        ro_dir = self.tmp_path / "ro-inspect"
        db_path = self._seed_wal_ledger(ro_dir)
        self._lock_dir(ro_dir)

        with mock.patch.object(ctl_mod, "inspect_bead_context", return_value=dict(fake_ctx)):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ctl_mod.main(["--db", str(db_path), "bead", "inspect", "--repo", str(self.repo), "repo-inh", "--json"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["bead"]["id"], "repo-inh")
        self.assertEqual([ln["lane_id"] for ln in out["active_lanes"]], ["repo-inh"])
        self.assertNotIn("ledger_warning", out)

        missing_dir = self.tmp_path / "missing-ro"
        missing_dir.mkdir()
        self._lock_dir(missing_dir)
        missing_db = missing_dir / "state.db"

        with mock.patch.object(ctl_mod, "inspect_bead_context", return_value=dict(fake_ctx)):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ctl_mod.main(["--db", str(missing_db), "bead", "inspect", "--repo", str(self.repo), "repo-inh", "--json"])
        self.assertEqual(rc, 0)
        self.assertFalse(missing_db.exists())
        self.assertEqual(list(missing_dir.iterdir()), [])
        out_missing = json.loads(buf.getvalue())
        self.assertEqual(out_missing["active_lanes"], [])
        self.assertIn("ledger_warning", out_missing)

        with (
            mock.patch.object(ctl_mod, "inspect_bead_context", return_value=dict(fake_ctx)),
            mock.patch.object(FactoryLedger, "list_lanes", side_effect=sqlite3.OperationalError("unable to open database file")),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ctl_mod.main(["--db", str(db_path), "bead", "inspect", "--repo", str(self.repo), "repo-inh", "--json"])
        self.assertEqual(rc, 0)
        out_err = json.loads(buf.getvalue())
        self.assertEqual(out_err["active_lanes"], [])
        self.assertIn("unable to open database file", out_err["ledger_warning"])

    def test_cli_other_allowlisted_readonly_commands_in_ro_sandbox(self) -> None:
        ctl_mod = _load_factory_ctl_module()
        ro_dir = self.tmp_path / "ro-allowlist"
        db_path = self._seed_wal_ledger(ro_dir)
        self._lock_dir(ro_dir)
        missing_dir = self.tmp_path / "ro-allowlist-missing"
        missing_dir.mkdir()
        self._lock_dir(missing_dir)
        missing_db = missing_dir / "state.db"
        cfg_path = self.tmp_path / "kube-watch.json"
        cfg_path.write_text(json.dumps({"clusters": ["bay"], "kube_repo": str(self.repo)}), encoding="utf-8")

        for label, target_db, expect_items in (("ro_wal", db_path, 1), ("missing_ro", missing_db, 0)):
            with self.subTest(cmd="kube-watch status", case=label):
                buf = io.StringIO()
                with (
                    mock.patch.object(ctl_mod, "inspect_alertmanager_auth_status", return_value={}),
                    redirect_stdout(buf),
                ):
                    rc = ctl_mod.main(["--db", str(target_db), "kube-watch", "status", "--config", str(cfg_path)])
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertEqual(len(payload["tracked_items"]), expect_items)
                if expect_items == 0:
                    self.assertIn("ledger_warning", payload)
                else:
                    self.assertNotIn("ledger_warning", payload)

            with self.subTest(cmd="kube-watch verify", case=label):
                fake_verify = mock.Mock(return_value={"verified": True, "firing": False, "read_only": True})
                buf = io.StringIO()
                with (
                    mock.patch.object(ctl_mod, "verify_kube_alert", fake_verify),
                    redirect_stdout(buf),
                ):
                    rc = ctl_mod.main(
                        ["--db", str(target_db), "kube-watch", "verify", "--config", str(cfg_path), "repo-inh"]
                    )
                self.assertEqual(rc, 0)
                self.assertTrue(fake_verify.call_args.kwargs["ledger"].read_only)

            with self.subTest(cmd="release list", case=label):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = ctl_mod.main(["--db", str(target_db), "release", "list", "--local", "--json"])
                self.assertEqual(rc, 0)
                rels = json.loads(buf.getvalue())
                self.assertEqual(len(rels), expect_items)

            with self.subTest(cmd="ci-logs", case=label):
                fake_slug_report = mock.Mock(return_value={"available": True, "target": "owner/repo"})
                buf = io.StringIO()
                with (
                    mock.patch.object(ctl_mod, "collect_ci_failure_report", fake_slug_report),
                    redirect_stdout(buf),
                ):
                    rc = ctl_mod.main(["--db", str(target_db), "ci-logs", "owner/repo", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf.getvalue())["target"], "owner/repo")

        self.assertEqual(list(missing_dir.iterdir()), [])
        self.assertFalse((ro_dir / "state.db-shm").exists())

        res_missing = kube_watch_mod.verify_kube_alert(
            ledger=FactoryLedger(db_path=missing_db, read_only=True),
            config_path=cfg_path,
            issue_id="repo-inh",
            cluster="bay",
            alertname="TestAlert",
            get_bead_detail_fn=lambda _r, _i: (None, "not found"),
            kubectl_runner=lambda *a, **kw: _make_cp([], returncode=0, stdout="[]"),
        )
        self.assertTrue(res_missing["verified"])
        self.assertFalse(res_missing["firing"])


if __name__ == "__main__":
    unittest.main()
