import importlib.util
import ipaddress
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest import mock


MODULE = Path(__file__).resolve().parents[1] / "isolated_audit_sshd.py"
spec = importlib.util.spec_from_file_location("isolated_audit_sshd", MODULE)
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class IsolatedSshdTests(unittest.TestCase):
    def test_tailnet_only_and_no_vendor_config(self):
        config = setup.render_config("100.84.131.23")
        self.assertIn("ListenAddress 100.84.131.23", config)
        self.assertIn("Port 2222", config)
        self.assertNotIn("Port 22\n", config)
        self.assertNotIn("Include ", config)
        self.assertNotIn("force_command.sh", config)
        self.assertIn("AuthorizedKeysFile /etc/ssh/radioflix-audit/authorized_keys", config)
        self.assertIn("ForceCommand /usr/bin/python3 -I /usr/local/libexec/radioflix-readonly-audit.py", config)
        for required in (
            "PasswordAuthentication no", "KbdInteractiveAuthentication no",
            "AuthenticationMethods publickey", "StrictModes yes",
            "AllowUsers kool-fox", "PermitRootLogin no", "DisableForwarding yes",
            "PermitTTY no", "UsePAM no", "AuthorizedKeysCommand none",
        ):
            self.assertIn(required, config)
        for unsafe in ("0.0.0.0", "192.168.0.7", "Subsystem sftp"):
            self.assertNotIn(unsafe, config)

    def test_userspace_mode_listens_only_on_loopback(self):
        config = setup.render_config("127.0.0.1")
        self.assertIn("ListenAddress 127.0.0.1", config)
        self.assertIn("Port 2222", config)
        self.assertNotIn("ListenAddress 0.0.0.0", config)
        self.assertNotIn("ListenAddress 192.168.0.7", config)
        self.assertIn("ForceCommand /usr/bin/python3 -I", config)

    def test_public_internet_address_is_rejected(self):
        for address in ("0.0.0.0", "192.168.0.7", "127.0.0.2", "2001:db8::1"):
            with self.subTest(address=address), self.assertRaises((setup.SetupError, ipaddress.AddressValueError)):
                setup.render_config(address)

    def test_tailnet_ip_fails_closed_on_wrong_network_mode_or_address(self):
        with mock.patch.object(setup, "run", side_effect=["bridge"]):
            with self.assertRaises(setup.SetupError):
                setup.ssh_listen_address()
        with mock.patch.object(setup, "run", side_effect=["host", "192.168.0.7"]):
            with self.assertRaises(setup.SetupError):
                setup.ssh_listen_address()
        with mock.patch.object(setup, "run", side_effect=["host", "100.84.131.23", "inet 100.84.131.23/32 scope global tailscale0"]):
            self.assertEqual(setup.ssh_listen_address(), "100.84.131.23")
        with mock.patch.object(setup, "run", side_effect=["host", "100.84.131.23", "inet 192.168.0.7/24 scope global eth0"]):
            self.assertEqual(setup.ssh_listen_address(), "127.0.0.1")

    def test_dedicated_key_rejects_duplicates_in_vendor_authorized_keys(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            backup = root / "disabled"
            vendor = root / "vendor"
            vendor2 = root / "vendor2"
            fake_blob = "A" * 68 + "=="
            backup.write_text(setup.KEY_PREFIX + fake_blob + " radioflix-ci-audit\n")
            with mock.patch.object(setup, "DISABLED_KEY", backup), \
                 mock.patch.object(setup, "MAIN_AUTHORIZED_KEYS", (vendor, vendor2)), \
                 mock.patch.object(setup, "fingerprint", return_value=setup.EXPECTED_AUDIT_FINGERPRINT):
                self.assertEqual(setup.audit_authorized_key(), backup.read_text())
                vendor.write_text("ssh-ed25519 " + fake_blob + " other-comment\n")
                with self.assertRaisesRegex(setup.SetupError, "vendor SSH"):
                    setup.audit_authorized_key()

    def test_invalid_key_backup_is_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "disabled"
            path.write_text("ssh-ed25519 " + "A" * 68 + " radioflix-ci-audit\n")
            with mock.patch.object(setup, "DISABLED_KEY", path):
                with self.assertRaises(setup.SetupError):
                    setup.audit_authorized_key()

    def test_default_mode_never_installs(self):
        with mock.patch.object(setup, "verify_prerequisites", return_value=("100.84.131.23", "key", "config")):
            with mock.patch.object(setup, "apply") as install:
                with mock.patch("sys.argv", ["isolated_audit_sshd.py"]):
                    self.assertEqual(setup.main(), 0)
                install.assert_not_called()

    def test_apply_only_creates_expected_files_and_service(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            config_dir = root / "etc" / "ssh" / "radioflix-audit"
            config_dir.parent.mkdir(parents=True)
            unit_file = root / "etc" / "systemd" / "system" / "radioflix-audit-sshd.service"
            unit_file.parent.mkdir(parents=True)
            with mock.patch.object(setup, "CONFIG_DIR", config_dir), \
                 mock.patch.object(setup, "CONFIG_FILE", config_dir / "sshd_config"), \
                 mock.patch.object(setup, "AUTHORIZED_KEYS", config_dir / "authorized_keys"), \
                 mock.patch.object(setup, "SERVICE_FILE", unit_file), \
                 mock.patch.object(setup, "require_root"), \
                 mock.patch.object(setup.socket, "socket"), \
                 mock.patch.object(setup, "run", return_value="") as command:
                setup.apply("100.84.131.23", "public-key\n", "config\n")
                self.assertEqual((config_dir / "authorized_keys").read_text(), "public-key\n")
                self.assertEqual((config_dir / "sshd_config").read_text(), "config\n")
                self.assertEqual(config_dir.stat().st_mode & 0o777, 0o755)
                self.assertEqual((config_dir / "authorized_keys").stat().st_mode & 0o777, 0o644)
                self.assertEqual((config_dir / "sshd_config").stat().st_mode & 0o777, 0o600)
                self.assertEqual(unit_file.stat().st_mode & 0o777, 0o644)
                self.assertTrue(any(call.args[0][:2] == ["systemctl", "enable"] for call in command.call_args_list))

    def test_rollback_does_not_remove_keys_or_config(self):
        with tempfile.TemporaryDirectory() as name:
            unit = Path(name) / "unit"
            unit.write_text(setup.render_unit())
            with mock.patch.object(setup, "SERVICE_FILE", unit), \
                 mock.patch.object(setup, "require_root"), \
                 mock.patch.object(setup, "run") as command:
                setup.rollback()
                command.assert_called_once_with(
                    ["systemctl", "disable", "--now", "radioflix-audit-sshd.service"], timeout=25
                )
                self.assertTrue(unit.exists())

    def test_openssh_effective_configuration(self):
        self.assertTrue(Path("/usr/sbin/sshd").is_file(), "OpenSSH server is required")
        self.assertTrue(Path("/usr/bin/ssh-keygen").is_file(), "OpenSSH client is required")
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            host_key = root / "test-host-key"
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)],
                check=True, capture_output=True, timeout=10,
            )
            for address in ("100.84.131.23", "127.0.0.1"):
                with self.subTest(address=address):
                    config = setup.render_config(address).replace(
                        f"HostKey {setup.HOST_KEY}", f"HostKey {host_key}"
                    )
                    path = root / "config"
                    path.write_text(config)
                    result = subprocess.run(
                        ["/usr/sbin/sshd", "-T", "-f", str(path), "-C", "user=kool-fox,host=localhost,addr=127.0.0.1"],
                        text=True, capture_output=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    settings = dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)
                    self.assertEqual(settings["port"], "2222")
                    self.assertEqual(settings["listenaddress"], f"{address}:2222")
                    self.assertEqual(settings["forcecommand"], f"/usr/bin/python3 -I {setup.AUDIT_SCRIPT}")
                    self.assertEqual(settings["authorizedkeysfile"], str(setup.AUTHORIZED_KEYS))
                    for key in ("passwordauthentication", "kbdinteractiveauthentication", "disableforwarding", "permittty"):
                        self.assertEqual(settings[key], "yes" if key == "disableforwarding" else "no")


if __name__ == "__main__":
    unittest.main()
