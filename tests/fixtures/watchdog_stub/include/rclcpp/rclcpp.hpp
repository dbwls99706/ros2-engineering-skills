// Minimal rclcpp stand-in for tests/test_safety_reference.py: a mock steady clock,
// manually fired timers and subscriptions, recorded publications. QoS event
// callbacks are stored but never fired unless a test asks for it.
// Not a model of rclcpp; only the calls the watchdog fences make exist.
#pragma once
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <functional>
#include <memory>
#include <string>
#include <typeinfo>
#include <utility>
#include <vector>

enum rcl_clock_type_t { RCL_ROS_TIME = 1, RCL_SYSTEM_TIME = 2, RCL_STEADY_TIME = 3 };
enum rmw_qos_liveliness_policy_t {
  RMW_QOS_POLICY_LIVELINESS_AUTOMATIC = 1,
  RMW_QOS_POLICY_LIVELINESS_MANUAL_BY_TOPIC = 3
};

namespace rclcpp
{
struct QOSDeadlineRequestedInfo { int32_t total_count{0}; int32_t total_count_change{0}; };
struct QOSLivelinessChangedInfo {
  int32_t alive_count{0}; int32_t not_alive_count{0};
  int32_t alive_count_change{0}; int32_t not_alive_count_change{0};
};
}  // namespace rclcpp

namespace wd_stub
{
inline int64_t & steady_ns() { static int64_t now = 0; return now; }

struct TimerRecord { int64_t period_ns; int64_t next_ns; std::function<void()> callback; };
inline std::vector<TimerRecord> & timers() { static std::vector<TimerRecord> t; return t; }

struct SubscriptionRecord {
  std::string topic;
  const std::type_info * type;
  std::function<void(std::shared_ptr<const void>)> deliver;
  std::function<void(rclcpp::QOSDeadlineRequestedInfo &)> deadline;
  std::function<void(rclcpp::QOSLivelinessChangedInfo &)> liveliness;
};
inline std::vector<SubscriptionRecord> & subscriptions()
{
  static std::vector<SubscriptionRecord> s; return s;
}

struct PublicationRecord { std::string topic; const std::type_info * type; std::shared_ptr<const void> message; int64_t at_ns; };
inline std::vector<PublicationRecord> & publications()
{
  static std::vector<PublicationRecord> p; return p;
}

// Fire every timer that is due at the current mock time.
inline void fire_due_timers()
{
  for (std::size_t i = 0; i < timers().size(); ++i) {
    while (timers()[i].next_ns <= steady_ns()) {
      timers()[i].next_ns += timers()[i].period_ns;
      timers()[i].callback();
    }
  }
}

// Skip every timer period that elapsed while the executor was stalled: the next
// callback runs once, late, as a real executor would.
inline void stall_until(int64_t ns)
{
  steady_ns() = ns;
  for (auto & timer : timers()) {
    if (timer.next_ns <= ns) {
      timer.next_ns = ns;
    }
  }
}

template<typename MessageT>
bool deliver(const std::string & topic, const MessageT & message)
{
  bool delivered = false;
  for (auto & record : subscriptions()) {
    if (record.topic == topic && *record.type == typeid(MessageT)) {
      record.deliver(std::make_shared<const MessageT>(message));
      delivered = true;
    }
  }
  return delivered;
}

template<typename MessageT>
const MessageT * last_published(const std::string & topic, int64_t * at_ns = nullptr)
{
  for (auto it = publications().rbegin(); it != publications().rend(); ++it) {
    if (it->topic == topic && *it->type == typeid(MessageT)) {
      if (at_ns) {*at_ns = it->at_ns;}
      return static_cast<const MessageT *>(it->message.get());
    }
  }
  return nullptr;
}
}  // namespace wd_stub

