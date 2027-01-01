# Real-Time Constraints

## Table of contents

1. Why real-time matters in robotics
2. PREEMPT_RT kernel setup
3. Thread priority and scheduling
4. Memory allocation strategies
5. Callback group strategies for RT paths
6. Avoiding priority inversion
7. DDS tuning for real-time
8. ros2_control real-time considerations
9. Measuring jitter and latency
10. Hardware-level RT pitfalls (CPU freq, clock sources, NUMA, IRQ affinity)
11. Common failures and fixes

---

## 1. Why real-time matters in robotics

Real-time does not mean "fast" — it means **deterministic**. A control loop
that runs at 1 kHz with ±50 µs jitter is real-time. A loop that runs at 10
kHz but occasionally stalls for 5 ms is not.

**Where real-time matters:**

- Motor control loops (100–1000 Hz, <100 µs jitter)
- Force/torque feedback (500+ Hz, <50 µs jitter)
- Safety-critical monitoring (e.g., collision detection)
- High-frequency sensor fusion (IMU at 1 kHz)

**Where real-time does NOT matter:**

- Navigation planning (runs at 1–10 Hz, tolerates 50 ms delay)
- Perception pipelines (30 Hz, tolerates 100 ms delay)
- Telemetry and logging
- Parameter configuration

**Rule:** Only apply real-time techniques to the critical path. Over-constraining
the entire system adds complexity without benefit.

## 2. PREEMPT_RT kernel setup

### Installing the RT kernel

```bash
# Ubuntu 22.04 (Humble) / 24.04 (Jazzy)
sudo apt install linux-image-rt-generic
# On Ubuntu Pro, use `sudo pro enable realtime-kernel` instead.

# Verify RT kernel is running
uname -a  # Should show "PREEMPT_RT" in kernel version

# Check RT capabilities
cat /sys/kernel/realtime  # Should print "1"
```

### System configuration for RT

```bash
# /etc/security/limits.d/99-realtime.conf
# Allow the robotics user to set RT priorities and lock memory
@realtime   soft    rtprio     99
@realtime   soft    memlock    unlimited
@realtime   hard    rtprio     99
@realtime   hard    memlock    unlimited

# Add user to the realtime group
sudo groupadd -f realtime
sudo usermod -aG realtime $USER
```

### CPU isolation (dedicated cores for RT)

```bash
# x86/amd64 (GRUB bootloader):
# /etc/default/grub — isolate CPUs 2 and 3 for RT
GRUB_CMDLINE_LINUX="isolcpus=2,3 nohz_full=2,3 rcu_nocbs=2,3"
sudo update-grub && sudo reboot

# NVIDIA Jetson (U-Boot/extlinux):
# Edit /boot/extlinux/extlinux.conf, add to APPEND line:
# isolcpus=2,3 nohz_full=2,3 rcu_nocbs=2,3

# Raspberry Pi (config.txt + cmdline.txt):
# Edit /boot/firmware/cmdline.txt, append:
# isolcpus=2,3 nohz_full=2,3 rcu_nocbs=2,3

# Verify isolation (all platforms)
cat /sys/devices/system/cpu/isolated  # Should show "2-3"
```

## 3. Thread priority and scheduling

### Setting RT scheduling in C++

```cpp
#include <pthread.h>
#include <sched.h>
#include <string>
#include <system_error>

// For the calling thread. Throws when the kernel refuses: a thread that goes on
// without its priority is not real-time. The usual reason is a missing rtprio
// limit (section 2).
void set_thread_rt_priority(int priority)
{
  sched_param param{};
  param.sched_priority = priority;  // 1 (lowest) to 99 (highest)
  const int error = pthread_setschedparam(pthread_self(), SCHED_FIFO, &param);
  if (error != 0) {
    throw std::system_error(
      error, std::generic_category(), "SCHED_FIFO priority " + std::to_string(priority));
  }
}
```

### Priority assignment guidelines

| Component | Priority (SCHED_FIFO) | Rationale |
|---|---|---|
| Safety monitor | 90 | Must never be preempted by control |
| Hardware read/write | 80 | Sensor data and actuator commands |
| Control loop | 70 | Main control computation |
| Sensor fusion | 50 | Pre-processing for control |
| DDS communication | 40 | Network I/O |
| Logging | 10 | Non-critical, runs when idle |

**Never use priority 99** — it can starve kernel threads and watchdogs.

### CPU affinity

