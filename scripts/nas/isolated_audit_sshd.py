#!/usr/bin/env python3
"""Opt-in, separate SSH daemon for RadioFlix's fixed read-only NAS audit.

Never edit the NAS vendor SSH configuration or launch from GitHub Actions.
The default action is a read-only preflight. Installing requires ``--apply``.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import socket
import subprocess
import sys


PORT = 2222
LOOPBACK = "127.0.0.1"
ACCOUNT = "kool-fox"
CONFIG_DIR = Path("/etc/ssh/radioflix-audit")
CONFIG_FILE = CONFIG_DIR / "sshd_config"
AUTHORIZED_KEYS = CONFIG_DIR / "authorized_keys"
SERVICE_FILE = Path("/etc/systemd/system/radioflix-audit-sshd.service")
DISABLED_KEY = Path("/home/kool-fox/.ssh/authorized_keys.radioflix-disabled")
MAIN_AUTHORIZED_KEYS = (
    Path("/home/kool-fox/.ssh/authorized_keys"),
    Path("/home/kool-fox/.ssh/authorized_keys2"),
)
AUDIT_SCRIPT = Path("/usr/local/libexec/radioflix-readonly-audit.py")
HOST_KEY = Path("/etc/ssh/ssh_host_ed25519_key")
EXPECTED_HOST_FINGERPRINT = "SHA256:X4C7SuLzoMNbUFAOnQRruX+bYYcmHWoMEPM40Uf67eU"
EXPECTED_AUDIT_FINGERPRINT = "SHA256:e3XYEkxudmBFgR+fahNhj302a8a2uEI+woqRuQ/tNCI"
EXPECTED_AUDIT_SHA256 = "f76a4709174b0d9488df9589daa9c1983998958ed47ebd1d1183f6bf5c009163"
KEY_PREFIX = (
    'restrict,command="/usr/bin/python3 -I '
    '/usr/local/libexec/radioflix-readonly-audit.py" ssh-ed25519 '
)


class SetupError(Exception):
    """A precondition failed; never continue to installation."""


def run(arguments: list[str], *, timeout: int = 10) -> str:
    try:
        result = subprocess.run(
            arguments, capture_output=True, text=True, check=False, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SetupError(f"Unable to run prerequisite: {Path(arguments[0]).name}") from exc
    if result.returncode != 0:
        # Do not print Docker metadata, key material, or arbitrary stderr.
        raise SetupError(f"Prerequisite failed: {Path(arguments[0]).name}")
    return result.stdout.strip()


def fingerprint(public_key: Path) -> str:
    output = run(["/usr/bin/ssh-keygen", "-lf", str(public_key), "-E", "sha256"])
    parts = output.split()
    if len(parts) < 2 or not parts[1].startswith("SHA256:"):
        raise SetupError("Unable to identify public-key fingerprint")
    return parts[1]


def ssh_listen_address() -> str:
    if run(["docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}", "tailscale"]) != "host":
        raise SetupError("Tailscale is not using host networking")
    addresses = run(["docker", "exec", "tailscale", "tailscale", "ip", "-4"]).splitlines()
    if len(addresses) != 1:
        raise SetupError("Expected one Tailscale IPv4 address")
    address = addresses[0].strip()
    try:
        parsed = ipaddress.IPv4Address(address)
    except ipaddress.AddressValueError as exc:
        raise SetupError("Invalid Tailscale IPv4 address") from exc
    if parsed not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise SetupError("Tailscale address is outside the tailnet range")
    # The Tailscale Docker image defaults to userspace networking. In that
    # mode there is no host-side tailscale0 interface: incoming tailnet TCP
    # connections are forwarded to localhost on the *same* port. Binding
    # loopback protects the listener against LAN bypasses in either mode.
    # If the tailnet address is assigned directly, preserve the kernel-mode
    # binding. Neither branch ever listens on a LAN or wildcard address.
    assigned = run(["ip", "-o", "-4", "addr", "show"])
    if re.search(r"(?<![\d.])" + re.escape(address) + r"/\d+\b", assigned):
        return address
    return LOOPBACK


def audit_authorized_key() -> str:
    try:
        content = DISABLED_KEY.read_text(encoding="ascii")
    except (OSError, UnicodeError) as exc:
        raise SetupError("Disabled audit key backup is missing") from exc
    lines = content.splitlines()
    if len(lines) != 1 or not lines[0].startswith(KEY_PREFIX) or not lines[0].endswith(" radioflix-ci-audit"):
        raise SetupError("Disabled audit key backup does not have the expected restriction")
    fields = lines[0][len(KEY_PREFIX):].split()
    if len(fields) != 2 or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", fields[0]):
        raise SetupError("Malformed audit public key")
    if fingerprint(DISABLED_KEY) != EXPECTED_AUDIT_FINGERPRINT:
        raise SetupError("Audit public key fingerprint changed")
    # Even if a different comment is used, the NAS vendor SSH must not be able
    # to authenticate the dedicated key via its usual authorized_keys files.
    for path in MAIN_AUTHORIZED_KEYS:
        try:
            if fields[0] in path.read_text(encoding="ascii"):
                raise SetupError("Audit key is still accepted by the NAS vendor SSH")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as exc:
            raise SetupError("Cannot verify the vendor SSH authorized keys") from exc
    return content


def verify_fixed_audit_script() -> None:
    try:
        if AUDIT_SCRIPT.is_symlink():
            raise SetupError("Audit program must not be a symlink")
        metadata = AUDIT_SCRIPT.stat()
        contents = AUDIT_SCRIPT.read_bytes()
    except OSError as exc:
        raise SetupError("Root-owned audit program is missing") from exc
    if metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise SetupError("Audit program is not protected against modification")
    for directory in AUDIT_SCRIPT.parents:
        metadata = directory.stat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise SetupError("Audit program directory can be modified by another user")
    if hashlib.sha256(contents).hexdigest() != EXPECTED_AUDIT_SHA256:
        raise SetupError("Installed audit program does not match the reviewed source")


def render_config(address: str) -> str:
    """No Includes: the UGOS-wide ForceCommand must not be imported."""
    parsed = ipaddress.IPv4Address(address)
    if parsed != ipaddress.IPv4Address(LOOPBACK) and parsed not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise SetupError("Non-Tailscale and non-loopback listen address refused")
    return f"""# RadioFlix managed isolated audit SSHD; never include UGOS sshd_config.
