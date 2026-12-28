"""Execute the documented permit decision; no DDS or hardware-stop claim."""

from pathlib import Path
import fnmatch
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest

from tests.doc_fences import brace_body, fences

WATCHDOG_STUB = Path(__file__).resolve().parent / 'fixtures' / 'watchdog_stub' / 'include'


def build_cpp(work, name, source):
    compiler = shutil.which('g++') or shutil.which('clang++')
    if compiler is None:
        pytest.skip('A C++ compiler is required for the documented-body regression')
    fixture = work / (name + '.cpp')
    fixture.write_text(source, encoding='utf-8')
    executable = work / name
    built = subprocess.run([compiler, '-std=c++17', '-Wall', '-Wextra', '-Werror',
                            '-I', str(WATCHDOG_STUB), str(fixture), '-o', str(executable)],
                           capture_output=True, text=True, timeout=20)
    assert built.returncode == 0, built.stdout + built.stderr
    return executable


def run_cpp(executable, *arguments):
    executed = subprocess.run([str(executable), *arguments], capture_output=True, text=True,
                              timeout=5)
    assert executed.returncode == 0, executed.stdout + executed.stderr
    return executed.stdout


def supervisor_permits(tmp_path, initially_revoked, readings):
    """The permits the documented supervisor publishes for these checks_pass() readings."""
    text = (Path(__file__).resolve().parents[1]
            / 'references/safety-estop.md').read_text(encoding='utf-8')
    block = next(code for code in re.findall(r'```cpp\n(.*?)```', text, re.S)
                 if 'class SafetySupervisor' in code)
    match = re.search(r'timer_ = create_wall_timer\(200ms, \[this\] \{(.*?)\n    \}\);',
                      block, re.S)
    assert match is not None, 'No supervisor decision callback was extracted'
    body = match.group(1)

    def cpp(values):
        return ', '.join('true' if value else 'false' for value in values)

    executable = build_cpp(tmp_path, 'permit_decision', '''#include <cstdio>
#include <vector>
#include <std_msgs/msg/bool.hpp>
struct Publisher {
  void publish(const std_msgs::msg::Bool & message) { std::printf("%d ", message.data ? 1 : 0); }
};
int main() {
  Publisher publisher;
  auto * permit_pub_ = &publisher;
  bool revoked_ = ''' + cpp([initially_revoked]) + ''';
  (void)revoked_;
  bool healthy = true;
  auto checks_pass = [&healthy] { return healthy; };
  auto decision = [&] {
''' + body + '''
  };
  const std::vector<bool> readings = {''' + cpp(readings) + '''};
  for (bool value : readings) { healthy = value; decision(); }
}
''')
    return [value == '1' for value in run_cpp(executable).split()]


@pytest.mark.parametrize('initially_revoked, readings, expected', [
    (True, [True, True], [False, False]),
    (False, [True, True], [True, True]),
    (False, [True, False, True, True], [True, False, False, False]),
])
def test_supervisor_retains_revocation_through_healthy_readings(
        tmp_path, initially_revoked, readings, expected):
    # The initial false latch models a previously authorized rearm. The callback
    # itself must never rearm. A later healthy decision must retain revocation
    # even when a consumer did not take the earlier revoked sample.
    assert supervisor_permits(tmp_path, initially_revoked, readings) == expected


def safety_policy():
    text = (Path(__file__).resolve().parents[1]
            / 'references/safety-estop.md').read_text(encoding='utf-8')
    source = next(block for block in re.findall(r'```xml\n(.*?)```', text, re.S)
                  if '<policy ' in block)
    return ET.fromstring(source)


def allowed_enclaves(policy, kind, operation, name):
    """Resolve the shipped policy's namespace-scoped ALLOW expressions."""
    allowed = set()
    for enclave in policy.findall('./enclaves/enclave'):
        for profile in enclave.findall('./profiles/profile'):
            prefix = profile.attrib['ns'].rstrip('/')
            for rules in profile.findall(kind):
                if rules.get(operation) != 'ALLOW':
                    continue
                for expression in rules:
                    pattern = expression.text or ''
                    resolved = pattern if pattern.startswith('/') else prefix + '/' + pattern
                    if fnmatch.fnmatchcase(name, resolved):
                        allowed.add(enclave.attrib['path'])
    return allowed