```cpp
#include <pthread.h>
#include <string>
#include <system_error>

// For the calling thread. Throws when the CPU does not exist or is not allowed
// for this process (cpuset of a container or of a service).
void pin_thread_to_cpu(int cpu_id)
{
  cpu_set_t cpuset;
  CPU_ZERO(&cpuset);
  CPU_SET(cpu_id, &cpuset);
  const int error = pthread_setaffinity_np(pthread_self(), sizeof(cpu_set_t), &cpuset);
  if (error != 0) {
    throw std::system_error(
      error, std::generic_category(), "affinity to CPU " + std::to_string(cpu_id));
  }
}
```

The control thread calls both before its loop, for example `pin_thread_to_cpu(2)` for
an isolated CPU and `set_thread_rt_priority(70)`; section 5 shows it in an executor.

## 4. Memory allocation strategies

### The problem

Dynamic memory allocation (`new`, `malloc`, `std::vector::push_back`) can
trigger page faults and kernel calls with unbounded latency. In a 1 kHz
control loop, a single 100 µs allocation spike breaks determinism.

### Pre-allocation pattern

```cpp
#include <memory>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <trajectory_msgs/msg/joint_trajectory_point.hpp>

class RTController : public rclcpp::Node
{
public:
  RTController() : Node("rt_controller")
  {
    // Pre-allocate everything in the constructor (non-RT context)
    joint_positions_.resize(NUM_JOINTS, 0.0);
    joint_velocities_.resize(NUM_JOINTS, 0.0);
    joint_commands_.resize(NUM_JOINTS, 0.0);

    // Pre-allocate message
    cmd_msg_ = std::make_unique<trajectory_msgs::msg::JointTrajectoryPoint>();
    cmd_msg_->positions.resize(NUM_JOINTS);
    cmd_msg_->velocities.resize(NUM_JOINTS);
  }

private:
  static constexpr size_t NUM_JOINTS = 6;
  std::vector<double> joint_positions_;
  std::vector<double> joint_velocities_;
  std::vector<double> joint_commands_;
  std::unique_ptr<trajectory_msgs::msg::JointTrajectoryPoint> cmd_msg_;
};
```

### Locking the memory of the process

`mlockall()` and `munlockall()` act on the whole process, not on one node.
`main()`, or one object that lives as long as the process, owns this decision:

```cpp
#include <cerrno>
#include <iostream>
#include <system_error>

#include <sys/mman.h>
#include <sys/resource.h>

// Call once, from main(). There is no counterpart to call: the kernel releases
// the locks when the process ends.
void lock_process_memory()
{
  rlimit limit{};
  if (getrlimit(RLIMIT_MEMLOCK, &limit) == 0 && limit.rlim_cur != RLIM_INFINITY) {
    std::cerr << "RLIMIT_MEMLOCK is " << limit.rlim_cur << " bytes. Without CAP_IPC_LOCK, "
      "mlockall() or a later allocation can fail (section 2)" << std::endl;
  }
  if (mlockall(MCL_CURRENT | MCL_FUTURE) != 0) {
    throw std::system_error(errno, std::generic_category(), "mlockall");
  }
}
```

- **Never call `munlockall()` in a node or a component.** It also releases what the
  other nodes of the container, a driver or a library locked with `mlock()`. A flag
  "my `mlockall()` succeeded" does not help: the locks of the others go just the same.
- **A failed lock means no real-time guarantee.** Any access to a page that is not in
  memory can then stop the control loop. Do not start the control loop, or say
  clearly that this run is not real-time.
- **`MCL_FUTURE` with a limit moves the failure to later.** `mlockall()` succeeds
  while the process is below the limit, and an allocation or a new thread fails when
  it goes over it. Set `memlock` to `unlimited` (`LimitMEMLOCK=infinity` in a systemd
  unit).
- A composable node runs in the process of its container, so the container has to do
  this. `component_container` does not lock memory: write a small container
  `main()` that calls `lock_process_memory()` first.

### Sharing data between RT and non-RT threads

Three properties get confused here. **Try-lock**: the RT side never waits; if the
lock is busy it skips or reuses the previous value. **Lock-free**: no thread can
block the others' progress (no mutex at all). **Wait-free**: every operation
finishes in a bounded number of steps. The realtime_tools primitives below are
try-lock on the RT side, not lock-free.

A hand-rolled "write the payload, then set an atomic flag" exchange is a data race
for any payload type, trivially copyable or not: the non-RT writer can overwrite
the payload while the RT thread is copying it, and the RT thread then reads a mix
of old and new values. Use the realtime_tools primitives, or `std::atomic<T>` only
where `std::atomic<T>::is_always_lock_free` holds (section 6).

### realtime_tools library (ros2_control) — recommended

