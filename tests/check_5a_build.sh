#!/usr/bin/env bash
# Gate 5a-build: build what the communication, executor and build references show,
# against the installed ROS release. Creates no node.
#   * R31: a CMakeLists.txt that calls ament_target_dependencies() configures on
#     Humble and Jazzy, configures with a deprecation warning on Kilted, and fails
#     to configure on Lyrical and Rolling, which do not have the command.
#   * P05 (compile gate P): the communication.md action server fence, unchanged,
#     with the runtime driver run later by gate 5a-graph; the action interface is
#     generated from the communication.md MoveToPosition.action fence.
#   * the communication.md service and action clients and the realtime.md executor,
#     unchanged, with drivers that gate 5a-graph runs, and every block of the
#     real-time program of realtime.md.
#   * R33: the nodes-executors.md WaitSet fence (its Humble alternative on Humble)
#     and the executor headers the references name for this rclcpp version.
set -euo pipefail
ROOT="${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
WS="${C5A_WS:-/ws/5a}"
rm -rf "$WS"
mkdir -p "$WS"
python3 "$ROOT/tests/check_5a_reference.py" prepare "$WS"

failed=0
set +e
atd_out="$(cmake -S "$WS/atd" -B "$WS/atd/build" 2>&1)"
atd_rc=$?
set -e
case "$ROS_DISTRO" in
    humble|jazzy) want_rc=0; want_deprecated=no ;;
    kilted) want_rc=0; want_deprecated=yes ;;
    *) want_rc=fail; want_deprecated=no ;;
esac
deprecated=no
grep -q 'ament_target_dependencies() is deprecated' <<< "$atd_out" && deprecated=yes
if [[ "$want_rc" == fail ]]; then
    # A command that exists and stops with an error of its own also names itself.
    if [[ $atd_rc -ne 0 ]] && unknown="$(grep -m1 'Unknown CMake command "ament_target_dependencies"' <<< "$atd_out")"
    then
        echo "PASS atd-configure: fails on $ROS_DISTRO (exit $atd_rc):$unknown"
    else
        echo "FAIL atd-configure: expected an unknown command on $ROS_DISTRO, exit $atd_rc"
        failed=1
    fi
elif [[ $atd_rc -eq 0 && "$deprecated" == "$want_deprecated" ]]; then
    echo "PASS atd-configure: configures on $ROS_DISTRO, deprecation warning: $deprecated"
else
    echo "FAIL atd-configure: exit $atd_rc, deprecation warning $deprecated (wanted $want_deprecated)"
    failed=1
fi
[[ $failed -eq 0 ]] || printf '%s\n' "$atd_out" | tail -n 20

if colcon --log-base "$WS/log" build --base-paths "$WS/src" --build-base "$WS/build" \
    --install-base "$WS/install" --cmake-args -DBUILD_TESTING=OFF; then
    echo "PASS colcon-build: action interface, P05 server and driver, clients, RT executor and program, WaitSet example, executor headers"
else
    echo "FAIL colcon-build"
    failed=1
fi
exit "$failed"
