"""micro-ROS reference blocks run against models of the cited upstream code.

C blocks are compiled with the stubs in tests/stubs_5c.py and executed with a mock
clock, executor and motor output (no device, no RTOS). Without a C compiler those
tests are skipped, never passed.
"""

import math
import re
import shlex
import shutil
import subprocess

import pytest

from tests import distro_status, stubs_5c
from tests.doc_fences import fences, join_continuations, strip_cpp

FACTS = stubs_5c.FIXTURE['micro_ros']
UROS = 'micro-ros.md'
CC = shutil.which('gcc') or shutil.which('cc')
needs_cc = pytest.mark.skipif(CC is None, reason='C compiler not available (skipped, not passed)')


def _fence(lang, *markers):
    found = [f for f in fences(lang, [UROS]) if all(m in f.code for m in markers)]
    assert len(found) == 1, (markers, len(found))
    return found[0]


def _build(tmp_path, name, sources, defines=()):
    tree = stubs_5c.build_uros_tree(tmp_path / 'inc')
    paths = []
    for i, text in enumerate(sources):
        path = tmp_path / ('%s_%d.c' % (name, i))
        path.write_text(text, encoding='utf-8')
        paths.append(str(path))
    exe = tmp_path / name
    cmd = [CC, '-std=c11', '-I', str(tree)] + ['-D' + d for d in defines] + paths + ['-o', str(exe)]
    build = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert build.returncode == 0, build.stderr[-2500:]
    return exe


# R36-a -----------------------------------------------------------------------

def test_custom_transport_framing_matches_the_link_kind():
    """custom_transport.h (jazzy@f739ba3) L30-31, L45/L55: first argument is `bool framing`;
    micro_ros_arduino serial transports pass true, UDP passes false."""
    block = _fence('c', 'rmw_uros_set_custom_transport(')
    raw = block.code[block.code.index('rmw_uros_set_custom_transport('):]
    lines = raw.splitlines()
    end = next(i for i, line in enumerate(lines) if ');' in line.split('//')[0])
    raw = '\n'.join(lines[:end + 1])
    first = strip_cpp(raw).split('(', 1)[1].split(',')[0].strip()
    assert first == ('true' if FACTS['framing_stream'] else 'false'), block.where  # the example is a byte stream
    comment = ' '.join(re.findall(r'//([^\n]*)', raw))
    stream, packet = {'serial', 'uart', 'usb cdc', 'spi'}, {'udp', 'can'}
    parts = re.split(r'\b(true|false)\b', comment)
    claims = {parts[i]: parts[i + 1].lower() for i in range(1, len(parts) - 1, 2)}
    assert set(claims) == {'true', 'false'}, comment
    named = {lit: {k for k in stream | packet if re.search(r'\b%s\b' % k, text)} for lit, text in claims.items()}
    assert named['true'] and named['true'] <= stream, comment
    assert named['false'] and named['false'] <= packet, comment


# R36-b / R36-c ---------------------------------------------------------------

