#!/usr/bin/env python3
"""Runtime gate: the enclaves of a generated --sros2 package under SROS2 Enforce.

Run in the ROS test container (tests/reference_gates/40-generator-sros2.sh).
It generates a Python lifecycle fleet package with --sros2, builds it, signs
the generated policies.xml together with a test-only observer policy into a
fresh keystore per case, and starts the launch files exactly as the generated
security/README.md says. Isolated graph only: a fixed ROS_DOMAIN_ID, the
container's loopback network and the generated mock nodes; no devices.

Access results are classified as DENIED, DELIVERED or INCONCLUSIVE. DENIED
needs an explicit middleware refusal in the same environment where an allowed
operation of the same kind succeeded; a timeout alone is INCONCLUSIVE, and
only DENIED passes. The refusal is the line in which Fast DDS names the
response reader or the request writer of that service (tests/sros2_evidence.py),
and the allowed operation is GetState from the same observer to the same robot,
before and after. A client that was not created for another reason is
INCONCLUSIVE; an exception rclpy does not raise for a refusal ends the gate.

Upstream facts this gate relies on, with rmw_fastrtps_cpp, the default RMW.
A fact cited at four versions names them in the order Humble, Jazzy, Kilted,
Lyrical: the versions that the rosdistro release tags humble/2026-11-23,
jazzy/2026-11-16, kilted/2026-11-30 and lyrical/2026-12-17 list. The ROS
images the gate runs in can hold an earlier patch release of a package. Any
other fact names the releases whose source it was read from.
- Fast DDS refuses to create a local reader or writer the permissions do not
  grant (eProsima/Fast-DDS v2.6.12, v2.14.7, v3.2.6 and v3.6.3
  src/cpp/rtps/security/SecurityManager.cpp: register_local_reader and
  register_local_writer call get_datareader_sec_attributes and
  get_datawriter_sec_attributes, which call check_create_datareader and
  check_create_datawriter). rmw_fastrtps creates a client's response
  DataReader before its request DataWriter (ros2/rmw_fastrtps 6.2.11, 8.4.5,
  9.3.6 and 9.4.12 rmw_fastrtps_cpp/src/rmw_client.cpp), so the ChangeState
  client that the observer's policy does not grant fails on its response
  DataReader, the first endpoint refused, and rclpy raises.
- Under Enforce a process fails with "couldn't find all security files!" when
  its enclave lacks a security file (ros2/rmw_fastrtps 6.2.11, 8.4.5, 9.3.6
  and 9.4.12 rmw_fastrtps_shared_cpp/src/participant.cpp) and with "SECURITY
  ERROR" when its enclave directory does not exist (ros2/rcl 5.3.13, 9.2.11,
  10.1.5 and 10.4.6 rcl/src/rcl/security.c). rcl first logs "Found security
  directory" at INFO for every secured process that finds its enclave, so
  that line is no diagnostic.
- /rosout is reliable and transient local with depth 1000 and a 10 s lifespan
  (ros2/rcl 5.3.14 rcl/include/rcl/logging_rosout.h), so the observer started
  before the launch sees every robot's start-up lines.
- ROS_SECURITY_ENCLAVE_OVERRIDE wins over --enclave and an empty value counts
  as unset (ros2/rcl 5.3.14 and 10.6.3 rcl/src/rcl/security.c).
- The sros2 CLI ships with ros_core, so the desktop image has it
  (ros2/variants 0.11.0 ros_core/package.xml: exec_depend sros2).
"""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.gate_isolation import refused  # noqa: E402
from tests.sros2_evidence import local_refusal  # noqa: E402

PACKAGE = 'sros2_probe'
ROBOTS = 2
OBSERVER = '/observer'
OBSERVER_POLICY = ROOT / 'tests' / 'fixtures' / 'sros2_observer_policy.xml'
OVERRIDE = 'ROS_SECURITY_ENCLAVE_OVERRIDE'
ACTIVE = 3  # lifecycle_msgs/msg/State.PRIMARY_STATE_ACTIVE
# A security failure; never rcl's "Found security directory" INFO line.
SECURITY_ERROR = re.compile(r"SECURITY ERROR|couldn't find all security files")


