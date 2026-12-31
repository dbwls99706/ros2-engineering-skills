"""Camera, depth and sensor subscription examples of the references, taken out of the documents and run.

What the drivers offer: tests/fixtures/upstream_sensor_drivers.json. The C++ blocks are compiled
with the stub trees of tests/stubs_5c.py, which stand in for ROS, cv_bridge and OpenCV; the
reference suite (check_reference_5c.py compile) builds the same blocks with the installed ones.
No camera and no ROS node is used here.
"""
import ast
import json
import re
import shlex
import shutil
import subprocess

import pytest
import yaml

from scripts import qos_audit
from tests import stubs_5c
from tests.doc_fences import REFERENCES, ROOT, fences, join_continuations, strip_cpp

DRIVERS = json.loads((ROOT / 'tests/fixtures/upstream_sensor_drivers.json').read_text(encoding='utf-8'))
GXX = shutil.which('g++')
needs_gxx = pytest.mark.skipif(GXX is None, reason='g++ not available (skipped, not passed)')


def _fence(name, lang, marker):
    found = [f for f in fences(lang, [name]) if marker in f.code]
    assert len(found) == 1, '%s: expected one %s block containing %r, found %d' % (name, lang, marker, len(found))
    return found[0]


def _commands(code, start):
    """The words of each command of a bash block that starts with these words."""
    lines = [line.strip() for line in join_continuations(code).splitlines()]
    return [shlex.split(line, comments=True) for line in lines if line.startswith(start)]


def test_driver_fixture_sources_are_registered():
    registry = json.loads((ROOT / 'docs/sources.json').read_text(encoding='utf-8'))
    ids = {entry['id'] for entry in registry['sources']}
    cited = {source for group in DRIVERS.values() if isinstance(group, dict) for source in group['sources']}
    assert cited and sorted(cited - ids) == []


# image_transport -------------------------------------------------------------

# What the camera block leaves to the reader: the device and its calibration.
_CAMERA_BORDER = '''#include <opencv2/opencv.hpp>
#include <sensor_msgs/msg/camera_info.hpp>
void wait_for_frame();
cv::Mat decode_frame();
sensor_msgs::msg::CameraInfo build_camera_info(const std_msgs::msg::Header &);
'''
_POINTER_FORM = '''#include <image_transport/image_transport.hpp>
struct Old : rclcpp::Node {
  Old() : Node("old") {
    pub_ = image_transport::create_publisher(this, "camera/image");
    sub_ = image_transport::create_subscription(
      this, "camera/image", [](const sensor_msgs::msg::Image::ConstSharedPtr &) {}, "compressed",
      rmw_qos_profile_sensor_data);
  }
  image_transport::Publisher pub_;
  image_transport::Subscriber sub_;
};
'''


def _syntax_check(code, distro, tmp_path):
    tree = stubs_5c.build_ros_tree(distro, tmp_path / 'inc')
    source = tmp_path / 'unit.cpp'
    source.write_text(code, encoding='utf-8')
    return subprocess.run(
        [GXX, '-std=c++17', '-fsyntax-only', '-Werror=deprecated-declarations', '-I', str(tree), str(source)],
        capture_output=True, text=True, timeout=120)


@needs_gxx
@pytest.mark.parametrize('distro', stubs_5c.DISTROS)
@pytest.mark.parametrize('marker,border', [('class CameraDriver', _CAMERA_BORDER), ('class ImageProcessor', '')])
def test_image_transport_examples_compile_on_every_distro(marker, border, distro, tmp_path):
    block = _fence('perception.md', 'cpp', marker)
    result = _syntax_check(border + block.code, distro, tmp_path)
    assert result.returncode == 0, '%s on %s:\n%s' % (block.where, distro, result.stderr[-3000:])


@needs_gxx
@pytest.mark.parametrize('distro', stubs_5c.DISTROS)
def test_the_node_pointer_form_is_refused_where_it_is_deprecated_or_gone(distro, tmp_path):
    result = _syntax_check(_POINTER_FORM, distro, tmp_path)
    assert (result.returncode == 0) == (distro in ('humble', 'jazzy', 'kilted')), result.stderr[-3000:]


def test_the_compressed_subscriber_is_not_said_to_fall_back():
    text = (REFERENCES / 'perception.md').read_text(encoding='utf-8')
    section = text[text.index('## 1. image_transport'):text.index('## 2. cv_bridge')]
    assert 'best available' not in section and 'automatically advertises' not in section
    assert 'TransportLoadException' in section
    assert 'compressed-image-transport' in section


