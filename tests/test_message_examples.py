"""Execute the examples of message-types.md: quaternion correction, image stamp, packed color, image size and units."""

import ast
import math
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from tests import stubs_5c
from tests.doc_fences import REFERENCES, fences

GXX = shutil.which('g++')
needs_gxx = pytest.mark.skipif(GXX is None, reason='g++ not available (skipped, not passed)')


def _fence(lang, marker, name='message-types.md'):
    found = [f for f in fences(lang, [name]) if marker in f.code]
    assert len(found) == 1, 'expected one %s block containing %r, found %d' % (lang, marker, len(found))
    return found[0]


def _section(heading):
    text = (REFERENCES / 'message-types.md').read_text(encoding='utf-8')
    start = text.index('\n%s\n' % heading) + 1
    level = heading.split(' ')[0]
    return re.split(r'\n%s ' % level, text[start:])[0]


@pytest.fixture(scope='module')
def normalize():
    text = (Path(__file__).resolve().parents[1] / 'references/message-types.md').read_text(encoding='utf-8')
    block = next(code for code in re.findall(r'```python\n(.*?)```', text, re.S)
                 if 'def normalize_xyzw(' in code)
    namespace = {}
    exec(compile(ast.parse(block), 'documented-normalization-example', 'exec'), namespace)
    return namespace['normalize_xyzw']


@pytest.mark.parametrize('values, expected', [
    ((0, 0, 0, 2), (0, 0, 0, 1)),
    ((1, 2, 2, 4), (0.2, 0.4, 0.4, 0.8)),
    ((-1, -2, -2, -4), (-0.2, -0.4, -0.4, -0.8)),
    ((1e-300,) * 4, (0.5,) * 4), ((1e300,) * 4, (0.5,) * 4),
    ((1e308,) * 4, (0.5,) * 4),
    ((5e-324, 5e-324, 0, 0), (math.sqrt(0.5), math.sqrt(0.5), 0, 0)),
])
def test_normalization_preserves_direction_and_produces_unit_norm(normalize, values, expected):
    result = normalize(values)
    assert math.hypot(*result) == pytest.approx(1.0)
    assert all(math.isfinite(value) for value in result)
    assert result == pytest.approx(expected)
    assert normalize(result) == pytest.approx(result)


@pytest.mark.parametrize('values', [
    (0, 0, 0, 0), (math.nan, 0, 0, 1), (0, math.inf, 0, 1),
    (0, 0, -math.inf, 1), (0, 0, 0), (0, 0, 0, 1, 2),
])
def test_undefined_orientation_is_rejected(normalize, values):
    with pytest.raises(ValueError):
        normalize(values)


# header stamps ---------------------------------------------------------------

def test_the_image_stamp_is_read_before_the_image_is_made():
    events = []

    def image():
        events.append('image')
        return SimpleNamespace(header=SimpleNamespace(stamp=None, frame_id=''))

    def now():
        events.append('stamp')
        return SimpleNamespace(to_msg=lambda: 'time of the frame')

    names = {'Image': image, 'self': SimpleNamespace(get_clock=lambda: SimpleNamespace(now=now))}
    exec(_fence('python', 'msg = Image()').code, names)  # noqa: S102 - trusted repository example
    assert events == ['stamp', 'image']
    assert vars(names['msg'].header) == {'stamp': 'time of the frame', 'frame_id': 'camera_optical_frame'}


@needs_gxx
def test_the_cpp_image_stamp_is_read_before_the_image_is_made(tmp_path):
    block = _fence('cpp', 'make_shared<sensor_msgs::msg::Image>')
    assert block.code.index('now()') < block.code.index('make_shared')
    source = tmp_path / 'stamp.cpp'
    source.write_text('#include <rclcpp/rclcpp.hpp>\n#include <sensor_msgs/msg/image.hpp>\n'
                      'struct Camera : rclcpp::Node {\nvoid capture() {\n%s}\n};\n' % block.code, encoding='utf-8')
    tree = stubs_5c.build_ros_tree('jazzy', tmp_path / 'inc')
    built = subprocess.run([GXX, '-std=c++17', '-fsyntax-only', '-I', str(tree), str(source)],
                           capture_output=True, text=True, timeout=120)
    assert built.returncode == 0, built.stderr[-3000:]


def test_no_example_stamps_with_a_clock_of_its_own():
    """rclcpp::Clock() is the system clock: it ignores use_sim_time. Only examples marked BAD may use it."""
    wrong, marked = [], 0
    for block in fences('cpp'):
        lines = block.code.splitlines()
        for number, line in enumerate(lines):
            if re.search(r'stamp\s*=\s*rclcpp::Clock\(', line):
                bad = number > 0 and lines[number - 1].strip().startswith('// BAD')
                marked += bad
                wrong += [] if bad else ['%s:%d' % (block.path.name, block.line + number)]
    assert wrong == []
    assert marked == 1


# packed color ----------------------------------------------------------------