@pytest.mark.parametrize('topic, owner', [
    ('/cmd_vel', '/estop_gate'),
    ('/cmd_vel_selected', '/twist_mux'),
    ('/safety/motion_permit', '/safety_supervisor'),
    ('/safety/stop_ack', '/estop_gate'),
])
def test_policy_preserves_each_protected_writer(topic, owner):
    # Broad publish grants count too; an extra writer is a bypass, not a match.
    assert allowed_enclaves(safety_policy(), 'topics', 'publish', topic) == {owner}


def test_policy_allows_ack_and_reset_without_granting_other_reset_callers():
    policy = safety_policy()
    assert '/safety_supervisor' in allowed_enclaves(
        policy, 'topics', 'subscribe', '/safety/stop_ack')
    assert '/estop_gate' in allowed_enclaves(
        policy, 'topics', 'subscribe', '/safety/motion_permit')
    assert allowed_enclaves(policy, 'services', 'request', '/estop_gate/reset') == {
        '/safety_supervisor'}
    assert allowed_enclaves(policy, 'services', 'reply', '/estop_gate/reset') == {
        '/estop_gate'}


# --- 5b: steady-clock heartbeat watchdog (references/system-bringup.md section 4) ---
# Upstream facts the harness models (no QoS event is ever fired here):
# - Fast DDS/Cyclone DDS arm the requested-deadline timer only when the first sample
#   arrives (Fast DDS DataReaderImpl.cpp restart_timer in on_new_cache_change_added;
#   Cyclone dds_rhc_default.c postprocess_instance_update), so silence from start
#   raises no event; see docs/sources.json fastdds-deadline-arm-*, cyclonedds-rhc-deadline-*.
# - rmw_zenoh delivers no deadline/liveliness events (rmw_event.cpp, sources.json
#   rmw-zenoh-events-unimplemented).

WATCHDOG_HARNESS = r'''
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

static const char * kHeartbeat = "/base_driver/heartbeat";

static void heartbeat(bool alive)
{
  std_msgs::msg::Bool bool_msg;
  bool_msg.data = alive;
  if (!wd_stub::deliver(kHeartbeat, bool_msg) && alive) {
    wd_stub::deliver(kHeartbeat, std_msgs::msg::Empty{});
  }
}

// Run the executor for duration_ms, heartbeat every period_ms (0 = silence).
static void run(int duration_ms, int period_ms, int64_t & next_heartbeat)
{
  const int64_t end = wd_stub::steady_ns() + duration_ms * 1000000LL;
  while (wd_stub::steady_ns() < end) {
    wd_stub::steady_ns() += 10 * 1000000LL;
    if (period_ms > 0 && wd_stub::steady_ns() >= next_heartbeat) {
      heartbeat(true);
      next_heartbeat = wd_stub::steady_ns() + period_ms * 1000000LL;
    }
    wd_stub::fire_due_timers();
  }
}

static int verdict(const HeartbeatWatchdog & watchdog)
{
  (void)watchdog;
#if WATCHDOG_HAS_HEALTHY_TOPIC
  int64_t at = 0;
  const auto * healthy = wd_stub::last_published<std_msgs::msg::Bool>("~/healthy", &at);
  if (healthy == nullptr) {return -1;}
  if (wd_stub::steady_ns() - at > 300 * 1000000LL) {return -2;}  // stale output
  return healthy->data ? 1 : 0;
#else
  return watchdog.healthy_ ? 1 : 0;  // documented node exposes no output topic
#endif
}

int main(int argc, char ** argv)
{
  if (argc < 2) {return 64;}
  const std::string scenario = argv[1];
  HeartbeatWatchdog watchdog;
  std::vector<int> verdicts;
  int64_t next = 0;
  if (scenario == "silent_from_start") {
    run(1500, 0, next);
    verdicts.push_back(verdict(watchdog));
  } else if (scenario == "steady_heartbeat") {
    run(2000, 200, next);
    verdicts.push_back(verdict(watchdog));
  } else if (scenario == "stop_then_resume") {
    run(1000, 200, next);
    verdicts.push_back(verdict(watchdog));
    run(1000, 0, next);
    verdicts.push_back(verdict(watchdog));
    next = 0;
    run(1000, 200, next);
    verdicts.push_back(verdict(watchdog));
  } else if (scenario == "executor_stall") {
    run(1000, 200, next);
    verdicts.push_back(verdict(watchdog));
    wd_stub::stall_until(wd_stub::steady_ns() + 1000 * 1000000LL);
    heartbeat(true);  // the sample queued during the stall arrives late
    next = wd_stub::steady_ns() + 200 * 1000000LL;
    run(1000, 200, next);
    verdicts.push_back(verdict(watchdog));
  } else if (scenario == "explicit_revoke") {
    run(1000, 200, next);
    verdicts.push_back(verdict(watchdog));
    heartbeat(false);
    run(1000, 200, next);
    verdicts.push_back(verdict(watchdog));
  } else if (scenario == "timeline") {
    // In argument order: h<ms> heartbeat true, f<ms> heartbeat false, t<ms> the check
    // timer runs once (late, if its period passed earlier) and the verdict is recorded.
    for (int i = 2; i < argc; ++i) {
      const int64_t at = std::atoll(argv[i] + 1) * 1000000LL;
      if (argv[i][0] == 't') {
        wd_stub::stall_until(at);
        wd_stub::fire_due_timers();
        verdicts.push_back(verdict(watchdog));
      } else {
        wd_stub::steady_ns() = at;
        heartbeat(argv[i][0] == 'h');
      }
    }
  } else {
    return 64;
  }
  for (int value : verdicts) {std::printf("%d ", value);}
  std::printf("\n");
  return 0;
}
'''


