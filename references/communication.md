# Communication Patterns

## Table of contents

1. Choosing the right pattern
2. Topics
3. Services
4. Actions
5. Custom interfaces
6. Type adapters (REP-2007)
7. Content-filtered topics (rclcpp: Humble+; rclpy: Jazzy+)
8. Service introspection (Jazzy+)
9. QoS deep dive
10. DDS configuration
11. Serialization and bandwidth
12. Common failures and fixes

---

## 1. Choosing the right pattern

| Criteria | Topic | Service | Action |
|---|---|---|---|
| Directionality | One-to-many broadcast | One-to-one request/response | One-to-one with feedback |
| Blocking | Non-blocking publish | Blocking (client waits) | Non-blocking (async) |
| Duration | Continuous stream | Quick computation (< 1s) | Long-running task (seconds+) |
| Cancelable | No | No | Yes |
| Feedback | No | No | Yes (periodic updates) |
| Typical use | Sensor data, state, commands | Parameter queries, mode set | Navigation, trajectory exec |

**Decision rule:**

- Data flows continuously → Topic
- Client needs a result from a specific request → Service
- Task takes time and client wants progress/cancellation → Action

## 2. Topics

### Publisher (C++)

```cpp
// Reliable, keep last 1 — for command topics
auto pub = create_publisher<geometry_msgs::msg::Twist>(
  "cmd_vel", rclcpp::QoS(1).reliable());

// Best effort, keep last 5 — for high-frequency sensor data
auto pub = create_publisher<sensor_msgs::msg::LaserScan>(
  "scan", rclcpp::SensorDataQoS());
```

### Subscriber with message filter

```cpp
#include <message_filters/subscriber.hpp>  // .h is deprecated and missing on Lyrical/Rolling
#include <message_filters/time_synchronizer.hpp>
#include <rclcpp/version.h>

// message_filters takes rmw_qos_profile_t on Humble/Jazzy (default: reliable) and
// rclcpp::QoS from Kilted; Lyrical and Rolling require an rclcpp::QoS argument.
#if RCLCPP_VERSION_MAJOR >= 29
const rclcpp::QoS qos = rclcpp::SensorDataQoS();
#else
const rmw_qos_profile_t qos = rmw_qos_profile_sensor_data;
#endif
message_filters::Subscriber<Image> image_sub(this, "camera/image", qos);
message_filters::Subscriber<CameraInfo> info_sub(this, "camera/info", qos);

// Queue size first, inputs connected after: the (sub1, sub2, queue) constructor
// is deprecated on Kilted and gone on Lyrical and Rolling, while Humble and Jazzy
// have no (queue, subs...) form; this pair works on all of them.
auto sync = std::make_shared<message_filters::TimeSynchronizer<Image, CameraInfo>>(10);
sync->connectInput(image_sub, info_sub);
sync->registerCallback(&MyNode::synced_callback, this);
```

### Latched topic equivalent (transient local)

```cpp
auto qos = rclcpp::QoS(1)
  .reliable()
  .transient_local();  // Late subscribers get the last published message

auto pub = create_publisher<nav_msgs::msg::OccupancyGrid>("map", qos);
```

## 3. Services

### Server (C++)

```cpp
auto srv = create_service<my_robot_interfaces::srv::SetMode>(
  "set_mode",
  [this](const std::shared_ptr<SetMode::Request> req,
         std::shared_ptr<SetMode::Response> res)
  {
    if (req->mode == "idle" || req->mode == "active") {
      current_mode_ = req->mode;
      res->success = true;
      res->message = "Mode set to " + req->mode;
    } else {
      res->success = false;
      res->message = "Unknown mode: " + req->mode;
    }
  });
```

### Client — async (preferred)

```cpp
#include <chrono>
#include <cinttypes>
#include <memory>
#include <string>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <my_robot_interfaces/srv/set_mode.hpp>

using SetMode = my_robot_interfaces::srv::SetMode;

class SetModeClient : public rclcpp::Node
{
public:
  SetModeClient()
  : Node("set_mode_client")
  {
    client_ = create_client<SetMode>("set_mode");
    timeout_timer_ = create_wall_timer(
      std::chrono::milliseconds(200), [this]() {drop_late_requests();});
  }

  // Sends the request and returns at once; the answer comes in the callback.
  // False: nothing was sent, so a later attempt is safe.
  bool request_mode(const std::string & mode)
  {
    if (!client_->service_is_ready()) {
      RCLCPP_WARN(get_logger(), "Service not available, nothing was sent");
      return false;
    }
    auto request = std::make_shared<SetMode::Request>();
    request->mode = mode;
    client_->async_send_request(request,
      [this, mode](rclcpp::Client<SetMode>::SharedFuture result) {
        const auto response = result.get();
        if (response->success) {
          RCLCPP_INFO(get_logger(), "Mode %s: %s", mode.c_str(), response->message.c_str());
        } else {
          RCLCPP_ERROR(get_logger(), "Mode %s refused: %s", mode.c_str(), response->message.c_str());
        }
      });
    return true;
  }

private:
  // An answer that never comes calls no callback, and rclcpp keeps the request
  // until it is removed. The age is measured with the system clock.
  void drop_late_requests()
  {
    std::vector<int64_t> dropped;
    client_->prune_requests_older_than(std::chrono::system_clock::now() - kTimeout, &dropped);
    for (const int64_t id : dropped) {
      RCLCPP_ERROR(get_logger(), "Request %" PRId64 ": no answer, the mode is unknown", id);
    }
  }

  static constexpr std::chrono::seconds kTimeout{2};
  rclcpp::Client<SetMode>::SharedPtr client_;
  rclcpp::TimerBase::SharedPtr timeout_timer_;
};
```

- **Keep the client in a member.** The callback group and the executor hold a client
  only through weak pointers. A client in a local variable is gone when the function
  returns, and its callback never runs.
- **No answer does not mean "not done".** The server may have changed the mode and
  only the answer was lost. Read the state back before you decide, and send the
  request again only if the server may safely do it twice.
- **The callbacks use `this`.** The node owns the client, so no callback is left when
  the node is gone. Do not destroy the node while another thread spins it: stop that
  executor or remove the node from it first.
- `wait_for_service(timeout)` blocks. Use it before the node is spinning, not in a
  callback.

**Prefer an asynchronous request and return from the callback.** Waiting inside a
mutually exclusive callback group can prevent the response callback from running,
even with a multithreaded executor. A synchronous wait is not universally a
deadlock: separate callback groups and enough workers can allow progress. Verify
the actual groups, worker count, timeout, and cleanup rather than assuming either
that every wait deadlocks or that adding threads alone fixes it.

## 4. Actions

### Server (C++)

The example below is a complete node. Its policy, which you can change, is:

- **One goal at a time.** `handle_goal` rejects a new goal while one is pending
  or running, and after `stop()`. Queueing or preempting are alternatives you
  must choose and implement explicitly.
- **The worker thread owns every terminal call** (`succeed`, `canceled`,
  `abort`). The only exception is `handle_accepted`, which aborts a goal that
  arrives after `stop()`.
- **While the outcome is undecided, each cycle checks in order:** an accepted
  cancel (the goal is CANCELING), then `stop()` or shutdown, then whether the
  target was reached. A decided outcome is never changed.
- **Cancel and completion decide under one mutex.** rclcpp moves the goal to
  CANCELING only after `handle_cancel` returns, and rcl also allows
  CANCELING → SUCCEEDED, so ordering the `if` checks alone does not settle a
  race. Here `handle_cancel` rejects a cancel that arrives after the worker
  decided, and once a cancel is accepted the worker never reports success.

