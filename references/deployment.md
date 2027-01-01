# Deployment

## Table of contents

1. Docker multi-stage builds for ROS 2
2. Cross-compilation (aarch64, armhf)
3. Deployment on embedded platforms
4. Fleet management and OTA updates
5. systemd service configuration
6. Environment variable management
7. Security (SROS2)
8. Monitoring and health checks
9. Graceful shutdown
10. Common failures and fixes

---

## 1. Docker multi-stage builds for ROS 2

### Multi-stage Dockerfile pattern

```dockerfile
# ─── Stage 1: Build ──────────────────────────────────────────
FROM ros:jazzy AS builder

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3-colcon-common-extensions \
    python3-rosdep \
    && rm -rf /var/lib/apt/lists/*

# Copy source
WORKDIR /ros2_ws
COPY src/ src/

# Install rosdep dependencies
RUN rosdep update && \
    rosdep install --from-paths src --ignore-src -y

# Build
RUN . /opt/ros/jazzy/setup.sh && \
    colcon build --cmake-args -DCMAKE_BUILD_TYPE=Release \
    --event-handlers console_cohesion+

# ─── Stage 2: Runtime ────────────────────────────────────────
# ros:jazzy is the ros-base image: it still contains build tools (compiler,
# colcon, rosdep). For a smaller image start from ros:jazzy-ros-core, which also
# needs apt-get update, python3-rosdep and `rosdep init` before rosdep can run.
FROM ros:jazzy AS runtime

COPY --from=builder /ros2_ws/install /ros2_ws/install

# Install only the exec dependencies of the workspace packages. A runtime
# library declared only as <build_depend> is not installed: declare it as
# <depend> or <exec_depend> and smoke-test the image.
COPY --from=builder /ros2_ws/src /tmp/src
RUN apt-get update && \
    rosdep update && \
    rosdep install --from-paths /tmp/src --ignore-src -y --dependency-types exec && \
    apt-get install -y --no-install-recommends ros-jazzy-rmw-cyclonedds-cpp && \
    rm -rf /tmp/src /var/lib/apt/lists/*

# Health check run by the OTA script (section 4)
COPY docker/health_check.sh /opt/robot/health_check.sh
RUN chmod +x /opt/robot/health_check.sh

# Entry point
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
CMD ["ros2", "launch", "my_robot_bringup", "robot.launch.py"]
```

### Entrypoint script

```bash
#!/bin/bash
# docker/entrypoint.sh
set -e

# Validate ROS 2 installation exists before sourcing
if [ ! -f /opt/ros/jazzy/setup.bash ]; then
  echo "ERROR: /opt/ros/jazzy/setup.bash not found. Check base image." >&2
  exit 1
fi

# Source ROS 2 and workspace
source /opt/ros/jazzy/setup.bash
source /ros2_ws/install/setup.bash

# Execute the command
exec "$@"
```

### Docker Compose for multi-container robot

The robot-side project is image-only: with no `build:` section a missing image
fails the deployment instead of being built locally, and all three services run
the same tag. `CYCLONEDDS_URI` is read only by Cyclone DDS, so every service
that sets it also selects `rmw_cyclonedds_cpp`; services on one domain use the
same RMW.

```yaml
# /opt/robot/docker-compose.yaml (robot side; the image is built and pushed elsewhere)
services:
  driver:
    image: registry.example.com/my_robot:${IMAGE_TAG:?set IMAGE_TAG}
    command: ros2 launch my_robot_driver driver.launch.py
    network_mode: host  # simplest for DDS discovery; for a bridge network use unicast peers (below)
    devices:
      - /dev/ttyUSB0:/dev/ttyUSB0  # Serial device passthrough
    privileged: false
    volumes:
      - ./config:/config:ro
    environment:
      - ROS_DOMAIN_ID=42
      - RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
      - CYCLONEDDS_URI=file:///config/cyclonedds.xml

  perception:
    image: registry.example.com/my_robot:${IMAGE_TAG:?set IMAGE_TAG}
    command: ros2 launch my_robot_perception perception.launch.py
    network_mode: host
    devices:
      - /dev/video0:/dev/video0  # Camera
    volumes:
      - ./config:/config:ro
    environment:
      - ROS_DOMAIN_ID=42
      - RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
      - CYCLONEDDS_URI=file:///config/cyclonedds.xml

  navigation:
    image: registry.example.com/my_robot:${IMAGE_TAG:?set IMAGE_TAG}
    command: ros2 launch my_robot_navigation navigation.launch.py
    network_mode: host
    volumes:
      - ./maps:/maps:ro
      - ./config:/config:ro
    environment:
      - ROS_DOMAIN_ID=42
      - RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
      - CYCLONEDDS_URI=file:///config/cyclonedds.xml
```

### Docker build optimization

