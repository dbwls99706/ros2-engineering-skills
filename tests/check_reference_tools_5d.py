#!/usr/bin/env python3
"""Tier B tool gate for the deployment, testing, rosbag2 and simulation references.

Checks the installed ROS 2 CLIs and Python APIs against the documented examples
and the upstream models in tests/reference_models_5d.py without creating a ROS
node: argparse behaviour, launch environment inheritance and console coloring.
Bag files written and read offline (`ros2 bag info` output, the reader loop) load
the middleware, so check_reference_runtime_5d.py runs check_bags as a step. Exit 77 with
"SKIP: import <module>" only when a module cannot be imported (the gate library
accepts that on Rolling only).
"""

import os
from pathlib import Path
import pty
import re
import select
import subprocess
import sys
import tempfile
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import reference_models_5d as models  # noqa: E402
from tests.doc_fences import fences  # noqa: E402

DISTRO = os.environ.get('ROS_DISTRO', '')


def _fence(name, lang, *needles):
    found = [f for f in fences(lang, files=[name]) if all(n in f.code for n in needles)]
    if len(found) != 1:
        raise SystemExit(f'{name}: expected one {lang} fence with {needles}, found {len(found)}')
    return found[0].code


def _imports():
    for module in ('rosbag2_py', 'rclpy.serialization', 'sensor_msgs.msg', 'tf2_msgs.msg',
                   'rosbag2_interfaces.srv', 'launch'):
        try:
            __import__(module)
        except ImportError:
            print(f'SKIP: import {module}')
            sys.exit(77)


def _ros2(*args, timeout=20):
    return subprocess.run(['ros2', *args], capture_output=True, text=True, timeout=timeout)


def check_lifecycle_argparse():
    listed = _ros2('lifecycle', 'list')
    assert listed.returncode == 2 and 'node_name' in listed.stderr, (listed.returncode, listed.stderr)
    usage = _ros2('lifecycle', 'get', '--help').stdout
    assert re.search(r'\[node_name\]', usage), usage
    print('lifecycle: list requires node_name (exit 2); get takes it optionally')


def _help_options(*verb):
    text = _ros2(*verb, '--help').stdout
    return set(re.findall(r'(?<![\w-])(--?[A-Za-z][\w-]*)', text))


def check_bag_cli_options():
    from rosbag2_interfaces.srv import Resume  # noqa: F401 - the playback example's service type
    record = _help_options('bag', 'record')
    parser = models.record_parser(DISTRO)
    modelled = {s for a in parser._actions for s in a.option_strings} - {'-h', '--help'}
    used = {'--topics', '-e', '--regex', '--node-name', '-o', '--output', '-d', '--max-bag-duration', '-a', '--all'}
    expected = used & modelled
    missing = sorted(expected - record)
    assert not missing, f'record lacks {missing}'
    assert ('--topics' in record) == (DISTRO != 'humble'), 'positional/--topics split differs from the model'
    assert '--max-duration' not in record
    # ros2 bag play [rosbag2-play-cli-humble, rosbag2-play-cli-rolling]: --clock,
    # --delay, --start-paused and --wait-for-all-acked exist from Humble 0.15.17 on.
    play = _help_options('bag', 'play')
    for option in ('--clock', '--delay', '--start-paused', '--wait-for-all-acked', '--qos-profile-overrides-path'):
        assert option in play, f'play lacks {option}'
    print(f'bag record/play options used by the references exist on {DISTRO}')


def _write_bag(uri, topics, storage_id=None):
    import rosbag2_py
    from rclpy.serialization import serialize_message
    options = rosbag2_py.StorageOptions(uri=str(uri), storage_id=storage_id) if storage_id \
        else rosbag2_py.StorageOptions(uri=str(uri))
    writer = rosbag2_py.SequentialWriter()
    writer.open(options, rosbag2_py.ConverterOptions(input_serialization_format='cdr',
                                                     output_serialization_format='cdr'))
    for index, (name, msg_type, _, _) in enumerate(topics):
        try:
            meta = rosbag2_py.TopicMetadata(name=name, type=msg_type, serialization_format='cdr')
        except TypeError:
            meta = rosbag2_py.TopicMetadata(id=index, name=name, type=msg_type, serialization_format='cdr')
        writer.create_topic(meta)
    stamps = sorted((t, name, factory) for name, _, factory, times in topics for t in times)
    for t, name, factory in stamps:
        writer.write(name, serialize_message(factory()), t)
    del writer


S = 1_000_000_000


def _scan():
    from sensor_msgs.msg import LaserScan
    msg = LaserScan()
    msg.ranges = [1.0, 2.0, 3.0]
    return msg


def _tf():
    from tf2_msgs.msg import TFMessage
    return TFMessage()


