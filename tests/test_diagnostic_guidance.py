"""Guidance regressions and a synthetic counterexample, not model evaluation."""

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from tests.doc_fences import fences, join_continuations

ROOT = Path(__file__).resolve().parents[1]


def read(relative):
    return (ROOT / relative).read_text(encoding='utf-8')


def test_self_built_diagnostics_have_control_and_claim_boundaries():
    body = read('SKILL.md')
    detail = read('references/evidence-progression.md')
    assert 'Validate self-built diagnostics with positive controls' in body
    for required in ('positive controls', 'negative controls',
                     'not independent physical ground truth',
                     'Missing or failing controls',
                     'not "no observation exists."',
                     'does not by itself prove the opposite'):
        assert required in detail


def test_rejected_changes_retain_requirement_and_preservation_metrics():
    detail = read('references/evidence-progression.md')
    decision = detail.split('### Accepted and rejected changes', 1)[1].split('## 2.', 1)[0]
    for required in ('denominator', 'preservation constraints', 'wrong quantity',
                     'independent confirmation data', 'earlier result'):
        assert required in decision


def test_offline_route_is_scoped_and_compares_actual_artifacts():
    assert '| Offline ROS map/bag post-processing, saved artifact lineage |' in read('SKILL.md')
    detail = read('references/artifact-lineage.md')
    for required in ('not a general data-platform architecture',
                     'Backend execution is not artifact adoption',
                     '`A - B` and `B - A`', 'multiset',
                     'do not prove ancestry', 'not every',
                     'do not label approximate agreement as exact reproduction'):
        assert required.lower() in detail.lower()


def test_offline_claims_and_retractions_do_not_change_reporting_contract():
    body = read('SKILL.md')
    detail = read('references/evidence-progression.md')
    assert 'an optional report shape' in body
    assert 'Do not force those claims onto a hardware-readiness ladder' in body
    for required in ('Retracted:', 'Affected conclusions:', 'Remaining:',
                     'not a mandatory output schema', 'not a hook JSON change'):
        assert required in detail


def test_subset_proof_requires_more_than_a_set_only_flag():
    detail = read('references/artifact-lineage.md')
    for required in ('fixed per-input contributions',
                     'monotone function of that state',
                     'whole path', 'prefix tests may still'):
        assert required in detail
    blocks = re.findall(r'```python\n(.*?)\n```', detail, re.DOTALL)
    assert len(blocks) == 1
    namespace = {}
    exec(compile(blocks[0], 'artifact-lineage.md:counterexample', 'exec'), namespace)
    accumulate = namespace['accumulate_hits']
    assert accumulate([0, 4, 5]) == {0}
    assert accumulate([4, 5]) == {4, 5}
    assert accumulate([4, 0, 5]) == {4, 5}


@pytest.mark.parametrize('case_id', [
    'diagnostic-controls', 'artifact-adoption', 'subset-semantics', 'rejected-metric',
    'blank-replay', 'zero-readings',
])
def test_preregistered_review_cases_are_complete_without_fabricated_results(case_id):
    suite = json.loads(read('evals/diagnostic_review_suite.json'))
    assert suite['schema_version'] == 1 and suite['trials'] == 3
    assert 'not model results' in suite['purpose']
    cases = suite['cases']
    assert len({case['id'] for case in cases}) == len(cases) == 6
    case = next(case for case in cases if case['id'] == case_id)
    assert len(case['criteria']) >= 4
    assert all(isinstance(item, str) and item.strip() for item in case['criteria'])
    assert not ({'result', 'score', 'pass_rate', 'captures'} & set(case))
    prompt = (ROOT / 'evals' / case['prompt']).resolve()
    assert prompt.is_relative_to(ROOT / 'evals' / 'diagnostics' / 'prompts')
    assert prompt.is_file() and 'synthetic' in prompt.read_text(encoding='utf-8')


def blank_display_section():
    detail = read('references/debugging.md')
    return detail.split('### Blank display or empty replay', 1)[1].split('## 10. Quick CLI reference', 1)[0]