```cpp
#include <chrono>
#include <condition_variable>
#include <memory>
#include <mutex>
#include <thread>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <my_robot_interfaces/action/move_to_position.hpp>

using MoveToPosition = my_robot_interfaces::action::MoveToPosition;
using GoalHandle = rclcpp_action::ServerGoalHandle<MoveToPosition>;

class MoveToPositionServer : public rclcpp::Node
{
public:
  MoveToPositionServer()
  : Node("move_to_position_server")
  {
    server_ = rclcpp_action::create_server<MoveToPosition>(
      this, "move_to_position",
      [this](const rclcpp_action::GoalUUID &, std::shared_ptr<const MoveToPosition::Goal> goal) {
        return handle_goal(*goal);
      },
      [this](const std::shared_ptr<GoalHandle> goal_handle) {
        return handle_cancel(goal_handle);
      },
      [this](const std::shared_ptr<GoalHandle> goal_handle) {
        handle_accepted(goal_handle);
      });
    start();
  }

  // Plain Node: start in the constructor, stop in the destructor.
  // LifecycleNode: call start() in on_activate() and stop() in on_deactivate().
  ~MoveToPositionServer() override
  {
    stop();
  }

  void start()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (worker_.joinable()) {
      return;
    }
    stopping_ = false;
    worker_ = std::thread([this]() {worker_loop();});
  }

  // Aborts the pending or running goal and joins the worker. Never call it
  // from the worker thread.
  void stop()
  {
    {
      std::lock_guard<std::mutex> lock(mutex_);
      stopping_ = true;
    }
    cv_.notify_all();
    if (worker_.joinable()) {
      worker_.join();
    }
  }

private:
  enum class Outcome { Running, Succeeded, Canceled, Aborted };

  struct Job
  {
    std::shared_ptr<GoalHandle> handle;
    bool cancel_requested{false};  // handle_cancel returned ACCEPT
    bool decided{false};           // terminal outcome chosen; never changes
  };

  rclcpp_action::GoalResponse handle_goal(const MoveToPosition::Goal & goal)
  {
    if (goal.target_position.z < 0) {
      return rclcpp_action::GoalResponse::REJECT;
    }
    std::lock_guard<std::mutex> lock(mutex_);
    if (stopping_ || busy_) {
      return rclcpp_action::GoalResponse::REJECT;
    }
    busy_ = true;  // released when this goal's outcome is decided
    return rclcpp_action::GoalResponse::ACCEPT_AND_EXECUTE;
  }

  rclcpp_action::CancelResponse handle_cancel(const std::shared_ptr<GoalHandle> & goal_handle)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    for (const auto & job : {active_, pending_}) {
      if (job && job->handle == goal_handle && !job->decided) {
        job->cancel_requested = true;
        return rclcpp_action::CancelResponse::ACCEPT;
      }
    }
    return rclcpp_action::CancelResponse::REJECT;  // unknown or already decided
  }

  // Runs on the executor thread: hand the goal to the worker and return.
  void handle_accepted(const std::shared_ptr<GoalHandle> & goal_handle)
  {
    auto job = std::make_shared<Job>();
    job->handle = goal_handle;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      if (!stopping_) {
        pending_ = job;
        cv_.notify_one();
        return;
      }
      job->decided = true;  // stop() ran between handle_goal and here
      busy_ = false;
    }
    abort_if_active(goal_handle);
  }

  void worker_loop()
  {
    std::unique_lock<std::mutex> lock(mutex_);
    while (true) {
      cv_.wait(lock, [this]() {return stopping_ || pending_ != nullptr;});
      if (!pending_) {
        return;  // stopping and nothing left to finish
      }
      active_ = std::move(pending_);
      auto job = active_;
      lock.unlock();
      execute(*job);  // a goal taken after stop() is aborted on its first cycle
      lock.lock();
      active_.reset();
    }
  }

  void execute(Job & job)
  {
    auto feedback = std::make_shared<MoveToPosition::Feedback>();
    try {
      while (true) {
        const Outcome outcome = decide(job);
        if (outcome != Outcome::Running) {
          report(job.handle, outcome);
          return;
        }
        feedback->progress = compute_progress();
        job.handle->publish_feedback(feedback);
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
      }
    } catch (const std::exception & e) {
      RCLCPP_ERROR(get_logger(), "Goal execution failed: %s", e.what());
      {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!job.decided) {
          job.decided = true;
          busy_ = false;
        }
      }
      abort_if_active(job.handle);
    }
  }

  // The only place the outcome is chosen. Holding mutex_ orders it against
  // handle_cancel; at_target() is read before taking the lock.
  Outcome decide(Job & job)
  {
    const bool reached = at_target();
    std::lock_guard<std::mutex> lock(mutex_);
    Outcome outcome = Outcome::Running;
    if (job.cancel_requested && job.handle->is_canceling()) {
      outcome = Outcome::Canceled;
    } else if (stopping_ || !rclcpp::ok()) {
      outcome = Outcome::Aborted;
    } else if (job.cancel_requested) {
      outcome = Outcome::Running;  // CANCELING follows once handle_cancel returns
    } else if (reached) {
      outcome = Outcome::Succeeded;
    }
    if (outcome != Outcome::Running) {
      job.decided = true;
      busy_ = false;  // released before the terminal call, so a follow-up goal is accepted
    }
    return outcome;
  }

  void report(const std::shared_ptr<GoalHandle> & goal_handle, Outcome outcome)
  {
    auto result = std::make_shared<MoveToPosition::Result>();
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
      abort_if_active(goal_handle);  // no-op if the goal is already terminal
    }
  }

  void abort_if_active(const std::shared_ptr<GoalHandle> & goal_handle)
  {
    try {
      if (goal_handle->is_active()) {
        goal_handle->abort(std::make_shared<MoveToPosition::Result>());
      }
    } catch (const std::exception & e) {
      RCLCPP_ERROR(get_logger(), "Abort failed: %s", e.what());
    }
  }

  // Provided by the motion layer (a mock or simulation in tests).
  bool at_target();
  double compute_progress();

  rclcpp_action::Server<MoveToPosition>::SharedPtr server_;
  std::mutex mutex_;
  std::condition_variable cv_;
  std::shared_ptr<Job> pending_;  // accepted, not yet taken by the worker
  std::shared_ptr<Job> active_;   // being executed by the worker
  bool busy_{false};
  bool stopping_{true};
  std::thread worker_;
};
```

`stop()` reports every unfinished goal itself instead of leaving it to
`ServerGoalHandle`'s destructor, whose behaviour differs by release: Humble,
Jazzy and Kilted cancel such a goal and do not catch the exception if that
fails; Lyrical and Rolling abort it when it is executing or canceling and
otherwise cancel it, catching errors. `abort()` and `canceled()` only report a
result to the client. They do not stop actuators: stopping motion belongs to a
separate stop path in the motion layer (see `references/safety-estop.md`), and
the example is meant to be exercised against a mock or simulation.

### Client (C++)

The client follows one goal at a time and says `Unknown` when it cannot know how the
goal ended.