_UNPACK_MAIN = r'''
#include <cstdio>
#include <initializer_list>
int main() {
  for (uint32_t bits : {0x00112233u, 0xff112233u, 0x00ffffffu, 0x7fc00001u, 0u}) {
    struct { float x, y, z, rgb; } point{};
    std::memcpy(&point.rgb, &bits, sizeof(bits));
    const Color c = unpack_rgb(point.rgb);
    std::printf("%02x%02x%02x\n", c.r, c.g, c.b);
  }
}
'''
_OPTIMIZED = ['-std=c++17', '-O2', '-Wall', '-Wextra', '-Wpedantic', '-Wstrict-aliasing=2', '-Werror']


@needs_gxx
def test_the_packed_color_example_reads_the_bits(tmp_path):
    source = tmp_path / 'color.cpp'
    source.write_text(_fence('cpp', 'std::memcpy(').code + _UNPACK_MAIN, encoding='utf-8')
    built = subprocess.run([GXX, *_OPTIMIZED, str(source), '-o', str(tmp_path / 'color')],
                           capture_output=True, text=True, timeout=60)
    assert built.returncode == 0, built.stderr
    run = subprocess.run([str(tmp_path / 'color')], capture_output=True, text=True, timeout=30)
    assert run.stdout.split() == ['112233', '112233', 'ffffff', 'c00001', '000000']


@needs_gxx
def test_gcc_refuses_the_cast_that_the_reference_warns_of(tmp_path):
    macros = subprocess.run([GXX, '-dM', '-E', '-x', 'c++', '/dev/null'], capture_output=True, text=True).stdout
    if '__clang__' in macros:
        pytest.skip('clang does not report this cast')
    cast = re.search(r'`(\*reinterpret_cast<const uint32_t \*>\(&rgb\))`', _section('### Key conventions')).group(1)
    source = tmp_path / 'cast.cpp'
    source.write_text('#include <cstdint>\nuint32_t bits(float rgb);\nuint32_t bits(float rgb) { return %s; }\n' % cast,
                      encoding='utf-8')
    built = subprocess.run([GXX, *_OPTIMIZED, '-c', str(source), '-o', str(tmp_path / 'cast.o')],
                           capture_output=True, text=True, timeout=60)
    assert built.returncode != 0 and 'strict-aliasing' in built.stderr


# CameraInfo ------------------------------------------------------------------

# Sizes that image_geometry gives for a calibration of 1920x1200: (binning_x, binning_y, roi width, roi height).
@pytest.mark.parametrize('settings,size', [
    ((0, 0, 0, 0), (1920, 1200)), ((1, 1, 0, 0), (1920, 1200)), ((2, 2, 0, 0), (960, 600)),
    ((2, 1, 0, 0), (960, 1200)), ((2, 2, 800, 400), (400, 200)), ((0, 0, 800, 400), (800, 400))])
def test_the_image_size_follows_from_calibration_binning_and_roi(settings, size):
    names = dict(zip(('binning_x', 'binning_y', 'roi_width', 'roi_height'), settings), width=1920, height=1200)
    exec(_fence('text', 'image_width =').code, names)  # noqa: S102 - trusted repository example
    assert (names['image_width'], names['image_height']) == size


def test_camera_info_shows_every_field_and_both_cameras_of_a_stereo_pair():
    # Field names of sensor_msgs/msg/CameraInfo, the same on all five distributions.
    listed = re.findall(r'^\S+ (\w+)', _fence('text', 'string distortion_model').code, re.M)
    assert listed == ['header', 'height', 'width', 'distortion_model', 'd', 'k', 'r', 'p',
                      'binning_x', 'binning_y', 'roi']
    section = ' '.join(_section('## 7. Camera intrinsics (`CameraInfo`)').split())
    stereo = section[section.index('stereo pair:'):section.index('Source:')]
    first, second = stereo.split('second (right) camera')
    assert '`Tx = 0` and `Ty = 0`' in first
    assert "`Ty = 0` and `Tx = -fx' * B`" in second
    assert 'must match the Image dimensions' not in section


# units -----------------------------------------------------------------------

def _units():
    """{quantity: (unit, notes)} of the table of units."""
    rows = [[cell.strip() for cell in line.strip('|').split('|')]
            for line in _section('## 12. Standard units (REP-103)').split('\n### ')[0].splitlines()
            if line.startswith('|')]
    return {quantity: (unit, notes) for quantity, unit, notes in rows[2:]}


@pytest.mark.parametrize('message,unit', [  # as the comments of the message definitions say
    ('sensor_msgs/NavSatFix', 'degrees'), ('geographic_msgs/GeoPoint', 'degrees'),
    ('sensor_msgs/BatteryState', 'ampere-hours')])
def test_the_table_of_units_names_the_messages_with_another_unit(message, unit):
    assert [row[0].split(' (')[0] for row in _units().values() if message in row[1]] == [unit]


def test_radians_stay_the_default_and_no_rule_excludes_the_documented_units():
    units = _units()
    assert units['Angle'][0] == 'radians (rad)'
    text = ' '.join(_section('## 12. Standard units (REP-103)').split())
    assert 'message definition wins' in text
    assert 'never' not in text.split('### ')[0].lower()


def test_static_transforms_are_not_described_as_a_history():
    section = ' '.join(_section('### `tf2_msgs/msg/TFMessage`').split())
    assert 'all previously published' not in section
    assert 'not the history' in section and 'references/tf2-urdf.md' in section
