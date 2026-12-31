"""A finding in an Edit or MultiEdit names the line it takes in the file once edited, or line 0."""

import json
import os
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.timing import cpu_clock

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import skill_validate_hook as validate  # noqa: E402

SLEEP = 'time.sleep(1)'


def node(tmp_path, lines=12):
    """A node of *lines* lines in a ROS package: line k (k >= 3) reads `value_k = k`."""
    (tmp_path / 'package.xml').write_text('<?xml version="1.0"?>\n<package format="3">\n  <name>demo</name>\n'
                                          '  <buildtool_depend>ament_python</buildtool_depend>\n</package>\n')
    path = tmp_path / 'node.py'
    path.write_text('import rclpy\nimport time\n' + ''.join('value_%d = %d\n' % (k, k) for k in range(3, lines + 1)))
    return path


def issues_of(tool, tool_input, cwd):
    """The validator's findings, run as Claude Code runs it before the tool call."""
    payload = {'session_id': 'lines', 'cwd': str(cwd), 'hook_event_name': 'PreToolUse', 'tool_name': tool,
               'tool_input': tool_input}
    done = subprocess.run([sys.executable, str(SCRIPTS / 'skill_validate_hook.py')], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=8,
                          env={k: v for k, v in os.environ.items() if k not in ('TOOL_NAME', 'TOOL_INPUT')})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)['issues']


def lines_of(tool, tool_input, cwd):
    """The lines the validator names for time.sleep."""
    return [issue['line'] for issue in issues_of(tool, tool_input, cwd) if 'time.sleep' in issue['message']]


def conventions_of(tool, tool_input, cwd):
    """(message type, line) of each message-convention finding."""
    return [(issue['key'], issue['line']) for issue in issues_of(tool, tool_input, cwd)
            if issue.get('category') == 'convention']


def test_an_edit_near_the_end_of_a_long_file_names_its_file_line(tmp_path):
    path = node(tmp_path, 206)
    edit = {'file_path': str(path), 'old_string': 'value_205 = 205\n', 'new_string': 'value_205 = 205\n' + SLEEP + '\n'}
    assert lines_of('Edit', edit, tmp_path) == [206]


@pytest.mark.parametrize('order', [1, -1], ids=['in order', 'reversed'])
def test_each_multiedit_fragment_names_its_line_in_the_edited_file(tmp_path, order):
    path = node(tmp_path)
    grow = {'old_string': 'value_3 = 3\n', 'new_string': 'value_3 = 3\nextra_1 = 1\nextra_2 = 2\nextra_3 = 3\n'}
    sleep = {'old_string': 'value_8 = 8\n', 'new_string': SLEEP + '\n'}
    edits = [grow, sleep][::order]
    assert lines_of('MultiEdit', {'file_path': str(path), 'edits': edits}, tmp_path) == [11]


def test_two_fragments_name_their_own_lines(tmp_path):
    path = node(tmp_path)
    edits = [{'old_string': 'value_4 = 4\n', 'new_string': SLEEP + '\n' + SLEEP + '\n'},
             {'old_string': 'value_10 = 10\n', 'new_string': SLEEP + '\n'}]
    assert sorted(lines_of('MultiEdit', {'file_path': str(path), 'edits': edits}, tmp_path)) == [4, 5, 11]


@pytest.mark.parametrize('case', ['missing file', 'not unique', 'utf-16', 'too large'])
def test_a_place_that_cannot_be_told_names_line_0(tmp_path, case):
    path = node(tmp_path)
    edits = [{'old_string': 'value_8 = 8\n', 'new_string': SLEEP + '\n'}]
    if case == 'missing file':
        path = tmp_path / 'gone.py'
    elif case == 'not unique':
        path.write_text(path.read_text() + 'value_8 = 8\n')
    elif case == 'utf-16':
        path.write_bytes(path.read_text().encode('utf-16'))
    else:
        path.write_text(path.read_text() + '#' * validate._EDIT_READ_MAX)
    assert lines_of('MultiEdit', {'file_path': str(path), 'edits': edits}, tmp_path) == [0]


def test_replace_all_names_each_line_it_writes(tmp_path):
    path = node(tmp_path)
    path.write_text(path.read_text() + 'value_8 = 8\n')
    whole = {'old_string': 'value_8 = 8\n', 'new_string': SLEEP + '\n', 'replace_all': True}
    assert lines_of('Edit', {'file_path': str(path), **whole}, tmp_path) == [8, 13]
    path.write_text(path.read_text().replace('value_8 = 8', 'value_8 = time.monotonic()'))
    part = {'old_string': 'monotonic()', 'new_string': 'sleep(1)', 'replace_all': True}
    assert lines_of('Edit', {'file_path': str(path), **part}, tmp_path) == [8, 13]


def test_a_text_that_a_later_edit_changes_is_reported_once(tmp_path):
    path = node(tmp_path)
    edits = [{'old_string': 'value_8 = 8\n', 'new_string': SLEEP + '\n'},
             {'old_string': SLEEP + '\nvalue_9', 'new_string': SLEEP + '  # here\nvalue_9'}]
    assert lines_of('MultiEdit', {'file_path': str(path), 'edits': edits}, tmp_path) == [8]


