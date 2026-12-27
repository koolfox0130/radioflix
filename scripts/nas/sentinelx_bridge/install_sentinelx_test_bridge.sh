#!/usr/bin/env bash
# Operator-reviewed, pinned bridge upgrade. Does not modify the existing agent.
set -euo pipefail

BASE=${1:?Usage: bash install_sentinelx_test_bridge.sh /absolute/existing/monitor-directory}
case "$BASE" in /*) ;; *) exit 2;; esac
SOURCE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/sentinelx_test_bridge.py"
test -f "$SOURCE"

OLD=kool-ai-radioflix-test-worker
AGENT=sentinelx-cloud-agent-devtest
FETCH=kool-ai-radioflix-test-fetcher-v2
WORK=kool-ai-radioflix-test-worker-v2
PF=kool-ai-radioflix-test-fetcher-probe
PW=kool-ai-radioflix-test-worker-probe
PYIMAGE=python:3.11-slim-bookworm
DEST="$BASE/test-bridge-v2"
LINK="$BASE/test-link"
D=(sudo docker)
sudo -v

# Leave all existing containers unchanged if any prerequisite is different.
for name in "$FETCH" "$WORK" "$PF" "$PW"; do
  if "${D[@]}" container inspect "$name" >/dev/null 2>&1; then
    echo "Existing candidate: $name"; exit 1
  fi
done
test "$("${D[@]}" inspect -f '{{.State.Running}}' "$OLD")" = true
test "$("${D[@]}" inspect -f '{{.State.Running}}' "$AGENT")" = true
AGENT_IMAGE=$("${D[@]}" inspect -f '{{.Config.Image}}' "$AGENT")
"${D[@]}" image inspect "$PYIMAGE" >/dev/null
sudo test ! -L "$BASE"
sudo test ! -L "$LINK"
test "$(sudo stat -c '%u:%g:%a' "$LINK")" = "10001:10001:700"
test "$(sudo stat -c '%u' "$BASE")" = 0
case "$(sudo stat -c '%a' "$BASE")" in 700|750|755) ;; *) echo "Unexpected directory mode"; exit 1;; esac
sudo test ! -e "$DEST"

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
    "$PYIMAGE" python3 -I -B /bridge.py fetcher
  # The offline supervisor drops the test subprocess to UID/GID 10002.
  # Only the supervisor can read/write the private request/result folder.
  "${D[@]}" run -d --name "$worker" "${shared[@]}" \
    --user 0:0 --network none --memory 192m --cpus 0.5 --pids-limit 32 \
    --cap-add DAC_OVERRIDE --cap-add SETUID --cap-add SETGID --cap-add KILL \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777 \
    --mount "type=bind,src=$link,dst=/test-link" \
    --mount "type=bind,src=$bundle,dst=/bundle,readonly" \
    "$PYIMAGE" python3 -I -B /bridge.py worker
}

echo "===== Independent preflight ====="
run_pair "$PF" "$PW" "$DEST/probe-link" "$DEST/probe-bundle"
"${D[@]}" run --rm --network none --read-only --cap-drop ALL \
  --user 10001:10001 --security-opt no-new-privileges:true \
  --mount "type=bind,src=$DEST/probe-link,dst=/test-link" \
  --entrypoint /usr/local/bin/kool-ai-radioflix-test "$AGENT_IMAGE"
"${D[@]}" rm -f "$PF" "$PW"

echo "===== Switch test worker only ====="
SWITCHED=1
"${D[@]}" stop "$OLD"
run_pair "$FETCH" "$WORK" "$LINK" "$DEST/bundle"
"${D[@]}" exec "$AGENT" kool-ai-radioflix-test
echo "===== Upgrade complete ====="
