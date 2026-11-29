"""GitHub-hosted runner only: exercise real OpenSSH auth and forced-command.

Run explicitly as root in an ephemeral runner; never on a production NAS.
"""

import importlib.util
import os
from pathlib import Path
import pwd
import socket
import subprocess
import tempfile
import time
import unittest


MODULE = Path(__file__).resolve().parents[1] / "isolated_audit_sshd.py"
spec = importlib.util.spec_from_file_location("isolated_audit_sshd", MODULE)
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


def execute(argv, *, timeout=10):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


class RealSshBoundaryTest(unittest.TestCase):
    def test_authentication_and_refusal_on_isolated_port(self):
        self.assertEqual(os.geteuid(), 0, "Integration test must run as root only on CI")
        pwd.getpwnam("runner")
        with tempfile.TemporaryDirectory(prefix="rf-audit-ci-", dir="/etc/ssh") as location:
            root = Path(location)
            root.chmod(0o755)  # Root-owned; the login UID must be able to read public keys.
            host_key = root / "host-key"
            audit_key = root / "audit-key"
            for path in (host_key, audit_key):
                result = execute(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)])
                self.assertEqual(result.returncode, 0, result.stderr)
            authorized = root / "authorized_keys"
            authorized.write_text(audit_key.with_suffix(".pub").read_text())
            authorized.chmod(0o644)
            stub = root / "audit.py"
            stub.write_text(
                "import os, sys\n"
                "if os.getenv('SSH_ORIGINAL_COMMAND') != 'radioflix-audit-v1':\n"
                "    print('Audit command refused', file=sys.stderr)\n"
                "    raise SystemExit(2)\n"
                "print('AUDIT_OK')\n"
            )
            stub.chmod(0o644)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            # Exercise the exact listen address selected for Docker userspace
            # networking, not a kernel-mode config rewritten for the fixture.
            config = setup.render_config(setup.LOOPBACK)
            for before, after in (
                ("Port 2222", f"Port {port}"),
                (f"HostKey {setup.HOST_KEY}", f"HostKey {host_key}"),
                ("AllowUsers kool-fox", "AllowUsers runner"),
                (f"AuthorizedKeysFile {setup.AUTHORIZED_KEYS}", f"AuthorizedKeysFile {authorized}"),
                (f"ForceCommand /usr/bin/python3 -I {setup.AUDIT_SCRIPT}", f"ForceCommand /usr/bin/python3 -I {stub}"),
                ("PidFile /run/radioflix-audit-sshd.pid", f"PidFile {root / 'sshd.pid'}"),
                # Hosted runner accounts can have locked local passwords. PAM
                # only differs in this disposable test fixture; the actual
                # production config still says UsePAM no and disables passwords.
                ("UsePAM no", "UsePAM yes"),
            ):
                self.assertIn(before, config)
                config = config.replace(before, after)
            config_path = root / "sshd_config"
            config_path.write_text(config)
            config_path.chmod(0o600)
            Path("/run/sshd").mkdir(exist_ok=True)
            result = execute(["/usr/sbin/sshd", "-t", "-f", str(config_path)])
            self.assertEqual(result.returncode, 0, result.stderr)

            daemon = subprocess.Popen(
                ["/usr/sbin/sshd", "-D", "-e", "-f", str(config_path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if daemon.poll() is not None:
                        self.fail("Test sshd exited before accepting connections")
                    with socket.socket() as probe:
                        probe.settimeout(0.2)
                        if probe.connect_ex(("127.0.0.1", port)) == 0:
                            break
                    time.sleep(0.1)
                else:
                    self.fail("Test sshd did not listen on loopback")

                client = [
                    "ssh", "-T", "-F", "/dev/null", "-p", str(port),
                    "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                    "-o", "PreferredAuthentications=publickey",
                    "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                    "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
                    "-i", str(audit_key), "runner@127.0.0.1",
                ]
                allowed = execute(client + ["radioflix-audit-v1"])
                self.assertEqual(allowed.returncode, 0, allowed.stderr)
                self.assertEqual(allowed.stdout.strip(), "AUDIT_OK")

                denied = execute(client + ["printf unauthorized"])
                self.assertEqual(denied.returncode, 2, denied.stderr)
                self.assertEqual(denied.stdout, "")
                self.assertIn("Audit command refused", denied.stderr)
                self.assertNotIn("unauthorized", denied.stdout)
            finally:
                daemon.terminate()
                try:
                    daemon.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    daemon.kill()
                    daemon.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