```dockerfile
# Use buildkit cache for apt and rosdep
# syntax=docker/dockerfile:1
RUN --mount=type=cache,target=/var/cache/apt \
    apt-get update && apt-get install -y --no-install-recommends \
    python3-colcon-common-extensions

# Cache colcon build artifacts between builds
RUN --mount=type=cache,target=/ros2_ws/build \
    --mount=type=cache,target=/ros2_ws/log \
    . /opt/ros/jazzy/setup.sh && \
    colcon build --cmake-args -DCMAKE_BUILD_TYPE=Release
```

### Docker networking for DDS

```yaml
# docker-compose.yml — host networking (simplest, recommended for single-machine)
services:
  robot:
    network_mode: host
    # DDS uses host networking directly — no port mapping needed
```

For multi-container on the same host without host networking:

```yaml
services:
  robot_a:
    networks:
      - ros_net
    volumes:
      - ./config:/config:ro
    environment:
      - RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
      - CYCLONEDDS_URI=file:///config/cyclonedds_docker.xml
  robot_b:
    networks:
      - ros_net
    volumes:
      - ./config:/config:ro
    environment:
      - RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
      - CYCLONEDDS_URI=file:///config/cyclonedds_docker.xml

networks:
  ros_net:
    driver: bridge
```

```xml
<!-- cyclonedds_docker.xml — unicast for Docker bridge network -->
<CycloneDDS xmlns="https://cdds.io/config">
  <Domain>
    <General>
      <AllowMulticast>false</AllowMulticast>
    </General>
    <Discovery>
      <Peers>
        <Peer address="robot_a"/>
        <Peer address="robot_b"/>
      </Peers>
    </Discovery>
  </Domain>
</CycloneDDS>
```

For shared memory transport inside Docker:

```bash
# Required for iceoryx/CycloneDDS shared memory
docker run --ipc=host ...
```

## 2. Cross-compilation (aarch64, armhf)

### Using Docker + QEMU (simplest approach)

```bash
# Enable multi-arch builds
docker run --rm --privileged multiarch/qemu-user-static --reset -p yes

# Build for ARM64
docker buildx build \
  --platform linux/arm64 \
  -t my_robot:arm64 \
  --load .
```

### Native cross-compilation with colcon

```bash
# Install cross-compilation toolchain
sudo apt install gcc-aarch64-linux-gnu g++-aarch64-linux-gnu

# Create cross-compilation toolchain file
cat > aarch64_toolchain.cmake << 'EOF'
set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_SYSTEM_PROCESSOR aarch64)
set(CMAKE_C_COMPILER /usr/bin/aarch64-linux-gnu-gcc)
set(CMAKE_CXX_COMPILER /usr/bin/aarch64-linux-gnu-g++)
set(CMAKE_FIND_ROOT_PATH /usr/aarch64-linux-gnu)
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
EOF

# Build with toolchain
colcon build \
  --cmake-args -DCMAKE_TOOLCHAIN_FILE=$(pwd)/aarch64_toolchain.cmake
```

## 3. Deployment on embedded platforms

### NVIDIA Jetson (Orin, Xavier, Nano)

```dockerfile
# Jetson-specific Dockerfile using JetPack base
FROM dustynv/ros:jazzy-pytorch-l4t-r36.4.0 AS runtime

# Jetson-specific: Use CUDA-accelerated libraries
ENV CUDA_HOME=/usr/local/cuda
ENV LD_LIBRARY_PATH=/usr/local/cuda/lib64:$LD_LIBRARY_PATH

# Copy workspace
COPY --from=builder /ros2_ws/install /ros2_ws/install

# Enable GPU access
# Run with: docker run --runtime nvidia --gpus all
```

### Raspberry Pi 4/5

```bash
# Use Ubuntu 24.04 Server (64-bit) for Jazzy
# Install ROS 2 Jazzy (ARM64 packages available)
sudo apt install ros-jazzy-ros-base  # No desktop on headless Pi

# Optimize for limited resources
colcon build --parallel-workers 2 \
  --cmake-args -DCMAKE_BUILD_TYPE=Release

# Reduce DDS overhead (Jazzy+: use ROS_AUTOMATIC_DISCOVERY_RANGE instead of ROS_LOCALHOST_ONLY)
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST  # If single-machine
# 'min' is a requirement: if the kernel grants less, no node starts (see references/communication.md §10)
# CYCLONEDDS_URI takes effect only with RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export CYCLONEDDS_URI='<CycloneDDS><Domain><Internal><SocketReceiveBufferSize min="64kB"/></Internal></Domain></CycloneDDS>'
```

### Resource optimization for embedded

- Use `ros-jazzy-ros-base` (no GUI packages)
- Compile with `-DCMAKE_BUILD_TYPE=Release` (smaller binaries, faster execution)
- Use `component_container` (single process) instead of multiple processes
- Limit discovery scope with `ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST` (Jazzy
  and later); `ROS_LOCALHOST_ONLY=1` applies to Humble only (deprecated in
  Jazzy, removed in Kilted, Lyrical, and Rolling)
- Disable unused DDS features in CycloneDDS config

## 4. Fleet management and OTA updates

### Fleet architecture