```cpp
#include <chrono>
#include <memory>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <my_robot_interfaces/action/move_to_position.hpp>

using MoveToPosition = my_robot_interfaces::action::MoveToPosition;

// All callbacks are in the default MutuallyExclusive group of the node and never
// run at the same time. Call the public functions from this group as well, or
// before the node is spinning.
class MoveToPositionClient : public rclcpp::Node
{
public:
  using GoalHandle = rclcpp_action::ClientGoalHandle<MoveToPosition>;
  enum class State { Idle, Sent, Accepted, Rejected, Succeeded, Aborted, Canceled, Unknown };

  MoveToPositionClient()
  : Node("move_to_position_client")
  {
    client_ = rclcpp_action::create_client<MoveToPosition>(this, "move_to_position");
    deadline_timer_ = create_wall_timer(
      std::chrono::milliseconds(200), [this]() {check_deadline();});
  }

  State state() const {return state_;}

  // False: nothing was sent.
  bool send_goal(const MoveToPosition::Goal & goal)
  {
    if (state_ == State::Sent || state_ == State::Accepted || state_ == State::Unknown) {
      RCLCPP_WARN(get_logger(), "The last goal may still run, nothing was sent");
      return false;
    }
    if (!client_->action_server_is_ready()) {
      RCLCPP_WARN(get_logger(), "Action server not available, nothing was sent");
      return false;
    }
    auto options = rclcpp_action::Client<MoveToPosition>::SendGoalOptions();
    options.goal_response_callback =
      [this](const GoalHandle::SharedPtr & handle) {on_goal_response(handle);};
    options.feedback_callback =
      [this](auto, const auto & feedback) {
        RCLCPP_INFO(get_logger(), "Progress: %.1f%%", feedback->progress);
      };
    options.result_callback =
      [this](const GoalHandle::WrappedResult & result) {on_result(result);};
    cancel_wanted_ = false;
    client_->async_send_goal(goal, options);
    follow(State::Sent, kResponseTimeout);
    return true;
  }

  // Asks the server to cancel the goal, now or as soon as it accepts the goal.
  // This is a request: the goal has ended when state() says so, not before.
  void cancel_goal()
  {
    cancel_wanted_ = true;
    if (handle_) {
      client_->async_cancel_goal(handle_);
    }
  }

  // Ends Unknown. Call it only after you have made sure that the robot does not
  // follow the old goal any more. The new client gets no answer to that goal.
  void forget_unknown_goal()
  {
    if (state_ == State::Unknown) {
      handle_.reset();
      client_ = rclcpp_action::create_client<MoveToPosition>(this, "move_to_position");
      state_ = State::Idle;
    }
  }

private:
  // A rejected goal has no handle, and result_callback is never called for it.
  // Do not call send_goal() here: on Humble and Jazzy rclcpp holds a lock during
  // this callback, and sending a goal waits for the same lock forever.
  void on_goal_response(const GoalHandle::SharedPtr & handle)
  {
    if (!handle) {
      RCLCPP_ERROR(get_logger(), "Goal rejected");
      state_ = State::Rejected;
      return;
    }
    RCLCPP_INFO(get_logger(), "Goal accepted");
    handle_ = handle;
    follow(State::Accepted, kGoalTimeout);
    if (cancel_wanted_) {
      cancel_goal();
    }
  }

  void on_result(const GoalHandle::WrappedResult & result)
  {
    handle_.reset();  // ended
    switch (result.code) {
      case rclcpp_action::ResultCode::SUCCEEDED:
        RCLCPP_INFO(get_logger(), "Reached target");
        state_ = State::Succeeded;
        break;
      case rclcpp_action::ResultCode::ABORTED:
        RCLCPP_ERROR(get_logger(), "Goal aborted");
        state_ = State::Aborted;
        break;
      case rclcpp_action::ResultCode::CANCELED:
        RCLCPP_WARN(get_logger(), "Goal canceled");
        state_ = State::Canceled;
        break;
      default:  // the server does not know the goal, for example after its restart
        RCLCPP_ERROR(get_logger(), "The server cannot tell how the goal ended");
        state_ = State::Unknown;
        break;
    }
  }

  void follow(State state, std::chrono::seconds timeout)
  {
    state_ = state;
    deadline_ = std::chrono::steady_clock::now() + timeout;
  }

  // The robot may still follow the goal, so it is canceled, also when it is accepted
  // later. An answer that comes later still ends Unknown.
  void check_deadline()
  {
    if ((state_ == State::Sent || state_ == State::Accepted) &&
      std::chrono::steady_clock::now() > deadline_)
    {
      RCLCPP_ERROR(get_logger(), "No answer from the action server, the goal may still run");
      state_ = State::Unknown;
      cancel_goal();
    }
  }

  static constexpr std::chrono::seconds kResponseTimeout{2};
  static constexpr std::chrono::seconds kGoalTimeout{60};  // longer than the longest motion
  State state_{State::Idle};
  std::chrono::steady_clock::time_point deadline_{};
  bool cancel_wanted_{false};
  GoalHandle::SharedPtr handle_;  // of the goal that runs
  rclcpp_action::Client<MoveToPosition>::SharedPtr client_;
  rclcpp::TimerBase::SharedPtr deadline_timer_;
};
```

- The client is a member for the same reason as in section 3. With a local variable
  the robot still gets the goal, but neither the acceptance nor the result arrives.
- `Rejected` means that the server does not run this goal. `Aborted` and `Canceled`
  say how the goal ended, not where the robot is. No result code is a proof that
  the robot stands still.
- **Do not send an `Unknown` goal again on your own.** The first one may still run.
  The class has asked for a cancel by then, but a server that does not answer may not
  have received it. Check the motion itself, then decide.
- Right after the start `send_goal()` returns `false` until the server is discovered.
  Call it again from a timer instead of waiting in the constructor.

## 5. Custom interfaces

### Message definition (.msg)

```text
# my_robot_interfaces/msg/RobotStatus.msg
std_msgs/Header header
string robot_id
uint8 mode                    # 0=IDLE, 1=ACTIVE, 2=ERROR
float64 battery_voltage
float64 cpu_temperature
geometry_msgs/Pose current_pose
bool emergency_stop_active
```

### Service definition (.srv)

```text
# my_robot_interfaces/srv/SetMode.srv
string mode
bool force
---
bool success
string message
```

### Action definition (.action)

```text
# my_robot_interfaces/action/MoveToPosition.action
# Goal
geometry_msgs/Point target_position
float64 max_velocity
---
# Result
bool success
float64 total_distance
float64 total_time
---
# Feedback
float64 progress
geometry_msgs/Point current_position
float64 distance_remaining
```

**Interface design rules:**

- Use existing `std_msgs`, `geometry_msgs`, `sensor_msgs` types when possible
- Add a `Header` field to any message that represents a measurement in time
- Use fixed-size arrays when the length is known; variable arrays otherwise
- Use enums via `uint8` constants with named values in comments
- Put interfaces in a dedicated `*_interfaces` package

## 6. Type adapters (REP-2007)

Type adapters (introduced in REP-2007, available in rclcpp Humble+) allow nodes to
work natively with custom C++ types (e.g., `cv::Mat`, `Eigen::Matrix3d`) while ROS
handles serialization to standard message types automatically. The middleware never
sees the custom type -- it only serializes the ROS message. This eliminates manual
conversion boilerplate and enables zero-copy intra-process transfer of custom types.

**Note:** Type adapters are a C++ (rclcpp) feature only. They are not available in rclpy.

### TypeAdapter specialization

```cpp
#include <stdexcept>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp/type_adapter.hpp>
#include <sensor_msgs/msg/image.hpp>
#if __has_include(<cv_bridge/cv_bridge.hpp>)
#include <cv_bridge/cv_bridge.hpp>
#else
#include <cv_bridge/cv_bridge.h>  // Humble (cv_bridge 3.2) has only the .h header
#endif

// CvImage keeps the stamp, the frame and the encoding beside the pixels; a bare
// cv::Mat has none of them, so its adapter could only make them up.
template<>
struct rclcpp::TypeAdapter<cv_bridge::CvImage, sensor_msgs::msg::Image>
{
  using is_specialized = std::true_type;
  using custom_type = cv_bridge::CvImage;
  using ros_message_type = sensor_msgs::msg::Image;

  static void convert_to_ros_message(const custom_type & source, ros_message_type & destination)
  {
    if (source.image.type() != cv_bridge::getCvType(source.encoding)) {
      throw std::invalid_argument("cv::Mat type does not match encoding " + source.encoding);
    }
    source.toImageMsg(destination);  // also packs the rows of a crop or a padded cv::Mat
  }
  static void convert_to_custom(const ros_message_type & source, custom_type & destination)
  {
    // Checks step and data size, and converts rgb8 and other color encodings
    destination = *cv_bridge::toCvCopy(source, "bgr8");
  }
};

// Define a convenient alias for the adapted type
using AdaptedImage = rclcpp::TypeAdapter<cv_bridge::CvImage, sensor_msgs::msg::Image>;
```

Two things to keep in mind:

- `convert_to_custom()` runs before your callback. What it throws (here for a `16UC1`
  depth image or a wrong `step`) leaves `spin()`, and no `try` in the callback catches it.
- `RCLCPP_USING_CUSTOM_TYPE_AS_ROS_MESSAGE_TYPE(cv_bridge::CvImage, sensor_msgs::msg::Image);`
  after the adapter only adds a shorter spelling: `create_publisher<cv_bridge::CvImage>`.

