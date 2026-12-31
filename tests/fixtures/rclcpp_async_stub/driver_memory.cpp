// Scenarios for the memory lock of references/realtime.md section 4, with the real
// Linux calls. fence.inc holds RTController and lock_process_memory(), unchanged.
// Each scenario is a process of its own.
#include <grp.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <unistd.h>

#include <cerrno>
#include <fstream>
#include <iostream>
#include <memory>
#include <system_error>

#include <rclcpp/rclcpp.hpp>
#include <trajectory_msgs/msg/joint_trajectory_point.hpp>

#include "events.hpp"

#include "fence.inc"

using check::expect;

// Locked memory of this process in KiB.
static long locked()
{
  std::ifstream status("/proc/self/status");
  std::string word;
  while (status >> word) {
    if (word == "VmLck:") {
      long value = -1;
      status >> value;
      return value;
    }
  }
  return -1;
}

static void * lock_one_page()
{
  const long size = sysconf(_SC_PAGESIZE);
  void * page = mmap(nullptr, size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  expect(page != MAP_FAILED && mlock(page, size) == 0, "precondition: another part can lock a page");
  expect(locked() > 0, "precondition: the page counts as locked");
  return page;
}

static void a_node_keeps_the_locks_of_others()
{
  lock_one_page();
  const long before = locked();
  auto node = std::make_unique<RTController>();
  expect(locked() == before, "the node does not lock the process");
  node.reset();
  expect(locked() == before, "the lock of the other part is still there without the node");
}

static void a_refused_lock_is_an_error()
{
  const rlimit none{0, 0};
  expect(setrlimit(RLIMIT_MEMLOCK, &none) == 0, "precondition: limit 0");
  if (geteuid() == 0) {  // root ignores the limit
    expect(setgroups(0, nullptr) == 0 && setgid(65534) == 0 && setuid(65534) == 0,
      "precondition: privileges dropped");
  }
  bool refused = false;
  try {
    lock_process_memory();
  } catch (const std::system_error & error) {
    refused = error.code().value() == EPERM || error.code().value() == ENOMEM;
  }
  expect(refused, "lock_process_memory() reports that the kernel refused");
}

int main(int argc, char ** argv)
{
  return check::play(argc, argv, {
      {"a_node_keeps_the_locks_of_others", a_node_keeps_the_locks_of_others},
      {"a_refused_lock_is_an_error", a_refused_lock_is_an_error},
    });
}
