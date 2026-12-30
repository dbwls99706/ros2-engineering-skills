"""Executable checks of the ros2_control examples in references/hardware-interface.md.

The System interface example (section 2), the transient-read example that replaces
its read() (section 10) and the chaining controller (section 4) are compiled
against tests/fixtures/hwi_stub, which carries only signatures transplanted from
ros2_control 4.50.0 (Jazzy) and 6.14.0 (Lyrical/Rolling), and driven through the
lifecycle gates of hardware_component.cpp 4.50.0 and system.cpp 2.54.4 (Humble).
A fake device counts opens, closes, sends and accesses to a closed port.
Upstream lines are cited in the stub headers and in docs/sources.json.

Without g++/clang++ the compiler tests are skipped; a skip is not a pass.
"""

import re
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest
import yaml

from tests.doc_fences import ROOT, brace_body, fences, strip_cpp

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
    code = system_example()
    start, end = _method_span(code, r'hardware_interface::return_type\s+read\s*\(')
    return code[:start] + section10_read() + code[end:]


HARNESS = r'''
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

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
// also runs in INACTIVE).
struct Gate
{
  my_robot_driver::MyRobotHardware & hw;
  bool humble;
  uint8_t state = State::PRIMARY_STATE_UNCONFIGURED;

  rclcpp_lifecycle::State current() const { return rclcpp_lifecycle::State(state); }

  void error()
  {
    const bool call = humble ? state != State::PRIMARY_STATE_UNKNOWN
                             : (state != State::PRIMARY_STATE_UNKNOWN &&
                                state != State::PRIMARY_STATE_UNCONFIGURED);
    if (call) {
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
    if (result == return_type::ERROR) error();
    return result;
  }
  return_type write()
  {
    const bool runs = humble ? (state == State::PRIMARY_STATE_INACTIVE || state == State::PRIMARY_STATE_ACTIVE)
                             : state == State::PRIMARY_STATE_ACTIVE;
    if (!runs) return return_type::OK;
    const return_type result = hw.write(rclcpp::Time(), rclcpp::Duration(10000000));
    if (result == return_type::ERROR) error();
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

static void set_command(my_robot_driver::MyRobotHardware & hw, const std::string & name, double value)
{
  (void)hw.get_command_interface_handle(name)->set_value(value, true);
}

int main(int argc, char ** argv)
{
  const std::string scenario = argc > 1 ? argv[1] : "";
  const int joints = argc > 2 ? std::atoi(argv[2]) : 3;
  hwi_stub::reverse_insertion() = argc > 3 && std::strcmp(argv[3], "reverse") == 0;
  auto & fake = hwi_stub::device();
  for (int i = 0; i < joints; ++i) fake.positions.push_back(0.5 + i);

  my_robot_driver::MyRobotHardware hw;
  hardware_interface::HardwareComponentInterfaceParams params;
  params.hardware_info = robot(joints);
  // The framework calls on_init through the base class, as the resource manager does.
  hardware_interface::SystemInterface & base = hw;
  if (base.on_init(params) != CallbackReturn::SUCCESS) {
    std::printf("init failed\n");
    return 3;
  }
  Gate gate{hw, scenario.rfind("humble", 0) == 0};

  if (scenario == "order") {
    // No INACTIVE read here: this scenario isolates command order from the lifecycle checks.
    gate.configure();
    gate.activate();
    for (int i = 0; i < joints; ++i) set_command(hw, "joint_" + std::to_string(i + 1) + "/position", 10.0 + i);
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


def _compile(tmp_path, code, name, major=4, syntax_only=False, warnings=('-Wno-deprecated-declarations',)):
    """Compile against the stub; warnings selects how strict ('-Werror', '-Werror=deprecated-declarations')."""
    src = tmp_path / f'{name}.cpp'
    src.write_text(code, encoding='utf-8')
    out = tmp_path / name
    cmd = [COMPILER, '-std=c++17', '-Wall', '-Wextra', f'-DHWI_STUB_ROS2_CONTROL={major}',
           '-I', str(STUB), '-include', 'my_robot_driver/serial_protocol.hpp', str(src)]
    cmd += list(warnings)
    cmd += ['-fsyntax-only'] if syntax_only else ['-o', str(out)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    return result, out


def _build_harness(tmp_path_factory, code, name):
    tmp = tmp_path_factory.mktemp(name)
    result, binary = _compile(tmp, code + HARNESS, name)
    assert result.returncode == 0, f'{name} does not compile against the 4.50.0 stub:\n{result.stderr[-3000:]}'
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
def system_binary(tmp_path_factory):
    if COMPILER is None:
        pytest.skip('no C++ compiler')
    return _build_harness(tmp_path_factory, system_example(), 'system')


@pytest.fixture(scope='module')
def stale_binary(tmp_path_factory):
    if COMPILER is None:
        pytest.skip('no C++ compiler')
    return _build_harness(tmp_path_factory, system_with_section10_read(), 'system_stale')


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
    """N from the section 10 snippet: a static constexpr int compared with the failure counter."""
    code = strip_cpp(section10_read())
    for name, value in re.findall(r'static\s+constexpr\s+int\s+(\w+)\s*=\s*(\d+)\s*;', code):
        if re.search(r'consecutive_read_failures_\s*<=\s*' + re.escape(name) + r'\b', code):
            return int(value)
    return None


def test_section10_declares_its_tolerance():
    assert _declared_tolerance() is not None, (
        'the transient-failure tolerance must be a constant declared in the snippet')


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


# --- Section 6: the GPIO on_init override exists in every supported API generation ---

GPIO_HARNESS = r'''
#include <cstdio>
#include <hardware_interface/system_interface.hpp>

