"""Verify the optional ingress overlay with Docker Compose's real merge rules."""

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "docker-compose.private-ingress.yml"


class PrivateIngressTests(unittest.TestCase):
    def test_overlay_uses_reset_tag_and_only_expected_services(self):
        text = OVERLAY.read_text(encoding="utf-8")
        self.assertEqual(text.count("ports: !reset []"), 2)
        self.assertNotIn("RFRIENDS_ENABLE_WRITES", text)
        self.assertNotIn("RADIOFLIX_TIMEFREE_ENABLE_WRITES", text)
        self.assertNotIn("/var/run/docker.sock", text)
        self.assertNotIn("image:", text)

    @unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI unavailable locally")
    def test_actual_compose_merge_removes_both_host_port_bindings(self):
        with tempfile.TemporaryDirectory(prefix="radioflix-ingress-test-") as temp:
            base = Path(temp) / "base.yml"
            base.write_text(
                """services:
  frontend:
    image: example/frontend:test
    ports: ["3001:3000"]
  backend:
    image: example/backend:test
    ports: ["8001:8000"]
  rfriends-gateway:
    image: example/gateway:test
    network_mode: none
""",
                encoding="utf-8",
            )
            result = subprocess.run(
                ["docker", "compose", "-f", str(base), "-f", str(OVERLAY), "config", "--format", "json"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            services = json.loads(result.stdout)["services"]
            for name in ("frontend", "backend"):
                with self.subTest(service=name):
                    self.assertEqual(services[name].get("ports", []), [])
            self.assertIn("radioflix-tunnel", services["frontend"]["networks"])
            self.assertNotIn("radioflix-tunnel", services["backend"].get("networks", {}))
            self.assertEqual(services["rfriends-gateway"]["network_mode"], "none")


if __name__ == "__main__":
    unittest.main()