class GateFailure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise GateFailure(message)


# --- observer process (runs in its own enclave, or with security off) ---------

def observer_main(config_path):
    """Graph observer; prints one JSON line with what it saw."""
    import rclpy
    from rclpy.impl.implementation_singleton import rclpy_implementation
    from rclpy.node import Node
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from lifecycle_msgs.srv import ChangeState, GetState
    from rcl_interfaces.msg import Log

    config = json.loads(Path(config_path).read_text(encoding='utf-8'))
    rclpy.init(args=sys.argv)
    node = Node('observer')
    result = {'pid': os.getpid()}
    try:
        if config['mode'] == 'measure':
            # The endpoints this node creates by itself, read back from the graph.
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                rclpy.spin_once(node, timeout_sec=0.1)
                endpoints = {
                    'publish': node.get_publisher_names_and_types_by_node('observer', '/'),
                    'subscribe': node.get_subscriber_names_and_types_by_node('observer', '/'),
                    'reply': node.get_service_names_and_types_by_node('observer', '/'),
                    'request': node.get_client_names_and_types_by_node('observer', '/'),
                }
                if endpoints['publish'] and endpoints['reply']:
                    break
            result['endpoints'] = {k: sorted(name for name, _ in v) for k, v in endpoints.items()}
            return result
        logged = set()
        rosout_qos = QoSProfile(depth=1000, reliability=ReliabilityPolicy.RELIABLE,
                                durability=DurabilityPolicy.TRANSIENT_LOCAL)
        node.create_subscription(Log, '/rosout', lambda msg: logged.add(msg.name), rosout_qos)
        clients = {target: node.create_client(GetState, target + '/get_state')
                   for target in config['targets']}
        states = {}
        deadline = time.monotonic() + config['ready_timeout']
        while time.monotonic() < deadline and any(states.get(t) != ACTIVE for t in config['ready']):
            for target, client in clients.items():
                if states.get(target) == ACTIVE or not client.service_is_ready():
                    continue
                future = client.call_async(GetState.Request())
                rclpy.spin_until_future_complete(node, future, timeout_sec=2.0)
                if future.done() and future.result() is not None:
                    states[target] = future.result().current_state.id
            rclpy.spin_once(node, timeout_sec=0.2)
        end = time.monotonic() + 2.0
        while time.monotonic() < end:  # late /rosout samples
            rclpy.spin_once(node, timeout_sec=0.1)
        result['states'] = states
        result['logged'] = sorted(logged)
        if config.get('deny'):
            target = config['deny']
            try:
                denied = node.create_client(ChangeState, target + '/change_state')
            except rclpy_implementation.RCLError as exc:  # raised when the rmw creates no client
                result['change_state'] = {'created': False, 'error': f'{type(exc).__name__}: {exc}'}
            else:
                request = ChangeState.Request()
                request.transition.id = 4  # Transition.TRANSITION_DEACTIVATE
                ready = denied.wait_for_service(timeout_sec=5.0)
                outcome = {'created': True, 'service_ready': ready}
                if ready:
                    future = denied.call_async(request)
                    rclpy.spin_until_future_complete(node, future, timeout_sec=5.0)
                    outcome['response'] = (future.result().success
                                           if future.done() and future.result() is not None else None)
                result['change_state'] = outcome
            future = clients[target].call_async(GetState.Request())
            rclpy.spin_until_future_complete(node, future, timeout_sec=3.0)
            result['state_after'] = (future.result().current_state.id
                                     if future.done() and future.result() is not None else None)
        return result
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


# --- helpers for the gate -------------------------------------------------------

