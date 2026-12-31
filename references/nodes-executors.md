# Nodes and Executors

## Table of contents

1. Node anatomy — rclcpp and rclpy
2. Executor models
3. Callback groups
   - When ReentrantCallbackGroup is mandatory
   - Python callback groups (rclpy)
4. Intra-process communication
5. Custom executors
   - Two-executor pattern with `add_callback_group`
6. Node composition in a single process
7. Patterns by use case
8. Performance considerations
9. Common failures and fixes

---

## 1. Node anatomy

### rclcpp node (C++)

```cpp
#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/joint_state.hpp>

class JointPublisher : public rclcpp::Node
{
public:
  JointPublisher()
  : Node("joint_publisher")
  {
    // Declare parameters with descriptors
    auto rate_desc = rcl_interfaces::msg::ParameterDescriptor{};
    rate_desc.description = "Publishing rate in Hz";
    rate_desc.floating_point_range.resize(1);
    rate_desc.floating_point_range[0].from_value = 1.0;
    rate_desc.floating_point_range[0].to_value = 1000.0;
    this->declare_parameter("publish_rate", 50.0, rate_desc);

    double rate = this->get_parameter("publish_rate").as_double();

    // Create publisher with appropriate QoS
    pub_ = this->create_publisher<sensor_msgs::msg::JointState>(
      "joint_states", rclcpp::SensorDataQoS());

    // Timer drives the publish loop — never use sleep() in a callback
    timer_ = this->create_wall_timer(
      std::chrono::duration<double>(1.0 / rate),
      std::bind(&JointPublisher::publish_state, this));
  }

private:
  void publish_state()
  {
    auto msg = sensor_msgs::msg::JointState();
    msg.header.stamp = this->get_clock()->now();
    msg.name = {"joint_1", "joint_2"};
    msg.position = {pos_1_, pos_2_};
    pub_->publish(msg);
  }

  rclcpp::Publisher<sensor_msgs::msg::JointState>::SharedPtr pub_;
  rclcpp::TimerBase::SharedPtr timer_;
  double pos_1_ = 0.0, pos_2_ = 0.0;
};

int main(int argc, char ** argv)
{
  rclcpp::init(argc, argv);
  rclcpp::spin(std::make_shared<JointPublisher>());
  rclcpp::shutdown();
  return 0;
}
```

### rclpy node (Python)

```python
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, HistoryPolicy
from sensor_msgs.msg import JointState


class JointPublisher(Node):
    def __init__(self):
        super().__init__('joint_publisher')

        self.declare_parameter('publish_rate', 50.0)
        rate = self.get_parameter('publish_rate').value

        qos = QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT,
            history=HistoryPolicy.KEEP_LAST,
            depth=5,
        )
        self.pub = self.create_publisher(JointState, 'joint_states', qos)
        self.timer = self.create_timer(1.0 / rate, self.publish_state)

    def publish_state(self):
        msg = JointState()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.name = ['joint_1', 'joint_2']
        msg.position = [0.0, 0.0]
        self.pub.publish(msg)


def main(args=None):
    rclpy.init(args=args)  # default context + default signal options install SIGINT/SIGTERM handlers (Humble+); see "Shutdown signals" below
    node = JointPublisher()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()
```

### Shutdown signals and idempotent cleanup

Every signal in the deployment shutdown contract (SIGINT from a terminal or
launch, SIGTERM from a process manager) should converge on one idempotent
cleanup path. Do not do cleanup inside the handler and do not raise an
asynchronous exception into a running callback: the callback stops at an
arbitrary line, possibly before the stop or posture command it was publishing.
Let the handler record a shutdown request only, end the spin at a normal
control-flow boundary, and run cleanup once; a repeated signal must not re-enter
it. A sent cleanup command is not a physical stop; an actuator-owning node still
needs its downstream watchdog and stop path (`references/safety-estop.md` §3).
When `signal_handler_options` is omitted (`None`) and the default context is
initialized, `rclpy.init()` installs its own SIGINT and SIGTERM handlers on
Humble and later; the explicit pattern below takes signal ownership itself with
`SignalHandlerOptions.NO`. Signal behavior differs by distribution and rclpy
version: Foxy predates `SignalHandlerOptions`, so check the installed version
before relying on it.

```python
import signal

import rclpy
from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
from rclpy.signals import SignalHandlerOptions

stop_requested = False


def request_stop(signum, frame):
    global stop_requested
    stop_requested = True  # record only; no cleanup, no exception


def main(args=None):
    rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    node = JointPublisher()
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    cleaned = False

    def cleanup_once():
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        # Invoke the application's documented bounded stop/cleanup contract here.

    try:
        while rclpy.ok() and not stop_requested:
            executor.spin_once(timeout_sec=0.1)
    except ExternalShutdownException:
        pass  # context shut down elsewhere: still a normal exit
    finally:
        cleanup_once()
        executor.remove_node(node)
        node.destroy_node()
        rclpy.try_shutdown()
```

**Foxy (rclpy 1.0.x).** `rclpy.init()` has no `signal_handler_options`, and the
handler it installs covers SIGINT only (`_rclpy_signal_handler.c`, read on the
Foxy source; not re-verified on Galactic). A SIGTERM from systemd or from a
supervisor therefore ends the process before `finally` runs, and a lock the node
holds (one field case: a joystick permit) stays set. Register SIGTERM yourself.
The handler still only records the request; cleanup happens once, after the
spin, never inside the handler:

```python
def main_foxy(args=None):
    rclpy.init(args=args)
    signal.signal(signal.SIGTERM, request_stop)  # record only, as above
    signal.signal(signal.SIGINT, request_stop)   # replaces rclpy's own handler
    node = JointPublisher()
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    try:
        while rclpy.ok() and not stop_requested:
            executor.spin_once(timeout_sec=0.1)
    finally:
        # One idempotent cleanup after the spin; the handler never cleans up.
        executor.remove_node(node)
        node.destroy_node()
        rclpy.shutdown()
```

The cleanup routine invokes the application's documented bounded stop/cleanup
contract. Publishing a stop message alone is not proof that it was delivered or
that the actuator stopped; the stop semantics belong to
`references/safety-estop.md`. The launch-side counterpart of this rule is the
supervisor guidance in `references/launch-system.md` section 10.

**Key differences:**

- rclcpp uses `SharedPtr` everywhere — understand ownership semantics
- rclpy GIL limits true parallelism — offload CPU work to C++ or `concurrent.futures`
- Both: always declare parameters in constructor, never use undeclared params

**rclpy GIL note:** In rclpy, `MultiThreadedExecutor` uses multiple threads, but
Python's GIL prevents true parallelism for CPU-bound callbacks.
`ReentrantCallbackGroup` in rclpy is still essential for I/O-bound work (service
calls, network I/O, file I/O) -- it prevents one blocking I/O callback from starving
others. For CPU-bound parallelism, offload to `concurrent.futures.ProcessPoolExecutor`
or rewrite the hot path as a C++ component.

