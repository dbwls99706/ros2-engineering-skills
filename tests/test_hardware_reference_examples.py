"""Executable checks of the ros2_control examples in references/hardware-interface.md.

The System interface example (section 2), the transient-read example that replaces
its read() (section 10) and the chaining controller (section 4) are compiled
against tests/fixtures/hwi_stub, which carries only signatures transplanted from
ros2_control 2.54.4 (Humble), 4.50.0 (Jazzy) and 6.14.0 (Lyrical), and
driven through the lifecycle gates of hardware_component.cpp 4.50.0 and 6.14.0 and
system.cpp 2.54.4 (Humble). A fake device counts opens, closes, sends and accesses to
a closed port. For the recovery of section 10 the harness also has a model of a
forward_command_controller. The same sources are compiled against the real headers by
tests/check_reference_5b_static.py, which also names the fences.
Upstream lines are cited in the stub headers and in docs/sources.json.

Without g++/clang++ the compiler tests are skipped; a skip is not a pass.
"""

import math
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest
import yaml

from tests import check_reference_5b_static as gate
from tests.doc_fences import ROOT, Fence, brace_body, fences, strip_cpp
from tests.doc_markdown import paragraphs, parts, sections

DOC = 'hardware-interface.md'
STUB = ROOT / 'tests' / 'fixtures' / 'hwi_stub' / 'include'
COMPILER = shutil.which('g++') or shutil.which('clang++')
needs_compiler = pytest.mark.skipif(COMPILER is None, reason='no C++ compiler')

SYSTEM_MARKER = 'class MyRobotHardware : public hardware_interface::SystemInterface'
CHAIN_MARKER = 'public controller_interface::ChainableControllerInterface'


def _doc_lines():
    return (ROOT / 'references' / DOC).read_text(encoding='utf-8').splitlines()


def _fence_containing(marker, lang='cpp'):
    found = [f for f in fences(lang, files=[DOC]) if marker in f.code]
    assert len(found) == 1, f'expected one {lang} fence containing {marker!r}, got {len(found)}'
    return found[0]


def _first_fence_after(heading, lang):
    lines = _doc_lines()
    start = next(i for i, line in enumerate(lines) if line.strip() == heading) + 1
    nxt = next((i for i in range(start, len(lines)) if re.match(r'#{1,6} ', lines[i])), len(lines))
    found = [f for f in fences(lang, files=[DOC]) if start < f.line <= nxt + 1]
    assert found, f'no {lang} fence under {heading!r}'
    return found[0]


def _method_span(code, signature_regex):
    """(start of the declaring line, index after the closing brace) of one in-class method."""
    stripped = strip_cpp(code)
    match = re.search(signature_regex, stripped)
    assert match, f'method {signature_regex!r} not found'
    span = brace_body(stripped, match.end())
    assert span, f'no body for {signature_regex!r}'
    line_start = stripped.rfind('\n', 0, match.start()) + 1
    return line_start, span[1] + 1


def system_example():
    return _fence_containing(SYSTEM_MARKER).code


def section10_read():
    return _first_fence_after('### Transient vs fatal errors', 'cpp').code


def system_with_section10_read():
    """Section 2 class with its read() replaced by the section 10 snippet, as the doc says."""
    return _with_section10_read(system_example())


def _with_section10_read(code):
    start, end = _method_span(code, r'hardware_interface::return_type\s+read\s*\(')
    return code[:start] + section10_read() + code[end:]


def humble_example():
    return gate.example_source('humble', fences('cpp', files=[DOC]))


def device_header():
    return _fence_containing('class %s' % gate.DEVICE_CLASS).code


HARNESS = r'''
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <map>
#include <memory>
#include <string>

#if HWI_STUB_ROS2_CONTROL < 4
// Humble exports raw addresses: overwrite freed memory and never reuse it, so that a
// stale address cannot show a plausible value.
void operator delete(void *) noexcept {}
void operator delete(void * memory, std::size_t size) noexcept { std::memset(memory, 0x7f, size); }
#endif

#ifndef HARDWARE
#define HARDWARE my_robot_driver::MyRobotHardware
#endif
using hardware_interface::CallbackReturn;
using hardware_interface::return_type;
using lifecycle_msgs::msg::State;

static hardware_interface::HardwareInfo robot(int joints)
{
  hardware_interface::HardwareInfo info;
  info.name = "my_robot_hardware";
  info.hardware_parameters["serial_port"] = "/dev/null-fake";
  info.hardware_parameters["baud_rate"] = "115200";
  for (int i = 0; i < joints; ++i) {
    hardware_interface::ComponentInfo joint;
    joint.name = "joint_" + std::to_string(i + 1);
    hardware_interface::InterfaceInfo position;
    position.name = hardware_interface::HW_IF_POSITION;
    hardware_interface::InterfaceInfo velocity;
    velocity.name = hardware_interface::HW_IF_VELOCITY;
#if HWI_STUB_ROS2_CONTROL < 4
    position.data_type = velocity.data_type = "double";  // what the Humble parser writes
#endif
    joint.command_interfaces.push_back(position);
    joint.state_interfaces.push_back(position);
    joint.state_interfaces.push_back(velocity);
    info.joints.push_back(joint);
  }
  return info;
}

// Lifecycle gates transplanted from ros2_control hardware_component.cpp 4.50.0
// (configure L105-130, cleanup L132-155, activate L181-212, deactivate L214-241,
// error L243-269, read L374-405, write L409-440) and, with humble = true, from
// system.cpp 2.54.4 (error L176-197 also runs from UNCONFIGURED; write L249-268
// also runs in INACTIVE). shutdown is L157-179. After a failed read or write the
// resource manager of 4.50.0 and later calls error() once more
// (resource_manager.cpp L2519, L2618); error() excludes FINALIZED only from 5.x on
// (hardware_component.cpp 6.14.0 L231-234).
struct Gate
{
  HARDWARE & hw;
  bool humble;
  uint8_t state = State::PRIMARY_STATE_UNCONFIGURED;
  int on_errors = 0;

  rclcpp_lifecycle::State current() const { return rclcpp_lifecycle::State(state); }

  void error()
  {
    const bool call = humble ? state != State::PRIMARY_STATE_UNKNOWN
                             : (state != State::PRIMARY_STATE_UNKNOWN &&
                                state != State::PRIMARY_STATE_UNCONFIGURED &&
                                (HWI_STUB_ROS2_CONTROL < 5 || state != State::PRIMARY_STATE_FINALIZED));
    if (call) {
      ++on_errors;
      state = hw.on_error(current()) == CallbackReturn::SUCCESS ? State::PRIMARY_STATE_UNCONFIGURED
                                                                : State::PRIMARY_STATE_FINALIZED;
    }
  }
  void configure()
  {
    if (state != State::PRIMARY_STATE_UNCONFIGURED) return;
    switch (hw.on_configure(current())) {
      case CallbackReturn::SUCCESS: state = State::PRIMARY_STATE_INACTIVE; break;
      case CallbackReturn::FAILURE: state = State::PRIMARY_STATE_UNCONFIGURED; break;
      case CallbackReturn::ERROR: error(); break;
    }
  }
  void cleanup()
  {
    if (state != State::PRIMARY_STATE_INACTIVE) return;
    if (hw.on_cleanup(current()) == CallbackReturn::SUCCESS) {
      state = State::PRIMARY_STATE_UNCONFIGURED;
    } else {
      error();
    }
  }
  void shutdown()
  {
    if (state == State::PRIMARY_STATE_UNKNOWN || state == State::PRIMARY_STATE_FINALIZED) return;
    if (hw.on_shutdown(current()) == CallbackReturn::SUCCESS) {
      state = State::PRIMARY_STATE_FINALIZED;
    } else {
      error();
    }
  }
  void activate()
  {
    if (state != State::PRIMARY_STATE_INACTIVE) return;
    switch (hw.on_activate(current())) {
      case CallbackReturn::SUCCESS: state = State::PRIMARY_STATE_ACTIVE; break;
      case CallbackReturn::FAILURE: state = State::PRIMARY_STATE_INACTIVE; break;
      case CallbackReturn::ERROR: error(); break;
    }
  }
  void deactivate()
  {
    if (state != State::PRIMARY_STATE_ACTIVE) return;
    switch (hw.on_deactivate(current())) {
      case CallbackReturn::SUCCESS: state = State::PRIMARY_STATE_INACTIVE; break;
      case CallbackReturn::FAILURE: break;
      case CallbackReturn::ERROR: error(); break;
    }
  }
  return_type read()
  {
    if (state != State::PRIMARY_STATE_INACTIVE && state != State::PRIMARY_STATE_ACTIVE) {
      return return_type::OK;
    }
    const return_type result = hw.read(rclcpp::Time(), rclcpp::Duration(10000000));
    if (result == return_type::ERROR) {
      error();
      if (!humble) error();
    }
    return result;
  }
  return_type write()
  {
    const bool runs = humble ? (state == State::PRIMARY_STATE_INACTIVE || state == State::PRIMARY_STATE_ACTIVE)
                             : state == State::PRIMARY_STATE_ACTIVE;
    if (!runs) return return_type::OK;
    const return_type result = hw.write(rclcpp::Time(), rclcpp::Duration(10000000));
    if (result == return_type::ERROR) {
      error();
      if (!humble) error();
    }
    return result;
  }
};

static void report(const Gate & gate)
{
  const auto & fake = hwi_stub::device();
  std::printf("state=%d opens=%d closes=%d closed_access=%d send_calls=%d sends=%d stop_requests=%d\n",
              gate.state, fake.opens, fake.closes, fake.closed_access, fake.send_calls, fake.sends,
              fake.stop_requests);
}

// The framework side of the interfaces: export after on_init, then access by name.
struct Exported
{
#if HWI_STUB_ROS2_CONTROL < 4
  std::vector<hardware_interface::StateInterface> states;
  std::vector<hardware_interface::CommandInterface> commands;
  explicit Exported(hardware_interface::SystemInterface & hw)
  : states(hw.export_state_interfaces()), commands(hw.export_command_interfaces()) {}
  static double value(const hardware_interface::StateInterface & item) { return item.get_value(); }
  static void set(hardware_interface::CommandInterface & item, double value) { item.set_value(value); }
  static std::string name(const hardware_interface::StateInterface & item) { return item.get_name(); }
  static std::string name(const hardware_interface::CommandInterface & item) { return item.get_name(); }
  void set_busy(const std::string &, bool) {}
#else
  std::vector<hardware_interface::StateInterface::ConstSharedPtr> states;
  std::vector<hardware_interface::CommandInterface::SharedPtr> commands;
  explicit Exported(hardware_interface::SystemInterface & hw)
  : states(hw.on_export_state_interfaces()), commands(hw.on_export_command_interfaces()) {}
  static double value(const hardware_interface::StateInterface::ConstSharedPtr & item) { return item->stub_raw(); }
  static void set(const hardware_interface::CommandInterface::SharedPtr & item, double value)
  {
    (void)item->set_value(value, true);
  }
  template <typename Item>
  static std::string name(const Item & item) { return item->get_name(); }
  void set_busy(const std::string & wanted, bool busy)
  {
    for (auto & item : states) if (name(item) == wanted) item->stub_set_busy(busy);
    for (auto & item : commands) if ("command:" + name(item) == wanted) item->stub_set_busy(busy);
  }
#endif
  void set_command(const std::string & wanted, double value)
  {
    for (auto & item : commands) if (name(item) == wanted) set(item, value);
  }
};

static CallbackReturn init(hardware_interface::SystemInterface & base, const hardware_interface::HardwareInfo & info)
{
#if HWI_STUB_ROS2_CONTROL < 4
  return base.on_init(info);
#else
  // The framework calls on_init through the base class, as the resource manager does.
  hardware_interface::HardwareComponentInterfaceParams params;
  params.hardware_info = info;
  return base.on_init(params);
#endif
}

// Model, not a run, of what upstream does with a forward_command_controller.
// Controller: forward_controllers_base.cpp 2.54.1. A message fills the buffer (L61-63), on_activate() and
// on_deactivate() empty it (L106, L116), update() writes it on every call (L120-146). An unavailable
// interface stays loaned and writable (loaned_command_interface.hpp 2.54.4 L66).
// Controller manager 2.54.4 and 4.50.0: a switch needs available interfaces (resource_manager.cpp L1083, L2102),
// which a component has after configure and until an error or cleanup. Only 4.50.0 and later deactivate the
// controller after a failed read or write (controller_manager.cpp L3322, L3646).
struct ForwardController
{
  Exported * loaned;
  bool active = false;
  std::unique_ptr<double> buffer;

  bool switch_to(bool on, const Gate & gate)
  {
    if (gate.state != State::PRIMARY_STATE_INACTIVE && gate.state != State::PRIMARY_STATE_ACTIVE) return false;
    buffer.reset();
    active = on;
    return true;
  }
  void update()
  {
    if (!active || !buffer) return;
    for (auto & item : loaned->commands) Exported::set(item, *buffer);
  }
};

// Scripted run: "init:..." edits the URDF data, "name=value" changes the fake device
// or an interface, any other word is one framework call and prints one result line.
static int run_steps(int argc, char ** argv)
{
  auto & fake = hwi_stub::device();
  auto info = robot(static_cast<int>(fake.positions.size()));
  std::vector<std::string> steps(argv, argv + argc);
  for (const auto & step : steps) {
    if (step.rfind("init:", 0) != 0) continue;
    const auto eq = step.find('=');
    const std::string key = step.substr(5, eq - 5), value = step.substr(eq + 1);
    const size_t joint = std::isdigit(key.back()) ? static_cast<size_t>(key.back() - '0') : 0;
    if (key.rfind("name", 0) == 0) info.joints.at(joint).name = value;
    else if (key.rfind("command_type", 0) == 0) info.joints.at(joint).command_interfaces[0].data_type = value;
    else if (key.rfind("position_type", 0) == 0) info.joints.at(joint).state_interfaces[0].data_type = value;
    else if (key.rfind("velocity_type", 0) == 0) info.joints.at(joint).state_interfaces[1].data_type = value;
    else if (key == "gpio") {
      hardware_interface::ComponentInfo gpio;
      gpio.name = value;
      gpio.state_interfaces.push_back(info.joints[0].state_interfaces[0]);
      info.gpios.push_back(gpio);
    } else if (key == "remove") info.hardware_parameters.erase(value);
    else info.hardware_parameters[key] = value;
  }

  auto hw = std::make_unique<HARDWARE>();
  const bool initialized = init(*hw, info) == CallbackReturn::SUCCESS;
  Gate gate{*hw, HWI_STUB_ROS2_CONTROL < 4};
  // on_init ERROR goes to FINALIZED without on_error (hardware_component.cpp 4.50.0 L80-102).
  std::unique_ptr<Exported> exported;
  if (initialized) exported = std::make_unique<Exported>(*hw);
  else gate.state = State::PRIMARY_STATE_FINALIZED;
  ForwardController controller{exported.get()};

  const auto print = [&](const std::string & step, const char * result) {
    std::printf("step=%s ret=%s on_errors=%d reads=%d log=%s sent=", step.c_str(), result, gate.on_errors,
                fake.reads, fake.log.c_str());
    for (size_t i = 0; i < fake.last_sent.size(); ++i) std::printf("%s%g", i ? "," : "", fake.last_sent[i]);
    if (exported) {
      for (const auto & item : exported->states) {
        std::printf(" %s=%g", Exported::name(item).c_str(), Exported::value(item));
      }
    }
    std::printf(" controller=%s ", controller.active ? "active" : "inactive");
    report(gate);
  };
  for (const auto & line : hwi_stub::log_lines()) std::printf("%s\n", line.c_str());
  print("init", initialized ? "SUCCESS" : "ERROR");

  const std::map<std::string, std::function<void()>> calls = {
    {"configure", [&] { gate.configure(); }}, {"activate", [&] { gate.activate(); }},
    {"deactivate", [&] { gate.deactivate(); }}, {"cleanup", [&] { gate.cleanup(); }},
    {"shutdown", [&] { gate.shutdown(); }}, {"error", [&] { gate.error(); }}};
  const std::map<std::string, bool *> flags = {
    {"open_fails", &fake.open_fails}, {"open_throws", &fake.open_throws}, {"read_throws", &fake.read_throws},
    {"send_throws", &fake.send_throws}, {"stop_fails", &fake.stop_fails}, {"stop_throws", &fake.stop_throws},
    {"close_fails", &fake.close_fails}, {"close_throws", &fake.close_throws}};
  const std::map<std::string, int *> numbers = {
    {"failing_reads", &fake.fail_next_reads}, {"failing_sends", &fake.fail_next_sends},
    {"partial_frame", &fake.partial_frame}, {"resize_frame", &fake.resize_frame}};
  for (const auto & step : steps) {
    if (step.rfind("init:", 0) == 0) continue;
    const auto eq = step.find('=');
    if (eq != std::string::npos) {
      const std::string key = step.substr(0, eq), value = step.substr(eq + 1);
      const size_t joint = std::isdigit(key.back()) ? static_cast<size_t>(key.back() - '0') : 0;
      if (flags.count(key)) *flags.at(key) = value == "1";
      else if (numbers.count(key)) *numbers.at(key) = std::stoi(value);
      else if (key.rfind("pos", 0) == 0) fake.positions.at(joint) = std::stod(value);
      else if (key.rfind("vel", 0) == 0) {
        fake.velocities.resize(fake.positions.size());
        fake.velocities.at(joint) = std::stod(value);
      } else if (key == "busy" || key == "free") exported->set_busy(value, key == "busy");
      else if (key == "message") controller.buffer = std::make_unique<double>(std::stod(value));
      else if (key == "controller") {
        print(step, controller.switch_to(value == "on", gate) ? "OK" : "REJECTED");
      } else if (key.rfind("command:", 0) == 0) exported->set_command(key.substr(8), std::stod(value));
      else throw std::invalid_argument(step);
    } else if (step == "read" || step == "write") {
      const auto result = step == "read" ? gate.read() : gate.write();
      if (result != return_type::OK && HWI_STUB_ROS2_CONTROL >= 4) {
        controller.buffer.reset();
        controller.active = false;
      }
      print(step, result == return_type::OK ? "OK" : "ERROR");
    } else if (step == "update") {
      controller.update();
      print(step, "-");
    } else if (step == "destroy") {
      exported.reset();
      hw.reset();
      print(step, "-");
    } else {
      calls.at(step)();
      print(step, "-");
    }
  }
  return 0;
}

int main(int argc, char ** argv)
{
  const std::string scenario = argc > 1 ? argv[1] : "";
  const int joints = argc > 2 ? std::atoi(argv[2]) : 3;
  hwi_stub::reverse_insertion() = argc > 3 && std::strcmp(argv[3], "reverse") == 0;
  auto & fake = hwi_stub::device();
  for (int i = 0; i < joints; ++i) fake.positions.push_back(0.5 + i);
  if (scenario == "steps") {
    return run_steps(argc - 4, argv + 4);
  }

  HARDWARE hw;
  if (init(hw, robot(joints)) != CallbackReturn::SUCCESS) {
    std::printf("init failed\n");
    return 3;
  }
  Exported exported(hw);
  Gate gate{hw, scenario.rfind("humble", 0) == 0};

  if (scenario == "order") {
    // No INACTIVE read here: this scenario isolates command order from the lifecycle checks.
    gate.configure();
    gate.activate();
    for (int i = 0; i < joints; ++i) {
      exported.set_command("joint_" + std::to_string(i + 1) + "/position", 10.0 + i);
    }
    gate.read();
    gate.write();
    std::printf("sent");
    for (double value : fake.last_sent) std::printf(" %g", value);
    std::printf("\n");
  } else if (scenario == "lifecycle") {
    gate.configure();
    gate.read();
    gate.activate();
    gate.read();
    gate.write();
    gate.deactivate();
    gate.read();
    gate.cleanup();
    report(gate);
  } else if (scenario == "humble_inactive_write") {
    gate.configure();
    gate.activate();
    gate.read();
    gate.write();
    const int while_active = fake.send_calls;
    gate.deactivate();
    gate.read();
    gate.write();
    std::printf("active=%d inactive_after=%d\n", while_active, fake.send_calls - while_active);
    report(gate);
  } else if (scenario == "humble_preactivation_write") {
    gate.configure();
    gate.read();
    gate.write();
    std::printf("inactive_before=%d\n", fake.send_calls);
    report(gate);
  } else if (scenario == "error_recovery") {
    gate.configure();
    gate.activate();
    fake.fail_next_reads = 1000;
    int cycles = 0;
    while (gate.state == State::PRIMARY_STATE_ACTIVE && cycles < 100) {
      const int sends_before = fake.send_calls;
      gate.read();
      gate.write();
      if (fake.send_calls != sends_before) std::printf("sent_while_failing\n");
      ++cycles;
    }
    std::printf("error_after=%d\n", cycles);
    report(gate);
    fake.fail_next_reads = 0;
    gate.configure();
    gate.activate();
    gate.read();
    gate.write();
    report(gate);
  } else if (scenario == "on_error_timing") {
    gate.configure();
    gate.activate();
    const auto t0 = std::chrono::steady_clock::now();
    const auto result = hw.on_error(gate.current());
    const auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(
      std::chrono::steady_clock::now() - t0).count();
    std::printf("on_error_ms=%lld success=%d\n", static_cast<long long>(ms), result == CallbackReturn::SUCCESS);
    report(gate);
  } else if (scenario == "open_fails") {
    fake.open_fails = true;
    gate.configure();
    report(gate);
  } else if (scenario == "no_measurement") {
    gate.configure();
    fake.always_invalid = true;
    gate.activate();
    report(gate);
  } else {
    std::printf("unknown scenario\n");
    return 2;
  }
  return 0;
}
'''