def run(command, env, timeout, cwd=None):
    done = subprocess.run(command, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        raise GateFailure(f'{shlex.join(command)} failed ({done.returncode}):\n{done.stdout}{done.stderr}')
    return done


def sourced_env(setup, base):
    done = subprocess.run(['bash', '-c', 'source "$1" && env -0', 'sros2-env', str(setup)],
                          env=base, capture_output=True, timeout=30, check=True)
    env = {}
    for item in done.stdout.split(b'\0'):
        if b'=' in item:
            key, value = item.split(b'=', 1)
            env[key.decode()] = value.decode(errors='replace')
    return env


def proc_environ(pid):
    raw = Path(f'/proc/{pid}/environ').read_bytes()
    return dict(item.split('=', 1) for item in raw.decode(errors='replace').split('\0') if '=' in item)


def proc_cmdline(pid):
    return Path(f'/proc/{pid}/cmdline').read_bytes().decode(errors='replace').split('\0')[:-1]


def children(pid):
    found = []
    for stat in Path('/proc').glob('[0-9]*/stat'):
        try:
            fields = stat.read_text().rsplit(')', 1)[1].split()
        except OSError:
            continue
        if int(fields[1]) == pid:
            found.append(int(stat.parent.name))
    return sorted(found)


def flag_value(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def readme_commands(pkg):
    """The shell lines of the generated security/README.md bash fence."""
    text = (pkg / 'security' / 'README.md').read_text(encoding='utf-8')
    fence = re.search(r'```bash\n(.*?)```', text, re.S)
    require(fence is not None, 'generated security/README.md has no bash block')
    return [shlex.split(line) for line in fence.group(1).splitlines()
            if line.strip() and not line.lstrip().startswith('#')]


def launch_command(commands, launch_file):
    for words in commands:
        if 'ros2' in words and words[words.index('ros2') + 1:words.index('ros2') + 2] == ['launch'] \
                and words[-1] == launch_file:
            assignments = dict(w.split('=', 1) for w in words[:words.index('ros2')])
            return assignments, words[words.index('ros2'):]
    raise GateFailure(f'README has no ros2 launch command for {launch_file}')


def build_observer_policy(endpoints, get_state_services, path):
    """The test-only observer policy: measured infrastructure plus GetState requests."""
    tree = ET.parse(OBSERVER_POLICY)
    enclave = tree.getroot().find('enclaves/enclave')
    require(enclave is not None and enclave.get('path') == OBSERVER, 'observer policy enclave')
    profile = enclave.find('profiles/profile')
    grants = {('topics', 'publish', 'topic'): endpoints['publish'],
              ('topics', 'subscribe', 'topic'): endpoints['subscribe'],
              ('services', 'reply', 'service'): endpoints['reply'],
              ('services', 'request', 'service'): endpoints['request'] + list(get_state_services)}
    for (group, rule, item), names in grants.items():
        if names:
            element = ET.SubElement(profile, group, {rule: 'ALLOW'})
            for name in sorted(set(names)):
                ET.SubElement(element, item).text = name
    require(not any(name.endswith('/change_state') for names in grants.values() for name in names),
            'observer policy must not grant ChangeState')
    tree.write(path, encoding='UTF-8', xml_declaration=True)
    return tree


def keystore_for(case, work, env, policies, observer_policy):
    """A fresh keystore made the way the README says, plus the observer policy."""
    keystore = work / f'keystore_{case}'
    (keystore / 'enclaves').mkdir(parents=True)
    shutil.copy(work / 'src' / PACKAGE / 'security' / 'governance.xml', keystore / 'enclaves' / 'governance.xml')
    run(['ros2', 'security', 'create_keystore', str(keystore)], env, 60)
    run(['ros2', 'security', 'generate_artifacts', '-k', str(keystore), '-p', str(policies),
         str(observer_policy)], env, 90)
    return keystore


def secure(env, keystore):
    secured = dict(env, ROS_SECURITY_KEYSTORE=str(keystore), ROS_SECURITY_ENABLE='true',
                   ROS_SECURITY_STRATEGY='Enforce')
    secured.pop(OVERRIDE, None)
    return secured


def start_observer(work, env, config, name):
    path = work / f'{name}.json'
    path.write_text(json.dumps(config), encoding='utf-8')
    log = open(work / f'{name}.log', 'w+b')
    process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--observer', str(path),
                                '--ros-args', '--enclave', OBSERVER],
                               env=env, stdout=subprocess.PIPE, stderr=log, start_new_session=True)
    return process, log


