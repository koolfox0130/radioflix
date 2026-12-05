"""The independent witness fails closed without exposing Docker metadata."""
from contextlib import redirect_stdout
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


SPEC = spec_from_file_location("witness", Path(__file__).resolve().parents[1] / "protected_services_witness.py")
witness = module_from_spec(SPEC)
SPEC.loader.exec_module(witness)


def fixtures():
    return [{
        "name": "/" + name, "id": "private-id-" + name, "image": "private-image",
        "start": "2026-12-05T00:00:00Z", "restarts": 0, "network_mode": "bridge",
        "running": True, "paused": False, "restarting": False,
        "mounts": [{"Type": "bind", "Destination": k, "Source": "/private" + k, "RW": False}
                   for k in ("/a", "/b")],
        "networks": {"a": {"NetworkID": "private-network", "EndpointID": "private-endpoint"}},
        "worker_files": "/missing/worker-compose-for-fixture" if name == witness.NAMES[0] else None,
    } for name in witness.NAMES]


def encode(rows):
    return "\n".join(map(json.dumps, rows))


class WitnessTests(unittest.TestCase):
    def test_order_and_historical_label_are_separate(self):
        rows = fixtures()
        expected, history = witness.evaluate(encode(rows), witness.NAMES)
        self.assertFalse(history)
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "exists"
            real.touch()
            rows[0]["worker_files"] = str(real)
            rows[0]["mounts"].reverse()
            digest, history = witness.evaluate(encode(reversed(rows)), witness.NAMES)
            self.assertTrue(history)
            self.assertEqual(digest, expected)

    def test_real_drift_changes_witness(self):
        rows = fixtures()
        expected, _ = witness.evaluate(encode(rows), witness.NAMES)
        for mutate in (
            lambda row: row.update(id="replaced"),
            lambda row: row.update(start="changed"),
            lambda row: row.update(restarts=1),
            lambda row: row["mounts"][0].update(RW=True),
            lambda row: row["networks"]["a"].update(EndpointID="changed"),
        ):
            with self.subTest(mutate=mutate):
                changed = deepcopy(rows)
                mutate(changed[0])
                digest, _ = witness.evaluate(encode(changed), witness.NAMES)
                self.assertNotEqual(digest, expected)

    def test_cli_independent_status_and_no_raw_output(self):
        rows = fixtures()
        calls = []

        def docker(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout=encode(rows), stderr="private-error")

        with mock.patch.object(witness.subprocess, "run", side_effect=docker), redirect_stdout(StringIO()) as out:
            expected, _ = witness.evaluate(encode(rows), witness.NAMES)
            self.assertEqual(witness.main(["--expect", expected]), 0)
            self.assertEqual(calls[0][:4], ["docker", "container", "inspect", "--format"])
            self.assertEqual(calls[0][5:], list(witness.NAMES))
            value = out.getvalue()
            self.assertIn("protected_services.unchanged: PASS", value)
            self.assertIn("historical_worker_compose_files_present: NEEDS ACTION", value)
            self.assertIn("restricted_audit_performed: false", value)
            self.assertIn("deployment_authorized: false", value)
            self.assertNotIn("private", value)
            self.assertNotIn("/missing", value)
            self.assertEqual(witness.main(["--expect", "0"*64]), 2)
            rows[0]["paused"] = True
            self.assertEqual(witness.main([]), 2)
            self.assertEqual(witness.main(["--expect", "wrong"]), 2)
            self.assertEqual(len(calls), 3)

    def test_incomplete_or_duplicate_container_data_rejected(self):
        rows = fixtures()
        for bad in (rows[1:], rows[:3] + rows[:1]):
            with self.assertRaises(ValueError):
                witness.evaluate(encode(bad), witness.NAMES)
