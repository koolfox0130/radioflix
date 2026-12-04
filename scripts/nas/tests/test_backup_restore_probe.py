"""Saved backups are tested on a private copy, never in place."""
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


class BackupProbeTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