def test_blank_display_is_routed_and_walked_in_order():
    assert 'a blank RViz display or empty replay | `references/debugging.md` |' in read('SKILL.md')
    assert 'Walk "Blank display or empty replay" below' in read('references/debugging.md')
    section = blank_display_section()
    steps = re.findall(r'^\*\*(\d)\. ', section, re.MULTILINE)
    assert steps == ['1', '2', '3', '4', '5', '6']
    for required in ('stop at the first step that fails', 'no motion command is needed',
                     'none of the steps needs the viewer', 'Report the first step that failed'):
        assert required in section


def test_blank_display_tells_look_alike_causes_apart():
    section = blank_display_section()
    for required in (
            # what was drawn is not what the process returned
            'a process that exits normally has not thereby drawn', 'open a saved frame',
            # a silent CLI subscriber is not an absent publisher
            'A CLI subscriber is a subscriber with a QoS of its own',
            'hz` takes them on Kilted and Lyrical and not on Humble or Jazzy',
            # the display's status is not the evidence
            "The display's own status is not this evidence", 'offering\nincompatible QoS',
            # recorded QoS is not what the player offers
            'That compares what was recorded, not what the player offers',
            '`--qos-profile-overrides-path` comes first',
            'a player that reads\nthe recorded profiles offers them only when',
            'falls back\nto its default publisher profile when they differ',
            'refused such a bag with `Exception on parsing info file`',
            # latest transform is not the transform at the stamp
            'a latest transform can exist while there is none at the time the message',
            '`std::stof`', 'hand `header.stamp` to the buffer unchanged',
            'Message Filter dropping message',
            # a stamp of 0 is not a lookup at a stamp, and a clock that stood
            # still is not a topic that is silent
            'tf2 answers time 0 with the latest transform',
            'They are left out of the lookup at the message stamp',
            '`/clock` not being received and a paused replay look the same here',
            'It is reported whether or not ROS time moves',
            'clock=Clock(clock_type=ClockType.STEADY_TIME)',
            # one clock, and a latched message for a late subscriber
            'only when the subscriber requests\nTRANSIENT_LOCAL', 'only while the player is running',
            # the recording
            'only if the point cloud, or the data it is computed\nfrom, was recorded'):
        assert required in section, required


def test_blank_display_fixes_no_default_and_needs_no_viewer():
    section = blank_display_section()
    commands = '\n'.join(re.findall(r'```bash\n(.*?)```', section, re.DOTALL))
    for forbidden in ('ROS_DOMAIN_ID', 'RMW_IMPLEMENTATION', 'rviz2', 'foxglove', 'ros2 topic pub',
                      'ros2 action send_goal', 'ros2 service call', 'ros2 param set', 'cmd_vel'):
        assert forbidden not in commands, forbidden
    for line in commands.splitlines():
        if line.startswith(('ros2 topic info', 'ros2 topic echo', 'ros2 bag info')):
            assert '<topic>' in line or '<bag>' in line or '/tf_static' in line, line