### Using the adapted type in a node

```cpp
// On the wire this node receives and sends sensor_msgs::msg::Image.
class ImageProcessingNode : public rclcpp::Node
{
public:
  ImageProcessingNode() : Node("image_processor")
  {
    pub_ = create_publisher<AdaptedImage>("output_image", 10);
    // Best effort connects to best-effort and to reliable cameras
    sub_ = create_subscription<AdaptedImage>(
      "input_image", rclcpp::SensorDataQoS(),
      [this](const cv_bridge::CvImage & input) {
        // The result belongs to the time and the frame of its input image
        cv_bridge::CvImage output(input.header, input.encoding);
        cv::GaussianBlur(input.image, output.image, cv::Size(5, 5), 0);
        pub_->publish(output);
      });
  }

private:
  rclcpp::Publisher<AdaptedImage>::SharedPtr pub_;
  rclcpp::Subscription<AdaptedImage>::SharedPtr sub_;
};
```

**Performance note:** When combined with intra-process communication
(`rclcpp::NodeOptions().use_intra_process_comms(true)`), type adapters can
eliminate serialization and `cv_bridge` conversion for nodes in the same
process. Whether the underlying `cv::Mat` buffer is actually shared rather
than copied follows the intra-process rules: publish as `unique_ptr`, and
copies may still occur depending on callback type, subscriber count, and QoS
(see `references/nodes-executors.md`).

**Industry reference:** NVIDIA NITROS (Isaac ROS 4.x and earlier) built on type
adaptation and type negotiation to keep data on the GPU between accelerated nodes.
Isaac ROS 5.0 removed it in favor of `rosidl::Buffer`, described next.

### GPU-resident fields with `rosidl::Buffer` (Lyrical+)

A type adapter changes the type a callback sees; `rosidl::Buffer` changes where a
field's bytes live. In Lyrical C++, `uint8[]` fields are generated as
`rosidl::Buffer<uint8_t>` instead of `std::vector<uint8_t>`, while the `.msg` file
(for example `sensor_msgs/msg/Image`) stays the same. With the default CPU backend
the field converts implicitly to the vector that most existing code expects.
Backend plugins, such as the CUDA backend from `ros2/rosidl_buffer_backends`, can
keep the bytes in device memory. The type by itself does not guarantee zero-copy,
and the mechanism covers topics only; services and actions serialize as before.
The Lyrical how-to names `rmw_fastrtps_cpp` as the first supported RMW, the
release notes also list `rmw_zenoh_cpp`, and other RMWs deliver CPU data — verify
against the installed version.

- **Choosing the API:** start with the standard message API or a conversion package
  for the data model. Use the CUDA backend directly only when custom CUDA code needs
  device pointers or explicit control of streams, synchronization, allocation, or
  lifetime. Its API lives in `cuda_buffer/cuda_buffer_api.hpp` (namespace
  `cuda_buffer_backend`; verify against the installed version):
  `allocate_buffer(count)` returns a device-backed `rosidl::Buffer<uint8_t>`;
  `from_output_buffer(buffer, stream)` and `from_input_buffer(buffer, stream)`
  both take the `cudaStream_t` the work runs on and return a `WriteHandle` or
  `ReadHandle`, whose `get_ptr()` gives `uint8_t*` or a read-only
  `const uint8_t*`; `to_buffer(src, bytes, write_handle, stream, kind)` copies
  into a write handle. A read handle waits for the publisher's write event, and
  each handle records its own event on that stream when it is destroyed. There
  is no public release call, so keep the handle in scope until the work that
  uses its pointer is queued on the stream. None of these calls implies
  zero-copy: `to_buffer` copies, `from_input_buffer` copies host-to-device when
  the received field is CPU-backed, and `from_output_buffer` on a CPU-backed
  field writes into a newly allocated device buffer, returned by the handle's
  `get_promoted_buffer()`, that must be put back into the message before
  publishing. Never write through a pointer obtained on the subscriber side, and
  do not cache a raw pointer once its handle or message is gone. Backend APIs are
  C++-only; Python sees the field as bytes.
  `tensor_msgs/msg/ExperimentalTensor` and `torch_conversions` are experimental.
- **Opt-in and fallback:** a publisher does not advertise backends; it publishes
  once, with whatever backend the buffer holds. A subscription receives non-CPU data
  only when `acceptable_buffer_backends` (`rclcpp::SubscriptionOptions`, or the
  rclpy keyword) accepts that backend: a comma-separated list such as `"cuda"`, or
  `"any"` for every backend installed in the process. The default `"cpu"` is CPU
  only, and CPU stays acceptable whatever the value, so every other peer is
  serialized through CPU. A subscriber missing the backend plugin or its
  descriptor package falls back to CPU, and the RMW backend loader logs a warning;
  both endpoints need those components for GPU transport. A backend may also
  decline a peer it cannot serve and use CPU serialization for it — whether that
  fallback is logged depends on the backend, so check the received backend type.
  The CUDA backend serves intra-process peers and inter-process peers on the same
  host, GPU, and user; inter-host peers get CPU. Its zero-copy path targets live
  samples on volatile topics — the CUDA backend does not support a
  transient-local zero-copy path.
  Branch on `msg->data.get_backend_type()` and keep both paths correct. A consumer
  that supports CPU fallback must not drop CPU-backed frames, even with a warning:
  process them on the CPU, or promote them with `from_input_buffer`, which costs a
  host-to-device copy, and count those frames as fallback, not zero-copy. A consumer
  that is explicitly GPU-only may reject CPU-backed frames instead, but must
  document that limitation.
- **Not a fallback:** a publisher/subscriber RMW mismatch or incompatible QoS can
  prevent the connection itself. Diagnose those as discovery or QoS faults
  (section 9), not as a backend downgrade.
- **CPU-only data:** prefer the plain message API. Within one process use
  intra-process communication, adding a type adapter when a custom C++ type is
  needed. Across processes, whether bytes are copied or serialized depends on the
  RMW, shared-memory transport, loaned-message support, and the message type.