```text
                 ┌──────────────────┐
                 │   Fleet Server    │
                 │ (cloud/on-prem)   │
                 └────────┬─────────┘
                          │ HTTPS/MQTT
           ┌──────────────┼──────────────┐
           ▼              ▼              ▼
    ┌──────────┐   ┌──────────┐   ┌──────────┐
    │ Robot 1   │   │ Robot 2   │   │ Robot 3   │
    │ Agent     │   │ Agent     │   │ Agent     │
    └──────────┘   └──────────┘   └──────────┘
```

### Container-based OTA updates

On the fleet server, build and push the runtime image:

```bash
docker build --target runtime -t registry.example.com/my_robot:v2.1.0 .
docker push registry.example.com/my_robot:v2.1.0
```

The health check is copied into the image by the runtime stage. It proves that
the required nodes came up and that data flows; it is not a hardware safety
device.

```bash
#!/bin/bash
# docker/health_check.sh -> /opt/robot/health_check.sh in the image
set -euo pipefail
REQUIRED_NODES=(/robot_state_publisher /base_driver)
REQUIRED_TOPICS=(/odom /scan)
DEADLINE=$((SECONDS + 60))

for node in "${REQUIRED_NODES[@]}"; do
  # grep without -q reads all input, so pipefail never sees SIGPIPE from ros2
  until ros2 node list 2>/dev/null | grep -Fx "${node}" > /dev/null; do
    (( SECONDS < DEADLINE )) || { echo "FAIL: node ${node} never appeared" >&2; exit 1; }
    sleep 2
  done
done

for topic in "${REQUIRED_TOPICS[@]}"; do
  # Data actually flowing, not just an advertised topic
  timeout 10 ros2 topic echo --once "${topic}" > /dev/null 2>&1 \
    || { echo "FAIL: no data on ${topic}" >&2; exit 1; }
done
echo "OK: health check passed"
```

On each robot, run the update from the compose project directory. The previous
known-good tag must already be recorded, or there is nothing to roll back to.
`docker compose exec` does not run the image's ENTRYPOINT, so the check is
started through `/entrypoint.sh` to source the ROS environment.

```bash
#!/bin/bash
# /opt/robot/ota_update.sh NEW_TAG
# Precondition: the robot is stopped in a safe state. Recreating the driver
# container drops the hardware interface.
# Exit status: 0 = NEW_TAG runs, checked and recorded; 1 = OLD_TAG runs again,
# checked; 2 = refused before any container changed, or the rollback failed.
# The recorded tag is allowed too: it is deployed and checked again, for example after 2.
set -euo pipefail
IMAGE=registry.example.com/my_robot
SERVICES=(driver perception navigation)

refuse() { echo "ERROR: $1; no container was changed" >&2; exit 2; }

[ $# -eq 1 ] || refuse "usage: ota_update.sh NEW_TAG"
NEW_TAG="$1"
cd /opt/robot || refuse "no compose project directory"
OLD_TAG=$(cat current_tag) && [ -n "$OLD_TAG" ] || refuse "no known-good tag in current_tag"

# The tag has its own file, read after .env, so the other settings in .env stay.
# An IMAGE_TAG in the environment would win over both files.
unset IMAGE_TAG
export COMPOSE_ENV_FILES=image.env
[ ! -f .env ] || COMPOSE_ENV_FILES=.env,image.env

# Replace a file as a whole: a failed write leaves the old content in place.
write_file() { printf '%s\n' "$2" > "$1.new" && mv -fT "$1.new" "$1"; }

# Every service runs the image that the tag names on this robot and has not restarted
# since. Docker reports Running=true also between the restarts of a crash loop.
runs_tag() {
  local want service container
  want=$(docker image inspect -f '{{.Id}}' "${IMAGE}:$1") || return 1
  for service in "${SERVICES[@]}"; do
    container=$(docker compose ps -q "$service") || return 1
    [ "$(docker container inspect -f '{{.State.Status}} {{.RestartCount}} {{.Image}}' "$container")" \
      = "running 0 ${want}" ] || return 1
  done
}

# Bash ignores set -e in a function called from `if`, so && joins every step.
# current_tag changes last, after the running stack was checked.
switch_to() {
  write_file image.env "IMAGE_TAG=$1" &&
    docker compose up -d --force-recreate "${SERVICES[@]}" &&
    docker compose exec -T driver /entrypoint.sh /opt/robot/health_check.sh &&
    runs_tag "$1" &&
    write_file current_tag "$1"
}

# 1. Pull, then pre-flight: the image starts and resolves the bringup package.
#    This does not show that the driver works on the robot.
docker image inspect "${IMAGE}:${OLD_TAG}" > /dev/null || refuse "the image of ${OLD_TAG} is missing"
docker pull "${IMAGE}:${NEW_TAG}" || refuse "cannot pull ${NEW_TAG}"
timeout 60 docker run --rm "${IMAGE}:${NEW_TAG}" ros2 pkg prefix my_robot_bringup > /dev/null \
  || refuse "pre-flight of ${NEW_TAG} failed"

# 2. Deploy all services together and check the running stack; if that fails,
#    do the same with the old tag.
if switch_to "$NEW_TAG"; then
  echo "OTA update to ${NEW_TAG} successful."
  exit 0
fi
echo "WARN: update to ${NEW_TAG} failed; rolling back to ${OLD_TAG}" >&2
if switch_to "$OLD_TAG"; then
  echo "WARN: rolled back to ${OLD_TAG}" >&2
  exit 1
fi
echo "ERROR: rollback to ${OLD_TAG} failed; keep the robot in safe mode and alert" >&2
exit 2
```

