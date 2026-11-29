import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from validate_release import ReleaseValidationError, validate_compose, validate_manifest


SHA = "1c6d103167b062ed9fdda08aebad6db63bc349f7"
BACKEND = "ghcr.io/koolfox0130/radioflix-backend@sha256:" + "a" * 64
FRONTEND = "ghcr.io/koolfox0130/radioflix-frontend@sha256:" + "b" * 64
MANIFEST = {"commit": SHA, "backend": BACKEND, "frontend": FRONTEND}


def mount(path, readonly=True):
    return {"type": "volume", "source": "fixture", "target": path, "read_only": readonly}


def compose_fixture():
    return {"services": {
        "backend": {
            "image": BACKEND,
            "environment": {"RFRIENDS_ENABLE_WRITES": "0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES": "0"},
            "volumes": [mount(path) for path in ("/recordings", "/native-reservations", "/run/timefree", "/timefree")],
            "ports": [{"published": "8001", "target": 8000}],
        },
        "frontend": {"image": FRONTEND, "ports": [{"published": "3001", "target": 3000}]},
        "rfriends-gateway": {"read_only": True, "environment": {"RFRIENDS_ENABLE_WRITES": "0"}},
        "timefree-worker": {
            "network_mode": "none",
            "environment": {"RFRIENDS_ENABLE_WRITES": "0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES": "0",
                            "RADIOFLIX_TIMEFREE_BOOT_MODE": "disabled"},
            "volumes": [mount(path) for path in ("/data", "/recordings", "/native-reservations", "/timefree")],
        },
    }}


class ManifestTests(unittest.TestCase):
    def test_valid_digest_refs(self):
        self.assertEqual(validate_manifest(MANIFEST, SHA), MANIFEST)

    def test_wrong_commit_rejected(self):
        with self.assertRaises(ReleaseValidationError):
            validate_manifest(MANIFEST, "1" * 40)

    def test_tag_ref_rejected(self):
        payload = dict(MANIFEST, backend="ghcr.io/koolfox0130/radioflix-backend:latest")
        with self.assertRaises(ReleaseValidationError):
            validate_manifest(payload, SHA)

    def test_other_registry_rejected(self):
        payload = dict(MANIFEST, frontend="ghcr.io/another-user/radioflix-frontend@sha256:" + "b" * 64)
        with self.assertRaises(ReleaseValidationError):
            validate_manifest(payload, SHA)

    def test_extra_field_rejected(self):
        with self.assertRaises(ReleaseValidationError):
            validate_manifest({**MANIFEST, "command": "docker compose up"}, SHA)

    def test_cli_creates_plan_without_deploying(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            manifest = directory / "release-images.json"
            envfile = directory / "images.env"
            plan = directory / "release-plan.json"
            manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
            subprocess.run([
                sys.executable, str(Path(__file__).resolve().parents[1] / "validate_release.py"),
                "manifest", "--file", str(manifest), "--commit", SHA,
                "--env-file", str(envfile), "--plan", str(plan),
            ], check=True, capture_output=True, text=True)
            output = json.loads(plan.read_text(encoding="utf-8"))
            self.assertFalse(output["deployment_performed"])
            self.assertFalse(output["ready_for_deployment"])
            self.assertEqual(output["backend"], BACKEND)
            self.assertIn(f"RADIOFLIX_FRONTEND_IMAGE={FRONTEND}", envfile.read_text())
            self.assertEqual(os.stat(envfile).st_mode & 0o777, 0o600)


class ComposeTests(unittest.TestCase):
    def test_valid_disabled_topology_reports_origin_review(self):
        warnings = validate_compose(compose_fixture(), MANIFEST)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("Cloudflare Access" in item for item in warnings))

    def test_write_gate_rejected(self):
        for name in ("backend", "rfriends-gateway", "timefree-worker"):
            with self.subTest(service=name):
                data = compose_fixture()
                data["services"][name]["environment"]["RFRIENDS_ENABLE_WRITES"] = "1"
                with self.assertRaises(ReleaseValidationError):
                    validate_compose(data, MANIFEST)

    def test_timefree_activation_rejected(self):
        data = compose_fixture()
        data["services"]["timefree-worker"]["environment"]["RADIOFLIX_TIMEFREE_BOOT_MODE"] = "enabled"
        with self.assertRaises(ReleaseValidationError):
            validate_compose(data, MANIFEST)

    def test_non_readonly_volume_rejected(self):
        data = compose_fixture()
        data["services"]["timefree-worker"]["volumes"][0]["read_only"] = False
        with self.assertRaises(ReleaseValidationError):
            validate_compose(data, MANIFEST)

    def test_gateway_port_rejected(self):
        data = compose_fixture()
        data["services"]["rfriends-gateway"]["ports"] = [{"published": "8011", "target": 8011}]
        with self.assertRaises(ReleaseValidationError):
            validate_compose(data, MANIFEST)

    def test_unexpected_service_rejected(self):
        data = compose_fixture()
        data["services"]["rfriends3"] = {}
        with self.assertRaises(ReleaseValidationError):
            validate_compose(data, MANIFEST)

    def test_wrong_image_rejected(self):
        data = copy.deepcopy(compose_fixture())
        data["services"]["backend"]["image"] = "radioflix-backend:latest"
        with self.assertRaises(ReleaseValidationError):
            validate_compose(data, MANIFEST)


if __name__ == "__main__":
    unittest.main()
