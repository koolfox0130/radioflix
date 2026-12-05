"""Exercise the checked-in ingress overlay on a disposable GitHub-hosted Docker runner.

No production Compose inputs, paths, images, endpoints, or credentials are accepted.
"""
from __future__ import annotations

from contextlib import closing, ExitStack
from copy import deepcopy
import http.client
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from uuid import uuid4


OVERLAY = Path(__file__).resolve().parents[3] / "docker-compose.private-ingress.yml"
WITNESS_PATH = Path(__file__).resolve().parents[1] / "protected_services_witness.py"
WITNESS_SPEC = spec_from_file_location("protected_services_witness", WITNESS_PATH)
witness = module_from_spec(WITNESS_SPEC)
WITNESS_SPEC.loader.exec_module(witness)
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
FIXTURE_IMAGE = "busybox:1.37.0"
HEALTHY = "radioflix-synthetic-recording"
GATES = {"RFRIENDS_ENABLE_WRITES": "0", "RADIOFLIX_TIMEFREE_ENABLE_WRITES": "0"}


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        [*DOCKER, *args], check=False, text=True, capture_output=True, timeout=90,
    )
    if check and result.returncode:
        raise AssertionError(f"Docker {args[0]} failed: {result.stderr.strip()}")
    return result


def retry(probe):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            return probe()
        except (OSError, AssertionError):
            time.sleep(0.15)
    return probe()


def loopback_ports() -> list[int]:
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(2)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]


