#!/bin/bash
# A host or a configuration that cannot isolate a function must run none, and say why.
#
#     bash check-refusal.sh   (after docker compose build)
set -euo pipefail
cd "$(dirname "$0")"

complete=(--cap-drop ALL --cap-add CHOWN --cap-add SETGID --cap-add SETUID --cgroupns private --read-only
  --tmpfs /run/calls:size=16m,mode=0700,uid=65532,gid=65532 --tmpfs /tmp)
right=(--security-opt "apparmor=${APPARMOR_PROFILE:-baseveo-functions}")
failed=0
refuses() {
  local name=$1 reason=$2 output status=0
  shift 2
  output=$(timeout 30 docker run --rm "${complete[@]}" "$@" functions-prototype 2>&1) || status=$?
  if [ "$status" = 1 ] && grep -q "refusing to run functions" <<<"$output" && grep -qE "$reason" <<<"$output"; then
    echo "ok   $name"
  else
    echo "FAIL $name: status $status, $output"
    failed=1
  fi
}

refuses "Docker's own seccomp profile" "cannot isolate" "${right[@]}" --security-opt no-new-privileges --security-opt writable-cgroups=true
refuses "a cgroup that cannot be written" "cgroup is read-only" "${right[@]}" --security-opt no-new-privileges --security-opt seccomp=seccomp.json
refuses "privileges that can come back" "no-new-privileges" "${right[@]}" --security-opt seccomp=seccomp.json --security-opt writable-cgroups=true
refuses "Docker's own AppArmor profile" "cannot isolate" --security-opt no-new-privileges --security-opt seccomp=seccomp.json --security-opt writable-cgroups=true
exit "$failed"