def watchdog_fence():
    for fence in fences('cpp', files=['system-bringup.md']):
        if 'class HeartbeatWatchdog' in fence.code:
            return fence
    raise AssertionError('system-bringup.md has no HeartbeatWatchdog fence')


@pytest.fixture(scope='module')
def watchdog_binary(tmp_path_factory):
    compiler = shutil.which('g++') or shutil.which('clang++')
    if compiler is None:
        pytest.skip('A C++ compiler is required to execute the documented watchdog')
    fence = watchdog_fence()
    code = fence.code.replace('int main(', 'int documented_main(')
    has_topic = '"~/healthy"' in code
    if not has_topic:
        # The documented node publishes nothing to observe; read its flag instead.
        code = code.replace('private:', 'public:')
    work = tmp_path_factory.mktemp('watchdog')
    source = work / 'watchdog.cpp'
    source.write_text('#include <std_msgs/msg/bool.hpp>\n#include <std_msgs/msg/empty.hpp>\n'
                      + '#define WATCHDOG_HAS_HEALTHY_TOPIC %d\n' % int(has_topic)
                      + code + WATCHDOG_HARNESS, encoding='utf-8')
    binary = work / 'watchdog'
    built = subprocess.run([compiler, '-std=c++17', '-Wall', '-Wextra', '-Werror',
                            '-Wno-unused-parameter', '-I', str(WATCHDOG_STUB),
                            str(source), '-o', str(binary)],
                           capture_output=True, text=True, timeout=60)
    assert built.returncode == 0, fence.where + '\n' + built.stdout + built.stderr
    return binary


def run_watchdog(binary, scenario, *events):
    executed = subprocess.run([str(binary), scenario, *events], capture_output=True, text=True,
                              timeout=10)
    assert executed.returncode == 0, executed.stdout + executed.stderr
    return [int(value) for value in executed.stdout.split()]


def test_watchdog_reports_a_steady_heartbeat_as_healthy(watchdog_binary):
    # Control: a fault-forever watchdog would pass every latch test below.
    assert run_watchdog(watchdog_binary, 'steady_heartbeat') == [1]


