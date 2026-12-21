#!/usr/bin/env python3
"""Tier B node gate for 5b: watchdog, diagnostics and SROS2 claims on an isolated graph.

Every check uses mock topics in its own ROS_DOMAIN_ID; nothing actuates.

1. system-bringup.md (R07): on Fast DDS and Cyclone DDS a requested-deadline event
   does not fire before the first sample, and fires after the publisher stops.
2. safety-estop.md (R08): a publisher with default QoS and a subscriber requesting a
   500 ms deadline are QoS-incompatible on DDS RMWs. QoS only: this is never
   recorded as SROS2 evidence.
3. system-bringup.md (ADJ-4): with a STALE item, `ros2 topic echo --once` exits 0
   and the documented fleet_health_poll.py exits 1.
4. safety-estop.md (F02): the isolation fence runs as written. Its exports and keystore
   generation run in bash, in their order, from a shell that has chosen no domain yet
   and holds a $TEST_KEYSTORE generated there; then the `ros2 topic` observer, control
   and probe commands run (enclave from ROS_SECURITY_ENCLAVE_OVERRIDE) under Enforce in
   the environment the fence left. The authorized control must deliver on
   /test/motion_permit, the probe enclave must not, and the documented
   isolation_verdict() is DENIED or INCONCLUSIVE, never DELIVERED. A keystore generated
   for another domain than the fence exports denies the control, so the check fails.
5. security.md (F03): a node initialises under Enforce from the rotation bundle, and
   fails to initialise from an enclave-only copy with dangling links.
"""

import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.check_reference_5b_static import rotation_functions  # noqa: E402
from tests.doc_fences import fences  # noqa: E402
from tests.test_safety_reference import isolation_commands, isolation_setup  # noqa: E402

DISTRO = os.environ.get('ROS_DISTRO', '')
PREFIX = Path('/opt/ros') / DISTRO
UNRELEASED = Path(os.environ.get('GATE_UNRELEASED', '/opt/ros2-test-unreleased.txt'))
DDS_RMWS = ['rmw_fastrtps_cpp', 'rmw_cyclonedds_cpp']

DEADLINE_PROBE = r'''
import sys, time
import rclpy
from rclpy.duration import Duration
from rclpy.qos import QoSProfile, ReliabilityPolicy, QoSCompatibility, qos_check_compatible
try:
    from rclpy.event_handler import SubscriptionEventCallbacks
except ImportError:  # Humble
    from rclpy.qos_event import SubscriptionEventCallbacks
from std_msgs.msg import Empty

rclpy.init()
node = rclpy.create_node('deadline_probe')
events = []
qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE, deadline=Duration(seconds=0.2))
node.create_subscription(Empty, '/test/heartbeat', lambda m: None, qos,
                         event_callbacks=SubscriptionEventCallbacks(deadline=events.append))
end = time.monotonic() + 1.2
while time.monotonic() < end:
    rclpy.spin_once(node, timeout_sec=0.05)
before = len(events)
publisher = node.create_publisher(Empty, '/test/heartbeat', qos)
end = time.monotonic() + 0.5
while time.monotonic() < end:
    publisher.publish(Empty())
    rclpy.spin_once(node, timeout_sec=0.05)
after_start = len(events)
end = time.monotonic() + 1.2
while time.monotonic() < end:
    rclpy.spin_once(node, timeout_sec=0.05)
after_stop = len(events)
compat, reason = qos_check_compatible(
    QoSProfile(depth=1), QoSProfile(depth=1, deadline=Duration(seconds=0.5)))
print('events before first sample=%d, while publishing=%d, after stop=%d; '
      'qos default-pub/500ms-sub=%s' % (before, after_start, after_stop, compat.name))
ok = before == 0 and after_stop > after_start and compat == QoSCompatibility.ERROR
sys.exit(0 if ok else 1)
'''