`COMPOSE_ENV_FILES` needs Docker Compose 2.23 or later. Set it the same way, with
`IMAGE_TAG` unset, for every other `docker compose` command (`up`, `ps`, `logs`),
and keep `IMAGE_TAG` out of `.env`: a command without `image.env` then stops with
an error instead of selecting an old tag.

### Version management

```yaml
# robot_manifest.yaml — deployed to each robot
robot_id: robot_001
fleet: warehouse_a
software_version: 2.1.0
ros_distro: jazzy
hardware_revision: rev_c
packages:
  my_robot_driver: 2.1.0
  my_robot_navigation: 2.0.3
  my_robot_perception: 2.1.0
```

## 5. systemd service configuration

### ROS 2 systemd service

```ini
# /etc/systemd/system/ros2-robot.service
[Unit]
Description=ROS 2 Robot Stack
After=network-online.target
Wants=network-online.target
# Stop restarting after 3 starts in 60 s
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=exec
User=robot
Group=robot

# Environment
Environment="ROS_DOMAIN_ID=42"
Environment="RMW_IMPLEMENTATION=rmw_cyclonedds_cpp"
Environment="CYCLONEDDS_URI=file:///opt/robot/config/cyclonedds.xml"

# Source ROS and launch
ExecStart=/bin/bash -c '\
  source /opt/ros/jazzy/setup.bash && \
  source /opt/robot/install/setup.bash && \
  ros2 launch my_robot_bringup robot.launch.py'

# Restart policy
Restart=on-failure
RestartSec=5

# Resource limits
LimitRTPRIO=99
LimitMEMLOCK=infinity

# Logging
StandardOutput=journal
StandardError=journal
SyslogIdentifier=ros2-robot

[Install]
WantedBy=multi-user.target
```

### Managing the service

```bash
# Enable and start
sudo systemctl enable ros2-robot
sudo systemctl start ros2-robot

# Check status
sudo systemctl status ros2-robot

# View logs
sudo journalctl -u ros2-robot -f

# Restart after update
sudo systemctl restart ros2-robot
```

### Readiness and watchdog

`Type=` says when systemd counts the unit as started, and the main process is the one
that `ExecStart=` started:

- `Type=exec`: started as soon as the binary runs. For the unit above that is `/bin/bash`:
  it says nothing about any node.
- `Type=notify`: started when `READY=1` arrives. Without it the start fails after
  `TimeoutStartSec=`.

With `Type=notify` or `WatchdogSec=`, systemd by default takes notifications from the main
process only (`NotifyAccess=main`). Choose by what the main process is:

| Main process | Unit |
|---|---|
| `ros2 launch`, `ros2 run` or a script: the nodes are its children | `Type=exec`, no `WatchdogSec=`. systemd ignores a notification from a node, although `sd_notify()` reports success, so the start times out or a healthy robot is killed. Check the nodes from outside: boot check and heartbeats (`references/system-bringup.md` §4, §5) |
| One node executable | `Type=notify` and `WatchdogSec=`, as below. For several nodes, one unit each |
| A supervisor of your own that starts the nodes | `Type=notify`. It sends `READY=1` when every required node is ready, and `WATCHDOG=1` only while every one of them is fresh |

`NotifyAccess=all` is not a general fix: any process of the unit can then report for all of
them, and one live node hides a dead one.

```ini
# /etc/systemd/system/ros2-driver.service: one node, supervised directly
[Unit]
Description=Motor driver node
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=notify
NotifyAccess=main
TimeoutStartSec=30
WatchdogSec=2
User=robot
# exec: the node replaces the shell, so it is the main process
ExecStart=/bin/bash -c '\
  source /opt/ros/jazzy/setup.bash && \
  source /opt/robot/install/setup.bash && \
  exec /opt/robot/install/my_robot_driver/lib/my_robot_driver/driver_node'
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```cpp
// include/my_robot_driver/heartbeat.hpp
#pragma once

#include <chrono>
#include <cstdint>

#include <systemd/sd-daemon.h>  // package libsystemd-dev, link with libsystemd

class Heartbeat
{
public:
  Heartbeat()
  {
    // Not above 0 unless systemd expects the heartbeat from exactly this process
    uint64_t timeout_us = 0;
    if (sd_watchdog_enabled(0, &timeout_us) > 0) {
      interval_ = std::chrono::microseconds(timeout_us / 2);
    }
  }