@pytest.mark.parametrize('scenario, expected', [
    # A heartbeat that never starts raises no DDS deadline event.
    ('silent_from_start', [0]),
    # Silence after heartbeats, with no QoS event (rmw_zenoh), then the heartbeat
    # returns: the fault must stay latched.
    ('stop_then_resume', [1, 0, 0]),
    # The whole executor stalls for 1 s; the queued heartbeat arrives late.
    ('executor_stall', [1, 0]),
])
def test_watchdog_latches_without_events(watchdog_binary, scenario, expected):
    assert run_watchdog(watchdog_binary, scenario) == expected


def test_watchdog_latches_an_explicit_revoke(watchdog_binary):
    assert run_watchdog(watchdog_binary, 'explicit_revoke') == [1, 0]


def timeline(beats, end_ms, callback_first=True, revokes=()):
    """Events for the 'timeline' scenario: a check every 100 ms up to end_ms, heartbeats at
    beats and explicit revocations at revokes. callback_first orders those of equal time."""
    rank = 0 if callback_first else 2
    events = [(ms, 1, 't') for ms in range(100, end_ms + 1, 100)]
    events += [(ms, rank, 'h') for ms in beats] + [(ms, rank, 'f') for ms in revokes]
    return ['%s%d' % (kind, ms) for ms, _, kind in sorted(events)]


@pytest.mark.parametrize('beats, revokes, expected', [
    ([], [], [0] * 10),
    ([250, 450, 650, 850], [], [0, 0] + [1] * 8),
    ([350, 550, 750, 950], [150], [0] * 10),  # a revocation is not a first valid heartbeat
])
def test_watchdog_is_not_healthy_before_the_first_valid_heartbeat(
        watchdog_binary, beats, revokes, expected):
    events = timeline(beats, 1000, revokes=revokes)
    assert run_watchdog(watchdog_binary, 'timeline', *events) == expected


@pytest.mark.parametrize('events', [
    timeline([550, 750, 950], 1000),
    ['h2000', 't2000', 'h2200', 't2200'],  # the executor itself started late
])
def test_watchdog_first_heartbeat_after_the_grace_is_a_fault(watchdog_binary, events):
    assert set(run_watchdog(watchdog_binary, 'timeline', *events)) == {0}


@pytest.mark.parametrize('first, healthy', [(500, 1), (501, 0)])
def test_watchdog_grace_ends_after_exactly_500_ms(watchdog_binary, first, healthy):
    beat, check = 'h%d' % first, 't%d' % first
    assert run_watchdog(watchdog_binary, 'timeline', beat, check) == [healthy]
    later = run_watchdog(watchdog_binary, 'timeline', check, beat, 't%d' % (first + 100))
    assert later[-1] == healthy  # the same when the check runs first


@pytest.mark.parametrize('callback_first', [True, False])
@pytest.mark.parametrize('gap', [200, 499, 500, 501, 550, 600, 1000])
def test_watchdog_judges_a_gap_the_same_in_both_callback_orders(watchdog_binary, gap, callback_first):
    beats = [0, 200, 200 + gap, 400 + gap, 600 + gap]
    end = (600 + gap + 99) // 100 * 100
    events = timeline(beats, end, callback_first)
    # The last heartbeat before the gap is at 200 ms: the check at 800 ms is the first one
    # after more than 500 ms, and the fault stays latched while heartbeats continue.
    expected = [int(gap <= 500 or ms < 800) for ms in range(100, end + 1, 100)]
    assert run_watchdog(watchdog_binary, 'timeline', *events) == expected


def test_watchdog_sees_a_gap_that_a_busy_executor_delivers_late(watchdog_binary):
    # The executor is busy from 700 to 1190 ms: too short for the late-check fault, but
    # the heartbeats are 990 ms apart and the late one runs before the late check.
    events = ['h0', 't100', 'h200'] + ['t%d' % ms for ms in range(200, 701, 100)]
    events += ['h1190', 't1200', 'h1390', 't1400']
    assert run_watchdog(watchdog_binary, 'timeline', *events) == [1] * 7 + [0, 0]


