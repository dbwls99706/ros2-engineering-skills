// Test double for the vendor protocol library named in the
// references/hardware-interface.md examples. It records every device access so
// tests can count opens, closes, sends and accesses to a closed port, and keeps
// the order of the accesses that change the device. Every failure of the contract
// can be injected, and so can a driver that breaks it (incomplete, non-finite).
// It passes bad values on unchanged, so that the example has to find them. It also
// provides the helper names used by earlier revisions of the examples
// (read_encoders(port) returning a struct, send_zero_velocity, reopen) so old
// and new examples compile against the same double.
#pragma once

#include <stdexcept>
#include <string>
#include <vector>

namespace hwi_stub
{
struct FakeDevice
{
  int opens = 0;
  int closes = 0;
  int closed_access = 0;
  int send_calls = 0;
  int sends = 0;
  int stop_requests = 0;
  int reads = 0;
  bool open_fails = false;
  int fail_next_reads = 0;
  bool always_invalid = false;
  bool open_throws = false;
  bool read_throws = false;
  int fail_next_sends = 0;  // the send fails on an open port
  bool send_throws = false;
  bool stop_fails = false;
  bool stop_throws = false;
  bool close_fails = false;   // the port stays open
  bool close_throws = false;  // the port stays open
  int partial_frame = -1;     // read_encoders() writes only this many joints and returns true
  int resize_frame = -1;      // read_encoders() resizes the buffers and returns true
  std::string log;            // open, send, stop and close attempts, in order
  std::vector<double> positions;
  std::vector<double> velocities;  // 0.0 where not set
  std::vector<double> last_sent;
};

inline FakeDevice & device()
{
  static FakeDevice fake;
  return fake;
}

inline void device_log(const char * access) { device().log += (device().log.empty() ? "" : ",") + std::string(access); }
}  // namespace hwi_stub

class SerialPort
{
public:
  bool is_open() const { return open_; }
  void close()
  {
    auto & fake = hwi_stub::device();
    if (open_) {
      hwi_stub::device_log("close");
      if (fake.close_throws) {
        throw std::runtime_error("close");
      }
      if (fake.close_fails) {
        return;
      }
      ++fake.closes;
    }
    open_ = false;
  }
  bool reopen(const std::string &, int)
  {
    ++hwi_stub::device().opens;
    open_ = !hwi_stub::device().open_fails;
    return open_;
  }
  void stub_set_open(bool open) { open_ = open; }

private:
  bool open_ = false;
};

inline SerialPort open_serial(const std::string &, int)
{
  SerialPort port;
  hwi_stub::device_log("open");
  if (hwi_stub::device().open_throws) {
    throw std::runtime_error("open");
  }
  ++hwi_stub::device().opens;
  port.stub_set_open(!hwi_stub::device().open_fails);
  return port;
}

inline bool stub_touch(const SerialPort & port)
{
  if (!port.is_open()) {
    ++hwi_stub::device().closed_access;
    return false;
  }
  return true;
}

inline bool stub_read_ok()
{
  auto & fake = hwi_stub::device();
  ++fake.reads;
  if (fake.read_throws) {
    throw std::runtime_error("read");
  }
  if (fake.always_invalid) {
    return false;
  }
  if (fake.fail_next_reads > 0) {
    --fake.fail_next_reads;
    return false;
  }
  return true;
}

inline bool read_encoders(SerialPort & port, std::vector<double> & positions, std::vector<double> & velocities)
{
  if (!stub_touch(port) || !stub_read_ok()) {
    return false;
  }
  const auto & fake = hwi_stub::device();
  if (fake.resize_frame >= 0) {
    positions.resize(static_cast<size_t>(fake.resize_frame));
    velocities.resize(static_cast<size_t>(fake.resize_frame));
  }
  const size_t written = fake.partial_frame < 0 ? positions.size() : static_cast<size_t>(fake.partial_frame);
  for (size_t i = 0; i < written && i < positions.size() && i < fake.positions.size(); ++i) {
    positions[i] = fake.positions[i];
    velocities[i] = i < fake.velocities.size() ? fake.velocities[i] : 0.0;
  }
  return true;
}

struct EncoderData
{
  bool valid = false;
  std::vector<double> positions;
  std::vector<double> velocities;
};

inline EncoderData read_encoders(SerialPort & port)
{
  EncoderData data;
  if (!stub_touch(port) || !stub_read_ok()) {
    return data;
  }
  data.valid = true;
  data.positions = hwi_stub::device().positions;
  data.velocities.assign(data.positions.size(), 0.0);
  return data;
}

inline bool send_commands(SerialPort & port, const std::vector<double> & commands)
{
  ++hwi_stub::device().send_calls;
  if (!stub_touch(port)) {
    return false;
  }
  auto & fake = hwi_stub::device();
  hwi_stub::device_log("send");
  if (fake.send_throws) {
    throw std::runtime_error("send");
  }
  if (fake.fail_next_sends > 0) {
    --fake.fail_next_sends;
    return false;
  }
  ++fake.sends;
  fake.last_sent = commands;
  return true;
}

inline bool send_stop_request(SerialPort & port)
{
  if (!stub_touch(port)) {
    return false;
  }
  auto & fake = hwi_stub::device();
  hwi_stub::device_log("stop");
  if (fake.stop_throws) {
    throw std::runtime_error("stop");
  }
  if (fake.stop_fails) {
    return false;
  }
  ++fake.stop_requests;
  return true;
}

inline bool send_zero_velocity(SerialPort & port) { return send_stop_request(port); }
inline bool send_safe_command(SerialPort & port) { return send_stop_request(port); }