- **Verifying the path:** treat this as a diagnostic procedure; no single
  observation proves zero-copy. CUDA being available, or calling `.cuda()` on
  received data, says nothing about how it travelled — the call itself may copy.
  Device pointer values are process-local, so comparing them across processes
  proves nothing. Run publisher and subscriber as separate processes on the
  production RMW, check `get_backend_type()` on the receiver and the log for
  fallback warnings, and profile every participating process. Nsight Systems CUDA
  tracing shows CUDA memory transfers such as host-to-device copies; ordinary
  CPU-to-CPU copies are not part of that trace, so investigate them separately
  with CPU-side profiling, and add explicit instrumentation at the copy sites
  when per-message copy counts or byte volumes are required. NVTX ranges can mark
  the transport and content-check segments but do not count CPU copies. Report the
  transport segment (publish to the consumer's read handle) separately from any
  content check: a consumer that copies payloads to the host to verify them, as
  the upstream integration tests do, adds copies that belong to the check —
  record them on their own line instead of dropping them or charging them to
  transport. Then attach a CPU-only subscriber and confirm it still receives
  correct data.

## 7. Content-filtered topics (rclcpp: Humble+; rclpy: Jazzy+)

Content-filtered topics allow subscribers to receive only messages matching a
filter expression. The filter is applied by the RMW implementation, so support
depends on the RMW, not on the client library: where it is not supported, the
subscription is still created and **every message is delivered**. Check
`is_cft_enabled()` after creating the subscription, and keep the condition in the
callback when the filter is an optimization rather than a guarantee.

### Basic API

```cpp
auto options = rclcpp::SubscriptionOptions();
// SQL-like filter expression with positional parameters
// Filter on top-level fields of the message type only
options.content_filter_options.filter_expression = "temperature > %0";
options.content_filter_options.expression_parameters = {"80.0"};

auto sub = create_subscription<sensor_msgs::msg::Temperature>(
  "diagnostics/temperature", rclcpp::SensorDataQoS(),
  [this](const sensor_msgs::msg::Temperature::SharedPtr msg) {
    // The RMW may ignore the filter (see the table below): re-check the condition.
    if (msg->temperature <= 80.0) {
      return;
    }
    RCLCPP_WARN(get_logger(), "High engine temperature: %.1f", msg->temperature);
  },
  options);
```

**Limitation:** Content filters support dot-notation for nested fields (e.g.,
`header.frame_id`) but cannot filter on array elements (e.g., `status[0].level`
inside `DiagnosticArray`). Support for nested fields may vary by RMW implementation.

### Practical example: filtering by string field

```cpp
auto options = rclcpp::SubscriptionOptions();
// Only receive messages from a specific frame
options.content_filter_options.filter_expression = "header.frame_id = %0";
options.content_filter_options.expression_parameters = {"'base_link'"};

auto sub = create_subscription<sensor_msgs::msg::Imu>(
  "/imu", rclcpp::SensorDataQoS(),
  [this](const sensor_msgs::msg::Imu::SharedPtr msg) {
    if (msg->header.frame_id != "base_link") {
      return;  // the RMW did not apply the filter
    }
    RCLCPP_INFO(get_logger(), "Received filtered IMU from %s",
                msg->header.frame_id.c_str());
  },
  options);
```

### rclpy (Jazzy+)

```python
from rclpy.subscription_content_filter_options import ContentFilterOptions
from sensor_msgs.msg import Temperature


def on_temperature(msg):
    if msg.temperature <= 80.0:
        return  # the RMW did not apply the filter
    node.get_logger().warning(f'High engine temperature: {msg.temperature:.1f}')


sub = node.create_subscription(
    Temperature, 'diagnostics/temperature', on_temperature, 10,
    content_filter_options=ContentFilterOptions(
        filter_expression='temperature > %0', expression_parameters=['80.0']))
if not sub.is_cft_enabled:
    node.get_logger().warning('Content filter not applied by this RMW')
```

Humble's rclpy has no `content_filter_options` parameter.

### Checking content filter support at runtime

```cpp
auto sub = create_subscription<MyMsg>("topic", 10, callback, options);
if (!sub->is_cft_enabled()) {
  RCLCPP_WARN(get_logger(),
    "Content filter not supported by this RMW implementation — "
    "falling back to application-level filtering");
}
```

**RMW implementation support** (read from each release's source):

| RMW implementation | Content filter | Source checked |
|---|---|---|
| `rmw_fastrtps_cpp` | Supported | Humble, Jazzy, Kilted, Lyrical, Rolling |
| `rmw_fastrtps_dynamic_cpp` | Not supported | Humble, Jazzy, Kilted, Lyrical (not released for Rolling) |
| `rmw_connextdds` | Supported | Humble, Jazzy, Kilted, Lyrical, Rolling |
| `rmw_cyclonedds_cpp` | Not supported | Humble, Jazzy, Kilted, Lyrical, Rolling |
| `rmw_zenoh_cpp` | Not supported | Humble, Jazzy, Kilted, Lyrical, Rolling |

"Not supported" means `is_cft_enabled()` returns false and every message arrives.

## 8. Service introspection (Jazzy+)

Service introspection allows monitoring service request/response pairs without
modifying the server or client code. This is useful for debugging, logging,
compliance auditing, and building service-level observability tools.

### Command-line usage

Introspection is off until the node turns it on. The parameter below belongs to
the `demo_nodes_cpp` demo node, which declares it and calls
`configure_introspection()` when it changes; it is not a library parameter, so
your own node needs its own switch (see "Switching at runtime" below).

```bash
# Jazzy+ (ros2 service echo is not available on Humble)
ros2 run demo_nodes_cpp introspection_service
ros2 param set /introspection_service service_configure_introspection contents

# Echo the request/response events published on /add_two_ints/_service_event
ros2 service echo /add_two_ints

# Values of the demo parameter:
#   disabled  — no introspection (the demo's default)
#   metadata  — publish only metadata (timestamps, client/server IDs)
#   contents  — publish full request/response contents
```

### Programmatic configuration

```cpp
#include <rclcpp/rclcpp.hpp>

class IntrospectableServer : public rclcpp::Node
{
public:
  IntrospectableServer() : Node("introspectable_server")
  {
    // Keep the service in a member: its callback group holds only a weak
    // pointer, so a local `auto srv` would be destroyed when the constructor
    // returns.
    srv_ = create_service<example_interfaces::srv::AddTwoInts>(
      "add_two_ints",
      [](const std::shared_ptr<example_interfaces::srv::AddTwoInts::Request> req,
         std::shared_ptr<example_interfaces::srv::AddTwoInts::Response> res) {
        res->sum = req->a + req->b;
      });

    // Jazzy+: RCL_SERVICE_INTROSPECTION_OFF, _METADATA or _CONTENTS
    srv_->configure_introspection(
      get_clock(), rclcpp::SystemDefaultsQoS(), RCL_SERVICE_INTROSPECTION_CONTENTS);
  }

private:
  rclcpp::Service<example_interfaces::srv::AddTwoInts>::SharedPtr srv_;
};
```

rclpy (Jazzy+) has the same call on the service object:

```python
from rclpy.qos import qos_profile_system_default
from rclpy.service_introspection import ServiceIntrospectionState

srv.configure_introspection(
    node.get_clock(), qos_profile_system_default, ServiceIntrospectionState.CONTENTS)
```

### Switching at runtime

To switch introspection from the command line, do what the demo node does:
declare a string parameter and call `configure_introspection()` from a
post-set parameters callback (`add_post_set_parameters_callback`), mapping
`disabled`, `metadata` and `contents` to `RCL_SERVICE_INTROSPECTION_OFF`,
`RCL_SERVICE_INTROSPECTION_METADATA` and `RCL_SERVICE_INTROSPECTION_CONTENTS`.

### Use cases

- **Debugging:** Observe exact request/response payloads without inserting logging into
  service code.
- **Compliance auditing:** Record all service interactions for regulatory or safety review.
- **Performance monitoring:** Measure service latency by comparing request and response
  timestamps.
- **Testing:** Verify service behavior by capturing interactions during integration tests.

## 9. QoS deep dive

### QoS compatibility matrix

With a DDS middleware (Fast DDS, Cyclone DDS, Connext) publisher and subscriber
must have compatible QoS settings or the connection silently fails.
`rmw_zenoh_cpp` is different: it has no incompatible QoS, any publisher
matches any subscription, and no incompatible-QoS event is raised (see the
note below the table).

| Publisher | Subscriber | Compatible? |
|---|---|---|
| RELIABLE | RELIABLE | Yes |
| RELIABLE | BEST_EFFORT | Yes |
| BEST_EFFORT | RELIABLE | **No** — subscriber demands reliability publisher cannot guarantee |
| BEST_EFFORT | BEST_EFFORT | Yes |
| TRANSIENT_LOCAL | TRANSIENT_LOCAL | Yes |
| TRANSIENT_LOCAL | VOLATILE | Yes — connects, but delivers no history. A late-joining subscriber that needs the last sample (map, static TF, a latched plan) must request TRANSIENT_LOCAL itself |
| VOLATILE | TRANSIENT_LOCAL | **No** — subscriber expects history publisher does not retain |

The table was checked on Kilted against the running middleware: 339 pairs of
reliability, durability, deadline, liveliness and lease on Fast DDS 3.2 and on
Cyclone DDS 0.10 connected exactly where the rules say, and every pair that
did not connect raised the incompatible-QoS event on both sides. Three things
the table does not show:

- **A late joiner needs RELIABLE as well.** TRANSIENT_LOCAL on both sides
  delivers the retained sample only when both are also RELIABLE. A
  BEST_EFFORT + TRANSIENT_LOCAL subscription connects, receives new samples
  and never receives the one published before it started, on Fast DDS and on
  Cyclone DDS alike. A map, `/tf_static` or `/robot_description` subscribed
  with a sensor-data profile is the usual way to hit this.
- **On `rmw_zenoh_cpp` every pair connects**, including BEST_EFFORT →
  RELIABLE and VOLATILE → TRANSIENT_LOCAL, and a TRANSIENT_LOCAL subscription
  of a TRANSIENT_LOCAL publisher gets the retained sample whatever its
  reliability. A graph that depends on an incompatibility to keep two
  endpoints apart behaves differently after a switch of middleware.
- **`rmw_zenoh_cpp` does not implement DEADLINE or LIFESPAN and supports only
  AUTOMATIC liveliness.** A watchdog built on the deadline-missed or
  liveliness event does not fire there; give it its own timer.

`scripts/qos_checker.py --dds-vendor zenoh` prints these differences for a
given pair.

### QoS profiles for common scenarios

```cpp
// Sensor data — tolerate drops, minimize latency
auto sensor_qos = rclcpp::SensorDataQoS();
// Equivalent to: best_effort, volatile, keep_last(5)

// Reliable commands — every message must arrive
auto cmd_qos = rclcpp::QoS(1).reliable();

// Map-like data — late joiners get the last map
auto map_qos = rclcpp::QoS(1).reliable().transient_local();

// Diagnostics — moderate buffer, reliable
auto diag_qos = rclcpp::QoS(10).reliable();

// Custom profile with deadline
auto custom_qos = rclcpp::QoS(1)
  .reliable()
  .deadline(std::chrono::milliseconds(100));  // Warn if no message in 100ms
```

### DEADLINE policy

The DEADLINE policy triggers an event when no message arrives within the specified
duration. Use it for safety-critical topics where stale data must be detected.

```cpp
// Publisher declares it will publish at least every 100ms
auto pub_qos = rclcpp::QoS(1).reliable()
  .deadline(std::chrono::milliseconds(100));
auto pub = create_publisher<sensor_msgs::msg::Imu>("imu", pub_qos);

// Subscriber expects a message at least every 100ms
// If no message arrives within 100ms, a RequestedDeadlineMissed event fires
auto sub_qos = rclcpp::QoS(1).reliable()
  .deadline(std::chrono::milliseconds(100));
auto sub = create_subscription<sensor_msgs::msg::Imu>(
  "imu", sub_qos, callback);
```

### LIFESPAN policy

The LIFESPAN policy discards messages that are older than the specified duration
before delivery. This prevents consumers from processing stale data.

```cpp
auto qos = rclcpp::QoS(1).reliable()
  .lifespan(std::chrono::seconds(5));
// Messages older than 5 seconds are discarded before delivery
// Useful for map updates, status messages, or any data with a validity window
auto pub = create_publisher<nav_msgs::msg::OccupancyGrid>("local_costmap", qos);
```

### LIVELINESS policy

The LIVELINESS policy detects when a publisher has silently failed (e.g., node
crash, network partition). The subscriber receives a `LivelinessChanged` event.

```cpp
// Publisher must explicitly assert liveliness every 2 seconds
auto pub_qos = rclcpp::QoS(1).reliable()
  .liveliness(rclcpp::LivelinessPolicy::ManualByTopic)
  .liveliness_lease_duration(std::chrono::seconds(2));
auto pub = create_publisher<std_msgs::msg::Bool>("heartbeat", pub_qos);

// Publisher must call assert_liveliness() periodically
// (typically in a timer callback)
pub->assert_liveliness();

// Subscriber detects publisher failure via LivelinessChanged event
auto sub_qos = rclcpp::QoS(1).reliable()
  .liveliness(rclcpp::LivelinessPolicy::ManualByTopic)
  .liveliness_lease_duration(std::chrono::seconds(2));
```

**When to use each liveliness mode:**

| Mode | Behavior | Use case |
|---|---|---|
| `Automatic` (default) | DDS middleware asserts liveliness based on any activity | General purpose — detects process crash |
| `ManualByTopic` | Publisher must explicitly call `assert_liveliness()` periodically | Safety-critical — detects software hang (node alive but stuck) |
| `ManualByParticipant` | Any write on any topic counts as alive | Less granular than ManualByTopic |

**Rule:** Use `ManualByTopic` for safety-critical heartbeats where you need to detect
not just process death but also software deadlocks or frozen threads. Use `Automatic`
for general "is this publisher still alive?" checks.

### QoS event callbacks

Register callbacks to react to QoS events programmatically instead of checking logs.

```cpp
rclcpp::SubscriptionOptions sub_opts;

sub_opts.event_callbacks.deadline_callback =
  [this](rclcpp::QOSDeadlineRequestedInfo & event) {
    RCLCPP_WARN(get_logger(), "Deadline missed: total=%d, delta=%d",
                event.total_count, event.total_count_change);
    // Trigger fallback behavior, e.g., use last known value or enter safe mode
  };

sub_opts.event_callbacks.liveliness_callback =
  [this](rclcpp::QOSLivelinessChangedInfo & event) {
    RCLCPP_WARN(get_logger(), "Liveliness changed: alive=%d, not_alive=%d",
                event.alive_count, event.not_alive_count);
    if (event.alive_count == 0) {
      RCLCPP_ERROR(get_logger(), "All publishers lost — entering safe mode");
    }
  };

sub_opts.event_callbacks.incompatible_qos_callback =
  [this](rclcpp::QOSRequestedIncompatibleQoSInfo & event) {
    RCLCPP_ERROR(get_logger(), "Incompatible QoS detected on policy: %d",
                 event.last_policy_kind);
  };

auto sub = create_subscription<sensor_msgs::msg::Imu>(
  "imu",
  rclcpp::QoS(1).reliable().deadline(std::chrono::milliseconds(100)),
  imu_callback,
  sub_opts);
```

### Debugging QoS issues

```bash
# Show full QoS settings for all publishers and subscribers on a topic
ros2 topic info /cmd_vel -v

# Check for incompatible QoS events (logged to /rosout)
ros2 topic echo /rosout --qos-reliability reliable --field msg | grep -i "incompatible"
# Foxy has no --field: drop it and grep the whole record
ros2 topic echo /rosout --qos-reliability reliable | grep -i "incompatible"
```

Before running anything, `scripts/qos_audit.py <package>` statically pairs
declared publishers and subscriptions by topic and message type across rclpy and
rclcpp sources. It reports unresolved or RMW-default-dependent results instead of
guessing; confirm the running graph with `ros2 topic info -v`.

## 10. DDS configuration

**Default RMW:** the supported releases — Humble, Jazzy, Lyrical, and Rolling —
default to `rmw_fastrtps_cpp` (Fast DDS), as did Kilted (end of life since
November 2026). Galactic was the only distro that defaulted to CycloneDDS.
Select a different vendor with `RMW_IMPLEMENTATION=<rmw_pkg>` on **every**
node in the graph.

### CycloneDDS tuning

```xml
<!-- cyclonedds.xml -->
<?xml version="1.0" encoding="UTF-8"?>
<CycloneDDS xmlns="https://cdds.io/config">
  <Domain>
    <General>
      <Interfaces>
        <NetworkInterface name="eth0"/>
      </Interfaces>
      <AllowMulticast>true</AllowMulticast>
      <MaxMessageSize>65500B</MaxMessageSize>
    </General>
    <Internal>
      <SocketReceiveBufferSize min="10MB"/>
    </Internal>
    <Tracing>
      <OutputFile>/tmp/cdds.log</OutputFile>
      <Verbosity>warning</Verbosity>
    </Tracing>
  </Domain>
</CycloneDDS>
```

```bash
export CYCLONEDDS_URI=file://$(pwd)/cyclonedds.xml
```

`SocketReceiveBufferSize min=` is a requirement, not a request: when the
kernel grants less, CycloneDDS refuses to create the participant and every
node of the process fails at start-up (`failed to increase socket receive
buffer size to at least ... bytes`, then `rmw_create_node: failed to create
domain`). The kernel grants at most twice `net.core.rmem_max`, which is about
208 kB on a stock Ubuntu, so raise it first (see "Linux kernel tuning for DDS"
below) or use `max=` to ask without requiring. Sizes take the units `B`, `kB`,
`KiB`, `MB`, `MiB`; `KB` is rejected. A wrong element or value in this file is
equally fatal: CycloneDDS prints `config: //CycloneDDS/Domain/...` with the
reason and no node starts, so load a changed file once with one node before a
bring-up depends on it.

### Multi-machine communication

```bash
# Same DDS domain (default 0) on same network — automatic discovery
export ROS_DOMAIN_ID=42  # Isolate from other ROS 2 systems on the network

# For networks without multicast (e.g., WiFi issues):
# Use CycloneDDS unicast peer list
```

```xml
<Discovery>
  <Peers>
    <Peer address="192.168.1.100"/>
    <Peer address="192.168.1.101"/>
  </Peers>
  <ParticipantIndex>auto</ParticipantIndex>
</Discovery>
```

### Zenoh as an alternative middleware

Zenoh (`rmw_zenoh_cpp`) is a non-DDS ROS 2 middleware. Binary packages exist for
Humble, Jazzy, Kilted, Lyrical, and Rolling. It is Tier 1 from Kilted (May 2025;
Kilted is now end of life) and in Lyrical; Humble and Jazzy ship it as a binary
release outside the REP 2000 tier table. It offers lower wire overhead and better
performance in challenging network conditions compared to DDS.
`rmw_zenoh_cpp` on Humble does not interoperate with newer distributions: nodes
discover each other, but messages are silently dropped because Iron and later
include type hashes in the key expressions.

```bash
# Install for the distribution you have sourced
sudo apt install ros-${ROS_DISTRO}-rmw-zenoh-cpp

# Use Zenoh instead of a DDS-based RMW
export RMW_IMPLEMENTATION=rmw_zenoh_cpp
```

**Router and session modes:**

- **Router (default setup, also on a single machine):** with the default session
  config, multicast scouting is disabled and each node connects to the router on
  `tcp/localhost:7447` to learn about other nodes. Start one router per host
  before launching nodes:

  ```bash
  ros2 run rmw_zenoh_cpp rmw_zenohd
  ```

  By default all discovery and traffic stay on that host. To bridge hosts, make
  one host's router connect to the other host's router (copy
  `DEFAULT_RMW_ZENOH_ROUTER_CONFIG.json5` from
  `$(ros2 pkg prefix rmw_zenoh_cpp)/share/rmw_zenoh_cpp/config/`, add the remote
  router to `connect/endpoints`, and point `ZENOH_ROUTER_CONFIG_URI` at the copy),
  or use client mode below.

  ```bash
  export ZENOH_ROUTER_CONFIG_URI="$HOME/zenoh_router_config.json5"
  ros2 run rmw_zenoh_cpp rmw_zenohd
  ```

- **Without a router (multicast scouting):** enable scouting in every session
  and skip the router check, otherwise each node waits for a router first:

  ```bash
  export ZENOH_ROUTER_CHECK_ATTEMPTS=-1
  export ZENOH_CONFIG_OVERRIDE='scouting/multicast/enabled=true'
  ```

  This finds nodes on the same host only; across hosts the sessions must also
  listen on a non-localhost endpoint (`listen/endpoints=["tcp/0.0.0.0:0"]`).
- **Client mode:** a node that connects directly to a router on another host
  (for example RViz on a laptop talking to the robot's router). Copy
  `DEFAULT_RMW_ZENOH_SESSION_CONFIG.json5`, set `mode: "client"` and
  `connect: { endpoints: ["tcp/<robot-ip>:7447"] }`, and point
  `ZENOH_SESSION_CONFIG_URI` at it. The variable takes a plain filesystem path
  (rmw_zenoh passes it to `zenoh::Config::from_file`), not a `file://` URI; quote
  it so a path with spaces stays one word:

  ```bash
  export ZENOH_SESSION_CONFIG_URI="$PWD/zenoh_client_config.json5"
  # or, without a file:
  export ZENOH_CONFIG_OVERRIDE='mode="client";connect/endpoints=["tcp/192.168.1.1:7447"]'
  ```

**Shared memory:** Zenoh shared memory is enabled through Zenoh configuration
keys, not a plugin: set `transport/shared_memory/enabled` to `true` in every
session and in the router (for example with
`ZENOH_CONFIG_OVERRIDE='transport/shared_memory/enabled=true'`). It works for
nodes on the same host without iceoryx.

`ROS_AUTOMATIC_DISCOVERY_RANGE`, `ROS_STATIC_PEERS`, and `ROS_LOCALHOST_ONLY`
do not apply to `rmw_zenoh_cpp`; scope Zenoh traffic through the router and
session configuration.

### DDS vendor comparison

| Aspect | CycloneDDS | FastDDS | Connext DDS | Zenoh |
|---|---|---|---|---|
| License | Eclipse Public 2.0 | Apache 2.0 | Commercial | Eclipse Public 2.0 |
| Default RMW | Galactic only | **Default** (Foxy, Humble, and every release since) | Never default | Never default |
| ROS support tier (REP 2000; Lyrical: its supported-platforms page) | Tier 1 | Tier 1 | Tier 1 (Ubuntu, Windows, macOS; not arm64) | Tier 1 in Kilted (end of life) and Lyrical; not in the Humble or Jazzy tier table |
| Shared memory | iceoryx/PSMX (version-specific, see below) | Built-in DataSharing | Built-in | Zenoh SHM (config keys) |
| Latency | No universal ranking — measure (see below) | — | — | — |
| Discovery | SPDP/SEDP (multicast) | SPDP/SEDP (multicast) | SPDP/SEDP + Discovery Server | Zenoh router/scouting |
| Configuration | XML file | XML profile | XML + QoS file | JSON5 config |
| Best for | General purpose, widely tested | Large data + SHM | Safety-critical, certified | Constrained networks, WiFi, WAN |

**Latency:** no universal vendor ranking can be asserted — results depend on
RMW version, QoS, transport, payload size, topology, and the host
environment. Fix all of those variables and measure with `performance_test`
or `ros2_performance` on your target hardware before choosing a vendor for a
latency-sensitive path.

**Large message warning:** small-message results do not transfer to large
messages: for `PointCloud2` (~1.5 MB) or `Image` (~900 KB), serialization,
UDP fragmentation, and reassembly dominate. Measure with your actual
payloads; for high-bandwidth data on latency-sensitive paths, prefer
intra-process communication or shared memory transport.

### Linux kernel tuning for DDS

Large ROS 2 messages (PointCloud2, Image) require OS-level tuning for reliable
DDS transport. Without these settings, publishing large messages may silently fail
or cause extreme latency on congested networks.

```bash
# Required for large message transfer (PointCloud2, images)
sudo sysctl -w net.core.rmem_max=67108864        # 64 MB receive buffer
sudo sysctl -w net.core.rmem_default=67108864
sudo sysctl -w net.core.wmem_max=67108864         # 64 MB send buffer
sudo sysctl -w net.core.wmem_default=67108864

# Prevent UDP fragment timeout issues with large DDS messages
sudo sysctl -w net.ipv4.ipfrag_time=3             # Default 30s is too long
sudo sysctl -w net.ipv4.ipfrag_high_thresh=134217728  # 128 MB fragment buffer
```

Make these persistent by creating `/etc/sysctl.d/10-ros2-dds.conf`:

```bash
# /etc/sysctl.d/10-ros2-dds.conf
net.core.rmem_max=67108864
net.core.rmem_default=67108864
net.core.wmem_max=67108864
net.core.wmem_default=67108864
net.ipv4.ipfrag_time=3
net.ipv4.ipfrag_high_thresh=134217728
```

### Shared memory transport (CycloneDDS + iceoryx)

For nodes on the same host, shared memory transport avoids the network stack.
The integration is **vendor- and version-specific**: the older CycloneDDS
generation (0.10.x era) wires in iceoryx directly via `<SharedMemory>`,
while current releases expose shared memory through the PSMX (pluggable
shared memory exchange) interface with a different config schema and
limitations. No PSMX example is embedded here because its schema varies
across releases — copy the example for your **installed** CycloneDDS
version from its own documentation (source-first), and treat the block
below as legacy-generation only.

```xml
<!-- cyclonedds_shm.xml — legacy iceoryx-plugin generation (CycloneDDS
     0.10.x era) ONLY; PSMX-based releases configure this differently -->
<CycloneDDS xmlns="https://cdds.io/config">
  <Domain>
    <SharedMemory>
      <Enable>true</Enable>
      <LogLevel>warn</LogLevel>
    </SharedMemory>
  </Domain>
</CycloneDDS>
```

```bash
# Start iceoryx RouDi daemon first (must run before any ROS 2 nodes)
iox-roudi &

export CYCLONEDDS_URI=file://$(pwd)/cyclonedds_shm.xml
# Now launch ROS 2 nodes — they will use shared memory for same-host communication
ros2 launch my_robot bringup.launch.py
```

### Per-topic DDS configuration (FastDDS)

`rmw_fastrtps` finds a profile by name: a `<publisher>` or `<subscriber>`
(`<data_writer>` / `<data_reader>` are the same) whose `profile_name` is the
fully qualified topic name, such as `/map` or `/robot1/scan`. There is no
wildcard and no `<topic><name>` matching. CycloneDDS has no topic-level QoS in
its XML at all.

What such a profile can change is limited. A QoS policy the code sets is
always honoured, and a profile does not override it. Reliability and
durability come from the XML only where the code leaves them at
`SYSTEM_DEFAULT`; an ordinary `rclcpp::QoS(10)` or rclpy `QoSProfile(depth=10)`
sets both, so the profile has no effect on them. Measured on Kilted with a
profile asking for BEST_EFFORT and TRANSIENT_LOCAL on `/probe`: a publisher
created with the default profile stayed RELIABLE and VOLATILE, with or without
`RMW_FASTRTPS_USE_QOS_FROM_XML=1`; one created with both policies at
`SYSTEM_DEFAULT` took the XML values. Without any profile such a publisher is
RELIABLE and TRANSIENT_LOCAL on Jazzy and Kilted, which are the defaults of a
Fast DDS writer and not those of ROS 2. In a profile the policy values are
`RELIABLE`, `BEST_EFFORT`, `VOLATILE` and `TRANSIENT_LOCAL`; the C++ names
ending in `_RELIABILITY_QOS` or `_DURABILITY_QOS` are rejected. Use the XML for what only Fast DDS
knows (publish mode, history memory policy, data sharing; these need
`RMW_FASTRTPS_USE_QOS_FROM_XML=1`), and change reliability or durability in
the code or through QoS overrides in the parameters.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!-- fastdds_profiles.xml: the XML declaration has to be the first line -->
<dds xmlns="http://www.eprosima.com/XMLSchemas/fastRTPS_Profiles">
  <profiles>
    <!-- applies to the publisher of /map only -->
    <publisher profile_name="/map">
      <qos>
        <publishMode><kind>ASYNCHRONOUS</kind></publishMode>
      </qos>
      <historyMemoryPolicy>PREALLOCATED_WITH_REALLOC</historyMemoryPolicy>
    </publisher>
  </profiles>
</dds>
```

```bash
# Humble and Jazzy read only this name; Kilted reads it too and warns that it is deprecated
export FASTRTPS_DEFAULT_PROFILES_FILE=$(pwd)/fastdds_profiles.xml
# Kilted and later (Jazzy ignores this name)
export FASTDDS_DEFAULT_PROFILES_FILE=$(pwd)/fastdds_profiles.xml
export RMW_FASTRTPS_USE_QOS_FROM_XML=1
```

A profile file that Fast DDS cannot parse does not stop the node: it logs
`XMLPARSER Error` and continues with its defaults, so the configuration is
silently not applied. Read the first lines a node prints after changing the
file, and confirm the result with `ros2 topic info -v <topic>`.

### Localhost-only communication (for development)

```bash
# Jazzy+ (DDS-based RMWs; not read by rmw_zenoh_cpp):
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST

# Humble only. Jazzy: deprecated, still honored (and it overrides the
# discovery range). Kilted, Lyrical, Rolling: removed, has no effect.
export ROS_LOCALHOST_ONLY=1

# Or in CycloneDDS (all distros):
# <General><AllowMulticast>false</AllowMulticast></General>
# and only list 127.0.0.1 in Peers
```

## 11. Serialization and bandwidth

### Message size estimation

Rule of thumb for planning bandwidth:

| Message type | Typical size | At 30 Hz |
|---|---|---|
| `Twist` | ~56 bytes | ~1.7 KB/s |
| `JointState` (6 DOF) | ~200 bytes | ~6 KB/s |
| `LaserScan` (720 points) | ~6 KB | ~180 KB/s |
| `PointCloud2` (64k points) | ~1.5 MB | ~45 MB/s |
| `Image` (640x480 RGB) | ~900 KB | ~27 MB/s |
| `CompressedImage` (JPEG) | ~50 KB | ~1.5 MB/s |

For high-bandwidth data (images, point clouds):

- Use `image_transport` with compression
- Use intra-process communication within the same process
- Consider shared memory transport (Jazzy+)
- **Message pre-allocation for high-throughput:** In tight loops (>100 Hz), avoid
  creating new message objects per publish cycle. Pre-allocate the message once and
  reuse it, only updating the fields that change:

  ```cpp
  // Pre-allocate once in constructor
  auto msg = std::make_unique<sensor_msgs::msg::PointCloud2>();
  msg->data.reserve(MAX_POINTS * POINT_STEP);  // Reserve max capacity

  // In publish loop — reuse the same allocation
  msg->header.stamp = now();
  msg->data.resize(actual_points * POINT_STEP);  // No realloc if <= reserved
  pub_->publish(std::move(msg));
  msg = std::make_unique<sensor_msgs::msg::PointCloud2>();  // Reallocate for next cycle
  // For true zero-allocation, use intra-process with a message pool pattern
  ```

- **Agnocast (2025 research):** A publish-subscribe framework enabling true zero-copy
  for variable-size messages (`PointCloud2`, `Image`) without serialization. Unlike
  standard intra-process which requires `unique_ptr` ownership transfer, Agnocast uses
  shared memory with reference counting, allowing multiple subscribers to access the
  same memory region. Still experimental -- watch the Autoware integration.

## 12. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| Publisher sends, subscriber receives nothing | With a DDS-based RMW often a QoS mismatch (`rmw_zenoh_cpp` has none, see section 9) | Check with `ros2 topic info -v`, align reliability/durability |
| Subscriber gets messages but with huge delay | Large message + RELIABLE + small buffer | Increase depth or switch to BEST_EFFORT for sensor data |
| Service call hangs forever | A wait blocks the response callback group or all workers | Prefer async request + callback return; verify group separation and available workers |
| Action feedback not arriving | Client not spinning | Ensure client node is being spun (e.g., in MultiThreadedExecutor) |
| "Failed to find type support" at runtime | Interface package not sourced | `source install/setup.bash` and verify with `ros2 interface show` |
| Messages arrive out of order | BEST_EFFORT over lossy network | Use RELIABLE for ordering guarantees, or handle reordering in logic |
| High CPU from subscriber | Callback slower than publish rate | Increase subscriber queue depth, add `KEEP_LAST` with small depth |
| QoS deadline missed events not firing | Deadline policy not supported by DDS vendor for this topic type | Use CycloneDDS or FastDDS; verify with `ros2 topic info -v` |
| Content filter has no effect | The RMW implementation does not support content filtering (`rmw_cyclonedds_cpp`, `rmw_fastrtps_dynamic_cpp`, `rmw_zenoh_cpp`); `is_cft_enabled()` is false | Keep the condition in the callback, or use an RMW that supports it (`rmw_fastrtps_cpp`, `rmw_connextdds`) |
| Shared memory transport not working | iceoryx RouDi daemon not running or CYCLONEDDS_URI not set | Start `iox-roudi` first, export CYCLONEDDS_URI, ensure same user/permissions |

---

**See also:** `references/nodes-executors.md` for executor and callback group patterns affecting communication, `references/realtime.md` for DDS tuning under real-time constraints, `references/security.md` for encrypting DDS traffic with SROS2.
