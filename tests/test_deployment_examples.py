"""The driver of references/deployment.md: its stop paths, its main() and what it tells systemd.

The C++ blocks are compiled as they are against the doubles in tests/fixtures/driver_stub and run
through lifecycle transitions with a device that can fail. No ROS, no service, no device.
Without g++/clang++ these tests are skipped; a skip is not a pass.
"""
import re
import shutil
import subprocess

import pytest

from tests.doc_fences import ROOT, fences

STUB = ROOT / 'tests' / 'fixtures' / 'driver_stub'
COMPILER = shutil.which('g++') or shutil.which('clang++')
needs_compiler = pytest.mark.skipif(COMPILER is None, reason='no C++ compiler')
NODE = 'include/my_robot_driver/driver_node.hpp'
BEAT = 'include/my_robot_driver/heartbeat.hpp'
MAIN = 'src/driver_main.cpp'

# Runs one scenario. In `main` the driver's own main() runs and the steps are taken one per spin.
HARNESS = r'''
#include <cstdlib>
#include <iostream>
#include <thread>
#include "my_robot_driver/driver_node.hpp"
#define main driver_main
#include "driver_main.cpp"
#undef main

static DriverNode * driver = nullptr;

static void step(const std::string & word)
{
  auto & device = driver_stub::device();
  if (word == "configure") {driver->configure();}
  if (word == "activate") {driver->activate();}
  if (word == "deactivate") {driver->deactivate();}
  if (word == "cleanup") {driver->cleanup();}
  if (word == "shutdown") {driver->shutdown();}
  if (word == "cycle") {driver->get_node_base_interface()->timer->callback();}
  if (word == "command") {driver->set_command(5.0);}
  if (word == "zero") {driver->set_command(0.0);}
  if (word == "nan" || word == "inf" || word == "-inf") {driver->set_command(std::strtod(word.c_str(), nullptr));}
  if (word == "reset") {device.add(driver->reset_fault(true) ? "reset" : "no-reset");}
  if (word == "reset-unchecked") {device.add(driver->reset_fault(false) ? "reset" : "no-reset");}
  if (word == "no-open") {device.open_fails = true;}
  if (word == "no-ack") {device.missing_acks = 1000;}
  if (word == "one-no-ack") {device.missing_acks = 1;}
  if (word == "ack") {device.missing_acks = 0;}
  if (word == "send-fails") {device.send_fails = true;}
  if (word == "send-works") {device.send_fails = false;}
  if (word == "port-closes") {device.closed = true;}
  if (word == "busy") {device.while_waiting = []() { driver->set_command(5.0); step("cycle"); };}
  if (word == "wait") {std::this_thread::sleep_for(std::chrono::milliseconds(20));}
  if (word == "signal" || word == "interrupt") {
    if (rclcpp::own_signal_handler) {rclcpp::shutdown();} else {std::raise(word == "signal" ? SIGTERM : SIGINT);}
  }
}

int main(int argc, char ** argv)
{
  driver_stub::watchdog_timeout = std::strtoull(argv[1], nullptr, 10);
  int code = -1;
  if (std::string(argv[2]) == "main") {
    if (std::string(argv[3]) == "no-open") {step("no-open");}
    rclcpp::on_spin = [=](int spin) {
      driver = static_cast<DriverNode *>(rclcpp_lifecycle::LifecycleNode::latest);
      if (spin + 2 >= argc) {std::exit(99);}  // main() did not end after the last step
      std::this_thread::sleep_for(std::chrono::microseconds(10));  // longer than the watchdog of 2 us
      step(argv[spin + 2]);
    };
    code = driver_main(argc, argv);
    std::cout << code;
  } else {
    rclcpp::init(0, nullptr);
    DriverNode node;
    driver = &node;
    for (int i = 2; i < argc; ++i) {step(argv[i]);}
    std::cout << static_cast<int>(node.get_current_state().id());
  }
  std::cout << "|" << driver_stub::device().log << "|" << driver_stub::notified << std::endl;
}
'''


def sources():
    """{path: code} of the driver example, by the path in the first line of each block."""
    found = {}
    for fence in fences('cpp', files=['deployment.md']):
        path = fence.code.split('\n', 1)[0].removeprefix('// ').strip()
        if path.startswith(('include/', 'src/')):
            assert path not in found
            found[path] = fence.code
    return found


