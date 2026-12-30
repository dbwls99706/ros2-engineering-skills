// Test double for the device library of the driver in references/deployment.md section 9.
// It logs what reaches the device; every failure of the contract can be switched on.
#pragma once

#include <chrono>
#include <cmath>
#include <functional>
#include <string>

namespace driver_stub
{
struct Device
{
  bool open_fails = false;
  bool closed = false;     // the port closed without the driver
  bool send_fails = false;
  int missing_acks = 0;    // that many of the next stop requests get no answer
  std::function<void()> while_waiting;  // what else happens while the driver waits for the ACK
  std::string log;  // open, close, stop and v<velocity>, in order
  void add(const std::string & entry) { log += (log.empty() ? "" : " ") + entry; }
};
inline Device & device()
{
  static Device instance;
  return instance;
}
}  // namespace driver_stub

class SerialPort
{
public:
  bool open()
  {
    open_ = !driver_stub::device().open_fails;
    driver_stub::device().add(open_ ? "open" : "no-open");
    return open_;
  }
  bool is_open() const { return open_ && !driver_stub::device().closed; }
  void close()
  {
    if (is_open()) {driver_stub::device().add("close");}
    open_ = false;
  }

private:
  bool open_ = false;
};

inline bool send_velocity(SerialPort & port, double velocity)
{
  auto & device = driver_stub::device();
  if (!port.is_open() || device.send_fails) {
    device.add("lost");
    return false;
  }
  device.add(std::isfinite(velocity) ? "v" + std::to_string(static_cast<int>(velocity)) : "not-finite");
  return true;
}

inline bool send_zero_velocity_and_wait_for_ack(SerialPort & port, std::chrono::milliseconds)
{
  auto & device = driver_stub::device();
  if (!port.is_open()) {
    return false;
  }
  device.add("stop");
  if (device.while_waiting) {device.while_waiting();}
  if (device.missing_acks > 0) {
    --device.missing_acks;
    return false;
  }
  return true;
}