def test_the_camera_example_stamps_between_arrival_and_decoding():
    code = strip_cpp(_fence('perception.md', 'cpp', 'class CameraDriver').code)
    arrived, stamped, decoded = (code.index(text) for text in ('wait_for_frame()', 'header.stamp =', 'decode_frame()'))
    assert arrived < stamped < decoded


def test_the_point_example_takes_frame_and_stamp_of_its_image():
    code = strip_cpp(_fence('tf2-urdf.md', 'cpp', 'point_in_camera;').code)
    assert re.search(r'point_in_camera\.header\s*=\s*image_msg->header;', code)
    assert 'now()' not in code


# cv_bridge type adapter ------------------------------------------------------

_ADAPTER_FILES = ('perception.md', 'communication.md')
_ADAPTER_MAIN = r'''
#include <cassert>
#include <iostream>
using Image = sensor_msgs::msg::Image;
template<class F> bool throws(F && call) {
  try { call(); } catch (const std::exception &) { return true; }
  return false;
}
int main() {
  std_msgs::msg::Header header;
  header.stamp.sec = 7;
  header.frame_id = "cam";
  uint8_t pixels[24];
  for (int i = 0; i < 24; ++i) { pixels[i] = static_cast<uint8_t>(i); }
  Image out;
  AdaptedImage::convert_to_ros_message(
    cv_bridge::CvImage(header, "bgr8", cv::Mat(2, 2, CV_8UC3, pixels, 12)), out);
  std::cout << "header " << out.header.stamp.sec << ' ' << out.header.frame_id << '\n';
  std::cout << "size " << (out.data.size() == static_cast<size_t>(out.step) * out.height) << '\n';
  std::cout << "second row " << static_cast<int>(out.data.at(out.step)) << '\n';
  AdaptedImage::convert_to_ros_message(cv_bridge::CvImage(header, "mono8", cv::Mat(2, 2, CV_8UC1)), out);
  std::cout << "mono8 as " << out.encoding << '\n';
  std::cout << "mono8 labelled bgr8 " << (throws([&] {
    AdaptedImage::convert_to_ros_message(cv_bridge::CvImage(header, "bgr8", cv::Mat(2, 2, CV_8UC1)), out);
  }) ? "refused" : "sent") << '\n';
  Image in;
  in.width = 2; in.height = 2; in.encoding = "rgb8"; in.step = 6; in.header = header;
  in.data.assign(pixels, pixels + 12);
  cv_bridge::CvImage received;
  AdaptedImage::convert_to_custom(in, received);
  std::cout << "blue of an rgb8 pixel " << static_cast<int>(received.image.data[0])
            << " in " << received.header.frame_id << '\n';
  in.data.resize(6);
  std::cout << "short data " << (throws([&] { AdaptedImage::convert_to_custom(in, received); }) ? "refused" : "read")
            << '\n';
}
'''


_NODE_MAIN = r'''
#include <iostream>
int main() {
  ImageProcessingNode node;
  cv_bridge::CvImage input(std_msgs::msg::Header(), "bgr8", cv::Mat(2, 2, CV_8UC3));
  input.header.stamp.sec = 7;
  input.header.frame_id = "cam";
  rclcpp::Subscription<AdaptedImage>::last()(input);
  const auto & sent = rclcpp::Publisher<AdaptedImage>::last();
  std::cout << sent.header.stamp.sec << ' ' << sent.header.frame_id << ' ' << sent.encoding << ' ' << sent.height;
}
'''


def _run_with_stubs(where, code, tmp_path):
    tree = stubs_5c.build_ros_tree('jazzy', tmp_path / 'inc')
    source = tmp_path / 'example.cpp'
    source.write_text(code, encoding='utf-8')
    built = subprocess.run([GXX, '-std=c++17', '-Wall', '-I', str(tree), str(source), '-o', str(tmp_path / 'example')],
                           capture_output=True, text=True, timeout=120)
    assert built.returncode == 0, '%s:\n%s' % (where, built.stderr[-3000:])
    return subprocess.run([str(tmp_path / 'example')], capture_output=True, text=True, timeout=30).stdout.splitlines()


@needs_gxx
def test_the_node_with_the_adapter_publishes_with_the_header_of_its_input(tmp_path):
    adapter = _fence('communication.md', 'cpp', 'struct rclcpp::TypeAdapter<')
    node = _fence('communication.md', 'cpp', 'class ImageProcessingNode')
    assert _run_with_stubs(node.where, adapter.code + node.code + _NODE_MAIN, tmp_path) == ['7 cam bgr8 2']