**`RealtimeBuffer`** keeps two copies of `T` behind a `std::mutex`. `readFromRT()`
only *tries* the lock: when the non-RT side holds it, the RT thread gets the
previous value instead of waiting. `writeFromNonRT()` takes the lock. It is
non-blocking on the RT side, not lock-free. realtime_tools 5.x (Lyrical, Rolling)
deprecates `RealtimeBuffer` (the header emits a `#warning` and points to the
realtime_tools guidelines); `RealtimeThreadSafeBox` (realtime_tools 3.x and later)
offers non-blocking `try_set()` / `try_get()` instead.

```cpp
// realtime_tools 2.x-4.x (Humble, Jazzy, Kilted)
#include <realtime_tools/realtime_buffer.hpp>

realtime_tools::RealtimeBuffer<geometry_msgs::msg::Twist> cmd_buf;
// Non-RT thread writes (takes the mutex):
cmd_buf.writeFromNonRT(twist_msg);
// RT thread reads (try-lock; the previous value if the writer holds the lock):
auto cmd = *cmd_buf.readFromRT();
```

**`RealtimePublisher`** publishes from its own non-RT thread. The API depends on
the realtime_tools major version:

```cpp
// realtime_tools 2.x (Humble) and 3.x (Jazzy): fill the public msg_ under trylock()
#include <realtime_tools/realtime_publisher.hpp>

realtime_tools::RealtimePublisher<sensor_msgs::msg::JointState> rt_pub(
  node->create_publisher<sensor_msgs::msg::JointState>("joint_states", 10));

// In RT callback:
if (rt_pub.trylock()) {
  rt_pub.msg_.header.stamp = now;
  rt_pub.msg_.position = current_positions;  // reuses msg_'s capacity once it is sized
  rt_pub.unlockAndPublish();
}
```

```cpp
// realtime_tools 4.x (Kilted) and 5.x (Lyrical, Rolling); also available in 3.x.
// msg_, trylock() and unlockAndPublish() are deprecated in 4.x and gone in 5.x.
#include <realtime_tools/realtime_publisher.hpp>

realtime_tools::RealtimePublisher<sensor_msgs::msg::JointState> rt_pub(
  node, "joint_states", rclcpp::QoS(10));
sensor_msgs::msg::JointState state_msg;  // owned by the RT side

// In RT callback:
state_msg.header.stamp = now;
state_msg.position = current_positions;
if (!rt_pub.try_publish(state_msg)) {
  // the publisher thread still holds the previous message: skip this cycle
}
```

`try_publish()` copies the message into the publisher (`msg_ = msg`), so it is not
allocation-free when the message holds dynamic arrays that grow; `reserve()` on
your own message only avoids reallocation in your copy, and only the 2.x/3.x
public `msg_` can be sized in place.

### What to avoid in the RT path

| Operation | Latency risk | Alternative |
|---|---|---|
| `new` / `delete` / `malloc` / `free` | 10–1000 µs | Pre-allocate, use pool allocators |
| `std::vector::push_back` (may reallocate) | 10–500 µs | Pre-allocate with `reserve()`, use fixed arrays |
| `std::string` construction | 5–100 µs | Use `std::string_view` or pre-allocated strings |
| `std::shared_ptr` creation | 5–50 µs | Use raw pointers or pre-existing shared_ptrs |
| File I/O / logging | 100–10000 µs | Log to a lock-free queue, flush from non-RT thread |
| `std::mutex::lock` | Unbounded (priority inversion) | Use a `PTHREAD_PRIO_INHERIT` mutex (section 6), a try-lock, or a lock-free design |
| System calls (`read`, `write`) | 1–10000 µs | Use non-blocking I/O, poll from non-RT thread |

## 5. Callback group strategies for RT paths

### Separating RT and non-RT callbacks

A callback group only says which callbacks may run at the same time. It has no
priority. The priority is that of the thread whose executor runs the group, so the
RT group needs an executor and a thread of its own.

