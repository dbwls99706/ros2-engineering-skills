// ROS-free stand-in for the parts of rclcpp that the executor, memory and client
// examples in references/realtime.md and references/communication.md use. It
// exists so that tests/test_rt_program_reference.py and
// tests/test_client_reference.py can compile and run these examples without ROS.
// Modelled on rclcpp 16.0.23 to 32.0.7:
//   - spin() and spin_once() set `spinning` when they start and cancel() clears it,
//     so a cancel() that comes first is lost (executor.cpp,
//     single_threaded_executor.cpp; rclcpp 33.1 and later keep it).
//   - Groups, nodes and executors hold timers, subscriptions and clients only
//     through weak pointers (callback_group.hpp).
//   - A group belongs to one executor; add_node() skips a group that already has
//     one or that was created with automatically_add_to_executor_with_node=false.
#pragma once

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <functional>
#include <future>
#include <map>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace rclcpp
{
namespace stub
{
inline std::atomic<bool> & ok_flag()
{
  static std::atomic<bool> flag{true};
  return flag;
}
inline std::atomic<bool> & server_ready()
{
  static std::atomic<bool> flag{true};
  return flag;
}
}  // namespace stub

namespace stub
{
// Whether the n-th Executor::cancel() of the process cannot trigger its guard condition.
inline std::function<bool(int)> cancel_fails;
inline int cancel_calls{0};
}  // namespace stub

inline bool ok() {return stub::ok_flag().load();}
inline void init(int, char **) {}
inline bool shutdown() {return stub::ok_flag().exchange(false);}

struct Logger
{
  std::string name;
};
inline Logger get_logger(const std::string & name) {return Logger{name};}

enum class CallbackGroupType {MutuallyExclusive, Reentrant};

// One timer or subscription that an executor can run.
class Entity
{
public:
  virtual ~Entity() = default;
  virtual bool run_if_ready() = 0;
};

class CallbackGroup
{
public:
  using SharedPtr = std::shared_ptr<CallbackGroup>;
  explicit CallbackGroup(bool automatic)
  : automatically_add(automatic) {}

  void add(const std::shared_ptr<Entity> & entity)
  {
    std::lock_guard<std::mutex> lock(mutex);
    entities.push_back(entity);
  }

  bool run_one()
  {
    std::vector<std::weak_ptr<Entity>> now;
    {
      std::lock_guard<std::mutex> lock(mutex);
      now = entities;
    }
    for (const auto & weak : now) {
      const auto entity = weak.lock();
      if (entity && entity->run_if_ready()) {
        return true;
      }
    }
    return false;
  }

  const bool automatically_add;
  std::atomic<bool> has_executor{false};

private:
  std::mutex mutex;
  std::vector<std::weak_ptr<Entity>> entities;
};

class TimerBase : public Entity
{
public:
  using SharedPtr = std::shared_ptr<TimerBase>;
  TimerBase(std::chrono::nanoseconds period, std::function<void()> callback)
  : period_(period), callback_(std::move(callback)), next_(std::chrono::steady_clock::now() + period) {}

  bool run_if_ready() override
  {
    if (std::chrono::steady_clock::now() < next_) {
      return false;
    }
    next_ += period_;
    callback_();
    return true;
  }

private:
  std::chrono::nanoseconds period_;
  std::function<void()> callback_;
  std::chrono::steady_clock::time_point next_;
};

template<typename MessageT>
class Subscription : public Entity
{
public:
  using SharedPtr = std::shared_ptr<Subscription<MessageT>>;
  explicit Subscription(std::function<void(std::shared_ptr<const MessageT>)> callback)
  : callback_(std::move(callback)) {}

  void receive(std::shared_ptr<const MessageT> message)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    message_ = std::move(message);
  }

  bool run_if_ready() override
  {
    std::shared_ptr<const MessageT> message;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      message.swap(message_);
    }
    if (!message) {
      return false;
    }
    callback_(message);
    return true;
  }

private:
  std::function<void(std::shared_ptr<const MessageT>)> callback_;
  std::mutex mutex_;
  std::shared_ptr<const MessageT> message_;
};

struct SensorDataQoS {};
struct SubscriptionOptions
{
  CallbackGroup::SharedPtr callback_group;
};

