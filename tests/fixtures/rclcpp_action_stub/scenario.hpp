// Shared helpers for the action server scenario drivers.
#pragma once

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <map>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>

namespace scenario
{
inline std::vector<std::string> & failures()
{
  static std::vector<std::string> list;
  return list;
}

inline void expect(bool condition, const std::string & what)
{
  if (!condition) {
    failures().push_back(what);
  }
}

// Poll until pred() holds; false after the timeout (the schedule is real time,
// the examples sleep 100 ms per cycle).
inline bool wait_until(const std::function<bool()> & pred, int timeout_ms = 3000)
{
  const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
  while (!pred()) {
    if (std::chrono::steady_clock::now() > deadline) {
      return false;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
  }
  return true;
}

inline std::vector<std::string> terminal(int id)
{
  auto & rec = rclcpp_action::stub::recorder();
  std::lock_guard<std::mutex> lock(rec.mutex);
  auto found = rec.terminal.find(id);
  return found == rec.terminal.end() ? std::vector<std::string>{} : found->second;
}

inline bool has_terminal(int id)
{
  return !terminal(id).empty();
}

inline long elapsed_ms(std::chrono::steady_clock::time_point since)
{
  return static_cast<long>(std::chrono::duration_cast<std::chrono::milliseconds>(
           std::chrono::steady_clock::now() - since).count());
}

inline void set_mode(const char * mode)
{
  using rclcpp_action::stub::DtorMode;
  if (std::strcmp(mode, "humble-kilted") == 0) {
    rclcpp_action::stub::dtor_mode() = DtorMode::CancelUncaught;
  } else if (std::strcmp(mode, "lyrical-rolling") == 0) {
    rclcpp_action::stub::dtor_mode() = DtorMode::AbortFirstCaught;
  } else {
    std::fprintf(stderr, "unknown destructor mode %s\n", mode);
    std::exit(2);
  }
}

// Every goal that was accepted reached exactly one terminal state, and no
// terminal call was refused by the state machine.
inline void check_invariants(const std::vector<int> & accepted)
{
  auto & rec = rclcpp_action::stub::recorder();
  std::lock_guard<std::mutex> lock(rec.mutex);
  for (int id : accepted) {
    auto found = rec.terminal.find(id);
    const size_t count = found == rec.terminal.end() ? 0 : found->second.size();
    if (count != 1) {
      failures().push_back(
        "goal " + std::to_string(id) + " reached " + std::to_string(count) +
        " terminal states");
    }
  }
  if (rec.rejected_terminal_calls != 0) {
    failures().push_back(
      std::to_string(rec.rejected_terminal_calls) + " terminal call(s) refused by rcl");
  }
}

inline int report(const char * name)
{
  auto & rec = rclcpp_action::stub::recorder();
  {
    std::lock_guard<std::mutex> lock(rec.mutex);
    for (const auto & line : rec.lines) {
      std::printf("RECORD %s\n", line.c_str());
    }
    for (const auto & entry : rec.terminal) {
      std::string states;
      for (const auto & state : entry.second) {
        states += (states.empty() ? "" : ",") + state;
      }
      std::printf("TERMINAL %d %s\n", entry.first, states.c_str());
    }
  }
  for (const auto & failure : failures()) {
    std::printf("FAIL %s: %s\n", name, failure.c_str());
  }
  std::printf("DONE %s %s\n", name, failures().empty() ? "PASS" : "FAIL");
  std::fflush(stdout);
  return failures().empty() ? 0 : 1;
}
}  // namespace scenario
