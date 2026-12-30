"""Executable checks of the RT data-sharing examples in references/realtime.md.

- The priority-inheritance mutex fence is compiled and run: the mutex must be
  initialised in place, never returned by value (POSIX XSH 2.9.9: using a copy of
  an initialised mutex is undefined behaviour).
- Self-contained fences in the RT data-sharing section must compile as shown.
- Each RealtimePublisher / RealtimeBuffer fence is compiled against signature stubs
  of every realtime_tools major it names (tests/fixtures/rt_stub, upstream lines
  cited there and in docs/sources.json); a fence that names none must compile on all.

Without g++/clang++ the compiler tests are skipped; a skip is not a pass.
"""

import re
import shutil
import subprocess

import pytest

from tests.doc_fences import ROOT, fences, strip_cpp

DOC = 'realtime.md'
STUB = ROOT / 'tests' / 'fixtures' / 'rt_stub' / 'include'
COMPILER = shutil.which('g++') or shutil.which('clang++')
needs_compiler = pytest.mark.skipif(COMPILER is None, reason='no C++ compiler')
ALL_MAJORS = (2, 3, 4, 5)


def _lines():
    return (ROOT / 'references' / DOC).read_text(encoding='utf-8').splitlines()


def _heading_line(title):
    return next(i + 1 for i, line in enumerate(_lines()) if line.strip() == title)


def _fences_between(first_heading, end_heading):
    start, end = _heading_line(first_heading), _heading_line(end_heading)
    return [f for f in fences('cpp', files=[DOC]) if start < f.line < end]


def _section_fences(heading):
    lines = _lines()
    start = _heading_line(heading)
    end = next((i + 1 for i in range(start, len(lines)) if re.match(r'#{1,6} ', lines[i])), len(lines))
    return [f for f in fences('cpp', files=[DOC]) if start < f.line < end]


def _compile(tmp_path, code, flags=(), run=False):
    src = tmp_path / 'snippet.cpp'
    src.write_text(code, encoding='utf-8')
    out = tmp_path / 'snippet'
    cmd = [COMPILER, '-std=c++17', '-Wall', '-Wextra', '-Werror', '-I', str(STUB), *flags, str(src)]
    cmd += ['-pthread', '-o', str(out)] if run else ['-fsyntax-only']
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180), out


# --- R10: priority-inheritance mutex initialised in place ---

def _pi_mutex_fence():
    found = [f for f in fences('cpp', files=[DOC]) if 'PTHREAD_PRIO_INHERIT' in f.code
             and 'pthread_mutexattr_setprotocol' in f.code]
    assert len(found) == 1
    return found[0]


def _pi_function(code):
    """(return type, name, parameters) of the function that sets PTHREAD_PRIO_INHERIT."""
    stripped = strip_cpp(code)
    for match in re.finditer(r'^([A-Za-z_][\w:\s\*&<>]*?)\s*\b(\w+)\s*\(([^)]*)\)\s*\{', stripped, re.M):
        body_start = match.end()
        if 'pthread_mutexattr_setprotocol' in stripped[body_start:body_start + 2000]:
            return match.group(1).strip(), match.group(2), match.group(3).strip()
    return None


def test_pi_mutex_is_not_returned_by_value():
    signature = _pi_function(_pi_mutex_fence().code)
    assert signature, 'no function sets PTHREAD_PRIO_INHERIT'
    returns, _, params = signature
    assert 'pthread_mutex_t' not in returns, (
        f'{returns!r}: returning an initialised pthread_mutex_t hands the caller a copy')
    assert re.search(r'pthread_mutex_t\s*\*', params), 'the mutex must be initialised through a pointer'