_IMU_HARNESS = r'''
#include <setjmp.h>
#include <uros_stub.h>
static jmp_buf done;
static int loops, spun, inits_in_loop, published;
static long long first_sec = -1;
rcl_allocator_t rcl_get_default_allocator(void) { rcl_allocator_t a = {0}; return a; }
rcl_ret_t rclc_support_init(rclc_support_t * s, int c, const char * const * v, rcl_allocator_t * a)
{ (void)s; (void)c; (void)v; (void)a; return RCL_RET_OK; }
rcl_ret_t rclc_node_init_default(rcl_node_t * n, const char * a, const char * b, rclc_support_t * s)
{ (void)n; (void)a; (void)b; (void)s; return RCL_RET_OK; }
rcl_ret_t rclc_publisher_init_best_effort(rcl_publisher_t * p, rcl_node_t * n, const void * t, const char * x)
{ (void)p; (void)n; (void)t; (void)x; return RCL_RET_OK; }
rcl_ret_t rclc_subscription_init_default(rcl_subscription_t * p, rcl_node_t * n, const void * t, const char * x)
{ (void)p; (void)n; (void)t; (void)x; return RCL_RET_OK; }
rcl_ret_t rclc_timer_init_default(rcl_timer_t * t, rclc_support_t * s, int64_t p, rcl_timer_callback_t cb)
{ (void)s; (void)p; t->cb = cb; return RCL_RET_OK; }
rcl_ret_t rclc_executor_init(rclc_executor_t * e, rcl_context_t * c, size_t n, rcl_allocator_t * a)
{ (void)c; (void)a; e->capacity = n; e->used = 0; e->wait_set_valid = false; e->timer = NULL; return RCL_RET_OK; }
/* executor.c: a valid wait set is finalised on add and (re)initialised by prepare/spin_some */
static void wait_set_init(rclc_executor_t * e) { e->wait_set_valid = true; if (spun) { inits_in_loop++; } }
rcl_ret_t rclc_executor_add_timer(rclc_executor_t * e, rcl_timer_t * t)
{ if (e->used >= e->capacity) { return 1; } e->used++; e->timer = t; e->wait_set_valid = false; return RCL_RET_OK; }
rcl_ret_t rclc_executor_prepare(rclc_executor_t * e)
{ if (!e->wait_set_valid) { wait_set_init(e); } return RCL_RET_OK; }
rcl_ret_t rclc_executor_spin_some(rclc_executor_t * e, int64_t t)
{
  (void)t; spun = 1; rclc_executor_prepare(e);
  if (e->timer && e->timer->cb) { e->timer->cb(e->timer, 0); }
  return RCL_RET_OK;
}
rcl_ret_t rcl_publish(const rcl_publisher_t * p, const void * m, void * a)
{ (void)p; (void)a; const sensor_msgs__msg__Imu * imu = m; if (first_sec < 0) { first_sec = imu->header.stamp.sec; }
  published++; return RCL_RET_OK; }
bool rmw_uros_epoch_synchronized(void) { return SYNCED; }
int64_t rmw_uros_epoch_nanos(void) { return SYNCED ? 1767000000LL * 1000000000LL : 0; }
rmw_ret_t rmw_uros_sync_session(const int t) { (void)t; return SYNCED ? RMW_RET_OK : 1; }
int64_t esp_timer_get_time(void) { return 5000000; }  /* 5 s since boot */
void vTaskDelay(uint32_t t) { (void)t; if (++loops >= 50) { longjmp(done, 1); } }
int xTaskCreate(void (*f)(void *), const char * n, uint32_t s, void * a, int p, void * h)
{ (void)f; (void)n; (void)s; (void)a; (void)p; (void)h; return 1; }
void read_imu_sensor(sensor_msgs__msg__Imu * m) { (void)m; }
void set_motor_speeds(double l, double a) { (void)l; (void)a; }
void micro_ros_task(void * arg);
int main(void)
{
  if (!setjmp(done)) { micro_ros_task(NULL); }
  printf("published=%d first_sec=%lld inits_in_loop=%d\n", published, first_sec, inits_in_loop);
  return 0;
}
'''


def _imu_run(tmp_path, synced, code=None):
    block = _fence('c', 'micro_ros_task', 'imu_publisher', 'app_main')
    exe = _build(tmp_path, 'imu_%d' % synced, [code or block.code, _IMU_HARNESS], ['SYNCED=%d' % synced])
    out = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30).stdout
    line = next(line for line in out.splitlines() if line.startswith('published='))
    values = dict(item.split('=') for item in line.split())
    return block, {k: int(v) for k, v in values.items()}


@needs_cc
def test_imu_stamps_are_epoch_time_and_held_until_synchronized(tmp_path):
    block, synced = _imu_run(tmp_path, 1)
    assert synced['published'] > 0 and synced['first_sec'] >= 10**9, (block.where, synced)
    block, unsynced = _imu_run(tmp_path, 0)
    assert unsynced['published'] == 0, (block.where, unsynced)