```python
import concurrent.futures
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Image

class HeavyProcessingNode(Node):
    def __init__(self):
        super().__init__('heavy_node')
        # Process pool for CPU-bound work — bypasses the GIL
        self._pool = concurrent.futures.ProcessPoolExecutor(max_workers=4)
        self.sub = self.create_subscription(
            Image, '/camera/image_raw', self.image_cb, qos_profile_sensor_data)

    def image_cb(self, msg):
        # Submit CPU-bound work to a separate process
        future = self._pool.submit(run_detection, msg.data)
        future.add_done_callback(self._on_detection_done)

    def _on_detection_done(self, future):
        result = future.result()
        self.get_logger().info(f'Detection complete: {result}')
```

## 2. Executor models

### SingleThreadedExecutor (default)

```cpp
rclcpp::spin(node);
// Equivalent to:
rclcpp::executors::SingleThreadedExecutor executor;
executor.add_node(node);
executor.spin();
```

All callbacks run on one thread, serialized. Simple and safe, but a slow callback
blocks everything. This is fine for nodes with lightweight, fast callbacks.

### MultiThreadedExecutor

```cpp
rclcpp::executors::MultiThreadedExecutor executor;
executor.add_node(node_a);
executor.add_node(node_b);
executor.spin();  // Uses std::thread::hardware_concurrency() threads
```

Callbacks can run in parallel. You **must** pair this with callback groups to
control which callbacks may overlap (see section 3).

### StaticSingleThreadedExecutor (deprecated)

> **Deprecated in Kilted (not in Humble or Jazzy); removed in Lyrical and
> Rolling.** Migrate to `SingleThreadedExecutor` or `EventsExecutor`. The performance gap between
> `SingleThreadedExecutor` and `StaticSingleThreadedExecutor` has been largely
> eliminated in recent releases.

```cpp
// Deprecated — shown for reference only
rclcpp::executors::StaticSingleThreadedExecutor executor;
executor.add_node(node);
executor.spin();
```

Like `SingleThreadedExecutor`, but it does not rebuild its entity list on every
iteration (as `SingleThreadedExecutor` did before the Jazzy rewrite): it collects
the entities when a node is added and collects them again only when the node
reports that an entity was added or removed. Use it for nodes with a fixed set of
subscriptions and timers, created during initialization.

### EventsExecutor (Jazzy+)

Event-driven instead of polling-based. Lower CPU usage when idle, faster wake-up
on incoming data. Preferred for systems with many nodes and intermittent traffic.

`EventsExecutor` stays in the experimental namespace in every supported
distribution that has it (Jazzy, Lyrical, Rolling; also Kilted, now end of life):
`rclcpp::experimental::executors::EventsExecutor`. rclpy has a port too,
`rclpy.experimental.EventsExecutor`, in Jazzy (rclpy 7.1.4+) and later.
Separately, the non-experimental `rclcpp::executors::EventsCBGExecutor`
(callback-group events executor, multi-threaded capable) ships with rclcpp
28.1.20+ on Jazzy, 29.5.9+ on Kilted, 32.0.0+ on Lyrical, and in Rolling; it is
not in Humble.

**Benchmark note:** Per the iRobot 2023 paper, `EventsExecutor` achieves approximately
90% reduction in wake-up latency compared to polling-based `SingleThreadedExecutor`
under idle-to-active transition.

**Trade-off warning:** `EventsExecutor` excels at idle-to-active wake-up but can exhibit
**higher p99 latency variance** under sustained high-throughput scenarios compared to
`SingleThreadedExecutor`. In tight control loops (>500 Hz) where worst-case jitter matters
more than average latency, benchmark both executors on your target hardware before
committing. For mixed workloads (some idle nodes, some high-frequency), the two-executor
pattern (section 5) lets you use `SingleThreadedExecutor` on the RT path and
`EventsExecutor` on the non-RT path.

```cpp
// Jazzy+ (not Humble) — experimental namespace
rclcpp::experimental::executors::EventsExecutor executor;
executor.add_node(node);
executor.spin();
```

```python
# Jazzy (rclpy 7.1.4+) and later
from rclpy.experimental import EventsExecutor

executor = EventsExecutor()
executor.add_node(node)
executor.spin()
```

### Choosing an executor

| Scenario | Executor | Why |
|---|---|---|
| Simple node, few callbacks | `SingleThreadedExecutor` | Simplest, no thread-safety concerns |
| Fixed callback set, low overhead | `EventsExecutor` (or `SingleThreadedExecutor`) | `StaticSingleThreadedExecutor` is deprecated; `EventsExecutor` offers similar benefits |
| Multiple nodes or slow callbacks | `MultiThreadedExecutor` | Prevents one slow callback from blocking others |
| Many nodes, intermittent data | `EventsExecutor` | Lower CPU when idle |
| Custom scheduling requirements | Custom executor | Full control over callback ordering and priority |

## 3. Callback groups

Callback groups control which callbacks may execute concurrently in a
`MultiThreadedExecutor`.

### MutuallyExclusiveCallbackGroup

```cpp
auto group = this->create_callback_group(
  rclcpp::CallbackGroupType::MutuallyExclusive);

rclcpp::SubscriptionOptions opts;
opts.callback_group = group;

sub_ = this->create_subscription<Msg>("topic", 10, callback, opts);
timer_ = this->create_wall_timer(100ms, timer_cb,  group);
// sub_ callback and timer_cb will NEVER run at the same time
```

Use when callbacks share state and you want serialization without manual locking.

### ReentrantCallbackGroup

```cpp
auto group = this->create_callback_group(
  rclcpp::CallbackGroupType::Reentrant);
// Callbacks in this group CAN run simultaneously — protect shared state
```

Use when callbacks are independent or when you need maximum throughput and can
handle your own synchronization.

### When ReentrantCallbackGroup is mandatory

There are scenarios where `MutuallyExclusiveCallbackGroup` fundamentally cannot
work and `ReentrantCallbackGroup` is the only correct choice:

#### a) Action server whose goals execute inside executor callbacks

`rclcpp_action::create_server` registers goal, cancel, and accepted callbacks.
If a goal's work runs inside an executor callback (for example a loop in the
accepted callback), the executor must still process new goal and cancel requests
meanwhile, so those callbacks need a `ReentrantCallbackGroup` and a
`MultiThreadedExecutor` with enough threads. The better design keeps every
action callback short and runs the work on threads the node owns; then any
callback group works, because the executor is never blocked.

The example below serves up to `kMaxGoals` goals at once with a fixed pool of
worker threads: the callbacks only reserve a slot and enqueue, nothing is
detached, and nothing is joined inside a callback. Each goal follows the
terminal-state policy of the single-goal server in
`references/communication.md` (section 4): the worker owns the terminal call,
and an accepted cancel, then shutdown, then completion decide the outcome under
one mutex shared with `handle_cancel`.

