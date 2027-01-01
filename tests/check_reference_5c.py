#!/usr/bin/env python3
"""Tier B checks for the Nav2, TF, sensor, MoveIt and micro-ROS references.

Run in the reference image with ROS sourced; the first argument selects the check:
  nav2     node gate: configure controller_server (DWB) and collision_monitor from
           the navigation.md blocks for this distro, compare the cmd_vel types
           between them, and confirm that a DWB entry without critics is refused
           for the missing critics.
  tf       node gate: run the tf2-urdf.md frame-listing commands against a
           broadcaster process and compare the parent -> child pairs.
  compile  tool gate: check the tf2_ros and apriltag_msgs Python names the
           references use and which transforms the Python static broadcaster
           keeps, then compile reference C/C++ blocks against the
           installed headers with deprecations as errors; the form a distro does
           not have must fail at the call it shows. The image type adapter is
           also linked and run with the installed OpenCV and cv_bridge, and the
           PointCloud2 color iterators with the installed sensor_msgs (function
           calls only, no node).
Only an isolated graph on this container's loopback is used: no devices, no
hardware. A required package that is not installed exits 77 with
"SKIP: unreleased <apt-package>"; the gate library accepts that only when the
image build recorded the package as having no apt candidate. Configure success
shows that parameters load and topics exist, not that a robot is driven safely.
"""

import glob
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from tests.doc_fences import fences, join_continuations  # noqa: E402
from tests.gate_isolation import refused  # noqa: E402
from tests.stubs_5c import FIXTURE, moveit_blocks, moveit_unit  # noqa: E402

DISTRO = os.environ.get('ROS_DISTRO', '')
PREFIX = '/opt/ros/%s' % DISTRO


def require(packages):
    """SKIP (exit 77, first stdout line) when a ROS package this check needs is not installed."""
    for package in packages:
        if not os.path.exists(os.path.join(PREFIX, 'share', package, 'package.xml')):
            print('SKIP: unreleased ros-%s-%s' % (DISTRO, package.replace('_', '-')))
            sys.exit(77)


def _one(name, lang, marker):
    found = [f for f in fences(lang, [name]) if marker in f.code]
    if len(found) != 1:
        sys.exit('%s: expected one %s block containing %r, found %d' % (name, lang, marker, len(found)))
    return found[0]


def _isolate():
    if refused():
        sys.exit(1)
    os.environ.setdefault('ROS_DOMAIN_ID', str(random.randint(20, 90)))


def _stop(procs):
    for proc in procs:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGINT)
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


# nav2 ------------------------------------------------------------------------

def _label_applies(code):
    first = code.lstrip().splitlines()[0].lower()
    if not first.startswith('#'):
        return True
    if 'and later' in first:
        return DISTRO != 'humble'
    return DISTRO in first


def _nav2_params():
    collision, dwb = [], []
    for block in fences('yaml', ['navigation.md']):
        data = yaml.safe_load(block.code)
        if not isinstance(data, dict):
            continue
        if 'collision_monitor' in data and _label_applies(block.code):
            collision.append(data)
        params = data.get('controller_server', {}).get('ros__parameters', {})
        if 'FollowPath' in params:
            dwb.append(data)
    if len(collision) != 1 or len(dwb) != 1:
        sys.exit('navigation.md: %d collision_monitor blocks for %s and %d DWB blocks (want 1 and 1)'
                 % (len(collision), DISTRO, len(dwb)))
    return collision[0], dwb[0]


# What navigation.md says controller_server prints for a DWB entry without critics.
_NO_CRITICS = re.compile(r'No critics defined for FollowPath|Parameter FollowPath\.critics not in overrides')