def _run_stamp_lookup_example():
    """The example of the section, run with stand-in modules.

    Returns the node, its sample callback, the log, the lookups made and a
    switch for the node's clock."""
    import sys
    import types

    section = blank_display_section()
    (source,) = re.findall(r'```python\n(.*?)```', section, re.DOTALL)
    logged, calls = [], []
    ros_time = [100]

    class Logger:
        def info(self, text):
            logged.append(('info', text))

        def warning(self, text):
            logged.append(('warning', text))

    class Clock:
        def __init__(self, *, clock_type=None):
            self.clock_type = clock_type

        def now(self):
            return ros_time[0]

    class Node:
        def __init__(self, name):
            self.timers = []

        def create_subscription(self, *args):
            self.callback = args[2]

        def create_timer(self, period, callback, clock=None):
            self.timers.append((period, callback, clock))

        def get_clock(self):
            return Clock(clock_type='ros')

        def get_logger(self):
            return Logger()

    class TransformException(Exception):
        pass

    class Buffer:
        def lookup_transform(self, target, source, stamp):
            calls.append((target, source, stamp.nanoseconds))
            if stamp.nanoseconds == 999:
                raise TransformException('Lookup would require extrapolation into the future')

    def module(name, **members):
        mod = types.ModuleType(name)
        vars(mod).update(members)
        return mod

    def from_msg(stamp):
        return types.SimpleNamespace(nanoseconds=stamp)

    spun = []
    stand_ins = {
        'rclpy': module('rclpy', init=lambda: None, spin=spun.append),
        'rclpy.clock': module('rclpy.clock', Clock=Clock,
                              ClockType=types.SimpleNamespace(STEADY_TIME='steady')),
        'rclpy.node': module('rclpy.node', Node=Node),
        'rclpy.qos': module('rclpy.qos', qos_profile_sensor_data=object()),
        'rclpy.time': module('rclpy.time', Time=types.SimpleNamespace(from_msg=from_msg)),
        'tf2_ros': module('tf2_ros', Buffer=Buffer, TransformException=TransformException,
                          TransformListener=lambda buffer, node: None),
        'sensor_msgs': module('sensor_msgs'),
        'sensor_msgs.msg': module('sensor_msgs.msg', PointCloud2=object),
    }
    saved = {name: sys.modules.get(name) for name in stand_ins}
    sys.modules.update(stand_ins)
    try:
        exec(compile(source, 'debugging.md:stamp_check', 'exec'), {'__name__': 'stamp_check'})
    finally:
        for name, old in saved.items():
            if old is None:
                del sys.modules[name]
            else:
                sys.modules[name] = old
    (node,) = spun
    ((period, check, clock),) = node.timers
    assert period == 1.0
    # The sample period runs on a steady clock, not on the node's ROS clock.
    assert clock is not None and clock.clock_type == 'steady'

    def sample(*stamps, advance=True):
        """One period: the messages that arrive in it, then the check."""
        import types as _types
        for stamp in stamps:
            header = _types.SimpleNamespace(frame_id='lidar', stamp=stamp)
            node.callback(_types.SimpleNamespace(header=header))
        if advance:
            ros_time[0] += 1
        del logged[:], calls[:]
        check()
        return list(logged), list(calls)

    return sample


CLOCK_STOOD = ('warning', 'ROS time did not change during the last sample period')
NO_MESSAGE = ('info', 'no message on /points during the last sample period')


def test_stamp_lookup_example_looks_a_stamp_up_one_period_after_it_arrived():
    sample = _run_stamp_lookup_example()
    said, looked = sample(5, 999)
    assert said == [] and looked == []            # not looked up at once
    said, looked = sample(7)
    assert looked == [('map', 'lidar', 5), ('map', 'lidar', 999)]
    assert said[0] == ('info', 'transform at the message stamp: 1 of 2')
    assert said[1][0] == 'warning' and 'extrapolation into the future' in said[1][1]
    said, looked = sample()
    assert said == [NO_MESSAGE, ('info', 'transform at the message stamp: 1 of 1')]
    assert sample() == ([NO_MESSAGE], [])


def test_stamp_lookup_example_leaves_stamp_zero_out_of_the_count():
    """tf2 answers time 0 with the latest transform, so a message without a
    stamp is neither looked up nor counted as found."""
    sample = _run_stamp_lookup_example()
    sample(0, 0, 5)
    said, looked = sample(0)
    assert looked == [('map', 'lidar', 5)]
    assert said == [('info', 'transform at the message stamp: 1 of 1'),
                    ('info', 'stamp 0: 2, left out of the lookup')]
    said, looked = sample(6)
    assert looked == [] and said == [('info', 'stamp 0: 1, left out of the lookup')]