def check_bags(work):
    # Default storage plugin when none is requested.
    _write_bag(work / 'default_bag', [('/tf', 'tf2_msgs/msg/TFMessage', _tf, [S])])
    fields, _ = models.parse_bag_info(_ros2('bag', 'info', str(work / 'default_bag')).stdout)
    assert fields['Storage id'] == models.DEFAULT_STORAGE[DISTRO], fields
    # The debugging.md reader loop and bag info sample format on a known bag.
    scan_times = [S + k * S // 10 for k in range(20)]           # /scan stops at 2.9 s
    tf_times = [S + k * S // 10 for k in range(40)]             # /tf runs to 4.9 s
    _write_bag(work / 'my_bag', [('/tf', 'tf2_msgs/msg/TFMessage', _tf, tf_times),
                                 ('/scan', 'sensor_msgs/msg/LaserScan', _scan, scan_times)], storage_id='mcap')
    code = _fence('debugging.md', 'python', 'SequentialReader', 'has_next')
    printed = []
    with warnings.catch_warnings():
        warnings.simplefilter('error', DeprecationWarning)
        cwd = os.getcwd()
        os.chdir(work)
        try:
            env = {'__name__': 'reader_example', 'print': printed.append}
            exec(compile(code, 'debugging.md', 'exec'), env)  # noqa: S102
        finally:
            os.chdir(cwd)
    assert len(printed) == len(scan_times) and printed[0] == 't=1.000s, ranges=3 points', printed[:2]
    info = _ros2('bag', 'info', str(work / 'my_bag')).stdout
    fields, rows = models.parse_bag_info(info)
    assert int(fields['Messages']) == sum(r['count'] for r in rows) == len(scan_times) + len(tf_times), info
    assert re.fullmatch(r'\d+\.\d{9}s', fields['Duration']), fields['Duration']
    assert fields['Storage id'] == 'mcap' and fields['Files'].endswith(models.STORAGE_SUFFIX['mcap'])
    assert ('ROS Distro' in fields) == (DISTRO != 'humble'), fields
    if 'ROS Distro' in fields:
        assert [r['name'] for r in rows] == sorted(r['name'] for r in rows), rows
    # system-diagnostics.md: last bag timestamp per topic, judged against the expected period.
    ns = {}
    code = _fence('system-diagnostics.md', 'python', 'def overdue')
    exec(compile(code, 'system-diagnostics.md', 'exec'), ns)  # noqa: S102
    import rosbag2_py
    reader = rosbag2_py.SequentialReader()
    reader.open(rosbag2_py.StorageOptions(uri=str(work / 'my_bag'), storage_id='mcap'),
                rosbag2_py.ConverterOptions(input_serialization_format='cdr', output_serialization_format='cdr'))
    read = getattr(reader, 'read_next_ext', None) or reader.read_next
    last = {}
    while reader.has_next():
        topic, _, stamp = read()[:3]
        last[topic] = stamp
    never, groups = ns['overdue'](last, tf_times[-1], periods={'/scan': 0.1, '/tf': 0.1})
    assert never == [] and groups == [['/scan']], (never, groups)
    print(f'bags: default storage {models.DEFAULT_STORAGE[DISTRO]}, reader loop, bag info format and '
          'stopped-topic grouping match')


def check_launch_environment(work):
    import launch
    from launch.actions import ExecuteProcess
    os.environ['C5D_PROBE'] = 'from-launch-process'
    out = {k: work / f'{k}.txt' for k in ('inherited', 'replaced', 'added')}
    probe = 'printf "%s|%s" "${C5D_PROBE:-}" "${C5D_EXTRA:-}" > "$0"'
    description = launch.LaunchDescription([
        ExecuteProcess(cmd=['sh', '-c', probe, str(out['inherited'])]),
        ExecuteProcess(cmd=['sh', '-c', probe, str(out['replaced'])], env={'PATH': os.environ['PATH']}),
        ExecuteProcess(cmd=['sh', '-c', probe, str(out['added'])], additional_env={'C5D_EXTRA': 'x'}),
    ])
    service = launch.LaunchService()
    service.include_launch_description(description)
    assert service.run() == 0
    got = {k: p.read_text() for k, p in out.items()}
    assert got == {'inherited': 'from-launch-process|', 'replaced': '|', 'added': 'from-launch-process|x'}, got
    print('launch: children inherit the launch process environment; env replaces it, additional_env adds')


LOG = 'import rclpy.logging; rclpy.logging.get_logger("c5d").warning("probe")'


def _stderr_via(tty, color=None):
    env = {k: v for k, v in os.environ.items() if k != 'RCUTILS_COLORIZED_OUTPUT'}
    if color is not None:
        env['RCUTILS_COLORIZED_OUTPUT'] = color
    if not tty:
        return subprocess.run([sys.executable, '-c', LOG], env=env, capture_output=True, text=True,
                              timeout=20).stderr
    master, slave = pty.openpty()
    proc = subprocess.Popen([sys.executable, '-c', LOG], env=env, stderr=slave, stdout=subprocess.DEVNULL)
    os.close(slave)
    chunks = []
    try:
        while True:
            ready, _, _ = select.select([master], [], [], 20)
            if not ready:
                break
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
    finally:
        os.close(master)
        proc.wait(timeout=20)
    return b''.join(chunks).decode(errors='replace')


def check_console_color():
    assert models.ENV_DEFAULT_BEHAVIOUR['RCUTILS_COLORIZED_OUTPUT'] == 'auto-tty'
    piped, on_tty = _stderr_via(False), _stderr_via(True)
    forced = _stderr_via(False, '1')
    assert 'probe' in piped and '\x1b[' not in piped, repr(piped)
    assert 'probe' in on_tty and '\x1b[' in on_tty, repr(on_tty)
    assert '\x1b[' in forced, repr(forced)
    print('rcutils: unset colors only on a terminal; 1 forces color on a pipe')


def main():
    _imports()
    work = Path(tempfile.mkdtemp(prefix='c5d-tools-'))
    check_lifecycle_argparse()
    check_bag_cli_options()
    # check_bags loads the middleware: the node gate runs it (bag_files_offline).
    check_launch_environment(work)
    check_console_color()
    return 0


if __name__ == '__main__':
    sys.exit(main())
