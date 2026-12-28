// Declaration-only stub of the rclcpp API the WaitSet example uses, for g++ -fsyntax-only.
// Shapes follow the rclcpp release headers:
//  - TimerBase::call() returns std::shared_ptr<void> and execute_callback() takes it
//    (timer.hpp 28.1.24 L114-124, same in 29.5.12, 32.0.7, 33.2.2); with
//    RCLCPP_STUB_HUMBLE_TIMER, call() returns bool and execute_callback() takes nothing
//    (timer.hpp 16.0.23 L101-108).
//  - A timer callback must be callable with () or (TimerBase &) or (const TimerInfo &):
//    GenericTimer's enable_if (timer.hpp 28.1.24 L221-228; 16.0.23 L163-170 without TimerInfo).
//  - WaitSet = WaitSetTemplate with SubscriptionEntry / WaitableEntry aliases and the
//    six-vector constructor (wait_set_template.hpp); WaitResult::kind(), get_wait_set().
//  - Subscription<T>::take(T &, MessageInfo &) returns bool.
// std_msgs is a separate header, as in a real install: rclcpp.hpp does not include it.
#pragma once
#include <chrono>
#include <cstdint>
#include <memory>
#include <string>
#include <type_traits>
#include <vector>

namespace rclcpp
{
void init(int, char **);
bool ok();
bool shutdown();

class Logger {};
#define RCLCPP_INFO(logger, ...) ((void)(logger), (void)sizeof(::rclcpp::Logger))

class MessageInfo {};
class TimerInfo {};
class GuardCondition {};
class ClientBase {};
class ServiceBase {};
class Waitable {};

class TimerBase
{
public:
  virtual ~TimerBase() = default;
#ifdef RCLCPP_STUB_HUMBLE_TIMER
  virtual bool call() = 0;
  virtual void execute_callback() = 0;
#else
  virtual std::shared_ptr<void> call() = 0;
  virtual void execute_callback(const std::shared_ptr<void> & data) = 0;
#endif
};

template<typename FunctorT>
class GenericTimer : public TimerBase
{
  static_assert(
    std::is_invocable_v<FunctorT> || std::is_invocable_v<FunctorT, TimerBase &>
#ifndef RCLCPP_STUB_HUMBLE_TIMER
    || std::is_invocable_v<FunctorT, const TimerInfo &>
#endif
    , "timer callback must be callable");
};

class SubscriptionBase {};

template<typename MessageT>
class Subscription : public SubscriptionBase
{
public:
  bool take(MessageT & message_out, MessageInfo & message_info_out);
};

class Node
{
public:
  explicit Node(const std::string & name);
  Logger get_logger() const;

  template<typename MessageT, typename CallbackT>
  std::shared_ptr<Subscription<MessageT>> create_subscription(
    const std::string & topic, std::size_t depth, CallbackT && callback)
  {
    (void)topic;
    (void)depth;
    (void)callback;
    return nullptr;
  }

  template<typename DurationRepT, typename DurationT, typename CallbackT>
  std::shared_ptr<TimerBase> create_wall_timer(
    std::chrono::duration<DurationRepT, DurationT> period, CallbackT callback)
  {
    (void)period;
    return std::shared_ptr<GenericTimer<CallbackT>>();
  }
};

struct rcl_wait_set_t
{
  void ** subscriptions;
  void ** timers;
};

class WaitSet;

enum class WaitResultKind { Ready, Timeout, Empty };

class WaitResult
{
public:
  WaitResultKind kind() const;
  const WaitSet & get_wait_set() const;
};

class WaitSet
{
public:
  struct SubscriptionEntry
  {
    SubscriptionEntry(std::shared_ptr<SubscriptionBase> subscription = nullptr);  // NOLINT
  };
  struct WaitableEntry
  {
    WaitableEntry(std::shared_ptr<Waitable> waitable = nullptr);  // NOLINT
  };
  explicit WaitSet(
    const std::vector<SubscriptionEntry> & subscriptions = {},
    const std::vector<std::shared_ptr<GuardCondition>> & guard_conditions = {},
    const std::vector<std::shared_ptr<TimerBase>> & timers = {},
    const std::vector<std::shared_ptr<ClientBase>> & clients = {},
    const std::vector<std::shared_ptr<ServiceBase>> & services = {},
    const std::vector<WaitableEntry> & waitables = {});
  template<class Rep, class Period>
  WaitResult wait(std::chrono::duration<Rep, Period> time_to_wait)
  {
    (void)time_to_wait;
    return WaitResult();
  }
  const rcl_wait_set_t & get_rcl_wait_set() const;
};
}  // namespace rclcpp