POLICY = '''<?xml version="1.0" encoding="UTF-8"?>
<policy version="0.2.0">
  <enclaves>
    <enclave path="{observer}">
      <profiles><profile ns="/" node="observer">
        <topics publish="ALLOW" subscribe="ALLOW"><topic>*</topic></topics>
        <services reply="ALLOW" request="ALLOW"><service>*</service></services>
      </profile></profiles>
    </enclave>
    <enclave path="{control}">
      <profiles><profile ns="/" node="control">
        <topics publish="ALLOW" subscribe="ALLOW"><topic>*</topic></topics>
        <services reply="ALLOW" request="ALLOW"><service>*</service></services>
      </profile></profiles>
    </enclave>
    <enclave path="{probe}">
      <profiles><profile ns="/" node="probe">
        <topics publish="ALLOW"><topic>rosout</topic><topic>parameter_events</topic></topics>
        <topics subscribe="ALLOW"><topic>*</topic></topics>
        <services reply="ALLOW" request="ALLOW"><service>*</service></services>
      </profile></profiles>
    </enclave>
  </enclaves>
</policy>
'''


def env_for(domain, **extra):
    env = dict(os.environ, ROS_DOMAIN_ID=str(domain), ROS_LOCALHOST_ONLY='1',
               ROS_AUTOMATIC_DISCOVERY_RANGE='LOCALHOST', PYTHONUNBUFFERED='1')
    env.pop('ROS_SECURITY_ENABLE', None)
    env.update(extra)
    return env


def check_deadline_events():
    ok = True
    for index, rmw in enumerate(DDS_RMWS):
        result = subprocess.run([sys.executable, '-c', DEADLINE_PROBE], capture_output=True,
                                text=True, timeout=30,
                                env=env_for(71 + index, RMW_IMPLEMENTATION=rmw))
        print('%s %s: %s%s' % ('OK' if result.returncode == 0 else 'FAIL', rmw,
                               result.stdout.strip(), result.stderr[-800:] if result.returncode else ''))
        ok = ok and result.returncode == 0
    print('NOTE: the QoS result above is a QoS check only, never SROS2 evidence')
    return ok


def doc_python(file, marker):
    return next(f.code for f in fences('python', files=[file]) if marker in f.code)


