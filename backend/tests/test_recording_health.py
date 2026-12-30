"""Offline fixtures only: no actual recordings or gateway calls."""
import os
import tempfile
import unittest
import wave
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from radioflix.api.reservations import reservation_router
from radioflix.services.program_service import ProgramService
from radioflix.services.recording_health import report
from radioflix.schemas.reservations import JST

NOW = datetime(2026, 12, 29, 12, tzinfo=JST)
START = NOW - timedelta(hours=2)
END = START + timedelta(minutes=1)


def row(state="completed", job="elapsed", start=START, end=END):
    return {"id":"fixture", "state":state, "broadcast":{"id":"fixture", "station":"TBS",
            "title":"fixture", "starts_at":start.isoformat(), "ends_at":end.isoformat()},
            "jobs":[{"state":job}]}


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = self.root / "TBS_fixture"
        self.folder.mkdir()
        self.name = "TBS_fixture_20261229_1000_1001.wav"

    def file(self, name=None, data=b"audio"):
        p = self.folder / (name or self.name)
        p.write_bytes(data)
        old = (NOW-timedelta(hours=1)).timestamp()
        os.utime(p,(old,old))
        return p

    def result(self, rows=None, **kw):
        kw.setdefault("probe",lambda fd,timeout:(60,None))
        return report([row()] if rows is None else rows,self.root,now=NOW,**kw)

    def item(self, **kw):
        return self.result(**kw)["items"][0]

    def test_normal_match(self):
        p=self.file()
        before=p.read_bytes()
        item=self.item()
        self.assertEqual((item["status"],item["actual_seconds"]),("healthy",60))
        self.assertNotIn("path",item)
        self.assertEqual(p.read_bytes(),before)

    def test_short_duration(self):
        self.file()
        self.assertEqual(self.item(probe=lambda *a:(38,None))["reason"],"short_duration")

    def test_empty(self):
        self.file(data=b"")
        self.assertEqual(self.item()["status"],"failed")

    def test_missing_complete_nonempty_inventory(self):
        self.file(name="TBS_other_20261228_1000_1001.wav")
        self.assertEqual(self.item()["status"],"missing")

    def test_empty_root_unknown(self):
        self.assertEqual(self.item()["status"],"unknown")

    def test_uncanonical_names_prevent_missing(self):
        self.file(name="recording.wav")
        self.assertEqual(self.item()["status"],"unknown")

    def test_symlink_not_followed(self):
        outside=self.root/"outside.txt"
        outside.write_text("no")
        (self.folder/self.name).symlink_to(outside)
        self.assertEqual(self.item()["status"],"unknown")

    def test_duplicate(self):
        self.file()
        self.file(name="TBS_other_20261229_1000_1001.wav")
        self.assertEqual(self.item()["reason"],"ambiguous_recordings")

    def test_overlapping_interval_requires_review(self):
        self.file(name="TBS_fixture_20261229_1000_1002.wav")
        self.assertEqual(self.item()["reason"],"interval_mismatch")

    def test_wrong_station_not_matched(self):
        self.file(name="FMJ_fixture_20261229_1000_1001.wav")
        self.assertEqual(self.item()["status"],"missing")

    def test_recent_end_pending(self):
        self.assertEqual(self.item(rows=[row(start=NOW-timedelta(minutes=10),end=NOW-timedelta(minutes=1))])["status"],"pending")

    def test_cancelled_filtered(self):
        self.assertEqual(self.result([row(state="cancelled")])["items"],[])

    def test_waiting_write_not_failure(self):
        self.assertEqual(self.item(rows=[row(state="waiting_write",job="pending_create")])["reason"],"reservation_completion_unconfirmed")

    def test_probe_unavailable_is_unknown(self):
        self.file()
        self.assertEqual(self.item(probe=lambda *a:(None,"probe_unavailable"))["status"],"unknown")

    def test_file_changed(self):
        p=self.file()
        def change(*a):
            p.write_bytes(b"changed")
            return 60,None
        self.assertEqual(self.item(probe=change)["reason"],"file_changed")

    def test_probe_budget(self):
        self.file()
        with patch("radioflix.services.recording_health.MAX_PROBES",0):
            self.assertEqual(self.item()["reason"],"probe_budget")

    def test_actual_wave_metadata(self):
        p=self.file()
        with wave.open(str(p),"wb") as w:
            w.setnchannels(1);w.setsampwidth(2);w.setframerate(8000)
            w.writeframes(b"\0\0"*(8000*60))
        old=(NOW-timedelta(hours=1)).timestamp()
        os.utime(p,(old,old))
        item=report([row()],self.root,now=NOW)["items"][0]
        self.assertEqual((item["status"],item["actual_seconds"]),("healthy",60))

    def test_corrupted_actual_wav_not_healthy(self):
        self.file(data=b"not a valid WAV")
        item=report([row()],self.root,now=NOW)["items"][0]
        self.assertEqual(item["status"],"review")
        self.assertIsNone(item["actual_seconds"])

    def test_fresh_file_pending(self):
        p=self.file()
        os.utime(p,(NOW.timestamp()-5,NOW.timestamp()-5))
        self.assertEqual(self.item()["reason"],"file_recently_updated")

    def test_same_station_midnight(self):
        start=datetime(2026,12,28,23,59,tzinfo=JST)
        end=start+timedelta(minutes=2)
        self.file(name="TBS_fixture_20261228_2359_0001.wav")
        item=self.item(rows=[row(start=start,end=end)],probe=lambda *a:(120,None))
        self.assertEqual(item["status"],"healthy")

    def test_api_default_disabled_and_opt_in_read_only(self):
        class Service:
            writes_enabled=False
            def list(self): return []
        app=FastAPI()
        app.include_router(reservation_router(Service(), ProgramService(self.root)))
        client=TestClient(app)
        with patch.dict(os.environ,{"RADIOFLIX_RECORDING_HEALTH_ENABLED":"0"}):
            self.assertEqual(client.get("/api/recording-health").status_code,503)
        with patch.dict(os.environ,{"RADIOFLIX_RECORDING_HEALTH_ENABLED":"1"}):
            response=client.get("/api/recording-health")
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers["cache-control"],"no-store")
            self.assertEqual(response.json()["items"],[])
            self.assertEqual(client.post("/api/recording-health").status_code,405)

if __name__ == "__main__": unittest.main()