```cpp
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <deque>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <my_robot_interfaces/action/move_to_position.hpp>

using MyAction = my_robot_interfaces::action::MoveToPosition;  // any action type
using GoalHandle = rclcpp_action::ServerGoalHandle<MyAction>;

class MultiGoalActionServer : public rclcpp::Node
{
public:
  static constexpr std::size_t kMaxGoals = 2;  // also the number of workers

  MultiGoalActionServer()
  : Node("multi_goal_server")
  {
    action_server_ = rclcpp_action::create_server<MyAction>(
      this, "my_action",
      [this](const rclcpp_action::GoalUUID &, std::shared_ptr<const MyAction::Goal>) {
        return handle_goal();
      },
      [this](const std::shared_ptr<GoalHandle> goal_handle) {
        return handle_cancel(goal_handle);
      },
      [this](const std::shared_ptr<GoalHandle> goal_handle) {
        handle_accepted(goal_handle);
      });
    for (std::size_t i = 0; i < kMaxGoals; ++i) {
      workers_.emplace_back([this]() {worker_loop();});
    }
  }

  // Queued and running goals are aborted, then the workers are joined.
  ~MultiGoalActionServer() override
  {
    {
      std::lock_guard<std::mutex> lock(mutex_);
      stopping_ = true;
    }
    cv_.notify_all();
    for (auto & worker : workers_) {
      worker.join();
    }
  }

private:
  enum class Outcome { Running, Succeeded, Canceled, Aborted };

  struct Job
  {
    std::shared_ptr<GoalHandle> handle;
    float progress{0.0f};
    bool cancel_requested{false};
    bool decided{false};
  };

  rclcpp_action::GoalResponse handle_goal()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (stopping_ || in_flight_ >= kMaxGoals) {
      return rclcpp_action::GoalResponse::REJECT;
    }
    ++in_flight_;  // released when the goal's outcome is decided
    return rclcpp_action::GoalResponse::ACCEPT_AND_EXECUTE;
  }

  rclcpp_action::CancelResponse handle_cancel(const std::shared_ptr<GoalHandle> & goal_handle)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    for (const auto & job : jobs_) {
      if (job->handle == goal_handle && !job->decided) {
        job->cancel_requested = true;
        return rclcpp_action::CancelResponse::ACCEPT;
      }
    }
    return rclcpp_action::CancelResponse::REJECT;
  }

  void handle_accepted(const std::shared_ptr<GoalHandle> & goal_handle)
  {
    auto job = std::make_shared<Job>();
    job->handle = goal_handle;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      if (!stopping_) {
        jobs_.push_back(job);
        queue_.push_back(job);
        cv_.notify_one();
        return;
      }
      --in_flight_;
    }
    abort_if_active(goal_handle);
  }

  void worker_loop()
  {
    std::unique_lock<std::mutex> lock(mutex_);
    while (true) {
      cv_.wait(lock, [this]() {return stopping_ || !queue_.empty();});
      if (queue_.empty()) {
        return;
      }
      auto job = queue_.front();
      queue_.pop_front();
      lock.unlock();
      execute(*job);
      lock.lock();
    }
  }

  void execute(Job & job)
  {
    auto feedback = std::make_shared<MyAction::Feedback>();
    try {
      while (true) {
        const Outcome outcome = decide(job);
        if (outcome != Outcome::Running) {
          report(job.handle, outcome);
          return;
        }
        job.progress = advance(job);
        feedback->progress = job.progress;
        job.handle->publish_feedback(feedback);
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
      }
    } catch (const std::exception & e) {
      RCLCPP_ERROR(get_logger(), "Goal execution failed: %s", e.what());
      {
        std::lock_guard<std::mutex> lock(mutex_);
        mark_decided(job);
      }
      abort_if_active(job.handle);
    }
  }

  Outcome decide(Job & job)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    Outcome outcome = Outcome::Running;
    if (job.cancel_requested && job.handle->is_canceling()) {
      outcome = Outcome::Canceled;
    } else if (stopping_ || !rclcpp::ok()) {
      outcome = Outcome::Aborted;
    } else if (job.cancel_requested) {
      outcome = Outcome::Running;  // CANCELING follows once handle_cancel returns
    } else if (job.progress >= 1.0f) {
      outcome = Outcome::Succeeded;
    }
    if (outcome != Outcome::Running) {
      mark_decided(job);
    }
    return outcome;
  }

  // Caller holds mutex_.
  void mark_decided(Job & job)
  {
    if (job.decided) {
      return;
    }
    job.decided = true;
    --in_flight_;
    for (auto it = jobs_.begin(); it != jobs_.end(); ++it) {
      if (it->get() == &job) {
        jobs_.erase(it);
        break;
      }
    }
  }

  void report(const std::shared_ptr<GoalHandle> & goal_handle, Outcome outcome)
  {
    auto result = std::make_shared<MyAction::Result>();
    result->success = (outcome == Outcome::Succeeded);
    try {
      if (outcome == Outcome::Succeeded) {
        goal_handle->succeed(result);
      } else if (outcome == Outcome::Canceled) {
        goal_handle->canceled(result);
      } else {
        goal_handle->abort(result);
      }
    } catch (const std::exception & e) {
      RCLCPP_ERROR(get_logger(), "Reporting the goal result failed: %s", e.what());
      abort_if_active(goal_handle);
    }
  }

  void abort_if_active(const std::shared_ptr<GoalHandle> & goal_handle)
  {
    try {
      if (goal_handle->is_active()) {
        goal_handle->abort(std::make_shared<MyAction::Result>());
      }
    } catch (const std::exception & e) {
      RCLCPP_ERROR(get_logger(), "Abort failed: %s", e.what());
    }
  }

  // One step of the work in the motion layer or a simulation; returns progress in [0, 1].
  float advance(const Job & job);

  rclcpp_action::Server<MyAction>::SharedPtr action_server_;
  std::mutex mutex_;
  std::condition_variable cv_;
  std::deque<std::shared_ptr<Job>> queue_;  // accepted, waiting for a worker
  std::vector<std::shared_ptr<Job>> jobs_;  // queued or running, not yet decided
  std::size_t in_flight_{0};
  bool stopping_{false};
  std::vector<std::thread> workers_;
};
```

#### b) Parallel high-frequency sensor processing

When a node subscribes to 4 cameras at 30 Hz each (120 callbacks/sec) and each
callback takes 20 ms, a `MutuallyExclusiveCallbackGroup` can only handle
50 callbacks/sec (1000 ms / 20 ms), causing drops. `ReentrantCallbackGroup` with
`MultiThreadedExecutor` allows all 4 to process in parallel.

