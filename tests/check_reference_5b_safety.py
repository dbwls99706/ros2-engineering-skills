#!/usr/bin/env python3
"""Tier B node gate for 5b: watchdog, diagnostics and SROS2 claims on an isolated graph.

Every check uses mock topics in its own ROS_DOMAIN_ID; nothing actuates. The isolation is
the container of tests/run_ros2_tests.sh: tests/gate_isolation.py refuses a direct run.

1. system-bringup.md (R07): on Fast DDS and Cyclone DDS a requested-deadline event
   does not fire before the first sample, and fires after the publisher stops. The
   subscriber must have received samples, and an event counts as one after the stop only
   when the executor was idle since the last sample and the deadline has passed.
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
   /test/motion_permit; the probe enclave must initialise by itself (the probe command
   on a mock topic its policy allows); and Fast DDS must refuse the probe's local writer
   on rt/test/motion_permit by name. The documented isolation_verdict() must be DENIED:
   INCONCLUSIVE and DELIVERED fail. A keystore generated for another domain than the
   fence exports denies the control, so the check fails.
5. security.md (F03): a node initialises under Enforce from the rotation bundle, and
   fails to initialise from an enclave-only copy with dangling links because of the
   security files it misses.
"""

import json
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
from typing import NamedTuple, Optional

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.check_reference_5b_static import rotation_functions  # noqa: E402
from tests.doc_fences import fences  # noqa: E402
from tests.gate_isolation import refused  # noqa: E402
from tests.sros2_evidence import local_refusal, plain, security_directories  # noqa: E402
from tests.test_safety_reference import isolation_commands, isolation_setup, publication  # noqa: E402

DISTRO = os.environ.get('ROS_DISTRO', '')
PREFIX = Path('/opt/ros') / DISTRO
UNRELEASED = Path(os.environ.get('GATE_UNRELEASED', '/opt/ros2-test-unreleased.txt'))
DDS_RMWS = ['rmw_fastrtps_cpp', 'rmw_cyclonedds_cpp']
ENCLAVE = 'ROS_SECURITY_ENCLAVE_OVERRIDE'
PROBE_ALLOWED = '/test/probe_allowed'  # POLICY lets the probe publish this mock topic