@pytest.mark.parametrize('check, healthy', [(700, 1), (701, 0)])
def test_watchdog_latches_a_late_check_although_the_heartbeat_is_recent(
        watchdog_binary, check, healthy):
    # The last heartbeat is at most 451 ms old: only the lateness of the check shows the stall.
    events = ['h0', 't100', 't200', 'h250', 't%d' % check]
    assert run_watchdog(watchdog_binary, 'timeline', *events) == [1, 1, healthy]


def test_watchdog_names_the_executor_that_ignores_its_callback_group():
    # Its callbacks share state without a lock. An EventsExecutor built with
    # execute_timers_separate_thread runs timers in the thread of its TimersManager, which
    # looks at no callback group (rclcpp 28.1.24 and 32.0.7, timers_manager.cpp).
    comments = ' '.join(re.findall(r'//\s*([^\n]*)', watchdog_fence().code))
    assert 'in any executor' not in comments
    assert 'Do not use an EventsExecutor with a separate timer thread' in comments


def test_a_restarted_watchdog_costs_an_armed_supervisor_its_permit(tmp_path, watchdog_binary):
    # The start-up grace must not vouch for a silent driver, and a heartbeat that
    # returns afterwards must not rearm anything (safety-estop.md section 5).
    healthy = run_watchdog(watchdog_binary, 'timeline', *timeline([250, 450, 650, 850], 1000))
    assert healthy[-1] == 1
    assert supervisor_permits(tmp_path, False, healthy) == [False] * 10


# --- the driver side of the heartbeat (references/system-bringup.md section 4) ---
DRIVER_HARNESS = r'''#include <cstdio>
#include <std_msgs/msg/bool.hpp>
struct Publisher {
  void publish(const std_msgs::msg::Bool & message) { std::printf("%d ", message.data ? 1 : 0); }
};
static Publisher publisher;
static Publisher * heartbeat_pub_ = &publisher;
static bool hardware = true;
static void read_hardware() {}
static void update_commands() {}
static bool hardware_ok() { return hardware; }
DOCUMENTED_CODE
// One argument per control cycle: 1 = hardware_ok(), 0 = fault.
int main(int argc, char ** argv)
{
  for (int i = 1; i < argc; ++i) {
    hardware = argv[i][0] == '1';
    control_cycle();
  }
}
'''


@pytest.fixture(scope='module')
def driver_heartbeats(tmp_path_factory):
    """run(readings): the heartbeats a freshly started driver publishes for these readings."""
    fence = next(f for f in fences('cpp', files=['system-bringup.md'])
                 if 'void control_cycle()' in f.code)
    # Everything after the publisher set-up statement is file-scope code.
    documented = fence.code.split('heartbeat_pub_ = create_publisher', 1)[1].split(';\n', 1)[1]
    binary = build_cpp(tmp_path_factory.mktemp('driver'), 'driver',
                       DRIVER_HARNESS.replace('DOCUMENTED_CODE', documented))
    return lambda readings: [int(v) for v in run_cpp(binary, *map(str, readings)).split()]


def beat_events(values):
    """One heartbeat every 200 ms, each followed by a watchdog check."""
    events = []
    for i, value in enumerate(values):
        events += ['%s%d' % ('h' if value else 'f', 200 * i), 't%d' % (200 * i + 100)]
    return events


def test_driver_keeps_revoking_after_a_transient_fault(watchdog_binary, driver_heartbeats):
    assert driver_heartbeats([1, 1, 1, 1]) == [1, 1, 1, 1]  # control
    beats = driver_heartbeats([1, 0, 1, 1])
    # KEEP_LAST(1): the watchdog takes no sample at 200 ms, so the next one replaces it.
    taken = beat_events(beats)
    del taken[2:4]
    assert run_watchdog(watchdog_binary, 'timeline', *taken) == [1, 0, 0]
    assert beats == [1, 0, 0, 0]


def test_recovery_after_a_revocation_restarts_the_driver_before_the_watchdog(
        watchdog_binary, driver_heartbeats):
    still_latched = driver_heartbeats([1, 0, 1, 1, 1])[2:]
    assert set(run_watchdog(watchdog_binary, 'timeline', *beat_events(still_latched))) == {0}
    restarted = driver_heartbeats([1, 1, 1])
    assert run_watchdog(watchdog_binary, 'timeline', *beat_events(restarted)) == [1, 1, 1]