```cpp
class MultiCameraNode : public rclcpp::Node
{
public:
  MultiCameraNode() : Node("multi_camera")
  {
    // Reentrant group: 4 camera callbacks can run in parallel
    cam_group_ = create_callback_group(
      rclcpp::CallbackGroupType::Reentrant);

    rclcpp::SubscriptionOptions opts;
    opts.callback_group = cam_group_;

    for (int i = 0; i < 4; ++i) {
      auto topic = "/camera_" + std::to_string(i) + "/image_raw";
      cam_subs_.push_back(
        create_subscription<sensor_msgs::msg::Image>(
          topic, rclcpp::SensorDataQoS(),
          [this, i](sensor_msgs::msg::Image::ConstSharedPtr msg) {
            process_image(i, msg);  // Takes ~20ms each
          },
          opts));
    }
  }

private:
  void process_image(int cam_id,
                     sensor_msgs::msg::Image::ConstSharedPtr msg)
  {
    // Each camera callback runs independently in its own thread.
    // No shared state mutation here -- safe without locking.
    auto result = run_detector(msg);
    RCLCPP_DEBUG(get_logger(), "Camera %d: detected %zu objects",
                 cam_id, result.size());
  }

  rclcpp::CallbackGroup::SharedPtr cam_group_;
  std::vector<rclcpp::Subscription<sensor_msgs::msg::Image>::SharedPtr> cam_subs_;
};

// Must use MultiThreadedExecutor to benefit from ReentrantCallbackGroup
int main(int argc, char ** argv)
{
  rclcpp::init(argc, argv);
  rclcpp::executors::MultiThreadedExecutor executor;
  executor.add_node(std::make_shared<MultiCameraNode>());
  executor.spin();
  rclcpp::shutdown();
  return 0;
}
```

#### c) Timer + slow subscription overlap

A 100 Hz control loop timer must not be blocked by a slow data-processing
subscription callback. If both share a `MutuallyExclusiveCallbackGroup`, the
timer misses deadlines whenever the subscription is processing. Put the timer in
one group and the subscription in another, or use `ReentrantCallbackGroup` if
they do not share state.

```cpp
class ControlNode : public rclcpp::Node
{
public:
  ControlNode() : Node("control_node")
  {
    // Option A: Reentrant group — timer and subscription run independently
    auto group = create_callback_group(
      rclcpp::CallbackGroupType::Reentrant);

    timer_ = create_wall_timer(
      10ms,  // 100 Hz control loop
      std::bind(&ControlNode::control_loop, this),
      group);

    rclcpp::SubscriptionOptions opts;
    opts.callback_group = group;
    map_sub_ = create_subscription<nav_msgs::msg::OccupancyGrid>(
      "/map", rclcpp::QoS(1).transient_local(),
      std::bind(&ControlNode::map_callback, this, std::placeholders::_1),
      opts);
  }

private:
  void control_loop()
  {
    // Fast path: read latest sensor data, compute command, publish.
    // Must never be blocked by map_callback.
  }

  void map_callback(nav_msgs::msg::OccupancyGrid::ConstSharedPtr msg)
  {
    // Slow path: processing a large occupancy grid (~50ms).
    // Runs in parallel with control_loop thanks to Reentrant group.
  }

  rclcpp::TimerBase::SharedPtr timer_;
  rclcpp::Subscription<nav_msgs::msg::OccupancyGrid>::SharedPtr map_sub_;
};
```

### Critical pattern: calling a service from a callback

Deadlock comes from **waiting synchronously** for the response inside the
callback: the waiting callback occupies its `MutuallyExclusiveCallbackGroup`,
and the executor cannot deliver the response into that occupied group.
Registering the request asynchronously with a response callback and
**returning without waiting** does not deadlock — even when the client and
the caller share the same group, the response callback runs after the
calling callback returns.

```cpp
// WRONG — never spin the node again from one of its own callbacks.
// rclcpp: spin_until_future_complete(shared_from_this(), future) adds the node to
//   a temporary executor and throws std::runtime_error ("Node '...' has already
//   been added to an executor"), because the node belongs to the executor that is
//   running this callback.
// Blocking on future.get()/wait() here instead deadlocks on a SingleThreadedExecutor,
// or when client and caller share a MutuallyExclusive group.
void timer_callback() {
  auto future = client_->async_send_request(request);
  auto result = rclcpp::spin_until_future_complete(shared_from_this(), future);
  // never returns a result: the call above throws
}

// CORRECT — use a separate callback group + async handling
class MyNode : public rclcpp::Node {
public:
  MyNode() : Node("my_node") {
    // Timer in default group
    timer_ = create_wall_timer(1s, std::bind(&MyNode::timer_callback, this));

    // Client in a separate callback group: required only if some code path
    // still waits synchronously on this client; harmless belt-and-braces
    // otherwise (the async pattern below is safe even in the same group).
    client_group_ = create_callback_group(
      rclcpp::CallbackGroupType::MutuallyExclusive);
    client_ = create_client<MySrv>("my_service",
      rclcpp::ServicesQoS(), client_group_);
  }

private:
  void timer_callback() {
    auto request = std::make_shared<MySrv::Request>();
    // Use async with a response callback — does NOT block the executor
    client_->async_send_request(request,
      [this](rclcpp::Client<MySrv>::SharedFuture future) {
        auto response = future.get();
        RCLCPP_INFO(get_logger(), "Got response: %s", response->message.c_str());
      });
  }

  rclcpp::CallbackGroup::SharedPtr client_group_;
  rclcpp::Client<MySrv>::SharedPtr client_;
  rclcpp::TimerBase::SharedPtr timer_;
};
```

**Rule:** Never wait synchronously on a service future inside a callback.
Register a response callback — rclcpp: `async_send_request(request, callback)`;
rclpy: `future = client.call_async(request)` then
`future.add_done_callback(...)` — and return. Two separate facts govern this,
and they must not be mixed up:

1. **Response handling is bound to the client's callback group.** A synchronous
   wait inside a callback of the same `MutuallyExclusiveCallbackGroup`, or on a
   single-threaded executor, can never be satisfied: that is the deadlock. A
   synchronous wait is possible only when the client lives in a different
   callback group (or a `ReentrantCallbackGroup`) **and** the executor has enough
   threads; even then the asynchronous form is the recommended one.
2. **A done callback belongs to no callback group.** rclpy schedules the
   function passed to `add_done_callback` as an executor task of its own (Foxy
   `(task, None, None)`, Humble `TaskData()`; read from those two sources, not
   re-verified on later distributions), so under a `MultiThreadedExecutor` it can
   run concurrently with any group, including the one that made the request.
   Shared state touched from a done callback needs a lock or a hand-off into a
   guarded callback; the caller's group does not protect it.

Do not
assume plain-executor `async def` callback patterns are safe until tested with
your executor configuration; Lyrical's `rclpy.experimental.AsyncNode` is a
separate execution model that officially supports `await client.call(...)`
inside callbacks.

### The default group trap

If you do not assign a callback group, all callbacks go into the node's default
`MutuallyExclusiveCallbackGroup`. This means with a `MultiThreadedExecutor`,
callbacks on the **same node** still serialize. To actually get parallelism,
explicitly assign a `Reentrant` group.

### Recommended pattern: separate groups by data access