class _Graph:
    def __init__(self):
        import rclpy
        from rclpy.node import Node
        self.rclpy = rclpy
        rclpy.init()
        self.node = Node('reference_5c_probe')
        self.procs = []
        self.files = []

    def start(self, package, executable, params):
        """Start the node with these parameters; return the path of the file its output goes to."""
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as handle:
            yaml.safe_dump(params, handle)
        log = handle.name + '.log'
        self.files += [handle.name, log]
        with open(log, 'w', encoding='utf-8') as output:
            self.procs.append(subprocess.Popen(
                ['ros2', 'run', package, executable, '--ros-args', '--params-file', handle.name],
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True))
        return log

    def configure(self, name):
        """True/False as the node answered CONFIGURE, None when it gave no answer."""
        from lifecycle_msgs.msg import Transition
        from lifecycle_msgs.srv import ChangeState
        client = self.node.create_client(ChangeState, '/%s/change_state' % name)
        if not client.wait_for_service(timeout_sec=20.0):
            return None
        request = ChangeState.Request()
        request.transition.id = Transition.TRANSITION_CONFIGURE
        future = client.call_async(request)
        self.rclpy.spin_until_future_complete(self.node, future, timeout_sec=30.0)
        response = future.result() if future.done() else None
        return None if response is None else bool(response.success)

    def types(self, topic, publishers):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            infos = (self.node.get_publishers_info_by_topic(topic) if publishers
                     else self.node.get_subscriptions_info_by_topic(topic))
            if infos:
                return {info.topic_type for info in infos}
            self.rclpy.spin_once(self.node, timeout_sec=0.2)
        return set()

    def stop(self):
        _stop(self.procs)
        self.procs = []

    def wait_gone(self, name):
        """Wait until the graph has dropped a stopped node, so that a request for the next node
        of that name does not go to it. One that had to be killed stays for its 20 s lease."""
        deadline = time.monotonic() + 25.0
        while name in self.node.get_node_names() and time.monotonic() < deadline:
            self.rclpy.spin_once(self.node, timeout_sec=0.1)

    def close(self):
        self.stop()
        for path in self.files:
            os.unlink(path)
        self.node.destroy_node()
        self.rclpy.shutdown()


def _control_failure(outcome, output):
    """Why the DWB entry without critics was not shown to be refused for that; None when it was.
    No answer, or a refusal for another reason, says nothing about the critics."""
    if outcome is None:
        return 'control: controller_server without critics did not answer change_state\n' + output[-3000:]
    if outcome:
        return 'control: controller_server configured without critics'
    reason = _NO_CRITICS.search(output)
    if reason is None:
        return 'control: controller_server refused, but not for the missing critics\n' + output[-3000:]
    print('control: controller_server without critics refused: %s' % reason.group(0))
    return None


def check_nav2():
    require(['nav2_controller', 'nav2_collision_monitor', 'dwb_core', 'dwb_critics', 'dwb_plugins'])
    _isolate()
    collision, dwb = _nav2_params()
    cm = collision['collision_monitor']['ros__parameters']
    graph = _Graph()
    failures = []
    try:
        graph.start('nav2_controller', 'controller_server', dwb)
        if graph.configure('controller_server') is not True:
            failures.append('controller_server did not configure with the documented DWB block')
        controller_out = graph.types('/cmd_vel', publishers=True)
        graph.start('nav2_collision_monitor', 'collision_monitor', collision)
        if graph.configure('collision_monitor') is not True:
            failures.append('collision_monitor did not configure with the %s block' % DISTRO)
        cm_in = graph.types('/' + cm['cmd_vel_in_topic'], publishers=False)
        print('controller_server publishes /cmd_vel as %s; collision_monitor reads /%s as %s'
              % (sorted(controller_out), cm['cmd_vel_in_topic'], sorted(cm_in)))
        if not controller_out or controller_out != cm_in:
            failures.append('cmd_vel types differ between controller_server and collision_monitor')
        graph.stop()
        graph.wait_gone('controller_server')

        broken = yaml.safe_load(yaml.safe_dump(dwb))
        broken['controller_server']['ros__parameters']['FollowPath'].pop('critics')
        log = graph.start('nav2_controller', 'controller_server', broken)
        outcome = graph.configure('controller_server')
        graph.stop()  # everything it printed is in the log now
        with open(log, encoding='utf-8', errors='replace') as handle:
            failure = _control_failure(outcome, handle.read())
        if failure:
            failures.append(failure)
    finally:
        graph.close()
    print('NOT EXECUTED: multi-robot namespace launch (needs nav2_bringup); Tier A model only')
    return failures


# tf --------------------------------------------------------------------------

_BROADCASTER = '''
import rclpy
from geometry_msgs.msg import TransformStamped
from rclpy.node import Node
from tf2_ros import StaticTransformBroadcaster, TransformBroadcaster


def make(node, parent, child):
    t = TransformStamped()
    t.header.stamp = node.get_clock().now().to_msg()
    t.header.frame_id = parent
    t.child_frame_id = child
    t.transform.rotation.w = 1.0
    return t


rclpy.init()
node = Node('reference_5c_tf')
static = StaticTransformBroadcaster(node)
static.sendTransform([make(node, 'base_link', 'laser'), make(node, 'base_link', 'camera_link')])
dynamic = TransformBroadcaster(node)
node.create_timer(0.05, lambda: dynamic.sendTransform([make(node, 'map', 'odom'), make(node, 'odom', 'base_link')]))
try:
    rclpy.spin(node)
except BaseException:
    pass
'''