```cpp
#include <chrono>
#include <functional>
#include <memory>

#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/joint_state.hpp>

class RTControlNode : public rclcpp::Node
{
public:
  using JointState = sensor_msgs::msg::JointState;

  RTControlNode() : Node("rt_control")
  {
    // For the RTExecutor below. MutuallyExclusive: no concurrent access to the
    // control state. The false (automatically_add_to_executor_with_node) keeps
    // add_node() of the other executor from taking this group as well.
    rt_group_ = create_callback_group(
      rclcpp::CallbackGroupType::MutuallyExclusive, false);

    // Diagnostics and other slow work: the executor that gets the node runs it
    non_rt_group_ = create_callback_group(
      rclcpp::CallbackGroupType::Reentrant);

    // One control step for each joint state. The publisher sets the rate; for a
    // rate of its own use create_wall_timer(period, callback, rt_group_).
    rclcpp::SubscriptionOptions rt_opts;
    rt_opts.callback_group = rt_group_;
    joint_state_sub_ = create_subscription<JointState>(
      "joint_states", rclcpp::SensorDataQoS(),
      std::bind(&RTControlNode::control_callback, this, std::placeholders::_1),
      rt_opts);

    // Diagnostics at 1 Hz, in the non-RT group
    diag_timer_ = create_wall_timer(
      std::chrono::seconds(1),
      std::bind(&RTControlNode::publish_diagnostics, this),
      non_rt_group_);
  }

  rclcpp::CallbackGroup::SharedPtr rt_group() const {return rt_group_;}

private:
  void control_callback(const JointState::ConstSharedPtr msg)
  {
    // This runs in the RT thread: no allocations, no blocking
    update_control(*msg);
    send_commands();
  }

  void publish_diagnostics()
  {
    // This runs in the thread of the other executor: can allocate, log, etc.
    // Data that the control callback also uses needs section 4.
  }

  // Provided by your controller.
  void update_control(const JointState & state);
  void send_commands();

  rclcpp::CallbackGroup::SharedPtr rt_group_;
  rclcpp::CallbackGroup::SharedPtr non_rt_group_;
  rclcpp::Subscription<JointState>::SharedPtr joint_state_sub_;
  rclcpp::TimerBase::SharedPtr diag_timer_;
};
```

### Custom RT executor

```cpp
#include <atomic>
#include <chrono>
#include <exception>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <thread>
#include <utility>

#include <rclcpp/rclcpp.hpp>

// Runs one callback group on one thread with its own CPU and priority
// (functions of section 3). One object is for one run.
class RTExecutor
{
public:
  ~RTExecutor() {stop();}

  void run(rclcpp::Node::SharedPtr node,
           rclcpp::CallbackGroup::SharedPtr rt_group,
           int rt_priority, int cpu_id)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (stop_ || executor_) {
      throw std::logic_error("RTExecutor::run(): already used or stopped");
    }
    auto executor = std::make_unique<rclcpp::executors::SingleThreadedExecutor>();
    executor->add_callback_group(rt_group, node->get_node_base_interface());
    executor_ = std::move(executor);
    node_ = node;  // the callbacks use it, so it has to live as long as the thread

    thread_ = std::thread([this, rt_priority, cpu_id]() {
      try {
        pin_thread_to_cpu(cpu_id);
        set_thread_rt_priority(rt_priority);
        // stop_ ends the loop: spin_once() returns after 100 ms at the latest.
        while (!stop_ && rclcpp::ok()) {
          executor_->spin_once(std::chrono::milliseconds(100));
        }
      } catch (...) {
        error_ = std::current_exception();
        failed_ = true;  // after error_: error() reads them in the other order
      }
    });
  }

  // Before, during or after run(), and as often as you like. Waits for the
  // callback that is running and then up to 100 ms, so never call it from a
  // callback of the RT group. No cancel() here: it can throw.
  void stop()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    stop_ = true;
    if (thread_.joinable()) {
      thread_.join();
    }
  }

  // Why the thread ended on its own (no priority, no CPU, an exception from a
  // callback); nullptr if it did not.
  std::exception_ptr error() const
  {
    return failed_ ? error_ : nullptr;
  }

private:
  std::mutex mutex_;  // run() against stop(); the RT thread never takes it
  std::atomic<bool> stop_{false};
  std::atomic<bool> failed_{false};
  std::exception_ptr error_;
  rclcpp::Node::SharedPtr node_;
  std::unique_ptr<rclcpp::executors::SingleThreadedExecutor> executor_;
  std::thread thread_;
};
```

The flag alone ends the thread. `Executor::cancel()` would only wake it up earlier,
and it throws `std::runtime_error` when the guard condition cannot be triggered. In
`stop()` that would skip the `join()`, and in the destructor it would end the process
with `std::terminate`. `spin()` with `cancel()` is no replacement for the loop either:
`spin()` and `spin_once()` set the `spinning` flag of the executor when they start, and
`cancel()` clears it. A `cancel()` that comes before `spin()` is therefore lost, and
`join()` waits as long as the ROS context lives (rclcpp 16 to 33.0, that is Humble to
Lyrical and early Rolling; rclcpp 33.1 and later keep an early `cancel()` for the next
`spin()`). Do not call `rclcpp::shutdown()` to get out of it: that ends every node of
the process.