def test_both_references_show_the_same_adapter():
    """The reference suite builds the one of perception.md with the installed cv_bridge."""
    adapters = [re.search(r'^template<>\nstruct rclcpp::TypeAdapter<.*?^};', _fence(
        name, 'cpp', 'struct rclcpp::TypeAdapter<').code, re.S | re.M).group() for name in _ADAPTER_FILES]
    assert adapters[0] == adapters[1]


@needs_gxx
@pytest.mark.parametrize('name', _ADAPTER_FILES)
def test_the_image_adapter_keeps_the_header_and_the_encoding(name, tmp_path):
    block = _fence(name, 'cpp', 'struct rclcpp::TypeAdapter<')
    assert _run_with_stubs(block.where, block.code + _ADAPTER_MAIN, tmp_path) == [
        'header 7 cam', 'size 1', 'second row 12', 'mono8 as mono8', 'mono8 labelled bgr8 refused',
        'blue of an rgb8 pixel 2 in cam', 'short data refused']


# camera drivers --------------------------------------------------------------

def test_usb_cam_parameters_exist_and_reach_the_node_the_command_starts():
    driver = DRIVERS['usb_cam']
    block = _fence('sensor-integration.md', 'yaml', 'video_device:')
    (key, body), = yaml.safe_load(block.code).items()
    parameters = body['ros__parameters']
    assert sorted(set(parameters) - set(driver['parameters'])) == []
    assert parameters['frame_id'] == 'camera_front_optical_frame'

    blocks = [f.code for f in fences('bash', ['sensor-integration.md'])]
    command, = [words for code in blocks for words in _commands(code, 'ros2 run %s ' % driver['node'])]
    assert command[3] == driver['executable']
    rules = dict(rule.split(':=') for flag, rule in zip(command, command[1:]) if flag == '-r')
    namespace, node = rules.get('__ns', ''), rules.get('__node', driver['node'])
    assert key == '%s/%s' % (namespace, node)
    assert '# ' + command[command.index('--params-file') + 1] in block.code

    echoed = {words[-1] for code in blocks for words in _commands(code, 'ros2 topic echo')
              if 'header.frame_id' in words}
    assert echoed == {namespace + '/image_raw', namespace + '/camera_info'}


def _realsense_launches():
    return [(f, words) for f in fences('bash')
            for words in _commands(f.code, 'ros2 launch realsense2_camera rs_launch.py')]


def test_realsense_arguments_exist_in_the_released_launch_file():
    known = set(DRIVERS['realsense2_camera']['launch_arguments'])
    given = {(f.where, word.split(':=')[0]) for f, words in _realsense_launches() for word in words[4:] if ':=' in word}
    assert {(where, name) for where, name in given if name not in known} == set()
    assert {'depth_module.depth_profile', 'rgb_camera.color_profile'} <= {name for _, name in given}
    assert not {'depth_module.profile', 'rgb_camera.profile'} & known  # the names up to 4.54.1


# registered depth ------------------------------------------------------------

WIDTH = 640
DEPTH_FX, COLOR_FX, CENTER = 382.0, 607.0, 319.5
BASELINE = 0.015  # the colour camera is this far to the right of the depth camera
BOX = 0.2         # a box 0.4 m wide, 0.7 m away, in front of a wall at 2.5 m
CAMERA = '/camera/camera/'


def _render(fx, position):
    """(depth, colour) of one image row of a camera at x = *position* that looks at the box."""
    row = []
    for u in range(WIDTH):
        on_box = abs(position + (u - CENTER) / fx * 0.7) <= BOX
        row.append((0.7, 'box') if on_box else (2.5, 'wall'))
    return [depth for depth, _ in row], [colour for _, colour in row]


# Topic -> (row, focal length of its camera, position of its camera) for a RealSense with align_depth.enable.
_TOPICS = {
    CAMERA + 'depth/image_rect_raw': (_render(DEPTH_FX, 0.0)[0], DEPTH_FX, 0.0),
    CAMERA + 'aligned_depth_to_color/image_raw': (_render(COLOR_FX, BASELINE)[0], COLOR_FX, BASELINE),
    CAMERA + 'color/image_raw': (_render(COLOR_FX, BASELINE)[1], COLOR_FX, BASELINE),
}


