// Shared helpers of the drivers in this directory: named events that put the
// steps of two threads in a fixed order, checks, and the fakes for the calls that
// need privileges.
#pragma once

#include <pthread.h>
#include <sched.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <functional>
#include <map>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <vector>

namespace events
{
inline std::mutex mutex;
inline std::condition_variable changed;
inline std::set<std::string> seen;

inline void signal(const std::string & name)
{
  std::lock_guard<std::mutex> lock(mutex);
  seen.insert(name);
  changed.notify_all();
}

// Without a time limit: a step that never comes hangs the scenario, and the test
// reports a hang.
inline void wait(const std::string & name)
{
  std::unique_lock<std::mutex> lock(mutex);
  changed.wait(lock, [&name]() {return seen.count(name) != 0;});
}

inline bool has(const std::string & name)
{
  std::lock_guard<std::mutex> lock(mutex);
  return seen.count(name) != 0;
}
}  // namespace events

namespace check
{
inline std::vector<std::string> failures;

inline void expect(bool condition, const std::string & what)
{
  if (!condition) {
    failures.push_back(what);
  }
}

inline int play(int argc, char ** argv, const std::map<std::string, std::function<void()>> & scenarios)
{
  if (argc != 2 || std::string(argv[1]) == "--list") {
    for (const auto & entry : scenarios) {
      std::printf("%s\n", entry.first.c_str());
    }
    return argc == 2 ? 0 : 2;
  }
  scenarios.at(argv[1])();
  for (const auto & failure : failures) {
    std::printf("FAIL %s\n", failure.c_str());
  }
  std::printf("DONE %s %s\n", argv[1], failures.empty() ? "PASS" : "FAIL");
  return failures.empty() ? 0 : 1;
}
}  // namespace check

namespace fake
{
// Set before the RT thread starts.
inline std::function<void()> during_setup;
inline int priority_result{0};
inline int affinity_result{0};
inline std::atomic<int> priority{0};
inline std::atomic<int> cpu{-1};
inline std::atomic<bool> setup_done{false};
inline std::thread::id rt_thread;  // valid when setup_done is true

inline int setschedparam(pthread_t, int policy, const sched_param * param)
{
  if (during_setup) {
    during_setup();
  }
  if (priority_result == 0 && policy == SCHED_FIFO) {
    priority = param->sched_priority;
    rt_thread = std::this_thread::get_id();
    setup_done = true;
  }
  return priority_result;
}

inline int setaffinity(pthread_t, std::size_t, const cpu_set_t * cpuset)
{
  for (int i = 0; affinity_result == 0 && i < CPU_SETSIZE; ++i) {
    if (CPU_ISSET(i, cpuset)) {
      cpu = i;
    }
  }
  return affinity_result;
}
}  // namespace fake