@needs_compiler
def test_pi_mutex_initialises_a_member_in_place(tmp_path):
    fence = _pi_mutex_fence()
    signature = _pi_function(fence.code)
    assert signature
    name = signature[1]
    harness = fence.code + '''
#include <cstdio>
struct Shared { int pad; pthread_mutex_t mutex; };
int main()
{
  Shared shared{};
  const int rc = %s(&shared.mutex);
  if (rc != 0) { std::printf("init rc=%%d\\n", rc); return 1; }
  if (pthread_mutex_lock(&shared.mutex) != 0 || pthread_mutex_unlock(&shared.mutex) != 0) return 2;
  return pthread_mutex_destroy(&shared.mutex) == 0 ? 0 : 3;
}
''' % name
    result, binary = _compile(tmp_path, harness, run=True)
    assert result.returncode == 0, result.stderr[-3000:]
    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stdout


@needs_compiler
def test_self_contained_rt_sharing_fences_compile(tmp_path):
    """Fences that include only standard/POSIX headers and use no ROS API must compile as shown."""
    candidates = (_fences_between('### Pre-allocation pattern', '### What to avoid in the RT path')
                  + _section_fences('### Use priority-inheritance mutexes'))
    checked = 0
    for fence in candidates:
        includes = re.findall(r'#include\s*[<"]([^>"]+)[>"]', fence.code)
        if any('/' in inc or inc.endswith('.hpp') for inc in includes) or 'rclcpp' in fence.code:
            continue
        checked += 1
        result, _ = _compile(tmp_path, fence.code)
        assert result.returncode == 0, f'{fence.where} does not compile as shown:\n{result.stderr[-2000:]}'
    assert checked >= 1


# --- R11: RealtimePublisher / RealtimeBuffer per realtime_tools major ---

def _named_majors(code):
    first_comment = next((ln for ln in code.splitlines() if ln.strip().startswith('//')), '')
    if 'realtime_tools' not in first_comment:
        return None
    majors = {int(m) for m in re.findall(r'\b(\d)\.x\b', first_comment)}
    span = re.search(r'\b(\d)\.x-(\d)\.x\b', first_comment)
    if span:
        majors |= set(range(int(span.group(1)), int(span.group(2)) + 1))
    return majors or None


def _wrap(code):
    """Snippet statements go into a function; #include lines stay at file scope."""
    includes = [ln for ln in code.splitlines() if ln.startswith('#include')]
    body = [ln for ln in code.splitlines() if not ln.startswith('#include')]
    prelude = ['#include <memory>', '#include <vector>', '#include "rclcpp/rclcpp.hpp"',
               '#include "sensor_msgs/msg/joint_state.hpp"', '#include "geometry_msgs/msg/twist.hpp"']
    return '\n'.join(prelude + includes + [
        'void snippet(std::shared_ptr<rclcpp::Node> node, rclcpp::Time now,',
        '             std::vector<double> current_positions, geometry_msgs::msg::Twist twist_msg)',
        '{', '  (void)node; (void)now; (void)current_positions; (void)twist_msg;'] + body + ['}', ''])


def _realtime_tools_fences():
    return [f for f in fences('cpp', files=[DOC]) if '#include <realtime_tools/' in f.code]


def test_realtime_tools_fences_exist():
    assert any('RealtimePublisher' in f.code for f in _realtime_tools_fences())


@needs_compiler
@pytest.mark.parametrize('major', ALL_MAJORS)
def test_realtime_tools_fences_compile_for_named_majors(tmp_path, major):
    checked = 0
    for fence in _realtime_tools_fences():
        majors = _named_majors(fence.code) or set(ALL_MAJORS)
        if major not in majors:
            continue
        checked += 1
        result, _ = _compile(tmp_path, _wrap(fence.code), flags=(
            f'-DRT_STUB_MAJOR={major}', '-Wno-unused-variable', '-Wno-unused-but-set-variable'))
        assert result.returncode == 0, (
            f'{fence.where} does not compile against realtime_tools {major}.x:\n{result.stderr[-2000:]}')
    assert checked, f'no RealtimePublisher example covers realtime_tools {major}.x'


# --- Section 8: the I/O thread hands only good samples to read() ---

