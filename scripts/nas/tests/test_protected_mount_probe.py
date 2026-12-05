"""Mount boundary checks use synthetic paths and never read media."""
from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest import mock


P = Path(__file__).resolve().parents[1] / "protected_mount_probe.py"
SPEC = importlib.util.spec_from_file_location("protected_mount_probe", P)
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


def mount(target, source, rw=False, kind="bind"):
    return {"Destination": target, "Source": source, "RW": rw, "Type": kind}


def fixture():
    rows = [{"Name": "/" + name, "State": {"Running": True}, "Mounts": []} for name in probe.NAMES]
    rfriends, backend, worker = rows
    for key, dest in probe.NATIVE.items():
        rfriends["Mounts"].append(mount(dest, "/private/rfriends/" + key, True))
    rfriends["Mounts"].append(mount(probe.MEDIA_ROOT, "/private/media", True))
    for row in (backend, worker):
        row["Mounts"].extend([
            mount("/recordings", "/private/media/radiko"),
            mount("/native-reservations", "/private/rfriends/reservations"),
            mount("/timefree", "/private/media/radioflix-timefree"),
        ])
    backend["Mounts"].append(mount("/data", "/docker/volumes/independent/_data", True, "volume"))
    worker["Mounts"].append(mount("/native-timefree", "/private/media/timefree"))
    return rows


class ProtectedMountTests(unittest.TestCase):
    def test_cli_only_inspects_and_does_not_claim_a_backup(self):
        with (mock.patch.object(probe.subprocess, "run", return_value=mock.Mock(stdout="\n".join(map(json.dumps, fixture())))) as run,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(probe.main(), 0)
        self.assertEqual(run.call_args.args[0], ["docker", "container", "inspect", "--format", probe.FORMAT, *probe.NAMES])
        self.assertNotIn("/private/", output.getvalue())
        self.assertIn("recordings_and_rfriends_backup_verified: false", output.getvalue())
        self.assertIn("active_recordings_checked: false", output.getvalue())

    def test_wrong_recordings_and_reservations_and_stopped_service_fail(self):
        rows = fixture()
        rows[1]["Mounts"][0]["RW"] = True
        rows[2]["Mounts"][1]["Source"] += "-wrong"
        rows[0]["State"]["Running"] = False
        checks = probe.evaluate(rows)
        for key in ("containers_running", "radioflix_recording_bindings_read_only",
                    "radioflix_native_reservations_read_only", "no_writable_alias_of_protected_data"):
            self.assertFalse(checks[key])

    def test_writable_alias_does_not_slip_past_exact_readonly_mount(self):
        for source in ("/private/media", "/private/media/radiko/extra", "/private"):
            with self.subTest(source=source):
                rows = fixture()
                rows[1]["Mounts"].append(mount("/other", source, True))
                checks = probe.evaluate(rows)
                self.assertTrue(checks["radioflix_recording_bindings_read_only"])
                self.assertFalse(checks["no_writable_alias_of_protected_data"])

    def test_duplicate_mount_and_unexpected_spool_layout_fail_closed(self):
        rows = fixture()
        rows[0]["Mounts"][2]["Source"] = rows[0]["Mounts"][3]["Source"]
        self.assertFalse(probe.evaluate(rows)["rfriends_queue_bind_mounts_distinct"])
        rows[2]["Mounts"].append(rows[2]["Mounts"][0])
        self.assertFalse(probe.evaluate(rows)["radioflix_recording_bindings_read_only"])


if __name__ == "__main__":
    unittest.main()