def build(directory, files):
    for path, code in files.items():
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(code, encoding='utf-8')
    (directory / 'harness.cpp').write_text(HARNESS, encoding='utf-8')
    includes = [directory / 'include', directory / 'src', STUB / 'ros', STUB / 'device', STUB / 'systemd']
    result = subprocess.run([COMPILER, '-std=c++17', '-O0', *(f'-I{path}' for path in includes),
                             str(directory / 'harness.cpp'), '-o', str(directory / 'harness')],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return directory / 'harness'


def run(program, steps, watchdog=0):
    """[lifecycle state or exit code, what reached the device, what systemd was told]"""
    result = subprocess.run([str(program), str(watchdog), *steps.split()], capture_output=True, text=True, timeout=30)
    if result.returncode:
        return [f'the process ended with {result.returncode}']
    return [part.strip() for part in result.stdout.strip('\n').split('|')]


UNCONFIGURED, INACTIVE, ACTIVE, FINALIZED = '1234'
MOVING = 'configure activate command cycle '  # -> open stop v5
STOPS = {
    'cycle command cycle': (UNCONFIGURED, ''),
    'configure command cycle': (INACTIVE, 'open stop'),
    'configure activate cycle': (ACTIVE, 'open stop v0'),
    'no-ack configure cycle': (UNCONFIGURED, 'open stop close'),
    MOVING + 'deactivate cycle': (INACTIVE, 'open stop v5 stop'),
    MOVING + 'deactivate activate cycle': (ACTIVE, 'open stop v5 stop v0'),
    MOVING + 'deactivate deactivate cleanup shutdown shutdown': (FINALIZED, 'open stop v5 stop stop close'),
    # No path skips the stop
    MOVING + 'shutdown cycle': (FINALIZED, 'open stop v5 stop close'),
    # No answer: never INACTIVE as after a stop, never a command again
    MOVING + 'no-ack deactivate command cycle': (FINALIZED, 'open stop v5 stop stop close'),
    MOVING + 'no-ack shutdown command cycle': (FINALIZED, 'open stop v5 stop close'),
    MOVING + 'port-closes deactivate cycle': (FINALIZED, 'open stop v5'),
    MOVING + 'port-closes shutdown cycle': (FINALIZED, 'open stop v5'),
    # Confirmed at the second try: a new activation needs the reset, and the reset needs the check
    MOVING + 'one-no-ack deactivate configure activate command cycle':
        (INACTIVE, 'open stop v5 stop stop close open stop'),
    MOVING + 'one-no-ack deactivate configure reset-unchecked activate cycle':
        (INACTIVE, 'open stop v5 stop stop close open stop no-reset'),
    MOVING + 'one-no-ack deactivate reset configure activate cycle':
        (INACTIVE, 'open stop v5 stop stop close no-reset open stop'),
    MOVING + 'one-no-ack deactivate configure no-ack reset ack activate cycle':
        (INACTIVE, 'open stop v5 stop stop close open stop stop no-reset stop'),
    MOVING + 'one-no-ack deactivate configure reset cycle activate cycle':
        (ACTIVE, 'open stop v5 stop stop close open stop stop reset v0'),
    # A command that fails: still ACTIVE, but nothing is sent when the link is back
    MOVING + 'send-fails cycle send-works command cycle': (ACTIVE, 'open stop v5 lost stop'),
    MOVING + 'send-fails cycle send-works deactivate activate cycle': (INACTIVE, 'open stop v5 lost stop stop'),
    MOVING + 'send-fails cycle send-works reset command cycle': (ACTIVE, 'open stop v5 lost stop stop reset'),
    # The stop request itself gets lost: the next cycles ask again, and motion stays off after the answer
    MOVING + 'send-fails one-no-ack cycle send-works cycle cycle command cycle':
        (ACTIVE, 'open stop v5 lost stop stop'),
    MOVING + 'no-ack nan cycle cycle ack cycle cycle command cycle': (ACTIVE, 'open stop v5 stop stop stop stop'),
    MOVING + 'no-ack nan cycle ack cycle deactivate activate command cycle':  # an answer does not clear the fault
        (INACTIVE, 'open stop v5 stop stop stop stop'),
    # A command that is not finite: a stop, and motion only after a new activation; before one it changes nothing
    **{MOVING + f'{bad} cycle command cycle': (ACTIVE, 'open stop v5 stop') for bad in ('nan', 'inf', '-inf')},
    MOVING + 'nan nan deactivate activate command cycle': (ACTIVE, 'open stop v5 stop stop v5'),
    MOVING + 'no-ack nan ack deactivate activate cycle': (INACTIVE, 'open stop v5 stop stop'),
    'configure nan activate cycle command cycle': (ACTIVE, 'open stop v0 v5'),
    # The source falls silent: the last command goes out 10 times, then a stop, and no later command counts
    'configure activate command' + 10 * ' cycle' + ' command cycle': (ACTIVE, 'open stop' + 11 * ' v5'),
    'configure activate command' + 12 * ' cycle' + ' command cycle': (ACTIVE, 'open stop' + 10 * ' v5' + ' stop'),
    'configure activate command' + 11 * ' cycle' + ' deactivate activate command cycle':
        (ACTIVE, 'open stop' + 10 * ' v5' + ' stop stop v5'),
    # Silence before the first command and after a 0 is no failure
    'configure activate' + 12 * ' cycle' + ' command cycle zero' + 12 * ' cycle' + ' command cycle':
        (ACTIVE, 'open stop' + 12 * ' v0' + ' v5' + 12 * ' v0' + ' v5'),
    # A command and a cycle during the stop request
    MOVING + 'busy deactivate activate cycle': (ACTIVE, 'open stop v5 stop v0'),
}
SERVICE = {  # main(): exit code, device, notifications; a watchdog of 2 us lets every cycle report
    ('no-open', 2): ('1', 'no-open', ''),
    ('signal', 0): ('0', 'open stop stop close', 'READY=1'),
    ('interrupt', 0): ('0', 'open stop stop close', 'READY=1'),
    ('activate shutdown signal', 0): ('0', 'open stop v0 stop close', 'READY=1'),  # already stopped and finalized
    ('wait signal', 30_000): ('0', 'open stop stop close', 'READY=1 WATCHDOG=1 WATCHDOG=1'),
    ('signal', 2): ('0', 'open stop stop close', 'READY=1 WATCHDOG=1'),
    ('activate command deactivate activate signal', 2):
        ('0', 'open stop v0 v5 stop v0 stop close', 'READY=1' + 5 * ' WATCHDOG=1'),
    ('activate command no-ack nan wait wait wait signal', 2):  # the heartbeat goes on while the device is silent
        ('1', 'open stop v0 v5 v5 stop stop stop stop stop stop close', 'READY=1' + 8 * ' WATCHDOG=1'),
    ('activate command deactivate signal', 60_000_000):
        ('0', 'open stop v0 v5 stop stop close', 'READY=1 WATCHDOG=1'),
    ('activate command no-ack signal', 0): ('1', 'open stop v0 v5 v5 stop close', 'READY=1'),
}


def problems(program):
    found = [f'{steps}: {got}' for steps, expected in STOPS.items()
             if (got := run(program, steps)[:2]) != list(expected)]
    return found + [f'main {steps}: {got}' for (steps, watchdog), expected in SERVICE.items()
                    if (got := run(program, 'main ' + steps, watchdog)) != list(expected)]


@needs_compiler
def test_every_stop_path_of_the_driver_and_its_notifications(tmp_path):
    assert problems(build(tmp_path, sources())) == []


@needs_compiler
@pytest.mark.parametrize('path, old, new, right', [
    (NODE, r'milliseconds\(100\)', 'milliseconds(250)', True),
    (NODE, r'( +command_ = 0\.0;\n)( +)(if \(serial_\.is_open\(\)\) \{)', r'\2// note\n\1\2\3', True),
    # The outputs are only forbidden after the answer
    (NODE, r'( +outputs_allowed_ = false;.*\n)((?:.*\n)*?)( +return stop_confirmed_;)', r'\2\1\3', False),
    (NODE, r' +command_ = 0\.0;\n', '', False),
    (NODE, r'(on_deactivate\((?:.*\n){3}.*)CallbackReturn::ERROR', r'\1CallbackReturn::FAILURE', False),
    (NODE, r'(on_shutdown\(.*)release\(\)', r'\1CallbackReturn::SUCCESS', False),
    (NODE, r'fault_ \|\| !', '!', False),
    (NODE, r'std::isfinite\(velocity\)', '(velocity - velocity == 0.0)', True),
    (NODE, r'!std::isfinite\(velocity\)', 'std::isnan(velocity)', False),
    (NODE, r'(!std::isfinite\(velocity\)\) \{.*\n(?:.*\n)*?) +stop_device\(\);\n', r'\1', False),
    (NODE, r'fault_ && !stop_confirmed_', 'false', False),
    (NODE, r'(stop_device\(\);)(  // ask .*\n)', r'fault_ = !\1\2', False),
    (NODE, r'(stop_device\(\);)(  // ask .*\n)', r'\1 return;\2', False),
    (NODE, r'\+\+silent_cycles_ > ', 'silent_cycles_++ >= ', True),
    (NODE, r'command_ != 0\.0 && ', '', False),
    (NODE, r' +silent_cycles_ = 0;\n', '', False),
    (NODE, r'\+\+silent_cycles_ > \w+', 'false', False),
    (NODE, r'(?m)^( +)return stop_confirmed_;', r'\1return stop_confirmed_ || !serial_.is_open();', False),
    (NODE, r'!standstill_checked \|\| ', '', False),
    (NODE, r'( +)heartbeat_\.beat\(\);', r'\1if (outputs_allowed_) {heartbeat_.beat();}', False),
    (MAIN, r'SignalHandlerOptions::None', 'SignalHandlerOptions::All', False),
    (MAIN, r' +node->shutdown\(\);.*\n', '', False),
    (MAIN, r'node->stop_confirmed\(\) \? 0 : 1', '0', False),
    (MAIN, r' +std::signal\(SIGINT, .*\n', '', False),
    (BEAT, r'timeout_us / 2', 'timeout_us * 3 / 5', True),
    (BEAT, r'timeout_us / 2', 'timeout_us * 20', False),
    (MAIN, r'(  auto node = .*\n)((?:.*\n)*?)( +sd_notify.*\n)', r'\1\3\2', False),
])
def test_driver_check_tells_right_from_wrong(tmp_path, path, old, new, right):
    files = sources()
    files[path], count = re.subn(old, new, files[path])
    assert count == 1
    assert (problems(build(tmp_path, files)) == []) is right