def test_stamp_lookup_example_tells_a_clock_that_stood_from_a_topic_that_is_silent():
    """The two are reported apart, and each whether or not the other holds."""
    sample = _run_stamp_lookup_example()
    # ROS time stands still and nothing arrives.
    assert sample(advance=False) == ([CLOCK_STOOD, NO_MESSAGE], [])
    # ROS time stands still while messages keep arriving: both the warning
    # and the lookups.
    sample(5, advance=False)
    said, looked = sample(6, advance=False)
    assert said == [CLOCK_STOOD, ('info', 'transform at the message stamp: 1 of 1')]
    assert looked == [('map', 'lidar', 5)]
    # ROS time moves and nothing arrives: only the silent topic.
    said, looked = sample()
    assert said == [NO_MESSAGE, ('info', 'transform at the message stamp: 1 of 1')]
    assert sample() == ([NO_MESSAGE], [])
    # ROS time moves and messages arrive: neither.
    sample(8)
    assert sample(9) == ([('info', 'transform at the message stamp: 1 of 1')],
                         [('map', 'lidar', 8)])


# --- 5b: fleet health poll in references/system-bringup.md (diagnostic_aggregator) ---
# diagnostic_msgs/DiagnosticStatus declares `byte level` and byte constants OK=0,
# WARN=1, ERROR=2, STALE=3 (common_interfaces 4.9.2 DiagnosticStatus.msg L4-10);
# rosidl maps `byte` to Python bytes, so rclpy levels are b'\x00'..b'\x03'.
DIAGNOSTIC_LEVELS = {'OK': b'\x00', 'WARN': b'\x01', 'ERROR': b'\x02', 'STALE': b'\x03'}


def _diagnostic_stub_modules():
    import types

    class DiagnosticStatus:
        def __init__(self, name='', level=b'\x00'):
            self.name = name
            self.level = level

    for constant, value in DIAGNOSTIC_LEVELS.items():
        setattr(DiagnosticStatus, constant, value)

    class DiagnosticArray:
        def __init__(self, status=()):
            self.status = list(status)

    msg = types.ModuleType('diagnostic_msgs.msg')
    msg.DiagnosticStatus = DiagnosticStatus
    msg.DiagnosticArray = DiagnosticArray
    package = types.ModuleType('diagnostic_msgs')
    package.msg = msg
    rclpy = types.ModuleType('rclpy')
    return {'diagnostic_msgs': package, 'diagnostic_msgs.msg': msg, 'rclpy': rclpy}


def _health_poll_fence():
    for fence in fences('python', files=['system-bringup.md']):
        if 'def verdict(' in fence.code and 'diagnostic_msgs' in fence.code:
            return fence
    raise AssertionError('system-bringup.md shows no executable fleet health verdict; '
                         '`ros2 topic echo --once` exits 0 whatever the levels are')


def _load_health_poll(monkeypatch, transform=None):
    import ast
    import sys
    modules = _diagnostic_stub_modules()
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    fence = _health_poll_fence()
    tree = ast.parse(fence.code, filename=fence.where)
    if transform is not None:
        tree = ast.fix_missing_locations(transform.visit(tree))
    namespace = {'__name__': 'fleet_health_poll'}
    exec(compile(tree, fence.where, 'exec'), namespace)
    return namespace, modules


def _array(namespace, *levels):
    import sys
    status_type = sys.modules['diagnostic_msgs.msg'].DiagnosticStatus
    statuses = [status_type('robot/item%d' % index, DIAGNOSTIC_LEVELS.get(level, level))
                for index, level in enumerate(levels)]
    return sys.modules['diagnostic_msgs.msg'].DiagnosticArray(statuses)


UNKNOWN = b'\x04'  # not a level of DiagnosticStatus