namespace stub
{
// The last subscription of a message type, so that a test can hand it a message.
template<typename MessageT>
std::weak_ptr<Subscription<MessageT>> & last_subscription()
{
  static std::weak_ptr<Subscription<MessageT>> subscription;
  return subscription;
}
}  // namespace stub

// Requests stay with the client: when it is gone, nobody receives an answer.
template<typename ServiceT>
class Client
{
public:
  using SharedPtr = std::shared_ptr<Client<ServiceT>>;
  using SharedRequest = std::shared_ptr<typename ServiceT::Request>;
  using SharedResponse = std::shared_ptr<typename ServiceT::Response>;
  using SharedFuture = std::shared_future<SharedResponse>;
  struct SharedFutureAndRequestId
  {
    SharedFuture future;
    int64_t request_id;
  };

  bool service_is_ready() const {return stub::server_ready();}

  template<typename RepT, typename PeriodT>
  bool wait_for_service(std::chrono::duration<RepT, PeriodT>) {return stub::server_ready();}

  SharedFutureAndRequestId async_send_request(SharedRequest request, std::function<void(SharedFuture)> callback)
  {
    Pending pending{std::chrono::system_clock::now(), std::promise<SharedResponse>(), {}, std::move(callback)};
    pending.future = pending.promise.get_future().share();
    const auto future = pending.future;
    sent.push_back(request);
    pending_.emplace(++last_id, std::move(pending));
    return {future, last_id};
  }

  std::size_t prune_requests_older_than(
    std::chrono::time_point<std::chrono::system_clock> time_point, std::vector<int64_t> * pruned = nullptr)
  {
    const auto before = pending_.size();
    for (auto it = pending_.begin(); it != pending_.end(); ) {
      if (it->second.sent_at < time_point) {
        if (pruned) {
          pruned->push_back(it->first);
        }
        it = pending_.erase(it);
      } else {
        ++it;
      }
    }
    return before - pending_.size();
  }

  // False: this request is not pending any more, rclcpp ignores the answer.
  bool answer(int64_t id, SharedResponse response)
  {
    const auto it = pending_.find(id);
    if (it == pending_.end()) {
      return false;
    }
    Pending pending = std::move(it->second);
    pending_.erase(it);
    pending.promise.set_value(std::move(response));
    pending.callback(pending.future);
    return true;
  }

  std::size_t pending_count() const {return pending_.size();}

  std::vector<SharedRequest> sent;
  int64_t last_id{0};

private:
  struct Pending
  {
    std::chrono::system_clock::time_point sent_at;
    std::promise<SharedResponse> promise;
    SharedFuture future;
    std::function<void(SharedFuture)> callback;
  };
  std::map<int64_t, Pending> pending_;
};

namespace stub
{
template<typename ServiceT>
std::weak_ptr<Client<ServiceT>> & last_client()
{
  static std::weak_ptr<Client<ServiceT>> client;
  return client;
}
}  // namespace stub

namespace node_interfaces
{
class NodeBaseInterface
{
public:
  using SharedPtr = std::shared_ptr<NodeBaseInterface>;
  std::vector<CallbackGroup::SharedPtr> groups;
};
}  // namespace node_interfaces

class Node
{
public:
  using SharedPtr = std::shared_ptr<Node>;

  explicit Node(const std::string & name)
  : name_(name), base_(std::make_shared<node_interfaces::NodeBaseInterface>())
  {
    default_group_ = create_callback_group(CallbackGroupType::MutuallyExclusive);
  }
  virtual ~Node() = default;

  Logger get_logger() const {return Logger{name_};}
  node_interfaces::NodeBaseInterface::SharedPtr get_node_base_interface() {return base_;}

  CallbackGroup::SharedPtr create_callback_group(
    CallbackGroupType, bool automatically_add_to_executor_with_node = true)
  {
    auto group = std::make_shared<CallbackGroup>(automatically_add_to_executor_with_node);
    base_->groups.push_back(group);
    return group;
  }

  template<typename RepT, typename PeriodT>
  TimerBase::SharedPtr create_wall_timer(
    std::chrono::duration<RepT, PeriodT> period, std::function<void()> callback,
    CallbackGroup::SharedPtr group = nullptr)
  {
    auto timer = std::make_shared<TimerBase>(period, callback);
    (group ? group : default_group_)->add(timer);
    stub_timer_callbacks.push_back(callback);
    return timer;
  }