class RolloutRehearsal(unittest.TestCase):
    maxDiff = None  # The compared models contain only synthetic fixture values.

    def test_staged_closure_and_recovery(self):
        # This test intentionally starts and replaces containers. Refuse local
        # use and bind the client to the ephemeral runner's local socket.
        expected = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                    "GITHUB_EVENT_NAME": "pull_request"}
        if any(os.environ.get(k) != v for k, v in expected.items()):
            self.fail("This rehearsal requires a disposable GitHub-hosted PR runner")
        self.assertEqual(os.environ.get("RUNNER_OS"), "Linux")

        project = "radioflix-rehearsal-" + uuid4().hex
        tunnel = project + "-tunnel"
        items = ("frontend", "backend", "worker", "gateway", "tunnel-probe", "rfriends")
        docker("pull", FIXTURE_IMAGE)
        image_id = docker("image", "inspect", "--format", "{{.Id}}", FIXTURE_IMAGE).stdout.strip()
        self.assertRegex(image_id, r"^sha256:[a-f0-9]{64}$")

        with tempfile.TemporaryDirectory(prefix=project) as tmp:
            root = Path(tmp)
            (root / "recording.txt").write_text(HEALTHY)
            source = root / "reservations.sqlite"
            recovered = root / "check-restore.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE bookings (id INTEGER PRIMARY KEY)")
                db.execute("INSERT INTO bookings VALUES (1)")
            # Snapshot/restore validation is separate from the production NAS.
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
                with closing(sqlite3.connect(recovered)) as backup:
                    db.backup(backup)
            self.assert_sqlite_fixture(recovered)
            source_bytes = source.read_bytes()

            ports = dict(zip(items[:2], loopback_ports()))
            services = {}
            for name in items:
                services[name] = {
                    "image": image_id, "pull_policy": "never",
                    "command": ["sleep", "600"], "environment": GATES,
                }
            for name, port in ports.items():
                services[name].update(
                    command=["httpd", "-f", "-p", "8080", "-h", "/fixtures"],
                    ports=[f"127.0.0.1:{port}:8080"],
                    volumes=[f"{root / 'recording.txt'}:/fixtures/recording.txt:ro"],
                )
            services["backend"]["volumes"].append(f"{source}:/fixtures/reservations.sqlite:ro")
            services["frontend"].update(depends_on=["backend"], networks={"default": {}, "radioflix-tunnel": {}})
            services["tunnel-probe"]["networks"] = ["radioflix-tunnel"]
            base = root / "baseline.json"
            fixtures = {"services": services, "networks": {"radioflix-tunnel": {
                "name": tunnel, "external": True,
            }}}
            base.write_text(json.dumps(fixtures))
            redefine = root / "fixture-network.json"
            redefine.write_text(json.dumps({"networks": fixtures["networks"]}))
            phase1 = root / "keep-backend-port.json"
            phase1.write_text(json.dumps({"services": {"backend": {"ports": services["backend"]["ports"]}}}))
            old = [base]
            first = [base, OVERLAY, redefine, phase1]
            final = [base, OVERLAY, redefine]

            def compose(files, *args, **kwargs):
                flags = [arg for file in files for arg in ("--file", str(file))]
                return docker("compose", "--project-name", project, "--project-directory",
                              str(root), "--env-file", "/dev/null", *flags, *args, **kwargs)

            def running(files, *names):
                flags = ["--detach", "--no-build", "--pull", "never"]
                if names:
                    flags.extend(("--no-deps", "--force-recreate"))
                compose(files, "up", *flags, *names)

            def config(files):
                return json.loads(compose(files, "config", "--format", "json").stdout)

            baseline = config(old)
            for model, removed in ((config(first), ("frontend",)), (config(final), ("frontend", "backend"))):
                expected_config = deepcopy(baseline)
                actual_config = deepcopy(model)
                for name in removed:
                    expected_config["services"][name].pop("ports")
                    self.assertFalse(actual_config["services"][name].pop("ports", []))
                self.assertEqual(actual_config, expected_config, "unexpected configuration drift")

            def state():
                result = {}
                for name in items:
                    cid = compose(old, "ps", "--quiet", name).stdout.strip()
                    self.assertTrue(cid)
                    container, = json.loads(docker("container", "inspect", cid).stdout)
                    self.assertEqual(container["Config"]["Labels"]["com.docker.compose.project"], project)
                    self.assertEqual(container["Image"], image_id)
                    self.assertTrue(container["State"]["Running"])
                    self.assertTrue(set(f"{k}={v}" for k, v in GATES.items()) <= set(container["Config"]["Env"]))
                    result[name] = container
                return result

            def fingerprint(records):
                names = tuple(records[k]["Name"].lstrip("/") for k in ("worker", "gateway", "rfriends", "tunnel-probe"))
                raw = docker("container", "inspect", "--format", witness.FORMAT, *names).stdout
                digest, history = witness.evaluate(raw, names)
                self.assertFalse(history)  # no production worker path or label in this fixture
                return digest

            def compare(before, changed):
                after = state()
                for name in items:
                    stamp = lambda record: (record["Id"], record["State"]["StartedAt"])
                    if name == changed:
                        self.assertNotEqual(stamp(after[name])[0], stamp(before[name])[0])
                    else:
                        self.assertEqual(stamp(after[name]), stamp(before[name]), name)
                self.assertEqual(fingerprint(after), baseline_fingerprint)
                return after

            def direct(name, open_):
                def check():
                    connection = http.client.HTTPConnection("127.0.0.1", ports[name], timeout=1)
                    try:
                        connection.request("GET", "/recording.txt")
                        result = connection.getresponse()
                        self.assertTrue(open_, f"{name} still published")
                        self.assertEqual((result.status, result.read().decode()), (200, HEALTHY))
                    except ConnectionRefusedError:
                        self.assertFalse(open_, f"{name} refused connection")
                    finally:
                        connection.close()
                retry(check)

            def probe(service, target, file="recording.txt", check=True):
                return compose(old, "exec", "-T", service, "wget", "-q", "-T", "2",
                               "-O", "-", f"http://{target}:8080/{file}", check=check)

            def internal_paths():
                def check():
                    self.assertEqual(probe("tunnel-probe", "frontend", check=False).stdout, HEALTHY)
                    self.assertEqual(probe("frontend", "backend", check=False).stdout, HEALTHY)
                retry(check)

            docker("network", "create", "--internal", "--label", f"org.radioflix.fixture={project}", tunnel)
            try:
                running(old)
                before = state()
                baseline_fingerprint = fingerprint(before)
                direct("frontend", True)
                direct("backend", True)

                running(first, "frontend")
                stage1 = compare(before, "frontend")
                direct("frontend", False)
                direct("backend", True)
                internal_paths()
                missing = probe("tunnel-probe", "frontend", "missing-health.txt", check=False)
                self.assertNotEqual(missing.returncode, 0, "probe must report deliberate failure")

                running(old, "frontend")
                rollback = compare(stage1, "frontend")
                direct("frontend", True)
                direct("backend", True)
                internal_paths()

                running(first, "frontend")
                stage1 = compare(rollback, "frontend")
                running(final, "backend")
                stage2 = compare(stage1, "backend")
                direct("frontend", False)
                direct("backend", False)
                internal_paths()
                mounts = {m["Destination"]: (m["Source"], m["RW"]) for m in stage2["backend"]["Mounts"]}
                self.assertEqual(mounts, {"/fixtures/recording.txt": (str(root / "recording.txt"), False),
                                          "/fixtures/reservations.sqlite": (str(source), False)})
                self.assertEqual(source.read_bytes(), source_bytes)
                self.assert_sqlite_fixture(recovered)

                running(first, "backend")
                reverse = compare(stage2, "backend")
                direct("frontend", False)
                direct("backend", True)
                running(old, "frontend")
                compare(reverse, "frontend")
                direct("frontend", True)
                direct("backend", True)
                internal_paths()
                self.assertEqual(source.read_bytes(), source_bytes)
                # Prove that a changed protected service fails comparison.
                running(old, "worker")
                self.assertNotEqual(fingerprint(state()), baseline_fingerprint)
            finally:
                # Only our random project and its separately scoped network.
                try:
                    compose(old, "down", "--timeout", "2", "--remove-orphans")
                finally:
                    docker("network", "rm", tunnel)

    def assert_sqlite_fixture(self, path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT id FROM bookings").fetchall(), [(1,)])


if __name__ == "__main__":
    unittest.main()