@pytest.mark.parametrize('levels, expected, named', [
    (('OK', 'OK'), 0, ()),
    (('OK', 'WARN', 'OK'), 0, ()),
    (('WARN',), 0, ()),
    (('OK', 'STALE'), 1, (1,)),          # one stale leaf, not only the top level
    (('WARN', 'ERROR', 'OK'), 1, (1,)),
    (('ERROR', 'OK', 'STALE'), 1, (0, 2)),
    (('ERROR', UNKNOWN), 1, (0,)),       # a known failure is not hidden by an unknown level
    ((UNKNOWN, 'STALE'), 1, (1,)),
    ((), 2, ()),
    ((UNKNOWN,), 2, (0,)),
    (('OK', UNKNOWN, 'WARN'), 2, (1,)),
    (('OK', b''), 2, (1,)),
])
def test_agg_verdict_handles_bytes_levels(monkeypatch, levels, expected, named):
    namespace, _ = _load_health_poll(monkeypatch)
    code, reason = namespace['verdict'](_array(namespace, *levels))
    assert code == expected
    assert re.findall(r'robot/item(\d+)', reason) == [str(index) for index in named]
    assert namespace['verdict'](None)[0] == 2


def test_agg_verdict_int_literal_control_misses_stale(monkeypatch):
    # Control, independent of the reference: a judge that compares levels with
    # integer literals (a common port from C++) never matches bytes levels, so a
    # STALE entry passes. This is what the bytes-level stub must expose.
    import sys
    for name, module in _diagnostic_stub_modules().items():
        monkeypatch.setitem(sys.modules, name, module)
    namespace = {}
    exec(compile('from diagnostic_msgs.msg import DiagnosticStatus  # noqa: F401\n'
                 'def verdict(message):\n'
                 '    return 1 if any(s.level in (2, 3) for s in message.status) else 0\n',
                 'int_literal_judge', 'exec'), namespace)
    assert namespace['verdict'](_array(namespace, 'OK', 'STALE')) == 0


@pytest.mark.parametrize('levels, expected', [
    (None, 2), (('OK', 'STALE'), 1), (('OK', 'OK'), 0), ((), 2), (('OK', UNKNOWN), 2)])
def test_agg_poll_main_times_out_on_the_monotonic_clock(monkeypatch, levels, expected):
    namespace, modules = _load_health_poll(monkeypatch)
    clock = {'now': 1000.0, 'spins': 0}

    class FakeTime:
        @staticmethod
        def monotonic():
            return clock['now']

        @staticmethod
        def time():
            raise AssertionError('the poll must not use the wall clock')

    class Node:
        def create_subscription(self, message_type, topic, callback, depth):
            assert topic == '/diagnostics_agg'
            self.callback = callback

        def destroy_node(self):
            pass

    node = Node()
    rclpy = modules['rclpy']
    rclpy.init = lambda: None
    rclpy.shutdown = lambda: None
    rclpy.create_node = lambda name: node

    def spin_once(spun, timeout_sec):
        clock['now'] += timeout_sec
        clock['spins'] += 1
        if levels is not None and clock['spins'] == 3:
            spun.callback(_array(namespace, *levels))

    rclpy.spin_once = spin_once
    namespace['time'] = FakeTime
    namespace['rclpy'] = rclpy
    assert namespace['main'](timeout_s=2.0) == expected
    assert clock['spins'] <= 25


# --- systemd unit files in references/ ---
UNIT_LISTS = ('After', 'Before', 'BindsTo', 'OnFailure', 'PartOf', 'RequiredBy', 'Requires', 'Wants', 'WantedBy')
# Where systemd reads the keys of these pages. In another section it ignores them, or their time limit.
SECTIONS = {
    '[Unit]': 'Description Documentation After Before BindsTo OnFailure PartOf Requires Wants '
              'StartLimitIntervalSec StartLimitBurst',
    '[Service]': 'Type NotifyAccess User Group Environment EnvironmentFile ExecStart ExecStop Restart RestartSec '
                 'RemainAfterExit WatchdogSec TimeoutStartSec TimeoutStopSec KillSignal SendSIGKILL LimitRTPRIO '
                 'LimitMEMLOCK StandardOutput StandardError SyslogIdentifier',
    '[Install]': 'WantedBy RequiredBy Also',
    '[Manager]': 'RuntimeWatchdogSec RebootWatchdogSec',
}
SECTION_OF = {key: section for section, keys in SECTIONS.items() for key in keys.split()}
UNIT_NAME = re.compile(r'[\w@:.-]+\.(?:device|mount|path|service|socket|target|timer)')


