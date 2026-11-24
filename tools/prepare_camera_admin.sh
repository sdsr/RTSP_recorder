#!/usr/bin/env bash
# Only arping receives CAP_NET_RAW. No Python capability, sudo escalation,
# package installation, camera request, IP assignment or route change occurs.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C

usage() {
  printf '%s\n' 'Prepare arping for duplicate camera IP checks using CAP_NET_RAW.' \
    'Check: bash prepare_camera_admin.sh' \
    'Apply: sudo bash prepare_camera_admin.sh --apply' \
    'Only the arping executable receives the capability. Camera, hub, PC IP, VLAN, LTE and Python settings stay unchanged.'
}
APPLY=0
case "${1:-}" in
  '') ;;
  --apply) APPLY=1 ;;
  --help|-h) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac
if (( $# > 1 )); then usage >&2; exit 2; fi

ARPING_PATH="$(command -v arping || true)"
if [[ -z "$ARPING_PATH" ]]; then
  printf '%s\n' 'arping was not found. Install it with: sudo apt install arping' >&2
  exit 1
fi
ARPING_BIN="$(readlink -e -- "$ARPING_PATH")"
if [[ ! -f "$ARPING_BIN" || ! -x "$ARPING_BIN" || -L "$ARPING_BIN" || "${ARPING_BIN##*/}" != arping ]]; then
  printf '%s\n' 'Could not verify a regular arping executable.' >&2; exit 1
fi
check_root_owned() {
  local checked_path="$1" owner mode
  owner="$(stat -c '%u' -- "$checked_path")"
  mode="$(stat -c '%a' -- "$checked_path")"
  if [[ "$owner" != 0 ]] || (( (8#$mode & 0022) != 0 )); then
    printf '%s\n' 'The arping executable and its parent directories must be owned by root and must not be writable by group or others.' >&2
    exit 1
  fi
}
check_root_owned "$ARPING_BIN"
PARENT_DIR="$(dirname -- "$ARPING_BIN")"
while [[ "$PARENT_DIR" != / ]]; do
  check_root_owned "$PARENT_DIR"
  PARENT_DIR="$(dirname -- "$PARENT_DIR")"
done
check_root_owned /
MODE="$(stat -c '%a' -- "$ARPING_BIN")"
if (( (8#$MODE & 06000) != 0 )); then
  printf '%s\n' 'arping already has the setuid or setgid bit. Review its permissions before continuing.' >&2; exit 1
fi
MAGIC="$(od -An -tx1 -N4 -- "$ARPING_BIN" | tr -d ' \n')"
if [[ "$MAGIC" != 7f454c46 ]]; then
  printf '%s\n' 'Expected an ELF arping executable installed by the distribution.' >&2; exit 1
fi
if ! command -v getcap >/dev/null || ! command -v setcap >/dev/null; then
  printf '%s\n' 'getcap or setcap was not found. Install both with: sudo apt install libcap2-bin' >&2; exit 1
fi
CURRENT="$(getcap -- "$ARPING_BIN")"
printf 'Verified executable: %s\nCurrent capabilities: %s\n' "$ARPING_BIN" "${CURRENT:-none}"
if [[ "$CURRENT" == "$ARPING_BIN cap_net_raw=ep" ]]; then
  printf '%s\n' 'arping already has the required capability.'; exit 0
fi
if [[ -n "$CURRENT" && "$CURRENT" != "$ARPING_BIN cap_net_raw=p" ]]; then
  printf '%s\n' 'arping has other file capabilities. Ask an administrator to review them before continuing.' >&2; exit 1
fi
if (( APPLY == 0 )); then
  printf '%s\n' 'Check complete. To apply the capability, run: sudo bash prepare_camera_admin.sh --apply'; exit 0
fi
if (( EUID != 0 )); then
  printf '%s\n' 'Root privileges are required. Run: sudo bash prepare_camera_admin.sh --apply' >&2; exit 1
fi
setcap cap_net_raw+ep "$ARPING_BIN"
AFTER="$(getcap -- "$ARPING_BIN")"
if [[ "$AFTER" != "$ARPING_BIN cap_net_raw=ep" ]]; then
  printf '%s\n' 'Could not verify the capability after applying it. Check the arping file capabilities.' >&2; exit 1
fi
printf '%s\n' 'Verified CAP_NET_RAW on arping. Run RTSP Recorder as your regular user.'