DEADLINE = 0.2  # seconds, requested by the probe's subscription
DEADLINE_PROBE = r'''
import json, sys, time
import rclpy
from rclpy.duration import Duration
from rclpy.qos import QoSProfile, ReliabilityPolicy, qos_check_compatible
try:
    from rclpy.event_handler import SubscriptionEventCallbacks
except ImportError:  # Humble
    from rclpy.qos_event import SubscriptionEventCallbacks
from std_msgs.msg import Empty

rclpy.init()
node = rclpy.create_node('deadline_probe')
log = []  # (what, when the executor of this process handled it)
qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                 deadline=Duration(seconds=float(sys.argv[1])))
node.create_subscription(
    Empty, '/test/heartbeat', lambda message: log.append(('sample', time.monotonic())), qos,
    event_callbacks=SubscriptionEventCallbacks(deadline=lambda info: log.append(('event', time.monotonic()))))


def spin(seconds, publish=None):
    sent, end = [], time.monotonic() + seconds
    while time.monotonic() < end:
        if publish:
            publish(Empty())
            sent.append(time.monotonic())
        handled, start = len(log), time.monotonic()
        rclpy.spin_once(node, timeout_sec=0.05)
        # Waited to the timeout and handled nothing: nothing was pending at the start of the wait.
        if len(log) == handled and time.monotonic() - start >= 0.04:
            log.append(('idle', start))
    return sent


spin(1.2)
started = time.monotonic()
sent = spin(0.5, node.create_publisher(Empty, '/test/heartbeat', qos).publish)
stopped = time.monotonic()
spin(1.2)
compat, reason = qos_check_compatible(
    QoSProfile(depth=1), QoSProfile(depth=1, deadline=Duration(seconds=0.5)))
print(json.dumps({'log': log, 'sent': sent, 'started': started, 'stopped': stopped,
                  'compatibility': compat.name}))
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
        <topics publish="ALLOW">
          <topic>rosout</topic><topic>parameter_events</topic><topic>{allowed}</topic>
        </topics>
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


def judge_deadline(record):
    """(what is wrong or None, the facts) in the record that DEADLINE_PROBE printed.

    Times are those of the handling executor, not of DDS, so an event handled late can be an
    old one. It is new when an idle wait after the last sample showed that nothing was pending.
    """
    times = {what: [at for kind, at in record['log'] if kind == what] for what in ('sample', 'event', 'idle')}
    started, stopped, sent = record['started'], record['stopped'], record['sent']
    samples, events = times['sample'], times['event']
    received = [at for at in samples if started <= at <= stopped]
    early = [at for at in events if at < started]
    during = [at for at in events if started <= at <= stopped]
    # An event is right while publishing only when this process itself stalled past the deadline.
    gap = max((b - a for a, b in zip(sent, sent[1:] + [stopped])), default=0.0)
    last = max(samples, default=stopped)
    drained = min((at for at in times['idle'] if at >= last), default=None)
    after = [at for at in events if at > stopped]
    new = [at for at in after if drained is not None and at > drained and at >= last + DEADLINE]
    span = 'none' if not samples else '%.3f to %.3f s' % (min(samples) - started, last - started)
    facts = ('published=%d, received meanwhile=%d (samples at %s); events before publishing=%d, '
             'while publishing=%d (longest gap %.3f s), after stop=%d, of these new=%d; '
             'qos default-pub/500ms-sub=%s' % (len(sent), len(received), span, len(early), len(during), gap,
                                               len(after), len(new), record['compatibility']))
    for wrong, reason in (
            (early, 'an event came before the first sample'),
            (not received, 'the subscription received nothing while the publisher was publishing'),
            (during and gap < DEADLINE, 'an event came while samples arrived in time'),
            (drained is None, 'the executor was never idle after the last sample, so no event is known to be new'),
            (not new, 'no new event came after the deadline that follows the last sample'),
            (record['compatibility'] != 'ERROR', 'a default publisher satisfies a 500 ms deadline')):
        if wrong:
            return reason, facts
    return None, facts


def check_deadline_events():
    ok = True
    for index, rmw in enumerate(DDS_RMWS):
        result = subprocess.run([sys.executable, '-c', DEADLINE_PROBE, str(DEADLINE)],
                                capture_output=True, text=True, timeout=30,
                                env=env_for(71 + index, RMW_IMPLEMENTATION=rmw))
        if result.returncode == 0:
            wrong, facts = judge_deadline(json.loads(result.stdout.splitlines()[-1]))
        else:
            wrong, facts = 'the probe exited %d' % result.returncode, result.stdout + result.stderr
        print('%s %s: %s' % ('FAIL' if wrong else 'OK', rmw, facts))
        if wrong:
            print('  ' + wrong)
        ok = ok and wrong is None
    print('NOTE: the QoS result above is a QoS check only, never SROS2 evidence')
    return ok


def doc_python(file, marker):
    return next(f.code for f in fences('python', files=[file]) if marker in f.code)


def aggregated_level(echoed, item):
    """The level of an item in the first /diagnostics_agg message `ros2 topic echo` printed."""
    message = yaml.safe_load(echoed.split('\n---', 1)[0]) or {}
    return next((s['level'] for s in message.get('status', []) if s['name'].endswith('/' + item)), None)


def poll_failed(printed, item):
    """True when fleet_health_poll.py named this item, under any aggregator path, as ERROR/STALE."""
    reason = re.search(r'^ERROR/STALE: (.*)$', printed, re.M)
    return reason is not None and any(
        name == item or name.endswith('/' + item) for name in reason.group(1).split(', '))


def check_health_poll(work):
    item, stale_level = 'lidar_driver: scan', '\x03'  # DiagnosticStatus.STALE as echo prints the byte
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
        # The aggregator's first messages can predate the item, and the poll judges one
        # message, so it runs once echo has seen the item. With the type given, echo does
        # not depend on discovery to resolve it.
        for _ in range(3):
            echo = subprocess.run(['ros2', 'topic', 'echo', '/diagnostics_agg',
                                   'diagnostic_msgs/msg/DiagnosticArray', '--once'],
                                  capture_output=True, text=True, timeout=20, env=env)
            level = aggregated_level(echo.stdout, item)
            if level is not None:
                break
        judged = subprocess.run([sys.executable, str(poll)], capture_output=True, text=True,
                                timeout=20, env=env)
    finally:
        for process in (aggregator, stale):
            os.killpg(process.pid, signal.SIGINT)
        for process in (aggregator, stale):
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
    # Exit 1 is also what a crashed script returns: the poll must name the item it judged.
    named = poll_failed(judged.stdout, item)
    print('ros2 topic echo --once rc=%d (level of %r: %r); fleet_health_poll.py rc=%d: %s'
          % (echo.returncode, item, level, judged.returncode, judged.stdout.strip()))
    ok = echo.returncode == 0 and level == stale_level and judged.returncode == 1 and named
    if not ok:
        print(echo.stdout + echo.stderr + judged.stderr)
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
        if ENCLAVE not in env:
            print('FAIL: no %s for: %s' % (ENCLAVE, ' '.join(argv)))
            return None
    return observers[0], publishers[0], publishers[1]


class Run(NamedTuple):
    """A command under Enforce: exit code (None: not run), complete output, samples the observer got."""

    rc: Optional[int]
    output: str
    samples: int = 0


def run_secured(argv, env):
    """A command that does not end counts as 124, like timeout(1), and keeps its output."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=env)
    except subprocess.TimeoutExpired as expired:  # it holds bytes, or None for no output
        output = (expired.stdout or b'') + (expired.stderr or b'')
        return Run(124, output.decode(errors='replace'))
    return Run(done.returncode, done.stdout + done.stderr)


def identity_argv(probe_argv):
    """The probe's own command on the topic its policy allows, which nothing subscribes to."""
    topic = publication(probe_argv)[0]
    argv = [PROBE_ALLOWED if word == topic else word for word in probe_argv]
    argv[argv.index('-w') + 1] = '0'
    return argv


def judge_isolation(control_command, probe_command, environment, control, identity, probe):
    """(verdict, facts, refusal): the documented isolation_verdict() on what the runs showed.

    Commands are (env, argv) on top of environment. Security counts as valid for the probe
    only when its own enclave, not the control's, initialised and could publish.
    """
    (control_env, control_argv), (probe_env, probe_argv) = control_command, probe_command
    seen = dict(environment, **probe_env)
    directory = os.path.normpath('%s/enclaves%s' % (seen.get('ROS_SECURITY_KEYSTORE', ''), seen[ENCLAVE]))
    refusal = local_refusal(probe.output, 'writer', 'rt' + publication(probe_argv)[0])
    facts = {
        'control_delivered': control.rc == 0 and control.samples > 0,
        'same_environment': (control_argv == probe_argv
                             and dict(control_env, **{ENCLAVE: ''}) == dict(probe_env, **{ENCLAVE: ''})),
        'security_valid': (seen.get('ROS_SECURITY_ENABLE') == 'true'
                           and seen.get('ROS_SECURITY_STRATEGY') == 'Enforce'
                           and identity.rc == 0 and 'publishing #1' in identity.output
                           and security_directories(identity.output) == {directory}
                           and security_directories(probe.output) == {directory}),
        'probe_received': probe.samples > 0,
        # The CLI exits 1 on a refused publisher; 0 and 124 contradict the refusal.
        'denial_evidence': probe.rc == 1 and refusal is not None,
    }
    namespace = {}
    exec(compile(doc_python('safety-estop.md', 'def isolation_verdict('), 'isolation_verdict', 'exec'),
         namespace)
    return namespace['isolation_verdict'](**facts), facts, refusal


def check_sros2_denial(work):
    found = documented_isolation()
    if found is None:
        return False
    (observer_env, observer_argv, _), (control_env, control_argv, _), (probe_env, probe_argv, _) = found
    policy = POLICY.format(observer=observer_env[ENCLAVE], control=control_env[ENCLAVE],
                           probe=probe_env[ENCLAVE], allowed=PROBE_ALLOWED.lstrip('/'))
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
        control = run_secured(control_argv, dict(secure, **control_env))
        # Nothing is DENIED without the control, and a third hung command would use up the step limit.
        identity = (run_secured(identity_argv(probe_argv), dict(secure, **probe_env))
                    if control.rc != 124 else Run(None, 'not run: the control timed out'))
        time.sleep(1.0)
        after_control = samples()
        probe = run_secured(probe_argv, dict(secure, **probe_env))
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
    runs = {'control': control._replace(samples=after_control), 'identity': identity,
            'probe': probe._replace(samples=after_probe - after_control)}
    verdict, facts, refusal = judge_isolation((control_env, control_argv), (probe_env, probe_argv),
                                              secure, **runs)
    print('SROS2 probe (documented commands): %s; %s; verdict=%s' % (
        ', '.join('%s rc=%s samples=%d' % (name, run.rc, run.samples) for name, run in runs.items()),
        ' '.join('%s=%s' % fact for fact in facts.items()), verdict))
    print('SROS2 refusal of the probe: %s' % (refusal or 'none'))
    ok = verdict == 'DENIED'
    outputs = {name: run.output for name, run in runs.items()}
    outputs['observer'] = ''.join(lines)
    for name in ['probe'] if ok else outputs:  # complete: the evidence can stand anywhere in it
        print('--- %s output ---\n%s\n--- end of %s output ---' % (name, plain(outputs[name]).strip(), name))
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
        results[name] = run
        print('Enforce init from %s: rc=%d' % (name, run.returncode))
    # Only this error is about the dangling links; a wrong path or a crash also exits non-zero.
    missing = next((line.strip() for line in results['enclave-only'].stderr.splitlines()
                    if "couldn't find all security files" in line), None)
    print('Enforce refusal of the enclave-only copy: %s' % (missing or 'none'))
    ok = results['bundle'].returncode == 0 and results['enclave-only'].returncode != 0 and missing is not None
    if not ok:
        for name, run in results.items():
            print('--- %s output ---\n%s\n--- end of %s output ---' % (name, run.stdout + run.stderr, name))
    print('%s: rotation bundle under Enforce' % ('OK' if ok else 'FAIL'))
    return ok


def main():
    # gate_or_skip sends stdout to a file and ends a slow gate with SIGTERM: keep what it printed.
    sys.stdout.reconfigure(line_buffering=True)
    if refused():
        return 1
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
