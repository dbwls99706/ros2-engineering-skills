#!/usr/bin/env bash
# Reference and generator runtime gates, run in their own container and CI job
# so they do not share the core suite's 600 s budget. Each file under
# tests/reference_gates/ registers its gates through gate_or_skip; a failing
# gate does not stop the others, and the suite fails at the end if any gate
# FAILED or a declared gate has no result. Gates create only isolated mock or
# simulated graphs: no device, no privileges, --network none.
set -eo pipefail
: "${ROS_DISTRO:?Source a ROS distribution or use the test image}"
source "/opt/ros/${ROS_DISTRO}/setup.bash"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export ROOT
cd "$ROOT"
mkdir -p /ws
: > "${GATE_RESULTS:=/ws/gate-results.tsv}"
export GATE_RESULTS
# shellcheck source=tests/ros2_gate_lib.sh
source "$ROOT/tests/ros2_gate_lib.sh"
{
    printf 'ROS_DISTRO=%s\n' "$ROS_DISTRO"
    python3 --version
    printf 'unreleased reference packages:\n'
    cat "$GATE_UNRELEASED" 2>/dev/null || true
    dpkg-query -W -f='${Package}=${Version}\n'
} > /ws/ros-environment.txt
suite_start=$SECONDS
# A gate file that exits, whatever its status, must not end the suite without the summary.
trap 'rc=$?; echo "The reference suite ended before its summary." >&2; exit $((rc ? rc : 1))' EXIT
for gates in "$GATE_DIR"/*.sh; do
    [[ -e "$gates" ]] || continue
    printf '=== %s (t+%ss) ===\n' "$(basename "$gates")" "$((SECONDS - suite_start))"
    # shellcheck source=/dev/null
    source "$gates"
done
printf 'Reference suite wall time for %s: %ss\n' "$ROS_DISTRO" "$((SECONDS - suite_start))"
trap - EXIT
gate_summary