_EXPECTED_PAIRS = {'/tf': ['map -> odom', 'odom -> base_link'],
                   '/tf_static': ['base_link -> camera_link', 'base_link -> laser']}


def check_tf():
    require(['tf2_ros', 'ros2topic'])
    _isolate()
    block = _one('tf2-urdf.md', 'bash', 'ros2 topic echo /tf')
    commands = [c for c in join_continuations(block.code).splitlines()
                if 'ros2 topic echo /tf' in c and not c.lstrip().startswith('#')]
    if len(commands) != 2:
        return ['%s: expected the /tf and /tf_static listing commands, found %d' % (block.where, len(commands))]
    broadcaster = subprocess.Popen([sys.executable, '-c', _BROADCASTER], start_new_session=True)
    failures = []
    try:
        deadline = time.monotonic() + 20.0
        topics = set()
        while time.monotonic() < deadline and not {'/tf', '/tf_static'} <= topics:
            listed = subprocess.run(['ros2', 'topic', 'list'], capture_output=True, text=True, timeout=15)
            topics = set(listed.stdout.split())
            time.sleep(0.5)
        if not {'/tf', '/tf_static'} <= topics:
            return ['broadcaster topics never appeared: %s' % sorted(topics)]
        for command in commands:
            topic = '/tf_static' if '/tf_static' in command else '/tf'
            pairs = []
            # Nothing listed says that `ros2 topic echo` was not up in time: it gives discovery 0.5 s
            # and the command ends it after 5 s. A busy runner gets further tries, a wrong listing none.
            while not pairs:
                run = subprocess.run(['bash', '-c', command], capture_output=True, text=True, timeout=30)
                pairs = sorted(line.strip() for line in run.stdout.splitlines() if line.strip())
                print('%s: %r -> %r' % (block.where, command, pairs))
                if time.monotonic() > deadline + 8.0:
                    break
            if pairs != _EXPECTED_PAIRS[topic]:
                failures.append('%s: %s listing printed %r, want %r (stderr: %s)'
                                % (block.where, topic, pairs, _EXPECTED_PAIRS[topic], run.stderr[-500:]))
    finally:
        _stop([broadcaster])
    return failures


# compile ---------------------------------------------------------------------

_COMPILE_PACKAGES = ['message_filters', 'tf2_ros', 'tf2_sensor_msgs', 'cv_bridge', 'diagnostic_updater',
                     'moveit_core', 'moveit_ros_planning_interface', 'rclc', 'apriltag_msgs',
                     'image_transport']

_MGI_INCLUDES = '''#if __has_include(<moveit/move_group_interface/move_group_interface.hpp>)
#include <moveit/move_group_interface/move_group_interface.hpp>
#else
#include <moveit/move_group_interface/move_group_interface.h>
#endif
'''


def _python_names():
    """Module import first: on Rolling an import failure is the only allowed SKIP for a tool gate."""
    try:
        import tf2_ros
        from apriltag_msgs.msg import AprilTagDetection, AprilTagDetectionArray
    except ImportError as error:
        print('SKIP: import %s' % (error.name or 'tf2_ros'))
        sys.exit(77)
    failures = []
    missing = [n for n in FIXTURE['tf2_ros_py_exports']['names'] if not hasattr(tf2_ros, n)]
    if missing:
        failures.append('tf2_ros (Python) lacks %s' % missing)
    if hasattr(tf2_ros, 'MessageFilter'):
        failures.append('tf2_ros (Python) has MessageFilter; the references say it does not')
    fields = sorted(AprilTagDetection.get_fields_and_field_types())
    if fields != sorted(FIXTURE['apriltag']['detection_fields']):
        failures.append('AprilTagDetection fields %s differ from the fixture' % fields)
    if not {'header', 'detections'} <= set(AprilTagDetectionArray.get_fields_and_field_types()):
        failures.append('AprilTagDetectionArray lacks header/detections')
    return failures


