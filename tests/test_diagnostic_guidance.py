"""Guidance regressions and a synthetic counterexample, not model evaluation."""

import json
from pathlib import Path
import re

import pytest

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
            'That compares what was recorded', 'falls back to its default publisher\nprofile',
            '--qos-profile-overrides-path',
            # latest transform is not the transform at the stamp
            'a latest transform can exist while there is none at the time the message',
            '`std::stof`', 'hand `header.stamp` to the buffer unchanged',
            'Message Filter dropping message',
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


def test_stamp_lookup_example_runs_its_logic_without_ros():
    """The example looks a stamp up one period after its message arrived and
    reports how many had a transform: exercised here with stand-in modules."""
    import sys
    import types

    section = blank_display_section()
    (source,) = re.findall(r'```python\n(.*?)```', section, re.DOTALL)
    logged, calls = [], []

    class Logger:
        def info(self, text):
            logged.append(('info', text))

        def warning(self, text):
            logged.append(('warning', text))

    class Node:
        def __init__(self, name):
            self.timers = []

        def create_subscription(self, *args):
            self.callback = args[2]

        def create_timer(self, period, callback):
            self.timers.append((period, callback))

        def get_logger(self):
            return Logger()

    class TransformException(Exception):
        pass

    class Buffer:
        def lookup_transform(self, target, source, stamp):
            calls.append((target, source, stamp))
            if stamp == 'late':
                raise TransformException('Lookup would require extrapolation into the future')

    def module(name, **members):
        mod = types.ModuleType(name)
        vars(mod).update(members)
        return mod

    spun = []
    stand_ins = {
        'rclpy': module('rclpy', init=lambda: None, spin=spun.append),
        'rclpy.node': module('rclpy.node', Node=Node),
        'rclpy.qos': module('rclpy.qos', qos_profile_sensor_data=object()),
        'rclpy.time': module('rclpy.time', Time=types.SimpleNamespace(from_msg=lambda stamp: stamp)),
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
    ((period, check),) = node.timers
    assert period == 1.0

    def message(stamp):
        header = types.SimpleNamespace(frame_id='lidar', stamp=stamp)
        return types.SimpleNamespace(header=header)

    node.callback(message('ok'))
    node.callback(message('late'))
    check()
    assert calls == [] and logged == []          # not looked up at once
    node.callback(message('ok'))
    check()
    assert calls == [('map', 'lidar', 'ok'), ('map', 'lidar', 'late')]
    assert logged[0] == ('info', 'transform at the message stamp: 1 of 2')
    assert logged[1][0] == 'warning' and 'extrapolation into the future' in logged[1][1]
    del logged[:]
    check()
    assert logged == [('info', 'transform at the message stamp: 1 of 1')]
    check()
    assert len(logged) == 1                      # nothing due, nothing said