Port {PORT}
AddressFamily inet
ListenAddress {address}
HostKey {HOST_KEY}
HostKeyAlgorithms ssh-ed25519
PidFile /run/radioflix-audit-sshd.pid
AllowUsers {ACCOUNT}
PermitRootLogin no
PubkeyAuthentication yes
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
HostbasedAuthentication no
GSSAPIAuthentication no
AuthorizedKeysCommand none
AuthorizedKeysFile {AUTHORIZED_KEYS}
StrictModes yes
ForceCommand /usr/bin/python3 -I {AUDIT_SCRIPT}
DisableForwarding yes
AllowTcpForwarding no
AllowAgentForwarding no
AllowStreamLocalForwarding no
X11Forwarding no
PermitTTY no
PermitTunnel no
PermitUserEnvironment no
PermitUserRC no
UsePAM no
MaxSessions 1
MaxStartups 2:30:4
LoginGraceTime 15
PrintMotd no
LogLevel VERBOSE
"""


def render_unit() -> str:
    return f"""[Unit]
Description=RadioFlix isolated read-only audit SSH daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
UMask=0077
ExecStartPre=/usr/sbin/sshd -t -f {CONFIG_FILE}
ExecStart=/usr/sbin/sshd -D -e -f {CONFIG_FILE}
Restart=on-failure
RestartSec=15s

[Install]
WantedBy=multi-user.target
"""


def verify_prerequisites() -> tuple[str, str, str]:
    for executable in ("/usr/sbin/sshd", "/usr/bin/ssh-keygen", "/usr/bin/python3"):
        if not Path(executable).is_file():
            raise SetupError(f"Required system executable missing: {executable}")
    if not SERVICE_FILE.parent.is_dir():
        raise SetupError("Systemd unit directory not available")
    address = ssh_listen_address()
    key = audit_authorized_key()
    verify_fixed_audit_script()
    if fingerprint(HOST_KEY.with_suffix(".pub")) != EXPECTED_HOST_FINGERPRINT:
        raise SetupError("NAS SSH host fingerprint does not match the reviewed key")
    return address, key, render_config(address)


def require_root() -> None:
    if os.geteuid() != 0:
        raise SetupError("Run with sudo; no privilege escalation is attempted")


def install_file(path: Path, content: str, mode: int) -> None:
    if path.is_symlink():
        raise SetupError(f"Symlink refused at managed file: {path.name}")
    if path.exists():
        metadata = path.stat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o777 != mode or path.read_text() != content:
            raise SetupError(f"Existing managed file differs: {path.name}")
        return
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
        os.fchmod(stream.fileno(), mode)


def apply(address: str, key: str, config: str) -> None:
    require_root()
    if CONFIG_DIR.is_symlink() or SERVICE_FILE.is_symlink():
        raise SetupError("Symlink in audit SSH installation path")
    if not SERVICE_FILE.exists():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind((address, PORT))
        except OSError as exc:
            raise SetupError("Dedicated Tailscale SSH port is unavailable") from exc
    if CONFIG_DIR.exists():
        metadata = CONFIG_DIR.stat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o777 != 0o755:
            raise SetupError("Managed SSH directory has unexpected ownership or permissions")
    else:
        # OpenSSH may read AuthorizedKeysFile after switching to the login UID.
        # Root ownership and no group/other write keeps these public keys safe.
        CONFIG_DIR.mkdir(mode=0o755)
        CONFIG_DIR.chmod(0o755)
    install_file(AUTHORIZED_KEYS, key, 0o644)
    install_file(CONFIG_FILE, config, 0o600)
    run(["/usr/sbin/sshd", "-t", "-f", str(CONFIG_FILE)])
    install_file(SERVICE_FILE, render_unit(), 0o644)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "radioflix-audit-sshd.service"], timeout=25)
    run(["systemctl", "is-active", "--quiet", "radioflix-audit-sshd.service"])
    print(f"ISOLATED_AUDIT_SSHD_READY: listen={address} TCP/{PORT}")
    print("The vendor SSH server was not changed; run negative authentication tests before CI approval")


def rollback() -> None:
    require_root()
    if not SERVICE_FILE.is_file() or SERVICE_FILE.read_text() != render_unit():
        raise SetupError("Managed systemd unit not found; refusing to stop another service")
    run(["systemctl", "disable", "--now", "radioflix-audit-sshd.service"], timeout=25)
    print("ISOLATED_AUDIT_SSHD_STOPPED: configuration retained for recovery")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="Install/start the separate daemon (root; explicit approval)")
    group.add_argument("--rollback", action="store_true", help="Stop/disable only the separate daemon (root)")
    args = parser.parse_args()
    try:
        if args.rollback:
            rollback()
            return 0
        address, key, config = verify_prerequisites()
        if args.apply:
            apply(address, key, config)
        else:
            print(f"PREFLIGHT_READY: listen={address} TCP/{PORT}; no files changed")
            print("Use --apply only after reviewing the change and approving NAS installation")
    except SetupError as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