def _static_broadcaster():
    """What tf2-urdf.md says about the message that the Python StaticTransformBroadcaster keeps for a late
    joiner. The publisher is a recorder: nothing is sent and no node is made."""
    from geometry_msgs.msg import TransformStamped
    from tf2_ros import StaticTransformBroadcaster

    class Recorder:
        def create_publisher(self, *_args, **_options):
            return self

        def publish(self, message):
            self.last = [(t.child_frame_id, t.transform.translation.x) for t in message.transforms]

    def frame(child, x):
        transform = TransformStamped()
        transform.child_frame_id = child
        transform.transform.translation.x = float(x)
        return transform

    def kept(*calls):
        recorder = Recorder()
        broadcaster = StaticTransformBroadcaster(recorder)
        for call in calls:
            broadcaster.sendTransform(call)
        return recorder.last

    single = kept(frame('a', 1), frame('b', 2))
    resent = kept(frame('a', 1), frame('a', 7))
    print('static broadcaster: one call per frame keeps %s, a frame sent again keeps %s' % (single, resent))
    failures = []
    if kept([frame('a', 1), frame('b', 2)]) != [('a', 1.0), ('b', 2.0)]:
        failures.append('one sendTransform() call with a list does not keep all its frames')
    if single != ([('b', 2.0)] if DISTRO == 'humble' else [('a', 1.0), ('b', 2.0)]):
        failures.append('one sendTransform() call per frame keeps %s' % single)
    if DISTRO not in ('jazzy', 'kilted') and resent != [('a', 7.0)]:
        failures.append('a frame that is sent again keeps %s' % resent)
    return failures


def _system_include_dirs():
    """The compiler's own header search path (g++ -v)."""
    result = subprocess.run(['g++', '-x', 'c++', '-E', '-v', '-'], input='', capture_output=True,
                            text=True, timeout=60)
    lines = result.stderr.splitlines()
    try:
        start = lines.index('#include <...> search starts here:') + 1
        end = lines.index('End of search list.')
    except ValueError:
        return []
    return [line.strip() for line in lines[start:end]]


def _shadows_a_system_header(directory, system_dirs):
    """True when a header at the top of *directory* has the name of a system header.

    Added with -isystem, such a directory would hide that header: CycloneDDS installs
    include/idl/string.h and include/dds/features.h, so <cstring> then lacks strlen.
    Those headers are reached from include/ instead."""
    names = [entry for entry in os.listdir(directory) if os.path.isfile(os.path.join(directory, entry))]
    return any(os.path.isfile(os.path.join(system, name)) for name in names for system in system_dirs)


def _include_flags():
    system_dirs = _system_include_dirs()
    dirs = sorted(d for d in glob.glob(os.path.join(PREFIX, 'include', '*'))
                  if os.path.isdir(d) and not _shadows_a_system_header(d, system_dirs))
    dirs.append(os.path.join(PREFIX, 'include'))
    dirs += [d for d in ('/usr/include/eigen3', '/usr/include/opencv4', '/usr/include/bullet')
             if os.path.isdir(d)]
    flags = []
    for directory in dirs:
        flags += ['-isystem', directory]
    return flags


def _cartesian_body():
    block = _one('manipulation.md', 'cpp', 'Plan a Cartesian (straight-line) path')
    code = block.code
    humble_call = re.search(r'//.*?(computeCartesianPath\([^)]*\))', code)
    start = code.index('move_group.computeCartesianPath(')
    end = code.index(');', start) + 2
    humble = code[:start] + 'move_group.' + humble_call.group(1) + ';' + code[end:]
    wrap = ('%s\nvoid plan(moveit::planning_interface::MoveGroupInterface & move_group,\n'
            '          const geometry_msgs::msg::Pose & current_pose) {\n%%s\n}\n' % _MGI_INCLUDES)
    return block, wrap % code, wrap % humble


# What the camera block of perception.md leaves to the reader: the device and its calibration.
_CAMERA_BORDER = '''#include <opencv2/opencv.hpp>
#include <sensor_msgs/msg/camera_info.hpp>
void wait_for_frame();
cv::Mat decode_frame();
sensor_msgs::msg::CameraInfo build_camera_info(const std_msgs::msg::Header &);
'''

