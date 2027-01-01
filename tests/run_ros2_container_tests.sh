#!/usr/bin/env bash
# Execute every ROS gate in a disposable container; image builds do not run tests.
set -eo pipefail
: "${ROS_DISTRO:?Source a ROS distribution or use the test image}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WS=/ws/test_ws
cd "$ROOT"
# This is the default command of the test image: started by hand, it could have a network.
python3 tests/gate_isolation.py core
source "/opt/ros/${ROS_DISTRO}/setup.bash"

# Preserve exact installed packages, including Rolling's source-overlay revisions.
{
    printf 'ROS_DISTRO=%s\n' "$ROS_DISTRO"
    uname -a
    python3 --version
    cat /opt/ros2-test-schemas/SHA256SUMS
    dpkg-query -W -f='${Package}=${Version}\n'
    if [[ -f "/opt/ros/${ROS_DISTRO}/ci-overlay.repos" ]]; then
        cat "/opt/ros/${ROS_DISTRO}/ci-overlay.repos"
    fi
} > /ws/ros-environment.txt

echo '=== Offline XML schema controls ==='
python3 tests/check_offline_xml.py

echo '=== Repository unit tests ==='
python3 tests/run_unit_tests.py 4 -ra --tb=short --durations=15 -o faulthandler_timeout=45

if [[ "$ROS_DISTRO" != rolling ]]; then
    # Rolling is excluded like the other gates that create a node: its middleware libraries do not load here.
    echo '=== DDS configuration examples of the references, loaded with the installed middleware ==='
    timeout --signal=TERM --kill-after=5s 300s python3 tests/check_dds_examples.py
fi

echo '=== Installed launch signal manager: deterministic negative and repaired controls ==='
timeout --signal=TERM --kill-after=5s 40s python3 tests/check_launch_signals.py

echo '=== Generate four package types plus component and lifecycle variants ==='
mkdir -p "$WS/src"
python3 scripts/create_package.py test_cpp_pkg --type cpp --dest "$WS/src"
python3 scripts/create_package.py test_py_pkg --type python --dest "$WS/src"
python3 scripts/create_package.py test_component_pkg --type cpp --component --dest "$WS/src"
python3 scripts/create_package.py test_lifecycle_pkg --type python --lifecycle --dest "$WS/src"
python3 scripts/create_package.py test_iface_pkg --type interfaces --dest "$WS/src"
python3 scripts/create_package.py test_hw_pkg --type hardware_interface --dest "$WS/src"
# Awkward names: the class of the first is LifecycleNode like its base class. The second is also the
# name of a lint test and sorts before the imports of its tests, and its maintainer looks like the
# declaration of an encoding.
python3 scripts/create_package.py lifecycle --type cpp --component --dest "$WS/src"
python3 scripts/create_package.py copyright --type python --dest "$WS/src" --maintainer-name 'Hong (coding: ROS2)'
cd "$WS"
colcon build --executor sequential --event-handlers console_direct+ \
    --cmake-args -DCMAKE_BUILD_TYPE=Release

echo '=== Generated hardware package: ros2_control API detected at configure time ==='
# Humble (2.x) must take the manual export path; Jazzy 4.x and newer must take the
# framework-managed path. A misdetection fails the distro instead of silently
# building the deprecated code.
probe="$(grep '^HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES:INTERNAL=' "$WS/build/test_hw_pkg/CMakeCache.txt" || true)"
expected='HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES:INTERNAL=1'
if [[ "$ROS_DISTRO" == humble ]]; then
    expected='HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES:INTERNAL='
fi
printf '%s\n' "$probe" | tee -a /ws/ros-environment.txt
if [[ "$probe" != "$expected" ]]; then
    printf 'Unexpected ros2_control API detection for %s: %s (expected %s)\n' \
        "$ROS_DISTRO" "$probe" "$expected" >&2
    exit 1
fi

echo '=== Installed hardware package used by another package: object, subclass, pluginlib, commands ==='
# The consumer gets the API macros only from the exported target. Its scenarios run through the
# ResourceManager of the installed ros2_control: no node, no controller manager, no device.
# The two .in names keep colcon from finding a package in a checkout of this repository.
mkdir /ws/consumer
cp -r "$ROOT/tests/hardware_consumer" /ws/consumer/src
mv /ws/consumer/src/package.xml.in /ws/consumer/src/package.xml
mv /ws/consumer/src/CMakeLists.txt.in /ws/consumer/src/CMakeLists.txt
(
    cd /ws/consumer
    source "$WS/install/setup.bash"
    colcon build --executor sequential --event-handlers console_direct+
    source install/setup.bash
    if [[ "$ROS_DISTRO" == rolling ]]; then
        # The source overlay of the image replaced the setup.bash of ROS. The new one leaves out this folder,
        # where the URDF parser is, which the ResourceManager loads as a plugin.
        export LD_LIBRARY_PATH="/opt/ros/rolling/lib/$(gcc -print-multiarch):${LD_LIBRARY_PATH:-}"
    fi
    timeout --signal=TERM --kill-after=5s 60s install/hw_consumer/lib/hw_consumer/consumer
)

echo '=== Generated C++ node named like its base class: every callback calls the base class ==='
# Without the namespace it would call itself. The base class inherits two of the four
# callbacks from LifecycleNodeInterface, so either name is right.
symbols="$(nm -uDC "$WS/build/lifecycle/liblifecycle_lib.so")"
for callback in on_configure on_activate on_deactivate on_cleanup; do
    if ! grep -qE " U rclcpp_lifecycle::[A-Za-z_:]+::$callback\\(" <<< "$symbols"; then
        printf '%s of the generated node does not call the base class\n' "$callback" >&2
        exit 1
    fi
