#!/usr/bin/env bash
# Operator-reviewed, pinned bridge upgrade. Does not modify the existing agent.
set -Eeuo pipefail
trap 'echo "Preflight failed at line $LINENO" >&2' ERR

BASE=${1:?Usage: bash install_sentinelx_test_bridge.sh /absolute/existing/monitor-directory}
case "$BASE" in /*) ;; *) exit 2;; esac
SOURCE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/sentinelx_test_bridge.py"
test -f "$SOURCE"

OLD=kool-ai-radioflix-test-worker
AGENT=""
MODE=${2:---probe-only}
case "$MODE" in --probe-only|--install) ;; *) echo "Unknown mode: $MODE"; exit 2;; esac
FETCH=kool-ai-radioflix-test-fetcher-v2
WORK=kool-ai-radioflix-test-worker-v2
PF=kool-ai-radioflix-test-fetcher-probe
PW=kool-ai-radioflix-test-worker-probe
DEST="$BASE/test-bridge-v2"
if [ "$MODE" = --probe-only ]; then DEST="$BASE/test-bridge-v2-probe-$(date +%Y%m%d-%H%M%S)"; fi
LINK="$BASE/test-link"
D=(sudo docker)
sudo -v

# Leave all existing containers unchanged if any prerequisite is different.
for name in "$FETCH" "$WORK" "$PF" "$PW"; do
  if "${D[@]}" container inspect "$name" >/dev/null 2>&1; then
    echo "Existing candidate: $name"; exit 1
  fi
done
if [ "$("${D[@]}" inspect -f '{{.State.Running}}' "$OLD")" != true ]; then
  echo "Existing worker is not running"; exit 1
fi
for candidate in sentinelx-cloud-agent-workspace sentinelx-cloud-agent-devtest; do
  if [ "$("${D[@]}" inspect -f '{{.State.Running}}' "$candidate" 2>/dev/null || true)" = true ]; then
    if [ -n "$AGENT" ]; then echo "Multiple active agents; stop"; exit 1; fi
    AGENT=$candidate
  fi
done
if [ -z "$AGENT" ]; then echo "No supported active agent"; exit 1; fi
echo "Active agent: $AGENT"
# Existing operator recovery service pins the old container identity.
# Never replace it without an explicit migration procedure.
if [ "$MODE" = --install ] && sudo test -e "$BASE/worker-control-v1"; then
  echo "Managed v1 worker detected. Use --probe-only; migration required."
  exit 1
fi
AGENT_IMAGE=$("${D[@]}" inspect -f '{{.Config.Image}}' "$AGENT")
# Pin the immutable local image ID of the proven v1 Worker, not a
# mutable Python tag that could have been restored from an ARM NAS.
PYIMAGE=$("${D[@]}" inspect -f '{{.Image}}' "$OLD")
[[ "$PYIMAGE" =~ ^sha256:[a-f0-9]{64}$ ]] || { echo "Invalid worker image ID"; exit 1; }
PLATFORM=$("${D[@]}" image inspect -f '{{.Os}}/{{.Architecture}}' "$PYIMAGE")
AGENT_PLATFORM=$("${D[@]}" image inspect -f '{{.Os}}/{{.Architecture}}' "$AGENT_IMAGE")
echo "Worker image platform: $PLATFORM"
echo "Agent image platform: $AGENT_PLATFORM"
if [ "$PLATFORM" != linux/amd64 ] || [ "$AGENT_PLATFORM" != linux/amd64 ]; then
  echo "Native amd64 images required; existing worker unchanged."
  exit 1
fi
sudo test ! -L "$BASE"
sudo test ! -L "$LINK"
test "$(sudo stat -c '%u:%g:%a' "$LINK")" = "10001:10001:700"
test "$(sudo stat -c '%u' "$BASE")" = 0
case "$(sudo stat -c '%a' "$BASE")" in 700|750|755) ;; *) echo "Unexpected directory mode"; exit 1;; esac
if sudo test -e "$DEST"; then
  echo "Existing candidate directory: $DEST"; exit 1
fi

SWITCHED=0
cleanup() {
  rc=$?
  trap - EXIT
  "${D[@]}" rm -f "$PF" "$PW" >/dev/null 2>&1 || true
  if [ "$rc" -ne 0 ]; then
    "${D[@]}" rm -f "$FETCH" "$WORK" >/dev/null 2>&1 || true
    if [ "$SWITCHED" -eq 1 ]; then "${D[@]}" start "$OLD" || true; fi
    echo "Upgrade interrupted; previous worker retained. Do not remove other containers."
  fi
  exit "$rc"
}
trap cleanup EXIT
sudo install -d -o root -g root -m 0755 "$DEST"
sudo install -o root -g root -m 0644 "$SOURCE" "$DEST/bridge.py"
for folder in probe-link probe-bundle bundle; do
  sudo install -d -o 10001 -g 10001 -m 0700 "$DEST/$folder"
done

run_pair() {
  local fetcher=$1 worker=$2 link=$3 bundle=$4
  local shared=(--read-only --cap-drop ALL --security-opt no-new-privileges:true
    --mount "type=bind,src=$DEST/bridge.py,dst=/bridge.py,readonly")
  "${D[@]}" run -d --name "$fetcher" "${shared[@]}" \
    --user 10001:10001 --network bridge --memory 128m --cpus 0.25 --pids-limit 16 \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777 \
    --mount "type=bind,src=$link,dst=/test-link,readonly" \
    --mount "type=bind,src=$bundle,dst=/bundle" \
    --platform linux/amd64 --entrypoint /usr/local/bin/python3 \
    "$PYIMAGE" -I -B /bridge.py fetcher
  # The offline supervisor drops the test subprocess to UID/GID 10002.
  # Only the supervisor can read/write the private request/result folder.
  "${D[@]}" run -d --name "$worker" "${shared[@]}" \
    --user 0:0 --network none --memory 192m --cpus 0.5 --pids-limit 32 \
    --cap-add DAC_OVERRIDE --cap-add SETUID --cap-add SETGID --cap-add KILL \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777 \
    --mount "type=bind,src=$link,dst=/test-link" \
    --mount "type=bind,src=$bundle,dst=/bundle,readonly" \
    --platform linux/amd64 --entrypoint /usr/local/bin/python3 \
    "$PYIMAGE" -I -B /bridge.py worker
}

echo "===== Independent preflight ====="
run_pair "$PF" "$PW" "$DEST/probe-link" "$DEST/probe-bundle"
PROBE_RC=0
# Surface a startup failure before waiting on the client timeout.
sleep 1
for name in "$PF" "$PW"; do
  if [ "$("${D[@]}" inspect -f '{{.State.Running}}' "$name")" != true ]; then
    echo "Probe container did not start: $name"
    "${D[@]}" inspect -f 'Status={{.State.Status}} ExitCode={{.State.ExitCode}} Error={{.State.Error}}' "$name" || true
    "${D[@]}" logs --tail 10 "$name" 2>&1 || true
    exit 1
  fi
done
RESULT=$("${D[@]}" run --rm --network none --read-only --cap-drop ALL \
  --user 10001:10001 --security-opt no-new-privileges:true \
  --mount "type=bind,src=$DEST/probe-link,dst=/test-link" \
  --entrypoint /usr/local/bin/kool-ai-radioflix-test "$AGENT_IMAGE") || PROBE_RC=$?
printf '%s\n' "$RESULT"
if [ "$PROBE_RC" -ne 0 ]; then
  for name in "$PF" "$PW"; do
    "${D[@]}" inspect -f '{{.Name}} Status={{.State.Status}} ExitCode={{.State.ExitCode}} Error={{.State.Error}}' "$name" || true
    "${D[@]}" logs --tail 10 "$name" 2>&1 || true
  done
fi
"${D[@]}" rm -f "$PF" "$PW"
if [ "$MODE" = --probe-only ]; then
  REPORT=$(mktemp)
  if [ -n "$RESULT" ]; then printf '%s\n' "$RESULT" > "$REPORT"; else printf '{"status":"PROBE_EXEC_ERROR"}\n' > "$REPORT"; fi
  sudo install -o root -g 10001 -m 0640 "$REPORT" "$BASE/export/dev-bridge-probe.json"
  rm -f "$REPORT"
  if [ "$PROBE_RC" -ne 0 ]; then echo "Probe failed; existing worker unchanged"; exit "$PROBE_RC"; fi
  echo "===== Probe PASS; existing worker unchanged ====="
  exit 0
fi

if [ "$PROBE_RC" -ne 0 ]; then exit "$PROBE_RC"; fi
echo "===== Switch test worker only ====="
SWITCHED=1
"${D[@]}" stop "$OLD"
run_pair "$FETCH" "$WORK" "$LINK" "$DEST/bundle"
"${D[@]}" exec "$AGENT" kool-ai-radioflix-test
echo "===== Upgrade complete ====="