@needs_cc
def test_executor_wait_set_is_not_allocated_inside_the_spin_loop(tmp_path):
    block, result = _imu_run(tmp_path, 1)
    assert result['inits_in_loop'] == 0, (block.where, result)


@needs_cc
def test_executor_model_allocates_in_the_loop_when_a_handle_is_added_after_prepare(tmp_path):
    """Control: prepare, then add another handle -> the next spin re-initialises the wait set.
    Inserted right before the spin loop, so it does not depend on where the block calls prepare."""
    block = _fence('c', 'micro_ros_task', 'imu_publisher', 'app_main')
    code = block.code.replace('    while (1) {',
                              '    RCCHECK(rclc_executor_prepare(&executor));\n'
                              '    executor.capacity++; RCCHECK(rclc_executor_add_timer(&executor, &timer));\n'
                              '    while (1) {', 1)
    assert code.count('rclc_executor_add_timer') == block.code.count('rclc_executor_add_timer') + 1
    _, result = _imu_run(tmp_path, 1, code)
    assert result['inits_in_loop'] == 1, result


# F06 / R36-g -----------------------------------------------------------------

_TWIST_HARNESS = r'''
#include <uros_stub.h>
static int64_t now_ms;
static double out_l = -99.0, out_a = -99.0;
int64_t uptime_ms(void) { return now_ms; }
void set_motor_speeds(double l, double a) { out_l = l; out_a = a; }
void twist_callback(const void * msgin);
void approve_motion(void) __attribute__((weak));
void enforce_cmd_timeout(void) __attribute__((weak));
void latch_stop(void) __attribute__((weak));
static int bad;
static void cmd(double l, double a)
{ geometry_msgs__msg__Twist m = {{0, 0, 0}, {0, 0, 0}}; m.linear.x = l; m.angular.z = a; twist_callback(&m); }
static void step(void) { if (enforce_cmd_timeout) { enforce_cmd_timeout(); } }
static void approve(void)
{ if (approve_motion) { approve_motion(); } else { bad = 1; puts("FAIL no re-approval path"); } }
static void expect(const char * what, double l, double a)
{ if (out_l != l || out_a != a) { bad = 1; printf("FAIL %s: (%g, %g)\n", what, out_l, out_a); } }
int main(void)
{
  cmd(0.5, 0.1); step(); expect("motion disabled at start", 0.0, 0.0);
  approve(); now_ms = 1000; cmd(0.5, 0.1); step(); expect("approved new command", 0.5, 0.1);
  now_ms += 10000; step(); expect("command timeout", 0.0, 0.0);
  cmd(0.3, 0.0); step(); expect("reconnect and command without re-approval", 0.0, 0.0);
  approve(); step(); expect("re-approval without a new command", 0.0, 0.0);
  cmd(0.2, 0.0); step(); expect("new command after re-approval", 0.2, 0.0);
  if (latch_stop) { latch_stop(); } else { bad = 1; puts("FAIL no link-loss latch"); }
  cmd(0.4, 0.0); step(); expect("command after link loss", 0.0, 0.0);
  puts(bad ? "FAILED" : "OK");
  return bad;
}
'''


@needs_cc
def test_cmd_vel_example_stops_latches_and_needs_reapproval(tmp_path):
    block = _fence('c', 'void twist_callback(')
    # Function definitions only: the node setup that follows "After node creation" is statements.
    definitions = block.code.split('// After node creation:')[0]
    exe = _build(tmp_path, 'twist', [definitions, _TWIST_HARNESS])
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, '%s:\n%s' % (block.where, run.stdout)


