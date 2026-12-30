"""Message, perception and MoveIt reference blocks executed against upstream facts.

AprilTag: the Python block runs with mocks shaped like apriltag_msgs 2.0.2 and a TF
buffer that receives transforms only after the detections message (apriltag_ros
3.4.0 L270-273). When a transform is sent at all depends on the apriltag_ros release
at each distribution's rosdistro release tag (Rolling: rosdistro master), and the prose
has to say so per release.
JointState and MoveIt blocks are compiled with stub headers; tests needing g++ are
skipped without it (a skip is not a pass).
"""

import math
import re
import shlex
import shutil
import subprocess
import sys
import types
import xml.etree.ElementTree as ET

import pytest
import yaml

from tests import check_reference_5c, stubs_5c
from tests.doc_fences import REFERENCES, fences, join_continuations, strip_cpp

FACTS = stubs_5c.FIXTURE
GXX = shutil.which('g++')
needs_gxx = pytest.mark.skipif(GXX is None, reason='g++ not available (skipped, not passed)')


def _fence(name, lang, marker):
    found = [f for f in fences(lang, [name]) if marker in f.code]
    assert len(found) == 1, (name, marker, len(found))
    return found[0]


# R28 / F10 -------------------------------------------------------------------

class _Duration:
    def __init__(self, seconds=0.0, nanoseconds=0):
        self.nanoseconds = int(seconds * 1e9) + nanoseconds

    def __gt__(self, other):
        return self.nanoseconds > other.nanoseconds


class _Time:
    def __init__(self, nanoseconds=0):
        self.nanoseconds = nanoseconds

    @classmethod
    def from_msg(cls, msg):
        return cls(msg.sec * 10**9 + msg.nanosec)

    def __sub__(self, other):
        return _Duration(nanoseconds=self.nanoseconds - other.nanoseconds)

    def __eq__(self, other):
        return isinstance(other, _Time) and other.nanoseconds == self.nanoseconds

    def __hash__(self):
        return hash(self.nanoseconds)


class _TransformException(Exception):
    pass


class _Buffer:
    """TF buffer: transforms keyed by (child, stamp); lookups may be told to fail once."""

    available = set()
    fail_lookup = set()

    def can_transform(self, target, source, time, timeout=None):
        return (source, time.nanoseconds) in self.available

    def lookup_transform(self, target, source, time, timeout=None):
        if (source, time.nanoseconds) in self.fail_lookup:
            raise _TransformException('buffer cleared')
        return types.SimpleNamespace(transform=(target, source, time.nanoseconds))


class _Node:
    clock_ns = 0

    def __init__(self, name):
        self.subscriptions, self.timers, self.warnings = [], [], []

    def create_subscription(self, msg_type, topic, callback, qos):
        self.subscriptions.append((topic, callback))

    def create_timer(self, period, callback):
        self.timers.append(callback)

    def get_clock(self):
        return types.SimpleNamespace(now=lambda: _Time(_Node.clock_ns))

    def get_logger(self):
        return types.SimpleNamespace(warn=self.warnings.append, info=lambda *_: None)


def _detection(family, tag_id):
    # apriltag_msgs/AprilTagDetection 2.0.2: no pose field
    fields = dict.fromkeys(FACTS['apriltag']['detection_fields'])
    fields.update(family=family, id=tag_id)
    return types.SimpleNamespace(**fields)