```cpp
// Group 1: sensor callbacks (reentrant — they read different sensors)
auto sensor_group = create_callback_group(rclcpp::CallbackGroupType::Reentrant);

// Group 2: state machine callbacks (mutually exclusive — shared state)
auto state_group = create_callback_group(rclcpp::CallbackGroupType::MutuallyExclusive);

// Group 3: service clients (needed only for synchronous waits — async
// response callbacks are safe even in the caller's group)
auto client_group = create_callback_group(rclcpp::CallbackGroupType::MutuallyExclusive);

// Assign explicitly
rclcpp::SubscriptionOptions sensor_opts;
sensor_opts.callback_group = sensor_group;
lidar_sub_ = create_subscription<LaserScan>("/scan", rclcpp::SensorDataQoS(), lidar_cb, sensor_opts);
imu_sub_ = create_subscription<Imu>("/imu", rclcpp::SensorDataQoS(), imu_cb, sensor_opts);

rclcpp::SubscriptionOptions state_opts;
state_opts.callback_group = state_group;
cmd_sub_ = create_subscription<Twist>("/cmd_vel", 10, cmd_cb, state_opts);

// Service client on its own group — safe to call from sensor or state callbacks
mode_client_ = create_client<SetMode>("/set_mode",
  rclcpp::ServicesQoS(), client_group);
```

### Python callback groups (rclpy)

rclpy provides the same callback group semantics as rclcpp. The API differs
slightly: groups are passed directly to subscription/timer/client constructors
via the `callback_group` parameter.

```python
import rclpy
from rclpy.callback_groups import (
    MutuallyExclusiveCallbackGroup,
    ReentrantCallbackGroup,
)
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import LaserScan, Imu
from geometry_msgs.msg import Twist
from example_interfaces.srv import SetBool


class MultiGroupNode(Node):
    def __init__(self):
        super().__init__('multi_group_node')

        # Group 1: sensor callbacks (reentrant — independent data streams)
        self.sensor_group = ReentrantCallbackGroup()

        # Group 2: state callbacks (mutually exclusive — shared state)
        self.state_group = MutuallyExclusiveCallbackGroup()

        # Group 3: service clients. Needed only for synchronous waits; a
        # call_async done callback runs outside every group (§3 rule, point 2)
        self.client_group = MutuallyExclusiveCallbackGroup()

        # Subscriptions assigned to groups
        self.lidar_sub = self.create_subscription(
            LaserScan, '/scan', self.lidar_cb, qos_profile_sensor_data,
            callback_group=self.sensor_group)
        self.imu_sub = self.create_subscription(
            Imu, '/imu', self.imu_cb, qos_profile_sensor_data,
            callback_group=self.sensor_group)

        self.cmd_sub = self.create_subscription(
            Twist, '/cmd_vel', self.cmd_cb, 10,
            callback_group=self.state_group)

        # Timer in the state group — serialized with cmd_cb
        self.timer = self.create_timer(
            0.1, self.control_loop,
            callback_group=self.state_group)

        # Service client on its own group
        self.mode_client = self.create_client(
            SetBool, '/set_mode',
            callback_group=self.client_group)

    def lidar_cb(self, msg):
        self.get_logger().debug(f'Scan: {len(msg.ranges)} ranges')

    def imu_cb(self, msg):
        self.get_logger().debug('IMU received')

    def cmd_cb(self, msg):
        self.latest_cmd = msg  # Serialized against other state_group callbacks only;
                               # a done callback or another group still needs a lock

    def control_loop(self):
        # Also in state_group, so never runs concurrently with cmd_cb
        pass


def main(args=None):
    rclpy.init(args=args)
    node = MultiGroupNode()
    executor = MultiThreadedExecutor()
    executor.add_node(node)
    try:
        executor.spin()
    finally:
        executor.shutdown()
        node.destroy_node()
        rclpy.shutdown()
```

### Python async service call pattern (rclpy)

In rclpy, calling a service from within a callback requires `call_async()`.
The synchronous `call()` inside a callback deadlocks whenever the client shares
the caller's `MutuallyExclusiveCallbackGroup` or the executor is single-threaded.
It is tolerated only under the §3 rule (a separate or reentrant client group
**and** enough executor threads), and even then `call_async()` is the
recommended form.

```python
# WRONG — blocks the executor thread, causes deadlock
def timer_callback(self):
    request = SetBool.Request()
    request.data = True
    response = self.client.call(request)  # Deadlock!

# CORRECT — use call_async with await in an async callback
import asyncio
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup

class AsyncServiceCallerNode(Node):
    def __init__(self):
        super().__init__('async_caller')

        self.client_group = MutuallyExclusiveCallbackGroup()
        self.client = self.create_client(
            SetBool, '/set_mode',
            callback_group=self.client_group)

        # Timer in the default group (separate from client_group)
        self.timer = self.create_timer(1.0, self.timer_callback)

    async def timer_callback(self):
        """Async callback — the executor can process other work while awaiting."""
        if not self.client.service_is_ready():
            self.get_logger().warn('Service not ready')
            return

        request = SetBool.Request()
        request.data = True
        response = await self.client.call_async(request)
        self.get_logger().info(f'Service response: {response.success}')
```

**Key rules for rclpy service calls from callbacks:**

- Use `call_async()` inside a callback; `call()` only under the §3 conditions
- Make the callback `async def` and `await` the future
- Put the service client in a separate `MutuallyExclusiveCallbackGroup`
- Use `MultiThreadedExecutor` to allow the client group to process the response
- A done callback runs outside every callback group: lock shared state it
  touches, or hand the result to a guarded callback

## 4. Intra-process communication

When multiple nodes run in the same process, serialization can be avoided.
This works for **any** nodes sharing a process — whether loaded as composable
components, manually instantiated in the same `main()`, or even publishers
and subscribers within the same node. Composition via
`ComposableNodeContainer` is the most common way to colocate nodes, but it
is not the only way.

Copy avoidance has three distinct mechanisms — don't conflate them:

1. **rclcpp intra-process path** (this section): same process +
   `use_intra_process_comms(true)`. Whether delivery is actually copy-free
   depends on publish ownership (`unique_ptr`), callback signature,
   **subscriber count** (extra subscribers can force copies), and QoS.
2. **Loaned messages / vendor shared memory (SHM/PSMX)**: RMW- and
   vendor-dependent; can avoid some or all copies across processes when
   their preconditions hold — same host, compatible QoS, and typically
   fixed-size message types (see `references/communication.md` §10).
3. **Separate processes over the standard DDS transport**: serialization,
   copies, and transport bandwidth apply, and moving work to another
   process does not by itself remove encoding costs. Copy avoidance across
   processes requires the vendor mechanisms in (2).

```cpp
rclcpp::NodeOptions options;
options.use_intra_process_comms(true);

auto node = std::make_shared<MyNode>(options);
```

**Requirements:**

- Publisher and subscriber must be in the same process
- Use `std::unique_ptr<MessageT>` when publishing (transfers ownership)
- Both must use compatible QoS (typically `KEEP_LAST`, depth 1)