  template<typename MessageT, typename CallbackT>
  std::shared_ptr<Subscription<MessageT>> create_subscription(
    const std::string &, SensorDataQoS, CallbackT callback, const SubscriptionOptions & options = {})
  {
    auto subscription = std::make_shared<Subscription<MessageT>>(callback);
    (options.callback_group ? options.callback_group : default_group_)->add(subscription);
    stub::last_subscription<MessageT>() = subscription;
    return subscription;
  }

  template<typename ServiceT>
  std::shared_ptr<Client<ServiceT>> create_client(const std::string &)
  {
    auto client = std::make_shared<Client<ServiceT>>();
    stub::last_client<ServiceT>() = client;
    return client;
  }

  // For a test that fires the timers by hand.
  std::vector<std::function<void()>> stub_timer_callbacks;

private:
  std::string name_;
  node_interfaces::NodeBaseInterface::SharedPtr base_;
  CallbackGroup::SharedPtr default_group_;
};

namespace executors
{
class SingleThreadedExecutor
{
public:
  ~SingleThreadedExecutor()
  {
    for (const auto & group : groups_) {
      group->has_executor = false;
    }
  }

  void add_callback_group(CallbackGroup::SharedPtr group, node_interfaces::NodeBaseInterface::SharedPtr)
  {
    if (group->has_executor.exchange(true)) {
      throw std::runtime_error("Callback group has already been added to an executor.");
    }
    groups_.push_back(group);
  }

  void add_node(const std::shared_ptr<Node> & node)
  {
    for (const auto & group : node->get_node_base_interface()->groups) {
      if (group->automatically_add && !group->has_executor) {
        add_callback_group(group, node->get_node_base_interface());
      }
    }
  }

  void spin()
  {
    start("spin()");
    Finally finally{spinning_};
    while (ok() && spinning_) {
      work(std::chrono::milliseconds(20));
    }
  }

  void spin_once(std::chrono::nanoseconds timeout)
  {
    start("spin_once()");
    Finally finally{spinning_};
    work(timeout);
  }

  void cancel()
  {
    spinning_ = false;
    if (stub::cancel_fails && stub::cancel_fails(++stub::cancel_calls)) {
      throw std::runtime_error("Failed to trigger guard condition in cancel: stub");  // like executor.cpp
    }
    std::lock_guard<std::mutex> lock(mutex_);
    triggered_ = true;
    wake_.notify_all();
  }

private:
  struct Finally
  {
    std::atomic<bool> & flag;
    ~Finally() {flag = false;}
  };

  void start(const std::string & what)
  {
    if (spinning_.exchange(true)) {
      throw std::runtime_error(what + " called while already spinning");
    }
  }

  void work(std::chrono::nanoseconds timeout)
  {
    const auto end = std::chrono::steady_clock::now() + timeout;
    do {
      for (const auto & group : groups_) {
        if (group->run_one()) {
          return;
        }
      }
      std::unique_lock<std::mutex> lock(mutex_);
      if (wake_.wait_for(lock, std::chrono::milliseconds(1), [this]() {return triggered_;})) {
        triggered_ = false;
        return;
      }
    } while (std::chrono::steady_clock::now() < end);
  }

  std::vector<CallbackGroup::SharedPtr> groups_;
  std::atomic<bool> spinning_{false};
  std::mutex mutex_;
  std::condition_variable wake_;
  bool triggered_{false};
};
}  // namespace executors

namespace stub
{
inline std::atomic<int> & log_count()
{
  static std::atomic<int> count{0};
  return count;
}

template<typename ... Args>
void log(const char * level, const Logger & logger, const char * format, Args ... args)
{
  ++log_count();
  char text[512];
  std::snprintf(text, sizeof(text), format, args ...);
  std::fprintf(stderr, "[%s] [%s]: %s\n", level, logger.name.c_str(), text);
}
}  // namespace stub
}  // namespace rclcpp

#define RCLCPP_FATAL(logger, ...) ::rclcpp::stub::log("FATAL", (logger), __VA_ARGS__)
#define RCLCPP_ERROR(logger, ...) ::rclcpp::stub::log("ERROR", (logger), __VA_ARGS__)
#define RCLCPP_WARN(logger, ...) ::rclcpp::stub::log("WARN", (logger), __VA_ARGS__)
#define RCLCPP_INFO(logger, ...) ::rclcpp::stub::log("INFO", (logger), __VA_ARGS__)
