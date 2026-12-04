"""Saved backups are tested on a private copy, never in place."""
from datetime import datetime
import json
import os
import stat
import subprocess
import sys
from contextlib import closing, redirect_stdout
from io import StringIO
import importlib.util
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location(
    "backup_restore_probe", Path(__file__).resolve().parents[1] / "backup_restore_probe.py")
backup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup)


class BackupFixture:
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.source = self.root / "radioflix-reservations-pre-weekly-acceptance-20261007_053431.sqlite3"

    def make_copy(self, complete=True):
        tables = backup.TABLES if complete else backup.TABLES[:1]
        with closing(sqlite3.connect(self.source)) as db, db:
            for name in tables:
                db.execute(f"CREATE TABLE {name} (title TEXT)")
            db.execute("INSERT INTO reservations VALUES (?)", ("private program name",))



class BackupProbeTests(BackupFixture, unittest.TestCase):
    def test_saved_backup_restored_in_scratch_without_exposing_records(self):
        self.make_copy()
        before = self.source.read_bytes()
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(backup.main(["--backup-dir", str(self.root)]), 0)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.source])
        self.assertIn("scratch_restore_integrity: PASS", output.getvalue())
        self.assertIn("saved_backup_timestamp: 2026-10-07 05:34:31", output.getvalue())
        self.assertIn("current_production_backup_verified: false", output.getvalue())
        self.assertNotIn(str(self.root), output.getvalue())
        self.assertNotIn("private program name", output.getvalue())

    def test_corruption_and_missing_schema_fail(self):
        self.source.write_bytes(b"not a database")
        self.assertEqual(backup.probe(self.root)[1:], (False, False))
        self.source.unlink()
        self.make_copy(complete=False)
        self.assertEqual(backup.probe(self.root)[1:], (True, False))

    def test_sidecar_and_oversize_fail(self):
        self.make_copy()
        sidecar = Path(f"{self.source}-wal")
        sidecar.touch()
        self.assertEqual(backup.probe(self.root)[1:], (False, False))
        sidecar.unlink()
        with mock.patch.object(backup, "MAX_BYTES", 1):
            self.assertEqual(backup.probe(self.root)[1:], (False, False))

    def test_ignores_live_filename_and_symlink_and_rejects_tie(self):
        production = self.root / "radioflix.sqlite3"
        production.write_bytes(b"not inspected")
        self.source.symlink_to(production)
        self.assertEqual(backup.probe(self.root), ("UNKNOWN", False, False))
        self.source.unlink()
        self.make_copy()
        second = self.root / self.source.name.replace("weekly-acceptance", "different")
        second.write_bytes(self.source.read_bytes())
        self.assertEqual(backup.probe(self.root), ("UNKNOWN", False, False))