# The documented loop runs enforce_cmd_timeout() after rclc_executor_spin_some(), so a
# command callback runs before the timeout check of the same iteration.
_TWIST_ORDER_HARNESS = r'''
#include <stdlib.h>
#include <uros_stub.h>
static int64_t now_ms;
static double out = -99.0;
int64_t uptime_ms(void) { return now_ms; }
/* stderr is the log of every motor call, not only the output that a loop check sees */
void set_motor_speeds(double l, double a) { out = l; fprintf(stderr, "%.17g %.17g\n", l, a); }
void twist_callback(const void * msgin);
void approve_motion(void);
void latch_stop(void);
void enforce_cmd_timeout(void);
/* In argument order: a<ms> approve, l<ms> link lost, c<ms>=<linear>[,<angular>] command
   callback, t<ms> loop check, which prints the motor output. */
int main(int argc, char ** argv)
{
  for (int i = 1; i < argc; i++) {
    char * end = NULL;
    now_ms = strtoll(argv[i] + 1, &end, 10);
    switch (argv[i][0]) {
      case 'a': approve_motion(); break;
      case 'l': latch_stop(); break;
      case 't': enforce_cmd_timeout(); printf("%g ", out); break;
      case 'c': {
        geometry_msgs__msg__Twist m = {{0, 0, 0}, {0, 0, 0}};
        m.linear.x = strtod(end + 1, &end);
        if (*end == ',') { m.angular.z = strtod(end + 1, NULL); }
        twist_callback(&m);
        break;
      }
      default: return 64;
    }
  }
  return 0;
}
'''