def check_health_poll(work):
    params = work / 'diagnostics.yaml'
    params.write_text('analyzers:\n  ros__parameters:\n    path: robot\n    sensors:\n'
                      '      type: diagnostic_aggregator/GenericAnalyzer\n      path: sensors\n'
                      "      contains: ['lidar']\n")
    poll = work / 'fleet_health_poll.py'
    poll.write_text(doc_python('system-bringup.md', 'def verdict('))
    env = env_for(74)
    aggregator = subprocess.Popen(['ros2', 'run', 'diagnostic_aggregator', 'aggregator_node',
                                   '--ros-args', '--params-file', str(params)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                                  start_new_session=True)
    stale = subprocess.Popen([sys.executable, '-c', r'''
import time, rclpy
from diagnostic_msgs.msg import DiagnosticArray, DiagnosticStatus
rclpy.init(); node = rclpy.create_node('stale_lidar')
pub = node.create_publisher(DiagnosticArray, '/diagnostics', 10)
while True:
    pub.publish(DiagnosticArray(status=[DiagnosticStatus(
        name='lidar_driver: scan', level=DiagnosticStatus.STALE, message='no scan')]))
    rclpy.spin_once(node, timeout_sec=0.2)
'''], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    try:
        time.sleep(2.0)
        judged = subprocess.run([sys.executable, str(poll)], capture_output=True, text=True,
                                timeout=20, env=env)
        # With the type given, echo does not depend on discovery to resolve it; the
        # aggregator is already publishing the STALE item the poll just judged.
        echo = subprocess.run(['ros2', 'topic', 'echo', '/diagnostics_agg',
                               'diagnostic_msgs/msg/DiagnosticArray', '--once'],
                              capture_output=True, text=True, timeout=20, env=env)
    finally:
        for process in (aggregator, stale):
            os.killpg(process.pid, signal.SIGINT)
        for process in (aggregator, stale):
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
    stale_seen = 'lidar_driver' in echo.stdout
    print('ros2 topic echo --once rc=%d (STALE item in output: %s); fleet_health_poll.py rc=%d: %s'
          % (echo.returncode, stale_seen, judged.returncode, judged.stdout.strip()))
    if echo.returncode != 0 or not stale_seen:
        print(echo.stdout[-800:] + echo.stderr[-800:])
    ok = echo.returncode == 0 and stale_seen and judged.returncode == 1
    print('%s: health poll' % ('OK' if ok else 'FAIL'))
    return ok


def documented_isolation():
    """The observer (background echo), control and probe commands from safety-estop.md."""
    commands = isolation_commands()
    observers = [c for c in commands if c[2] and 'echo' in c[1]]
    publishers = [c for c in commands if not c[2] and 'pub' in c[1]]
    if len(observers) != 1 or len(publishers) != 2:
        print('FAIL: expected one background echo and two pub commands, got %r' % (commands,))
        return None
    for env, argv, _ in commands:
        if 'ROS_SECURITY_ENCLAVE_OVERRIDE' not in env:
            print('FAIL: no ROS_SECURITY_ENCLAVE_OVERRIDE for: %s' % ' '.join(argv))
            return None
    return observers[0], publishers[0], publishers[1]


def check_sros2_denial(work):
    found = documented_isolation()
    if found is None:
        return False
    (observer_env, observer_argv, _), (control_env, control_argv, _), (probe_env, probe_argv, _) = found
    enclave = 'ROS_SECURITY_ENCLAVE_OVERRIDE'
    policy = POLICY.format(observer=observer_env[enclave], control=control_env[enclave],
                           probe=probe_env[enclave])
    setup = isolation_setup()
    # The fence names its policy copy; give it the mock policy under that name.
    names = sorted({w for w in setup.split() if w.endswith('.xml')}) or ['policy.xml']
    for name in names:
        (work / name).write_text(policy)
    # The shell before the fence: no domain chosen, and a test keystore generated there.
    base = env_for(76, RMW_IMPLEMENTATION='rmw_fastrtps_cpp', HOME=str(work))
    base.pop('ROS_DOMAIN_ID')
    premade = work / 'premade-keystore'
    generated = subprocess.run(['ros2', 'security', 'generate_artifacts', '-k', str(premade),
                                '-p', str(work / names[0])],
                               capture_output=True, text=True, timeout=90, env=base, cwd=work)
    if generated.returncode != 0:
        print('FAIL: generate_artifacts: ' + generated.stdout + generated.stderr)
        return False
    # The fence's own output goes to stderr; stdout carries only the resulting environment.
    ran = subprocess.run(['bash', '-c', 'set -euo pipefail\n{\n%s\n} >&2\nenv -0\n' % setup],
                         capture_output=True, text=True, timeout=120, cwd=work,
                         env=dict(base, TEST_KEYSTORE=str(premade)))
    if ran.returncode != 0:
        print('FAIL: the fence setup failed:\n' + setup + ran.stderr)
        return False
    secure = dict(entry.partition('=')[::2] for entry in ran.stdout.split('\0') if '=' in entry)
    keystore = Path(secure.get('ROS_SECURITY_KEYSTORE', ''))
    governance = keystore / 'enclaves/governance.xml'
    keystore_domain = (re.findall(r'<id>(\d+)</id>', governance.read_text())
                       if governance.is_file() else ['none'])
    print('SROS2 probe: graph domain %s, keystore generated for domain %s'
          % (secure.get('ROS_DOMAIN_ID', '0'), ','.join(keystore_domain)))
    observer = subprocess.Popen(observer_argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, env=dict(secure, **observer_env), start_new_session=True)
    lines = []
    reader = threading.Thread(target=lambda: lines.extend(observer.stdout), daemon=True)
    reader.start()

    def samples():
        return sum(1 for line in list(lines) if line.startswith('data:'))

    try:
        time.sleep(3.0)
        control = subprocess.run(control_argv, capture_output=True, text=True, timeout=30,
                                 env=dict(secure, **control_env))
        time.sleep(1.0)
        after_control = samples()
        probe = subprocess.run(probe_argv, capture_output=True, text=True, timeout=30,
                               env=dict(secure, **probe_env))
        time.sleep(1.0)
        after_probe = samples()
    finally:
        os.killpg(observer.pid, signal.SIGINT)
        try:
            observer.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(observer.pid, signal.SIGKILL)
            observer.wait()
        reader.join(timeout=5)
        # `ros2 topic echo` may have spawned a ros2 daemon in this domain.
        subprocess.run(['ros2', 'daemon', 'stop'], capture_output=True, text=True, timeout=30,
                       env=dict(secure, **observer_env))
    control_delivered = control.returncode == 0 and after_control >= 1
    probe_output = probe.stdout + probe.stderr
    namespace = {}
    exec(compile(doc_python('safety-estop.md', 'def isolation_verdict('), 'isolation_verdict', 'exec'),
         namespace)
    creation_refused = probe.returncode not in (0, 124)  # 124: timeout(1) expired
    security_words = any(w in probe_output.lower() for w in ('security', 'permission', 'access'))
    probe_received = after_probe > after_control
    verdict = namespace['isolation_verdict'](
        control_delivered=control_delivered, same_environment=True,
        security_valid=control.returncode == 0, probe_received=probe_received,
        denial_evidence=creation_refused and security_words)
    print('SROS2 probe (documented commands): control rc=%d samples=%d; probe rc=%d samples=%d '
          'creation_refused=%s evidence_words=%s verdict=%s'
          % (control.returncode, after_control, probe.returncode, after_probe - after_control,
             creation_refused, security_words, verdict))
    if not control_delivered:
        print('control output: ' + (control.stdout + control.stderr).strip()[-600:])
        print('observer output: ' + ''.join(lines).strip()[-600:])
    print('probe output: ' + probe_output.strip()[-600:])
    ok = control_delivered and verdict != namespace['DELIVERED']
    print('%s: SROS2 isolation verdict' % ('OK' if ok else 'FAIL'))
    return ok


def check_bundle_enforce(work):
    keystore = work / 'rotation-keystore'
    base = env_for(78, RMW_IMPLEMENTATION='rmw_fastrtps_cpp', HOME=str(work))
    subprocess.run(['ros2', 'security', 'create_keystore', str(keystore)], check=True,
                   capture_output=True, text=True, timeout=60, env=base)
    subprocess.run(['ros2', 'security', 'create_enclave', str(keystore), '/fleet/robot_a/driver'],
                   check=True, capture_output=True, text=True, timeout=60, env=base)
    script = 'set -euo pipefail\nSTAGING=%s\n%s\nbundle_for_robot %s /fleet/robot_a/driver\n' % (
        keystore, rotation_functions(), work / 'bundle')
    built = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=60)
    if built.returncode != 0:
        print('FAIL: bundle_for_robot: ' + built.stderr)
        return False
    only = work / 'enclave-only/enclaves/fleet/robot_a/driver'
    only.parent.mkdir(parents=True)
    shutil.copytree(keystore / 'enclaves/fleet/robot_a/driver', only, symlinks=True)
    init = 'import rclpy; rclpy.init(); n = rclpy.create_node("driver"); n.destroy_node(); rclpy.shutdown()'
    results = {}
    for name, root in (('bundle', work / 'bundle'), ('enclave-only', work / 'enclave-only')):
        env = dict(base, ROS_SECURITY_ENABLE='true', ROS_SECURITY_STRATEGY='Enforce',
                   ROS_SECURITY_KEYSTORE=str(root))
        run = subprocess.run([sys.executable, '-c', init, '--ros-args', '--enclave',
                              '/fleet/robot_a/driver'], capture_output=True, text=True,
                             timeout=30, env=env)
        results[name] = run.returncode
        print('Enforce init from %s: rc=%d %s' % (name, run.returncode,
                                                  (run.stderr.strip().splitlines() or [''])[-1][:200]))
    ok = results['bundle'] == 0 and results['enclave-only'] != 0
    print('%s: rotation bundle under Enforce' % ('OK' if ok else 'FAIL'))
    return ok


def main():
    if not DISTRO or not PREFIX.is_dir():
        print('FAIL: source a ROS distribution first')
        return 1
    for package in ('diagnostic_aggregator', 'sros2'):
        if not (PREFIX / 'share' / package).is_dir():
            apt = 'ros-%s-%s' % (DISTRO, package.replace('_', '-'))
            if UNRELEASED.is_file() and apt in UNRELEASED.read_text().split():
                print('SKIP: unreleased %s' % apt)
                return 77
            print('FAIL: %s is not installed and not recorded as unreleased' % package)
            return 1
    work = Path(tempfile.mkdtemp(prefix='5b-safety-'))
    try:
        results = [check_deadline_events(), check_health_poll(work),
                   check_sros2_denial(work), check_bundle_enforce(work)]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if all(results) else 1


if __name__ == '__main__':
    sys.exit(main())