def _cloud_errors(remappings, humble):
    """(points with the wrong colour, largest error of the box edges in m) of point_cloud_xyzrgb.

    It gives the depth of pixel u the colour of pixel u and the coordinates of the CameraInfo: on
    Humble from its own topic, from Jazzy on from the camera_info beside the colour image.
    """
    depths, _, position = _TOPICS[remappings['depth_registered/image_rect']]
    colours = _TOPICS[remappings['rgb/image_rect_color']][0]
    info = remappings['rgb/camera_info'] if humble else \
        remappings['rgb/image_rect_color'].rsplit('/', 1)[0] + '/camera_info'
    fx = next(fx for topic, (_, fx, _) in _TOPICS.items() if topic.rsplit('/', 1)[0] == info.rsplit('/', 1)[0])
    points = [(position + (u - CENTER) / fx * depth, 'box' if depth < 1 else 'wall', colours[u])
              for u, depth in enumerate(depths)]
    box = [x for x, seen, _ in points if seen == 'box']
    return (sum(seen != colour for _, seen, colour in points),
            max(abs(min(box) + BOX), abs(max(box) - BOX)))


def _documented_remappings():
    block = _fence('perception.md', 'python', 'PointCloudXyzrgbNode')
    call = ast.parse(block.code.strip()).body[0].value
    arguments = {keyword.arg: ast.literal_eval(keyword.value) for keyword in call.keywords}
    assert (arguments['package'], arguments['plugin']) == (
        'depth_image_proc', 'depth_image_proc::PointCloudXyzrgbNode')
    return dict(arguments['remappings'])


@pytest.mark.parametrize('humble', [True, False])
def test_the_documented_cloud_has_the_right_colours_and_coordinates(humble):
    remappings = _documented_remappings()
    wrong, edge = _cloud_errors(remappings, humble)
    assert wrong == 0
    assert edge < 0.002
    assert remappings['points'].startswith(CAMERA)
    # The driver's own cloud has this name.
    assert remappings['points'] != CAMERA + 'depth/color/points'


@pytest.mark.parametrize('humble', [True, False])
def test_raw_depth_in_the_documented_block_gives_wrong_colours_and_coordinates(humble):
    raw = {**_documented_remappings(), 'depth_registered/image_rect': CAMERA + 'depth/image_rect_raw'}
    wrong, edge = _cloud_errors(raw, humble)
    assert wrong > 50 and edge > 0.05
    text = ' '.join((ROOT / 'references/perception.md').read_text(encoding='utf-8').split())
    assert 'with colors on the wrong points and with wrong coordinates' in text


def test_no_example_pairs_raw_depth_with_the_colour_image():
    """Raw depth and colour are two cameras: a pair of them has no matching pixels."""
    paired = [f.where for f in fences(None, ['perception.md'])
              if 'color/image_raw' in f.code and 'depth/image_rect_raw' in f.code]
    assert paired == []


# Sensor subscriptions --------------------------------------------------------

_SENSOR_TYPES = {'sensor_msgs/msg/' + name for name in ('Image', 'PointCloud2', 'LaserScan', 'Imu')}
_SENSOR_TOPICS = {'scan', 'imu', 'image_raw', 'input_image', 'points'}  # for a type that the block does not qualify


def _sensor_subscriptions(tmp_path):
    for block in fences(('python', 'cpp')):
        if 'create_subscription' in block.code:
            suffix = 'py' if block.lang == 'python' else 'cpp'
            (tmp_path / ('%s_%d.%s' % (block.path.stem, block.line, suffix))).write_text(block.code, encoding='utf-8')
    for endpoint in qos_audit.scan(tmp_path).endpoints:
        topic = (endpoint.topic or '').rsplit('/', 1)[-1]
        if endpoint.kind == 'subscription' and (
                endpoint.msg_type in _SENSOR_TYPES or endpoint.msg_type is None and topic in _SENSOR_TOPICS):
            yield endpoint


def test_sensor_subscriptions_connect_to_best_effort_and_to_reliable_drivers(tmp_path):
    offered = [qos_audit._standard('sensor_data'), qos_audit._standard('default')]
    refused, read = [], set()
    for endpoint in _sensor_subscriptions(tmp_path):
        if endpoint.qos is None:
            continue  # a profile with a deadline in communication.md, or one from a variable
        read.add(endpoint.location.split('_')[0])
        if any(qos_audit.evaluate(driver, endpoint.qos).status == qos_audit.INCOMPATIBLE for driver in offered):
            refused.append(endpoint.location)
    assert refused == []
    assert {'communication', 'nodes-executors', 'perception', 'sensor-integration'} <= read
