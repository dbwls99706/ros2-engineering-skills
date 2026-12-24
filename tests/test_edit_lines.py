"""A finding in an Edit or MultiEdit names the line it takes in the file once edited, or line 0."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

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


@pytest.mark.parametrize('case', ['missing file', 'not unique', 'replace_all', 'overlap', 'utf-16', 'too large'])
def test_a_place_that_cannot_be_told_names_line_0(tmp_path, case):
    path = node(tmp_path)
    edits = [{'old_string': 'value_8 = 8\n', 'new_string': SLEEP + '\n'}]
    if case == 'missing file':
        path = tmp_path / 'gone.py'
    elif case == 'not unique':
        path.write_text(path.read_text() + 'value_8 = 8\n')
    elif case == 'replace_all':  # two places
        path.write_text(path.read_text() + 'value_8 = 8\n')
        edits[0]['replace_all'] = True
    elif case == 'overlap':  # the later edit changes the earlier one's text: that one has no one place
        edits.append({'old_string': SLEEP + '\nvalue_9', 'new_string': SLEEP + '  # here\nvalue_9'})
    elif case == 'utf-16':
        path.write_bytes(path.read_text().encode('utf-16'))
    else:
        path.write_text(path.read_text() + '#' * validate._EDIT_READ_MAX)
    expected = [0, 8] if case == 'overlap' else [0]  # the later edit's text has its place
    assert sorted(lines_of('MultiEdit', {'file_path': str(path), 'edits': edits}, tmp_path)) == expected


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
    # A later edit within the created text: that one has a place of its own, the created text no longer one place.
    later = {'old_string': 'end = 1\n', 'new_string': SLEEP + '\n'}
    assert lines_of('MultiEdit', {'file_path': str(path), 'edits': [create, later]}, tmp_path) == [0, 5]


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