namespace rclcpp
{
class Duration
{
public:
  template<class Rep, class Period>
  Duration(const std::chrono::duration<Rep, Period> & d)  // NOLINT: implicit like rclcpp
  : ns_(std::chrono::duration_cast<std::chrono::nanoseconds>(d).count()) {}
  static Duration from_nanoseconds(int64_t ns) {return Duration(std::chrono::nanoseconds(ns));}
  int64_t nanoseconds() const {return ns_;}
  bool operator>(const Duration & o) const {return ns_ > o.ns_;}
  bool operator>=(const Duration & o) const {return ns_ >= o.ns_;}
  bool operator<(const Duration & o) const {return ns_ < o.ns_;}
  bool operator<=(const Duration & o) const {return ns_ <= o.ns_;}

private:
  int64_t ns_;
};

class Time
{
public:
  Time() = default;
  Time(int64_t ns, rcl_clock_type_t type) : ns_(ns), type_(type) {}
  int64_t nanoseconds() const {return ns_;}
  rcl_clock_type_t get_clock_type() const {return type_;}
  Duration operator-(const Time & o) const {return Duration::from_nanoseconds(ns_ - o.ns_);}
  bool operator>(const Time & o) const {return ns_ > o.ns_;}
  bool operator<(const Time & o) const {return ns_ < o.ns_;}

private:
  int64_t ns_{0};
  rcl_clock_type_t type_{RCL_SYSTEM_TIME};
};

class Clock
{
public:
  explicit Clock(rcl_clock_type_t type = RCL_SYSTEM_TIME) : type_(type) {}
  Time now() const {return Time(wd_stub::steady_ns(), type_);}

private:
  rcl_clock_type_t type_;
};

struct Logger {};
struct KeepLast { explicit KeepLast(std::size_t depth) : depth(depth) {} std::size_t depth; };

class QoS
{
public:
  explicit QoS(std::size_t depth) {(void)depth;}
  explicit QoS(const KeepLast & history) {(void)history;}
  QoS & reliable() {return *this;}
  QoS & best_effort() {return *this;}
  QoS & transient_local() {return *this;}
  template<class D> QoS & deadline(D) {return *this;}
  QoS & liveliness(rmw_qos_liveliness_policy_t) {return *this;}
  template<class D> QoS & liveliness_lease_duration(D) {return *this;}
};

struct SubscriptionEventCallbacks {
  std::function<void(QOSDeadlineRequestedInfo &)> deadline_callback;
  std::function<void(QOSLivelinessChangedInfo &)> liveliness_callback;
};
struct SubscriptionOptions { SubscriptionEventCallbacks event_callbacks; };

class TimerBase { public: using SharedPtr = std::shared_ptr<TimerBase>; };

template<typename MessageT>
class Subscription { public: using SharedPtr = std::shared_ptr<Subscription>; };

template<typename MessageT>
class Publisher
{
public:
  using SharedPtr = std::shared_ptr<Publisher>;
  explicit Publisher(std::string topic) : topic_(std::move(topic)) {}
  void publish(const MessageT & message)
  {
    wd_stub::publications().push_back(
      {topic_, &typeid(MessageT), std::make_shared<const MessageT>(message), wd_stub::steady_ns()});
  }

private:
  std::string topic_;
};

class Node
{
public:
  explicit Node(const std::string & name) {(void)name;}
  virtual ~Node() = default;
  Logger get_logger() const {return Logger{};}
  Time now() const {return Clock(RCL_ROS_TIME).now();}

  template<typename MessageT, typename CallbackT>
  typename Subscription<MessageT>::SharedPtr create_subscription(
    const std::string & topic, const QoS &, CallbackT && callback,
    const SubscriptionOptions & options = SubscriptionOptions())
  {
    std::function<void(std::shared_ptr<const MessageT>)> typed = callback;
    wd_stub::subscriptions().push_back(
      {topic, &typeid(MessageT),
        [typed](std::shared_ptr<const void> message) {
          typed(std::static_pointer_cast<const MessageT>(message));
        },
        options.event_callbacks.deadline_callback,
        options.event_callbacks.liveliness_callback});
    return std::make_shared<Subscription<MessageT>>();
  }

  template<typename MessageT>
  typename Publisher<MessageT>::SharedPtr create_publisher(const std::string & topic, const QoS &)
  {
    return std::make_shared<Publisher<MessageT>>(topic);
  }

  template<typename MessageT>
  typename Publisher<MessageT>::SharedPtr create_publisher(const std::string & topic, std::size_t)
  {
    return std::make_shared<Publisher<MessageT>>(topic);
  }

  template<class Rep, class Period, typename CallbackT>
  TimerBase::SharedPtr create_wall_timer(std::chrono::duration<Rep, Period> period, CallbackT && callback)
  {
    const int64_t ns = std::chrono::duration_cast<std::chrono::nanoseconds>(period).count();
    wd_stub::timers().push_back({ns, wd_stub::steady_ns() + ns, std::function<void()>(callback)});
    return std::make_shared<TimerBase>();
  }
};

inline void init(int, char **) {}
inline void shutdown() {}
template<typename NodeT> void spin(const std::shared_ptr<NodeT> &) {}
}  // namespace rclcpp

#define RCLCPP_ERROR(logger, ...) do {(void)(logger); std::fprintf(stderr, __VA_ARGS__); \
    std::fprintf(stderr, "\n");} while (0)
#define RCLCPP_WARN(logger, ...) RCLCPP_ERROR(logger, __VA_ARGS__)
#define RCLCPP_INFO(logger, ...) RCLCPP_ERROR(logger, __VA_ARGS__)
