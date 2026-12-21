"""Execute the documented permit decision; no DDS or hardware-stop claim."""

from pathlib import Path
import fnmatch
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest


@pytest.mark.parametrize('initially_revoked, readings, expected', [
    (True, [True, True], [False, False]),
    (False, [True, True], [True, True]),
    (False, [True, False, True, True], [True, False, False, False]),
])
def test_supervisor_retains_revocation_through_healthy_readings(
        tmp_path, initially_revoked, readings, expected):
    compiler = shutil.which('g++') or shutil.which('clang++')
    if compiler is None:
        pytest.skip('A C++ compiler is required for the documented-body regression')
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

    # The initial false latch models a previously authorized rearm. The callback
    # itself must never rearm. A later healthy decision must retain revocation
    # even when a consumer did not take the earlier revoked sample.
    fixture = tmp_path / 'permit_decision.cpp'
    fixture.write_text('''#include <vector>
namespace std_msgs { namespace msg { struct Bool { bool data; }; } }
struct Publisher {
  std::vector<bool> decisions;
  void publish(const std_msgs::msg::Bool & message) { decisions.push_back(message.data); }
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
  const std::vector<bool> expected = {''' + cpp(expected) + '''};
  if (publisher.decisions != expected) { return 1; }
}
''', encoding='utf-8')
    executable = tmp_path / 'permit_decision'
    built = subprocess.run([compiler, '-std=c++17', '-Wall', '-Wextra', '-Werror',
                            str(fixture), '-o', str(executable)],
                           capture_output=True, text=True, timeout=20)
    assert built.returncode == 0, built.stdout + built.stderr
    executed = subprocess.run([str(executable)], capture_output=True, text=True, timeout=5)
    assert executed.returncode == 0, executed.stdout + executed.stderr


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
WATCHDOG_STUB = Path(__file__).resolve().parent / 'fixtures' / 'watchdog_stub' / 'include'

WATCHDOG_HARNESS = r'''
#include <cstdio>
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
  if (argc != 2) {return 64;}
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
  } else {
    return 64;
  }
  for (int value : verdicts) {std::printf("%d ", value);}
  std::printf("\n");
  return 0;
}
'''


def watchdog_fence():
    from tests.doc_fences import fences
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


def run_watchdog(binary, scenario):
    executed = subprocess.run([str(binary), scenario], capture_output=True, text=True,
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


def _topic_publications(section):
    """(topic, type, enclave) for each `ros2 topic pub` in the section's bash fences."""
    found = []
    for env, argv, _ in isolation_commands(section):
        verb = argv.index('topic') + 1
        if argv[verb] != 'pub':
            continue
        words = argv[verb + 1:]
        positional = [w for i, w in enumerate(words)
                      if not w.startswith('-') and not (i and words[i - 1] in ('-w', '-r', '--times'))]
        found.append((positional[0], positional[1], env.get('ROS_SECURITY_ENCLAVE_OVERRIDE')))
    return found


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