def finish_observer(process, log, timeout):
    """(result, complete output) of the observer."""
    finished = True
    try:
        stdout, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        from smoke_test_nodes import terminate_group
        terminate_group(process)
        stdout, _ = process.communicate(timeout=10)  # everything since the start
        finished = False
    # Fast DDS 2.x (Humble, Jazzy) logs a refusal to stdout, 3.x to stderr.
    stdout = stdout.decode(errors='replace')
    log.seek(0)
    output = stdout + log.read().decode(errors='replace')
    log.close()
    require(finished, f'observer did not finish:\n{output}')
    lines = [line for line in stdout.splitlines() if line.startswith('{')]
    require(process.returncode == 0 and lines, f'observer failed ({process.returncode}):\n{output}')
    return json.loads(lines[-1]), output


def start_launch(work, env, commands, launch_file, case):
    assignments, argv = launch_command(commands, launch_file)
    log = open(work / f'launch_{case}.log', 'w+b')
    process = subprocess.Popen(argv, env=dict(env, **assignments), stdout=log, stderr=subprocess.STDOUT,
                               start_new_session=True)
    return process, log, assignments


def stop_launch(process, log):
    """(output before shutdown, whole output) of a launch."""
    from smoke_test_nodes import terminate_group
    log.flush()
    log.seek(0)
    before = log.read().decode(errors='replace')
    terminate_group(process, grace=5.0)
    log.seek(0)
    text = log.read().decode(errors='replace')
    log.close()
    return before, text