def _settings(code):
    """[(key, value)] as systemd reads them: a comment is a whole line, and # in a value belongs to it."""
    lines = [line.strip() for line in code.splitlines() if not re.match(r'\s*[#;]', line)]
    return [tuple(part.strip() for part in line.split('=', 1)) for line in lines if '=' in line]


def _units(code, *keys):
    return [word for key, value in _settings(code) if key in keys for word in value.split()]


def _unit_problems(codes):
    problems = [f'{key}: {value}' for code in codes for key, value in _settings(code)
                if re.search(r'\s#', value) or key in UNIT_LISTS and not all(map(UNIT_NAME.fullmatch, value.split()))]
    problems += [f'{key} belongs in {SECTION_OF[key]}' for code in codes for part in re.split(r'(?m)^(?=\[)', code)
                 for key, _ in _settings(part) if not part.startswith(SECTION_OF.get(key, ''))]
    # The unit after the boot check: After= alone also starts it when the check has failed.
    checks = [re.search(r'[\w@-]+\.service', code).group() for code in codes if ('Type', 'oneshot') in _settings(code)]
    for check in checks:
        found = [(check in _units(code, 'Requires', 'BindsTo'), check in _units(code, 'After')) for code in codes]
        if set(found) != {(False, False), (True, True)}:
            problems.append(f'no unit depends on {check} with Requires= and After=')
    return problems if checks else problems + ['no oneshot unit']


CHECK_UNIT = '# /etc/systemd/system/check.service\n[Unit]\nAfter=base.service\n[Service]\nType=oneshot\n'
AFTER_CHECK = '[Unit]\nRequires=check.service\nAfter=check.service\n'


def test_units_have_no_inline_comments_and_the_check_gates():
    assert _unit_problems([fence.code for fence in fences('ini')]) == []


@pytest.mark.parametrize('after_check, right', [
    (AFTER_CHECK, True),
    ('# note\n; note\n' + AFTER_CHECK + '  # a # comment\n', True),
    ('[Unit]\nAfter = base.service check.service\nRequires=base.service\nRequires=check.service\n', True),
    (AFTER_CHECK.replace('Requires', 'BindsTo') + 'OnFailure=safe-mode.service\n[Service]\nWatchdogSec=30\n', True),
    ('# note\n[Unit]\nStartLimitBurst=3\n' + AFTER_CHECK[7:] + '[Service]\n# StartLimitBurst=3\n', True),
    (AFTER_CHECK + '[Service]\nRestart=on-failure\nStartLimitIntervalSec=60\n', False),
    ('TimeoutStopSec=15\n' + AFTER_CHECK, False),
    (AFTER_CHECK + 'WatchdogSec=30\n', False),
    ('[Unit]\nAfter=check.service\n', False),
    ('[Unit]\nRequires=check.service\n', False),
    (AFTER_CHECK.replace('Requires', 'Wants'), False),
    (AFTER_CHECK.replace('Requires', '# Requires'), False),
    (AFTER_CHECK + 'OnFailure=safe-mode.service   # oneshot: park hardware\n', False),
    (AFTER_CHECK + 'OnFailure=safe-mode.service park the hardware\n', False),
    (AFTER_CHECK + '[Service]\nWatchdogSec=30  # seconds\n', False),
])
def test_unit_check_tells_right_from_wrong(after_check, right):
    assert (_unit_problems([CHECK_UNIT, after_check]) == []) is right


