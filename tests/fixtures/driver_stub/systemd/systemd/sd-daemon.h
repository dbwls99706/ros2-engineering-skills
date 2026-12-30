/* Test double: declarations as in sd-daemon.h of systemd; the messages go to a log. */
#pragma once

#include <cstdint>
#include <string>

namespace driver_stub
{
inline std::string notified;           // READY=1 and WATCHDOG=1, in order
inline uint64_t watchdog_timeout = 0;  // WATCHDOG_USEC for this process, 0 = none
}  // namespace driver_stub

inline int sd_notify(int, const char * state)
{
  driver_stub::notified += std::string(state) + " ";
  return 1;
}

inline int sd_watchdog_enabled(int, uint64_t * timeout)
{
  if (driver_stub::watchdog_timeout == 0) {return 0;}
  *timeout = driver_stub::watchdog_timeout;
  return 1;
}