@pytest.fixture(scope='module')
def twist_run(tmp_path_factory):
    """run(events): the linear output at each loop check, and every (linear, angular) motor call."""
    block = _fence('c', 'void twist_callback(')
    exe = _build(tmp_path_factory.mktemp('twist_order'), 'twist_order', [block.code, _TWIST_ORDER_HARNESS])

    def run(*events):
        done = subprocess.run([str(exe), *events], capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, (block.where, done.stdout, done.stderr)
        calls = [tuple(map(float, line.split())) for line in done.stderr.splitlines()]
        assert all(math.isfinite(value) for call in calls for value in call), (block.where, events, calls)
        return [float(value) for value in done.stdout.split()], calls
    return run


@pytest.fixture(scope='module')
def twist_events(twist_run):
    """run(events): only the motor output at each loop check."""
    return lambda *events: twist_run(*events)[0]


@needs_cc
@pytest.mark.parametrize('gap', [201, 210, 1000, 60000])
def test_a_late_command_cannot_hide_the_expired_one(twist_events, gap):
    start = ('a0', 'c0=0.5', 't190')
    # The stream goes on after the gap: every command stays dropped until a re-approval,
    # which moves nothing by itself.
    late = ('c%d=0.3' % gap, 't%d' % gap, 'c%d=0.3' % (gap + 20), 't%d' % (gap + 20))
    again = ('a%d' % (gap + 30), 't%d' % (gap + 30), 'c%d=0.2' % (gap + 40), 't%d' % (gap + 40))
    assert twist_events(*start, *late, *again) == [0.5, 0.0, 0.0, 0.0, 0.2]


@needs_cc
@pytest.mark.parametrize('gap', [10, 199, 200, 201, 210, 1000])
def test_command_and_check_order_gives_the_same_result(twist_events, gap):
    start, late, check = ('a0', 'c0=0.5'), 'c%d=0.3' % gap, 't%d' % gap
    after = 't%d' % (gap + 1)
    command_first = twist_events(*start, late, check, after)[-1]
    check_first = twist_events(*start, check, late, after)[-1]
    assert command_first == check_first == (0.3 if gap <= 200 else 0.0)


@needs_cc
@pytest.mark.parametrize('before, after', [(5000, 4990), (4294967290, 4)])
def test_a_clock_that_goes_back_stops_and_latches(twist_events, before, after):
    """The second case is a 32-bit millisecond tick that wrapped."""
    start = ('a%d' % before, 'c%d=0.5' % before, 't%d' % before)
    command, check = 'c%d=0.3' % after, 't%d' % after
    assert twist_events(*start, command, check) == [0.5, 0.0]
    assert twist_events(*start, check, command, 't%d' % (after + 10)) == [0.5, 0.0, 0.0]


@needs_cc
def test_a_stop_stays_latched_when_the_clock_catches_up(twist_events):
    """At 5010 ms the stored command looks fresh again: only the latch that the check or
    the callback set at 4990 ms holds the stop."""
    start = ('a5000', 'c5000=0.5', 't5000')
    assert twist_events(*start, 't4990', 't5010') == [0.5, 0.0, 0.0]
    assert twist_events(*start, 'c4990=0.3', 't5010') == [0.5, 0.0]


@needs_cc
def test_the_first_command_after_an_approval_has_no_predecessor_to_expire(twist_events):
    """Controls: a late first command moves, also when the command before the stop is old."""
    assert twist_events('a0', 't0', 'c5000=0.3', 't5000') == [0.0, 0.3]
    assert twist_events('a0', 'c0=0.5', 't300', 'a400', 't400', 'c5000=0.3', 't5000') == [0.0, 0.0, 0.3]
    # The documented queue limit: a bare Twist from before the re-approval looks new.
    assert twist_events('a0', 'c0=0.5', 't300', 'a400', 'c401=0.5', 't401') == [0.0, 0.5]


@needs_cc
def test_link_loss_and_missing_approval_drop_commands(twist_events):
    assert twist_events('a0', 'c0=0.5', 'l50', 'c60=0.3', 't60') == [0.0]
    assert twist_events('c0=0.5', 't0', 'a10', 't10') == [0.0, 0.0]
    # An approval while moving also waits for a new command.
    assert twist_events('a0', 'c0=0.5', 't0', 'a100', 't100', 'c110=0.3', 't110') == [0.5, 0.0, 0.3]


_NON_FINITE = [pair for bad in ('nan', 'inf', '-inf') for pair in (bad + ',0.1', '0.5,' + bad, bad + ',' + bad)]


@needs_cc
@pytest.mark.parametrize('bad', _NON_FINITE)
def test_a_non_finite_command_stops_and_needs_reapproval(twist_run, bad):
    start = ('a0', 'c0=0.5,0.1', 't0')
    for when in (190, 200, 201):  # before, at and after the 200 ms timeout
        reject = (*start, 'c%d=%s' % (when, bad))
        # The callback itself sets the output to zero, before the next loop check.
        first, *rest = twist_run(*reject)[1]
        assert first == (0.5, 0.1) and set(rest) == {(0.0, 0.0)}
        # A repeat, silence and a good command change nothing; the approval alone does not either.
        resume = ('t202', 'c205=' + bad, 't205', 't300', 'c310=0.3,0.2', 't310', 'a320', 't320')
        outputs, calls = twist_run(*reject, *resume, 'c330=-0.2,-0.3', 't330')
        assert outputs == [0.5, 0.0, 0.0, 0.0, 0.0, 0.0, -0.2]
        assert calls[0] == (0.5, 0.1) and set(calls[1:-1]) == {(0.0, 0.0)} and calls[-1] == (-0.2, -0.3)
    # As the first command after an approval it uses that approval up; before one it leaves nothing behind.
    assert twist_run('a0', 'c0=' + bad, 't0', 'c10=0.3', 't10')[0] == [0.0, 0.0]
    assert twist_run('c0=' + bad, 't0', 'a10', 't10', 'c20=0.3', 't20')[0] == [0.0, 0.0, 0.3]


@needs_cc
@pytest.mark.parametrize('linear, angular', [(0.5, 0.1), (-0.5, -0.1), (0.0, 0.0), (0.0, -0.7), (-1e300, 1e300)])
def test_finite_commands_reach_the_motors_unchanged(twist_run, linear, angular):
    """No built-in speed limit: the page leaves limits to the robot's own configuration."""
    assert twist_run('a0', 'c0=%r,%r' % (linear, angular), 't0')[1] == [(linear, angular)]


def test_reconnection_state_machine_makes_no_motor_calls():
    block = _fence('c', 'AGENT_DISCONNECTED', 'switch (state)')
    calls = re.findall(r'\b(set_motor_speeds|latch_stop|enforce_cmd_timeout|approve_motion)\s*\(',
                       strip_cpp(block.code))
    assert calls == [], block.where


# R36-d / R36-e / R36-f -------------------------------------------------------

def test_agent_install_does_not_use_unreleased_apt_packages():
    """rosdistro 8bb5ae4: no distribution releases micro_ros_agent or micro_ros_setup."""
    released = FACTS['apt_released']
    for block in fences(('bash', 'sh'), [UROS]):
        for line in join_continuations(block.code).splitlines():
            for word in shlex.split(line, comments=True) if line.strip() else []:
                match = re.fullmatch(r'ros-([a-z]+)-(micro-ros-[a-z-]+)', word)
                if match:
                    distro, pkg = match.group(1), match.group(2).replace('-', '_')
                    assert distro in released.get(pkg, []), '%s: %s is not released' % (block.where, word)


def test_agent_build_follows_the_micro_ros_setup_readme():
    block = _fence('bash', 'create_agent_ws.sh')
    steps = [shlex.split(c, comments=True) for c in join_continuations(block.code).splitlines() if c.strip()]
    steps = [s for s in steps if s]
    order = [i for i, s in enumerate(steps) if s[:3] == ['ros2', 'run', 'micro_ros_setup']]
    assert [steps[i][3] for i in order] == ['create_agent_ws.sh', 'build_agent.sh']
    assert steps[order[-1] + 1] == ['source', 'install/local_setup.sh']


def _distro_table():
    text = (stubs_5c.Path(fences(None, [UROS])[0].path)).read_text(encoding='utf-8')
    rows = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) == 3 and cells[0].lower() in distro_status.STATUS:
            rows[cells[0].lower()] = (cells[1], cells[2])
    return rows