def _notify_problems(code):
    """systemd takes READY=1 and WATCHDOG=1 from the main process only, unless NotifyAccess= says otherwise."""
    settings = dict(_settings(join_continuations(code)))
    if not settings.get('Type', '').startswith('notify') and 'WatchdogSec' not in settings:
        return []
    command = re.split(r'&&|;', settings.get('ExecStart', ''))[-1].strip(' \'"')
    problems = [] if settings.get('NotifyAccess', 'main') == 'main' else ['any process can report for the others']
    shell = re.match(r'(/\S*/)?(ba)?sh\s', settings.get('ExecStart', ''))
    # ros2 run, ros2 launch and scripts start the nodes as children
    if shell and not command.startswith('exec ') or not re.match(
            r'(exec )?/(?!\S*(/ros2|/(ba)?sh|\.sh)(\s|$))\S', command):
        problems.append(f'this main process does not notify: {command!r}')
    return problems


def test_only_a_unit_whose_main_process_is_the_node_waits_for_notifications():
    units = [fence.code for fence in fences('ini')]
    assert [problem for code in units for problem in _notify_problems(code)] == []
    assert any(('Type', 'notify') in _settings(code) for code in units)


NODE = '/opt/ws/install/pkg/lib/pkg/node'


@pytest.mark.parametrize('service, right', [
    (f'Type=notify\nExecStart={NODE}', True),
    (f'WatchdogSec=9\nNotifyAccess=main\nExecStart={NODE} --ros-args -r __ns:=/a', True),
    (f"Type=notify\nExecStart=/bin/bash -c '\\\n  source /opt/ws/install/setup.bash && \\\n  exec {NODE}'", True),
    ('Type=exec\nExecStart=/opt/start.sh', True),
    (f"Type=notify\nExecStart=/bin/bash -c 'source /opt/ws/install/setup.bash && {NODE}'", False),
    ("Type=notify\nExecStart=/bin/bash -c 'source /opt/s.bash && exec ros2 launch pkg robot.launch.py'", False),
    ('Type=notify\nExecStart=/opt/start.sh base', False),
    ('WatchdogSec=60', False),
    (f'Type=notify\nNotifyAccess=all\nExecStart={NODE}', False),
    ('Type=notify\nWatchdogSec=30\nExecStart=/opt/robot/bin/supervisor --config a.yaml', True),
    ("Type=notify\nExecStart=/bin/bash -c '. /opt/s.bash && exec /opt/ros/jazzy/bin/ros2 launch p r.launch.py'", False),
    ('Type=notify-reload\nExecStart=/opt/start.sh', False),
])
def test_notify_check_tells_right_from_wrong(service, right):
    assert (_notify_problems('[Service]\n' + service + '\n') == []) is right


def _verify(directory, code):
    """What systemd-analyze reports about the settings of a unit. It exits 0 for a setting that it ignores."""
    unit = directory / 'example.service'
    # The programs and units of a robot are not on this machine, only the settings are judged
    code = re.sub(r'(?m)^ExecStart=/(?!bin/)\S+', 'ExecStart=/bin/true', code)
    code = re.sub(r'(?m)^(%s)=.*\n' % '|'.join(UNIT_LISTS), '', code)
    unit.write_text(code if 'ExecStart=' in code else code + '\n[Service]\nExecStart=/bin/true\n', encoding='utf-8')
    result = subprocess.run(['systemd-analyze', 'verify', str(unit)], capture_output=True, text=True, timeout=30)
    return [line for line in result.stderr.splitlines() if line.startswith(str(unit))]


@pytest.mark.skipif(shutil.which('systemd-analyze') is None, reason='no systemd-analyze')
def test_systemd_reads_every_setting_of_the_units(tmp_path):
    units = [fence for fence in fences('ini', files=['deployment.md', 'system-bringup.md'])
             if '[Manager]' not in fence.code]
    assert len(units) > 5
    assert [(fence.where, line) for fence in units for line in _verify(tmp_path, fence.code)] == []
    for wrong in ('WatchdogSec=30  # seconds', 'StartLimitIntervalSec=60', 'Typo=1'):
        assert _verify(tmp_path, '[Service]\nExecStart=/bin/true\n' + wrong + '\n'), wrong
