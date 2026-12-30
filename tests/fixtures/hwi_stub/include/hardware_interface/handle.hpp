// Signatures transplanted from ros2_control hardware_interface/handle.hpp and
// hardware_info.hpp: 4.50.0 (HWI_STUB_ROS2_CONTROL=4) and 6.14.0 (=6).
// - Handle values start as NaN without an initial value (4.50.0 L94).
// - get_value() is deprecated in 4.50.0 (L310-312) and absent in 6.14.0;
//   get_optional<T>() (4.50.0 L337, 6.14.0 L326) and the non-blocking
//   get_value(T&, bool) / set_value(const T&, bool) are [[nodiscard]].
// - The Handle(prefix, interface, double*) constructor is deprecated in 4.50.0
//   (L72-73) and absent in 6.14.0; Handle(prefix, interface, data_type,
//   initial_value) exists in both (4.50.0 L81, 6.14.0 L75).
// - A handle stores one data type and throws when it is accessed as another one
//   (4.50.0 L545-561, L597-638); an unknown type name throws in the constructor.
// - =2 is Humble 2.54.4 (handle.hpp L27-139): the handle is a pointer to a double
//   that the hardware class owns, and InterfaceInfo::data_type has no default; the
//   parser writes "double" (component_parser.cpp L280).
// A "busy" flag stands in for a contended handle lock (try_lock failing).
#pragma once

#include <limits>
#include <memory>
#include <optional>
#include <set>
#include <stdexcept>
#include <string>
#include <type_traits>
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
#if HWI_STUB_ROS2_CONTROL < 4
  std::string data_type;
#else
  std::string data_type = "double";
#endif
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

#if HWI_STUB_ROS2_CONTROL < 4
class Handle
{
public:
  Handle(const std::string & prefix_name, const std::string & interface_name, double * value_ptr)
  : name_(prefix_name + "/" + interface_name), value_ptr_(value_ptr)
  {
  }
  const std::string & get_name() const { return name_; }
  double get_value() const { return *value_ptr_; }
  void set_value(double value) { *value_ptr_ = value; }

private:
  std::string name_;
  double * value_ptr_;
};

class StateInterface : public Handle
{
public:
  using Handle::Handle;
};

class CommandInterface : public Handle
{
public:
  using Handle::Handle;
};
#else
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

// The data types that the examples store, by their URDF name.
template <typename T>
bool stub_is_type(const std::string & data_type)
{
  return data_type == (std::is_same_v<T, double> ? "double" : std::is_same_v<T, float> ? "float32" :
                       std::is_same_v<T, bool> ? "bool" : "");
}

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
    handle_name_(prefix_name + "/" + interface_name), data_type_(data_type)
  {
    static const std::set<std::string> known = {
      "double", "float32", "bool", "uint8", "int8", "uint16", "int16", "uint32", "int32"};
    if (known.count(data_type) == 0) {
      throw std::runtime_error("Invalid data type: '" + data_type + "' for interface: " + handle_name_);
    }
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
    handle_name_(std::move(other.handle_name_)), data_type_(std::move(other.data_type_)), value_(other.value_),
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
    check_type<T>();
    return static_cast<T>(ref());
  }

  template <typename T>
  [[nodiscard]] bool get_value(T & value, bool wait_for_lock) const
  {
    if (busy_ && !wait_for_lock) {
      return false;
    }
    check_type<T>();
    value = static_cast<T>(ref());
    return true;
  }

  template <typename T>
  [[nodiscard]] bool set_value(const T & value, bool wait_for_lock)
  {
    if (busy_ && !wait_for_lock) {
      return false;
    }
    check_type<T>();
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
  template <typename T>
  void check_type() const
  {
    if (!stub_is_type<T>(data_type_)) {
      throw std::runtime_error("Invalid data type access for interface: " + handle_name_);
    }
  }

  std::string prefix_name_;
  std::string interface_name_;
  std::string handle_name_;
  std::string data_type_ = "double";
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
#endif
}  // namespace hardware_interface