IO_STUB = r'''
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstddef>
#include <iostream>
#include <limits>
#include <optional>
#include <utility>
namespace rclcpp { struct Time {}; struct Duration {}; }
namespace hardware_interface { enum class return_type {OK, ERROR}; }
namespace realtime_tools
{
template<class T> struct RealtimeThreadSafeBox
{
  std::optional<T> value;
  void set(const T & sample) {value = sample;}
  std::optional<T> try_get() const {return value;}
};
}
constexpr std::size_t kJoints = 2;
constexpr std::chrono::seconds kMaxSampleAge{60};
struct Base
{
  virtual ~Base() = default;
  virtual hardware_interface::return_type read(const rclcpp::Time &, const rclcpp::Duration &) = 0;
};
struct Example : Base
{
  using Frame = std::array<double, 4>;
  struct Serial
  {
    Example & owner;
    std::optional<Frame> read_frame(std::chrono::milliseconds)
    {
      owner.running_ = owner.then.has_value();  // the last frame ends the thread
      return std::exchange(owner.next, std::exchange(owner.then, std::nullopt));
    }
  };
  std::optional<Frame> next, then;
  bool running_ = true;
  Serial serial_{*this};
  std::array<int, kJoints> position_states_{0, 1}, velocity_states_{2, 3};
  Frame states{};
  bool set_state(int handle, double value, bool) {states[handle] = value; return true;}
  hardware_interface::return_type finish_read(bool ok)
  {
    return ok ? hardware_interface::return_type::OK : hardware_interface::return_type::ERROR;
  }
'''
IO_MAIN = r'''
};
void round(
  Example & example, std::optional<Example::Frame> frame, std::optional<Example::Frame> then = std::nullopt)
{
  example.next = frame;
  example.then = then;
  example.running_ = true;
  example.io_thread_func();
  std::cout << (example.read({}, {}) == hardware_interface::return_type::OK ? "OK" : "ERROR");
  for (double value : example.states) {std::cout << ' ' << value;}
  std::cout << std::endl;
}
int main()
{
  const double nan = std::nan(""), inf = std::numeric_limits<double>::infinity();
  for (int place = 0; place < 4; ++place) {
    for (double bad : {nan, inf, -inf}) {
      Example::Frame frame{1, 2, 3, 4};
      frame[place] = bad;
      Example fresh;
      round(fresh, frame);
    }
  }
  Example example;
  round(example, std::nullopt);
  round(example, Example::Frame{1, 0, -3, 4});
  round(example, Example::Frame{nan, 9, 9, 9});
  round(example, Example::Frame{5, 6, 7, 8});
  round(example, Example::Frame{9, 9, nan, 9}, Example::Frame{8, 7, 6, 5});  // the thread goes on
}
'''
PARSE = '''
  static Sample parse_frame(const Frame & f) {return {{f[0], f[1]}, {f[2], f[3]}, {}};}
'''


def _io_rows(tmp_path, code):
    result, binary = _compile(tmp_path, IO_STUB + code + PARSE + IO_MAIN, run=True)
    assert result.returncode == 0, result.stderr[-2000:]
    return subprocess.run([str(binary)], capture_output=True, text=True, timeout=30, check=True).stdout.splitlines()


IO_ROWS = 13 * ['ERROR 0 0 0 0'] + ['OK 1 0 -3 4', 'OK 1 0 -3 4', 'OK 5 6 7 8', 'OK 8 7 6 5']


@needs_compiler
def test_the_io_thread_drops_samples_that_are_not_finite(tmp_path):
    found = [f.code for f in fences('cpp', files=[DOC]) if 'io_thread_func' in f.code]
    assert len(found) == 1
    assert _io_rows(tmp_path, found[0]) == IO_ROWS
    for old, new in ((r'continue;', 'break;'),
                     (r'if \(!std::all_of\((?:.*\n){4}.*\}\n', '(void)finite;\n'), (r'velocities\.', 'positions.'),
                     (r'positions\.(?=begin|end)', 'velocities.'), (r'std::isfinite\(value\)', '!std::isnan(value)')):
        wrong, count = re.subn(old, new, found[0])
        assert count and _io_rows(tmp_path, wrong) != IO_ROWS, old