# --- the consumer side of the permit (references/safety-estop.md section 2) ---
PERMIT_HARNESS = r'''#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <optional>
#include <std_msgs/msg/bool.hpp>
using namespace std::chrono_literals;
using SteadyTime = std::chrono::steady_clock::time_point;
struct Gate {
  SteadyTime mock_now{};
  std::optional<SteadyTime> last_sample_;
  std::optional<SteadyTime> last_permit_;
  void engage_estop(const char * reason) { std::printf("%s,", reason); }
  void on_permit(std_msgs::msg::Bool::ConstSharedPtr msg) {DOCUMENTED_CODE}
};
// t<ms> / f<ms>: a true or false permit at that time. One line of stop reasons for each,
// then the time of the recorded permit.
int main(int argc, char ** argv)
{
  Gate gate;
  for (int i = 1; i < argc; ++i) {
    gate.mock_now = SteadyTime(std::chrono::milliseconds(std::atoll(argv[i] + 1)));
    auto message = std::make_shared<std_msgs::msg::Bool>();
    message->data = argv[i][0] == 't';
    gate.on_permit(message);
    std::printf("\n");
  }
  const auto permit = gate.last_permit_.value_or(SteadyTime{}).time_since_epoch();
  std::printf("%lld", static_cast<long long>(
      std::chrono::duration_cast<std::chrono::milliseconds>(permit).count()));
}
'''


def permit_code():
    return next(f.code for f in fences('cpp', files=['safety-estop.md'])
                if 'permit_sub_ = create_subscription' in f.code)


@pytest.fixture(scope='module')
def gate_stops(tmp_path_factory):
    """run(events): (stop reasons for each permit message, time of the recorded permit)."""
    code = permit_code()
    opening, closing = brace_body(code, code.index('ConstSharedPtr msg)'))
    body = code[opening + 1:closing]
    clock = 'std::chrono::steady_clock::now()'
    assert clock in body, 'the permit callback reads no steady clock'
    binary = build_cpp(tmp_path_factory.mktemp('gate'), 'gate',
                       PERMIT_HARNESS.replace('DOCUMENTED_CODE', body.replace(clock, 'mock_now')))

    def run(*events):
        *lines, recorded = run_cpp(binary, *events).split('\n')
        return [line.split(',')[:-1] for line in lines], int(recorded)
    return run


@pytest.mark.parametrize('gap, reasons', [
    (200, []), (499, []), (500, []),
    (501, ['permit gap']), (550, ['permit gap']), (1000, ['permit gap']),
])
def test_gate_latches_a_permit_gap_that_the_next_permit_ends(gate_stops, gap, reasons):
    # No deadline event and no watchdog timer ran in between: only the callback saw it.
    stops, recorded = gate_stops('t1000', 't%d' % (1000 + gap), 't%d' % (1200 + gap))
    assert stops == [[], reasons, []]
    assert recorded == 1200 + gap


def test_gate_does_not_read_a_revoke_and_rearm_cycle_as_a_gap(gate_stops):
    stops, recorded = gate_stops('t1000', 'f1200', 'f1400', 't1600')
    assert stops == [[], ['permit revoked'], ['permit revoked'], []]
    assert recorded == 1600
    # The supervisor stays revoked for seconds, on time, until the operator rearms it.
    revoked = ['f%d' % ms for ms in range(1200, 3001, 200)]
    stops, recorded = gate_stops('t1000', *revoked, 't3200')
    assert stops == [[]] + [['permit revoked']] * len(revoked) + [[]]
    assert recorded == 3200


def test_gate_measures_the_gap_from_the_last_message_of_either_value(gate_stops):
    stops, recorded = gate_stops('t1000', 'f1200', 'f1800', 't2301')
    assert stops == [[], ['permit revoked'], ['permit gap', 'permit revoked'], ['permit gap']]
    assert recorded == 2301
    # A false is a sign of life, not a permit.
    assert gate_stops('t1000', 'f1200')[1] == 1000