# The calls with a node pointer. Up to Kilted the blocks themselves use them; both have to fail later.
_POINTER_FORM_ERRORS = {'lyrical': 'is deprecated', 'rolling': 'non-const lvalue reference'}
_IMAGE_TRANSPORT_POINTER_CALLS = '''#include <image_transport/image_transport.hpp>
#include <rclcpp/rclcpp.hpp>
struct Old : rclcpp::Node {
  Old() : Node("old")
  {
    pub_ = image_transport::create_publisher(this, "camera/image");
    sub_ = image_transport::create_subscription(
      this, "camera/image", [](const sensor_msgs::msg::Image::ConstSharedPtr &) {}, "raw",
      rmw_qos_profile_sensor_data);
  }
  image_transport::Publisher pub_;
  image_transport::Subscriber sub_;
};
'''

# Reads and writes images through the adapter of a block that defines AdaptedImage.
_IMAGE_ADAPTER_MAIN = r'''
#include <iostream>
#include <rclcpp/any_subscription_callback.hpp>
using Image = sensor_msgs::msg::Image;
int failures = 0;
void check(const std::string & name, bool ok) {
  std::cout << (ok ? "ok   " : "FAIL ") << name << std::endl;
  failures += !ok;
}
Image convert(const cv::Mat & mat, const std::string & encoding) {
  std_msgs::msg::Header header;
  header.stamp.sec = 7;
  header.frame_id = "cam";
  Image out;
  AdaptedImage::convert_to_ros_message(cv_bridge::CvImage(header, encoding, mat), out);
  return out;
}
void outgoing(const std::string & name, const cv::Mat & mat, const std::string & encoding) {
  const Image out = convert(mat, encoding);
  const size_t row = mat.cols * mat.elemSize();
  bool ok = out.width == static_cast<uint32_t>(mat.cols) && out.height == static_cast<uint32_t>(mat.rows) &&
    out.step >= row && out.data.size() == static_cast<size_t>(out.step) * out.height &&
    out.encoding == encoding && out.header.stamp.sec == 7 && out.header.frame_id == "cam";
  for (int y = 0; ok && y < mat.rows; ++y) {
    ok = std::equal(mat.ptr(y), mat.ptr(y) + row, out.data.begin() + static_cast<size_t>(y) * out.step);
  }
  check(name, ok);
}
template<class F> void throws(const std::string & name, F && call) {
  bool thrown = false;
  try { call(); } catch (const std::exception &) { thrown = true; }
  check(name, thrown);
}
Image incoming(const std::string & encoding, uint32_t step, size_t size) {
  Image in;
  in.width = 4; in.height = 4; in.encoding = encoding; in.step = step;
  for (size_t i = 0; i < size; ++i) { in.data.push_back(static_cast<uint8_t>(i)); }
  return in;
}
// The short spelling that communication.md names
RCLCPP_USING_CUSTOM_TYPE_AS_ROS_MESSAGE_TYPE(cv_bridge::CvImage, sensor_msgs::msg::Image);
static_assert(rclcpp::TypeAdapter<cv_bridge::CvImage>::is_specialized::value, "the macro has no effect");
cv::Vec3b first(const Image & in) {
  cv_bridge::CvImage out;
  AdaptedImage::convert_to_custom(in, out);
  return out.image.at<cv::Vec3b>(0, 0);
}
int main() {
  cv::Mat full(8, 10, CV_8UC3);
  for (int i = 0; i < 240; ++i) { full.data[i] = static_cast<uint8_t>(i); }
  outgoing("whole image", full, "bgr8");
  outgoing("full-width rows", full.rowRange(2, 5), "bgr8");
  outgoing("crop", full(cv::Rect(2, 1, 4, 3)), "bgr8");
  outgoing("crop at the last corner", full(cv::Rect(6, 5, 4, 3)), "bgr8");
  outgoing("one-row crop", full(cv::Rect(2, 7, 4, 1)), "bgr8");
  outgoing("one-column crop", full(cv::Rect(9, 0, 1, 8)), "bgr8");
  outgoing("padded rows", cv::Mat(2, 2, CV_8UC3, full.data, 12), "bgr8");
  outgoing("mono8", cv::Mat(4, 6, CV_8UC1, cv::Scalar(9)), "mono8");
  outgoing("16UC1", cv::Mat(4, 6, CV_16UC1, cv::Scalar(900)), "16UC1");
  throws("mono8 pixels labelled bgr8", [] { convert(cv::Mat(4, 6, CV_8UC1), "bgr8"); });
  throws("empty cv::Mat", [] { convert(cv::Mat(), "bgr8"); });
  check("bgr8 in", first(incoming("bgr8", 12, 48)) == cv::Vec3b(0, 1, 2));
  check("padded bgr8 in", first(incoming("bgr8", 16, 64)) == cv::Vec3b(0, 1, 2));
  check("rgb8 in", first(incoming("rgb8", 12, 48)) == cv::Vec3b(2, 1, 0));
  check("own crop in", first(convert(full(cv::Rect(2, 1, 4, 3)), "bgr8")) == full.at<cv::Vec3b>(1, 2));
  throws("data shorter than step * height", [] { first(incoming("bgr8", 12, 24)); });
  bool called = false;
  rclcpp::AnySubscriptionCallback<AdaptedImage> callback;
  callback.set([&called](const cv_bridge::CvImage &) { called = true; });
  callback.dispatch(std::make_shared<Image>(incoming("bgr8", 12, 48)), rclcpp::MessageInfo());
  check("callback gets a colour image", called);
  called = false;
  throws("depth image throws before the callback", [&callback] {
    callback.dispatch(std::make_shared<Image>(incoming("16UC1", 8, 32)), rclcpp::MessageInfo());
  });
  check("callback not called", !called);
  return failures ? 1 : 0;
}
'''