done

# Preserve the existing Rolling exclusion, without calling it a runtime pass.
# Hardware object and interface package tests still execute on every distro.
test_pkgs=(test_cpp_pkg test_component_pkg lifecycle test_iface_pkg test_hw_pkg)
pytest_extra=()
colcon_pytest_extra=()
python_tests='test_copyright test_flake8 test_node_creation test_pep257'
if [[ "$ROS_DISTRO" == rolling ]]; then
    test_pkgs=(test_iface_pkg test_hw_pkg)
    pytest_extra=(--deselect test/test_test_py_pkg.py::test_node_creation)
    colcon_pytest_extra=(--pytest-args --deselect test/test_copyright_node.py::test_node_creation)
    python_tests='test_copyright test_flake8 test_pep257'
    echo '[EXCLUDED] Rolling rclcpp/rclpy init, node discovery, and QoS runtime gates'
fi
echo '=== CTest / generated C++, interface and hardware object tests ==='
colcon test --executor sequential --event-handlers console_direct+ \
    --packages-select "${test_pkgs[@]}"
colcon test-result --verbose
# test-result also succeeds when a result is missing: every generated gtest has to have run.
python3 "$ROOT/tests/check_generated_gtests.py" "$WS/build" "${test_pkgs[@]}"

source "$WS/install/setup.bash"
echo '=== Commands of the README of a generated interface package ==='
readme_commands="$(grep '^ros2 interface show ' "$WS/src/test_iface_pkg/README.md")"
while read -r command; do
    $command < /dev/null
done <<< "$readme_commands"
echo '=== Generated QoS event example: imports, containers, signatures ==='
# Reads the commented example out of the generated node and executes it. This
# mode calls no rclpy.init(), so it is not covered by the Rolling exclusion.
python3 "$ROOT/tests/check_qos_event_callbacks.py" "$WS/src/test_py_pkg"
echo '=== colcon test runs every test of a generated Python package ==='
colcon test --executor sequential --event-handlers console_direct+ --return-code-on-test-failure \
    --packages-select copyright "${colcon_pytest_extra[@]}"
# Humble's colcon also succeeds when it finds no test.
ran="$(python3 -c 'import sys, xml.etree.ElementTree as ET
print(*sorted(case.get("name") for case in ET.parse(sys.argv[1]).iter("testcase") if not len(case)))' \
    "$WS/build/copyright/pytest.xml")"
if [[ "$ran" != "$python_tests" ]]; then
    printf 'Passed under colcon test: %s (expected %s)\n' "$ran" "$python_tests" >&2
    exit 1
fi
echo '=== Generated Python package tests ==='
(cd "$WS/src/test_py_pkg" && python3 -m pytest test/ -v "${pytest_extra[@]}")
if [[ "$ROS_DISTRO" != rolling ]]; then
    (cd "$WS/src/test_lifecycle_pkg" && python3 -m pytest test/ -v)
    echo '=== Generated QoS event example: real subscription and publisher ==='
    timeout --signal=TERM --kill-after=5s 30s \
        python3 "$ROOT/tests/check_qos_event_callbacks.py" "$WS/src/test_py_pkg" --runtime
    timeout --signal=TERM --kill-after=5s 30s \
        python3 "$ROOT/tests/check_generated_lifecycle.py" test_lifecycle_pkg --plain-package test_py_pkg
    # Runs before the fleet gate so its diagnostics survive a fleet failure.
    echo '=== Generated C++ lifecycle node: repeated SIGINT and one SIGTERM shutdown ==='
    cpp_shutdown_iterations=30
    if [[ "$ROS_DISTRO" == humble ]]; then cpp_shutdown_iterations=100; fi
    timeout --signal=TERM --kill-after=10s 240s \
        python3 "$ROOT/tests/check_generated_cpp_shutdown.py" "$WS/install" \
        --iterations "$cpp_shutdown_iterations"
    echo '=== Installed multi-robot fleet launch, parameters, and isolation ==='
    timeout --signal=TERM --kill-after=10s 300s \
        python3 "$ROOT/tests/check_generated_fleet.py"
    echo '=== Real documented lifecycle examples and publisher cleanup ==='
    timeout --signal=TERM --kill-after=5s 150s \
        python3 "$ROOT/tests/check_lifecycle_reference.py"
fi
cd "$ROOT"
echo '=== Generated launch files and all QoS presets ==='
python3 scripts/launch_validator.py "$WS/src/test_cpp_pkg/launch/"
python3 scripts/launch_validator.py "$WS/src/test_py_pkg/launch/"
python3 scripts/launch_validator.py "$WS/src/test_component_pkg/launch/"
python3 scripts/launch_validator.py "$WS/src/test_lifecycle_pkg/launch/"
for preset in sensor command map diagnostics parameter_events action_feedback safety_heartbeat; do
    python3 scripts/qos_checker.py --preset "$preset"
done

if [[ "$ROS_DISTRO" != rolling ]]; then
    echo '=== Live generated node discovery and process cleanup ==='
    timeout --signal=TERM --kill-after=10s 60s bash tests/smoke_test_nodes.sh
    echo '=== Controlled QoS mismatch, positive control, and repair ==='
    timeout --signal=TERM --kill-after=5s 30s python3 examples/qos_roundtrip.py
fi
printf 'All applicable ROS gates completed for %s; exclusions above are not passes.\n' "$ROS_DISTRO"