  // Call it at the end of the driver's own cycle, not from a timer of its own:
  // a cycle that hangs then ends the heartbeat.
  void beat()
  {
    const auto now = std::chrono::steady_clock::now();
    if (interval_.count() > 0 && now - last_ >= interval_) {
      sd_notify(0, "WATCHDOG=1");
      last_ = now;
    }
  }

private:
  std::chrono::microseconds interval_{0};
  std::chrono::steady_clock::time_point last_{};
};
```

```cpp
// src/driver_main.cpp
#include <chrono>
#include <csignal>
#include <memory>

#include <lifecycle_msgs/msg/state.hpp>
#include <rclcpp/rclcpp.hpp>
#include <systemd/sd-daemon.h>
#include "my_robot_driver/driver_node.hpp"  // section 9

volatile std::sig_atomic_t stop_signal = 0;
void on_stop_signal(int) { stop_signal = 1; }

int main(int argc, char ** argv)
{
  // rclcpp's own handler would shut the context down first, and then no transition
  // can start: on_shutdown() would not run and the motor would get no stop request.
  rclcpp::init(argc, argv, rclcpp::InitOptions(), rclcpp::SignalHandlerOptions::None);
  std::signal(SIGINT, on_stop_signal);
  std::signal(SIGTERM, on_stop_signal);

  auto node = std::make_shared<DriverNode>();
  if (node->configure().id() != lifecycle_msgs::msg::State::PRIMARY_STATE_INACTIVE) {
    rclcpp::shutdown();
    return 1;  // no READY=1: the start failed, Restart= and the start limit apply
  }
  // Ready means: the device answers and the outputs are off. Somebody else activates.
  sd_notify(0, "READY=1");

  rclcpp::executors::SingleThreadedExecutor executor;
  executor.add_node(node->get_node_base_interface());
  while (stop_signal == 0 && rclcpp::ok()) {
    executor.spin_once(std::chrono::milliseconds(100));
  }

  node->shutdown();  // works from ACTIVE too, without on_deactivate()
  rclcpp::shutdown();
  return node->stop_confirmed() ? 0 : 1;
}
```

- **Start.** The watchdog runs from `READY=1` on, not during the start. Do not send
  `READY=1` from `on_activate()` if whatever activates the node waits for this unit.
- **Deactivation.** The cycle, and with it the heartbeat, runs in every lifecycle state. A
  heartbeat that starts in `on_activate()` and ends in `on_deactivate()` gets a healthy,
  inactive node killed.
- **Watchdog kill.** systemd sends SIGABRT, and no lifecycle callback runs. Only a timeout in
  the motor controller stops the motor then.
- **Restart.** The new process configures the device and stays inactive. Do not let anything
  activate it again automatically after a fault.
- **Scope.** The heartbeat shows that this cycle runs. It does not show that the motor
  moves correctly or that other nodes work.

## 6. Environment variable management

### Essential ROS 2 environment variables

| Variable | Purpose | Default |
|---|---|---|
| `ROS_DOMAIN_ID` | DDS domain isolation | 0 |
| `RMW_IMPLEMENTATION` | DDS middleware selection | `rmw_fastrtps_cpp` (Humble, Jazzy, Lyrical, Rolling; also Kilted, end of life) |
| `CYCLONEDDS_URI` | CycloneDDS configuration file | None |
| `ROS_LOCALHOST_ONLY` | Restrict to localhost (Humble; deprecated in Jazzy; removed in Kilted, Lyrical, Rolling) | 0 (disabled) |
| `ROS_LOG_DIR` | Log file directory | `~/.ros/log` |
| `RCUTILS_COLORIZED_OUTPUT` | Colorized console output (`1` force on, `0` force off) | unset: auto — color only when the log stream (stderr by default) is a terminal |
| `RCUTILS_CONSOLE_OUTPUT_FORMAT` | Log format string | `[{severity}] [{time}] [{name}]: {message}` |

### Per-robot configuration

```bash
# /opt/robot/env.sh — robot-specific environment
export ROBOT_ID="robot_001"
export ROS_DOMAIN_ID=42
export ROBOT_TYPE="diff_drive"
export SERIAL_PORT="/dev/ttyUSB0"
```

### Discovery range control (Jazzy+; not in Humble)

`ROS_AUTOMATIC_DISCOVERY_RANGE` and `ROS_STATIC_PEERS` arrived in Iron, so
Jazzy is the first LTS that has them and Humble does not. They replace
`ROS_LOCALHOST_ONLY` for the DDS-based RMWs:

```bash
# Discover only nodes on this machine (replaces ROS_LOCALHOST_ONLY=1)
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST

# Discover any node reachable via multicast (the default when unset)
export ROS_AUTOMATIC_DISCOVERY_RANGE=SUBNET

# Discover no other node, not even on this machine; ROS_STATIC_PEERS is ignored too
export ROS_AUTOMATIC_DISCOVERY_RANGE=OFF

