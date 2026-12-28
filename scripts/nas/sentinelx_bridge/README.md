# SentinelX fixture-test bridge v2 (review candidate)

This optional test-only upgrade keeps the existing `kool-ai-radioflix-test`
command and enrolled SentinelX agent unchanged. It requires the separately
installed v1 worker and its private 0700 request/result directory.

- For each request the downloader resolves the public RadioFlix main reference,
  downloads only two fixture-test files at that exact commit, checks the
  Git blob hashes and writes one bounded atomic bundle. It executes no
  downloaded source. No GitHub token is used. HTTPS redirects are refused.
- The isolated worker reads only a bundle matching the request ID; stale,
  oversized, incomplete, wrong-path or failed fetches fail closed. It has
  no external network, no production mounts and no Docker socket.
- A contained supervisor runs as container root with only DAC_OVERRIDE,
  SETUID, SETGID and KILL to mediate private 0700 folders, launch and
  terminate the child as UID/GID 10002 with no supplementary groups.
  The test child cannot traverse either communication directory, and its
  writable temporary filesystem is bounded. No privileged mode is used.
- Result includes the tested commit, passed/skipped count, and exit code.
  The known two Docker CLI-dependent skips are required; unexpected skips,
  incomplete results or fewer than 24 tests fail the fixture gate.
- The installer stages an independent preflight and switches only the test
  worker after success. It retains the previous worker for rollback.
  The SentinelX agent and production services are not restarted. The
  installed supervisor script is fixed, not dynamically updated.

## Operator boundaries

Only public main is supported, not arbitrary URLs, branches, commands,
repositories or PR forks. Tests are code from the repository owner and are
not a security proof or deployment authorization. The downloader may hit
GitHub unauthenticated API rate limits; a failed fetch never silently uses
an older commit. The current 40-second v1 client deadline still applies.
The independent probe does not persist across NAS reboots. The managed
migration configures both new containers with unless-stopped restart policies.

Review the pinned files and their SHA-256 before running the installer as an
operator. After installation, run the existing SentinelX test command and
check the returned commit. This is not an actual recording/production test.

For the **unmanaged installer only**, rollback the test components using the
following commands. Do not use these for a managed migration: its worker name
and recovery pin must be restored together.
```sh
sudo docker rm -f kool-ai-radioflix-test-fetcher-v2 kool-ai-radioflix-test-worker-v2
sudo docker start kool-ai-radioflix-test-worker
```

### Managed-worker compatibility

The installer defaults to `--probe-only`. It selects the one active
supported Agent (workspace or devtest), creates an independent temporary
pair, and exports the probe result to `export/dev-bridge-probe.json`.
Neither the existing worker nor its recovery-controller pin is changed.
The optional `--install` mode refuses to proceed if a separate
`worker-control-v1` recovery installation is present. A reviewed migration
of that controller is required before replacing a managed worker.

The installer resolves the existing running v1 worker's immutable local Docker
image ID and verifies both worker and Agent architectures are linux/amd64
before it creates the probe. This avoids relying on a mutable Python tag that
may refer to an ARM64 image from an earlier NAS. The probe uses explicit
amd64 platform and Python entrypoint, and reports probe startup errors.

### Managed worker migration (separate operator step)

After a successful native-amd64 probe, `migrate_managed_worker.py` supports the
specific reviewed v1 recovery controller. It refuses unknown controller
hashes, changed container pins, duplicate candidate names, stale probe
results, or unexpected directory ownership. It requires the same pinned
bridge script in its directory and operator root execution. It retains the
old worker as `kool-ai-radioflix-test-worker-v1-retained` (restart disabled),
uses its immutable local image for the new pair, keeps the monitored worker
name, and updates only the recovery controller's fixed ID and previous state
under its lock. Both new containers use the existing restart policy. A
failed cutover or failed dynamic test restores the previous worker, pin,
and controller state, if the host remains available. The old code and
candidate IDs are retained for operator recovery. Abrupt power loss or
Docker unavailability during migration may require manual recovery; no
production service or Agent is restarted by this script.