def test_a_replace_all_with_one_place_names_its_line(tmp_path):
    path = node(tmp_path)
    sleep = {'old_string': 'value_8 = 8\n', 'new_string': SLEEP + '\n', 'replace_all': True}
    assert lines_of('Edit', {'file_path': str(path), **sleep}, tmp_path) == [8]
    grow = {'old_string': 'value_3 = 3\n', 'new_string': 'value_3 = 3\nextra_1 = 1\n'}
    assert lines_of('MultiEdit', {'file_path': str(path), 'edits': [sleep, grow]}, tmp_path) == [9]


def test_edits_stop_at_the_read_limit(tmp_path):
    path = node(tmp_path)
    path.write_text(path.read_text() + '#' * (validate._EDIT_READ_MAX // 2) + '\n')
    size = len(path.read_text())
    fill = {'old_string': 'value_9 = 9\n', 'new_string': '#' * (validate._EDIT_READ_MAX - size + 11) + '\n'}
    text, _places, _written = validate._apply_edits(str(path), [fill])
    assert len(text) == validate._EDIT_READ_MAX
    # A later edit that would make the text smaller again is not reached.
    grow = {'old_string': '#', 'new_string': '##', 'replace_all': True}
    shrink = {'old_string': '##', 'new_string': '', 'replace_all': True}
    assert validate._apply_edits(str(path), [grow, shrink]) is None
    sleep = {'old_string': 'value_8 = 8\n', 'new_string': SLEEP + '\n'}
    assert lines_of('MultiEdit', {'file_path': str(path), 'edits': [sleep, grow, shrink]}, tmp_path) == [0]


@pytest.mark.parametrize('new', [SLEEP, 'broken = ('], ids=['parses', 'does not parse'])
def test_the_edits_of_an_event_are_applied_once(monkeypatch, tmp_path, new):
    path = node(tmp_path)
    edits = [{'old_string': 'value_8 = 8', 'new_string': new}, {'old_string': 'value_9 = 9', 'new_string': LASER}]
    applied, apply_edits = [], validate._apply_edits
    monkeypatch.setattr(validate, '_apply_edits',
                        lambda path, edits: applied.append(edits) or apply_edits(path, edits))
    monkeypatch.setattr(validate, '_read_hook_payload', lambda: (
        'MultiEdit', {'file_path': str(path), 'edits': edits}, str(tmp_path), {}))
    issues = validate._event_mode_issues()[0]
    assert ('sensor_msgs/LaserScan', 9) in [(issue.get('key'), issue['line']) for issue in issues]
    assert [given for given in applied if given] == [edits]  # [] reads the file on disk


def test_a_write_keeps_the_lines_of_its_content(tmp_path):
    content = 'import rclpy\nimport time\n\n' + SLEEP + '\n'
    assert lines_of('Write', {'file_path': str(tmp_path / 'node.py'), 'content': content}, tmp_path) == [4]


@pytest.mark.parametrize('replace_all', [False, True])
@pytest.mark.parametrize('on_disk', [None, b'', b'\xef\xbb\xbf', b'\n', b' \t\r\n\r\n'],
                         ids=['missing', 'empty', 'byte order mark', 'line break', 'white space'])
def test_an_edit_that_creates_the_text_keeps_its_lines(tmp_path, on_disk, replace_all):
    # An empty old_string on a missing, empty or blank file: new_string is the whole text.
    path = node(tmp_path).with_name('new.py')
    if on_disk is not None:
        path.write_bytes(on_disk)
    create = {'old_string': '', 'new_string': 'import rclpy\nimport time\n\n' + SLEEP + '\nend = 1\n',
              'replace_all': replace_all}
    assert lines_of('Edit', {'file_path': str(path), **create}, tmp_path) == [4]
    # A later edit within the created text leaves the other lines their place.
    later = {'old_string': 'end = 1\n', 'new_string': SLEEP + '\n'}
    assert lines_of('MultiEdit', {'file_path': str(path), 'edits': [create, later]}, tmp_path) == [4, 5]


@pytest.mark.parametrize('on_disk, edits', [
    (None, []), (None, [{'old_string': 'x', 'new_string': 'y'}]), (None, [{'new_string': 'y'}]),
    ('', [{'new_string': 'y'}]), ('x = 1\n', [{'old_string': '', 'new_string': 'y'}]),
], ids=['no edit', 'missing file with an old_string', 'missing file without old_string',
        'empty file without old_string', 'file with text'])
def test_only_an_empty_old_string_on_no_text_creates_it(tmp_path, on_disk, edits):
    path = tmp_path / 'new.py'
    if on_disk is not None:
        path.write_text(on_disk)
    assert validate._apply_edits(str(path), edits) is None


def test_apply_edits_applies_edits_in_order(tmp_path):
    path = node(tmp_path, 6)
    text, places, _written = validate._apply_edits(str(path), [
        {'old_string': 'value_3 = 3\n', 'new_string': 'a\nb\n'},
        {'old_string': 'value_5', 'new_string': 'c'},
        {'old_string': 'b\n', 'new_string': 'B\n'}])
    assert text == 'import rclpy\nimport time\na\nB\nvalue_4 = 4\nc = 5\nvalue_6 = 6\n'
    spans = validate._line_spans(text, places)
    assert spans == [None, (6, 6), (4, 4)]  # the first edit's text was changed by the third
    assert validate._apply_edits(str(path), [{'old_string': 'absent', 'new_string': 'x'}]) is None
    assert validate._apply_edits(str(path), [{'old_string': '', 'new_string': 'x'}]) is None
    edits = [{'old_string': 'value_4 = 4', 'new_string': 'y'}]
    assert validate._fragment_offsets(edits, validate._apply_edits(str(path), edits)) == [3]


# --- message conventions: the line of the import in the edited file ------------------------------------------------

LASER = 'from sensor_msgs.msg import LaserScan\n'


def test_a_message_convention_in_an_edit_names_its_file_line(tmp_path):
    path = node(tmp_path, 206)
    edit = {'file_path': str(path), 'old_string': 'value_205 = 205\n', 'new_string': 'value_205 = 205\n' + LASER}
    assert conventions_of('Edit', edit, tmp_path) == [('sensor_msgs/LaserScan', 206)]


def test_each_multiedit_fragment_names_the_line_of_its_message_convention(tmp_path):
    path = node(tmp_path)
    edits = [{'old_string': 'value_4 = 4\n', 'new_string': 'from nav_msgs.msg import Odometry\nvalue_4 = 4\n'},
             {'old_string': 'value_10 = 10\n', 'new_string': 'value_10 = 10\n' + LASER}]
    assert conventions_of('MultiEdit', {'file_path': str(path), 'edits': edits}, tmp_path) == [
        ('nav_msgs/Odometry', 4), ('sensor_msgs/LaserScan', 12)]


def test_a_message_type_the_file_imports_is_named_at_its_line_once_edited(tmp_path):
    path = node(tmp_path)
    path.write_text(path.read_text().replace('import time\n', 'import time\n' + LASER))  # line 3
    edit = {'file_path': str(path), 'old_string': 'import rclpy\n', 'new_string': '"""A node."""\n\nimport rclpy\n'}
    assert conventions_of('Edit', edit, tmp_path) == [('sensor_msgs/LaserScan', 5)]
    edit['old_string'] = 'not in the file\n'  # the edit cannot be placed: neither can the lines it moves
    assert conventions_of('Edit', edit, tmp_path) == [('sensor_msgs/LaserScan', 0)]


@pytest.mark.parametrize('on_disk', [None, ''], ids=['missing', 'empty'])
def test_a_message_convention_in_a_file_an_edit_creates_names_its_line(tmp_path, on_disk):
    path = node(tmp_path).with_name('new.py')
    if on_disk is not None:
        path.write_text(on_disk)
    edit = {'file_path': str(path), 'old_string': '', 'new_string': 'import rclpy\n' + LASER}
    assert conventions_of('Edit', edit, tmp_path) == [('sensor_msgs/LaserScan', 2)]


def test_the_lines_a_replace_all_writes_do_not_crowd_out_a_message_convention(tmp_path):
    # The adapter passes on 12 findings and gives a convention once per session: cut off there, it is never seen.
    path = node(tmp_path)
    path.write_text('import rclpy\n' + LASER + 'latest = None\n' + ''.join(
        '\n\ndef on_scan_%d(msg):\n    global latest\n    latest = msg\n' % k for k in range(14)))
    edit = {'file_path': str(path), 'old_string': 'latest', 'new_string': 'newest', 'replace_all': True}
    payload = {'session_id': 'lines', 'cwd': str(tmp_path), 'hook_event_name': 'PreToolUse', 'tool_name': 'Edit',
               'tool_input': edit}
    done = subprocess.run([sys.executable, str(SCRIPTS / 'claude_hook.py'), 'PreToolUse'], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=12,
                          env={**{k: v for k, v in os.environ.items() if k not in ('TOOL_NAME', 'TOOL_INPUT')},
                               'XDG_CACHE_HOME': str(tmp_path / 'cache')})
    given = json.loads(done.stdout)['hookSpecificOutput']['additionalContext']
    assert 'Global variables' in given and 'Additional findings omitted' in given
    assert 'node.py:2: sensor_msgs/LaserScan' in given


# --- an edit is checked as a Write of the file it leaves ----------------------------------------------------------

CPP = '#include <rclcpp/rclcpp.hpp>\n// a node\nint value_3 = 3;\nauto now = f();\n'
GLOBAL, LOCALHOST = 'Global variables', 'ROS_LOCALHOST_ONLY'


def adapter_text(tool, tool_input, cwd, session='lines'):
    """What the model reads: the context that claude_hook.py makes of the findings."""
    payload = {'session_id': session, 'cwd': str(cwd), 'hook_event_name': 'PreToolUse', 'tool_name': tool,
               'tool_input': tool_input}
    done = subprocess.run([sys.executable, str(SCRIPTS / 'claude_hook.py'), 'PreToolUse'], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=12,
                          env={**{k: v for k, v in os.environ.items() if k not in ('TOOL_NAME', 'TOOL_INPUT')},
                               'XDG_CACHE_HOME': str(cwd / 'cache'),
                               'ROS_DISTRO': 'jazzy'})  # Humble has no message about ROS_LOCALHOST_ONLY
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout).get('hookSpecificOutput', {}).get('additionalContext', '')


@pytest.fixture
def event(monkeypatch, tmp_path):
    """(line, message or message type) of each finding of one event, in this process."""
    monkeypatch.setenv('ROS_DISTRO', 'jazzy')

    def run(tool, path, **tool_input):
        monkeypatch.setattr(validate, '_read_hook_payload', lambda: (
            tool, {'file_path': str(path), **tool_input}, str(tmp_path), {}))
        issues = validate._event_mode_issues()[0]
        return sorted((issue['line'], issue.get('key') or issue['message']) for issue in issues)
    return run


def change(old, new, **more):
    return {'old_string': old, 'new_string': new, **more}


def written(path, edits):
    """The file at *path* after *edits*, each of which has one place."""
    text = path.read_bytes().decode().replace('\r\n', '\n')
    for edit in edits:
        assert text.count(edit['old_string']) == 1
        text = text.replace(edit['old_string'], edit['new_string'])
    return text


@pytest.mark.parametrize('ends', ['\n', '\r\n'], ids=['lf', 'crlf'])
@pytest.mark.parametrize('name, before, old, new', [
    ('node.py', 'value = time.monotonic()', 'monotonic()', 'sleep(1)'),
    ('node.py', 'spin_once(node)', 'once(node)', 'until_future_complete(node, f)'),
    ('node.py', "os.environ['ROS_DOMAIN_ID']", 'DOMAIN_ID', 'LOCALHOST_ONLY'),
    ('node.cpp', 'rclcpp::spin(node);', 'spin(', 'spin_until_future_complete('),
    ('node.cpp', 'getenv("ROS_DOMAIN_ID");', 'DOMAIN_ID', 'LOCALHOST_ONLY'),
    ('node.py', 'broken = (time.monotonic()', 'monotonic', 'sleep'),
], ids=['sleep', 'spin', 'localhost', 'spin c++', 'localhost c++', 'does not parse'])
def test_a_partial_edit_is_reported_as_the_write_of_the_same_file(tmp_path, event, name, before, old, new, ends):
    path = node(tmp_path).with_name(name)
    text = (CPP if name.endswith('.cpp') else 'import rclpy\nimport time\nvalue_3 = 3\n') + before + '\nend = 1\n'
    path.write_bytes(text.replace('\n', ends).encode())
    final = text.replace(old, new)
    found = event('Edit', path, **change(old, new))
    assert found == event('Write', path, content=final) == event('Write', path, content=final.replace('\n', ends))
    assert [line for line, _message in found] == [text[:text.index(before)].count('\n') + 1]


@pytest.mark.parametrize('passing', [SLEEP, 'rclpy.spin_until_future_complete(n, f)', "x = 'ROS_LOCALHOST_ONLY'",
                                     'from sensor_msgs.msg import LaserScan', 'x = sensor_msgs.msg.LaserScan()'])
def test_what_a_later_edit_takes_back_is_not_reported(tmp_path, event, passing):
    path = node(tmp_path)
    edits = [change('value_8 = 8', passing), change(passing, 'value_8 = 9')]
    assert event('MultiEdit', path, edits=edits) == []
    assert event('MultiEdit', path, edits=edits[:1]) != []


def test_text_typed_into_a_comment_is_not_reported(tmp_path, event):
    path = node(tmp_path)
    path.write_text(path.read_text() + '# TODO\n')
    assert event('Edit', path, **change('TODO', 'TODO: ' + SLEEP)) == []
    # A line break that ends the comment makes code of it.
    assert [line for line, _message in event('Edit', path, **change('# TODO', '# TODO\n' + SLEEP))] == [14]


def test_every_edit_of_a_line_reports_what_stands_on_it(tmp_path, event):
    path = node(tmp_path)
    path.write_text(path.read_text().replace('value_5 = 5', SLEEP + '  # ok'))
    assert [line for line, _message in event('Edit', path, **change('# ok', '# fine'))] == [5]
    assert event('Edit', path, **change('value_6 = 6', 'value_6 = 7')) == []


@pytest.mark.parametrize('text, old, new, line', [
    ("x = 1; time.sleep(1)\n", 'x = 1; ', 'x = 1\n', 5),
    ("time.sleep(1); x = 1\n", '; x', '\nx', 4),
    ("if x: time.sleep(1)\n", ': time', ':\n    time', 5),
    ("old_time.sleep(1)\n", 'old_', '\n', 5),
], ids=['before it', 'behind it', 'indented', 'its start'])
def test_a_line_that_an_edit_cuts_in_two_is_written(tmp_path, event, text, old, new, line):
    path = tmp_path / 'node.py'
    path.write_text('import rclpy\nimport time\nx = 0\n' + text + 'end = 1\n')
    found = event('Edit', path, **change(old, new))
    assert found == event('Write', path, content=written(path, [change(old, new)]))
    assert [at for at, _message in found] == [line]


# --- removed text --------------------------------------------------------------------------------------------------

BODY = ('import rclpy\nimport time\n\n\ndef tick():\n    # note\n    global q\n    time.sleep(3)\n    # after\n'
        '    z = 1\n')


@pytest.mark.parametrize('edits', [
    [change('    # note\n', '')], [change('    # after\n', '')], [change('    # note', '')],
    [change('\n    # after\n', '\n')], [change('\n    z = 1\n', '')],
    [change('    # note\n', '    # note\n    t = 1\n'), change('    t = 1\n', '')],
    [change('# note', 'k = 1'), change('    k = 1\n', '')],
    [change('\n    # after\n    z = 1', '\n    # after\n    z = 2')],
    [change('    # note\n', ''), change('    # after\n', ''), change('    z = 1', '')],
], ids=['the line above', 'the line below', 'the line without its line break', 'between two line breaks',
        'the end of the file', 'written and removed', 'changed and removed', 'another line changed',
        'one after the other'])
def test_removing_lines_writes_none_of_the_lines_around_them(tmp_path, event, edits):
    path = tmp_path / 'node.py'
    path.write_text(BODY)
    other = change('def tick():', 'def tick(self):')
    assert event('MultiEdit', path, edits=edits) == []
    assert event('MultiEdit', path, edits=edits + [other]) == []
    if len(edits) == 1:
        assert event('Edit', path, **edits[0]) == []


@pytest.mark.parametrize('text, old, line', [
    ('    # global q\n', '# ', 4), ('    my_time.my_sleep(1)\n', 'my_', 4),
    ('    if x:  # c\n        global q\n', '  # c\n       ', 4),
    ('    if x:  # c\n        time.sleep(1)\n', '  # c\n       ', 4), ('    global .q\n', '.', 4),
    ('    time.sleep(1)\n    # c\n    y = 1\n', '\n    # c', 4),
    ('    x = 1\n    y = [1,\n         time.\n         # c\n         sleep(1)]\n', '\n         # c\n         ', 6),
], ids=['comment mark', 'part of names', 'two lines joined', 'two lines joined, sleep', 'part of a statement',
        'the line below from its line break', 'lines between'])
def test_what_removed_text_leaves_on_a_line_is_reported(tmp_path, event, text, old, line):
    path = tmp_path / 'node.py'
    path.write_text('import rclpy\nimport time\ndef tick():\n' + text + 'end = 1\n')
    edit = {'old_string': old, 'replace_all': True}
    found = event('Edit', path, new_string='', **edit)
    assert [at for at, _message in found] == [line]
    assert found == event('Write', path, content=path.read_text().replace(old, ''))
    assert event('Edit', path, **edit) == event('MultiEdit', path, edits=[edit]) == found  # new_string left out


def test_lines_brought_together_are_written(tmp_path, event):
    # The call stands on two lines that were there before, but not one below the other.
    path = tmp_path / 'node.cpp'
    path.write_text(CPP + 'rclcpp::spin_until_future_complete\n#ifdef X\n(node, f);\n')
    found = event('Edit', path, **change('#ifdef X\n', ''))
    assert [line for line, _message in found] == [5]
    assert found == event('Write', path, content=written(path, [change('#ifdef X\n', '')]))


def test_a_launch_keyword_left_by_removing_text_is_reported(tmp_path, event):
    path = tmp_path / 'demo.launch.py'
    path.write_text("from launch_ros.actions import Node\nNode(executable='a', old_node_name='a')\n")
    (line, message), = event('Edit', path, **change('old_', ''))
    assert line == 2 and message.startswith('node_name')


def test_removing_text_gives_no_message_convention(tmp_path, event):
    path = node(tmp_path)
    path.write_text('import rclpy\n' + LASER + 'x = 1  # c\ny = 2\n')
    assert event('Edit', path, **change('  # c\ny', '')) == []
    assert event('Edit', path, **change('  # c\ny', ' + 0\ny')) != []


@pytest.mark.parametrize('edit', [change('not there', ''), change('value', ''), change('', ''), {'old_string': 5}],
                         ids=['not in the file', 'more than one place', 'no text', 'no string'])
def test_removed_text_without_a_place_says_nothing(tmp_path, event, edit):
    path = node(tmp_path)
    path.write_text(path.read_text() + LASER + SLEEP + '\n')
    assert event('Edit', path, **edit) == event('MultiEdit', path, edits=[edit]) == []
    assert event('MultiEdit', path, edits=[]) == event('MultiEdit', path) == []


def test_removed_text_needs_ros_context(tmp_path, event):
    path = tmp_path / 'tool.py'
    path.write_text('import time\n# time.sleep(1)\n')
    assert event('Edit', path, **change('# ', '')) == []
    # The file on disk still imports rclpy when the edit that removes the import is checked.
    path.write_text('import rclpy\nimport time\n# time.sleep(1)\n')
    edits = [change('import rclpy\n', ''), change('# ', '')]
    assert [line for line, _message in event('MultiEdit', path, edits=edits)] == [2]


@pytest.mark.parametrize('text, edit, final', [
    ('a = 1  # note\nb = 2\n', change('  # note', ''), 'a = 1b = 2\n'),
    ('a = 1  # n\nb = 2  # n\nc = 3\n', change('  # n', '', replace_all=True), 'a = 1b = 2c = 3\n'),
    ('a = 1  # q\nb = 2  # q!\nc = 3\n', change('  # q', '', replace_all=True), 'a = 1b = 2  # q!\nc = 3\n'),
    ('x # k\nb # k', change(' # k', '', replace_all=True), 'xb # k'),
    ('a = 1\r\n# note\r\nb = 2\r\n', change('# note', ''), 'a = 1\nb = 2\n'),
    ('a = 1\n# note\nb = 2\n', change('\n# note', ''), 'a = 1b = 2\n'),
    ('a = 1  # note\n', change('  # note\n', ''), 'a = 1'), ('a = 1  # note\n', change('# note', '#'), 'a = 1  #\n'),
    ('a = 1  # note\n', change('a = 1  ', ''), '# note\n'),
], ids=['one place', 'each place', 'one place of two', 'no line break at the end', 'crlf', 'from a line break',
        'line break given', 'not removed', 'no line break behind it'])
def test_removed_text_takes_the_line_break_behind_it(tmp_path, text, edit, final):
    # As Claude Code 2.1.358 leaves the file: the first six were recorded with its Edit tool.
    path = tmp_path / 'node.py'
    path.write_bytes(text.encode())
    assert validate._apply_edits(str(path), [validate._with_line_feeds(edit)])[0] == final


# --- ROS context and message conventions of the edited file ---------------------------------------------------------

def test_an_import_that_the_edited_file_has_is_ros_context(tmp_path, event):
    path = tmp_path / 'node.py'
    path.write_text('import other\nimport time\ntime.monotonic()\n')
    sleep = change('monotonic()', 'sleep(1)')
    assert event('Edit', path, **sleep) == []
    assert [line for line, _message in event('MultiEdit', path, edits=[change('other', 'rclpy'), sleep])] == [3]
    passing = [change('import other', 'import rclpy'), change('import rclpy', 'import os'), sleep]
    assert event('MultiEdit', path, edits=passing) == []
    assert event('MultiEdit', path, edits=[change('import other', '# import rclpy'), sleep]) == []


def test_a_type_added_to_an_import_far_down_is_named(tmp_path, event):
    path = node(tmp_path)
    head = path.read_text() + '# pad\n' * (validate._CONTEXT_HEAD_BYTES // 6)
    line = head.count('\n') + 1
    path.write_text(head + 'from sensor_msgs.msg import (\n    Range,  # raw (mm)\n    Temperature,\n)\nend = 1\n')
    assert event('Edit', path, **change('Temperature,', 'Imu,')) == [
        (line, issue) for issue in ['sensor_msgs/Imu']]
    assert event('Edit', path, **change('Range,', 'Imu,')) == [(line, 'sensor_msgs/Imu')]
    path.write_text(path.read_text().replace('Temperature,', 'Imu,'))
    assert event('Edit', path, **change('end = 1', 'end = 2')) == []  # neither in the head nor written


@pytest.mark.parametrize('past', [-1, 0, 1])
def test_the_head_of_an_edited_file_ends_at_its_limit(tmp_path, event, past):
    path = node(tmp_path)
    head = path.read_text() + 'end = 1\n'
    fill = validate._CONTEXT_HEAD_BYTES + past - len(head)
    path.write_text(head + '#' * (fill - 1) + '\n' + LASER)
    found = event('Edit', path, **change('end = 1', 'end = 2'))
    assert found == ([(15, 'sensor_msgs/LaserScan')] if past < 0 else [])


@pytest.mark.parametrize('past, line', [(-1, 3), (0, 3), (1, 0)])
def test_the_size_that_an_edited_file_may_have(tmp_path, event, past, line):
    path = tmp_path / 'node.py'
    old, new = 'value = 0\n', 'value = 0\n' + SLEEP + '\n'
    text = 'import rclpy\n' + old
    path.write_text(text + '#' * (validate._EDIT_READ_MAX + past - len(text) - len(new) + len(old)))
    assert [at for at, _message in event('Edit', path, **change(old, new))] == [line]


def test_a_write_names_only_the_message_types_of_its_text(tmp_path, event):
    path = tmp_path / 'node.py'
    path.write_text('import rclpy\n' + '# x\n' * 20 + LASER + SLEEP + '\n')
    assert event('Write', path, content='import rclpy\nprint(1)\n') == []
    assert event('Write', path, content='import rclpy\n' + LASER) == [(2, 'sensor_msgs/LaserScan')]
    # The file on disk still tells that the code is ROS code.
    assert [line for line, _message in event('Write', path, content='import time\n' + SLEEP + '\n')] == [2]


def test_a_write_does_not_use_up_the_convention_of_a_type_it_drops(tmp_path):
    path = node(tmp_path)
    path.write_text('import rclpy\n' + LASER)
    write = {'file_path': str(path), 'content': 'import rclpy\nprint(1)\n'}
    assert adapter_text('Write', write, tmp_path) == ''
    write['content'] = 'import rclpy\n\n' + LASER
    assert 'node.py:3: sensor_msgs/LaserScan' in adapter_text('Write', write, tmp_path)


def test_a_write_is_read_with_either_line_end(tmp_path, event):
    text = 'import rclpy\ndef tick():\n    global q\n    q = (\n'  # does not parse
    found = event('Write', tmp_path / 'node.py', content=text)
    assert [line for line, _message in found] == [3]
    assert event('Write', tmp_path / 'node.py', content=text.replace('\n', '\r\n')) == found


# --- what the adapter passes on ------------------------------------------------------------------------------------

@pytest.mark.parametrize('many, one', [('global st', SLEEP), (SLEEP, 'global st')], ids=['globals', 'sleeps'])
def test_many_places_of_one_kind_do_not_hide_another(tmp_path, many, one):
    path = node(tmp_path)
    path.write_text('import rclpy\n' + LASER + 'def f():\n    value = 1\n' + 'def g():\n    pass\n' * 13)
    edits = [change('pass', many, replace_all=True), change('value = 1', one)]
    given = adapter_text('MultiEdit', {'file_path': str(path), 'edits': edits}, tmp_path, 'edit')
    assert given == adapter_text('Write', {'file_path': str(path), 'content': path.read_text().replace(
        'pass', many).replace('value = 1', one)}, tmp_path, 'write')
    assert GLOBAL in given and 'time.sleep()' in given and 'node.py:2: sensor_msgs/LaserScan' in given
    assert 'Additional findings omitted' in given


def test_a_convention_that_is_cut_off_is_shown_at_the_next_write(tmp_path):
    path = node(tmp_path).with_name('demo.launch.py')
    types = {'sensor_msgs': 'LaserScan, Imu, Image, JointState, PointCloud2', 'nav_msgs': 'Odometry, OccupancyGrid',
             'geometry_msgs': 'Quaternion'}
    content = ('from launch_ros.actions import Node\n'
               + ''.join('from %s.msg import %s\n' % item for item in types.items())
               + "def f():\n    global q\n    time.sleep(1)\n    spin_until_future_complete(1)\n"
                 "Node(node_name='a', node_namespace='b', node_executable='c')\nx = 'ROS_LOCALHOST_ONLY'\n")
    write = {'file_path': str(path), 'content': content}
    keys = {'%s/%s: ' % (package, name) for package, names in types.items() for name in names.split(', ')}
    first, second = adapter_text('Write', write, tmp_path), adapter_text('Write', write, tmp_path)
    for text in (first, second):
        for kind in (GLOBAL, 'time.sleep()', 'spin_until', LOCALHOST, 'node_name is', 'node_namespace is',
                     'node_executable is'):
            assert kind in text
    shown = [{key for key in keys if key in text} for text in (first, second)]
    assert shown[0] and shown[1] and shown[0] | shown[1] == keys
    assert not any(key in second and validate.MESSAGE_CONVENTIONS[tuple(key[:-2].split('/'))] in first for key in keys)


# --- random edits against a model that follows every character ------------------------------------------------------

WORDS = ['time', '.', 'sleep', '(', '1)', '\n', 'x', '# ', 'monotonic', 'global', ' ', 'q', '"', 'pass\n',
         'ROS_LOCALHOST', '_ONLY', 'time.sleep(1)\n', 'global q\n',
         'from sensor_msgs.msg import Imu\n', 'LaserScan', '\n\n', '    ']


LINES = ['x = 1', 'time.sleep(1)', 'global q', '# global q', '# time.sleep(1)', 'from sensor_msgs.msg import Imu', '',
         "x = 'ROS_LOCALHOST_ONLY'", 'x = [1,\n    2]', 'time.monotonic()', 'pass', 'x = time.sleep(1); y = 2']


def model_edit(cells, edit):
    """*cells*, (character, its index in the file on disk or None), after *edit*; None when it does not apply."""
    text, old, new = ''.join(char for char, _index in cells), edit['old_string'], edit['new_string']
    if not old or old not in text or (text.count(old) > 1 and not edit.get('replace_all')):
        return None
    if not new and old[-1] != '\n' and old + '\n' in text:
        old += '\n'
    out, at = [], 0
    while text.find(old, at) >= 0:
        place = text.find(old, at)
        out += cells[at:place] + [(char, None) for char in new]
        at = place + len(old)
    return out + cells[at:]


def untouched(cells, before, first, last):
    """Lines *first* to *last* of the edited text are lines of *before*, whole, unchanged and in one piece."""
    text = ''.join(char for char, _index in cells)
    starts = [0] + [match.end() for match in re.finditer('\n', text)]
    ends = [match.start() for match in re.finditer('\n', text)] + [len(text)]
    indices = [index for _char, index in cells[starts[first - 1]:ends[last - 1]]]
    if not indices or None in indices or indices != list(range(indices[0], indices[0] + len(indices))):
        return False
    return ((indices[0] == 0 or before[indices[0] - 1] == '\n')
            and (indices[-1] + 1 == len(before) or before[indices[-1] + 1] == '\n'))


@pytest.mark.parametrize('seed', [5, 11, 2026])
@pytest.mark.parametrize('kind', ['words', 'lines'])
def test_random_edits_report_what_a_write_of_the_file_reports_on_the_lines_they_write(tmp_path, event, kind, seed):
    rand = random.Random(seed)
    path = node(tmp_path)
    applied = parsed = found_any = 0
    for _round in range(400):
        lines = [rand.choice(LINES) for _line in range(12)]
        before = 'import rclpy\n' + (''.join(line + '\n' for line in lines) if kind == 'lines' else
                                     ''.join(rand.choice(WORDS) for _word in range(30)))
        ends = rand.choice(['\n', '\r\n'])
        path.write_bytes(before.replace('\n', ends).encode())
        cells, edits = [(char, index) for index, char in enumerate(before)], []
        for _edit in range(rand.randint(1, 4)):
            text = ''.join(char for char, _index in cells)
            at = rand.randrange(13, max(14, len(text)))
            old, new = text[at:at + rand.randint(1, 12)], rand.choice([0, 0, 1, 2, 3])
            new = ''.join(rand.choice(WORDS) for _word in range(new))
            if kind == 'lines' and rand.random() < 0.7:  # most edits are of whole lines
                old = rand.choice(text.split('\n')) + rand.choice(['', '\n'])
                new = '\n'.join(rand.choice(LINES) for _line in range(rand.randint(0, 2))) + old[len(old.rstrip('\n')):]
            edit = change(rand.choice([old, old, old, rand.choice(WORDS)]), new,
                          replace_all=rand.random() < 0.3)
            after = model_edit(cells, edit)
            if after is not None:
                cells = after
                edits.append({key: value.replace('\n', ends) if isinstance(value, str) else value
                              for key, value in edit.items()})
        if not edits:
            continue
        final = ''.join(char for char, _index in cells)
        got = event('MultiEdit', path, edits=edits)
        if len(edits) == 1:
            assert event('Edit', path, **edits[0]) == got
        full = event('Write', path, content=final)
        expected = {finding for finding in full if '/' in finding[1][:30] and any(e['new_string'] for e in edits)}
        for word, pattern in (('time.sleep', r'time\.sleep\s*\('), (LOCALHOST, LOCALHOST)):
            for match in re.finditer(pattern, final):
                first, last = (final.count('\n', 0, place) + 1 for place in match.span())
                expected |= {finding for finding in full if finding[0] == first and finding[1].startswith(word)
                             and not untouched(cells, before, first, last)}
        tree = validate._python_tree(final, dedent=False)
        if tree is None:  # then the fragments decide about `global`
            got = [finding for finding in got if not finding[1].startswith(GLOBAL)]
        else:
            expected |= {finding for finding in full if finding[1].startswith(GLOBAL)
                         and not untouched(cells, before, finding[0], finding[0])}
        assert set(got) == expected, (before, edits, final)
        applied, parsed, found_any = applied + 1, parsed + (tree is not None), found_any + bool(expected)
    assert applied > 280 and found_any > 100 and (kind == 'words' or parsed > 100), (applied, found_any, parsed)


# --- cost ----------------------------------------------------------------------------------------------------------

@pytest.mark.no_cover
@pytest.mark.parametrize('text', [
    'from sensor_msgs.msg import (\n' * 30000, 'time.sleep(1); ' * 60000,
    'x = 1  # c\n' * 80000, "from a.msg import (  # (\n" * 30000,
], ids=['imports not closed', 'one long line', 'lines', 'comments with a parenthesis'])
def test_the_time_of_an_edit_of_a_large_file(tmp_path, event, text):
    path = node(tmp_path)
    path.write_text('import rclpy\n' + text)
    seconds = cpu_clock()
    event('Edit', path, **change('import rclpy', 'import  rclpy'))
    event('Edit', path, **change('1', '2', replace_all=True))
    assert seconds() < 12


@pytest.mark.no_cover
@pytest.mark.parametrize('rest', ['', 'def broken(:\n'], ids=['parses', 'does not parse'])
def test_the_time_to_find_no_ros_import_in_a_large_file(tmp_path, event, rest):
    # The most work: the file names rclpy, so that it is read as edited and as it is on disk, and imports nothing.
    path = tmp_path / 'tool.py'
    path.write_text('"""\nimport rclpy\n"""\nend = 1\n' + 'x = f(1)  # c\n' * 60000 + rest)
    seconds = cpu_clock()
    assert event('Edit', path, **change('end = 1', SLEEP)) == []
    assert event('Write', path, content=path.read_text() + SLEEP + '\n') == []
    assert seconds() < 12