def _cpp_units():
    """(name, where, language, source, expect) for this distro. expect is True for a unit that
    compiles, else the text its compile error has to name."""
    units = []
    for name, file, marker in (('cloud_to_map', 'sensor-integration.md', 'class CloudToMap'),
                               ('rgbd', 'perception.md', 'class RGBDProcessor')):
        block = _one(file, 'cpp', marker)
        units.append((name, block.where, 'c++', block.code, True))

    block = _one('communication.md', 'cpp', 'message_filters::Subscriber<Image>')
    includes = [line for line in block.code.splitlines() if line.startswith('#include')]
    body = [line for line in block.code.splitlines() if not line.startswith('#include')]
    units.append(('communication', block.where, 'c++', '\n'.join(
        ['#include <rclcpp/rclcpp.hpp>', '#include <sensor_msgs/msg/image.hpp>',
         '#include <sensor_msgs/msg/camera_info.hpp>'] + includes
        + ['using sensor_msgs::msg::Image;', 'using sensor_msgs::msg::CameraInfo;',
           'struct MyNode : rclcpp::Node {', '  MyNode();',
           '  void synced_callback(const Image::ConstSharedPtr &, const CameraInfo::ConstSharedPtr &) {}',
           '};', 'MyNode::MyNode() : rclcpp::Node("n") {'] + body + ['}']), True))

    block = _one('sensor-integration.md', 'cpp', 'diagnostic_updater')
    units.append(('diagnostics', block.where, 'c++', '#include <rclcpp/rclcpp.hpp>\n'
                  '#include <sensor_msgs/msg/laser_scan.hpp>\n' + block.code, True))

    block = _one('message-types.md', 'cpp', 'joint_1')
    units.append(('joint_state', block.where, 'c++',
                  '#include <rclcpp/rclcpp.hpp>\n#include <sensor_msgs/msg/joint_state.hpp>\n'
                  'struct Harness : rclcpp::Node {\n  Harness() : rclcpp::Node("h") {}\n'
                  '  void on_joint_state(const sensor_msgs::msg::JointState::ConstSharedPtr msg) {\n%s\n  }\n};\n'
                  % block.code.split('// BAD')[0], True))

    block = _one('manipulation.md', 'cpp', 'TimeOptimalTrajectoryGeneration')
    includes = '\n'.join(line for line in block.code.splitlines() if line.startswith('#include'))
    body = '\n'.join(line for line in block.code.splitlines() if not line.startswith('#include'))
    units.append(('time_parameterization', block.where, 'c++', '%s\n%s\nvoid f(\n'
                  '  moveit::planning_interface::MoveGroupInterface & move_group,\n'
                  '  moveit_msgs::msg::RobotTrajectory & trajectory, double path_tolerance,\n'
                  '  double max_velocity_scaling, double max_acceleration_scaling) {\n%s\n}\n'
                  % (includes, _MGI_INCLUDES, body), True))

    publisher = _one('perception.md', 'cpp', 'class CameraDriver')
    subscriber = _one('perception.md', 'cpp', 'class ImageProcessor')
    # One unit for both: each unit with rclcpp costs seconds of the time limit of this gate.
    units.append(('image_transport', publisher.where, 'c++',
                  _CAMERA_BORDER + publisher.code + subscriber.code, True))
    if DISTRO in _POINTER_FORM_ERRORS:
        units.append(('image_transport_pointer', 'control', 'c++', _IMAGE_TRANSPORT_POINTER_CALLS,
                      _POINTER_FORM_ERRORS[DISTRO]))

    block, current, humble = _cartesian_body()
    if DISTRO == 'humble':
        # The block is the Jazzy+ form; Humble must reject it and accept the form its comment gives.
        units.append(('cartesian_jazzy_form_on_humble', block.where, 'c++', current, 'computeCartesianPath'))
        units.append(('cartesian_humble_form', block.where, 'c++', humble, True))
    else:
        units.append(('cartesian', block.where, 'c++', current, True))

    blocks = moveit_blocks()  # raises when the pick() block is not found
    units.append(('moveit_blocks', blocks['pick'].where, 'c++', moveit_unit(blocks, DISTRO == 'humble'), True))

    imu = _one('micro-ros.md', 'c', 'define RCSOFTCHECK')
    checks = [line for line in join_continuations(imu.code).splitlines() if line.startswith('#define RC')]
    twist = _one('micro-ros.md', 'c', 'void enforce_cmd_timeout')
    setup = _one('micro-ros.md', 'c', 'rclc_executor_add_subscription')
    units.append(('micro_ros_subscriber', setup.where, 'c', '\n'.join(
        ['#include <stdio.h>', '#include <rcl/rcl.h>', '#include <rcl/error_handling.h>',
         '#include <rclc/rclc.h>', '#include <rclc/executor.h>',
         '#include <stdint.h>', '#define pdMS_TO_TICKS(ms) (ms)', 'void vTaskDelay(uint32_t ticks);',
         'void set_motor_speeds(double linear, double angular);',
         'static void error_loop(void) { for (;;) { } }'] + checks
        + [twist.code, 'void setup(rcl_node_t node, rclc_support_t support, rcl_allocator_t allocator)',
           '{', setup.code, '}']), True))
    return units