class CurrentBackupTests(BackupFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.live = self.root / "live"
        self.live.mkdir()
        self.out = self.root / "backups"
        self.out.mkdir()
        self.identity = ((("a" * 64, "boot-a"), ("b" * 64, "boot-b"), ("c" * 64, "boot-c")),
                         "radioflix", ("radioflix_reservations", str(self.live)))

    def test_online_export_preserves_committed_wal_data_only(self):
        source = self.live / "radioflix.sqlite3"
        original_source = backup.SOURCE_CODE.replace('"/data/radioflix.sqlite3"', json.dumps(str(source)))
        with closing(sqlite3.connect(source)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            writer.execute("PRAGMA wal_autocheckpoint=0")
            for table in backup.TABLES:
                writer.execute(f"CREATE TABLE {table} (id INTEGER)")
            writer.execute("INSERT INTO reservations VALUES (1)")
            writer.commit()
            writer.execute("INSERT INTO reservations VALUES (2)")
            result = subprocess.run([sys.executable, "-I", "-c", original_source],
                                    check=True, capture_output=True, timeout=15)
            self.assertTrue(Path(f"{source}-wal").is_file())
            self.assertEqual(writer.execute("SELECT id FROM reservations").fetchall(), [(1,), (2,)])
            writer.rollback()
            self.assertEqual(writer.execute("SELECT id FROM reservations").fetchall(), [(1,)])
        clone = self.out / "clone.sqlite3"
        clone.write_bytes(result.stdout)
        self.assertEqual(backup.inspect_backup_copy(clone), (True, True))
        with closing(sqlite3.connect(clone.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("SELECT id FROM reservations").fetchall(), [(1,)])

    def test_publishes_only_verified_private_file_and_refuses_overwrite(self):
        self.make_copy()
        date = datetime(2026, 12, 4, 19, 30, 12, tzinfo=backup.JST)
        def export(identity, stream):
            self.assertEqual(identity, "a" * 64)
            # Match subprocess behavior: write to the shared file descriptor.
            os.write(stream.fileno(), self.source.read_bytes())
        with (mock.patch.object(backup, "current_identity", return_value=self.identity),
              mock.patch.object(backup, "export_current", side_effect=export),
              mock.patch.object(backup, "datetime") as clock):
            clock.now.return_value = date
            self.assertEqual(backup.create_current(self.out), ("verified", "2026-12-04 19:30:12 JST"))
            self.assertEqual(backup.create_current(self.out), ("save", "NOT SAVED"))
        saved, = self.out.iterdir()
        self.assertEqual(saved.read_bytes(), self.source.read_bytes())
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)

    def test_missing_or_changed_preflight_and_corrupt_copy_do_not_publish(self):
        self.make_copy()
        with (mock.patch.object(backup, "current_identity", return_value=None),
              mock.patch.object(backup, "export_current") as export):
            self.assertEqual(backup.create_current(self.out), ("preflight", "NOT SAVED"))
            export.assert_not_called()
        with (mock.patch.object(backup, "current_identity", side_effect=[self.identity, None]),
              mock.patch.object(backup, "export_current",
                                side_effect=lambda _, f: os.write(f.fileno(), self.source.read_bytes()))):
            self.assertEqual(backup.create_current(self.out), ("preflight_changed", "NOT SAVED"))
        with (mock.patch.object(backup, "current_identity", return_value=self.identity),
              mock.patch.object(backup, "export_current", side_effect=lambda _, f: os.write(f.fileno(), b"bad"))):
            self.assertEqual(backup.create_current(self.out), ("scratch_restore", "NOT SAVED"))
        with (mock.patch.object(backup, "current_identity", return_value=self.identity),
              mock.patch.object(backup, "export_current") as export):
            self.assertEqual(backup.create_current(self.live), ("preflight", "NOT SAVED"))
            export.assert_not_called()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_live_check_requires_disabled_writes_and_same_volume(self):
        live = []
        for i, svc in enumerate(backup.CURRENT_SERVICES):
            env = {"RFRIENDS_ENABLE_WRITES": "0"}
            if i < 2:
                env.update(RADIOFLIX_TIMEFREE_ENABLE_WRITES="0", RADIOFLIX_DB_PATH=backup.DB_PATH)
            if i == 1:
                env["RADIOFLIX_TIMEFREE_BOOT_MODE"] = "disabled"
            live.append({
                "Id": "abc"[i] * 64,
                "State": {"Running": True, "StartedAt": f"boot-{'abc'[i]}", "Paused": False, "Restarting": False},
                "Config": {"Labels": {"com.docker.compose.project": "radioflix", "com.docker.compose.service": svc},
                           "Env": [f"{key}={value}" for key, value in env.items()]},
                "Mounts": [{"Type": "volume", "Name": "radioflix_reservations", "Source": str(self.live),
                            "RW": i == 0, "Destination": "/data"}],
            })
        with mock.patch.object(backup.subprocess, "run") as docker:
            docker.side_effect = lambda *a, **kw: mock.Mock(stdout=json.dumps(live))
            self.assertEqual(backup.current_identity(), self.identity)
            self.assertEqual(docker.call_args.args[0], ["docker", "container", "inspect", *backup.CURRENT_CONTAINERS])
            live[1]["Mounts"][0]["Name"] = "different"
            self.assertIsNone(backup.current_identity())
            live[1]["Mounts"][0]["Name"] = "radioflix_reservations"
            live[2]["Config"]["Env"] = ["RFRIENDS_ENABLE_WRITES=1"]
            self.assertIsNone(backup.current_identity())


if __name__ == "__main__":
    unittest.main()