def test_gate_summary_names_every_trigger():
    code = permit_code()
    assert re.findall(r'engage_estop\("([^"]+)"\)', code) == [
        'heartbeat lost', 'permit gap', 'permit revoked']
    summary = code.split('rclcpp::QoS qos', 1)[0]
    for trigger in ('missed deadline event', 'a gap', 'explicit false'):
        assert trigger in summary


# --- 5b: SROS2 isolation verdict (references/safety-estop.md "Verify the isolation") ---
def _isolation_section():
    text = (Path(__file__).resolve().parents[1]
            / 'references/safety-estop.md').read_text(encoding='utf-8')
    section = text.split('### Verify the isolation', 1)[1]
    return re.split(r'\n#{2,3} ', section, maxsplit=1)[0]


def _section_fences(section, lang):
    return re.findall(r'```' + lang + r'\n(.*?)```', section, re.S)


def isolation_commands(section=None):
    """(env, argv, background) for each `ros2 topic` command in the section's bash fences.

    env holds the NAME=value words that prefix the command, argv the words a shell runs.
    """
    import shlex
    section = _isolation_section() if section is None else section
    found = []
    for block in _section_fences(section, 'bash'):
        joined = re.sub(r'\\\n\s*', ' ', block)
        for line in joined.splitlines():
            line = line.split('#', 1)[0].strip()
            if 'ros2 topic' not in line:
                continue
            background = line.endswith('&')
            words = shlex.split(line[:-1] if background else line)
            env = {}
            while words and re.match(r'[A-Za-z_]\w*=', words[0]):
                name, _, value = words.pop(0).partition('=')
                env[name] = value
            found.append((env, words, background))
    return found


def isolation_setup(section=None):
    """The isolation fence up to its first `ros2 topic` command, continuations joined:
    the exports and the test keystore generation, in their documented order."""
    section = _isolation_section() if section is None else section
    for block in _section_fences(section, 'bash'):
        lines = re.sub(r'\\\n\s*', ' ', block).splitlines()
        for index, line in enumerate(lines):
            if 'ros2 topic' in line.split('#', 1)[0]:
                return '\n'.join(lines[:index]) + '\n'
    raise AssertionError('the isolation section runs no ros2 topic command')


def publication(argv):
    """(topic, type) of a `ros2 topic pub` command."""
    words = argv[argv.index('topic') + 2:]
    positional = [w for i, w in enumerate(words)
                  if not w.startswith('-') and not (i and words[i - 1] in ('-w', '-r', '--times'))]
    return positional[0], positional[1]


def _topic_publications(section):
    """(topic, type, enclave) for each `ros2 topic pub` in the section's bash fences."""
    return [(*publication(argv), env.get('ROS_SECURITY_ENCLAVE_OVERRIDE'))
            for env, argv, _ in isolation_commands(section) if argv[argv.index('topic') + 1] == 'pub']


def test_isolation_commands_parse_and_select_an_enclave():
    """ros2topic's echo and pub verbs declare no argv argument, so argparse rejects a
    trailing --ros-args (ros2cli 0.18.21 to 0.43.0; DirectNode reads getattr(args, 'argv', [])).
    rcl_get_secure_root reads ROS_SECURITY_ENCLAVE_OVERRIDE instead (rcl 5.3.14 to 10.6.3)."""
    commands = isolation_commands()
    assert len(commands) >= 3, 'the isolation check needs an observer, a control and a probe'
    for env, argv, _ in commands:
        assert '--ros-args' not in argv, 'ros2 topic rejects --ros-args: %s' % ' '.join(argv)
        assert env.get('ROS_SECURITY_ENCLAVE_OVERRIDE', '').startswith('/'), (
            'no enclave selected for: %s' % ' '.join(argv))