`main()` puts the parts together and owns the process: the memory lock, both
executors and what happens when the RT thread ends.

```cpp
#include <chrono>
#include <cstdlib>
#include <exception>
#include <memory>

#include <rclcpp/rclcpp.hpp>

int main(int argc, char ** argv)
{
  rclcpp::init(argc, argv);
  int exit_code = EXIT_SUCCESS;
  try {
    lock_process_memory();  // section 4
    auto node = std::make_shared<RTControlNode>();

    // All groups of the node except rt_group(), on the main thread
    rclcpp::executors::SingleThreadedExecutor executor;
    executor.add_node(node);

    // Only rt_group(), on its own thread
    RTExecutor rt_executor;
    rt_executor.run(node, node->rt_group(), 70, 2);

    while (rclcpp::ok() && !rt_executor.error()) {
      executor.spin_once(std::chrono::milliseconds(100));
    }
    rt_executor.stop();
    if (rt_executor.error()) {
      std::rethrow_exception(rt_executor.error());
    }
  } catch (const std::exception & error) {
    RCLCPP_FATAL(rclcpp::get_logger("rt_control"), "Control stopped: %s", error.what());
    exit_code = EXIT_FAILURE;
  } catch (...) {  // the RT thread hands on whatever a callback throws
    RCLCPP_FATAL(rclcpp::get_logger("rt_control"), "Control stopped: unknown exception");
    exit_code = EXIT_FAILURE;
  }
  rclcpp::shutdown();
  return exit_code;
}
```

The program ends when a lock, the priority or the CPU is refused. On a development
machine without these rights, catch the error at that call and log that the run is
not real-time. When the RT thread ends, no command is sent any more: the drives need
a command timeout of their own (`references/safety-estop.md`).

## 6. Avoiding priority inversion

Priority inversion occurs when a high-priority RT thread blocks waiting for a
lock held by a low-priority non-RT thread, which in turn is preempted by a
medium-priority thread.

### Use priority-inheritance mutexes