def _detections(stamp_ns, *dets):
    stamp = types.SimpleNamespace(sec=stamp_ns // 10**9, nanosec=stamp_ns % 10**9)
    return types.SimpleNamespace(header=types.SimpleNamespace(stamp=stamp, frame_id='camera'), detections=list(dets))


@pytest.fixture
def tag_node(monkeypatch):
    modules = {
        'rclpy': types.ModuleType('rclpy'),
        'rclpy.duration': types.SimpleNamespace(Duration=_Duration),
        'rclpy.node': types.SimpleNamespace(Node=_Node),
        'rclpy.time': types.SimpleNamespace(Time=_Time),
        'tf2_ros': types.SimpleNamespace(Buffer=_Buffer, TransformException=_TransformException,
                                         TransformListener=lambda buffer, node: None),
        'apriltag_msgs': types.ModuleType('apriltag_msgs'),
        'apriltag_msgs.msg': types.SimpleNamespace(AprilTagDetectionArray=object),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    _Buffer.available, _Buffer.fail_lookup, _Node.clock_ns = set(), set(), 0
    block = _fence('perception.md', 'python', 'apriltag_msgs')
    namespace = {}
    exec(compile(block.code, block.where, 'exec'), namespace)  # noqa: S102 - reference block under test
    node_cls = next(v for v in namespace.values() if isinstance(v, type) and issubclass(v, _Node) and v is not _Node)
    node = node_cls()
    node.resolved = []
    if hasattr(node, 'on_tag_pose'):
        node.on_tag_pose = lambda child, tf: node.resolved.append(child)
    return namespace, node


def _deliver(node, msg):
    callbacks = [cb for topic, cb in node.subscriptions if 'detections' in topic]
    assert callbacks, 'no subscription to detections'
    callbacks[0](msg)


def _tick(node):
    for timer in node.timers:
        timer()


def test_apriltag_default_frame_resolves_after_late_tf(tag_node):
    _, node = tag_node
    _deliver(node, _detections(5 * 10**9, _detection('tag36h11', 0)))
    _tick(node)
    assert node.resolved == []  # TF is sent after the detections message
    _Buffer.available.add(('tag36h11:0', 5 * 10**9))
    _tick(node)
    assert node.resolved == ['tag36h11:0']


def test_apriltag_configured_frame_wins(tag_node):
    namespace, node = tag_node
    namespace['TAG_FRAMES'][7] = 'dock'
    _Buffer.available.update({('dock', 10**9), ('tag36h11:7', 10**9)})
    _deliver(node, _detections(10**9, _detection('tag36h11', 7)))
    _tick(node)
    assert node.resolved == ['dock']


def test_apriltag_missing_tf_is_dropped_after_max_age(tag_node):
    namespace, node = tag_node
    _deliver(node, _detections(10**9, _detection('tag36h11', 1)))
    _Node.clock_ns = 10**9 + namespace['MAX_AGE'].nanoseconds + 1
    _tick(node)
    assert node.resolved == [] and len(node.pending) == 0 and node.warnings


def test_apriltag_pending_queue_is_bounded(tag_node):
    namespace, node = tag_node
    limit = namespace['MAX_PENDING']
    _deliver(node, _detections(10**9, *[_detection('tag36h11', i) for i in range(limit + 5)]))
    _tick(node)
    assert len(node.pending) <= limit


def test_apriltag_lookup_failure_after_can_transform_is_handled(tag_node):
    _, node = tag_node
    _Buffer.available.add(('tag36h11:2', 10**9))
    _Buffer.fail_lookup.add(('tag36h11:2', 10**9))
    _deliver(node, _detections(10**9, _detection('tag36h11', 2)))
    _tick(node)
    assert node.resolved == [] and node.warnings


def test_apriltag_zero_stamp_is_not_treated_as_latest(tag_node):
    _, node = tag_node
    _Buffer.available.add(('tag36h11:3', 0))
    _deliver(node, _detections(0, _detection('tag36h11', 3)))
    _tick(node)
    assert node.resolved == [] and len(node.pending) == 0


def test_apriltag_callbacks_read_only_detection_message_fields(monkeypatch):
    """Every detections callback the block defines runs on an apriltag_msgs 2.0.2-shaped message."""
    for name, module in {'apriltag_msgs': types.ModuleType('apriltag_msgs'),
                         'apriltag_msgs.msg': types.SimpleNamespace(AprilTagDetectionArray=object),
                         'rclpy': types.ModuleType('rclpy'),
                         'rclpy.duration': types.SimpleNamespace(Duration=_Duration),
                         'rclpy.node': types.SimpleNamespace(Node=_Node),
                         'rclpy.time': types.SimpleNamespace(Time=_Time),
                         'tf2_ros': types.SimpleNamespace(Buffer=_Buffer, TransformException=_TransformException,
                                                          TransformListener=lambda buffer, node: None)}.items():
        monkeypatch.setitem(sys.modules, name, module)
    block = _fence('perception.md', 'python', 'apriltag_msgs')
    namespace = {}
    exec(compile(block.code, block.where, 'exec'), namespace)  # noqa: S102 - reference block under test
    msg = _detections(10**9, _detection('tag36h11', 0))
    callbacks = [v for k, v in namespace.items() if callable(v) and 'callback' in k]
    nodes = [v for v in namespace.values() if isinstance(v, type) and issubclass(v, _Node) and v is not _Node]
    callbacks += [cb for node in nodes for topic, cb in node().subscriptions if 'detections' in topic]
    assert callbacks, block.where
    for callback in callbacks:
        callback(msg)


def test_apriltag_launch_uses_a_rectified_image():
    block = _fence('perception.md', 'bash', 'apriltag_node')
    words = shlex.split(join_continuations(block.code).split('apriltag_node', 1)[1], comments=True)
    remaps = dict(words[i + 1].split(':=', 1) for i, w in enumerate(words) if w == '-r')
    assert 'image_raw' not in remaps['image_rect'], block.where


def _tf_condition_sentences():
    """Sentences of the localization prose that say when a tag transform is sent."""
    text = (REFERENCES / 'perception.md').read_text(encoding='utf-8')
    prose = text.split('### Using detected tags for localization', 1)[1].split('```', 1)[0]
    sentences = re.split(r'(?<=[.!?])\s+(?=[A-Z0-9`(])', ' '.join(prose.split()))
    return [s for s in sentences if 'calibrat' in s or 'every detection' in s]


@pytest.mark.parametrize('distro', stubs_5c.DISTROS)
def test_apriltag_tf_condition_is_stated_for_the_release_of_each_distro(distro):
    """When the TF is sent depends on the apriltag_ros release (AprilTagNode.cpp 3.2.2 L216-229, 3.4.0 L206-273)."""
    facts = FACTS['apriltag']
    version = facts['release_tag'][distro]['version']
    sentences = _tf_condition_sentences()
    assert sentences, 'the prose no longer says when a transform is sent'
    unqualified = [s for s in sentences if not any(d.capitalize() in s for d in stubs_5c.DISTROS)]
    assert unqualified == [], 'a TF condition that names no distribution reads as covering all of them'
    naming = [s for s in sentences if distro.capitalize() in s]
    assert naming, 'no sentence says when apriltag_ros %s (%s) sends a transform' % (version, distro)
    for sentence in naming:
        if facts['tf_sent'][version] == 'every_detection':
            assert 'every detection' in sentence and 'only when' not in sentence, sentence
        else:
            assert 'only when' in sentence and 'calibrated' in sentence, sentence
        if not facts['pose_estimation_can_be_off'][version]:
            assert 'pose estimation is on' not in sentence, sentence
        elif 'pose_estimation_method' in sentence:
            # An unknown method only logs an error and leaves pose estimation off (3.4.0 L148-153).
            assert 'names a known method' in sentence and 'not empty' not in sentence, sentence


def test_apriltag_rolling_release_is_read_from_rosdistro_master():
    """Rolling is read from rosdistro master (8bb5ae4), as every other Rolling fact here, not from a release tag."""
    facts = FACTS['apriltag']
    assert 'tag' not in facts['release_tag']['rolling']
    assert facts['release_tag']['rolling']['version'] == facts['release']['rolling']
    assert [s for s in facts['sources'] if s.startswith('rosdistro-rolling-release-')] == []


# A5-8 ------------------------------------------------------------------------

def test_image_transport_parameter_names_use_the_upstream_format():
    """compressed_publisher.cpp builds <topic>.<param> (2.5.5) and <topic>.compressed.<param> (4.0.7+)."""
    block = _fence('perception.md', 'bash', 'jpeg_quality')
    commands = [shlex.split(c, comments=True) for c in join_continuations(block.code).splitlines()]
    commands = [c for c in commands if c[:2] == ['ros2', 'param']]
    assert commands and commands[0][2] == 'list', 'list the names before setting them'
    patterns = {re.escape(p).replace(r'\{topic\}', r'[a-z_][a-z0-9_.]*')
                .replace(r'\{param\}', r'(jpeg_quality|png_level)')
                for k, p in FACTS['compressed_image_params'].items() if k != 'sources'}
    for c in commands[1:]:
        name = c[4]
        assert any(re.fullmatch(p, name) for p in patterns), name


# R30 -------------------------------------------------------------------------

_JS_HARNESS = r'''
#include <cstdio>
#include <memory>
#include <string>
#include <sensor_msgs/msg/joint_state.hpp>
struct Harness : rclcpp::Node {
  Harness() : rclcpp::Node("h") {}
  void on_joint_state(const sensor_msgs::msg::JointState::ConstSharedPtr msg) {
%s
  }
};
int main(int argc, char ** argv) {
  auto msg = std::make_shared<sensor_msgs::msg::JointState>();
  msg->name = {"joint_0", "joint_1", "joint_2"};
  std::string mode = argc > 1 ? argv[1] : "full";
  if (mode == "full") { msg->position = {0.1, 0.2, 0.3}; }
  if (mode == "partial") { msg->position = {0.1}; }
  Harness().on_joint_state(msg);
  std::puts("ok");
  return 0;
}
'''


@needs_gxx
def test_joint_state_lookup_handles_empty_and_partial_arrays(tmp_path):
    block = _fence('message-types.md', 'cpp', 'joint_1')
    good = block.code.split('// BAD')[0]
    tree = stubs_5c.build_ros_tree('jazzy', tmp_path / 'inc')
    src = tmp_path / 'js.cpp'
    src.write_text(_JS_HARNESS % good, encoding='utf-8')
    exe = tmp_path / 'js'
    build = subprocess.run([GXX, '-std=c++17', '-D_GLIBCXX_ASSERTIONS', '-I', str(tree), str(src), '-o', str(exe)],
                           capture_output=True, text=True, timeout=120)
    assert build.returncode == 0, build.stderr[-2000:]
    for mode in ('full', 'empty', 'partial'):
        run = subprocess.run([str(exe), mode], capture_output=True, text=True, timeout=30)
        assert run.returncode == 0 and 'ok' in run.stdout, '%s: %s aborts (%s)' % (block.where, mode, run.stderr[-500:])


# R34 -------------------------------------------------------------------------

_CARTESIAN_HARNESS = r'''
#include <cstdio>
#include <cstdlib>
#include <moveit/move_group_interface/move_group_interface.%(ext)s>
void plan(moveit::planning_interface::MoveGroupInterface & move_group) {
  geometry_msgs::msg::Pose current_pose;
  std::vector<geometry_msgs::msg::Pose> waypoints;
%(body)s
}
int main(int argc, char ** argv) {
  stub::fail_at = 1;
  stub::failed_fraction = std::atof(argv[1]);
  moveit::planning_interface::MoveGroupInterface move_group(nullptr, "arm");
  plan(move_group);
  return 0;
}
'''


def _cartesian_body():
    block = _fence('manipulation.md', 'cpp', 'Plan a Cartesian (straight-line) path')
    body = block.code[block.code.index('auto next_pose'):]
    return block, body


@needs_gxx
def test_cartesian_path_compiles_without_deprecations_and_executes_only_complete_paths(tmp_path):
    block, body = _cartesian_body()
    tree = stubs_5c.build_moveit_tree('2.12.4', tmp_path / 'inc')
    src = tmp_path / 'cart.cpp'
    src.write_text(_CARTESIAN_HARNESS % {'ext': 'hpp', 'body': body}, encoding='utf-8')
    exe = tmp_path / 'cart'
    build = subprocess.run([GXX, '-std=c++17', '-Werror=deprecated-declarations', '-I', str(tree), str(src),
                            '-o', str(exe)], capture_output=True, text=True, timeout=120)
    assert build.returncode == 0, '%s:\n%s' % (block.where, build.stderr[-2000:])
    executed = {}
    for fraction in (FACTS['moveit']['cartesian_error_value'], 0.5, 0.96, 1.0):
        run = subprocess.run([str(exe), repr(fraction)], capture_output=True, text=True, timeout=30)
        assert run.returncode == 0 and 'arm: path' in run.stdout, (block.where, run.stderr[-500:])
        executed[fraction] = 'arm: execute' in run.stdout
    assert executed == {-1.0: False, 0.5: False, 0.96: False, 1.0: True}, block.where


@needs_gxx
@pytest.mark.parametrize('version', ['2.5.10', '2.12.4'])
def test_time_parameterization_block_compiles(version, tmp_path):
    block = _fence('manipulation.md', 'cpp', 'TimeOptimalTrajectoryGeneration')
    tree = stubs_5c.build_moveit_tree(version, tmp_path / 'inc')
    code = block.code
    includes = '\n'.join(line for line in code.splitlines() if line.startswith('#include'))
    body = '\n'.join(line for line in code.splitlines() if not line.startswith('#include'))
    unit = ('%s\n#include <moveit/move_group_interface/move_group_interface.h>\n'
            'void f(moveit::planning_interface::MoveGroupInterface & move_group, moveit_msgs::msg::RobotTrajectory & '
            'trajectory, double path_tolerance, double max_velocity_scaling,\n'
            'double max_acceleration_scaling) {\n%s\n}\n'
            % (includes, body))
    src = tmp_path / 'totg.cpp'
    src.write_text(unit, encoding='utf-8')
    result = subprocess.run([GXX, '-std=c++17', '-fsyntax-only', '-I', str(tree), str(src)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, '%s with MoveIt %s:\n%s' % (block.where, version, result.stderr[-2000:])


def _servo_block():
    return _fence('manipulation.md', 'yaml', 'servo_params.yaml')


def _flatten(prefix, value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from _flatten('%s.%s' % (prefix, key) if prefix else key, inner)
    else:
        yield prefix


def test_humble_servo_parameters_are_declared_names():
    """Humble servo_parameters.cpp 2.5.10 declares `moveit_servo.<key>` on the servo node."""
    block = _servo_block()
    data = yaml.safe_load(block.code)
    params = next(iter(data.values()))['ros__parameters']
    names = set(_flatten('', params))
    prefix = FACTS['moveit']['servo_humble_prefix'] + '.'
    declared = {prefix + k for k in FACTS['moveit']['servo_humble_keys']}
    assert names and names <= declared, sorted(names - declared)


def test_jazzy_servo_notes_match_the_parameter_file():
    block = _servo_block()
    jazzy = set(FACTS['moveit']['servo_jazzy_keys'])
    humble = {k.split('.')[0] for k in FACTS['moveit']['servo_humble_keys']}
    claims = [line for line in block.code.splitlines() if line.strip().startswith('#  -')]
    assert claims, block.where
    for line in claims:
        keys = re.findall(r'`([a-z_]+)(?::[^`]*)?`', line)
        if 'removed' in line:
            assert all(k in humble and k not in jazzy for k in keys), line
        elif '→' in line:
            old, new = keys[0], keys[1]
            assert old in humble and old not in jazzy and new in jazzy, line
        elif 'kept' in line:
            assert all(k in humble and k in jazzy for k in keys), line
        else:
            pytest.fail('unclassified servo note: ' + line)


def test_cartesian_block_has_no_jump_threshold_argument():
    """The parsed call has 3 arguments (waypoints, eef_step, trajectory): the Jazzy+ form."""
    _, body = _cartesian_body()
    call = strip_cpp(body)
    args = call[call.index('computeCartesianPath(') + len('computeCartesianPath('):]
    args = args[:args.index(')')]
    assert [a.strip() for a in args.split(',')] == ['waypoints', '0.01', 'trajectory']


# --- MoveIt examples: one failing call at a time ---

_PICK_STEPS = (  # each step that pick() reports, with its calls that can fail, in order
    ('gripper: setNamedTarget open', 'gripper: move'), ('arm: setPoseTarget above', 'arm: move'),
    ('arm: path above->object',), ('arm: execute above->object',),
    ('gripper: setNamedTarget closed', 'gripper: move'), ('grasp_confirmed',),
    ('scene: attach part', 'scene: is attached part'),
    ('arm: path object->above',), ('arm: execute object->above',),
)
# What a failed plan(), move() or execute() returns, with what a failed computeCartesianPath() returns.
_FAILURES = ((99999, -1.0), (-1, 0.5), (-4, 0.99), (0, 0.0))

_BLOCKS_MAIN = r"""
#include <cstdlib>
geometry_msgs::msg::Pose object_pose;
moveit::planning_interface::PlanningSceneInterface psi;
moveit_msgs::msg::AttachedCollisionObject attached_object;
void next_step() { std::puts("next step"); }
int main(int, char ** argv) {
  const std::string name = argv[1];
  stub::fail_at = std::atoi(argv[2]);
  stub::error_code = std::atoi(argv[3]);
  stub::failed_fraction = std::atof(argv[4]);
  object_pose.position.z = 0.5;
  attached_object.object.id = "part";
  moveit::planning_interface::MoveGroupInterface arm(nullptr, "arm"), gripper(nullptr, "gripper");
  std::function<bool()> grasp_confirmed = [] { return stub::call("grasp_confirmed"); };
  moveit_msgs::msg::RobotTrajectory trajectory;
  if (name == "result" || name == "no_check") {
    if (name == "no_check") { grasp_confirmed = nullptr; }
    const PickResult result = pick(arm, gripper, grasp_confirmed);
%s
  }
%s
  return 0;
}
"""


def _pick_results():
    code = strip_cpp(stubs_5c.moveit_blocks()['pick'].code)
    return re.findall(r'\w+', re.search(r'enum class PickResult\s*\{([^}]*)\}', code).group(1))


@pytest.fixture(scope='module', params=['2.5.10', '2.12.4'])
def run_block(request, tmp_path_factory):
    """Runs one compiled MoveIt block with call number fail_at failing; returns the lines it printed."""
    if GXX is None:
        pytest.skip('g++ not available (skipped, not passed)')
    root = tmp_path_factory.mktemp('moveit')
    tree = stubs_5c.build_moveit_tree(request.param, root / 'inc')
    main = _BLOCKS_MAIN % (
        '\n'.join('    if (result == PickResult::%s) { std::puts("%s"); }' % (r, r) for r in _pick_results()),
        '\n'.join('  if (name == "%s") { run_%s(nullptr, arm, gripper, grasp_confirmed, arm, object_pose, object_pose,'
                  ' trajectory, 0.1, 0.1, 0.1); }' % (n, n) for n in stubs_5c.moveit_blocks()))
    (root / 'blocks.cpp').write_text(
        stubs_5c.moveit_unit(stubs_5c.moveit_blocks(), humble=request.param == '2.5.10') + main, encoding='utf-8')
    build = subprocess.run([GXX, '-std=c++17', '-Werror=deprecated-declarations', '-I', str(tree),
                            str(root / 'blocks.cpp'), '-o', str(root / 'blocks')],
                           capture_output=True, text=True, timeout=120)
    assert build.returncode == 0, build.stderr[-3000:]

    def run(name, fail_at=0, failure=_FAILURES[0]):
        result = subprocess.run([str(root / 'blocks'), name, str(fail_at), *map(str, failure)],
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, (name, fail_at, result.stderr[-500:])
        # The object is at 0.50; how far above it the arm waits is up to the example.
        return re.sub(r'\d+\.\d\d', lambda z: 'object' if z.group() == '0.50' else
                      'above' if float(z.group()) > 0.5 else 'below', result.stdout).splitlines()
    return run


def test_pick_stops_at_the_failed_step_and_returns_it(run_block):
    calls = [call for step in _PICK_STEPS for call in step]
    assert run_block('result') == calls + ['kSuccess']
    number, results = 0, []
    for step in _PICK_STEPS:
        returned = set()
        for _ in step:
            number += 1
            for failure in _FAILURES:
                *made, result = run_block('result', number, failure)
                assert made == calls[:number], (number, failure)
                returned.add(result)
        assert len(returned) == 1, (step, returned)
        results += returned
    assert len({'kSuccess', *results}) == len(_PICK_STEPS) + 1 == len(_pick_results()), results
    held = calls.index('grasp_confirmed')
    assert run_block('no_check') == calls[:held] + [results[_PICK_STEPS.index(('grasp_confirmed',))]]


def test_no_moveit_block_goes_on_after_a_failed_call(run_block):
    for name, block in stubs_5c.moveit_blocks().items():
        complete = run_block(name)
        assert len(complete) > 1 and complete[-1] == 'next step', (block.where, complete)
        for call, following in zip(complete, complete[1:]):  # success alone does not show an attachment
            assert not call.startswith('scene: attach') or following == call.replace('attach', 'is attached', 1), \
                (block.where, following)
        for number in range(1, len(complete)):
            for failure in _FAILURES:
                assert run_block(name, number, failure) == complete[:number], (block.where, failure)


@pytest.mark.parametrize('distro', stubs_5c.DISTROS)
def test_ci_compiles_the_moveit_blocks_on_every_distro(distro, monkeypatch):
    """The unit is built from the fences; a pick() that is not found is an error, whatever type it returns."""
    monkeypatch.setattr(check_reference_5c, 'DISTRO', distro)
    unit = {u[0]: u for u in check_reference_5c._cpp_units()}['moveit_blocks']
    assert re.search(r'\bpick\(\s*moveit::', unit[3]) and unit[4] is True
    jump = re.findall(r'computeCartesianPath\(\s*\w+,\s*[\w.]+,\s*0\.0,\s*\w+\)', strip_cpp(unit[3]))
    calls = re.findall(r'computeCartesianPath\(', strip_cpp(unit[3]))
    assert calls and len(jump) == (len(calls) if distro == 'humble' else 0)
    kept = [f for f in fences('cpp', ['manipulation.md']) if 'pick(' not in f.code]
    monkeypatch.setattr(stubs_5c, 'fences', lambda *_: kept)
    with pytest.raises(LookupError, match='pick'):
        check_reference_5c._cpp_units()


def _numeric(text):
    try:
        return math.isfinite(float(text))
    except ValueError:
        return False


def test_named_targets_are_in_the_srdf_and_unmeasured_values_are_not_active():
    """srdfdom model.cpp 2.0.7 and 2.0.9 reads the values with `ss >> val`: text that is not a number becomes 0."""
    block = _fence('manipulation.md', 'xml', '<group_state')
    robot = ET.fromstring(block.code)
    template = ET.fromstring('<robot>%s</robot>' % ''.join(
        state for comment in re.findall(r'<!--.*?-->', block.code, re.S)
        for state in re.findall(r'<group_state.*?</group_state>', comment, re.S)))
    for state in robot.iter('group_state'):
        assert all(_numeric(j.get('value')) for j in state), (block.where, state.get('name'))
        assert state.get('group') != 'gripper', 'the positions of a gripper come from the real device'
    joints = {g.get('name'): {j.get('name') for j in g.iter('joint')} for g in robot.iter('group')}
    for state in template.iter('group_state'):  # to be measured on the real device: no number to copy
        assert {j.get('name') for j in state} == joints[state.get('group')], (block.where, state.get('name'))
        assert not any(_numeric(j.get('value')) for j in state), (block.where, state.get('name'))
    code = ''.join(f.code for f in fences('cpp', ['manipulation.md']))
    states = {(s.get('group'), s.get('name')) for tree in (robot, template) for s in tree.iter('group_state')}
    used = {('gripper' if var in ('gripper', 'open') else 'arm', name) for var, name in
            re.findall(r'(\w+)(?:\.setNamedTarget|->setGoal)\("(\w+)"\)', code)}
    assert ('gripper', 'closed') in used and used <= states, (block.where, sorted(used - states))