def test_isolation_keystore_is_generated_for_the_exported_domain():
    """sros2 writes the ROS_DOMAIN_ID in effect (_utilities.domain_id(), default 0) into
    governance (_keystore.py L77, L120-132) and every grant (_permission.py L53, L85-87 in
    0.10.9-0.15.5; L53-54, L104-106 in 0.16.6 and 0.17.1). A test keystore made before
    the fence's export denies every topic in the test domain, the control included."""
    setup = [line.split('#', 1)[0].strip() for line in isolation_setup().splitlines()]
    domain = [i for i, line in enumerate(setup) if re.match(r'export ROS_DOMAIN_ID=\d+\b', line)]
    generate = [i for i, line in enumerate(setup)
                if re.match(r'ros2 security (generate_artifacts|create_keystore)\b', line)]
    keystore = [line for line in setup if 'ROS_SECURITY_KEYSTORE=$TEST_KEYSTORE' in line]
    assert len(domain) == 1 and keystore, setup
    assert generate, 'the fence must generate $TEST_KEYSTORE after exporting ROS_DOMAIN_ID'
    assert min(generate) > domain[0], 'keystore generated before the domain export: %r' % setup
    assert all('"$TEST_KEYSTORE"' in setup[i] for i in generate), setup


def test_isolation_probe_has_a_matching_positive_control():
    publications = _topic_publications(_isolation_section())
    assert publications, 'the isolation check shows no probe'
    by_target = {}
    for topic, message_type, enclave in publications:
        by_target.setdefault((topic, message_type), set()).add(enclave)
    # A probe that fails proves nothing unless an authorized publisher with the same
    # topic and type delivered in the same graph (F02: timeout alone is inconclusive).
    for target, enclaves in by_target.items():
        assert len(enclaves - {None}) >= 2, (
            '%s %s has no authorized positive control next to the probe' % target)


def test_isolation_probe_uses_only_mock_topics():
    # The probe runs where enforcement may be broken: it must not publish to a topic
    # the shipped policy protects (those reach real actuation).
    protected = set()
    for enclave in safety_policy().findall('./enclaves/enclave'):
        for profile in enclave.findall('./profiles/profile'):
            prefix = profile.attrib['ns'].rstrip('/')
            for rules in profile.findall('topics'):
                for expression in rules:
                    name = expression.text or ''
                    protected.add(name if name.startswith('/') else prefix + '/' + name)
    assert protected
    for topic, _, _ in _topic_publications(_isolation_section()):
        assert not any(fnmatch.fnmatchcase(topic, pattern) for pattern in protected), topic


def _isolation_verdict():
    blocks = [b for b in _section_fences(_isolation_section(), 'python')
              if 'def isolation_verdict(' in b]
    assert blocks, 'the isolation check shows no verdict; failure alone is read as denial'
    namespace = {}
    exec(compile(blocks[0], 'safety-estop.md isolation_verdict', 'exec'), namespace)
    return namespace


def test_denial_verdict_requires_positive_control():
    import itertools
    namespace = _isolation_verdict()
    verdict = namespace['isolation_verdict']
    outcomes = {namespace['DELIVERED'], namespace['DENIED'], namespace['INCONCLUSIVE']}
    assert len(outcomes) == 3
    for control, same_env, valid, received, evidence in itertools.product((False, True), repeat=5):
        result = verdict(control_delivered=control, same_environment=same_env,
                         security_valid=valid, probe_received=received,
                         denial_evidence=evidence)
        if received:
            expected = namespace['DELIVERED']
        elif control and same_env and valid and evidence:
            expected = namespace['DENIED']
        else:
            # Includes the timeout-only case and a failed positive control.
            expected = namespace['INCONCLUSIVE']
        assert result == expected, (control, same_env, valid, received, evidence, result)


def test_isolation_evidence_names_the_probe_enclave_and_the_refused_topic():
    """The log excerpt holds the two lines the runtime gate looks for, for the documented probe."""
    section = _isolation_section()
    excerpts = [b for b in _section_fences(section, 'text') if 'Error checking creation' in b]
    assert len(excerpts) == 1, 'the isolation check does not show what an explicit refusal looks like'
    from tests.sros2_evidence import local_refusal, security_directories
    topic, _, enclave = _topic_publications(section)[-1]
    assert local_refusal(excerpts[0], 'writer', 'rt' + topic)
    (directory,) = security_directories(excerpts[0])
    assert directory.endswith('/enclaves' + enclave)