```cpp
// Publisher side — must publish unique_ptr for the copy-free path
auto msg = std::make_unique<sensor_msgs::msg::Image>();
// ... fill msg ...
pub_->publish(std::move(msg));

// Subscriber side — with a single subscriber and the conditions above met,
// msg points to the published buffer; additional subscribers or ownership
// mismatches can still force per-subscriber copies
void callback(const sensor_msgs::msg::Image::ConstSharedPtr msg) {
  // likely the same memory — verify, don't assume, when it matters
}
```

**When intra-process shines:**

- Image pipelines (camera → detector → tracker in one process)
- Sensor fusion (IMU + encoder → odometry in one process)
- Any high-bandwidth data path within one process

**Limitations:**

- Does not work across processes (falls back to DDS)
- Every participating node must enable `use_intra_process_comms(true)` in its `NodeOptions`
- `KEEP_ALL` history breaks zero-copy optimization

## 5. Custom executors and alternatives

For advanced scheduling requirements (e.g., priority-based, deadline-aware),
subclass `rclcpp::Executor`. Alternatively, if you want to avoid executors
entirely, ROS 2 provides the `WaitSet` API.

### 5.1 The WaitSet Alternative (Executor-less spin)

An executor is essentially a while loop around a WaitSet. For ultimate control
over scheduling (especially in hard real-time systems where you want zero
hidden allocations or unpredictable callback queues), you can bypass executors
entirely and use `rclcpp::WaitSet`.

```cpp
#include <rclcpp/rclcpp.hpp>
#include <std_msgs/msg/string.hpp>

int main(int argc, char ** argv)
{
  rclcpp::init(argc, argv);
  auto node = std::make_shared<rclcpp::Node>("waitset_node");

  // create_subscription requires a callback, but it won't be invoked when
  // using a WaitSet — messages are retrieved manually via take().
  auto sub = node->create_subscription<std_msgs::msg::String>(
    "topic", 10, [](std_msgs::msg::String::UniquePtr) {});

  // A timer needs a callable (nullptr does not compile); the loop below runs
  // it through execute_callback().
  auto timer = node->create_wall_timer(
    std::chrono::seconds(1), [&node]() {RCLCPP_INFO(node->get_logger(), "tick");});

  // 1. Create a WaitSet that can hold 1 subscription and 1 timer.
  // Note: Only SubscriptionEntry and WaitableEntry are type aliases on WaitSet.
  // The other slots take shared_ptr vectors directly.
  rclcpp::WaitSet wait_set(
    std::vector<rclcpp::WaitSet::SubscriptionEntry>{{sub}},
    std::vector<std::shared_ptr<rclcpp::GuardCondition>>{},
    std::vector<std::shared_ptr<rclcpp::TimerBase>>{timer},
    std::vector<std::shared_ptr<rclcpp::ClientBase>>{},
    std::vector<std::shared_ptr<rclcpp::ServiceBase>>{},
    std::vector<rclcpp::WaitSet::WaitableEntry>{}
  );

  while (rclcpp::ok()) {
    // 2. Wait up to 100ms for something to be ready
    auto wait_result = wait_set.wait(std::chrono::milliseconds(100));

    if (wait_result.kind() == rclcpp::WaitResultKind::Ready) {
      // 3. Check what woke us up and handle it manually
      if (wait_result.get_wait_set().get_rcl_wait_set().timers[0]) {
        // Timer fired: call() updates the timer and says whether to run it.
        // Jazzy, Kilted, Lyrical, Rolling (call() returns the callback data):
        if (auto data = timer->call()) {
          timer->execute_callback(data);
        }
        // Humble (call() returns bool, execute_callback() takes no argument):
        //   if (timer->call()) { timer->execute_callback(); }
      }

      if (wait_result.get_wait_set().get_rcl_wait_set().subscriptions[0]) {
        // Subscription received data
        std_msgs::msg::String msg;
        rclcpp::MessageInfo msg_info;
        if (sub->take(msg, msg_info)) {
          RCLCPP_INFO(node->get_logger(), "Got: %s", msg.data.c_str());
        }
      }
    }
  }

  rclcpp::shutdown();
  return 0;
}
```

WaitSets are powerful because you decide *exactly* the order in which to check
and process entities. If the timer is more important than the subscription, you
check the timer first and process it before taking the message.

rclpy's executors already do something like this on their own: after a long
callback, the next `wait_for_ready_callbacks` round hands out the timers that
became ready **before** the subscriptions that have been waiting (Foxy rclpy
1.0.13 source; same ordering observed on Humble). A freshness check inside a
timer therefore sees the executor's own delay as stale input: one field case
pinned a handover state machine in LOST for as long as a 2-second inline planner
ran in another callback. Record `time.monotonic()` when the subscription
callback runs and time out on monotonic time since that receipt. A message still
waiting in the queue has not been received, so before declaring a dropout
compare how late the timer itself fired on the same monotonic clock: staleness
that equals the executor's own latency is a scheduling symptom, not a sensor
dropout. If a dropout must latch, judge the gap in the subscription callback as
well, before it overwrites the receipt time, with the same allowance for the
executor's latency; only a node that treats its own stall as a fault, such as the
heartbeat watchdog in `references/system-bringup.md` §4, leaves that allowance out.
The stamp's own age belongs on the node's ROS clock, never against
`time.monotonic()` (`references/message-types.md`, Time sources).

> **Note:** The `rclcpp::Executor` protected API varies across distros and is not
> fully stable. The following shows the architectural pattern — adapt method names
> to your target distro. For production, consider the experimental `EventsExecutor`
> (Jazzy+) or, where available, `rclcpp::executors::EventsCBGExecutor` (rclcpp
> 28.1.20+ on Jazzy, 29.5.9+ on Kilted, 32.0.0+ on Lyrical, and Rolling).