def _error_naming(text, stderr):
    """The compile error that names *text*; None when the compiler failed for anything else."""
    return next((line for line in stderr.splitlines() if re.search(r'\berror: .*' + re.escape(text), line)), None)


_CXX = ['g++', '-std=c++20' if DISTRO in ('lyrical', 'rolling') else '-std=c++17']
_ADAPTER_LIBRARIES = ['cv_bridge', 'rclcpp', 'rcl', 'rmw', 'rcutils', 'tracetools', 'rosidl_runtime_c',
                      'rosidl_typesupport_cpp', 'sensor_msgs__rosidl_typesupport_cpp',
                      'opencv_core', 'opencv_imgproc']


def _run_adapter(flags, workdir):
    """Build the image type adapter of perception.md with _IMAGE_ADAPTER_MAIN and run it. The node of
    communication.md is only compiled and linked; test_perception_examples.py compares the two adapters."""
    block = _one('perception.md', 'cpp', 'struct rclcpp::TypeAdapter<cv_bridge::CvImage')
    node = _one('communication.md', 'cpp', 'class ImageProcessingNode')
    path = os.path.join(workdir, 'image_adapter')
    with open(path + '.cpp', 'w', encoding='utf-8') as handle:
        handle.write(block.code + node.code + _IMAGE_ADAPTER_MAIN)
    library = os.path.join(PREFIX, 'lib')
    start = time.monotonic()
    command = _CXX + ['-Werror=deprecated-declarations'] + flags + [path + '.cpp', '-o', path]
    command += ['-L' + library, '-Wl,-rpath,' + library, '-Wl,--allow-shlib-undefined']
    command += ['-l' + library for library in _ADAPTER_LIBRARIES]
    built = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if built.returncode:
        return 'image type adapter (%s) does not build on %s\n%s' % (block.where, DISTRO, built.stderr[-3000:])
    run = subprocess.run([path], capture_output=True, text=True, timeout=30)
    print('%-32s %-28s exit %d in %.1fs\n%s' % ('image_adapter', block.where, run.returncode,
                                                time.monotonic() - start, run.stdout))
    if run.returncode:
        return 'image type adapter (%s) on %s: exit %d\n%s%s' % (
            block.where, DISTRO, run.returncode, run.stdout, run.stderr[-2000:])
    return None


