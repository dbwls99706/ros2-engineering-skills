// Test double for the vendor protocol library named in the
// references/hardware-interface.md examples. It records every device access so
// tests can count opens, closes, sends and accesses to a closed port. It also
// provides the helper names used by earlier revisions of the examples
// (read_encoders(port) returning a struct, send_zero_velocity, reopen) so old
// and new examples compile against the same double.
#pragma once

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
  std::vector<double> positions;
  std::vector<double> last_sent;
};

inline FakeDevice & device()
{
  static FakeDevice fake;
  return fake;
}
}  // namespace hwi_stub

class SerialPort
{
public:
  bool is_open() const { return open_; }
  void close()
  {
    if (open_) {
      ++hwi_stub::device().closes;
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
  for (size_t i = 0; i < positions.size() && i < fake.positions.size(); ++i) {
    positions[i] = fake.positions[i];
  }
  for (auto & velocity : velocities) {
    velocity = 0.0;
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
  ++hwi_stub::device().sends;
  hwi_stub::device().last_sent = commands;
  return true;
}

inline bool send_stop_request(SerialPort & port)
{
  if (!stub_touch(port)) {
    return false;
  }
  ++hwi_stub::device().stop_requests;
  return true;
}

inline bool send_zero_velocity(SerialPort & port) { return send_stop_request(port); }
inline bool send_safe_command(SerialPort & port) { return send_stop_request(port); }