```cpp
#include <rclcpp/rclcpp.hpp>
#include <map>
#include <algorithm>

class PriorityExecutor : public rclcpp::Executor
{
public:
  /// Register a callback group with a priority level (lower number = higher priority).
  void add_callback_group_with_priority(
    rclcpp::CallbackGroup::SharedPtr group,
    rclcpp::node_interfaces::NodeBaseInterface::SharedPtr node_base,
    int priority)
  {
    priority_map_[group.get()] = priority;
    add_callback_group(group, node_base);
  }

  void spin() override
  {
    while (rclcpp::ok()) {
      // Block until at least one callback is ready, with a timeout
      // to allow checking rclcpp::ok() periodically.
      auto any_exec = get_next_ready_executable();
      if (any_exec.has_value()) {
        execute_any_executable(any_exec.value());
      }
    }
  }

private:
  std::optional<rclcpp::AnyExecutable> get_next_ready_executable()
  {
    // Wait for work with a timeout so we can re-check rclcpp::ok()
    std::chrono::nanoseconds timeout(100'000'000);  // 100ms

    // Collect all ready executables by iterating callback groups
    std::vector<std::pair<int, rclcpp::AnyExecutable>> ready_list;

    for (auto & weak_group : get_all_callback_groups()) {
      auto group = weak_group.lock();
      if (!group) {
        continue;
      }
      rclcpp::AnyExecutable any_exec;
      if (get_next_executable(any_exec, timeout)) {
        int prio = 999;
        auto it = priority_map_.find(any_exec.callback_group.get());
        if (it != priority_map_.end()) {
          prio = it->second;
        }
        ready_list.push_back({prio, std::move(any_exec)});
      }
    }

    if (ready_list.empty()) {
      // Fall back to standard wait-for-ready with timeout
      rclcpp::AnyExecutable any_exec;
      if (get_next_executable(any_exec, timeout)) {
        return any_exec;
      }
      return std::nullopt;
    }

    // Sort by priority: lowest number first
    std::sort(ready_list.begin(), ready_list.end(),
      [](const auto & a, const auto & b) { return a.first < b.first; });

    return std::move(ready_list.front().second);
  }

  std::map<rclcpp::CallbackGroup *, int> priority_map_;
};

// Usage
int main(int argc, char ** argv)
{
  rclcpp::init(argc, argv);
  auto node = std::make_shared<rclcpp::Node>("priority_demo");

  auto control_group = node->create_callback_group(
    rclcpp::CallbackGroupType::MutuallyExclusive);
  auto logging_group = node->create_callback_group(
    rclcpp::CallbackGroupType::MutuallyExclusive);

  PriorityExecutor executor;
  // Priority 0 = highest, processes first
  executor.add_callback_group_with_priority(
    control_group, node->get_node_base_interface(), 0);
  // Priority 10 = lower, processes only when higher-priority groups are idle
  executor.add_callback_group_with_priority(
    logging_group, node->get_node_base_interface(), 10);

  executor.spin();
  rclcpp::shutdown();
  return 0;
}
```

This only changes the order in which ready callbacks start: a single-threaded
executor never interrupts a callback that is already running, so a high-priority
callback still waits for the current one to finish. To keep a critical callback
from waiting behind slow work, put its callback group in a separate executor on
its own OS thread (see below) and give that thread a higher OS priority
(`references/realtime.md`).

### Two-executor pattern with `add_callback_group`

Instead of a custom executor, you can split a single node's callback groups
across two standard executors, each running on its own thread. This is the
recommended way to isolate real-time callbacks from non-real-time work.

```cpp
#include <rclcpp/rclcpp.hpp>
#include <std_msgs/msg/float64.hpp>
#include <example_interfaces/srv/set_bool.hpp>
#include <thread>

class DualExecutorNode : public rclcpp::Node
{
public:
  DualExecutorNode() : Node("dual_executor_node")
  {
    // RT group: fast control loop
    rt_group_ = create_callback_group(
      rclcpp::CallbackGroupType::MutuallyExclusive);
    // Background group: slow service calls, logging
    bg_group_ = create_callback_group(
      rclcpp::CallbackGroupType::Reentrant);

    // 500 Hz control timer in the RT group
    control_timer_ = create_wall_timer(
      std::chrono::microseconds(2000),
      std::bind(&DualExecutorNode::control_loop, this),
      rt_group_);

    // Publisher for actuator commands (used from the RT callback)
    cmd_pub_ = create_publisher<std_msgs::msg::Float64>(
      "actuator_cmd", rclcpp::SystemDefaultsQoS());

    // Service client in the background group — safe to call from bg callbacks
    param_client_ = create_client<example_interfaces::srv::SetBool>(
      "/configure_sensor",
      rclcpp::ServicesQoS(),
      bg_group_);

    // Slow subscription in the background group
    rclcpp::SubscriptionOptions bg_opts;
    bg_opts.callback_group = bg_group_;
    config_sub_ = create_subscription<std_msgs::msg::Float64>(
      "config_update", 10,
      std::bind(&DualExecutorNode::config_callback, this,
                std::placeholders::_1),
      bg_opts);
  }

  rclcpp::CallbackGroup::SharedPtr rt_group_;
  rclcpp::CallbackGroup::SharedPtr bg_group_;

private:
  void control_loop()
  {
    auto msg = std_msgs::msg::Float64();
    msg.data = compute_command();
    cmd_pub_->publish(msg);
  }

  void config_callback(std_msgs::msg::Float64::ConstSharedPtr msg)
  {
    // Slow processing -- does not affect control_loop timing
    RCLCPP_INFO(get_logger(), "Config update: %f", msg->data);
  }

  double compute_command() { return 0.0; }

  rclcpp::TimerBase::SharedPtr control_timer_;
  rclcpp::Publisher<std_msgs::msg::Float64>::SharedPtr cmd_pub_;
  rclcpp::Client<example_interfaces::srv::SetBool>::SharedPtr param_client_;
  rclcpp::Subscription<std_msgs::msg::Float64>::SharedPtr config_sub_;
};

int main(int argc, char ** argv)
{
  rclcpp::init(argc, argv);
  auto node = std::make_shared<DualExecutorNode>();

  // RT executor: only processes control_timer_ (rt_group_)
  rclcpp::executors::SingleThreadedExecutor rt_executor;
  rt_executor.add_callback_group(
    node->rt_group_, node->get_node_base_interface());

  // Background executor: processes config_sub_ and param_client_ (bg_group_)
  rclcpp::executors::MultiThreadedExecutor bg_executor;
  bg_executor.add_callback_group(
    node->bg_group_, node->get_node_base_interface());

  // Each executor spins on its own thread
  std::thread rt_thread([&]() { rt_executor.spin(); });
  std::thread bg_thread([&]() { bg_executor.spin(); });

  rt_thread.join();
  bg_thread.join();

  rclcpp::shutdown();
  return 0;
}
```

**When to use this pattern:**

- A node has both hard-real-time callbacks (control loops) and soft/non-RT
  callbacks (logging, service calls, parameter updates)
- You want to set different thread priorities (e.g., `SCHED_FIFO` on the RT
  thread) without affecting non-RT callbacks
- You need to prevent a slow subscription from ever blocking a fast timer

## 6. Node composition in a single process

### Launch-time composition (recommended)

```python
from launch_ros.actions import ComposableNodeContainer
from launch_ros.descriptions import ComposableNode

container = ComposableNodeContainer(
    name='my_container',
    namespace='',
    package='rclcpp_components',
    # Humble–Lyrical. Rolling has only `component_container`: use
    # executable='component_container', arguments=['--executor-type', 'multi-threaded']
    executable='component_container_mt',  # MultiThreadedExecutor
    composable_node_descriptions=[
        ComposableNode(
            package='my_robot_driver',
            plugin='my_robot_driver::DriverComponent',
            name='driver',
            parameters=[{'publish_rate': 100.0}],
        ),
        ComposableNode(
            package='my_robot_perception',
            plugin='my_robot_perception::DetectorComponent',
            name='detector',
        ),
    ],
)
```

### Runtime composition (dynamic loading)

```bash
# Start empty container
ros2 run rclcpp_components component_container

# Load a component
ros2 component load /ComponentManager my_robot_driver my_robot_driver::DriverComponent
```

### Container types