def _compile(tmp_path, code, name, major=4, syntax_only=False, warnings=('-Wno-deprecated-declarations',),
             header=None):
    """Compile against the stub; warnings selects how strict ('-Werror', '-Werror=deprecated-declarations').

    header replaces the documented device header."""
    gate.write_device_header(tmp_path / 'include', [Fence(ROOT, 0, 'cpp', header or device_header())])
    src = tmp_path / f'{name}.cpp'
    src.write_text(code, encoding='utf-8')
    out = tmp_path / name
    cmd = [COMPILER, '-std=c++17', '-Wall', '-Wextra', f'-DHWI_STUB_ROS2_CONTROL={major}',
           '-D_GLIBCXX_ASSERTIONS', '-I', str(tmp_path / 'include'), '-I', str(STUB),
           '-include', 'my_robot_driver/serial_protocol.hpp', str(src)]
    cmd += list(warnings)
    cmd += ['-fsyntax-only'] if syntax_only else ['-o', str(out)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    return result, out


def _build_harness(tmp_path_factory, code, name, major=4, header=None):
    tmp = tmp_path_factory.mktemp(name)
    result, binary = _compile(tmp, code + HARNESS, name, major=major, header=header)
    assert result.returncode == 0, f'{name} does not compile against the {major}.x stub:\n{result.stderr[-3000:]}'
    return binary


def _run(binary, *args):
    result = subprocess.run([str(binary), *map(str, args)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _counters(output):
    """The last 'state=... opens=...' report line as a dict of ints."""
    line = [ln for ln in output.splitlines() if ln.startswith('state=')][-1]
    return {key: int(value) for key, value in (item.split('=') for item in line.split())}


@pytest.fixture(scope='module')
def system_binary(plugin):
    return plugin('jazzy')


@pytest.fixture(scope='module')
def stale_binary(plugin):
    return plugin('jazzy-section10')


# --- R01-S1: the on_init override must exist in every supported API generation ---

@needs_compiler
def test_fence_on_init_matches_6_14_signature(tmp_path):
    """6.14.0 has only on_init(const HardwareComponentInterfaceParams &)."""
    result, _ = _compile(tmp_path, system_example(), 'syntax', major=6, syntax_only=True, warnings=('-Werror',))
    assert result.returncode == 0, result.stderr[-3000:]


@needs_compiler
def test_fence_compiles_on_4_50_stub(tmp_path):
    """Control: the Jazzy 4.50.0 stub, deprecation warnings allowed."""
    result, _ = _compile(tmp_path, system_example(), 'syntax', major=4, syntax_only=True)
    assert result.returncode == 0, result.stderr[-3000:]


@needs_compiler
def test_fence_uses_no_api_deprecated_in_4_50(tmp_path):
    """4.50.0 deprecates on_init(const HardwareInfo &) (hardware_component_interface.hpp L143-144)."""
    result, _ = _compile(tmp_path, system_example(), 'syntax', major=4, syntax_only=True,
                         warnings=('-Werror=deprecated-declarations',))
    assert result.returncode == 0, result.stderr[-3000:]


# --- R01: device slot i carries the command of URDF joint i ---

@needs_compiler
@pytest.mark.parametrize('joints', [2, 3, 6, 7])
@pytest.mark.parametrize('insertion', ['forward', 'reverse'])
def test_write_sends_commands_in_urdf_order(system_binary, joints, insertion):
    output = _run(system_binary, 'order', joints, insertion)
    sent = [float(v) for v in output.split('sent', 1)[1].split()]
    assert sent == [10.0 + i for i in range(joints)], (
        f'{joints} joints, {insertion} insertion: device slots received {sent}')


# --- R02: device lifetime follows configure/cleanup; no motion outside ACTIVE ---

@needs_compiler
def test_inactive_read_never_touches_a_closed_device(system_binary):
    counters = _counters(_run(system_binary, 'lifecycle'))
    assert counters['closed_access'] == 0
    assert counters['opens'] == 1 and counters['closes'] == 1
    assert counters['state'] == 1  # UNCONFIGURED after cleanup


@needs_compiler
def test_humble_inactive_write_sends_nothing(system_binary):
    """Humble (system.cpp 2.54.4 L249-268) also calls write() in INACTIVE."""
    output = _run(system_binary, 'humble_inactive_write')
    numbers = dict(item.split('=') for item in output.splitlines()[0].split())
    assert numbers['active'] == '1', 'control: the active write must reach the device'
    assert numbers['inactive_after'] == '0', output
    assert _counters(output)['closed_access'] == 0
    before = _run(system_binary, 'humble_preactivation_write')
    assert 'inactive_before=0' in before, before
    assert _counters(before)['closed_access'] == 0


@needs_compiler
def test_error_recovery_reopens_only_through_configure(system_binary):
    output = _run(system_binary, 'error_recovery')
    after_error, after_reconfigure = [_counters(chunk) for chunk in (
        output.split('error_after')[1].split('\n', 2)[1], output)]
    assert after_error['state'] == 1, 'on_error SUCCESS must leave the component UNCONFIGURED'
    assert after_error['opens'] == 1 and after_error['closes'] == 1
    assert after_reconfigure['state'] == 3 and after_reconfigure['opens'] == 2
    assert after_reconfigure['opens'] - after_reconfigure['closes'] <= 1
    assert after_reconfigure['closed_access'] == 0
    assert 'sent_while_failing' not in output


@needs_compiler
def test_open_failure_and_missing_measurement_fail_the_transition(system_binary):
    assert _counters(_run(system_binary, 'open_fails'))['state'] == 1  # stays UNCONFIGURED
    no_measurement = _counters(_run(system_binary, 'no_measurement'))
    assert no_measurement['state'] == 2  # stays INACTIVE, can retry
    assert no_measurement['send_calls'] == 0


# --- R06: bounded stale-state tolerance and a non-blocking on_error ---

def _declared_tolerance():
    """N from the class with the section 10 read(): a static constexpr int that limits a counter."""
    code = strip_cpp(system_with_section10_read())
    for name, value in re.findall(r'static\s+constexpr\s+int\s+(\w+)\s*=\s*(\d+)\s*;', code):
        if re.search(r'\b\w+_\s*<=\s*' + re.escape(name) + r'\b', code):
            return int(value)
    return None


def test_section10_declares_its_tolerance():
    assert _declared_tolerance() is not None, 'the transient-failure tolerance must be a declared constant'


@needs_compiler
def test_read_errors_on_the_n_plus_first_failure(stale_binary):
    tolerance = _declared_tolerance()
    output = _run(stale_binary, 'error_recovery')
    cycles = int(re.search(r'error_after=(\d+)', output).group(1))
    assert cycles == tolerance + 1
    assert 'sent_while_failing' not in output, 'write() must not send while the state is stale'


@needs_compiler
def test_on_error_returns_fast_without_reconnecting(stale_binary):
    output = _run(stale_binary, 'on_error_timing')
    milliseconds = int(re.search(r'on_error_ms=(\d+)', output).group(1))
    counters = _counters(output)
    assert milliseconds < 100
    assert counters['opens'] == 1 and counters['closes'] == 1, counters
    assert 'success=1' in output


# --- Scripted runs of the complete classes: what goes in, and what reaches the device ---

UNCONFIGURED, INACTIVE, ACTIVE, FINALIZED = '1', '2', '3', '4'
# name -> (ros2_control major of the stub, tolerates failed reads)
PLUGINS = {'jazzy': (4, False), 'jazzy-section10': (4, True), 'rolling': (6, False),
           'rolling-section10': (6, True), 'humble': (2, False)}
ONE_PER_API = ['jazzy', 'rolling', 'humble']


def _plugin_source(name):
    if name == 'humble':
        return humble_example() + '\n#define HARDWARE my_robot_driver::MyRobotHardwareHumble\n'
    return system_with_section10_read() if name.endswith('section10') else system_example()


@pytest.fixture(scope='module')
def plugin(tmp_path_factory):
    """name -> harness binary, compiled on first use."""
    if COMPILER is None:
        pytest.skip('no C++ compiler')
    built = {}

    def get(name):
        if name not in built:
            built[name] = _build_harness(tmp_path_factory, _plugin_source(name), name, major=PLUGINS[name][0])
        return built[name]
    return get


def _steps(binary, *steps, joints=2):
    """Run the steps; one dict of strings per framework call, the first one for on_init."""
    output = _run(binary, 'steps', joints, 'forward', *steps)
    rows = [dict(item.split('=', 1) for item in line.split()) for line in output.splitlines()
            if line.startswith('step=')]
    assert all(row['closed_access'] == '0' for row in rows), f'a closed port was accessed:\n{output}'
    return rows


# (edit of the URDF data, joints, expected reason)
BAD_CONFIGS = [('init:baud_rate=' + text, 2, 'baud_rate') for text in (
    '', 'oops', '115200oops', '115200.0', '0', '-1', '+115200', ' 115200', '115200 ', '99999999999')]
BAD_CONFIGS += [
    ('init:remove=baud_rate', 2, 'baud_rate'), ('init:remove=serial_port', 2, 'serial_port'),
    ('init:serial_port=', 2, 'serial_port'), ('', 0, 'no <joint>'),
    ('init:name0=', 2, 'needs a name'), ('init:name1=joint_1', 2, 'duplicate'),
    ('init:name3=joint_1', 4, 'duplicate'), ('init:name2=joint_2', 5, 'duplicate'),
    ('init:gpio=joint_1', 2, 'duplicate state interface joint_1/position'),
    ('init:command_type1=float32', 2, 'double'), ('init:position_type0=float32', 2, 'double'),
    ('init:velocity_type1=bool', 2, 'double'),
]


def check_bad_config(binary, edit, joints, reason):
    output = _run(binary, 'steps', joints, 'forward', edit or 'init:serial_port=x', 'configure', 'activate',
                  'read', 'write')
    rows = [line for line in output.splitlines() if line.startswith('step=')]
    assert all('state=4 opens=0' in row and 'reads=0' in row and 'send_calls=0' in row for row in rows), (
        f'{edit}: the device was used with a configuration that the example cannot serve:\n{output}')
    assert re.search(r'^FATAL: .*' + re.escape(reason), output, re.M), output


@needs_compiler
@pytest.mark.parametrize('name', ONE_PER_API)
def test_bad_configuration_is_rejected_before_any_device_access(plugin, name):
    for case in BAD_CONFIGS:
        check_bad_config(plugin(name), *case)


@needs_compiler
@pytest.mark.parametrize('name', ONE_PER_API)
def test_usable_configurations_are_accepted(plugin, name):
    for joints, edits in ((1, []), (2, ['init:baud_rate=9600']), (7, []), (2, ['init:name0=z', 'init:name1=a']),
                          (2, ['init:command_type0=double', 'init:velocity_type1=double']),
                          (2, ['init:gpio=digital_io'])):
        row = _steps(plugin(name), *edits, 'configure', 'activate', 'read', 'write', joints=joints)[-1]
        assert row['state'] == ACTIVE and row['sends'] == '1', (joints, edits, row)
        assert row['sent'] == ','.join('%g' % (0.5 + i) for i in range(joints)), (joints, edits, row)


# (fault, back to normal): a driver that reports the failure, and one that passes bad data as good
BAD_FRAMES = [
    (['pos0=nan'], ['pos0=0.5']), (['pos1=nan'], ['pos1=1.5']), (['pos1=inf'], ['pos1=1.5']),
    (['pos0=-inf'], ['pos0=0.5']), (['vel1=nan'], ['vel1=0']), (['partial_frame=1'], ['partial_frame=-1']),
    (['partial_frame=0'], ['partial_frame=-1']), (['resize_frame=1'], ['resize_frame=-1']),
    (['resize_frame=3'], ['resize_frame=-1']), (['failing_reads=9'], ['failing_reads=0']),
    (['read_throws=1'], ['read_throws=0']),
]


def check_bad_frame_never_activates(binary, fault, repair):
    rows = _steps(binary, 'configure', *fault, 'activate', 'write', *repair, 'activate', 'write',
                  'deactivate', *fault, 'activate', 'write')
    first, retry, again = rows[3], rows[5], rows[8]
    assert (first['state'], first['send_calls']) == (INACTIVE, '0'), f'{fault}: activated on a bad frame: {first}'
    assert (retry['state'], retry['sent']) == (ACTIVE, '0.5,1.5'), f'{fault}: no recovery: {retry}'
    assert (again['state'], again['send_calls']) == (INACTIVE, '1'), f'{fault}: reactivated on a bad frame: {again}'


@needs_compiler
@pytest.mark.parametrize('name', ONE_PER_API)
def test_activation_needs_a_complete_finite_frame(plugin, name):
    for fault, repair in BAD_FRAMES:
        check_bad_frame_never_activates(plugin(name), fault, repair)
    # 0.0 is a measurement like any other
    activated, row = _steps(plugin(name), 'pos0=0', 'configure', 'activate', 'write')[-2:]
    assert activated['joint_1/position'] == '0', 'a controller that starts now sees no measurement'
    assert (row['state'], row['sent']) == (ACTIVE, '0,1.5'), row


@needs_compiler
@pytest.mark.parametrize('name', PLUGINS)
def test_a_bad_frame_after_a_good_one_reaches_neither_controllers_nor_device(plugin, name):
    tolerant = PLUGINS[name][1]
    for fault, repair in BAD_FRAMES:
        rows = _steps(plugin(name), 'configure', 'activate', 'read', 'write', 'pos0=0.7', *fault, 'read', 'write',
                      'pos0=0.7', *repair, 'read', 'write')
        bad_read, bad_write = rows[5:7]
        assert (bad_read['ret'], bad_read['state']) == (('OK', ACTIVE) if tolerant else ('ERROR', UNCONFIGURED)), (
            fault, bad_read)
        assert bad_write['send_calls'] == '1', (fault, bad_write)
        assert (bad_read['joint_1/position'], bad_read['joint_2/position'], bad_read['joint_2/velocity']) == (
            '0.5', '1.5', '0'), (fault, bad_read)
        if tolerant:
            assert rows[-1]['send_calls'] == '2', (fault, rows[-1])
        else:
            assert bad_read['log'].endswith('stop,close') and rows[-1]['send_calls'] == '1', (fault, rows[-1])


@needs_compiler
@pytest.mark.parametrize('name', PLUGINS)
def test_write_repeats_the_last_valid_target(plugin, name):
    """No controller yet: the measured positions. Then each joint keeps its last finite command."""
    rows = _steps(plugin(name), 'configure', 'activate', 'read', 'write',
                  'command:joint_1/position=4', 'command:joint_2/position=5', 'read', 'write',
                  'command:joint_1/position=nan', 'command:joint_2/position=inf', 'read', 'write', 'read', 'write',
                  'command:joint_2/position=6', 'read', 'write')
    assert [(row['sends'], row['sent']) for row in rows if row['step'] == 'write'] == [
        ('1', '0.5,1.5'), ('2', '4,5'), ('3', '4,5'), ('4', '4,5'), ('5', '4,6')]


@needs_compiler
@pytest.mark.parametrize('name', [name for name in PLUGINS if name != 'humble'])
def test_a_busy_command_handle_keeps_the_last_target(plugin, name):
    rows = _steps(plugin(name), 'configure', 'activate', 'command:joint_1/position=4', 'command:joint_2/position=5',
                  'busy=command:joint_1/position', 'read', 'write', 'free=command:joint_1/position', 'read', 'write')
    assert [row['sent'] for row in rows if row['step'] == 'write'] == ['0.5,5', '4,5']
    for handle in ('joint_1/position', 'command:joint_1/position'):
        row = _steps(plugin(name), 'configure', 'busy=' + handle, 'activate')[-1]
        assert row['state'] == ACTIVE, f'activation did not wait for {handle}: {row}'


# --- State that was measured but did not reach the controllers ---

def check_busy_state_handle(binary, handle):
    tolerance = _declared_tolerance()
    start = ['configure', 'activate', 'read', 'write', 'pos0=2', 'pos1=3', 'vel0=7', 'vel1=8', 'busy=' + handle]
    measured = {'joint_1/position': '2', 'joint_1/velocity': '7', 'joint_2/position': '3', 'joint_2/velocity': '8'}
    before = {'joint_1/position': '0.5', 'joint_1/velocity': '0', 'joint_2/position': '1.5', 'joint_2/velocity': '0'}

    rows = _steps(binary, *start, *['read', 'write'] * tolerance, 'free=' + handle, 'read', 'write')
    for row in rows[5:-2]:
        assert (row['ret'], row['state'], row['send_calls']) == ('OK', ACTIVE, '1'), (
            f'{handle} busy: a target was sent on state that the controllers did not get: {row}')
        assert {key: row[key] for key in measured} == dict(measured, **{handle: before[handle]})
    assert {key: rows[-1][key] for key in measured} == measured
    assert (rows[-1]['state'], rows[-1]['send_calls'], rows[-1]['on_errors']) == (ACTIVE, '2', '0')

    row = _steps(binary, *start, *['read'] * (tolerance + 1), 'write')[-2]
    assert (row['ret'], row['state'], row['on_errors']) == ('ERROR', UNCONFIGURED, '1'), (
        f'{handle} stays busy: not reported after {tolerance + 1} cycles: {row}')
    assert row['log'].endswith('send,stop,close')


@needs_compiler
@pytest.mark.parametrize('name', [name for name in PLUGINS if name != 'humble'])
@pytest.mark.parametrize('handle', ['joint_1/position', 'joint_1/velocity', 'joint_2/position', 'joint_2/velocity'])
def test_a_busy_state_handle_is_not_fresh_feedback(plugin, name, handle):
    check_busy_state_handle(plugin(name), handle)


BUSY_CYCLE = ['busy=joint_2/position', 'read', 'write', 'free=joint_2/position']
FAILED_CYCLE = ['failing_reads=1', 'read', 'write']


@needs_compiler
@pytest.mark.parametrize('name', ['jazzy-section10', 'rolling-section10'])
def test_failed_reads_and_busy_handles_share_one_count(plugin, name):
    tolerance = _declared_tolerance()
    cycles = sum(([BUSY_CYCLE, FAILED_CYCLE] * tolerance)[:tolerance], [])
    row = _steps(plugin(name), 'configure', 'activate', *cycles, 'read', 'write')[-1]
    assert (row['state'], row['sends'], row['on_errors']) == (ACTIVE, '1', '0'), row
    for last in (BUSY_CYCLE, FAILED_CYCLE):
        row = _steps(plugin(name), 'configure', 'activate', *cycles, *last)[-1]
        assert (row['state'], row['sends'], row['on_errors']) == (UNCONFIGURED, '0', '1'), row


def check_failure_count_after_activation(binary):
    """Only a complete measurement ends the count; the class is the one with the section 10 read()."""
    tolerance = _declared_tolerance()
    allowed, too_many = FAILED_CYCLE * tolerance, FAILED_CYCLE * (tolerance + 1)
    start = ['configure', 'activate']
    for case, steps, state in (
            ('first failures after activation', start + allowed, ACTIVE),
            ('reactivation at the limit', start + allowed + ['deactivate', 'activate'] + allowed, ACTIVE),
            ('recovery without a read in between', start + too_many + start + allowed, ACTIVE),
            ('recovery, then a first failure while INACTIVE',
             start + too_many + ['configure', 'failing_reads=1', 'read', 'activate'], ACTIVE),
            ('limit exceeded again', start + too_many + start + too_many, UNCONFIGURED),
            ('a failed activation measured nothing',
             start + allowed + ['deactivate', 'failing_reads=2', 'activate', 'read'], UNCONFIGURED)):
        rows = _steps(binary, *steps)
        assert rows[-1]['state'] == state, f'{case}: {rows[-1]}'
        assert rows[-1]['send_calls'] == '0', f'{case}: sent without fresh feedback'
        assert int(rows[-1]['on_errors']) == steps.count('configure') - (state == ACTIVE), f'{case}: {rows[-1]}'


@needs_compiler
@pytest.mark.parametrize('name', ['jazzy-section10', 'rolling-section10'])
def test_a_successful_activation_ends_the_failure_count(plugin, name):
    check_failure_count_after_activation(plugin(name))


# --- Giving up the device: stop request before close, on every path, whatever fails ---

START = ['configure', 'activate', 'read', 'write']
# way out -> (steps, device accesses after the send, final state)
EXITS = {
    'shutdown while ACTIVE': (['shutdown'], 'stop,close', FINALIZED),
    'shutdown while INACTIVE': (['deactivate', 'shutdown'], 'stop,stop,close', FINALIZED),
    'cleanup': (['deactivate', 'cleanup'], 'stop,stop,close', UNCONFIGURED),
    'failed read': (['failing_reads=9', 'read', 'read', 'read'], 'stop,close', UNCONFIGURED),
    'failed write': (['failing_sends=1', 'read', 'write'], 'send,stop,close', UNCONFIGURED),
    'throwing write': (['send_throws=1', 'read', 'write'], 'send,stop,close', UNCONFIGURED),
    'destructor': (['destroy'], 'stop,close', ACTIVE),
}


def check_exit(binary, name):
    steps, accesses, state = EXITS[name]
    rows = _steps(binary, *START, *steps, 'write', 'cleanup', 'shutdown') if name != 'destructor' else (
        _steps(binary, *START, *steps))
    row = rows[len(START) + sum('=' not in step for step in steps)]
    assert row['log'] == 'open,send,' + accesses, f'{name}: device accesses {row["log"]}'
    assert row['state'] == state, f'{name}: {row}'
    assert (rows[-1]['log'], rows[-1]['opens'], rows[-1]['closes']) == (row['log'], '1', '1'), (
        f'{name}: the device was used again: {rows[-1]}')


@needs_compiler
@pytest.mark.parametrize('name', PLUGINS)
@pytest.mark.parametrize('way_out', EXITS)
def test_every_way_out_requests_a_stop_and_closes_once(plugin, name, way_out):
    check_exit(plugin(name), way_out)


def check_failed_send_is_reported(binary):
    rows = _steps(binary, *START, 'failing_sends=1', 'read', 'write', 'read', 'write', 'configure', 'read', 'write',
                  'command:joint_1/position=9', 'activate', 'read', 'write')
    failed, idle, inactive, recovered = rows[6], rows[8], rows[11], rows[-1]
    assert (failed['ret'], failed['state'], failed['send_calls'], failed['sends']) == (
        'ERROR', UNCONFIGURED, '2', '1'), f'a failed send was not reported: {failed}'
    assert idle['send_calls'] == inactive['send_calls'] == '2', 'sent again before the next activation'
    assert (recovered['state'], recovered['sent'], recovered['opens']) == (ACTIVE, '0.5,1.5', '2'), recovered


@needs_compiler
@pytest.mark.parametrize('name', PLUGINS)
def test_a_failed_send_is_an_error_until_reconfigured(plugin, name):
    check_failed_send_is_reported(plugin(name))


def check_failed_release(binary, fault):
    """Nobody knows whether the device still moves: never back to UNCONFIGURED, never an exception."""
    for steps in (['failing_sends=1', 'read', 'write'], ['shutdown'], ['deactivate', 'cleanup'],
                  ['deactivate', 'shutdown']):
        rows = _steps(binary, *START, fault, *steps, 'configure', 'activate', 'write')
        assert rows[-1]['state'] == FINALIZED, f'{fault}, {steps}: a failed release ended as success: {rows[-1]}'
        assert re.search(r'stop,close', rows[-1]['log']), f'{fault}, {steps}: no close: {rows[-1]["log"]}'
        assert rows[-1]['closes'] == ('0' if fault.startswith('close') else '1'), rows[-1]
        assert int(rows[-1]['send_calls']) <= 2, rows[-1]
    if fault.startswith('stop'):
        row = _steps(binary, *START, fault, 'deactivate')[-1]
        assert (row['state'], row['on_errors']) == (FINALIZED, '1'), f'{fault}: the deactivation succeeded: {row}'
        assert row['log'].endswith('send,stop,stop,close'), row
    _steps(binary, *START, fault, 'destroy')


@needs_compiler
@pytest.mark.parametrize('name', PLUGINS)
@pytest.mark.parametrize('fault', ['stop_fails=1', 'stop_throws=1', 'close_fails=1', 'close_throws=1'])
def test_a_failed_stop_request_or_close_finalizes(plugin, name, fault):
    check_failed_release(plugin(name), fault)


@needs_compiler
@pytest.mark.parametrize('name', PLUGINS)
def test_a_failed_open_leaves_nothing_behind(plugin, name):
    for fault in ('open_fails', 'open_throws'):
        rows = _steps(plugin(name), fault + '=1', 'configure', 'read', 'write', 'shutdown')
        assert rows[1]['state'] == UNCONFIGURED and rows[-1]['state'] == FINALIZED, rows
        assert rows[-1]['log'] == 'open', rows[-1]
        rows = _steps(plugin(name), fault + '=1', 'configure', fault + '=0', *START)
        assert (rows[-1]['state'], rows[-1]['sends']) == (ACTIVE, '1'), rows[-1]


# --- What follows an ERROR: the table of section 2 against the lifecycle gates of the harness ---

# Each callback returns what the URDF parameter with its name says: ERROR, FAILURE or, without one, SUCCESS
CHOSEN_RESULTS = r'''
#include <string>
#include <vector>
#include <hardware_interface/system_interface.hpp>

class ChosenResults : public hardware_interface::SystemInterface
{
  using Result = hardware_interface::CallbackReturn;
  using State = rclcpp_lifecycle::State;
  Result chosen(const char * name) const
  {
    const auto found = info_.hardware_parameters.find(name);
    if (found == info_.hardware_parameters.end()) return Result::SUCCESS;
    return found->second == "ERROR" ? Result::ERROR : Result::FAILURE;
  }
  hardware_interface::return_type cycle(const char * name) const
  {
    return chosen(name) == Result::ERROR ? hardware_interface::return_type::ERROR : hardware_interface::return_type::OK;
  }

public:
#if HWI_STUB_ROS2_CONTROL < 4
  Result on_init(const hardware_interface::HardwareInfo & info) override
  {
    (void)hardware_interface::SystemInterface::on_init(info);
    return chosen("on_init");
  }
  std::vector<hardware_interface::StateInterface> export_state_interfaces() override { return {}; }
  std::vector<hardware_interface::CommandInterface> export_command_interfaces() override { return {}; }
#else
  Result on_init(const hardware_interface::HardwareComponentInterfaceParams & params) override
  {
    (void)hardware_interface::SystemInterface::on_init(params);
    return chosen("on_init");
  }
#endif
  Result on_configure(const State &) override { return chosen("on_configure"); }
  Result on_activate(const State &) override { return chosen("on_activate"); }
  Result on_deactivate(const State &) override { return chosen("on_deactivate"); }
  Result on_cleanup(const State &) override { return chosen("on_cleanup"); }
  Result on_shutdown(const State &) override { return chosen("on_shutdown"); }
  Result on_error(const State &) override { return chosen("on_error"); }
  hardware_interface::return_type read(const rclcpp::Time &, const rclcpp::Duration &) override
  {
    return cycle("read");
  }
  hardware_interface::return_type write(const rclcpp::Time &, const rclcpp::Duration &) override
  {
    return cycle("write");
  }
};
#define HARDWARE ChosenResults
'''
# callback -> steps that reach it; the last step calls it
REACH = {
    'on_init': [], 'on_configure': ['configure'], 'on_activate': ['configure', 'activate'],
    'on_deactivate': ['configure', 'activate', 'deactivate'], 'on_cleanup': ['configure', 'cleanup'],
    'on_shutdown': ['configure', 'shutdown'], 'on_shutdown from UNCONFIGURED': ['shutdown'],
    'on_error': ['configure', 'error'], 'read': ['configure', 'activate', 'read'],
    'write': ['configure', 'activate', 'write'],
}
STATE_NAMES = {UNCONFIGURED: 'UNCONFIGURED', INACTIVE: 'INACTIVE', ACTIVE: 'ACTIVE', FINALIZED: 'FINALIZED'}


def error_table(text):
    """{callback: (Humble, Jazzy and later)}; only the first word of a cell counts, the rest is explanation."""
    table = {}
    for line in text[text.index('| ERROR from |'):].split('\n\n')[0].splitlines()[2:]:
        where, *cells = [cell.strip() for cell in line.strip('| ').split('|')]
        start = re.search(r' from \w+$', where)
        for name in re.findall(r'`(\w+)\(\)`', where):
            table[name + (start.group() if start else '')] = tuple(
                re.match(r'`?(\w+)', cell).group(1) for cell in cells)
    return table


def _after_error(binary, name):
    """'on_error' if it was called, else the state that follows."""
    row = _steps(binary, f'init:{name.split()[0]}=ERROR', *REACH[name])[-1]
    called = row['on_errors'] != '0' and name != 'on_error'
    assert not called or row['state'] == UNCONFIGURED, f'on_error() returned SUCCESS: {row}'
    return 'on_error' if called else STATE_NAMES[row['state']]


@needs_compiler
@pytest.mark.parametrize('major', [2, 4, 6])
def test_error_table_matches_the_lifecycle_gates(tmp_path_factory, major):
    binary = _build_harness(tmp_path_factory, CHOSEN_RESULTS, 'chosen', major=major)
    documented = error_table('\n'.join(_doc_lines()))
    assert {name: cells[major > 2] for name, cells in documented.items()} == {
        name: _after_error(binary, name) for name in REACH}
    for name, state in (('on_configure', UNCONFIGURED), ('on_activate', INACTIVE), ('on_deactivate', ACTIVE)):
        row = _steps(binary, f'init:{name}=FAILURE', *REACH[name])[-1]
        assert (row['state'], row['on_errors']) == (state, '0'), f'{name} FAILURE: {row}'


# --- Humble: the class owns the exported memory ---

def check_humble_export(binary, joints):
    rows = _steps(binary, 'configure', 'activate', 'read', 'write', 'deactivate', 'cleanup', 'pos0=8', 'configure',
                  'activate', 'command:joint_1/position=9', 'read', 'write', joints=joints)
    names = [f'joint_{i + 1}/{kind}' for i in range(joints) for kind in ('position', 'velocity')]
    assert [key for key in rows[0] if '/' in key] == names
    assert all(rows[0][name] == 'nan' for name in names), 'a value before the first measurement'
    assert rows[2]['joint_1/position'] == '0.5', 'the exported address does not show the measurement'
    assert rows[-1]['joint_1/position'] == '8', 'the exported address does not follow a reconfigure'
    assert rows[-1]['sent'].split(',')[0] == '9', 'the exported command does not follow a reconfigure'


@needs_compiler
@pytest.mark.parametrize('joints', [1, 2, 6])
def test_humble_exports_memory_that_outlives_reconfiguration(plugin, joints):
    check_humble_export(plugin('humble'), joints)


# --- Section 10: a controller that is still active, and its old command ---

CYCLE = ['read', 'update', 'write']  # ros2_control_node.cpp 2.54.4
RUNNING = ['pos0=0.12', 'configure', 'activate', 'controller=on']
OLD_COMMAND = [*RUNNING, 'message=0.75', *CYCLE]
FAILED = ['failing_reads=1', *CYCLE]


def _recovered(binary, *steps):
    """(row before the last cycle, row after it); the last step before that cycle activates the hardware."""
    rows = _steps(binary, *steps, *CYCLE, joints=1)
    assert rows[-1]['state'] == ACTIVE, rows[-1]
    return rows[-len(CYCLE) - 1], rows[-1]


def check_controller_off_before_activation(binary):
    """No message arrives after the error, and the device gets the measured position."""
    rows = _steps(binary, *OLD_COMMAND, *FAILED, 'configure', *CYCLE, 'controller=off', *CYCLE, 'activate',
                  'controller=on', *CYCLE, *CYCLE, joints=1)
    off = next(i for i, row in enumerate(rows) if row['step'] == 'controller=off')
    assert (rows[off]['ret'], rows[off]['controller']) == ('OK', 'inactive'), rows[off]
    failed = next(i for i, row in enumerate(rows) if row['ret'] == 'ERROR')
    activated = [i for i, row in enumerate(rows) if row['step'] == 'activate'][-1]
    assert rows[activated]['sends'] == rows[failed]['sends'], 'a command was sent before the activation'
    assert rows[-1]['controller'] == 'active' and int(rows[-1]['sends']) > int(rows[activated]['sends'])
    assert rows[-1]['sent'] == '0.12', f"the device got {rows[-1]['sent']}"


@needs_compiler
def test_a_still_active_controller_sends_its_old_command_on_humble(plugin):
    """A model of upstream behaviour (ForwardController in the harness), not a run of ros2_control or a controller.

    Only the hardware class is the real code of the document. on_activate() sets the command to 0.12, and the
    first update after it writes 0.75 again without a new message.
    """
    binary = plugin('humble')
    before, after = _recovered(binary, *OLD_COMMAND, *FAILED, 'configure', 'activate')
    assert before['controller'] == 'active' and int(after['sends']) == int(before['sends']) + 1
    assert after['sent'] == '0.75'
    for steps, sent in [(['read', 'activate', 'update', 'write'], ['0.75']),
                        (['read', 'update', 'activate', 'write', *CYCLE], ['0.12', '0.75'])]:
        rows = _steps(binary, *OLD_COMMAND, *FAILED, 'configure', *steps, joints=1)
        rows = rows[[row['step'] for row in rows].index('activate', 4):]
        assert [row['sent'] for row in rows if row['step'] == 'write'] == sent, 'activated in the middle of a cycle'
    _, after = _recovered(binary, *RUNNING, *CYCLE, *FAILED, 'configure', 'activate')
    assert after['sent'] == '0.12', 'control: without an old command the measured position stays'


@needs_compiler
def test_the_controller_can_be_switched_off_between_configure_and_activate(plugin):
    binary = plugin('humble')
    rows = _steps(binary, *OLD_COMMAND, *FAILED, 'controller=off', joints=1)
    assert (rows[-1]['ret'], rows[-1]['controller']) == ('REJECTED', 'active')
    check_controller_off_before_activation(binary)


@needs_compiler
@pytest.mark.parametrize('name', ['jazzy', 'rolling'])
def test_from_jazzy_on_only_a_read_or_write_error_switches_the_controller_off(plugin, name):
    """Also a model: the deactivation is the one that controller_manager.cpp 4.50.0 to 6.15.0 does."""
    binary = plugin(name)
    before, after = _recovered(binary, *OLD_COMMAND, *FAILED, 'configure', 'activate')
    assert (before['controller'], after['sent']) == ('inactive', '0.12')
    before, after = _recovered(binary, *OLD_COMMAND, 'deactivate', *CYCLE, 'activate')
    assert (before['controller'], after['sent']) == ('active', '0.75')


# What the recovery text has to say: name -> patterns that one sentence matches together
RECOVERY = {
    'an independent motion inhibit stays on': (
        r'\binhibit', r'\b(?:stay|keep|kept|remain|leave|hold)\w*\b.*\b(?:on|active|engaged)\b'),
    'which controllers are still active': (
        r'\bcontrollers?\b', r'\b(?:still|stay|remain)\w* active\b', r'\blist_controllers\b'),
    'goals are cancelled': (r'\bgoals?\b', r'\bcancel'),
    'whether the old command is gone': (r'\bold (?:command|target)s?\b',
                                        r'\bgone\b|\bclear|\bempty\b|\binvalid'),
    'a new valid measurement': (r'\b(?:new|fresh)\b.*\bmeasurements?\b', r'\bvalid\b'),
    'a new explicit approval for motion': (r'\bnew\b', r'\bapprov', r'\bexplicit', r'\bmotion\b'),
}
# A promise that the old motion does not return. "Nothing moves" alone can be a check or an instruction, so
# move, start and restart count only together with "automatically" or "by itself". Other wordings are not found.
ABSOLUTE = re.compile(r'\b(?:nothing|never|no (?:controller|command|goal|motion|movement))\b.*'
                      r'\b(?:resum|re-?activat|com(?:e|es) back)|'
                      r"(?:\b(?:not|cannot)|n't) (?:\w+ly )?(?:resume|continue)\b|"
                      r"(?:\b(?:nothing|never|no|not|cannot)\b|n't\b)"
                      r'(?=.*\b(?:mov|start|restart))(?=.*\b(?:automatic|by (?:it|them)sel|on (?:its|their) own))',
                      re.I)
INSTRUCTION = re.compile(r'\b(?:must|may|check|assume)\b', re.I)


def _says(sentence, patterns):
    """All patterns match, and no part between commas that one of them matches is negated."""
    return (all(re.search(pattern, sentence, re.I) for pattern in patterns)
            and not any(re.search(NEGATED, part) and any(re.search(pattern, part, re.I) for pattern in patterns)
                        for part in re.split(r'[,;:]', sentence)))


def recovery_findings(text):
    """An absolute claim is a promise for Humble too: a sentence about later distros only is about their sources."""
    sentences = [sentence for block in paragraphs(text) for sentence in re.split(r'(?<=[.?;])\*{0,2}\s+', block)]
    findings = [f'missing: {name}' for name, patterns in RECOVERY.items()
                if not any(_says(sentence, patterns) for sentence in sentences)]
    return findings + [f'absolute claim: {s}' for s in sentences
                       if (not re.search(rf'\b(?:{DISTRO})\b', s) or 'Humble' in s)
                       and any(ABSOLUTE.search(part) and not INSTRUCTION.search(part) for part in re.split('[,;:]', s))]


def test_recovery_keeps_the_robot_stopped_until_a_new_approval():
    assert recovery_findings(sections('\n'.join(_doc_lines()))['on_error-recovery-strategy']) == []


RECOVERY_SAMPLE = """Keep an independent motion inhibit on until the end.

- Use `list_controllers` to see which controllers are still active.
- Cancel all goals and stop their clients.
- Check that the old commands are cleared.

Remove it after a new and valid measurement.
Motion needs a new, explicit approval of the operator."""


@pytest.mark.parametrize('old, new, finding', [
    ('until the end', 'during all of these steps', None),
    ('Keep an independent motion inhibit on', 'An independent motion inhibit remains\non', None),
    ('inhibit on until', 'inhibit, one that this process does not control, always on until', None),
    ('Cancel all goals', 'All goals have to be cancelled:', None),
    ('needs a new, explicit approval of', 'waits until a new approval is explicitly given by', None),
    ('inhibit on until', 'inhibit such as STO engaged until', None),
    ('which controllers are still active', 'which controllers remain active', None),
    ('a new and valid measurement', 'new valid measurements', None),
    ('Motion needs a new, explicit approval of the operator', 'An operator explicitly approves the new motion', None),
    ('the end.', 'the end. On Jazzy the old controller does not restart by itself after an error.', None),
    ('the end.', 'the end. Check that nothing moves during step 2. The robot must not move by itself.', None),
    ('the end.', 'the end. Do not assume that nothing resumes automatically.', None),
    ('the end.', 'the end. Never restart the node while the inhibit is off.', None),
    ('the end.', 'the end. Nothing resumes automatically, and nothing should.', 'absolute claim'),
    ('the end.', 'the end. On Humble nothing resumes automatically.', 'absolute claim'),
    ('the end.', 'the end. The robot does not move by itself.', 'absolute claim'),
    ('the end.', "the end. The robot doesn't automatically resume its motion.", 'absolute claim'),
    ('the end.', 'the end. Controllers do not resume without a new goal.', 'absolute claim'),
    ('Keep an independent motion inhibit on until the end.', '', 'motion inhibit'),
    ('Keep an', 'You do not have to keep an', 'motion inhibit'),
    ('- Use `list_controllers` to see which controllers are still active.\n', '', 'still active'),
    ('- Cancel all goals and stop their clients.\n', '', 'goals are cancelled'),
    ('- Check that the old commands are cleared.\n', '', 'old command'),
    ('Remove it after a new and valid measurement.', '', 'valid measurement'),
    ('needs a new, explicit approval of', 'can start after a word with', 'approval'),
    ('needs a new', 'needs no new', 'approval'),
])
def test_recovery_text_controls(old, new, finding):
    assert old in RECOVERY_SAMPLE and recovery_findings(RECOVERY_SAMPLE) == []
    found = recovery_findings(RECOVERY_SAMPLE.replace(old, new))
    assert len(found) == 1 and finding in found[0] if finding else found == []


# --- An interface that the URDF does not list ---

@needs_compiler
@pytest.mark.parametrize('major', [4, 6])
def test_unlisted_interface_is_added_and_updated(tmp_path_factory, major):
    code = gate.example_source('custom-interface', fences('cpp', files=[DOC]))
    prefix = '\n#define HARDWARE my_robot_driver::MyRobotHardwareWithDiagnostics\n'
    binary = _build_harness(tmp_path_factory, code + prefix, 'custom', major=major)
    rows = _steps(binary, 'configure', 'activate', 'read', 'busy=joint_1/position', 'read', 'read',
                  'free=joint_1/position', 'read')
    assert {key for key in rows[0] if '/' in key} == {
        'joint_1/position', 'joint_1/velocity', 'joint_2/position', 'joint_2/velocity',
        'my_robot_hardware/stale_cycles'}
    assert [row['my_robot_hardware/stale_cycles'] for row in rows if row['step'] == 'read'] == ['0', '1', '2', '0']


# --- The compile gate: which fences it takes, and that each class is complete ---

def _minimal_fence(label, line=1):
    example = gate.HARDWARE_EXAMPLES[label]
    return Fence(ROOT / DOC, line, 'cpp', 'class %s : public %s\n{\n  void %s();\n};\n' % (
        example.name, example.base, example.defines))


@pytest.mark.parametrize('label', gate.HARDWARE_EXAMPLES)
def test_the_document_has_each_gate_example_once(label):
    assert gate.select_example(label, fences('cpp', files=[DOC])).code


@pytest.mark.parametrize('label', gate.HARDWARE_EXAMPLES)
def test_gate_selection_reports_missing_duplicate_and_wrong_fences(label):
    every = [_minimal_fence(other, line) for line, other in enumerate(gate.HARDWARE_EXAMPLES, 1)]
    own = _minimal_fence(label)
    others = [fence for fence in every if fence.code != own.code]
    # Order and comments do not matter
    comment = Fence(ROOT / DOC, 99, 'cpp', '// ' + own.code.replace('\n', '\n// '))
    assert gate.select_example(label, [comment] + every[::-1]).code == own.code

    example = gate.HARDWARE_EXAMPLES[label]
    for replaced, reason in (
            ([], 'missing'), ([comment], 'missing'), ([own, own], 'duplicate'),
            ([Fence(ROOT / DOC, 1, 'cpp', own.code.replace('public ' + example.base, 'public Other'))],
             'wrong fence.*derive from'),
            ([Fence(ROOT / DOC, 1, 'cpp', own.code.replace(example.defines + '()', 'other()'))],
             'wrong fence.*does not define')):
        with pytest.raises(gate.SelectionError, match='^%s: %s' % (label, reason)):
            gate.select_example(label, others + replaced)


def test_gate_jobs_name_every_example_of_the_installed_major(tmp_path):
    header = Fence(ROOT / DOC, 1, 'cpp', device_header())
    every = [_minimal_fence(label, line) for line, label in enumerate(gate.HARDWARE_EXAMPLES, 2)] + [header]
    for major in (2, 4, 5, 6):
        named = ' '.join(job[0] for job in gate.hardware_jobs(tmp_path, major, every))
        assert {label for label in gate.HARDWARE_EXAMPLES if 'hardware-%s-' % label in named} == (
            {'humble'} if major == 2 else set(gate.HARDWARE_EXAMPLES) - {'humble'})
    with pytest.raises(gate.SelectionError, match='3.x'):
        gate.hardware_jobs(tmp_path, 3, every)
    with pytest.raises(gate.SelectionError, match='^device-header: missing'):
        gate.hardware_jobs(tmp_path, 4, every[:-1])


# label -> a pure virtual that the example has to implement
PURE_VIRTUALS = {'system': 'read', 'gpio': 'write', 'chainable': 'state_interface_configuration',
                 'humble': 'export_command_interfaces'}


@needs_compiler
@pytest.mark.parametrize('label, major', [(label, major) for label, example in gate.HARDWARE_EXAMPLES.items()
                                          for major in example.majors if major != 5])  # no 5.x stub
def test_gate_examples_are_concrete(tmp_path, label, major):
    """The same source as in the real-header gate; without one pure virtual it must fail."""
    code = gate.example_source(label, fences('cpp', files=[DOC]))
    result, _ = _compile(tmp_path, code, 'complete', major=major, syntax_only=True,
                         warnings=('-Werror=deprecated-declarations',))
    assert result.returncode == 0, result.stderr[-3000:]
    if label in PURE_VIRTUALS:
        start, end = _method_span(code, r'\s%s\s*\([^;{]*\boverride\b' % PURE_VIRTUALS[label])
        # The return type may stand on the line above the name
        start = max(code.rfind(mark, 0, start) for mark in (';', '}', ':\n', '{')) + 1
        result, _ = _compile(tmp_path, code[:start] + '\n' + code[end:], 'abstract', major=major, syntax_only=True)
        assert result.returncode != 0 and 'an abstract class cannot be a plugin' in result.stderr, result.stderr


# --- Faults put into the document: each check above has to notice its own ---

def _drop(text):
    return text, ''


RELEASE_STOP = '      request_stop();\n      try {\n        port_.close();'
FAULTS = {
    'no stop request before close': (
        'jazzy', 'header', (RELEASE_STOP, RELEASE_STOP.replace('      request_stop();\n', '')),
        lambda binary: check_exit(binary, 'failed read'), 'device accesses open,send,close'),
    'close before the stop request': (
        'jazzy', 'header', (RELEASE_STOP, '      try {\n        port_.close();\n        request_stop();'),
        lambda binary: check_exit(binary, 'shutdown while ACTIVE'), 'a closed port was accessed'),
    'failed send reported as OK': (
        'jazzy', 'class', ('to send commands to hardware");\n      return hardware_interface::return_type::ERROR',
                           'to send commands to hardware");\n      return hardware_interface::return_type::OK'),
        check_failed_send_is_reported, 'a failed send was not reported'),
    'shutdown keeps the device open': (
        'jazzy', 'class', ('on_shutdown(const rclcpp_lifecycle::State &) override\n  {\n    return release_device();',
                           'on_shutdown(const rclcpp_lifecycle::State &) override\n  {\n'
                           '    return hardware_interface::CallbackReturn::SUCCESS;'),
        lambda binary: check_exit(binary, 'shutdown while ACTIVE'), r'device accesses open,send\n'),
    'failed stop request ignored': (
        'jazzy', 'header', _drop('stop_accepted_ && '),
        lambda binary: check_failed_release(binary, 'stop_fails=1'), 'ended as success'),
    'failed stop request ignored in on_deactivate': (
        'jazzy', 'class', ('return hardware_interface::CallbackReturn::ERROR;  // on_error() tries again and closes',
                           'return hardware_interface::CallbackReturn::SUCCESS;'),
        lambda binary: check_failed_release(binary, 'stop_fails=1'), 'the deactivation succeeded'),
    'handles looked up in on_init': (
        'jazzy', 'class', ('    const std::string problem = parse_config(info_, config_);\n',
                           '    get_state_interface_handle(info_.joints[0].name + "/position");\n'
                           '    const std::string problem = parse_config(info_, config_);\n'),
        lambda binary: check_exit(binary, 'cleanup'), 'no state interface joint_1/position'),
    'non-finite values accepted': (
        'jazzy', 'header', ('!std::isfinite(value)', 'false'),
        lambda binary: check_bad_frame_never_activates(binary, ['pos1=nan'], ['pos1=1.5']), 'activated on a bad frame'),
    'unwritten slots not marked': (
        'jazzy', 'header', ('assign(joints_, std::numeric_limits<double>::quiet_NaN());', 'resize(joints_);'),
        lambda binary: check_bad_frame_never_activates(binary, ['partial_frame=1'], ['partial_frame=-1']),
        'activated on a bad frame'),
    'baud rate not checked': (
        'jazzy', 'header', ('parsed.ec != std::errc() || parsed.ptr != text_end || config.baud <= 0', 'false'),
        lambda binary: check_bad_config(binary, 'init:baud_rate=115200oops', 2, 'baud_rate'), 'cannot serve'),
    'repeated names not checked': (
        'jazzy', 'header', ('"/" + interface.name).second', '"/" + interface.name).second && false'),
        lambda binary: check_bad_config(binary, 'init:name1=joint_1', 2, 'duplicate'), 'cannot serve'),
    'busy state handles ignored': (
        'jazzy', 'class', ('return finish_read(publish_state(false));',
                           'publish_state(false);\n    return finish_read(true);'),
        lambda binary: check_busy_state_handle(binary, 'joint_1/position'), 'did not get'),
    'count kept over an activation': (
        'jazzy-section10', 'class', ('feedback_ok_ = true;\n    stale_cycles_ = 0;', 'feedback_ok_ = true;'),
        check_failure_count_after_activation, 'reactivation at the limit'),
    'no Humble storage before the export': (
        'humble', 'class', _drop('    hw_positions_.assign(config_.joints, unknown);\n'),
        lambda binary: check_humble_export(binary, 2), 'returncode'),
    'Humble storage allocated again in on_configure': (
        'humble', 'class', ('    if (!device_.open(config_)) {\n',
                            '    hw_positions_ = std::vector<double>(config_.joints);\n'
                            '    if (!device_.open(config_)) {\n'),
        lambda binary: check_humble_export(binary, 2), 'the exported address'),
    'Humble activation leaves the old command in the interface': (
        'humble', 'class', _drop('    std::copy(targets_.begin(), targets_.end(), hw_commands_.begin());\n'),
        check_controller_off_before_activation, 'the device got 0.75'),
    'Humble sends while INACTIVE': (
        'humble', 'class', ('    if (!motion_enabled_) {', '    if (false) {'),
        check_controller_off_before_activation, 'sent before the activation'),
}


@needs_compiler
@pytest.mark.parametrize('fault', FAULTS)
def test_a_fault_in_the_example_is_noticed(tmp_path_factory, fault):
    name, where, (old, new), check, reason = FAULTS[fault]
    code, header = _plugin_source(name), device_header()
    target = header if where == 'header' else code
    assert old in target, f'{fault}: the text to change is gone'
    changed = target.replace(old, new)
    binary = _build_harness(tmp_path_factory, code if where == 'header' else changed, 'fault',
                            major=PLUGINS[name][0], header=changed if where == 'header' else None)
    with pytest.raises(AssertionError, match=reason):
        check(binary)


# --- Section 6: the GPIO class, with the interface names of the XML below it ---

GPIO_MARKER = 'class GpioHardware : public hardware_interface::SystemInterface'

GPIO_HARNESS = r'''
#include <cstdio>
#include <vector>

static struct { bool answers = true, estop = false, limit = false, red = true, green = true; } board;

namespace my_robot_driver
{
bool read_inputs(bool & estop_active, bool & limit_switch_1)
{
  estop_active = board.estop;
  limit_switch_1 = board.limit;
  return board.answers;
}
bool write_outputs(bool led_red, bool led_green)
{
  board.red = led_red;
  board.green = led_green;
  return board.answers;
}
}  // namespace my_robot_driver

int main()
{
  using hardware_interface::CallbackReturn;
  const std::vector<std::string> states = {@STATES@}, commands = {@COMMANDS@};
  const rclcpp::Time time;
  const rclcpp::Duration period(10000000);
  auto setup = [&](hardware_interface::SystemInterface & hw, size_t skip) {
    hardware_interface::ComponentInfo gpio;
    gpio.name = "@GPIO@";
    for (size_t i = 0; i < states.size() + commands.size(); ++i) {
      hardware_interface::InterfaceInfo info;
      const bool state = i < states.size();
      info.name = state ? states[i] : commands[i - states.size()];
      if (i != skip) (state ? gpio.state_interfaces : gpio.command_interfaces).push_back(info);
    }
    hardware_interface::HardwareComponentInterfaceParams params;
    params.hardware_info.gpios.push_back(gpio);
    // The framework calls on_init through the base class, as the resource manager does.
    if (hw.on_init(params) != CallbackReturn::SUCCESS) std::printf("init failed\n");
    (void)hw.on_export_state_interfaces();
    (void)hw.on_export_command_interfaces();
    return hw.on_configure(rclcpp_lifecycle::State(1));
  };
  for (size_t skip = 0; skip < states.size() + commands.size(); ++skip) {
    my_robot_driver::GpioHardware incomplete;
    std::printf("without_%zu=%d\n", skip, setup(incomplete, skip) == CallbackReturn::FAILURE);
  }

  my_robot_driver::GpioHardware hw;
  std::printf("configure=%d\n", setup(hw, 99) == CallbackReturn::SUCCESS);
  auto state = [&](size_t i) { return hw.get_state_interface_handle("@GPIO@/" + states[i]); };
  auto command = [&](size_t i) { return hw.get_command_interface_handle("@GPIO@/" + commands[i]); };
  auto show = [&](const char * step, hardware_interface::return_type result) {
    std::printf("%s=%d states %g %g outputs %d %d\n", step, static_cast<int>(result), state(0)->stub_raw(),
                state(1)->stub_raw(), board.red, board.green);
  };
  board.estop = true;
  show("read", hw.read(time, period));
  show("no_command", hw.write(time, period));
  (void)command(0)->set_value(1.0, true);
  (void)command(1)->set_value(1.0, true);
  show("on", hw.write(time, period));
  (void)command(0)->set_value(0.0, true);
  command(0)->stub_set_busy(true);
  (void)command(1)->set_value(std::nan(""), true);
  show("busy_and_nan", hw.write(time, period));
  command(0)->stub_set_busy(false);
  show("free", hw.write(time, period));
  board.estop = false;
  board.limit = true;
  state(0)->stub_set_busy(true);
  show("busy_read", hw.read(time, period));
  state(0)->stub_set_busy(false);
  show("next_read", hw.read(time, period));
  board.answers = false;
  show("failed_read", hw.read(time, period));
  show("failed_write", hw.write(time, period));
  // Stop and start again: the handles still hold the old command, and no controller writes
  board.answers = true;
  (void)command(0)->set_value(1.0, true);
  (void)command(1)->set_value(1.0, true);
  show("on_again", hw.write(time, period));
  const rclcpp_lifecycle::State inactive(2);
  std::printf("restart=%d\n", hw.on_deactivate(inactive) == CallbackReturn::SUCCESS &&
    hw.on_activate(inactive) == CallbackReturn::SUCCESS);
  show("after_restart", hw.write(time, period));
  return 0;
}
'''
GPIO_EXPECTED = '''without_0=1
without_1=1
without_2=1
without_3=1
configure=1
read=0 states 1 0 outputs 1 1
no_command=0 states 1 0 outputs 0 0
on=0 states 1 0 outputs 1 1
busy_and_nan=0 states 1 0 outputs 1 1
free=0 states 1 0 outputs 0 1
busy_read=0 states 1 1 outputs 0 1
next_read=0 states 0 1 outputs 0 1
failed_read=1 states nan nan outputs 0 1
failed_write=1 states nan nan outputs 0 1
on_again=0 states nan nan outputs 1 1
restart=1
after_restart=0 states nan nan outputs 0 0
'''


def _gpio_example():
    return _fence_containing(GPIO_MARKER).code, _fence_containing('<gpio ', 'xml').code


def _gpio_output(tmp_path, code, xml, major=4, **strict):
    """Run the class with the names of the <gpio> tag, in the order in which the class mentions them."""
    gpio = ET.fromstring(xml).find('gpio')
    harness = GPIO_HARNESS.replace('@GPIO@', gpio.get('name'))
    for kind, mark in (('state_interface', '@STATES@'), ('command_interface', '@COMMANDS@')):
        names = sorted((tag.get('name') for tag in gpio.findall(kind)), key=lambda name: code.find('/%s"' % name))
        harness = harness.replace(mark, ', '.join('"%s"' % name for name in names))
    result, binary = _compile(tmp_path, code + harness, 'gpio', major=major, **strict)
    assert result.returncode == 0, result.stderr[-3000:]
    return _run(binary).replace('-nan', 'nan')


@needs_compiler
@pytest.mark.parametrize('major', [4, 6])
def test_gpio_example_reads_and_writes_without_waiting(tmp_path, major):
    """NaN stands for "no answer"; a busy handle or a non-finite command keeps the last value."""
    assert _gpio_output(tmp_path, *_gpio_example(), major, warnings=('-Werror',)) == GPIO_EXPECTED


@needs_compiler
def test_gpio_example_may_use_other_names_and_another_order(tmp_path):
    code, xml = (text.replace('estop_active', 'estop_pressed') for text in _gpio_example())
    lines = xml.splitlines(True)
    first = next(i for i, line in enumerate(lines) if '<state_interface' in line)
    lines[first:first + 2] = reversed(lines[first:first + 2])
    assert _gpio_output(tmp_path, code, ''.join(lines)) == GPIO_EXPECTED


@needs_compiler
@pytest.mark.parametrize('old, new, step', [
    ('command, false)', 'command, true)', 'busy_and_nan'),
    (' && std::isfinite(command)', '', 'busy_and_nan'),
    ('unknown, false)', 'unknown, true)', 'busy_read'),
    (': unknown', ': 0.0', 'failed_read'),
    ('set_command(led_red_, none, true)', 'true', 'after_restart'),
    ('red_on_ = green_on_ = false;', '', 'after_restart'),
    ('!has_state("digital_io/limit_switch_1")', 'false', None),
])
def test_gpio_example_edits_that_change_the_behaviour(tmp_path, old, new, step):
    code, xml = _gpio_example()
    assert old in code
    if step is None:  # the handle lookup throws, which on_configure() should have prevented
        with pytest.raises(AssertionError, match='no state interface'):
            _gpio_output(tmp_path, code.replace(old, new), xml)
        return
    changed = set(_gpio_output(tmp_path, code.replace(old, new), xml).splitlines()) - set(GPIO_EXPECTED.splitlines())
    assert any(line.startswith(step + '=') for line in changed), changed


# --- Citations name the control_toolbox / realtime_tools release of each distro ---

# rosdistro {humble,jazzy,kilted,lyrical,rolling}/distribution.yaml, 2026-12-21.
ROSDISTRO_RELEASES = {
    'control_toolbox': {'humble': '3.7.2', 'jazzy': '4.11.1', 'kilted': '5.11.1', 'lyrical': '6.6.0',
                        'rolling': '6.6.0'},
    'realtime_tools': {'humble': '2.15.2', 'jazzy': '3.15.0', 'kilted': '4.12.0', 'lyrical': '5.6.1',
                       'rolling': '5.6.1'},
}
STUB_CITATIONS = {
    'control_toolbox': [STUB / 'control_toolbox' / 'pid.hpp'],
    'realtime_tools': sorted((ROOT / 'tests' / 'fixtures' / 'rt_stub' / 'include' / 'realtime_tools').glob('*.hpp')),
}


def _control_citations():
    """(where, repository, version) for sources.json URLs and the stub header comments."""
    import json
    cited = []
    for entry in json.loads((ROOT / 'docs' / 'sources.json').read_text(encoding='utf-8'))['sources']:
        match = re.match(r'https://github\.com/ros-controls/(\w+)/blob/([^/]+)/', entry['url'])
        if match and match.group(1) in ROSDISTRO_RELEASES:
            cited.append((entry['id'], match.group(1), match.group(2)))
    for repository, headers in STUB_CITATIONS.items():
        for header in headers:
            comment = ''.join(line for line in header.read_text(encoding='utf-8').splitlines(True)
                              if line.lstrip().startswith('//'))
            cited += [(header.name, repository, version)
                      for version in re.findall(r'\b\d+\.\d+\.\d+\b', comment)]
    return cited


def test_control_citations_name_rosdistro_releases():
    cited = _control_citations()
    assert {repository for _, repository, _ in cited} == set(ROSDISTRO_RELEASES)
    stale = [c for c in cited if c[2] not in ROSDISTRO_RELEASES[c[1]].values()]
    assert stale == [], stale


# --- R03 / F05: limits markup the 4.50.0 component_parser actually reads ---

def _limit_xml_fences():
    return [f for f in fences('xml', files=[DOC]) if '<limit' in f.code]


def test_limits_fence_uses_parser_tags():
    """component_parser.cpp reads <limits enable=...> (kLimitsTag, L65) and
    <param name="min"/"max"> inside ros2_control tags; a URDF-style <limit> there is ignored."""
    checked = 0
    for fence in _limit_xml_fences():
        root = ET.fromstring('<root>' + fence.code + '</root>')
        for control in root.iter('ros2_control'):
            for joint in control.iter('joint'):
                checked += 1
                assert joint.find('limit') is None, f'{fence.where}: URDF <limit> inside ros2_control <joint>'
                for limits in joint.iter('limits'):
                    assert limits.get('enable') in ('true', 'false'), fence.where
        for joint in root.findall('joint'):
            if joint.find('command_interface') is not None:
                checked += 1
                assert joint.find('limit') is None, (
                    f'{fence.where}: a <joint> with command interfaces is a ros2_control joint; '
                    'URDF <limit> belongs to the URDF <joint type=...>')
    assert checked, 'no ros2_control joint found in the limit examples'


# --- Section 4: chaining controller against the current controller API ---
# These tests run the documented class on the test double in tests/fixtures/hwi_stub. That is
# not a run on ROS 2 and says nothing about the stability or safety of a real control loop.

@needs_compiler
@pytest.mark.parametrize('major', [4, 6])
def test_chaining_fence_api(tmp_path, major):
    code = _fence_containing(CHAIN_MARKER).code
    result, _ = _compile(tmp_path, code, 'chain', major=major, syntax_only=True, warnings=('-Werror',))
    assert result.returncode == 0, result.stderr[-3000:]


# Runs the steps given as arguments, in order. A name list ends every name with ','.
CHAIN_HARNESS = r'''
#include <cstdio>
#include <cstdlib>
#include <sstream>

static void print_names(const char * label, const std::vector<std::string> & names)
{
  std::printf("%s", label);
  for (const auto & name : names) std::printf(" %s", name.c_str());
  std::printf("\n");
}

int main(int argc, char ** argv)
{
  CONTROLLER controller;
  for (int k = 1; k < argc; ++k) {
    const std::string step = argv[k];
    const std::string key = step.substr(0, step.find('='));
    const std::string value = key.size() < step.size() ? step.substr(key.size() + 1) : "";
    const size_t index = std::strtoul(value.c_str(), nullptr, 10);
    const double number = std::strtod(value.c_str() + value.find(':') + 1, nullptr);
    std::vector<std::string> names;
    std::istringstream list(value);
    for (std::string name; std::getline(list, name, ',');) names.push_back(name);

    if (key == "name") {
      controller.stub_name(value);
    } else if (key == "override") {
      controller.get_node()->stub_set_override("joints", names);
    } else if (key == "declared") {
      controller.get_node()->stub_set_declared("joints", names);
    } else if (key == "init") {
      try {
        if (controller.on_init() != controller_interface::CallbackReturn::SUCCESS) return 3;
      } catch (const rclcpp::exceptions::ParameterAlreadyDeclaredException & e) {
        std::printf("duplicate declaration: %s\n", e.what());
        return 21;
      }
    } else if (key == "configure") {
      std::printf("configure=%d\n", controller.stub_configure());
    } else if (key == "names") {
      std::vector<std::string> references;
      for (const auto & reference : controller.stub_references()) references.push_back(reference->get_name());
      print_names("reference", references);
      print_names("state", controller.state_interface_configuration().names);
      print_names("command", controller.command_interface_configuration().names);
    } else if (key == "activate") {
      std::printf("activate=%d\n", controller.stub_activate());
    } else if (key == "deactivate") {
      if (!controller.stub_deactivate()) return 4;
    } else if (key == "chained") {
      if (!controller.set_chained_mode(true)) return 5;
    } else if (key == "ref") {
      (void)controller.stub_references().at(index)->set_value(number, true);
    } else if (key == "state") {
      (void)controller.stub_state(index).set_value(number, true);
    } else if (key == "busy_ref") {
      controller.stub_references().at(index)->stub_set_busy(number != 0.0);
    } else if (key == "busy_state") {
      controller.stub_state(index).stub_set_busy(number != 0.0);
    } else if (key == "pid_output") {
      control_toolbox::stub_pid().forced = !value.empty();
      control_toolbox::stub_pid().output = number;
    } else if (key == "cycle") {
      control_toolbox::stub_pid().calls = 0;
      const auto result = controller.update(
        rclcpp::Time(), rclcpp::Duration(value.empty() ? 1000000 : std::atoll(value.c_str())));
      std::printf("cycle %d %d", result == controller_interface::return_type::OK, control_toolbox::stub_pid().calls);
      for (size_t i = 0; i < controller.stub_commands(); ++i) {
        std::printf(" %d %.17g", controller.stub_writes(i), controller.stub_command(i).stub_raw());
      }
      std::printf("\n");
    } else if (key == "exit") {
      return std::atoi(value.c_str());
    } else if (key == "throw") {
      throw std::runtime_error("parameter 'joints' has already been declared");
    } else {
      std::printf("unknown step %s\n", step.c_str());
      return 2;
    }
  }
  return 0;
}
'''


PLUGIN_MACRO = re.compile(r'PLUGINLIB_EXPORT_CLASS\(\s*([\w:]+)\s*,\s*([\w:]+)\s*\)')


def _build_chain(tmp, code, major):
    controller = PLUGIN_MACRO.search(strip_cpp(code)).group(1)
    source = f'{code}\n#define CONTROLLER {controller}\n{CHAIN_HARNESS}'
    result, binary = _compile(tmp, source, 'chain_run', major=major, warnings=('-Werror',))
    assert result.returncode == 0, result.stderr[-3000:]
    return binary


@pytest.fixture(scope='module', params=[4, 6])
def chain(request, tmp_path_factory):
    """The documented controller on the ros2_control 4.x (Jazzy) and 6.x (Lyrical/Rolling) stubs."""
    if COMPILER is None:
        pytest.skip('no C++ compiler')
    return _build_chain(tmp_path_factory.mktemp('chain'), _fence_containing(CHAIN_MARKER).code, request.param)


def _names_arg(source, names):
    return f'{source}=' + ''.join(f'{name},' for name in names)


def _chain_section(lang):
    """The first fence of this language after the controller, in the same section."""
    after = _fence_containing(CHAIN_MARKER).line
    end = next(i for i, line in enumerate(_doc_lines(), 1) if i > after and line.startswith('## '))
    return next(f for f in fences(lang, files=[DOC]) if after < f.line < end).code


JTC = 'joint_trajectory_controller/JointTrajectoryController'


def _controller_of_type(data, wanted):
    """(name, parameters) of the one controller of this type in a controller YAML file."""
    types = data['controller_manager']['ros__parameters']
    names = [n for n, v in types.items() if isinstance(v, dict) and v.get('type') == wanted]
    assert len(names) == 1, f'expected one {wanted}, got {names}'
    assert names[0] in data, f'{names[0]} has no parameters of its own'
    return names[0], data[names[0]]['ros__parameters']


def _pid_and_jtc(data):
    lookup = ET.fromstring(_chain_section('xml')).find('class').get('name')
    return _controller_of_type(data, lookup) + _controller_of_type(data, JTC)


def _chain_yaml():
    return yaml.safe_load(_chain_section('yaml'))


def _exported(binary, name, joints, *steps):
    """{'reference'|'state'|'command': [names]} as the compiled controller reports them."""
    lines = _run(binary, f'name={name}', *(steps or [_names_arg('override', joints)]),
                 'init', 'configure', 'names').splitlines()
    return {line.split()[0]: line.split()[1:] for line in lines if '=' not in line}


def _interfaces(name, joints):
    return {'reference': [f'{name}/{j}/velocity' for j in joints],
            'state': [f'{j}/velocity' for j in joints], 'command': [f'{j}/effort' for j in joints]}


NOTHING = {'reference': [], 'state': [], 'command': []}


@needs_compiler
@pytest.mark.parametrize('source', ['nothing', 'override', 'declared', 'both'])
def test_joints_parameter_sources(chain, source):
    """A YAML value is an override of an undeclared parameter; a declared one keeps its value."""
    name, params, _, _ = _pid_and_jtc(_chain_yaml())
    joints = params['joints']
    steps = {'nothing': ['name=' + name], 'override': [_names_arg('override', joints)],
             'declared': [_names_arg('declared', joints)],
             'both': [_names_arg('override', ['other']), _names_arg('declared', joints)]}[source]
    # Without any value the declaration itself works, and configuring is what refuses the default.
    expected = NOTHING if source == 'nothing' else _interfaces(name, joints)
    assert _exported(chain, name, None, *steps) == expected
    output = _run(chain, *steps, 'init', 'configure')
    assert output.strip() == f'configure={int(source != "nothing")}'


@needs_compiler
@pytest.mark.parametrize('joints', [[], [''], ['a', 'a'], ['a', '', 'b'], ['a', 'b', 'a']])
def test_invalid_joints_are_refused_when_configuring(chain, joints):
    refused = [_names_arg('declared', joints), 'configure', 'names']
    output = _run(chain, 'name=pid', _names_arg('override', joints), 'init', 'configure', 'names')
    assert output.split() == ['configure=0', 'reference', 'state', 'command']
    # A later configuration neither keeps the earlier joints nor adds to them.
    lines = _run(chain, 'name=pid', _names_arg('override', ['b', 'a']), 'init', 'configure', *refused,
                 _names_arg('declared', ['c']), 'configure', 'names').splitlines()
    assert lines[:2] == ['configure=1', 'configure=0']
    assert lines[3:5] == ['state', 'command']
    assert lines[5:] == ['configure=1', 'reference pid/c/velocity', 'state c/velocity', 'command c/effort']


GUARD = re.compile(r'if\s*\(\s*!\s*get_node\s*\(\s*\)\s*->\s*has_parameter\s*\([^()]*\)\s*\)')


def _without_guard(code):
    """The controller with the declaration taken out of its has_parameter() condition."""
    stripped = strip_cpp(code)
    found = list(GUARD.finditer(stripped))
    assert len(found) == 1, f'expected one has_parameter() condition, got {len(found)}'
    opening, closing = brace_body(stripped, found[0].end())
    body = code[opening + 1:closing]
    assert 'declare_parameter' in strip_cpp(body), 'the condition does not guard the declaration'
    return code[:found[0].start()] + body + code[closing + 1:]


def _is_duplicate_declaration(run):
    return run.returncode == 21 and "duplicate declaration: parameter 'joints'" in run.stdout


@needs_compiler
@pytest.mark.parametrize('major', [4, 6])
def test_unguarded_declaration_throws_only_when_already_declared(tmp_path, major):
    code = _fence_containing(CHAIN_MARKER).code
    spaced = re.sub(r'\) *\{', ')\n  {', code).replace('has_parameter(', 'has_parameter( ')
    assert spaced != code and _without_guard(spaced).split() == _without_guard(code).split()
    binary = _build_chain(tmp_path, _without_guard(code), major)

    def run(*steps):
        return subprocess.run([str(binary), *steps, 'init'], capture_output=True, text=True, timeout=60)

    joints = _pid_and_jtc(_chain_yaml())[1]['joints']
    assert run().returncode == 0 and run(_names_arg('override', joints)).returncode == 0
    declared = _names_arg('declared', joints)
    assert _is_duplicate_declaration(run(declared))
    # Another early exit or exception is not the expected failure.
    for other in ('exit=91', 'throw'):
        failed = run(declared, other)
        assert failed.returncode != 0 and not _is_duplicate_declaration(failed)


def _gains():
    """(P, I, D, upper, lower) that the document passes to every Pid."""
    calls = re.findall(r'pid_controllers_\.emplace_back\(([^;]*),\s*\w+\);', strip_cpp(
        _fence_containing(CHAIN_MARKER).code))
    assert len(calls) == 1, calls
    return [float(value) for value in calls[0].split(',')]


def _effort(ref, velocity):
    """The effort the documented gains give: P * (reference - velocity), within the limits."""
    p, i, d, upper, lower = _gains()
    assert i == d == 0.0, 'the expected value below knows only the P term'
    return min(max(p * (ref - velocity), lower), upper)


def _cycles(binary, *steps, chained=True):
    """Per 'cycle' step: (PID calls, writes per joint so far, command per joint). Two joints."""
    start = [_names_arg('override', ['a', 'b']), 'init', 'configure'] + ['chained'] * chained + ['activate']
    rows = [line.split()[1:] for line in _run(binary, *start, *steps).splitlines() if line.startswith('cycle')]
    assert all(row[0] == '1' for row in rows), 'update() must return OK'
    return [(int(row[1]), [int(n) for n in row[2::2]], [float(v) for v in row[3::2]]) for row in rows]


def _same(values):
    return pytest.approx(values, nan_ok=True)


NAN = float('nan')


@needs_compiler
def test_nan_reference_writes_no_command(chain):
    """Reference and state start as NaN. The Pid stubs follow control_toolbox 4.11.1 and 6.6.0.

    The [4] case catches a default-constructed AntiWindupStrategy only because the stub
    models 4.11.1: the default type is UNDEFINED, Pid skips those gains and
    compute_command() throws (test_pid_stub_follows_control_toolbox pins that model).
    Against a stub without it, the case would pass either way.
    """
    none, no_reference, first, both, limited = _cycles(
        chain, 'cycle', 'state=0:0.25', 'state=1:0.5', 'cycle', 'ref=0:1.0', 'cycle',
        'ref=1:-1.0', 'cycle', 'ref=0:1000', 'ref=1:-1000', 'cycle')
    for calls, writes, commands in (none, no_reference):
        assert (calls, writes, commands) == (0, [0, 0], _same([NAN, NAN]))
    # Only the joint with a reference gets a command.
    assert first == (1, [1, 0], _same([_effort(1.0, 0.25), NAN]))
    assert both == (2, [2, 1], _same([_effort(1.0, 0.25), _effort(-1.0, 0.5)]))
    assert both[2][0] > 0.0 > both[2][1]
    assert limited == (2, [3, 2], _same([_effort(1000, 0.25), _effort(-1000, 0.5)]))


@needs_compiler
@pytest.mark.parametrize('sign', [1.0, -1.0])
@pytest.mark.parametrize('broken', [
    ['ref=0:nan'], ['ref=0:inf'], ['ref=0:-inf'], ['state=0:nan'], ['state=0:inf'],
    ['ref=0:inf', 'state=0:inf'], ['busy_ref=0:1'], ['busy_state=0:1'],
    ['ref=0:1.7e308', 'state=0:-1.7e308'],  # both finite, the difference is not
], ids=' '.join)
def test_invalid_input_skips_one_joint_and_leaves_its_command(chain, broken, sign):
    """What the document warns about: the skipped joint keeps its previous command."""
    good = [f'ref=0:{sign}', 'state=0:0', 'busy_ref=0:0', 'busy_state=0:0']
    normal, skipped, recovered = _cycles(
        chain, *good, 'ref=1:1', 'state=1:0', 'cycle', *broken, 'state=1:0.5', 'cycle',
        *good, 'state=0:0.5', 'cycle')
    assert normal == (2, [1, 1], _same([_effort(sign, 0), _effort(1, 0)]))
    assert skipped == (1, [1, 2], _same([_effort(sign, 0), _effort(1, 0.5)]))
    assert recovered == (2, [2, 3], _same([_effort(sign, 0.5), _effort(1, 0.5)]))


@needs_compiler
def test_period_that_is_not_positive_never_reaches_the_pid(chain):
    """control_toolbox repeats the last command for dt 0 and throws for a negative dt."""
    normal, zero, negative, recovered = _cycles(
        chain, 'ref=0:1', 'state=0:0', 'cycle', 'state=0:0.5', 'cycle=0', 'cycle=-1000000', 'cycle')
    assert normal == (1, [1, 0], _same([_effort(1, 0), NAN]))
    for row in (zero, negative):
        assert row == (0, [1, 0], _same([_effort(1, 0), NAN]))
    assert recovered == (1, [2, 0], _same([_effort(1, 0.5), NAN]))


@needs_compiler
@pytest.mark.parametrize('output', ['nan', 'inf', '-inf'])
def test_non_finite_pid_output_is_not_written(chain, output):
    inputs = ['ref=0:1', 'ref=1:-1', 'state=0:0', 'state=1:0']
    first, normal, bad, recovered = _cycles(
        chain, *inputs, f'pid_output=0:{output}', 'cycle', 'pid_output=', 'cycle',
        f'pid_output=0:{output}', 'cycle', 'pid_output=', 'cycle')
    assert first == (2, [0, 0], _same([NAN, NAN]))
    commands = _same([_effort(1, 0), _effort(-1, 0)])
    assert normal == (2, [1, 1], commands)
    assert bad == (2, [1, 1], commands)
    assert recovered == (2, [2, 2], commands)


@needs_compiler
def test_overflowing_error_derivative_is_not_written(chain):
    """A finite jump over 1 ms can overflow, in both directions: two cycles without a write."""
    rows = _cycles(chain, 'ref=0:1', 'state=0:0', 'ref=1:1', 'state=1:0', 'cycle',
                   'ref=0:1e306', 'cycle', 'ref=0:1', 'cycle', 'cycle')
    assert [row[0] for row in rows] == [2, 2, 2, 2]
    assert [row[1] for row in rows] == [[1, 1], [1, 2], [1, 3], [2, 4]]
    assert all(row[2] == _same([_effort(1, 0)] * 2) for row in rows)


@needs_compiler
def test_old_reference_is_not_used_after_a_restart(chain):
    """controller_manager restarts a controller to change its chained mode (4.50.0 L2225-2233)."""
    unchained = ['deactivate', 'activate']
    rechained = ['deactivate', 'chained', 'activate']
    first, kept, after, late, back, restarted, fresh = _cycles(
        chain, 'ref=0:1', 'state=0:0', 'cycle', 'state=0:0.5', 'cycle',
        *unchained, 'state=0:0.25', 'cycle', 'ref=0:1', 'cycle',
        *rechained, 'cycle', *rechained, 'cycle', 'ref=0:-1', 'cycle')
    assert first == (1, [1, 0], _same([_effort(1, 0), NAN]))
    # A chained controller goes on using a reference that nobody renewed in this cycle.
    assert kept == (1, [2, 0], _same([_effort(1, 0.5), NAN]))
    # No new effort, but the last one is still in the command interface.
    for row in (after, late, back, restarted):
        assert row == (0, [2, 0], _same([_effort(1, 0.5), NAN]))
    assert fresh == (1, [3, 0], _same([_effort(-1, 0.25), NAN]))


@needs_compiler
def test_activation_resets_the_pid_or_fails(chain):
    # From 1e305 to -1e305 in 1 ms the derivative overflows, unless the Pid was reset in between.
    rows = _cycles(chain, 'ref=0:1e305', 'state=0:0', 'cycle',
                   'deactivate', 'chained', 'activate', 'ref=0:-1e305', 'cycle')
    assert [row[1] for row in rows] == [[1, 0], [2, 0]]
    # If an old reference cannot be cleared, the controller does not become active.
    output = _run(chain, _names_arg('override', ['a', 'b']), 'init', 'configure', 'busy_ref=1:1', 'activate',
                  'busy_ref=1:0', 'activate')
    assert output.split() == ['configure=1', 'activate=0', 'activate=1']


PID_STUB = r'''
#include <control_toolbox/pid.hpp>
int main(int argc, char **)
{
  control_toolbox::AntiWindupStrategy strategy;
  if (argc > 1) strategy.type = control_toolbox::AntiWindupStrategy::NONE;
  control_toolbox::Pid pid(2.0, 0.0, 0.0, 10.0, -10.0, strategy);
  const rclcpp::Duration ms(1000000);
  try {
    (void)pid.compute_command(1.0, ms);
  } catch (const std::runtime_error &) {
    return 7;
  }
  std::printf("%g", pid.compute_command(1.0, ms));
  std::printf(" %g", pid.compute_command(3.0, rclcpp::Duration(0)));
  try {
    (void)pid.compute_command(3.0, rclcpp::Duration(-1));
  } catch (const std::invalid_argument &) {
    std::printf(" throws");
  }
  const double overflow = std::numeric_limits<double>::infinity();
  std::printf(" %d", std::isnan(pid.compute_command(overflow, ms)));
  std::printf(" %d", std::isnan(pid.compute_command(1.0, rclcpp::Duration(0))));
  std::printf(" %d", std::isnan(pid.compute_command(1e306, ms)));
  pid.reset();
  std::printf(" %g", pid.compute_command(1.0, rclcpp::Duration(0)));
  std::printf(" %g\n", pid.compute_command(-1.0, ms));
  return 0;
}
'''


@needs_compiler
@pytest.mark.parametrize('major, default', [(4, 7), (6, 0)])
def test_pid_stub_follows_control_toolbox(tmp_path, major, default):
    """Control for the stub, without which the runs above prove nothing.

    A default AntiWindupStrategy is UNDEFINED in control_toolbox 4.11.1 (pid.hpp L83-84) and
    compute_command then throws (pid.cpp L362-366); 6.6.0 defaults to NONE (pid.hpp L73-74).
    dt 0 repeats the last command, dt < 0 throws, a non-finite error or derivative gives NaN
    (pid.cpp 4.11.1 L271-295, 5.11.1 L186-210, 6.6.0 L182-206); reset() clears the history.
    """
    result, binary = _compile(tmp_path, PID_STUB, 'pid_stub', major=major)
    assert result.returncode == 0, result.stderr[-3000:]
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
    assert run.returncode == default, run.stdout + run.stderr
    assert _run(binary, 'NONE').split() == ['2', '2', 'throws', '1', '1', '1', '0', '-2']


# --- Section 4: registration, and the connection between the two controllers ---

def _registration_problems(cpp, xml, cmake, params):
    """The names pluginlib needs must agree between the class, its macro, the XML, CMake and YAML."""
    code = strip_cpp(cpp)
    macro = PLUGIN_MACRO.search(code)
    if not macro:
        return ['no PLUGINLIB_EXPORT_CLASS']
    namespace, name = macro.group(1).rsplit('::', 1)
    library = ET.fromstring(xml)
    entry = library.find('class')
    export = re.search(r'pluginlib_export_plugin_description_file\(\s*(\w+)\s+\S+\.xml\s*\)', cmake)
    types = [v['type'] for v in params['controller_manager']['ros__parameters'].values() if isinstance(v, dict)]
    checks = {
        'class': re.search(r'namespace\s+%s\b.*\bclass\s+%s\b' % (namespace, name), code, re.S),
        'xml type': entry.get('type') == macro.group(1),
        'xml base': entry.get('base_class_type') == macro.group(2),
        'yaml type': types.count(entry.get('name')) == 1,
        'package of the base class': export and export.group(1) == macro.group(2).split('::')[0],
        'library': re.search(r'add_library\(\s*%s\b' % re.escape(library.get('path')), cmake),
    }
    return [name for name, ok in checks.items() if not ok]


def _registration():
    return [_fence_containing(CHAIN_MARKER).code, _chain_section('xml'), _chain_section('cmake'), _chain_yaml()]


def test_controller_registration_names_agree():
    """Names only; loading the plugin through pluginlib is not tested."""
    parts = _registration()
    assert not _registration_problems(*parts)
    cpp, xml, cmake, params = parts
    entry = ET.fromstring(xml).find('class')
    base = entry.get('base_class_type')
    wrong = {
        'xml type': (cpp, xml.replace(f'type="{entry.get("type")}"', 'type="other::Controller"'), cmake, params),
        'xml base': (cpp, xml.replace(base, 'controller_interface::ControllerInterface'), cmake, params),
        'yaml type': (cpp, xml.replace(f'name="{entry.get("name")}"', 'name="other/Name"'), cmake, params),
        'package of the base class': (cpp, xml, cmake.replace('file(controller_interface', 'file(hardware_interface'),
                                      params),
        'library': (cpp, xml, cmake.replace('add_library(', 'add_library(other_'), params),
        'class': (cpp.replace('namespace ', 'namespace other_'), xml, cmake, params),
    }
    for problem, changed in wrong.items():
        assert _registration_problems(*changed) == [problem]
    assert _registration_problems('// ' + cpp.replace('\n', '\n// '), *parts[1:]) == ['no PLUGINLIB_EXPORT_CLASS']
    # Renaming the class everywhere is a harmless edit.
    old = entry.get('type').rsplit('::', 1)[1]
    assert not _registration_problems(cpp.replace(old, 'InnerLoop'), xml.replace(old, 'InnerLoop'), cmake,
                                      yaml.safe_load(yaml.safe_dump(params).replace(old, 'InnerLoop')))


def _link_problems(binary, data):
    """What this example's JTC claims against what its PID exports.

    JTC claims <command joint>/<interface type> and pairs equal-sized lists by index
    (joint_trajectory_controller.cpp 4.43.1 L200-218 and L894-899, 5.19.0 L891-896, 6.11.1
    L850-855). A JTC may also command a subset of its joints; this example does not.
    """
    pid, pid_params, _, jtc_params = _pid_and_jtc(data)
    exported = _exported(binary, pid, pid_params['joints'])['reference']
    claimed = [f'{joint}/{kind}' for joint in jtc_params.get('command_joints') or jtc_params['joints']
               for kind in jtc_params['command_interfaces']]
    problems = [] if exported and claimed == exported else [f'claims {claimed}, exported {exported}']
    if jtc_params['joints'] != pid_params['joints']:
        problems.append(f"state joints {jtc_params['joints']}, PID joints {pid_params['joints']}")
    return problems


def _with(params, **changes):
    params.update(changes)


@needs_compiler
def test_jtc_claims_exactly_the_exported_references(chain):
    assert _link_problems(chain, _chain_yaml()) == []


@needs_compiler
@pytest.mark.parametrize('edit', [
    lambda pid, jtc: _with(jtc, command_joints=jtc['command_joints'][::-1]),
    lambda pid, jtc: _with(jtc, command_joints=jtc['command_joints'][:-1] + [jtc['command_joints'][-1] + '_x']),
    lambda pid, jtc: _with(jtc, command_joints=jtc['joints']),
    lambda pid, jtc: _with(jtc, command_joints=[]),
    lambda pid, jtc: _with(jtc, command_joints=['other_' + joint for joint in jtc['command_joints']]),
    lambda pid, jtc: _with(jtc, command_joints=jtc['command_joints'][:1] * 2),
    lambda pid, jtc: _with(jtc, command_joints=jtc['command_joints'][:1]),
    lambda pid, jtc: _with(jtc, command_interfaces=['effort']),
    lambda pid, jtc: _with(jtc, joints=jtc['joints'][::-1]),
    lambda pid, jtc: _with(pid, joints=pid['joints'][::-1]),
    lambda pid, jtc: _with(pid, joints=pid['joints'][:1] * 2),
], ids=['reversed', 'unknown joint', 'no prefix', 'no command joints', 'other controller', 'repeated', 'fewer',
        'interface type', 'state joints reversed', 'PID joints reversed', 'PID joints repeated'])
def test_wrong_jtc_connection_is_found(chain, edit):
    data = _chain_yaml()
    _, pid_params, _, jtc_params = _pid_and_jtc(data)
    edit(pid_params, jtc_params)
    assert _link_problems(chain, data)


@needs_compiler
def test_renamed_or_added_joints_keep_the_connection(chain):
    text = _chain_section('yaml')
    pid, params, _, _ = _pid_and_jtc(_chain_yaml())
    first, last = params['joints'][0], params['joints'][-1]
    for renamed in (text.replace(pid, 'inner_loop'), text.replace(first, 'shoulder')):
        assert renamed != text and not _link_problems(chain, yaml.safe_load(renamed))
    data = _chain_yaml()
    pid, pid_params, _, jtc_params = _pid_and_jtc(data)
    for joints in (['a', 'b', 'c'], ['only'], [last, first]):
        pid_params['joints'] = jtc_params['joints'] = joints
        jtc_params['command_joints'] = [f'{pid}/{joint}' for joint in joints]
        assert not _link_problems(chain, data)
    data['renamed'] = data.pop(pid)
    with pytest.raises(AssertionError, match='no parameters of its own'):
        _link_problems(chain, data)


def _jtc_sections(data):
    types = data['controller_manager']['ros__parameters']
    names = [n for n, v in types.items() if isinstance(v, dict) and v.get('type') == JTC]
    return [data[n]['ros__parameters'] for n in names if n in data]


# gains.<joint> of JTC 4.43.1 (parameters.yaml L154-228): doubles, except antiwindup_strategy.
JTC_GAINS_4_43_1 = dict.fromkeys(
    ['p', 'i', 'd', 'i_clamp', 'i_clamp_max', 'i_clamp_min', 'ff_velocity_scale', 'u_clamp_max', 'u_clamp_min',
     'tracking_time_constant', 'error_deadband'], float) | {'antiwindup_strategy': str}


def _gain_problems(params):
    """Problems in the gains of a velocity-only JTC, whose output is ff_velocity_scale * v + PID.

    YAML `1` is an integer, and rclcpp refuses it for a parameter declared as double.
    """
    gains = params.get('gains')
    if not isinstance(gains, dict) or set(gains) != set(params['joints']):
        return [f'gains must list {params["joints"]}']
    problems = []
    for joint, gain in gains.items():
        if not isinstance(gain, dict):
            problems.append(f'{joint}: no gains')
            continue
        bad = {key: value for key, value in gain.items() if type(value) is not JTC_GAINS_4_43_1.get(key)
               or type(value) is float and not math.isfinite(value)}
        if bad:
            problems.append(f'{joint}: unknown key, wrong type or not finite: {bad}')
            continue
        # Upstream allows a negative gain. Here a trajectory velocity must come out with its sign.
        drive = [gain.get(key, 0.0) for key in ('ff_velocity_scale', 'p')]
        if min(drive) < 0.0 or max(drive) == 0.0:
            problems.append(f'{joint}: the output is zero or reversed')
    return problems


def test_velocity_only_jtc_has_feedforward():
    """ros2_controllers JTC: velocity-only commands use the PID path and ff_velocity_scale
    defaults to 0 (2.54.1 L135, 4.43.1 L188, 5.19.0 L167, 6.11.1 L184)."""
    sections = _jtc_sections(_chain_yaml())
    assert sections
    for params in sections:
        assert set(params['command_interfaces']) <= {'position', 'velocity', 'acceleration', 'effort'}, (
            'command_interfaces lists interface types (4.43.1 parameters.yaml L25-36)')
        if params['command_interfaces'] == ['velocity']:
            assert _gain_problems(params) == []


@pytest.mark.parametrize('gain, ok', [
    ('{p: 0.0, ff_velocity_scale: 0.9}', True), ('{p: 2.5}', True), ('{ff_velocity_scale: 1.0, d: 0.1}', True),
    ('{p: 0.0, ff_velocity_scale: 1.0, antiwindup_strategy: none}', True),
    ('{ff_velocity_scale: .nan}', False), ('{ff_velocity_scale: .inf}', False), ('{ff_velocity_scale: -.inf}', False),
    ('{ff_velocity_scale: "0.0"}', False), ('{ff_velocity_scale: true}', False), ('{ff_velocity_scale: null}', False),
    ('{ff_velocity_scale: 1}', False), ('{ff_velocity_scale: -1.0}', False), ('{ff_velocity_scale: 0.0}', False),
    ('{ff_velocity_scale: 1.0, p: .nan}', False), ('{ff_velocity_scale: 1.0, ff_scale: 1.0}', False),
    ('{}', False), ('null', False), ('1.0', False),
])
def test_jtc_gain_values(gain, ok):
    params = _pid_and_jtc(_chain_yaml())[3]
    last = params['joints'][-1]
    params['gains'][last] = yaml.safe_load(gain)
    params['gains'] = dict(reversed(params['gains'].items()))  # the order of the keys has no meaning
    problems = _gain_problems(params)
    assert not problems if ok else len(problems) == 1 and last in problems[0]
    del params['gains'][last]
    assert _gain_problems(params)


# JTC 4.43.1 parameters.yaml top-level keys (L2-L228) — the Jazzy reference set.
JTC_KEYS_4_43_1 = {
    'joints', 'command_joints', 'command_interfaces', 'state_interfaces', 'speed_scaling',
    'allow_partial_joints_goal', 'open_loop_control', 'interpolate_from_desired_state',
    'allow_integration_in_goal_trajectories', 'set_last_command_interface_value_as_state_on_activation',
    'action_monitor_rate', 'interpolation_method', 'allow_nonzero_velocity_at_trajectory_end',
    'cmd_timeout', 'action_execution_timeout', 'gains', 'constraints',
}


def test_jtc_yaml_keys_exist():
    checked = 0
    for fence in fences('yaml', files=[DOC]):
        if 'JointTrajectoryController' not in fence.code:
            continue
        for params in _jtc_sections(yaml.safe_load(fence.code)):
            checked += 1
            unknown = set(params) - JTC_KEYS_4_43_1
            assert not unknown, f'{fence.where}: not JTC 4.43.1 parameters: {sorted(unknown)}'
    assert checked >= 2


# constraints.goal_time that waits without limit, per ros2_controllers release: the goal time is checked
# if it is not 0 (2.54.1 L277, 4.43.1 L394, 5.19.0 L400), or if it is finite, and a negative parameter is
# infinity (6.11.1 L432, tolerances.hpp L103). Before 6.11.1 a negative parameter is not accepted.
UNLIMITED_GOAL_TIME = {'2.54.1': {'zero'}, '4.43.1': {'zero'}, '5.19.0': {'zero'}, '6.11.1': {'negative'}}
UNLIMITED = re.compile(r'without (?:a )?limit|unlimited|indefinite|infinite|forever', re.I)


def _goal_time_problems(text, directory):
    """An example whose goal_time means the same in every release, and the special values of each release."""
    (directory / DOC).write_text(text, encoding='utf-8')
    # The chaining example shows no constraints at all; one that shows them must set the goal time.
    limits = [params['constraints'] or {} for fence in fences('yaml', files=[DOC], references=directory)
              if 'JointTrajectoryController' in fence.code
              for params in _jtc_sections(yaml.safe_load(fence.code)) if 'constraints' in params]
    problems = [] if limits else ['no example']
    for value in (limit.get('goal_time') for limit in limits):
        # A missing key means the default of the release; rclcpp refuses an integer for a double parameter.
        if type(value) is not float or not 0 < value < float('inf'):
            problems.append(f'example {value}')
    rows = [[cell.strip() for cell in line.strip('| ').split('|')] for line in text.splitlines()
            if line.startswith('|')]
    start = next((index for index, row in enumerate(rows) if 'goal_time' in row[0]), None)
    if start is None:
        return problems + ['no table']
    for version, unlimited in UNLIMITED_GOAL_TIME.items():
        column = next((index for index, cell in enumerate(rows[start]) if version in cell), None)
        for name, first in (('zero', r'`?0(?:\.0)?`?$|zero'), ('negative', r'`?-|negative')):
            cells = [row[column] for row in rows[start + 2:start + 5] if column and re.match(first, row[0], re.I)]
            if len(cells) != 1 or bool(UNLIMITED.search(cells[0])) != (name in unlimited):
                problems.append(f'{version} {name}')
    return problems


GOAL_TIME_SAMPLE = """```yaml
controller_manager:
  ros__parameters:
    arm: {type: joint_trajectory_controller/JointTrajectoryController}
arm:
  ros__parameters:
    constraints: {goal_time: 1.0}
```
| `goal_time` | 2.54.1, 4.43.1, 5.19.0 | 6.11.1 |
|---|---|---|
| `0.0` | waits without limit | no extra time |
| negative | rejected | waits without limit |
"""


def test_goal_time_says_what_it_means_in_each_release(tmp_path):
    assert _goal_time_problems('\n'.join(_doc_lines()), tmp_path) == []


@pytest.mark.parametrize('old, new, problems', [
    ('goal_time: 1.0', 'goal_time: 0.25', []),
    ('| negative | rejected | waits without limit |', '| `-1.0` | not accepted | waits indefinitely |', []),
    ('goal_time: 1.0', 'goal_time: 0.0', ['example 0.0']),
    ('goal_time: 1.0', 'goal_time: -1.0', ['example -1.0']),
    ('goal_time: 1.0', 'goal_time: .inf', ['example inf']),
    ('goal_time: 1.0', 'goal_time: 1', ['example 1']),
    ('goal_time: 1.0', 'goal_time: true', ['example True']),
    ('goal_time: 1.0', 'goal_tme: 1.0', ['example None']),
    ('{goal_time: 1.0}', '', ['example None']),
    ('constraints:', 'constraint:', ['no example']),
    ('no extra time', 'waits without limit', ['6.11.1 zero']),
    ('rejected', 'waits forever', ['2.54.1 negative', '4.43.1 negative', '5.19.0 negative']),
    ('5.19.0 | 6.11.1', '6.11.1 | 5.19.0', ['5.19.0 zero', '5.19.0 negative', '6.11.1 zero', '6.11.1 negative']),
    (', 5.19.0', '', ['5.19.0 zero', '5.19.0 negative']),
    ('| `goal_time` |', '| value |', ['no table']),
])
def test_goal_time_check_tells_right_from_wrong(tmp_path, old, new, problems):
    assert old in GOAL_TIME_SAMPLE
    assert _goal_time_problems(GOAL_TIME_SAMPLE.replace(old, new), tmp_path) == problems


# --- R05: first distro that released each controller (rosdistro distribution.yaml) ---

# ros2_controllers packages per distro, from rosdistro {humble,jazzy,kilted}/distribution.yaml
# (ros2_controllers 2.54.1-1, 4.43.1-1, 5.19.0-1).
RELEASED = {
    'humble': {'ackermann_steering_controller', 'bicycle_steering_controller', 'gripper_controllers',
               'mecanum_drive_controller', 'tricycle_steering_controller'},
    'jazzy': {'ackermann_steering_controller', 'bicycle_steering_controller', 'gripper_controllers',
              'mecanum_drive_controller', 'parallel_gripper_controller', 'tricycle_steering_controller'},
    'kilted': {'ackermann_steering_controller', 'bicycle_steering_controller', 'mecanum_drive_controller',
               'parallel_gripper_controller', 'tricycle_steering_controller'},
}
ORDER = ['humble', 'jazzy', 'kilted']
CLAIM = re.compile(r'\((?:released since )?(Humble|Jazzy|Kilted)\b')


def test_controller_availability_matches_rosdistro():
    rows = [ln for ln in _doc_lines() if ln.startswith('| `') and '_controller` |' in ln]
    checked = 0
    for row in rows:
        name = row.split('`')[1]
        package = 'parallel_gripper_controller' if name == 'parallel_gripper_action_controller' else name
        first = next((d for d in ORDER if package in RELEASED[d]), None)
        claim = CLAIM.search(row)
        if first is None or claim is None:
            continue
        claimed = claim.group(1).lower()
        checked += 1
        assert claimed == first, f'{name}: doc says {claimed}, rosdistro first releases it in {first}'
    assert checked >= 5


# --- Distro versions and limiter defaults, parsed from the doc's claims ---

# controller_manager_parameters.yaml L12-14 (docs/sources.json
# ros2-control-cm-limits-default-{jazzy,kilted,lyrical,rolling}); Humble 2.54.4 has no
# hardware-layer limiter.
ENFORCE_DEFAULT = {'4.50.0': False, '5.21.0': True, '6.14.0': True, '6.15.0': True}
DISTRO_RELEASE = {'Humble': '2.54.4', 'Jazzy': '4.50.0', 'Kilted': '5.21.0', 'Lyrical': '6.14.0', 'Rolling': '6.15.0'}
DISTRO = '|'.join(DISTRO_RELEASE)
# ros2_control rows of the comparison table, and the distros whose cell says "Not available":
# only 2.54.4 has neither a limiter nor scheduling_policy (component_parser.cpp 4.50.0 L83, L756-759).
NOT_AVAILABLE = {'joint limiter': {'Humble'}, 'scheduling_policy': {'Humble'}}


def version_findings(text):
    """`Distro x.y.z` where x.y.z is the release of other distros only; an unknown version is history."""
    released = {distro: {release} | {versions[distro.lower()] for versions in ROSDISTRO_RELEASES.values()}
                for distro, release in DISTRO_RELEASE.items()}
    known = set().union(*released.values())
    pairs = re.findall(rf'\b((?:{DISTRO})(?:/(?:{DISTRO}))*)\s+\(?(\d+\.\d+\.\d+)\b', text)
    return [f'{distro} {version}' for distros, version in pairs for distro in distros.split('/')
            if version in known and version not in released[distro]]


def _reference_claims():
    """The document and the claims registered for it."""
    import json
    sources = json.loads((ROOT / 'docs' / 'sources.json').read_text(encoding='utf-8'))['sources']
    claims = [claim for entry in sources if f'references/{DOC}' in entry['covers'] for claim in entry['claims']]
    return '\n'.join(_doc_lines() + claims)


def test_distro_versions_are_paired_correctly():
    text = _reference_claims()
    assert version_findings(text) == []
    assert set(re.findall(rf'\b({DISTRO}) \(?\d+\.\d+\.\d+', text)) == set(DISTRO_RELEASE)


@pytest.mark.parametrize('text, wrong', [
    ('Lyrical 6.14.0 and Rolling (6.15.0)', []),
    ('Rolling\n6.15.0, control_toolbox 6.6.0; Lyrical 6.6.0', []),
    ('Jazzy 4.42.0 added it', []),
    ('Lyrical/Rolling 6.14.0', ['Rolling 6.14.0']),
    ('Lyrical (6.15.0) and Rolling (6.14.0)', ['Lyrical 6.15.0', 'Rolling 6.14.0']),
])
def test_distro_version_controls(text, wrong):
    assert version_findings(text) == wrong


def _sentences(text):
    return re.split(r'(?<=[.;])\s+', text)


def _defaults(text, distros=()):
    """[(distro, value)] of one sentence or cell: "`true` on Kilted and Rolling" or "Jazzy: `false`".

    A distro takes the value in front of it, or the next one if the text starts with a distro.
    A cell that names no distro speaks for all *distros* of its column.
    """
    tokens = re.findall(rf'\b(?:{DISTRO})\b|\b(?:true|false)\b', text)
    values = [token for token in tokens if token in ('true', 'false')]
    if not values:
        return []
    if values == tokens:
        return [(distro, value == 'true') for distro in distros for value in values]
    claims, value = [], None
    for token in tokens if tokens[0] in values else reversed(tokens):
        if token in ('true', 'false'):
            value = token == 'true'
        elif value is not None:
            claims.append((token, value))
    return claims


def limiter_findings(claims):
    limited = [distro for distro, release in DISTRO_RELEASE.items() if release in ENFORCE_DEFAULT]
    return ([f'{distro}: doc says {value}' for distro, value in claims
             if ENFORCE_DEFAULT.get(DISTRO_RELEASE[distro]) is not value]
            + [f'{distro}: no default stated' for distro in limited if distro not in dict(claims)])


def limiter_prose_claims(text):
    blocks = [block for block in paragraphs(text) if 'enforce_command_limits' in block and not block.startswith('|')]
    return [claim for block in blocks for sentence in _sentences(block) for claim in _defaults(sentence)]


def comparison_table(text):
    """{first cell: {distro: cell}} of the ros2_control comparison table."""
    lines = sections(text)['ros2_control-api-distro-comparison'].splitlines()
    rows = [[cell.strip() for cell in line.strip().strip('|').split('|')] for line in lines if line.startswith('|')]
    header = next(row for row in rows if row[0] == 'Feature')
    return {row[0]: {distro: cell for title, cell in zip(header[1:], row[1:]) for distro in re.findall(DISTRO, title)}
            for row in rows if len(row) == len(header)}


def table_findings(text):
    findings = []
    table = comparison_table(text)
    for name, absent in NOT_AVAILABLE.items():
        cells = next((cells for feature, cells in table.items() if name in feature), {})
        findings += [f'{name}, {distro}' for distro in DISTRO_RELEASE
                     if ('not available' in cells.get(distro, '').lower()) is not (distro in absent)]
        if name == 'joint limiter':
            claims = {claim for distro, cell in cells.items() for part in _sentences(cell)
                      for claim in _defaults(part, [distro])}
            findings += limiter_findings(sorted(claims))
    return findings


def test_limiter_defaults_match_controller_manager_sources():
    assert limiter_findings(limiter_prose_claims('\n'.join(_doc_lines()))) == []


def test_comparison_table_matches_the_sources():
    assert table_findings('\n'.join(_doc_lines())) == []


DEFAULTS = ('`enforce_command_limits` is `false` on Jazzy (4.50.0) and `true` on Kilted (5.21.0),\n'
            'Lyrical (6.14.0) and Rolling (6.15.0).')


@pytest.mark.parametrize('text, expect_clean', [
    (DEFAULTS, True),
    ('On Rolling, Lyrical and Kilted `enforce_command_limits` is\n`true`. '
     'On Jazzy `enforce_command_limits` is `false`.', True),
    ('`enforce_command_limits` turns it on. ' + DEFAULTS.replace('`enforce_command_limits`', 'The default'), True),
    (DEFAULTS.replace(' and Rolling (6.15.0)', ''), False),
    (DEFAULTS.replace('and Rolling (6.15.0)', 'and `false` on Rolling (6.15.0)'), False),
    ('`enforce_command_limits`: `true` on Jazzy (4.50.0), Kilted (5.21.0), Lyrical (6.14.0) and Rolling (6.15.0).',
     False),
    ('`enforce_command_limits`: `false` on Jazzy (4.50.0) and Kilted (5.21.0); `true` on 6.15.0.', False),
    (DEFAULTS.replace('on Jazzy', 'on Humble (2.54.4) and Jazzy'), False),
    ('The limiter clips every command from Jazzy 4.28 on.', False),
])
def test_limiter_default_controls(text, expect_clean):
    assert (limiter_findings(limiter_prose_claims(text)) == []) is expect_clean


TABLE = """### ros2_control API: distro comparison

| Feature | Humble (2.x) | Jazzy (4.x), Kilted (5.x) | Lyrical, Rolling (6.x) |
|---|---|---|---|
| Async (`scheduling_policy`) | Not available | `synchronized`, `detached` | The same |
| Hardware joint limiters | Not available | Jazzy 4.28+. Default: `false` on Jazzy, `true` on Kilted | Default: `true` |
"""


@pytest.mark.parametrize('old, new, expect_clean', [
    ('', '', True),
    ('`false` on Jazzy, `true` on Kilted', 'Kilted: `true`, Jazzy: `false`', True),
    ('| Default: `true` |', '| `true` on both |', True),
    ('`true` on Kilted', '`false` on Kilted', False),
    ('| Default: `true` |', '| Default: `false` |', False),
    ('| Default: `true` |', '| Available |', False),
    ('`synchronized`, `detached`', 'Not available', False),
    ('| Not available | `synchronized`', '| `synchronized` | `synchronized`', False),
])
def test_comparison_table_controls(old, new, expect_clean):
    assert old in TABLE
    assert (table_findings(TABLE.replace(old, new, 1)) == []) is expect_clean


# Copy constructor, move constructor, both assignments: std::is_*_constructible_v and
# std::is_*_assignable_v compiled with the headers of 4.50.0, 5.21.0, 6.14.0 and 6.15.0.
HANDLE_OPERATIONS = {
    'Handle': ('Yes', 'Yes', 'Yes'), 'StateInterface': ('Yes', 'Yes', 'No'), 'CommandInterface': ('No', 'Yes', 'No'),
    'LoanedStateInterface': ('No', 'Yes', 'No'), 'LoanedCommandInterface': ('No', 'Yes', 'No'),
}


def handle_operations(text):
    rows = re.findall(r'^\| `(\w+)` \| (Yes|No) \| (Yes|No) \| (Yes|No) \|$', text, re.M)
    return {name: tuple(operations) for name, *operations in rows}


def test_handle_table_matches_the_headers():
    text = '\n'.join(_doc_lines())
    assert handle_operations(text) == HANDLE_OPERATIONS
    row = '| `CommandInterface` | No | Yes |'
    assert row in text
    assert handle_operations(text.replace(row, '| `CommandInterface` | Yes | Yes |')) != HANDLE_OPERATIONS


# --- replacing the old gripper controller: what the new one needs ---

NEGATED = r"\b(?:not|no|cannot|never|without|insufficient|fails?)\b|n't\b"


def gripper_findings(text):
    """parallel_gripper_action_controller_impl.hpp 4.43.1, 5.19.0 and 6.11.1 always claims
    <joint>/position (4.43.1 L422-435); the effort interface is an addition to it."""
    sentences = [sentence for block in paragraphs(text) for sentence in _sentences(block)]
    needs = [s for s in sentences if re.search(r'\b(?:requires?|required|needs?|must)\b', s)
             and re.search(r'\bposition\b', s) and 'command interface' in s and not re.search(NEGATED, s)]
    effort = [s for s in sentences
              if re.search(r'\beffort(?:[- ]only| (?:control )?modes?)\b|\bonly (?:an? |the )?`?effort\b', s, re.I)]
    return ([] if needs else ['the position command interface is not required']) + (
        [s for s in effort if not re.search(NEGATED, s)] if effort else ['effort-only hardware is not mentioned'])


def test_gripper_migration_states_the_position_command():
    found = [body for title, body in parts('\n'.join(_doc_lines()), 4) if title and 'gripper' in title]
    assert len(found) == 1
    assert gripper_findings(found[0]) == []


GRIPPER = ('The controller requires a position command interface. Maximum velocity and effort are optional.\n\n'
           'If the hardware has only an effort command interface, a new type is not enough.')


@pytest.mark.parametrize('text, expect_clean', [
    (GRIPPER, True),
    ('- Effort-only hardware cannot use it\n- A `<joint>/position` command interface is\n  required', True),
    (GRIPPER.replace('requires', 'can use'), False),
    (GRIPPER.replace('is not enough', 'is enough'), False),
    (GRIPPER.split('\n')[0], False),
    (GRIPPER + ' It supports both position and effort control modes.', False),
])
def test_gripper_migration_controls(text, expect_clean):
    assert (gripper_findings(text) == []) is expect_clean


# --- the export overrides and the double* handle constructor removed in 6.12 ---

def test_the_removal_in_6_12_applies_to_every_distro_past_it():
    """Lyrical and Rolling release a later version (DISTRO_RELEASE), so neither still has to reach 6.12."""
    lines = [line for line in _doc_lines() if re.search(r'\bros2_control 6\.12\b', line)]
    assert len(lines) == 2, lines
    past = [d for d, release in DISTRO_RELEASE.items() if tuple(map(int, release.split('.'))) >= (6, 12)]
    for line in lines:
        assert all(distro in line for distro in past), line
        assert not re.search(r'\b(once|until|when)\b[^).]*\b6\.12\b', line), line