def test_distro_table_matches_rosdistro_status():
    rows = _distro_table()
    assert distro_status.SUPPORTED <= set(rows), sorted(distro_status.SUPPORTED - set(rows))
    for distro, (branch, status) in rows.items():
        assert branch == FACTS['branches'][distro]
        marked_eol = status.lower().startswith('end-of-life')
        assert marked_eol == (distro in distro_status.END_OF_LIFE), (distro, status)
        if distro in distro_status.END_OF_LIFE:
            assert 'current' not in status.lower() and 'latest' not in status.lower(), (distro, status)


_MIDDLEWARE = {'fast dds': 'FASTDDS', 'dds': 'FASTDDS', 'zenoh': 'ZENOH', 'cyclone': 'CYCLONE'}


def _middleware_claims(text):
    found, rest = set(), text.lower()
    for name in sorted(_MIDDLEWARE, key=len, reverse=True):
        if re.search(r'\b%s\b' % name, rest):
            found.add(_MIDDLEWARE[name])
            rest = re.sub(r'\b%s\b' % name, ' ', rest)
    return found


def test_agent_backend_claims_are_supported_by_the_agent():
    """Micro-XRCE-DDS-Agent v3.0.2 Middleware.hpp L38-48: FASTDDS, CED; micro-ROS-Agent uses FASTDDS."""
    supported = set(FACTS['agent_middlewares'])
    diagram = _fence('text', 'micro_ros_agent', 'Microcontroller')
    host_boxes = [line.split('|     |')[0] for line in diagram.code.splitlines() if '|     |' in line]
    labels = [re.sub(r'[|+\-v<>]', ' ', box).strip() for box in host_boxes]
    middle = [label for label in labels if label and 'nodes' not in label.lower() and 'ros 2' not in label.lower()
              and 'micro_ros_agent' not in label and 'xrce-dds agent' not in label.lower()]
    claims = set().union(*(_middleware_claims(label) for label in middle))
    assert claims and claims <= supported, middle
    text = stubs_5c.Path(diagram.path).read_text(encoding='utf-8')
    bullet = next(line for line in text.splitlines() if 'micro_ros_agent' in line and 'bridges' in line)
    target = bullet.split('bridges', 1)[1].split('XRCE-DDS to', 1)[-1]
    assert _middleware_claims(target) <= supported, bullet