| Container | Distributions | Threads | Use case |
|---|---|---|---|
| `component_container` | Humble, Jazzy, Kilted, Lyrical, Rolling | Single (Lyrical/Rolling: `--executor-type`, `--isolated`) | Simple, all callbacks serial |
| `component_container_mt` | Humble, Jazzy, Kilted, Lyrical (deprecated wrapper) | Multi | Independent components need parallelism |
| `component_container_isolated` | Humble, Jazzy, Kilted, Lyrical (deprecated wrapper) | Multi + isolation | Each component gets its own executor |

`references/lifecycle-components.md` (section 6) lists the per-release executables
in full, including `component_container_events_cbg` and `component_container_event`.

## 7. Patterns by use case

### 7.1 Sensor driver node (Lifecycle)

```cpp
class SensorDriver : public rclcpp_lifecycle::LifecycleNode
{
  // on_configure: open serial port, allocate buffers
  // on_activate: start timer to poll sensor, begin publishing
  // on_deactivate: stop timer, stop publishing
  // on_cleanup: close serial port, free buffers
  // on_error: attempt recovery (e.g., re-init USB), log diagnostics
};
```

### 7.2 Lifecycle error recovery patterns

When a lifecycle node hits a fatal hardware error (e.g. USB disconnect), it should
transition itself to the `ErrorProcessing` state, attempt recovery, and either
recover back to `Unconfigured` or drop to `Finalized`.

```cpp
class RobustDriver : public rclcpp_lifecycle::LifecycleNode
{
public:
  RobustDriver() : LifecycleNode("robust_driver") {}

  // Normal read loop called by timer
  void read_hardware()
  {
    if (!device_.read()) {
      RCLCPP_ERROR(get_logger(), "Hardware failure! Requesting deactivation.");
      // 1. Deactivate timer
      timer_->cancel();

      // 2. Request deactivation via lifecycle service.
      // The lifecycle state machine will call on_deactivate(). To reach on_error(),
      // return CallbackReturn::ERROR from on_deactivate — the framework then
      // automatically invokes on_error(). You cannot directly trigger the error
      // transition; it is an internal transition driven by callback return values.
      this->trigger_transition(
        lifecycle_msgs::msg::Transition::TRANSITION_DEACTIVATE);
    }
  }

  // 3. The framework calls on_error
  CallbackReturn on_error(const rclcpp_lifecycle::State &) override
  {
    RCLCPP_INFO(get_logger(), "Attempting hardware reset...");
    device_.close();
    std::this_thread::sleep_for(std::chrono::seconds(2));

    if (device_.init()) {
      RCLCPP_INFO(get_logger(), "Recovery successful. Returning to Unconfigured.");
      return CallbackReturn::SUCCESS; // Transitions to Unconfigured
    }

    RCLCPP_FATAL(get_logger(), "Recovery failed. Hardware is dead.");
    return CallbackReturn::FAILURE; // Transitions to Finalized
  }
};
```

### Periodic controller node

```cpp
class Controller : public rclcpp::Node
{
  // Timer at control frequency (e.g., 500 Hz)
  // Subscription for sensor input
  // Publisher for actuator commands
  // MutuallyExclusive group for timer + subscription
  // Reentrant group for diagnostic publisher (non-critical)
};
```

### Event-driven processor

```cpp
class ImageProcessor : public rclcpp::Node
{
  // Subscription for images (drives processing)
  // No timer — work is triggered by incoming messages
  // Service for configuration changes
  // Action for long-running tasks (e.g., calibration)
};
```

## 8. Performance considerations

- **Avoid `shared_ptr` cycles:** Node → Subscription → Callback → Node.
  Use `weak_ptr` or capture `this` as raw pointer with guaranteed lifetime.
- **Pre-allocate messages** in real-time paths. Do not allocate in callbacks.
- **Use `EventsExecutor`** when the callback set is fixed and idle CPU usage matters (`StaticSingleThreadedExecutor` is deprecated).
- **Measure with `ros2 topic delay`** and **tracing** before optimizing.
- **Python GIL:** For CPU-bound Python nodes, use `ProcessPoolExecutor` for
  parallel computation, or rewrite the hot path in C++ as a component.
- **rclpy cost scales with delivered samples, not with topics:** every sample
  that reaches a Python subscription costs executor time whether or not the
  callback does anything (about 0.7 ms per sample on a Foxy Jetson, field
  measurement). For a pure pass-through path (relay, bridge, re-publisher) that
  nobody downstream consumes, `publisher.get_subscription_count()` can gate the
  upstream subscription on and off. Do **not** apply that to inputs the node
  uses for its own state, for recording, or for a safety monitor: those must
  keep flowing with zero downstream subscribers.
- **MultiThreadedExecutor starvation (EmSoft 2024):** A 2024 research paper
  ("Thread Carefully: Preventing Starvation in the ROS 2 Multi-Threaded
  Executor") identified a priority-inversion pattern where high-frequency timers
  can starve lower-priority subscription callbacks. The executor's ready-set
  evaluation favors timers that are perpetually ready, leaving subscriptions
  unable to acquire execution slots. Mitigation: assign subscriptions and timers
  to separate callback groups on separate executors via `add_callback_group()`
  (see the two-executor pattern in section 5), or use `EventsExecutor` which
  dispatches based on actual events and is not susceptible to this starvation
  pattern.

## 9. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| Callbacks stop firing | Blocking call in callback | Offload to thread, use async service calls |
| Segfault on shutdown | Accessing destroyed node in callback | Use `weak_from_this()`, check validity |
| Memory growing over time | Unbounded queue + slow subscriber | Use `KEEP_LAST` with depth, or process faster |
| Callbacks run serially despite MultiThreadedExecutor | All in default MutuallyExclusive group | Assign Reentrant callback group explicitly |
| Timer drifts under load | Wall timer + heavy callbacks | Use a dedicated callback group or reduce callback work |
| Intra-process not working | Missing `use_intra_process_comms(true)` or nodes not in same process | Enable in NodeOptions for all participating nodes; ensure they run in the same process (composition, same main(), etc.) |
| Service call deadlocks executor | Synchronous wait on the future inside the callback | Register a response callback (`async_send_request(request, cb)` / `call_async` + `add_done_callback`) and return; move the client to a separate group only for unavoidable synchronous waits. The done callback is not group-protected: lock the state it touches |
| rclpy node dies with `ValueError` on a log call | The severity of a log call is fixed per call site (`rcutils_logger.py`, Foxy and Humble): `log = logger.info if ok else logger.warning; log(...)` reuses one site with two severities | Write the two calls on separate lines, or use `logger.log(msg, severity)` with the severity as an argument |
| Cleanup skipped or run twice on SIGTERM | Handler raised into a callback or ran cleanup itself | Record the request in the handler; finish the spin; one idempotent cleanup (§1) |

---

**See also:** `references/realtime.md` for callback group strategies under real-time constraints, `references/lifecycle-components.md` for lifecycle executors and component composition, `references/communication.md` for QoS and intra-process communication patterns.