# Leave discovery to the middleware's own configuration (for example an XML profile)
export ROS_AUTOMATIC_DISCOVERY_RANGE=SYSTEM_DEFAULT
```

**`ROS_LOCALHOST_ONLY` by release:** Humble — the only localhost switch.
Jazzy — deprecated but still honored, and when set to `1` it overrides
`ROS_AUTOMATIC_DISCOVERY_RANGE`. Kilted, Lyrical, Rolling — removed; setting it
has no effect. `rmw_zenoh_cpp` reads none of these variables; configure it
through its Zenoh configuration (`references/communication.md`).

### ROS 2 Daemon behavior

The ROS 2 daemon (`ros2 daemon`) caches discovery information to speed up CLI tools (`ros2 topic list`, `ros2 node list`). It can become stale:

```bash
# If ros2 CLI shows stale/missing topics:
ros2 daemon stop
ros2 daemon start

# Check daemon status
ros2 daemon status
```

The daemon runs as a background process, one per domain: it listens on port 11511 + `ROS_DOMAIN_ID`, so a shell with a different domain ID talks to a different daemon (started on first use). It connects to the middleware independently of your nodes. If you change `RMW_IMPLEMENTATION` or the discovery variables after the daemon for that domain started, CLI commands that use it show data from the old configuration until it is restarted. Verbs that accept `--no-daemon` can bypass it.

## 7. Security (SROS2)

For production deployments, enable DDS security via SROS2. It configures
DDS:Auth:PKI-DH participant authentication, DDS access control, and message
protection. See `references/security.md` for enclave boundaries, keystore setup,
governance/permissions authoring, certificate management, supply chain hardening,
and target-path performance measurement.

Initialization smoke test in an isolated, non-actuating environment:

```bash
ros2 security create_keystore ~/sros2_keystore
ros2 security create_enclave ~/sros2_keystore /my_robot/driver
export ROS_SECURITY_KEYSTORE=~/sros2_keystore
export ROS_SECURITY_ENABLE=true
export ROS_SECURITY_STRATEGY=Enforce
```

The default enclave has broad permissions. Replace them with the intended policy
and test both allowed and denied operations before treating this as an
authorization test. `Permissive` may fall back to unsecured operation when
security initialization fails; it is not an access-control test mode.

## 8. Monitoring and health checks

### Health check endpoint pattern

This is an illustrative node pattern, not a standalone tested program.
The example below uses concrete message types and defines the timestamp update
path.

```python
from rclpy.clock import Clock, ClockType
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import JointState, LaserScan
from std_srvs.srv import Trigger

class HealthMonitor(Node):
    def __init__(self):
        super().__init__('health_monitor')
        # Receipt age is measured on the steady clock: ROS time stops or jumps
        # with /clock (use_sim_time) and would hide a silent topic.
        self.steady = Clock(clock_type=ClockType.STEADY_TIME)
        self.srv = self.create_service(
            Trigger, 'health_check', self.health_callback)
        self.monitored_topics = {
            '/joint_states': {'timeout': 1.0, 'last_seen': None},
            '/scan': {'timeout': 2.0, 'last_seen': None},
        }
        self.topic_subscriptions = [
            self.create_subscription(
                JointState, '/joint_states',
                lambda _: self._update('/joint_states'), 10),
            # Sensor drivers usually publish BEST_EFFORT; with a DDS-based
            # RMW a RELIABLE subscription would never match them.
            self.create_subscription(
                LaserScan, '/scan',
                lambda _: self._update('/scan'), qos_profile_sensor_data),
        ]

    def _update(self, topic):
        self.monitored_topics[topic]['last_seen'] = self.steady.now()

    def health_callback(self, request, response):
        now = self.steady.now()
        unhealthy = []
        for topic, info in self.monitored_topics.items():
            if info['last_seen'] is None:
                unhealthy.append(f'{topic}: never received')
            elif (now - info['last_seen']).nanoseconds / 1e9 > info['timeout']:
                unhealthy.append(f'{topic}: timeout')

        response.success = len(unhealthy) == 0
        response.message = 'OK' if response.success else '; '.join(unhealthy)
        return response
```

This check measures receipt age on the steady clock only. Check data freshness
(`header.stamp`) separately against the same time source as the producer. The answer
describes the moment of the request: a topic that was silent and came back between
two requests reads as OK. It is a status report, not a permission to move.

### Prometheus metrics (for fleet dashboards)

```python
# Expose ROS 2 metrics to Prometheus
from prometheus_client import start_http_server, Gauge, Counter

msg_rate = Gauge('ros2_topic_rate_hz', 'Topic message rate', ['topic'])
control_latency = Gauge('ros2_control_latency_us', 'Control loop latency')
error_count = Counter('ros2_errors_total', 'Total error count', ['node', 'type'])