User space gets priority inheritance from a `PTHREAD_PRIO_INHERIT` pthread mutex
(the kernel's rt-mutex is the in-kernel mechanism behind it, not an API to call).
Initialise the mutex where it lives and never copy or return it by value: using a
copy of an initialised `pthread_mutex_t` is undefined behaviour in POSIX.

```cpp
#include <pthread.h>

// Initialise a priority-inheritance mutex in place, e.g. a member of the object
// it protects. Returns 0 or an error number.
int init_pi_mutex(pthread_mutex_t * mutex)
{
  pthread_mutexattr_t attr;
  int rc = pthread_mutexattr_init(&attr);
  if (rc != 0) {
    return rc;
  }
  rc = pthread_mutexattr_setprotocol(&attr, PTHREAD_PRIO_INHERIT);
  if (rc == 0) {
    rc = pthread_mutex_init(mutex, &attr);
  }
  pthread_mutexattr_destroy(&attr);
  return rc;
}
```

### Prefer lock-free designs

In the RT path, avoid mutexes entirely where possible:

- Use `std::atomic<T>` for simple shared state, and check
  `static_assert(std::atomic<T>::is_always_lock_free)`: `std::atomic` of a larger
  struct may be implemented with a lock
- Use lock-free queues for producer/consumer patterns
- Use double-buffering (RT reads buffer A, non-RT writes buffer B, swap atomically)

## 7. DDS tuning for real-time

### CycloneDDS for low latency

```xml
<!-- cyclonedds_rt.xml -->
<CycloneDDS xmlns="https://cdds.io/config">
  <Domain>
    <General>
      <Interfaces>
        <NetworkInterface name="eth0"/>
      </Interfaces>
    </General>
    <Internal>
      <!-- A requirement, not a request: needs net.core.rmem_max >= 2 MB,
           otherwise no node of the process starts -->
      <SocketReceiveBufferSize min="4MB"/>
    </Internal>
    <Discovery>
      <!-- Reduce discovery overhead -->
      <LeaseDuration>20s</LeaseDuration>
    </Discovery>
    <Threads>
      <!-- Priority of the receive thread (below the control loop); one
           <Thread> element per CycloneDDS thread name -->
      <Thread name="recv">
        <Scheduling>
          <Class>realtime</Class>
          <Priority>40</Priority>
        </Scheduling>
      </Thread>
    </Threads>
  </Domain>
</CycloneDDS>
```

This file was loaded with CycloneDDS 0.10.5 (Kilted). Earlier forms of it
were rejected at start-up: `LeaseDuration` belongs under `Discovery`, not
`Internal`, and there is no `Scheduling` element directly under `Domain`.
CycloneDDS refuses the whole file for one wrong element and no node starts.
The real-time class needs the privilege for it (`CAP_SYS_NICE`, or an
`rtprio` limit of at least the priority, `ulimit -r`). Without it the thread
cannot be created and the process aborts at start-up (`os_threadCreate(recv):
pthread_create failed with error 1`), measured as an unprivileged user and
with the capability dropped. Grant the privilege to the service that starts
the nodes (the `rtprio` limits of section 2) before this file is used.

### Minimize DDS overhead

- Use `BEST_EFFORT` QoS for sensor data (no ACK overhead)
- Use intra-process communication for co-located nodes
- Limit discovery scope with `ROS_DOMAIN_ID` and `ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST`
  (Jazzy+; replaces deprecated `ROS_LOCALHOST_ONLY`)
- Use shared memory transport (Jazzy+) to bypass the network stack entirely

## 8. ros2_control real-time considerations

The `controller_manager` in ros2_control runs `read()` → `update()` → `write()`
in a tight loop at the configured `update_rate`. This loop must be deterministic.

### Offloading serial I/O from the RT thread

A non-RT thread reads the serial port and hands the newest sample to `read()`. This
fragment is for the class in `references/hardware-interface.md` section 2, which caches
the state handles in `on_configure()` and counts stale cycles in `finish_read()`. The thread
replaces the frame check of that class, so it drops a sample with a value that is not finite:

```cpp
// Jazzy and later. On Humble hand over with RealtimeBuffer (section 4).
struct Sample
{
  std::array<double, kJoints> positions{}, velocities{};
  std::chrono::steady_clock::time_point arrival{};
};
realtime_tools::RealtimeThreadSafeBox<Sample> sample_box_;
Sample latest_;  // used by read() only

// Non-RT thread
void io_thread_func()
{
  while (running_) {
    if (const auto frame = serial_.read_frame(std::chrono::milliseconds(5))) {
      Sample sample = parse_frame(*frame);
      const auto finite = [](double value) { return std::isfinite(value); };
      if (!std::all_of(sample.positions.begin(), sample.positions.end(), finite) ||
        !std::all_of(sample.velocities.begin(), sample.velocities.end(), finite))
      {
        continue;  // read() returns ERROR when the last good sample is too old
      }
      sample.arrival = std::chrono::steady_clock::now();
      sample_box_.set(sample);  // may wait for the lock
    }
  }
}

// RT path: no allocation, no lookup by name, no waiting
hardware_interface::return_type read(
  const rclcpp::Time &, const rclcpp::Duration &) override
{
  if (const auto sample = sample_box_.try_get()) {  // empty while the box is locked
    latest_ = *sample;
  }
  // Also catches an I/O thread that has stopped
  if (std::chrono::steady_clock::now() - latest_.arrival > kMaxSampleAge) {
    return hardware_interface::return_type::ERROR;
  }
  bool published = true;
  for (size_t i = 0; i < kJoints; ++i) {
    published = set_state(position_states_[i], latest_.positions[i], false) && published;
    published = set_state(velocity_states_[i], latest_.velocities[i], false) && published;
  }
  return finish_read(published);
}
```

`on_configure()` starts the thread and waits, with a timeout, for a first new sample:
otherwise the first `read()` already returns ERROR. `on_activate()` takes its measurement
from the box as well. Stop and join the thread before the port is closed, also in
`on_error()`.

### Controller manager RT settings

```yaml
controller_manager:
  ros__parameters:
    update_rate: 500        # Hz
    # On PREEMPT_RT kernel with isolated CPUs:
    # The controller_manager thread can be pinned to a specific CPU
    # via launch file or systemd service configuration
```

## 9. Measuring jitter and latency

### cyclictest (baseline kernel latency)

```bash
# Install
sudo apt install rt-tests

# Run cyclictest on isolated CPU core
sudo cyclictest -t1 -p 80 -n -i 1000 -l 10000 -a 2
# -t1: 1 thread
# -p 80: priority 80
# -n: use nanosleep
# -i 1000: interval 1000µs (1kHz)
# -l 10000: 10000 loops
# -a 2: pin to CPU 2

# Target: max latency < 50µs on PREEMPT_RT
# Standard kernel: max latency 100–10000µs
```

### Measuring ros2_control loop jitter

```cpp
// Add timing instrumentation to your hardware interface
hardware_interface::return_type MyHardware::read(
  const rclcpp::Time & time, const rclcpp::Duration & period)
{
  auto now = std::chrono::steady_clock::now();
  if (last_read_time_.time_since_epoch().count() > 0) {
    auto dt = std::chrono::duration_cast<std::chrono::microseconds>(
      now - last_read_time_).count();
    auto expected = 1000000.0 / update_rate_;
    auto jitter = std::abs(dt - expected);
    max_jitter_us_ = std::max(max_jitter_us_, jitter);
  }
  last_read_time_ = now;
  // ... actual read logic ...
}
```

### ros2_tracing for latency analysis

```bash
# Enable tracing (sudo apt install ros-${ROS_DISTRO}-ros2trace).
# Jazzy+: start/stop take the session name. Humble has no start/stop verbs:
# `ros2 trace -s my_trace` runs interactively and waits for Enter instead.
ros2 trace start my_trace

# Run your system
ros2 launch my_robot_bringup robot.launch.py

# Stop tracing
ros2 trace stop my_trace

# Analyze with ros2_tracing tools or LTTng
```

### Benchmark reference numbers

These are **illustrative order-of-magnitude ranges** for desktop-class x86
hardware — not sourced measurements. For continuously published, per-system
cyclictest data (with the exact command and measurement duration per plot),
see the [OSADL QA Farm](https://www.osadl.org/Continuous-latency-monitoring.qa-farm-monitoring.0.html);
for histogram interpretation, the
[Linux Foundation cyclictest guide](https://wiki.linuxfoundation.org/realtime/documentation/howto/tools/cyclictest/start).
Your numbers **will differ** based on CPU, kernel version, BIOS settings, and
workload. Measure on your target platform under representative load:

```bash
sudo cyclictest -m -S -p 90 -i 1000 -h 20000 -D 10m -q > histogram.txt
```

The p99.9 is the histogram bin where the cumulative sample count reaches
99.9% of the total. If cyclictest reports samples above the 20 ms histogram
ceiling (overflows), rerun with a larger `-h`.

| Metric | Without PREEMPT_RT | With PREEMPT_RT |
|---|---|---|
| cyclictest max latency (1kHz, 10 min) | 50-500 us, spikes to 10+ ms | 15-50 us |
| cyclictest avg latency | 2-5 us | 1-3 us |
| Worst-case jitter (p99.9) | 200-2000 us | 10-20 us |

**DDS transport latency:** no per-vendor figures are given here — a
universal vendor ranking cannot be asserted, and any number depends on the
RMW version, QoS, transport, payload size, topology, and host. What holds
generally: intra-process delivery is usually far cheaper than
serialization-based inter-process transports, and inter-process latency
rises steeply with payload size; vendor shared-memory/loaned-message paths
sit in between and need their own measurement. Measure on the target
platform with `performance_test` or `ros2_performance`, with those
variables fixed and reported alongside the numbers
(see `references/communication.md` §10).

**Large message scaling:** small-message numbers do not transfer to
`PointCloud2` (~1.5 MB) or `Image` (~900 KB) — serialization, fragmentation,
and reassembly dominate at those sizes. Measure with your actual payloads.
For large messages on the RT path, intra-process or shared memory transport
is often required — confirm by measuring on the target hardware.

### Tail latency (p99/p999)

**Tail latency matters more than mean.** For safety-critical control loops, a 1ms average with occasional 50ms spikes is worse than a 5ms average with 7ms p99.9. Always measure and report p99.9 using the 10-minute histogram procedure in
[Benchmark reference numbers](#benchmark-reference-numbers) above (20 ms
histogram, cumulative-count p99.9 readout, larger `-h` on overflow). Compare
the p99.9 figure — not the average — against the control-loop budget.

## 10. Hardware-level RT pitfalls

These low-level factors are invisible in application code but dominate tail latency
in production. A 20-year veteran will check these before any software optimization.

### CPU frequency scaling and turbo boost

Dynamic frequency scaling introduces **10–100 ms** latency spikes when the CPU
transitions between P-states. Turbo Boost causes frequency drops when thermal
limits are hit, creating non-deterministic jitter.

```bash
# Lock CPU frequency to maximum — REQUIRED for RT
sudo cpupower frequency-set -g performance

# Disable turbo boost (Intel)
echo 1 | sudo tee /sys/devices/system/cpu/intel_pstate/no_turbo

# Disable turbo boost (AMD)
echo 0 | sudo tee /sys/devices/system/cpu/cpufreq/boost

# Verify — all cores should show the same fixed frequency
cpupower frequency-info | grep "current CPU frequency"

# Make persistent via systemd service or /etc/rc.local
```

**Why this matters:** Without this, a 1 kHz control loop that normally hits 5 µs
jitter will randomly spike to 10+ ms when the governor transitions. This is the
**single most common cause** of "works on the bench, fails in production" RT issues.

### Clock sources

The kernel clock source affects timestamp accuracy and `clock_gettime()` latency,
which directly impacts `cyclictest` results and ROS 2 timer precision.

```bash
# Check current clock source
cat /sys/devices/system/clocksource/clocksource0/current_clocksource
# Typically: tsc (best), hpet (acceptable), acpi_pm (slow)

# Check available sources
cat /sys/devices/system/clocksource/clocksource0/available_clocksource

# Force TSC if available (lowest overhead, ~20ns per read)
# In GRUB: GRUB_CMDLINE_LINUX="... clocksource=tsc tsc=reliable"
```

| Clock source | Read latency | Notes |
|---|---|---|
| TSC | ~20 ns | Best choice. Requires invariant TSC (all modern x86 CPUs) |
| HPET | ~500 ns | Acceptable fallback. Some BIOSes disable it |
| ACPI_PM | ~1000 ns | Slow. Avoid for RT |
| `arch_sys_counter` (ARM) | ~40 ns | Default on ARM64, good for Jetson/Pi |

If `cyclictest` shows good latency but your ROS 2 nodes show jitter, check the
clock source first — a slow clock source adds overhead to every `now()` call.

### NUMA awareness (multi-socket systems)

On dual-socket servers (common in industrial controllers), memory access across
NUMA nodes adds **50–200 ns per access**. If the RT thread runs on CPU socket 0
but its data (state interfaces, command buffers) is allocated on socket 1, every
`read()`/`write()` cycle pays this penalty, creating 10x worse jitter.

```bash
# Check NUMA topology
numactl --hardware

# Pin RT process to a specific NUMA node
numactl --cpunodebind=0 --membind=0 ros2 launch my_robot control.launch.py

# In code: allocate RT buffers on the same node as the RT thread
#include <numa.h>
void* rt_buffer = numa_alloc_onnode(size, 0);  // Allocate on node 0
```

**Rule of thumb:** Pin the RT executor thread and all its data to the same NUMA
node. This is irrelevant on single-socket systems (most robots), but critical for
server-grade or multi-socket industrial controllers.

### IRQ affinity

Hardware interrupts (especially from network cards and serial controllers) can
preempt RT threads, causing latency spikes. Move IRQs off isolated RT cores:

```bash
# Move all IRQs to CPU 0 (non-RT core)
for irq in /proc/irq/*/smp_affinity_list; do
  echo 0 | sudo tee "$irq" 2>/dev/null || true
done

# Verify no IRQs are firing on isolated cores
watch -n 1 cat /proc/interrupts
```

## 11. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| Occasional 1–10 ms latency spikes | Page faults from dynamic allocation | Call `mlockall()` once in `main()` (section 4), pre-allocate all buffers |
| Periodic jitter every 1 second | CPU frequency scaling | Set governor to `performance`: `cpupower frequency-set -g performance` |
| RT thread starved by non-RT work | Not using isolated CPUs | Isolate CPUs with `isolcpus` kernel parameter |
| "Operation not permitted" on `sched_setscheduler` | Missing RT privileges | Configure `/etc/security/limits.d/`, add user to `realtime` group |
| Control loop overshoots under load | Priority inversion on mutex | Use `PTHREAD_PRIO_INHERIT`, or replace mutex with lock-free design |
| DDS adds unpredictable latency | Network stack interference | Use intra-process or shared memory transport for local communication |
| Logging causes jitter | `RCLCPP_INFO` allocates strings | Use `RCLCPP_INFO_THROTTLE` or log from non-RT thread via lock-free queue |
| USB serial drops frames | USB polling interval too high | Set `usbcore.autosuspend=-1`, use low-latency serial settings |
| Random 10-100 ms spikes | CPU frequency scaling / turbo boost | Set governor to `performance`, disable turbo (see section 10) |
| Good cyclictest but bad ROS jitter | Slow clock source (HPET/ACPI_PM) | Switch to TSC: `clocksource=tsc tsc=reliable` in kernel cmdline |
| Latency worse on multi-socket server | NUMA cross-node memory access | Pin RT thread + data to same NUMA node with `numactl` |
| Sporadic spikes from network IRQs | IRQs firing on isolated RT cores | Move IRQ affinity off RT cores (see section 10) |

---

**See also:** `references/nodes-executors.md` for callback group and two-executor patterns, `references/communication.md` for DDS tuning and shared memory transport, `references/hardware-interface.md` for ros2_control real-time considerations.
