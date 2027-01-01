// Uses the installed test_hw_pkg from another package: creates the object, extends the class,
// loads it with pluginlib, and drives it through the real ResourceManager. No node, no
// controller manager, no device.
#include <cstdio>
#include <cstdlib>
#include <memory>
#include <new>
#include <string>

#include <hardware_interface/resource_manager.hpp>
#include <pluginlib/class_loader.hpp>
#include <rclcpp/rclcpp.hpp>

#include "scenarios.hpp"

using hw_consumer::check;
using Hardware = test_hw_pkg::TestHwPkgHardware;

// Counts the objects that have the size of Hardware in this program. The installed library
// allocates its own with this operator too, so a class of another size there is seen.
static std::size_t hardware_sized = 0;

void * operator new(std::size_t size)
{
  hardware_sized += size == sizeof(Hardware);
  if (void * memory = std::malloc(size)) {
    return memory;
  }
  throw std::bad_alloc();
}
void operator delete(void * memory) noexcept {std::free(memory);}
void operator delete(void * memory, std::size_t) noexcept {std::free(memory);}

static std::string robot_with(const std::string & plugin)
{
  std::string links = "<link name=\"base\"/>", joints;
  const char * states[] = {
    "<state_interface name=\"position\"><param name=\"initial_value\">0.25</param></state_interface>"
    "<state_interface name=\"velocity\"/>",
    "<state_interface name=\"velocity\"/>"
    "<state_interface name=\"position\"><param name=\"initial_value\">-1.25</param></state_interface>",
    "<state_interface name=\"position\"/>"};
  for (std::size_t i = 0; i < hw_consumer::JOINTS; ++i) {
    const std::string number = std::to_string(i + 1);
    links += "<link name=\"link" + number + "\"/><joint name=\"joint" + number +
      "\" type=\"revolute\"><parent link=\"base\"/><child link=\"link" + number +
      "\"/><axis xyz=\"0 0 1\"/><limit lower=\"-10\" upper=\"10\" effort=\"1\" velocity=\"1\"/></joint>";
    joints += "<joint name=\"joint" + number + "\"><command_interface name=\"position\"/>" + states[i] +
      "</joint>";
  }
  return "<?xml version=\"1.0\"?><robot name=\"robot\">" + links +
         "<ros2_control name=\"System\" type=\"system\"><hardware><plugin>" + plugin +
         "</plugin></hardware>" + joints + "</ros2_control></robot>";
}

class Rig
{
public:
  explicit Rig(const std::string & plugin)
  {
#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
    hardware_interface::ResourceManagerParams params;
    params.robot_description = robot_with(plugin);
    params.clock = std::make_shared<rclcpp::Clock>();
    manager_ = std::make_unique<hardware_interface::ResourceManager>(params, true);
#else
    manager_ = std::make_unique<hardware_interface::ResourceManager>(robot_with(plugin));
#endif
  }

  int to(int target)
  {
    const char * labels[] = {"unknown", "unconfigured", "inactive", "active"};
    rclcpp_lifecycle::State state(static_cast<std::uint8_t>(target), labels[target]);
    manager_->set_component_state("System", state);
    return manager_->get_components_status().at("System").state.id();
  }

  void cycle()
  {
    const rclcpp::Duration period(0, 10000000);
    manager_->write(time_, period);
    time_ += period;
    manager_->read(time_, period);
  }

  double position(std::size_t joint) {return get(manager_->claim_state_interface(name(joint)));}
  double command(std::size_t joint) {return get(manager_->claim_command_interface(name(joint)));}
  void set_command(std::size_t joint, double value)
  {
    auto interface = manager_->claim_command_interface(name(joint));
    static_cast<void>(interface.set_value(value));
  }

private:
  static std::string name(std::size_t joint)
  {
    return "joint" + std::to_string(joint + 1) + "/position";
  }

  template<class Interface>
  static double get(const Interface & interface)
  {
#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
    return interface.get_optional().value();
#else
    return interface.get_value();
#endif
  }

  std::unique_ptr<hardware_interface::ResourceManager> manager_;
  rclcpp::Time time_{1, 0, RCL_SYSTEM_TIME};
};

int main()
{
  std::printf("size of the hardware class: %zu\n", sizeof(Hardware));
  using hardware_interface::CallbackReturn;
  const rclcpp_lifecycle::State state;
  {
    auto hardware = std::make_unique<Hardware>();
    check(hardware->on_init(test_hw_pkg::OnInitArgType()) == CallbackReturn::SUCCESS, "on_init()");
    check(hardware->on_configure(state) == CallbackReturn::SUCCESS, "on_configure()");
  }
  std::puts("created and destroyed");
  {
    hw_consumer::FaultyHardware hardware;
    check(hardware.on_init(test_hw_pkg::OnInitArgType()) == CallbackReturn::SUCCESS, "on_init()");
    check(hardware.on_configure(state) == CallbackReturn::SUCCESS, "on_configure()");
    check(hardware.on_activate(state) == CallbackReturn::SUCCESS, "on_activate()");
    check(hardware.intact(), "the library uses no memory of the derived class");
  }
  std::puts("extended");
  {
    pluginlib::ClassLoader<hardware_interface::SystemInterface> loader(
      "hardware_interface", "hardware_interface::SystemInterface");
    const std::size_t before = hardware_sized;
    const auto hardware = loader.createSharedInstance("test_hw_pkg/TestHwPkgHardware");
    check(hardware_sized > before, "the class has the same size here and in the installed library");
    check(dynamic_cast<Hardware *>(hardware.get()) != nullptr, "the plugin is the class of the header");
  }
  std::puts("loaded with pluginlib");
  {
    Rig rig("test_hw_pkg/TestHwPkgHardware");
    hw_consumer::check_commands(rig);
  }
  std::puts("commands checked");
  {
    Rig rig("hw_consumer/FaultyHardware");
    hw_consumer::check_faults(rig);
  }
  std::printf("%d failed\n", hw_consumer::failures);
  return hw_consumer::failures != 0;
}