# The color iterators of message-types.md: both datatypes, both names and both byte orders.
_COLORS_MAIN = r'''
#include <iostream>
#include <string>
int main() {
  using Field = sensor_msgs::msg::PointField;
  int failures = 0;
  for (const std::string name : {"rgb", "rgba"}) {
    for (const uint8_t datatype : {Field::FLOAT32, Field::UINT32}) {
      for (const bool big : {false, true}) {
        sensor_msgs::msg::PointCloud2 cloud;
        Field field;
        field.name = name; field.offset = 4; field.datatype = datatype; field.count = 1;
        cloud.fields = {field};
        cloud.height = 1; cloud.width = 2; cloud.point_step = 8; cloud.row_step = 16; cloud.is_bigendian = big;
        const std::vector<uint8_t> little{0x33, 0x22, 0x11, 0}, large{0, 0x11, 0x22, 0x33};
        for (int point = 0; point < 2; ++point) {
          for (int i = 0; i < 4; ++i) { cloud.data.push_back(0xee); }
          for (const uint8_t byte : big ? large : little) { cloud.data.push_back(byte); }
        }
        int right = 0, seen = 0;
        for_each_color(cloud, [&](uint8_t r, uint8_t g, uint8_t b) {
          ++seen; right += r == 0x11 && g == 0x22 && b == 0x33; });
        const bool ok = seen == 2 && right == 2;
        failures += !ok;
        std::cout << (ok ? "ok   " : "FAIL ") << name << " datatype " << int(datatype) << " big " << big << std::endl;
      }
    }
  }
  return failures;
}
'''


def _run_colors(flags, workdir):
    block = _one('message-types.md', 'cpp', 'PointCloud2ConstIterator<uint8_t>')
    path = os.path.join(workdir, 'colors')
    with open(path + '.cpp', 'w', encoding='utf-8') as handle:
        handle.write(block.code + _COLORS_MAIN)
    start = time.monotonic()
    for command in (_CXX + flags + [path + '.cpp', '-o', path], [path]):
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if result.returncode:
            return 'colors (%s) on %s: exit %d\n%s%s' % (
                block.where, DISTRO, result.returncode, result.stdout, result.stderr[-3000:])
    print('%-32s %-28s exit 0 in %.1fs\n%s' % ('colors', block.where, time.monotonic() - start, result.stdout))
    return None


def _compile(unit, flags, workdir):
    name, where, language, source, expect = unit
    path = os.path.join(workdir, name + ('.c' if language == 'c' else '.cpp'))
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(source)
    command = ['gcc', '-std=gnu11'] if language == 'c' else list(_CXX)
    command += ['-fsyntax-only', '-Werror=deprecated-declarations'] + flags + [path]
    start = time.monotonic()
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    ok = result.returncode == 0
    print('%-32s %-28s %s in %.1fs' % (name, where, 'compiled' if ok else 'rejected', time.monotonic() - start))
    if ok and expect is True:
        return None
    reason = None if ok or expect is True else _error_naming(expect, result.stderr)
    if reason is None:
        return '%s (%s): expected %s on %s\n%s' % (
            name, where, 'success' if expect is True else 'a compile error that names %s' % expect, DISTRO,
            result.stderr[-3000:])
    print('%-32s %s' % (name, reason))
    return None


def check_compile():
    require(_COMPILE_PACKAGES)
    failures = _python_names() + _static_broadcaster()
    for tool in ('gcc', 'g++'):
        if shutil.which(tool) is None:
            failures.append('%s is not installed in the reference image' % tool)
            return failures
    flags = _include_flags()
    workdir = tempfile.mkdtemp(prefix='reference_5c_')
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
            adapter = pool.submit(_run_adapter, flags, workdir)
            results = list(pool.map(lambda unit: _compile(unit, flags, workdir), _cpp_units()))
            results.append(adapter.result())
            results.append(_run_colors(flags, workdir))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return failures + [r for r in results if r]


CHECKS = {'nav2': check_nav2, 'tf': check_tf, 'compile': check_compile}


def main(argv):
    if len(argv) != 2 or argv[1] not in CHECKS:
        sys.exit('usage: check_reference_5c.py {%s}' % '|'.join(sorted(CHECKS)))
    if not DISTRO:
        sys.exit('ROS_DISTRO is not set')
    failures = CHECKS[argv[1]]()
    for failure in failures:
        print('FAIL: ' + failure)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