class GpioHardware : public hardware_interface::SystemInterface
{
public:
@FENCE@
  hardware_interface::return_type read(const rclcpp::Time &, const rclcpp::Duration &) override
  {
    return hardware_interface::return_type::OK;
  }
  hardware_interface::return_type write(const rclcpp::Time &, const rclcpp::Duration &) override
  {
    return hardware_interface::return_type::OK;
  }
};

int main()
{
  hardware_interface::HardwareComponentInterfaceParams params;
  hardware_interface::ComponentInfo gpio;
  gpio.name = "digital_io";
  gpio.command_interfaces.resize(2);
  gpio.state_interfaces.resize(2);
  params.hardware_info.gpios.push_back(gpio);
  GpioHardware hw;
  // The framework calls on_init through the base class, as the resource manager does.
  hardware_interface::SystemInterface & base = hw;
  if (base.on_init(params) != hardware_interface::CallbackReturn::SUCCESS) {
    return 3;
  }
  for (const auto & line : hwi_stub::log_lines()) {
    std::printf("%s\n", line.c_str());
  }
  return 0;
}
'''


@needs_compiler
@pytest.mark.parametrize('major, warnings', [(4, ('-Werror=deprecated-declarations',)), (6, ('-Werror',))])
def test_gpio_on_init_uses_the_params_overload(tmp_path, major, warnings):
    """on_init(const HardwareInfo &) is [[deprecated]] in 4.50.0 (L143-144) and gone in
    6.14.0, which has only on_init(const HardwareComponentInterfaceParams &) (L132-133).
    The base class fills info_, so the snippet sees the URDF <gpio> entries."""
    fence = _first_fence_after('## 6. GPIO interface', 'cpp').code
    result, binary = _compile(tmp_path, GPIO_HARNESS.replace('@FENCE@', fence), 'gpio', major=major,
                              warnings=warnings)
    assert result.returncode == 0, result.stderr[-3000:]
    output = _run(binary)
    assert 'GPIO: digital_io, cmd_ifs=2, state_ifs=2' in output, output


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


# --- R04: chaining example against the current controller API ---

@needs_compiler
@pytest.mark.parametrize('major', [4, 6])
def test_chaining_fence_api(tmp_path, major):
    code = _fence_containing(CHAIN_MARKER).code
    result, _ = _compile(tmp_path, code, 'chain', major=major, syntax_only=True, warnings=('-Werror',))
    assert result.returncode == 0, result.stderr[-3000:]


CHAIN_HARNESS = r'''
#include <cstdio>
int main()
{
  VelocityPidController controller;
  controller.stub_set_parameter("joints", {"joint_1", "joint_2"});
  if (controller.on_init() != controller_interface::CallbackReturn::SUCCESS) return 3;
  controller.stub_export_references();
  controller.stub_loan_interfaces();
  controller.stub_state(0).stub_set(0.0);
  controller.stub_state(1).stub_set(0.0);
  rclcpp::Time now;
  const rclcpp::Duration period(1000000);  // 1 ms
  controller.update_and_write_commands(now, period);
  std::printf("nan_writes=%d\n", controller.stub_command_writes());
  controller.stub_set_reference(0, 1.0);
  controller.update_and_write_commands(now, period);
  std::printf("finite_writes=%d effort0=%g\n", controller.stub_command_writes(), controller.stub_command(0));
  return 0;
}
'''


@needs_compiler
@pytest.mark.parametrize('major', [4, 6])
def test_nan_reference_writes_no_command(tmp_path, major):
    """Runs on the control_toolbox 4.11.1 (Jazzy) and 6.6.0 (Lyrical/Rolling) Pid stubs.

    The [4] case catches a default-constructed AntiWindupStrategy only because the stub
    models 4.11.1: the default type is UNDEFINED, Pid skips those gains and
    compute_command() throws (test_pid_stub_default_strategy_follows_control_toolbox
    pins that model). Against a stub without it, the case would pass either way.
    """
    code = _fence_containing(CHAIN_MARKER).code + CHAIN_HARNESS
    result, binary = _compile(tmp_path, code, 'chain_run', major=major)
    assert result.returncode == 0, result.stderr[-3000:]
    output = _run(binary)
    assert 'nan_writes=0' in output, output
    writes = re.search(r'finite_writes=(\d+) effort0=(\S+)', output)
    assert writes.group(1) == '1', 'control: a finite reference must produce a command'
    assert float(writes.group(2)) != 0.0


DECLARE = """    if (!get_node()->has_parameter("joints")) {
      get_node()->declare_parameter("joints", std::vector<std::string>());
    }
"""


@needs_compiler
@pytest.mark.parametrize('major', [4, 6])
@pytest.mark.parametrize('from_yaml', [True, False])
def test_controller_starts_with_and_without_joints_in_its_yaml(tmp_path, major, from_yaml):
    """The framework has already declared what the YAML file sets, and a second declaration throws."""
    main = CHAIN_HARNESS.split('  controller.stub_export_references')[0] + (
        '  std::printf("joints=%zu\\n", controller.state_interface_configuration().names.size());\n  return 0;\n}\n')
    if not from_yaml:
        main = re.sub(r'.*stub_set_parameter.*\n', '', main)
    code = _fence_containing(CHAIN_MARKER).code
    result, binary = _compile(tmp_path, code + main, 'chain_init', major=major, warnings=('-Werror',))
    assert result.returncode == 0, result.stderr[-3000:]
    assert _run(binary).strip() == f'joints={2 if from_yaml else 0}'

    # Control: without the question, the declaration throws exactly when the YAML file has the value.
    assert DECLARE in code
    unguarded = code.replace(DECLARE, DECLARE.splitlines(keepends=True)[1])
    result, binary = _compile(tmp_path, unguarded + main, 'chain_twice', major=major)
    assert result.returncode == 0, result.stderr[-3000:]
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
    assert (run.returncode != 0) is from_yaml, run.stdout + run.stderr


PID_DEFAULT_STRATEGY = r'''
#include <control_toolbox/pid.hpp>
int main()
{
  control_toolbox::Pid pid(2.0, 0.0, 0.0, 10.0, -10.0, control_toolbox::AntiWindupStrategy());
  try {
    (void)pid.compute_command(1.0, rclcpp::Duration(1000000));
  } catch (const std::runtime_error &) {
    return 7;
  }
  return 0;
}
'''


@needs_compiler
@pytest.mark.parametrize('major, expected', [(4, 7), (6, 0)])
def test_pid_stub_default_strategy_follows_control_toolbox(tmp_path, major, expected):
    """Control for the stub: a default AntiWindupStrategy is UNDEFINED in control_toolbox
    4.11.1 (pid.hpp L83-84) and compute_command then throws (pid.cpp L362-366); 6.6.0
    defaults to NONE (pid.hpp L73-74). Without this the chaining run above proves nothing."""
    result, binary = _compile(tmp_path, PID_DEFAULT_STRATEGY, 'pid_default', major=major)
    assert result.returncode == 0, result.stderr[-3000:]
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
    assert run.returncode == expected, run.stdout + run.stderr


def _chain_yaml():
    """The YAML fence that follows the chaining controller example."""
    chain_line = _fence_containing(CHAIN_MARKER).line
    found = [f for f in fences('yaml', files=[DOC]) if f.line > chain_line]
    assert found and 'JointTrajectoryController' in found[0].code
    return yaml.safe_load(found[0].code)


def _jtc_sections(data):
    types = data['controller_manager']['ros__parameters']
    names = [n for n, v in types.items() if isinstance(v, dict) and v.get('type') ==
             'joint_trajectory_controller/JointTrajectoryController']
    return [data[n]['ros__parameters'] for n in names if n in data]


def test_velocity_only_jtc_has_feedforward():
    """ros2_controllers JTC: velocity-only commands use the PID path and ff_velocity_scale
    defaults to 0 (2.54.1 L135, 4.43.1 L188, 5.19.0 L167, 6.11.1 L184)."""
    sections = _jtc_sections(_chain_yaml())
    assert sections
    for params in sections:
        assert set(params['command_interfaces']) <= {'position', 'velocity', 'acceleration', 'effort'}, (
            'command_interfaces lists interface types (4.43.1 parameters.yaml L25-36)')
        if params['command_interfaces'] == ['velocity']:
            gains = params.get('gains', {})
            for joint in params['joints']:
                gain = gains.get(joint, {})
                assert gain.get('ff_velocity_scale', 0.0) != 0.0 or gain.get('p', 0.0) != 0.0, joint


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


# --- R03 / F05: limiter defaults per release, parsed from the doc's claims ---

# controller_manager_parameters.yaml L12-14: 4.50.0 false, 5.21.0 true, 6.14.0 true
# (docs/sources.json ros2-control-cm-limits-default-{jazzy,kilted,rolling}); Humble
# 2.54.4 has no hardware-layer limiter. Lyrical and Rolling both release 6.14.0.
ENFORCE_DEFAULT = {'4.50.0': False, '5.21.0': True, '6.14.0': True}
DISTRO_RELEASE = {'Jazzy': '4.50.0', 'Kilted': '5.21.0', 'Lyrical': '6.14.0', 'Rolling': '6.14.0'}
TABLE_COLUMNS = ('Humble', 'Jazzy', 'Kilted')


def limiter_default_claims(text):
    """(release, value) for every release a sentence about enforce_command_limits names.

    A release named as `(x.y.z)` or a distro column takes the nearest preceding
    `true` / `false`, so "`true` on Kilted (5.21.0) and Lyrical/Rolling (6.14.0)"
    gives both releases true.
    """
    claims = []
    for sentence in re.split(r'(?<=[.;])\s+', ' '.join(text.split())):
        if 'enforce_command_limits' not in sentence:
            continue
        value = None
        for token in re.finditer(r'`(true|false)`|enforce_command_limits: (true|false)|\((\d+\.\d+\.\d+)\)',
                                 sentence):
            if token.group(1) or token.group(2):
                value = (token.group(1) or token.group(2)) == 'true'
            elif value is not None:
                claims.append((token.group(3), value))
    return claims


def limiter_table_claims(lines):
    """(release, value) from the Humble/Jazzy/Kilted comparison row of the limiter."""
    claims = []
    for line in lines:
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) != 4 or 'joint limiter' not in cells[0]:
            continue
        for distro, cell in zip(TABLE_COLUMNS, cells[1:]):
            match = re.search(r'enforce_command_limits: (true|false)', cell)
            if distro == 'Humble':
                claims.append(('humble', 'not available' in cell.lower()))
            elif match:
                claims.append((DISTRO_RELEASE[distro], match.group(1) == 'true'))
    return claims


def limiter_findings(text, lines):
    claims = limiter_default_claims(text) + limiter_table_claims(lines)
    findings = [f'{release}: doc says {value}' for release, value in claims
                if release in ENFORCE_DEFAULT and ENFORCE_DEFAULT[release] != value]
    findings += ['humble: limiter claimed' for release, value in claims if release == 'humble' and not value]
    named = {release for release, _ in claims}
    findings += [f'{release}: no default stated' for release in ENFORCE_DEFAULT if release not in named]
    return findings


def test_limiter_defaults_match_controller_manager_sources():
    lines = _doc_lines()
    assert limiter_findings('\n'.join(lines), lines) == []


@pytest.mark.parametrize('text, expect_clean', [
    ('`enforce_command_limits`: `false` on Jazzy (4.50.0), `true` on Kilted (5.21.0) '
     'and Lyrical/Rolling (6.14.0).', True),
    ('`enforce_command_limits`: `true` on Jazzy (4.50.0), Kilted (5.21.0) and Rolling (6.14.0).', False),
    ('`enforce_command_limits`: `false` on Jazzy (4.50.0) and Kilted (5.21.0); `true` on 6.14.0.', False),
    ('The limiter clips every command from Jazzy 4.28 on.', False),
])
def test_limiter_default_controls(text, expect_clean):
    assert (limiter_findings(text, []) == []) is expect_clean


# --- the export overrides and the double* handle constructor removed in 6.12 ---

def test_the_removal_in_6_12_applies_to_every_distro_past_it():
    """Lyrical and Rolling release 6.14.0 (DISTRO_RELEASE), so neither still has to reach 6.12."""
    lines = [line for line in _doc_lines() if re.search(r'\bros2_control 6\.12\b', line)]
    assert len(lines) == 2, lines
    past = [d for d, release in DISTRO_RELEASE.items() if tuple(map(int, release.split('.'))) >= (6, 12)]
    for line in lines:
        assert all(distro in line for distro in past), line
        assert not re.search(r'\b(once|until|when)\b[^).]*\b6\.12\b', line), line