# Start metrics server on port 9090
start_http_server(9090)
```

## 9. Graceful shutdown

### The problem

When systemd restarts a ROS 2 service (`systemctl restart ros2-robot`), it sends
`SIGTERM` and waits `TimeoutStopSec` (default 90s) before `SIGKILL`. With its default
signal handler, rclcpp only shuts the context down and `spin()` returns: no lifecycle
callback runs, and a transition started after that fails before its callback. A driver has to
run its stop itself while the context is valid, as `main()` in section 5 does. After
`SIGKILL` nothing runs, and motors, grippers and sensors stay as they are.

### systemd configuration

```ini
[Service]
# Give ROS 15 s to shut down gracefully
TimeoutStopSec=15
# The signal of Ctrl-C, for ros2 launch and the nodes
KillSignal=SIGINT
# Force-kill after TimeoutStopSec if still alive
SendSIGKILL=yes
```

### Signal handling in launch files

```python
import signal
from launch import LaunchDescription
from launch.actions import RegisterEventHandler, Shutdown
from launch.event_handlers import OnProcessExit

def generate_launch_description():
    # Ensure all nodes shut down when the main process exits
    return LaunchDescription([
        # ... your nodes ...,
        RegisterEventHandler(
            OnProcessExit(
                target_action=driver_node,
                on_exit=[Shutdown(reason='Driver exited')],
            )
        ),
    ])
```

### Hardware safety on shutdown

These lifecycle transitions are the same on Humble, Jazzy, Kilted, Lyrical and Rolling:

| Event | What happens |
|---|---|
| `on_deactivate()` returns FAILURE | The node is ACTIVE again |
| `on_deactivate()` returns ERROR | `on_error()` runs |
| Shutdown from ACTIVE | `on_shutdown()` runs, without `on_deactivate()` |
| `on_error()` returns SUCCESS | UNCONFIGURED |
| `on_error()` returns FAILURE or ERROR | FINALIZED: only a new process helps |

So every path needs the same stop, and the return value alone does not keep the outputs off.
The driver keeps them off itself:

1. Forbid new outputs and drop the old command, **before** the stop request is sent.
2. Send the stop request and wait for the acknowledgement with a bounded timeout. A fixed
   sleep is not an acknowledgement.
3. A failed acknowledgement or a closed port means **not confirmed**, never success. The only
   exception is a port that was closed after a confirmed stop.
4. After an unconfirmed stop, keep a fault that no lifecycle transition clears.
5. Do the same stop for a command that is not finite and when the command source falls
   silent. Otherwise the cycle repeats the last velocity without end.

An acknowledgement says that the device accepted the request. It does not say that the
actuator stands still: that takes a measurement or a look at the robot. If the stop is not
confirmed, only a watchdog in the device or an independent stop path helps. If your device
cannot acknowledge, every stop is unconfirmed.

The example is for a device that takes a velocity and holds the last one. It is compiled
against the headers of each distribution and exercised with a test double of the device and
of the lifecycle; it has not run on ROS or on hardware. For ros2_control, use the class in
`references/hardware-interface.md` §2.

```cpp
// include/my_robot_driver/driver_node.hpp
#pragma once

#include <chrono>
#include <cmath>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_lifecycle/lifecycle_node.hpp>
#include "my_robot_driver/heartbeat.hpp"  // section 5
// Your device library. Contract: no call throws, each has a bounded timeout, and
// false also stands for a closed port, a lost link and a wrong answer.
#include "my_robot_driver/velocity_protocol.hpp"

class DriverNode : public rclcpp_lifecycle::LifecycleNode
{
public:
  using CallbackReturn =
    rclcpp_lifecycle::node_interfaces::LifecycleNodeInterface::CallbackReturn;

  DriverNode() : LifecycleNode("driver")
  {
    // Runs in every lifecycle state. Cycle, commands and lifecycle callbacks share the
    // default callback group and never overlap; otherwise guard them with one mutex.
    cycle_ = create_wall_timer(std::chrono::milliseconds(20), [this]() { control_cycle(); });
  }

  CallbackReturn on_configure(const rclcpp_lifecycle::State &) override
  {
    // A new process does not know what the device is doing: stop it first
    if (serial_.open() && stop_device()) {
      return CallbackReturn::SUCCESS;
    }
    serial_.close();
    return CallbackReturn::FAILURE;
  }

  CallbackReturn on_activate(const rclcpp_lifecycle::State &) override
  {
    if (fault_ || !serial_.is_open()) {
      RCLCPP_ERROR(get_logger(), "Not activating: fault not reset or port closed");
      return CallbackReturn::FAILURE;  // stays INACTIVE
    }
    stop_confirmed_ = false;  // from here on the device can get commands
    outputs_allowed_ = true;
    return CallbackReturn::SUCCESS;
  }

  CallbackReturn on_deactivate(const rclcpp_lifecycle::State &) override
  {
    // Not FAILURE: that would go back to ACTIVE. on_error() tries once more and closes.
    return stop_device() ? CallbackReturn::SUCCESS : CallbackReturn::ERROR;
  }
  CallbackReturn on_cleanup(const rclcpp_lifecycle::State &) override { return release(); }
  CallbackReturn on_shutdown(const rclcpp_lifecycle::State &) override { return release(); }
  CallbackReturn on_error(const rclcpp_lifecycle::State &) override { return release(); }