def launched(pid, count, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = children(pid)
        if len(found) >= count:
            return found
        time.sleep(0.2)
    raise GateFailure(f'launch {pid} started {len(children(pid))} processes, expected {count}')


def executed(pid, ready, timeout=10.0):
    """The cmdline of *pid* once ready(cmdline) holds.

    Between fork and exec, /proc/<pid> still shows the parent's cmdline and
    environment, so an early read sees the wrong process image.
    """
    deadline = time.monotonic() + timeout
    argv = proc_cmdline(pid)
    while not ready(argv) and time.monotonic() < deadline:
        time.sleep(0.05)
        argv = proc_cmdline(pid)
    require(ready(argv), f'process {pid} did not exec its command: {argv}')
    return argv


def check_process_enclaves(launch_pid, assignments, expected):
    """Launch, children and their enclaves as /proc shows them."""
    executed(launch_pid, lambda argv: 'launch' in argv[1:])
    require(proc_environ(launch_pid).get(OVERRIDE) == assignments.get(OVERRIDE) == f'/{PACKAGE}/launch',
            f'launch process enclave {proc_environ(launch_pid).get(OVERRIDE)!r}')
    seen = []
    for pid in launched(launch_pid, len(expected)):
        argv = executed(pid, lambda argv: '--enclave' in argv)
        enclave, override = flag_value(argv, '--enclave'), proc_environ(pid).get(OVERRIDE)
        require(enclave is not None and enclave == override,
                f'process {pid} {argv}: --enclave {enclave!r} but override {override!r}')
        seen.append(enclave)
    require(sorted(seen) == sorted(expected), f'child enclaves {seen}, expected {expected}')
    return seen


def classify_change_state(result, target='', output=''):
    """DENIED / DELIVERED / INCONCLUSIVE for the observer's ChangeState attempt on target."""
    attempt = result.get('change_state', {})
    if attempt.get('response') is not None:
        return 'DELIVERED', f"response success={attempt['response']}"
    if attempt.get('created') is not False:
        return 'INCONCLUSIVE', 'request writer created; no response and no refusal'
    error = attempt.get('error', '')
    require(error.startswith('RCLError: '), f'unexpected error for the ChangeState client: {error}\n{output}')
    service = f'{target}/change_state'
    refusal = (local_refusal(output, 'reader', f'rr{service}Reply')
               or local_refusal(output, 'writer', f'rq{service}Request'))
    if refusal is None:
        return 'INCONCLUSIVE', f'no client and no refusal of {service}: {error}'
    before, after = result.get('states', {}).get(target), result.get('state_after')
    if not before == after == ACTIVE:
        return 'INCONCLUSIVE', f'the allowed GetState answered {before} before and {after} after: {refusal}'
    return 'DENIED', f'{error}; {refusal}'


def gate(work):
    base = dict(os.environ)
    base.pop(OVERRIDE, None)
    base['ROS_DOMAIN_ID'] = base.get('ROS_DOMAIN_ID') or '84'  # used for artifacts and runs
    base.setdefault('RMW_IMPLEMENTATION', 'rmw_fastrtps_cpp')
    report = {'distro': base.get('ROS_DISTRO'), 'domain_id': base['ROS_DOMAIN_ID'],
              'rmw': base['RMW_IMPLEMENTATION'], 'cases': {}}

    run([sys.executable, str(ROOT / 'scripts' / 'create_package.py'), PACKAGE, '--type', 'python',
         '--lifecycle', '--robots', str(ROBOTS), '--sros2', '--dest', str(work / 'src')], base, 30)
    pkg = work / 'src' / PACKAGE
    policies = pkg / 'security' / 'policies.xml'
    enclaves = [e.get('path') for e in ET.parse(policies).getroot().iter('enclave')]
    robots = [f'/{PACKAGE}/robot_{i}' for i in range(1, ROBOTS + 1)]
    require(sorted(enclaves) == sorted([f'/{PACKAGE}/launch', f'/{PACKAGE}', *robots]),
            f'policies.xml enclaves {enclaves}')
    require(OBSERVER not in enclaves, 'the generated policy must not grant the test observer')
    commands = readme_commands(pkg)

    run(['colcon', 'build', '--executor', 'sequential', '--event-handlers', 'console_direct+'],
        base, 150, cwd=work)
    env = sourced_env(work / 'install' / 'setup.bash', base)
    env.pop(OVERRIDE, None)

    # Observer infrastructure endpoints, measured with security off (no hand list).
    plain = dict(env)
    for key in ('ROS_SECURITY_ENABLE', 'ROS_SECURITY_KEYSTORE', 'ROS_SECURITY_STRATEGY'):
        plain.pop(key, None)
    process, log = start_observer(work, plain, {'mode': 'measure'}, 'measure')
    measured, _ = finish_observer(process, log, 30)
    endpoints = measured['endpoints']
    require(endpoints['publish'] and endpoints['reply'], f'observer endpoints not measured: {endpoints}')
    report['observer_infrastructure'] = endpoints

    targets = [f'/robot_{i}/{PACKAGE}_robot_{i}' for i in range(1, ROBOTS + 1)]
    observer_policy = work / 'observer_policy.xml'
    build_observer_policy(endpoints, [t + '/get_state' for t in targets + [f'/{PACKAGE}']], observer_policy)

    # Positive case: README commands under Enforce, fleet then bringup.
    keystore = keystore_for('positive', work, env, policies, observer_policy)
    secured = secure(env, keystore)
    # The observer starts first, so its /rosout subscription sees the robots start.
    observer, observer_log = start_observer(
        work, secured, {'mode': 'observe', 'targets': targets, 'ready': targets,
                        'ready_timeout': 60.0, 'deny': targets[0]}, 'observe_fleet')
    require(OVERRIDE not in proc_environ(observer.pid), 'observer inherited an enclave override')
    require(flag_value(proc_cmdline(observer.pid), '--enclave') == OBSERVER, 'observer enclave')
    process, log, assignments = start_launch(work, secured, commands, 'fleet.launch.py', 'fleet')
    try:
        seen = check_process_enclaves(process.pid, assignments, robots)
        result, observer_output = finish_observer(observer, observer_log, 120)
    finally:
        _, launch_output = stop_launch(process, log)
    states = result['states']
    require(all(states.get(t) == ACTIVE for t in targets),
            f'robots not ACTIVE under Enforce: {states}\n{launch_output}')
    require(all(any(t.split('/')[-1] in name for name in result['logged']) for t in targets),
            f'observer received no /rosout sample from every robot: {result["logged"]}')
    verdict, evidence = classify_change_state(result, targets[0], observer_output)
    report['cases']['positive_fleet'] = {'child_enclaves': seen, 'states': states,
                                         'change_state': verdict, 'evidence': evidence,
                                         'state_after': result.get('state_after')}
    require(verdict == 'DENIED', f'observer ChangeState was {verdict}: {evidence}\n{observer_output}')

    observer, observer_log = start_observer(
        work, secured, {'mode': 'observe', 'targets': [f'/{PACKAGE}'], 'ready': [f'/{PACKAGE}'],
                        'ready_timeout': 60.0}, 'observe_bringup')
    process, log, assignments = start_launch(work, secured, commands, 'bringup.launch.py', 'bringup')
    try:
        seen = check_process_enclaves(process.pid, assignments, [f'/{PACKAGE}'])
        result, _ = finish_observer(observer, observer_log, 90)
    finally:
        _, launch_output = stop_launch(process, log)
    require(result['states'].get(f'/{PACKAGE}') == ACTIVE,
            f'bringup node not ACTIVE under Enforce: {result["states"]}\n{launch_output}')
    report['cases']['positive_bringup'] = {'child_enclaves': seen, 'states': result['states']}

    # Negative control 1: one robot without its signed permissions fails alone.
    keystore = keystore_for('missing_permissions', work, env, policies, observer_policy)
    (keystore / 'enclaves' / robots[0].lstrip('/') / 'permissions.p7s').unlink()
    secured = secure(env, keystore)
    observer, observer_log = start_observer(
        work, secured, {'mode': 'observe', 'targets': targets, 'ready': targets[1:],
                        'ready_timeout': 60.0}, 'observe_missing')
    process, log, assignments = start_launch(work, secured, commands, 'fleet.launch.py', 'missing')
    try:
        launched(process.pid, 1)
        result, _ = finish_observer(observer, observer_log, 120)
    finally:
        launch_output, whole = stop_launch(process, log)
    require(result['states'].get(targets[1]) == ACTIVE, f'robot_2 not ACTIVE: {result["states"]}\n{whole}')
    require(result['states'].get(targets[0]) is None, f'robot_1 answered: {result["states"]}')
    # Before shutdown, only robot_1's process may have died, with a security diagnostic.
    died = re.findall(r'\[ERROR\] \[([^\]]+)\]: process has died.*', launch_output)
    died_lines = [line for line in launch_output.splitlines() if 'process has died' in line]
    require(len(died) == 1 and robots[0] + ' ' in died_lines[0] + ' ',
            f'expected only robot_1 to die:\n{launch_output}')
    diagnostics = [line for line in launch_output.splitlines()
                   if line.startswith(f'[{died[0]}]') and SECURITY_ERROR.search(line)]
    require(diagnostics, f'robot_1 failed without a security diagnostic:\n{launch_output}')
    report['cases']['missing_permissions'] = {'died': died_lines, 'diagnostic': diagnostics[0],
                                              'states': result['states']}

    # Negative control 2: an empty override and no --enclave selects "/", which
    # holds no identity: the node must refuse to start with a security error.
    keystore = keystore_for('no_enclave', work, env, policies, observer_policy)
    secured = dict(secure(env, keystore), **{OVERRIDE: ''})
    try:
        done = subprocess.run(['ros2', 'run', PACKAGE, f'{PACKAGE}_node'], env=secured,
                              capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise GateFailure('node without an enclave kept running under Enforce')
    output = done.stdout + done.stderr
    failures = [line.strip() for line in output.splitlines() if SECURITY_ERROR.search(line)]
    require(done.returncode != 0 and failures,
            f'node without an enclave: exit {done.returncode}\n{output}')
    report['cases']['no_enclave'] = {'returncode': done.returncode, 'diagnostic': failures[0]}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--observer', help=argparse.SUPPRESS)
    args, _ = parser.parse_known_args()
    if refused():
        return 1
    if args.observer:
        print(json.dumps(observer_main(args.observer)), flush=True)
        return 0
    sys.path.insert(0, str(ROOT / 'tests'))
    with tempfile.TemporaryDirectory(prefix='generated-sros2-') as temporary:
        try:
            report = gate(Path(temporary))
        except (GateFailure, subprocess.SubprocessError, OSError) as exc:
            print(f'FAIL: {exc}', flush=True)
            return 1
    print(json.dumps({'status': 'pass', 'scope': 'Generated SROS2 enclaves under Enforce',
                      **report}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
