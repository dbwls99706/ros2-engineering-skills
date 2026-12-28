// Signatures transplanted from ros2_control hardware_interface/handle.hpp and
// hardware_info.hpp: 4.50.0 (HWI_STUB_ROS2_CONTROL=4) and 6.14.0 (=6).
// - Handle values start as NaN without an initial value (4.50.0 L94).
// - get_value() is deprecated in 4.50.0 (L310-312) and absent in 6.14.0;
//   get_optional<T>() (4.50.0 L337, 6.14.0 L326) and the non-blocking
//   get_value(T&, bool) / set_value(const T&, bool) are [[nodiscard]].
// - The Handle(prefix, interface, double*) constructor is deprecated in 4.50.0
//   (L72-73) and absent in 6.14.0; Handle(prefix, interface, data_type,
//   initial_value) exists in both (4.50.0 L81, 6.14.0 L75).
// A "busy" flag stands in for a contended handle lock (try_lock failing).
#pragma once

#include <limits>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

#include "hwi_stub/base.hpp"

namespace hardware_interface
{
struct InterfaceInfo
{
  std::string name;
  std::string min;
  std::string max;
  std::string initial_value;
  std::string data_type = "double";
  int size = 0;
  bool enable_limits = true;
  std::unordered_map<std::string, std::string> parameters;
};

struct ComponentInfo
{
  std::string name;
  std::string type;
  std::vector<InterfaceInfo> command_interfaces;
  std::vector<InterfaceInfo> state_interfaces;
  std::unordered_map<std::string, std::string> parameters;
  bool enable_limits = true;
};

struct HardwareInfo
{
  std::string name;
  std::string type;
  std::unordered_map<std::string, std::string> hardware_parameters;
  std::vector<ComponentInfo> joints;
  std::vector<ComponentInfo> sensors;
  std::vector<ComponentInfo> gpios;
};

struct InterfaceDescription
{
  InterfaceDescription(const std::string & prefix_name_in, const InterfaceInfo & interface_info_in)
  : prefix_name(prefix_name_in), interface_info(interface_info_in),
    interface_name(prefix_name_in + "/" + interface_info_in.name)
  {
  }
  std::string prefix_name;
  InterfaceInfo interface_info;
  std::string interface_name;
  const std::string & get_name() const { return interface_name; }
};

struct HardwareComponentInterfaceParams
{
  HardwareInfo hardware_info;
};

class Handle
{
public:
#if HWI_STUB_ROS2_CONTROL < 6
  [[deprecated("Use InterfaceDescription for initializing the Interface")]]
  Handle(const std::string & prefix_name, const std::string & interface_name, double * value_ptr)
  : prefix_name_(prefix_name), interface_name_(interface_name),
    handle_name_(prefix_name + "/" + interface_name), value_ptr_(value_ptr)
  {
  }
#endif

  explicit Handle(
    const std::string & prefix_name, const std::string & interface_name,
    const std::string & data_type = "double", const std::string & initial_value = "")
  : prefix_name_(prefix_name), interface_name_(interface_name),
    handle_name_(prefix_name + "/" + interface_name)
  {
    (void)data_type;
    value_ = initial_value.empty() ? std::numeric_limits<double>::quiet_NaN() : std::stod(initial_value);
  }

  explicit Handle(const InterfaceDescription & description)
  : Handle(description.prefix_name, description.interface_info.name,
           description.interface_info.data_type, description.interface_info.initial_value)
  {
  }

  Handle(const Handle &) = delete;
  Handle & operator=(const Handle &) = delete;
  Handle(Handle && other) noexcept
  : prefix_name_(std::move(other.prefix_name_)), interface_name_(std::move(other.interface_name_)),
    handle_name_(std::move(other.handle_name_)), value_(other.value_),
    value_ptr_(other.value_ptr_ == &other.value_ ? nullptr : other.value_ptr_)
  {
  }
  virtual ~Handle() = default;

  const std::string & get_name() const { return handle_name_; }
  const std::string & get_interface_name() const { return interface_name_; }
  const std::string & get_prefix_name() const { return prefix_name_; }

#if HWI_STUB_ROS2_CONTROL < 6
  [[deprecated("Use std::optional<T> get_optional() instead to retrieve the value.")]]
  double get_value() const
  {
    return busy_ ? std::numeric_limits<double>::quiet_NaN() : ref();
  }
#endif

  template <typename T = double>
  [[nodiscard]] std::optional<T> get_optional() const
  {
    if (busy_) {
      return std::nullopt;
    }
    return static_cast<T>(ref());
  }

  template <typename T>
  [[nodiscard]] bool get_value(T & value, bool wait_for_lock) const
  {
    if (busy_ && !wait_for_lock) {
      return false;
    }
    value = static_cast<T>(ref());
    return true;
  }

  template <typename T>
  [[nodiscard]] bool set_value(const T & value, bool wait_for_lock)
  {
    if (busy_ && !wait_for_lock) {
      return false;
    }
    ref() = static_cast<double>(value);
    return true;
  }

  template <typename T>
  [[nodiscard]] bool set_value(const T & value)
  {
    return set_value(value, false);
  }

  // Test hook: while busy, non-blocking accessors fail as on a contended lock.
  void stub_set_busy(bool busy) const { busy_ = busy; }
  double stub_raw() const { return ref(); }

private:
  double & ref() const { return value_ptr_ ? *value_ptr_ : value_; }

  std::string prefix_name_;
  std::string interface_name_;
  std::string handle_name_;
  mutable double value_ = std::numeric_limits<double>::quiet_NaN();
  double * value_ptr_ = nullptr;
  mutable bool busy_ = false;
};

class StateInterface : public Handle
{
public:
  using Handle::Handle;
  explicit StateInterface(const InterfaceDescription & description) : Handle(description) {}
  using SharedPtr = std::shared_ptr<StateInterface>;
  using ConstSharedPtr = std::shared_ptr<const StateInterface>;
};

class CommandInterface : public Handle
{
public:
  using Handle::Handle;
  explicit CommandInterface(const InterfaceDescription & description) : Handle(description) {}
  CommandInterface(const CommandInterface &) = delete;
  CommandInterface(CommandInterface &&) = default;
  using SharedPtr = std::shared_ptr<CommandInterface>;
};
}  // namespace hardware_interface