  // Call it from your subscription, after checking the age of the message
  void set_command(double velocity)
  {
    if (!outputs_allowed_) {
      return;
    }
    if (!std::isfinite(velocity)) {  // -ffast-math can remove this check
      RCLCPP_ERROR(get_logger(), "Command is not finite: stopping");
      stop_device();
      return;
    }
    command_ = velocity;
    silent_cycles_ = 0;
  }

  // The only way to clear the fault: a separate request of the operator, or of the
  // supervisor that owns this decision, after the checks below. It allows no output;
  // that takes a new activation.
  bool reset_fault(bool standstill_checked)
  {
    if (!standstill_checked || !serial_.is_open() || !stop_device()) {
      return false;
    }
    fault_ = false;
    return true;
  }

  // The device acknowledged the last stop request, and no command was allowed since
  bool stop_confirmed() const { return stop_confirmed_; }

private:
  // 200 ms at the 20 ms cycle: more than the period of your command source, and short
  // enough for the distance the robot may still travel.
  static constexpr int kMaxSilentCycles = 10;

  void control_cycle()
  {
    if (fault_ && !stop_confirmed_ && serial_.is_open()) {
      stop_device();  // ask in every cycle until the device answers
    }
    // A source that ended with 0 may fall silent
    if (outputs_allowed_ && command_ != 0.0 && ++silent_cycles_ > kMaxSilentCycles) {
      RCLCPP_ERROR(get_logger(), "No new command: stopping");
      stop_device();
    }
    if (outputs_allowed_ && !send_velocity(serial_, command_)) {
      fault_ = true;
      stop_device();  // the node can still be ACTIVE; the outputs stay off
    }
    heartbeat_.beat();
  }

  // Every path that ends motion comes through here. True: the device acknowledged a stop
  // and has got no command since.
  bool stop_device()
  {
    outputs_allowed_ = false;  // first, so that no command follows the stop request
    command_ = 0.0;
    if (serial_.is_open()) {
      stop_confirmed_ =
        send_zero_velocity_and_wait_for_ack(serial_, std::chrono::milliseconds(100));
    }
    if (!stop_confirmed_) {
      fault_ = true;
      RCLCPP_ERROR(get_logger(), "Stop not confirmed: the actuator may still move");
    }
    return stop_confirmed_;
  }

  CallbackReturn release()
  {
    const bool stopped = stop_device();
    serial_.close();
    return stopped ? CallbackReturn::SUCCESS : CallbackReturn::ERROR;
  }

  SerialPort serial_;
  Heartbeat heartbeat_;
  rclcpp::TimerBase::SharedPtr cycle_;
  double command_{0.0};
  int silent_cycles_{0};  // cycles since the last command
  bool outputs_allowed_{false};
  bool stop_confirmed_{false};  // nobody has asked the device yet
  bool fault_{false};
};
```

**After a bad or missing command** the node is still ACTIVE, but its outputs are off and later
commands are ignored. Find out why the source failed, then deactivate and activate again.
These checks limit neither speed nor acceleration.

**Recovery.** Before `reset_fault(true)`, an independent motion inhibit is on, the cause is
removed, somebody has checked at the robot that it stands still, and the sources of old
commands are stopped (the list in `references/hardware-interface.md` §10). From UNCONFIGURED,
configure first; then reset, then activate. The fault lives in this process and a restart
clears it, so the same checks come before the first activation after a restart. The heartbeat
goes on during a fault: a restart loses the fault, and its own stop request can fail too.

**Anti-pattern:** Not sending a safe command in `on_deactivate`. If the last `write()`
command was `velocity=1.0` and the node shuts down, the motor may continue at that
velocity until hardware watchdog times out (if one exists).

## 10. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| DDS discovery fails in Docker | Network mode not `host` | Use `network_mode: host` or configure DDS peers manually |
| Serial device not accessible in container | Device not passed through | Add `devices: [/dev/ttyUSB0:/dev/ttyUSB0]` in docker-compose |
| Container image too large (>5 GB) | Including build tools in runtime | Use multi-stage build, copy only `install/` to runtime stage |
| systemd service fails to start | ROS 2 environment not sourced | Source setup.bash in ExecStart script |
| Unit with `Type=notify` or `WatchdogSec=` is killed although the nodes run | The notifications come from a child of `ros2 launch`, or stop when the node is deactivated | Run the node as the main process, or drop both settings; send the heartbeat in every lifecycle state (section 5) |
| OTA update breaks robot | No rollback mechanism | Use versioned Docker images, keep previous version on disk |
| Cross-compiled binary crashes on target | Mismatched libraries | Build in Docker with matching target rootfs |
| DDS traffic not encrypted | SROS2 not enabled | Set `ROS_SECURITY_ENABLE=true`, configure keystore |
| Robot disconnects from fleet server | WiFi/network instability | Implement reconnection logic, queue commands locally |
