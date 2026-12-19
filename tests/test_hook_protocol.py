"""Protocol tests: no grants, no Stop loops, bounded failures, real JSON fields."""

import io
import json
import os
import subprocess
from unittest.mock import Mock

import pytest

from scripts import claude_hook as hook


def payload(event='PreToolUse', **extra):
    return {'hook_event_name': event, 'tool_name': 'Write',
            'tool_input': {'file_path': '/workspace/node.py', 'content': 'pass'}, **extra}


def completed(code=0, **changes):
    report = {'status': 'pass', 'issues': [], 'checks_skipped': [], **changes}
    return subprocess.CompletedProcess([], code, json.dumps(report), '')


def test_clean_event_does_not_grant_permission(monkeypatch):
    run = Mock(return_value=completed())
    monkeypatch.setattr(hook.subprocess, 'run', run)
    assert hook.run_hook('PreToolUse', payload()) == ({}, '', 0)
    args, kwargs = run.call_args
    assert args[0][-1].endswith('/scripts/skill_validate_hook.py')
    assert args[0][1] == '-B'  # no __pycache__ in a provenance-tracked install
    assert kwargs['timeout'] == 8
    assert 'shell' not in kwargs
    assert 'TOOL_INPUT' not in kwargs['env']


def test_warning_reaches_model_context(monkeypatch):
    monkeypatch.setattr(hook.subprocess, 'run', Mock(return_value=completed(issues=[{
        'file': 'a.py', 'line': 2, 'severity': 'warning', 'message': 'Use a timer',
    }])))
    result, error, status = hook.run_hook('PreToolUse', payload())
    assert status == 0 and not error
    assert result['hookSpecificOutput']['hookEventName'] == 'PreToolUse'
    assert 'Use a timer' in result['hookSpecificOutput']['additionalContext']
    assert 'permissionDecision' not in result['hookSpecificOutput']


def test_block_is_stderr_only(monkeypatch):
    result = subprocess.CompletedProcess([], 2, 'ignored', 'refused')
    monkeypatch.setattr(hook.subprocess, 'run', Mock(return_value=result))
    assert hook.run_hook('PreToolUse', payload()) == (None, 'refused', 2)


def test_empty_block_reason(monkeypatch):
    result = subprocess.CompletedProcess([], 2, '', '')
    monkeypatch.setattr(hook.subprocess, 'run', Mock(return_value=result))
    assert hook.run_hook('PreToolUse', payload())[1] == 'Unsafe command refused.'


def test_stop_errors_remain_advisory(monkeypatch):
    monkeypatch.setattr(hook.subprocess, 'run', Mock(return_value=completed(
        code=1, status='fail', issues=[{'message': 'broken launch'}])))
    output, _, code = hook.run_hook('Stop', payload('Stop'))
    assert code == 0
    assert 'broken launch' in output['systemMessage']
    assert 'decision' not in output and 'hookSpecificOutput' not in output


def test_repeated_stop_does_not_run_validator(monkeypatch):
    run = Mock(side_effect=AssertionError('must not scan again'))
    monkeypatch.setattr(hook.subprocess, 'run', run)
    output, _, code = hook.run_hook('Stop', payload('Stop', stop_hook_active=True))
    assert code == 0 and 'repeated Stop skipped' in output['systemMessage']
    run.assert_not_called()


@pytest.mark.parametrize('exc', [OSError('missing'), subprocess.TimeoutExpired('x', 8)])
def test_internal_failure_is_skipped(monkeypatch, exc):
    monkeypatch.setattr(hook.subprocess, 'run', Mock(side_effect=exc))
    result, _, code = hook.run_hook('PreToolUse', payload())
    assert code == 0 and 'skipped' in result['systemMessage']


@pytest.mark.parametrize('code,text', [(3, '{}'), (0, 'oops'), (0, '[]'),
                                       (0, '{}'), (1, '{"status":"pass","issues":[],"checks_skipped":[]}')])
def test_bad_validator_output_is_never_a_pass(monkeypatch, code, text):
    result = subprocess.CompletedProcess([], code, text, '')
    monkeypatch.setattr(hook.subprocess, 'run', Mock(return_value=result))
    result, _, status = hook.run_hook('Stop', payload('Stop'))
    assert status == 0 and 'skipped' in result['systemMessage']


@pytest.mark.parametrize('value', [[], None, {}, payload('Other'),
                                   payload(tool_name=[]), payload(tool_input=[]),
                                   payload(tool_input={'content': 3}),
                                   payload(tool_input={'edits': 'wrong'}),
                                   payload(tool_input={'edits': [False]}),
                                   payload(tool_input={'edits': [{'new_string': []}]})])
def test_malformed_envelopes(value):
    result, _, code = hook.run_hook('PreToolUse', value)
    assert code == 0 and 'skipped' in result['systemMessage']


def test_notebook_source_is_inspected():
    result = hook.normalize_payload(payload(tool_name='NotebookEdit', tool_input={
        'notebook_path': 'analysis.ipynb', 'new_source': 'time.sleep(1)'}), 'PreToolUse')
    assert result['tool_name'] == 'Write'
    assert result['tool_input']['content'] == 'time.sleep(1)'
    assert result['tool_input']['file_path'].endswith('.py')


def test_multiedit_valid_strings_remain_intact():
    original = payload(tool_name='MultiEdit', tool_input={'edits': [{'new_string': 'x'}]})
    assert hook.normalize_payload(original, 'PreToolUse') == original


@pytest.mark.parametrize('report', [[], {}, {'status': 'pass', 'issues': {}, 'checks_skipped': []},
                                    {'status': 'pass', 'issues': [None], 'checks_skipped': []},
                                    {'status': 'fail', 'issues': [], 'checks_skipped': []}])
def test_bad_reports_rejected(report):
    with pytest.raises(ValueError):
        hook.summarize(report)


def test_feedback_bounded():
    text = hook.summarize({'status': 'pass', 'issues': [{'message': 'x'}] * 14,
                           'checks_skipped': ['yaml'] * 14})
    assert 'Additional findings omitted' in text and 'Skipped: yaml' in text
    assert len(hook.notice('x' * 8000)['systemMessage']) <= hook.MAX_FEEDBACK + 20


@pytest.mark.parametrize('raw', ['', '[]', '{', 'x' * (hook.MAX_INPUT + 1)],
                         ids=['empty', 'array', 'malformed-json', 'oversized'])
def test_cli_invalid_payload_is_advisory(monkeypatch, capsys, raw):
    monkeypatch.setattr(hook.sys, 'stdin', io.StringIO(raw))
    assert hook.main(['PreToolUse']) == 0
    assert 'skipped' in json.loads(capsys.readouterr().out)['systemMessage']


def test_cli_blocks_without_stdout(monkeypatch, capsys):
    monkeypatch.setattr(hook.sys, 'stdin', io.StringIO(json.dumps(payload())))
    monkeypatch.setattr(hook, 'run_hook', Mock(return_value=(None, 'reason', 2)))
    assert hook.main(['PreToolUse']) == 2
    out = capsys.readouterr()
    assert out.out == '' and out.err.strip() == 'reason'


def test_cli_clean_json(monkeypatch, capsys):
    monkeypatch.setattr(hook.sys, 'stdin', io.StringIO(json.dumps(payload('Stop'))))
    monkeypatch.setattr(hook, 'run_hook', Mock(return_value=({}, '', 0)))
    assert hook.main(['Stop']) == 0
    assert json.loads(capsys.readouterr().out) == {}


@pytest.mark.parametrize('raw', [
    '{"hook_event_name":"Stop","hook_event_name":"PreToolUse"}',
    '{"tool_input":{"command":"safe","command":"other"}}',
    '{"value":NaN}', '{"value":Infinity}', '{"value":-Infinity}',
])
def test_ambiguous_and_nonstandard_json_is_advisory(monkeypatch, capsys, raw):
    monkeypatch.setattr(hook.sys, 'stdin', io.StringIO(raw))
    run = Mock(side_effect=AssertionError('invalid input must not reach a validator'))
    monkeypatch.setattr(hook.subprocess, 'run', run)
    assert hook.main(['PreToolUse']) == 0
    assert 'skipped' in json.loads(capsys.readouterr().out)['systemMessage']
    run.assert_not_called()


def test_multibyte_input_limit_is_in_bytes_not_characters(monkeypatch):
    monkeypatch.setattr(hook, 'MAX_INPUT', 40)
    raw = json.dumps({'text': '로봇' * 8}, ensure_ascii=False)
    assert len(raw) < 40 < len(raw.encode('utf-8'))
    with pytest.raises(ValueError, match='exceeds'):
        hook.read_payload(io.StringIO(raw))


def test_real_binary_stream_is_bounded_and_decoded(monkeypatch):
    monkeypatch.setattr(hook, 'MAX_INPUT', 40)
    data = json.dumps({'text': '로봇'}, ensure_ascii=False).encode('utf-8')
    stream = io.TextIOWrapper(io.BytesIO(data), encoding='utf-8')
    assert hook.read_payload(stream) == {'text': '로봇'}
    stream = io.TextIOWrapper(io.BytesIO(b'x' * 100), encoding='utf-8')
    with pytest.raises(ValueError, match='exceeds'):
        hook.read_payload(stream)
    assert stream.buffer.tell() == 41


def test_invalid_utf8_stays_advisory(monkeypatch, capsys):
    stream = io.TextIOWrapper(io.BytesIO(b'\xff'), encoding='utf-8')
    monkeypatch.setattr(hook.sys, 'stdin', stream)
    assert hook.main(['Stop']) == 0
    assert 'skipped' in json.loads(capsys.readouterr().out)['systemMessage']


@pytest.mark.parametrize('bad', ['', [], None, 1])
def test_malformed_cwd_does_not_start_a_scan(monkeypatch, bad):
    run = Mock(side_effect=AssertionError('invalid cwd must not reach a validator'))
    monkeypatch.setattr(hook.subprocess, 'run', run)
    report, error, code = hook.run_hook('Stop', payload('Stop', cwd=bad))
    assert code == 0 and not error and 'skipped' in report['systemMessage']
    run.assert_not_called()


@pytest.mark.parametrize('bad', ['true', 0, 1, None, []])
def test_stop_flag_cannot_be_coerced_to_boolean(bad):
    with pytest.raises(ValueError, match='Boolean'):
        hook.normalize_payload(payload('Stop', stop_hook_active=bad), 'Stop')


def test_excessively_nested_json_stays_advisory(monkeypatch, capsys):
    monkeypatch.setattr(hook.sys, 'stdin', io.StringIO('[' * 2000 + '0' + ']' * 2000))
    assert hook.main(['Stop']) == 0
    assert 'skipped' in json.loads(capsys.readouterr().out)['systemMessage']


def _stop_report(path):
    return completed(code=1, status='fail', issues=[{
        'file': str(path), 'severity': 'error', 'message': 'broken launch'}])


def test_same_stop_advisory_is_shown_once_per_session(monkeypatch, tmp_path):
    # Git status cannot attribute an untracked file to a session, so an
    # unchanged finding would otherwise repeat at every turn end (18 of 26
    # Stops in one session).
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    broken = tmp_path / 'robot.launch.py'
    broken.write_text('x = 1\n')
    monkeypatch.setattr(hook.subprocess, 'run', Mock(return_value=_stop_report(broken)))
    first = hook.run_hook('Stop', payload('Stop', session_id='s1'))[0]
    assert 'broken launch' in first['systemMessage']
    assert hook.run_hook('Stop', payload('Stop', session_id='s1')) == ({}, '', 0)
    other = hook.run_hook('Stop', payload('Stop', session_id='s2'))[0]
    assert 'broken launch' in other['systemMessage']
    stamp = broken.stat().st_mtime_ns + 5_000_000_000
    os.utime(broken, ns=(stamp, stamp))  # edited again: report again
    again = hook.run_hook('Stop', payload('Stop', session_id='s1'))[0]
    assert 'broken launch' in again['systemMessage']
    # A different finding on the same file is new information.
    monkeypatch.setattr(hook.subprocess, 'run', Mock(return_value=completed(
        code=1, status='fail', issues=[{'file': str(broken), 'severity': 'error',
                                        'message': 'async entry point'}])))
    assert 'async entry point' in hook.run_hook('Stop', payload('Stop', session_id='s1'))[0]['systemMessage']
    state_dir = tmp_path / 'cache' / 'ros2-engineering-skills' / 'stop-advisories'
    assert (state_dir.stat().st_mode & 0o777) == 0o700


@pytest.mark.parametrize('session_id', [None, '', 7, 'x' * 65, 'a/b', 'a b', '../x'])
def test_stop_without_a_usable_session_id_is_always_shown(monkeypatch, tmp_path, session_id):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(hook.subprocess, 'run',
                        Mock(return_value=_stop_report(tmp_path / 'gone.launch.py')))
    extra = {} if session_id is None else {'session_id': session_id}
    for _ in range(2):
        assert 'broken launch' in hook.run_hook('Stop', payload('Stop', **extra))[0]['systemMessage']
    assert not (tmp_path / 'cache').exists()


def test_stop_cache_failures_fall_back_to_showing(monkeypatch, tmp_path):
    # The cache only reduces repetition: unwritable state, a symlinked state
    # file or garbage content must never hide a finding or change exit codes.
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(hook.subprocess, 'run',
                        Mock(return_value=_stop_report(tmp_path / 'gone.launch.py')))
    (tmp_path / 'cache').mkdir()
    (tmp_path / 'cache' / 'ros2-engineering-skills').write_text('not a directory')
    for _ in range(2):
        result = hook.run_hook('Stop', payload('Stop', session_id='blocked'))
        assert result[1:] == ('', 0) and 'broken launch' in result[0]['systemMessage']
    (tmp_path / 'cache' / 'ros2-engineering-skills').unlink()
    shown = hook.run_hook('Stop', payload('Stop', session_id='linked'))[0]
    assert 'broken launch' in shown['systemMessage']
    state = hook._advisory_state_path('linked')
    content = state.read_text()
    state.unlink()
    (tmp_path / 'elsewhere').write_text(content)
    state.symlink_to(tmp_path / 'elsewhere')
    assert 'broken launch' in hook.run_hook('Stop', payload('Stop', session_id='linked'))[0]['systemMessage']
    assert state.is_symlink() and (tmp_path / 'elsewhere').read_text() == content
    state.unlink()
    state.write_text('garbage')
    assert 'broken launch' in hook.run_hook('Stop', payload('Stop', session_id='linked'))[0]['systemMessage']
    assert hook.run_hook('Stop', payload('Stop', session_id='linked')) == ({}, '', 0)


@pytest.mark.parametrize('value,event,disabled', [
    ('all', 'Stop', True), ('stop', 'Stop', True), ('Stop', 'PreToolUse', False),
    ('pretooluse, stop', 'PreToolUse', True), ('', 'Stop', False), (' ALL ', 'PreToolUse', True)])
def test_hooks_can_be_disabled_per_event(monkeypatch, value, event, disabled):
    monkeypatch.setenv(hook.DISABLE_ENV, value)
    run = Mock(return_value=completed())
    monkeypatch.setattr(hook.subprocess, 'run', run)
    assert hook.hooks_disabled(event) is disabled
    if disabled:
        assert hook.run_hook(event, payload(event)) == ({}, '', 0)
        run.assert_not_called()


def test_knowledge_only_installation_never_runs_hooks(monkeypatch, tmp_path):
    # A session that registered the plugin before a knowledge-only reinstall
    # keeps invoking scripts/claude_hook.py from the replaced directory.
    monkeypatch.delenv(hook.DISABLE_ENV, raising=False)
    manifest = tmp_path / 'INSTALL_PROVENANCE.json'
    manifest.write_text(json.dumps({'layout': 'knowledge-only'}))
    assert hook.hooks_disabled('PreToolUse', root=tmp_path)
    manifest.write_text(json.dumps({'layout': 'plugin'}))
    assert not hook.hooks_disabled('PreToolUse', root=tmp_path)
    manifest.write_text('[]')
    assert not hook.hooks_disabled('PreToolUse', root=tmp_path)
    manifest.write_text('{broken')
    assert not hook.hooks_disabled('PreToolUse', root=tmp_path)
    assert not hook.hooks_disabled('PreToolUse', root=tmp_path / 'missing')
    assert not hook.hooks_disabled('Stop')  # this checkout carries no manifest


def test_symlinked_advisory_state_directory_is_not_used(monkeypatch, tmp_path):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(hook.subprocess, 'run',
                        Mock(return_value=_stop_report(tmp_path / 'gone.launch.py')))
    state_dir = tmp_path / 'cache' / 'ros2-engineering-skills' / 'stop-advisories'
    state_dir.parent.mkdir(parents=True)
    (tmp_path / 'elsewhere').mkdir()
    state_dir.symlink_to(tmp_path / 'elsewhere', target_is_directory=True)
    for _ in range(2):
        assert 'broken launch' in hook.run_hook('Stop', payload('Stop', session_id='s1'))[0]['systemMessage']
    assert list((tmp_path / 'elsewhere').iterdir()) == []


@pytest.mark.parametrize('linked', ['stop-advisories', 'ros2-engineering-skills'])
def test_symlinked_state_directory_cannot_hide_a_finding(monkeypatch, tmp_path, linked):
    # A matching fingerprint behind a symlinked cache directory must not be
    # read: the advisory is shown and nothing is written through the link.
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(hook.subprocess, 'run',
                        Mock(return_value=_stop_report(tmp_path / 'gone.launch.py')))
    assert 'broken launch' in hook.run_hook('Stop', payload('Stop', session_id='s1'))[0]['systemMessage']
    state = hook._advisory_state_path('s1')
    real = state.parent if linked == 'stop-advisories' else state.parent.parent
    moved = tmp_path / 'elsewhere'
    real.rename(moved)
    real.symlink_to(moved, target_is_directory=True)
    before = sorted(p.read_bytes() for p in moved.rglob('*') if p.is_file())
    for _ in range(2):
        assert 'broken launch' in hook.run_hook('Stop', payload('Stop', session_id='s1'))[0]['systemMessage']
    assert sorted(p.read_bytes() for p in moved.rglob('*') if p.is_file()) == before


def test_undecodable_state_file_shows_the_advisory(monkeypatch, tmp_path):
    # Corrupt cache bytes are a cache failure: show the advisory, then replace
    # the state so the next unchanged turn is quiet again.
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(hook.subprocess, 'run',
                        Mock(return_value=_stop_report(tmp_path / 'gone.launch.py')))
    assert 'broken launch' in hook.run_hook('Stop', payload('Stop', session_id='s1'))[0]['systemMessage']
    hook._advisory_state_path('s1').write_bytes(b'\xff\xfe\x80 not utf-8')
    result = hook.run_hook('Stop', payload('Stop', session_id='s1'))
    assert result[1:] == ('', 0) and 'broken launch' in result[0]['systemMessage']
    assert hook.run_hook('Stop', payload('Stop', session_id='s1')) == ({}, '', 0)


# ---------------------------------------------------------------- workspace check

def start_payload(**extra):
    return {'hook_event_name': 'SessionStart', 'source': 'startup', 'cwd': '/workspace',
            'session_id': 'session-1', **extra}


def stop_payload(**extra):
    return {'hook_event_name': 'Stop', 'cwd': '/workspace', 'session_id': 'session-1', **extra}


ISSUE = {'file': 'src/demo/launch/demo.launch.py', 'line': 7, 'severity': 'error',
         'check': 'launch-executable', 'message': "executable 'other' is not a console script"}
SECOND = {'file': 'src/demo/setup.py', 'line': 1, 'severity': 'warning', 'check': 'install-rules',
          'message': 'launch/ is not installed'}
DEMO = {'package': 'demo', 'path': 'src/demo', 'fingerprint': 'aaaa', 'tests': None, 'workspace': '.',
        'same_name': []}
CHANGED = [dict(DEMO, fingerprint='bbbb')]  # the session has edited src/demo


def workspace(issues=(), packages=1, **changes):
    """What the workspace hook prints. One package, src/demo, unchanged unless the test says otherwise."""
    if packages == 1:
        changes.setdefault('package_state', [DEMO])
    changes.setdefault('not_searched', [])
    return completed(status='fail' if any(i['severity'] == 'error' for i in issues) else 'pass',
                     packages=packages, issues=list(issues), **changes)


@pytest.fixture
def state(monkeypatch, tmp_path):
    """A private cache directory, and a helper that runs one hook event against scripted reports."""
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.delenv(hook.WORKSPACE_ENV, raising=False)
    monkeypatch.delenv(hook.DISABLE_ENV, raising=False)

    def run(event, payload, *reports):
        # At Stop the changed-file check runs after the workspace check. A test that scripts
        # only the workspace report gets a changed-file check with nothing to say.
        scripted = list(reports)

        def answer(*_args, **_kwargs):
            item = scripted.pop(0) if scripted else completed()
            if isinstance(item, BaseException) or (isinstance(item, type) and issubclass(item, BaseException)):
                raise item
            return item
        calls = Mock(side_effect=answer)
        monkeypatch.setattr(hook.subprocess, 'run', calls)
        return hook.run_hook(event, payload), calls
    return run


def test_session_start_records_and_says_nothing(state):
    result, calls = state('SessionStart', start_payload(), workspace([ISSUE]))
    assert result == ({}, '', 0)
    args, kwargs = calls.call_args
    assert args[0][-1].endswith('/scripts/skill_workspace_hook.py') and args[0][1] == '-B'
    assert kwargs['timeout'] == 12 and 'shell' not in kwargs
    assert json.loads(kwargs['input'])['cwd'] == '/workspace'


BROKEN_MANIFEST = {'file': '/workspace/src/second/package.xml', 'line': 0, 'severity': 'error',
                   'message': 'Failed to parse package.xml: no element found'}


def changed_files(*issues):
    """What the changed-file check prints at Stop."""
    return completed(1 if issues else 0, status='fail' if issues else 'pass', issues=list(issues))


def test_handover_and_changed_file_check_are_returned_at_the_same_stop(state):
    # A repeated Stop is skipped, so the first one has to carry both checks.
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, error, status), calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=CHANGED),
                                           changed_files(BROKEN_MANIFEST))
    assert status == 0 and not error and set(output) == {'decision', 'reason', 'systemMessage'}
    assert output['decision'] == 'block'
    # the user is told as before, and the model is given the same text with the handover
    assert output['systemMessage'].startswith('ROS 2 validation: [error] /workspace/src/second/package.xml:0: ')
    assert "executable 'other' is not a console script" in output['reason']
    assert 'The check of the files this session changed also reports the following' in output['reason']
    assert output['reason'].endswith(
        '[error] /workspace/src/second/package.xml:0: Failed to parse package.xml: no element found')
    assert 'ROS 2 validation: ' not in output['reason']
    assert calls.call_count == 2
    assert 'decision' not in state('Stop', stop_payload(stop_hook_active=True))[0][0]


def test_handover_alone_is_unchanged_when_the_changed_files_are_clean(state):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=CHANGED),
                                              changed_files())
    assert set(output) == {'decision', 'reason'}
    assert 'files this session changed' not in output['reason']


def test_changed_file_check_alone_stays_advisory(state):
    state('SessionStart', start_payload(), workspace())
    result, _calls = state('Stop', stop_payload(), workspace(), changed_files(BROKEN_MANIFEST))
    output = result[0]
    assert set(output) == {'systemMessage'} and 'Failed to parse package.xml' in output['systemMessage']


def test_advise_mode_shows_both_checks_to_the_user(state, monkeypatch):
    monkeypatch.setenv(hook.WORKSPACE_ENV, 'advise')
    state('SessionStart', start_payload(), workspace([ISSUE]))
    result, _calls = state('Stop', stop_payload(), workspace([ISSUE]), changed_files(BROKEN_MANIFEST))
    output = result[0]
    assert set(output) == {'systemMessage'}
    assert 'Failed to parse package.xml' in output['systemMessage']
    assert "executable 'other' is not a console script" in output['systemMessage']


def test_a_changed_file_check_that_cannot_run_does_not_drop_the_handover(state):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=CHANGED),
                                              OSError('gone'))
    assert output['decision'] == 'block' and "executable 'other'" in output['reason']
    assert 'validator could not run' in output['systemMessage']


@pytest.mark.parametrize('source', ['resume', 'compact', 'fork'])
def test_session_in_progress_keeps_its_record(state, source):
    result, calls = state('SessionStart', start_payload(source=source))
    assert result == ({}, '', 0)
    calls.assert_not_called()


def test_session_start_failure_is_reported_as_skipped(state):
    result, _calls = state('SessionStart', start_payload(),
                           subprocess.CompletedProcess([], 0, 'not json', ''))
    assert set(result[0]) == {'systemMessage'}
    assert 'skipped: workspace check could not run' in result[0]['systemMessage']


def test_findings_are_handed_over_once(state):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, error, status), calls = state('Stop', stop_payload(), workspace([ISSUE, SECOND], package_state=CHANGED))
    assert status == 0 and not error and set(output) == {'decision', 'reason'}
    assert output['decision'] == 'block'
    reason = output['reason']
    assert reason.startswith('Before you finish: a static check of the ROS 2 workspace still reports')
    assert 'an addition to your own work, not a summary of it' in reason
    assert 'A request to fix or debug the code that names no file covers every finding you verify' in reason
    assert 'A request for one specific change does not: leave the other files alone' in reason
    assert "[error] src/demo/launch/demo.launch.py:7: executable 'other' is not a console script\n" in reason
    # The second finding appeared during the session and is marked as such.
    assert ('[warning] src/demo/setup.py:1: launch/ is not installed'
            ' (not reported when this conversation started)') in reason
    assert calls.call_count == 2  # the workspace check, then the changed-file check
    assert calls.call_args_list[1][0][0][-1].endswith('/scripts/skill_stop_hook.py')

    # The same findings are not handed over again; the ordinary Stop check runs instead.
    (output, _error, _status), calls = state('Stop', stop_payload(),
                                             workspace([ISSUE, SECOND], package_state=CHANGED), completed())
    assert output == {} and calls.call_count == 2
    assert calls.call_args[0][0][-1].endswith('/scripts/skill_stop_hook.py')


def test_only_new_findings_are_handed_over_later(state):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    state('Stop', stop_payload(), workspace([ISSUE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE, SECOND]))
    assert output['decision'] == 'block'
    assert 'demo/setup.py:1' in output['reason'] and 'demo.launch.py' not in output['reason']


def test_a_moved_line_is_the_same_finding(state):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    state('Stop', stop_payload(), workspace([ISSUE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([dict(ISSUE, line=9)]),
                                              completed())
    assert output == {}


def test_repeated_stop_never_continues_the_turn(state):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, _error, _status), calls = state('Stop', stop_payload(stop_hook_active=True))
    assert 'repeated Stop skipped' in output['systemMessage'] and 'decision' not in output
    calls.assert_not_called()


def test_a_session_that_changed_nothing_shows_the_findings_to_the_user_once(state):
    # What was there before, in a package the session did not touch, is not the
    # session's to fix: the user sees it once, and the turn is not continued for it.
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE]), completed())
    assert set(output) == {'systemMessage'}
    message = output['systemMessage']
    assert 'shown once, not handed to the model' in message and 'not a console script' in message
    assert 'not reported when this conversation started' not in message
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE]), completed())
    assert output == {}


def test_a_finding_shown_to_the_user_is_handed_over_once_its_package_changes(state):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    state('Stop', stop_payload(), workspace([ISSUE]), completed())
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=CHANGED))
    assert output['decision'] == 'block' and 'not a console script' in output['reason']
    assert 'not reported when this conversation started' not in output['reason']


def test_existing_new_and_changed_file_findings_at_one_stop(state):
    # Already there in an untouched package: to the user. New since the start:
    # to the model. The changed-file check: as without a handover.
    other = {'package': 'other', 'path': 'src/other', 'fingerprint': 'x', 'tests': None}
    old = dict(ISSUE, file='src/other/launch/demo.launch.py')
    state('SessionStart', start_payload(), workspace([old], packages=2, package_state=[DEMO, other]))
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([old, SECOND], packages=2, package_state=[DEMO, other]),
        changed_files(BROKEN_MANIFEST))
    assert output['decision'] == 'block'
    assert 'src/demo/setup.py:1: launch/ is not installed (not reported' in output['reason']
    assert 'src/other/launch' not in output['reason']
    assert 'Failed to parse package.xml' in output['reason']
    message = output['systemMessage']
    assert "src/other/launch/demo.launch.py:7: executable 'other'" in message
    assert 'Failed to parse package.xml' in message and 'src/demo/setup.py' not in message


def test_the_check_reads_where_the_session_started_not_where_cd_left_it(state, tmp_path, monkeypatch):
    monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    root = tmp_path / 'ws'
    inside = root / 'src' / 'one_package'
    inside.mkdir(parents=True)
    _result, calls = state('SessionStart', start_payload(cwd=str(root)), workspace([ISSUE]))
    assert calls.call_args_list[0][1]['env']['SKILL_WORKSPACE'] == str(root)
    # The model has changed directory into one package. A check of that
    # package alone would be handed over as if it were the workspace.
    _result, calls = state('Stop', stop_payload(cwd=str(inside)), workspace([ISSUE]))
    assert calls.call_args_list[0][1]['env']['SKILL_WORKSPACE'] == str(root)
    assert json.loads(calls.call_args[1]['input'])['cwd'] == str(inside)


def test_project_directory_is_used_when_there_is_no_record(state, tmp_path, monkeypatch):
    monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
    project = tmp_path / 'project'
    (project / 'src' / 'pkg').mkdir(parents=True)
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(project))
    _result, calls = state('Stop', stop_payload(cwd=str(project / 'src' / 'pkg')), workspace([ISSUE]))
    assert calls.call_args_list[0][1]['env']['SKILL_WORKSPACE'] == str(project)


@pytest.mark.parametrize('case', ['session left the recorded directory', 'recorded directory is gone',
                                  'record names no directory'])
def test_a_record_that_does_not_fit_is_not_used(state, tmp_path, monkeypatch, case):
    monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    root, other = tmp_path / 'ws', tmp_path / 'other'
    root.mkdir()
    other.mkdir()
    state('SessionStart', start_payload(cwd=str(root)), workspace([ISSUE]))
    if case == 'recorded directory is gone':
        root.rmdir()
    elif case == 'record names no directory':
        path = hook._workspace_state_path('session-1')
        path.write_text(json.dumps({'baseline': [], 'root': 5, 'shown': []}))
    _result, calls = state('Stop', stop_payload(cwd=str(other)), workspace([ISSUE]))
    assert calls.call_args_list[0][1]['env']['SKILL_WORKSPACE'] == str(other)


def test_an_explicit_workspace_is_left_alone(state, tmp_path, monkeypatch):
    monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path / 'chosen'))
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(tmp_path))
    _result, calls = state('Stop', stop_payload(cwd=str(tmp_path)), workspace([ISSUE]))
    assert calls.call_args_list[0][1]['env']['SKILL_WORKSPACE'] == str(tmp_path / 'chosen')


def test_session_without_a_record_is_handed_the_findings(state):
    # The plugin was enabled mid-session, or the session was resumed: no baseline.
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE]))
    assert output['decision'] == 'block'
    assert 'not reported when this conversation started' not in output['reason']


@pytest.mark.parametrize('session_id', [None, '', 'bad id with spaces', 7, 'x' * 65])
def test_without_a_usable_session_id_the_turn_is_never_continued(state, session_id):
    payload = stop_payload()
    if session_id is None:
        del payload['session_id']
    else:
        payload['session_id'] = session_id
    for _ in range(2):  # shown every time, because it cannot be remembered, but never a block
        (output, _error, _status), _calls = state('Stop', payload, workspace([ISSUE]))
        assert set(output) == {'systemMessage'} and 'not a console script' in output['systemMessage']


def test_unwritable_cache_never_continues_the_turn(state, monkeypatch, tmp_path):
    blocked = tmp_path / 'file'
    blocked.write_text('not a directory')
    monkeypatch.setenv('XDG_CACHE_HOME', str(blocked))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE]))
    assert set(output) == {'systemMessage'}


def test_symlinked_state_is_not_trusted(state, tmp_path):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    path = hook._workspace_state_path('session-1')
    real = tmp_path / 'elsewhere.json'
    real.write_text(json.dumps({'baseline': [], 'tree': 't0', 'shown': [hook._finding_key(ISSUE)]}))
    path.unlink()
    path.symlink_to(real)
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE]))
    assert 'not a console script' in output['systemMessage']  # shown, not hidden, and no block


@pytest.mark.parametrize('content', ['{broken', '[]', '{"shown": "all", "baseline": 5}'])
def test_corrupt_state_shows_the_findings(state, content):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    hook._workspace_state_path('session-1').write_text(content)
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE]))
    assert output['decision'] == 'block' and 'not a console script' in output['reason']


def test_advise_mode_shows_the_user_and_never_continues(state, monkeypatch):
    monkeypatch.setenv(hook.WORKSPACE_ENV, 'Advise')
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE, SECOND]))
    assert set(output) == {'systemMessage'} and 'launch/ is not installed' in output['systemMessage']


def test_off_mode_does_not_run_the_check(state, monkeypatch):
    monkeypatch.setenv(hook.WORKSPACE_ENV, 'off')
    result, calls = state('SessionStart', start_payload())
    assert result == ({}, '', 0)
    calls.assert_not_called()
    (output, _error, _status), calls = state('Stop', stop_payload(), completed())
    assert output == {} and calls.call_count == 1
    assert calls.call_args[0][0][-1].endswith('/scripts/skill_stop_hook.py')


@pytest.mark.parametrize('value', ['', 'handover', 'HANDOVER', 'something else'])
def test_handover_is_the_default_mode(monkeypatch, value):
    monkeypatch.setenv(hook.WORKSPACE_ENV, value)
    assert hook.workspace_mode() == 'handover'


@pytest.mark.parametrize('value,event', [('SessionStart', 'SessionStart'), ('stop', 'Stop'), ('all', 'Stop')])
def test_disabled_events_do_nothing(state, monkeypatch, value, event):
    monkeypatch.setenv(hook.DISABLE_ENV, value)
    payload = start_payload() if event == 'SessionStart' else stop_payload()
    result, calls = state(event, payload)
    assert result == ({}, '', 0)
    calls.assert_not_called()


def test_knowledge_only_installation_has_no_workspace_check(monkeypatch, tmp_path):
    monkeypatch.delenv(hook.DISABLE_ENV, raising=False)
    (tmp_path / 'INSTALL_PROVENANCE.json').write_text(json.dumps({'layout': 'knowledge-only'}))
    assert hook.hooks_disabled('SessionStart', root=tmp_path)


def test_directory_without_packages_is_left_to_the_ordinary_stop_check(state):
    (output, _error, _status), calls = state('Stop', stop_payload(), workspace([], packages=0), completed())
    assert output == {} and calls.call_count == 2


def test_a_search_cut_short_before_any_package_is_said_once(state):
    # An archive that sorts before src/ can use up the time: that is not "no package here".
    cut = workspace([], packages=0, checks_skipped=['time limit reached while looking for packages'])
    (output, _error, _status), calls = state('Stop', stop_payload(), cut, completed())
    assert set(output) == {'systemMessage'} and calls.call_count == 2
    assert 'partial and found no package' in output['systemMessage']
    assert 'time limit reached while looking for packages' in output['systemMessage']
    (output, _error, _status), _calls = state('Stop', stop_payload(), cut, completed())
    assert output == {}


def test_clean_workspace_is_left_to_the_ordinary_stop_check(state):
    (output, _error, _status), calls = state('Stop', stop_payload(), workspace([]), completed(
        issues=[{'file': 'a.launch.py', 'line': 1, 'severity': 'warning', 'message': 'changed file'}]))
    assert 'changed file' in output['systemMessage'] and calls.call_count == 2


@pytest.mark.parametrize('outcome', [
    subprocess.CompletedProcess([], 0, 'not json', ''),
    subprocess.CompletedProcess([], 0, json.dumps({'status': 'pass'}), ''),
    subprocess.CompletedProcess([], 0, json.dumps({'status': 'pass', 'issues': ['text'], 'checks_skipped': []}), ''),
    subprocess.TimeoutExpired('skill_workspace_hook.py', 12),
    OSError('no interpreter'),
])
def test_a_failed_check_is_said_not_swallowed(state, outcome):
    # An empty answer after a failure would read as "nothing left to hand over".
    (output, error, status), _calls = state('Stop', stop_payload(), outcome, completed())
    assert status == 0 and not error and 'decision' not in output
    assert 'skipped: workspace check could not run' in output['systemMessage']


def test_a_failed_check_does_not_hide_the_changed_file_advisory(state):
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), OSError('no interpreter'),
        completed(issues=[{'file': 'a.launch.py', 'line': 1, 'severity': 'warning', 'message': 'changed file'}]))
    message = output['systemMessage']
    assert 'changed file' in message and 'skipped: workspace check could not run (OSError)' in message


def test_partial_check_is_said_in_the_handover(state):
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(
        [ISSUE], checks_skipped=['time limit reached: 1 of 2 packages were checked']))
    assert 'Skipped: time limit reached: 1 of 2 packages were checked' in output['reason']


def test_handover_is_bounded(state):
    issues = [dict(ISSUE, message='finding %03d ' % number + 'x' * 600) for number in range(40)]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(issues))
    reason = output['reason']
    assert len(reason) <= len(hook.HANDOVER_PREFACE) + hook.HANDOVER_FEEDBACK
    assert reason.count('[error]') <= hook.HANDOVER_FINDINGS
    many = [dict(ISSUE, message='finding %03d' % number) for number in range(40)]
    (output, _error, _status), _calls = state('Stop', stop_payload(session_id='session-2'), workspace(many))
    assert output['reason'].count('[error]') == hook.HANDOVER_FINDINGS
    assert 'Additional findings omitted' in output['reason']


@pytest.mark.parametrize('extra', [{'source': 5}, {'cwd': ''}, {'cwd': 7}, {'hook_event_name': 'Stop'}])
def test_session_start_with_a_malformed_envelope_does_not_scan(state, extra):
    (output, error, status), calls = state('SessionStart', start_payload(**extra))
    assert status == 0 and not error and 'skipped' in output['systemMessage']
    calls.assert_not_called()


def test_handover_end_to_end(tmp_path, monkeypatch):
    from tests.test_workspace_checks import LAUNCH, make_package
    package = make_package(tmp_path / 'src', installed=(), files={
        'launch/demo.launch.py': LAUNCH.replace("executable='driver'", "executable='other'")})
    script = os.path.join(os.path.dirname(hook.__file__), 'claude_hook.py')
    env = {key: value for key, value in os.environ.items()
           if key not in (hook.DISABLE_ENV, hook.WORKSPACE_ENV, 'SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')}
    env['XDG_CACHE_HOME'] = str(tmp_path / 'cache')

    def run(event, cwd=package / 'demo', **extra):
        # From the second event on the shell sits inside the package, as after `cd`.
        payload = {'hook_event_name': event, 'cwd': str(cwd), 'session_id': 'end-to-end', **extra}
        done = subprocess.run([hook.sys.executable, '-B', script, event], capture_output=True, text=True,
                              env=env, input=json.dumps(payload), timeout=60)
        assert done.returncode == 0 and done.stderr == ''
        return json.loads(done.stdout)

    assert run('SessionStart', cwd=tmp_path, source='startup') == {}
    first = run('Stop')  # nothing changed: what was there is shown to the user only
    assert 'decision' not in first and "executable 'other'" in first['systemMessage']
    assert 'decision' not in run('Stop') and run('Stop') == {}
    # The session breaks something new, as a session that makes a package can.
    (package / 'demo' / 'driver.py').write_text(
        (package / 'demo' / 'driver.py').read_text().replace("'status', 10)", "'status')"))
    output = run('Stop')
    assert output['decision'] == 'block'
    assert 'create_publisher() is called without a QoS profile' in output['reason']
    assert 'not reported when this conversation started' in output['reason']
    # The package is the session's now, so what was shown to the user goes to the model too.
    assert "executable 'other'" in output['reason']
    assert 'decision' not in run('Stop', stop_hook_active=True)
    assert run('Stop') == {}


def test_tests_of_a_changed_package_end_to_end(tmp_path):
    from tests.test_workspace_checks import make_package
    package = make_package(tmp_path / 'src', files={'test/test_driver.py': 'def test_it():\n    assert True\n'})
    script = os.path.join(os.path.dirname(hook.__file__), 'claude_hook.py')
    env = {key: value for key, value in os.environ.items()
           if key not in (hook.DISABLE_ENV, hook.WORKSPACE_ENV, 'SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')}
    env['XDG_CACHE_HOME'] = str(tmp_path / 'cache')

    def run(event, **extra):
        payload = {'hook_event_name': event, 'cwd': str(tmp_path), 'session_id': 'tests-end-to-end', **extra}
        done = subprocess.run([hook.sys.executable, '-B', script, event], capture_output=True, text=True,
                              env=env, input=json.dumps(payload), timeout=60)
        assert done.returncode == 0 and done.stderr == ''
        return json.loads(done.stdout)

    assert run('SessionStart', source='startup') == {}
    assert 'decision' not in run('Stop')  # nothing changed, nothing reported
    driver = package / 'demo' / 'driver.py'
    driver.write_text(driver.read_text() + '\n# edited in the session\n')
    output = run('Stop')
    assert output['decision'] == 'block'
    assert ('demo: `cd src/demo && python3 -m pytest test -q` '
            '(in a built workspace: `colcon test --packages-select demo`)') in output['reason']
    assert 'leaves the shell in the package directory' in output['reason']
    driver.write_text(driver.read_text() + '# again\n')
    assert 'decision' not in run('Stop')  # named once


# ---------------------------------------------------------------- message conventions

def tool_payload(name, **tool_input):
    return {'hook_event_name': 'PreToolUse', 'tool_name': name, 'tool_input': tool_input,
            'cwd': '/workspace', 'session_id': 'session-1'}


CONVENTION = {'file': 'stop.py', 'line': 2, 'severity': 'info', 'category': 'convention',
              'key': 'sensor_msgs/LaserScan', 'message': 'sensor_msgs/LaserScan: ranges holds +inf'}


def test_message_convention_is_shown_once_per_session(state):
    write = tool_payload('Write', file_path='/workspace/stop.py', content='pass')
    (output, _error, _status), _calls = state('PreToolUse', write, completed(issues=[CONVENTION]))
    assert '[info] stop.py:2: sensor_msgs/LaserScan: ranges holds +inf' in (
        output['hookSpecificOutput']['additionalContext'])
    (output, _error, _status), _calls = state('PreToolUse', write, completed(issues=[CONVENTION]))
    assert output == {}
    other = dict(CONVENTION, key='sensor_msgs/Imu', message='sensor_msgs/Imu: a covariance')
    warning = {'file': 'stop.py', 'line': 9, 'severity': 'warning', 'message': 'time.sleep() inside a callback'}
    (output, _error, _status), _calls = state('PreToolUse', write, completed(issues=[CONVENTION, other, warning]))
    context = output['hookSpecificOutput']['additionalContext']
    assert 'sensor_msgs/Imu' in context and 'time.sleep()' in context and 'LaserScan' not in context


def test_convention_without_a_session_id_is_shown_each_time(state):
    write = tool_payload('Write', file_path='/workspace/stop.py', content='pass')
    del write['session_id']
    for _ in range(2):
        (output, _error, _status), _calls = state('PreToolUse', write, completed(issues=[CONVENTION]))
        assert 'LaserScan' in output['hookSpecificOutput']['additionalContext']


# ---------------------------------------------------------------- tests of changed packages

def states(fingerprint='aaaa', tests='src/demo/test', **extra):
    return [{'package': 'demo', 'path': 'src/demo', 'fingerprint': fingerprint, 'tests': tests, 'workspace': '.',
             'same_name': [], **extra}]


def test_changed_package_with_tests_that_were_not_run_is_handed_over_once(state):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    (output, error, status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')))
    assert status == 0 and not error and output['decision'] == 'block'
    reason = output['reason']
    assert reason.startswith('No test of these packages was run in this conversation. For each package below '
                             'that you changed')
    assert 'unless they would move connected hardware' in reason
    assert ('demo: `cd src/demo && python3 -m pytest test -q` (in a built workspace: '
            '`colcon test --packages-select demo`)') in reason
    assert 'static check' not in reason  # no finding, so no finding preface
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('cccc')),
                                              completed())
    assert output == {}


def test_tests_follow_the_findings_in_one_handover(state):
    state('SessionStart', start_payload(), workspace([ISSUE], package_state=states()))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=states('bbbb')))
    reason = output['reason']
    assert reason.index('Before you finish: a static check') < reason.index("executable 'other'") < reason.index(
        'No test of these packages was run in this conversation')


@pytest.mark.parametrize('command', [
    'python3 -m pytest src/demo/test -q', 'cd src/demo && pytest', 'colcon test --packages-select demo',
    'colcon  test', 'python -m unittest discover', 'launch_test src/demo/test/launch.py', 'py.test -x',
    'cd src/demo && python3 -m pytest test -q', '(cd src/demo && python3 -m pytest test -q 2>&1 | tail -5)',
    'python3 -m pytest src -q', 'python3 -m pytest src/demo/test/test_driver.py::test_it -k fast',
    'PYTHONPATH=src/demo timeout 120 python3 -m pytest src/demo/test', 'sudo -E env A=1 pytest src/demo',
    'colcon test --packages-select other demo --event-handlers console_direct+',
    'colcon build\ncolcon test --packages-up-to demo', 'cd /workspace/src/demo; python3.12 -m pytest',
    'colcon test --packages-skip other', 'colcon test --packages-select=demo --return-code-on-test-failure',
    'colcon test --event-handlers console_direct+ --pytest-args -k fast', 'pytest --ignore=src/other src',
    'python3 -m pytest -s src/demo/test', 'pytest --ignore src/demo/test/slow src/demo/test/test_driver.py',
    'echo start && /usr/bin/python3 -m pytest -o cache_dir=/tmp/c src/demo/test'])
def test_tests_the_session_ran_are_not_asked_for(state, command):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    state('PreToolUse', tool_payload('Bash', command=command), completed())
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')),
                                              completed())
    assert output == {}


@pytest.mark.parametrize('command', [
    'ls test', 'cat pytest.ini', 'colcon build', 'echo my-pytest-notes', 'grep unittests x',
    # the word is an argument, not the command
    'echo pytest', 'echo "done; pytest src/demo"', 'grep -rn pytest src/demo', 'pip install pytest',
    'which pytest colcon', 'cat notes | grep unittest', 'colcon test-result --verbose', 'python3 -m pip show pytest',
    # a test command that reaches another package only
    'python3 -m pytest src/other/test -q', 'cd src/other && python3 -m pytest test -q',
    'colcon test --packages-select other', 'cd /elsewhere && pytest', 'launch_test test/launch.py',
    # a line that cannot be split into words is not read
    'pytest "src/demo',
    # collecting or listing runs no test
    'pytest --collect-only src/demo/test', 'python3 -m pytest --co -q', 'cd src/demo && pytest --collect-only -q',
    'pytest --help', 'python3 -m pytest --version', 'pytest --fixtures src/demo/test', 'pytest --setup-plan',
    'colcon test --help', 'python3 -m unittest -h',
    # the package is left out of the run
    'colcon test --packages-skip demo', 'colcon test --packages-skip other demo',
    'colcon test --packages-skip=demo', 'python3 -m pytest --ignore=src/demo', 'pytest --ignore src/demo/test src',
    'pytest --ignore=src', 'pytest --ignore-glob="*demo*"',
    # a selection that is not worked out leaves the tests asked for
    'colcon test --packages-select-regex "de.*"', 'colcon test --packages-skip-regex other',
    'colcon test --packages-select-by-dep rclpy', 'colcon test --base-paths src/other',
    'colcon test --packages-select-test-failures'])
def test_other_commands_are_not_a_test_run(state, command):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    state('PreToolUse', tool_payload('Bash', command=command), completed())
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')))
    assert output['decision'] == 'block'


def test_a_test_run_of_one_package_leaves_the_other_asked_for(state):
    both = states() + [{'package': 'other', 'path': 'src/other', 'fingerprint': 'x', 'tests': 'src/other/test'}]
    state('SessionStart', start_payload(), workspace(packages=2, package_state=both))
    state('PreToolUse', tool_payload('Bash', command='cd src/other && python3 -m pytest test -q'), completed())
    now = [dict(both[0], fingerprint='bbbb'), dict(both[1], fingerprint='y')]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(packages=2, package_state=now))
    assert 'demo: `cd src/demo && python3 -m pytest test -q`' in output['reason']
    assert 'other:' not in output['reason']


def test_the_record_of_an_earlier_release_still_counts(state):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    hook._log_append(hook._session_log(stop_payload(), '.tests'), ['run'])
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')),
                                              completed())
    assert output == {}


@pytest.mark.parametrize('line', ['not json', '{"kind": "pytest"}', '[1, 2]', '{"kind": 3, "args": 4}'])
def test_a_damaged_record_is_not_a_test_run(state, line):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    hook._log_append(hook._session_log(stop_payload(), '.tests'), [line])
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')))
    assert output['decision'] == 'block'


def test_test_commands_are_read_with_the_directory_a_cd_leaves():
    runs = hook.test_runs('cd src/demo && ls; cd test\npytest -q . ; cd /tmp && echo pytest', '/workspace')
    assert runs == [{'cwd': '/workspace/src/demo/test', 'kind': 'pytest', 'args': ['-q', '.']}]
    assert hook.test_runs('pytest', None) == [{'cwd': None, 'kind': 'pytest', 'args': []}]
    assert hook.test_runs('', '/workspace') == [] and hook.test_runs('timeout 30', '/workspace') == []


@pytest.mark.parametrize('at_start,at_stop', [
    (states(), states()),                                   # nothing changed
    (states(tests=None), states('bbbb', tests=None)),       # changed, no tests of its own
    ([], states('bbbb')[:0]),                               # no package
])
def test_unchanged_or_untested_packages_are_left_alone(state, at_start, at_stop):
    state('SessionStart', start_payload(), workspace(package_state=at_start))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=at_stop), completed())
    assert output == {}


def test_a_package_made_in_the_session_counts_as_changed(state):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    made = states() + [{'package': 'extra', 'path': 'src/extra', 'fingerprint': 'dddd', 'tests': 'src/extra/test'}]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(packages=2, package_state=made))
    assert 'extra: `cd src/extra && python3 -m pytest test -q`' in output['reason']
    assert 'demo:' not in output['reason']


def test_without_the_record_from_the_start_nothing_is_claimed(state):
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')),
                                              completed())
    assert output == {}


@pytest.mark.parametrize('entry', [
    'demo', {'package': 'demo'},
    {'package': 'demo; rm -rf /', 'path': 'src/demo', 'fingerprint': 'b', 'tests': 'src/demo/test'},
    {'package': 'demo', 'path': '../outside', 'fingerprint': 'b', 'tests': 'src/demo/test'},
    {'package': 'demo', 'path': 'src/demo', 'fingerprint': 'b', 'tests': 'src/demo/test`; reboot`'},
    {'package': 'demo', 'path': 'src/demo', 'fingerprint': 'b', 'tests': '../../etc'},
    {'package': 'demo', 'path': 'src/demo', 'fingerprint': 7, 'tests': 'src/demo/test'},
])
def test_malformed_package_states_never_reach_the_model(state, entry):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=[entry]), completed())
    assert output == {}


def test_only_a_few_packages_are_named(state):
    def many(fingerprint):
        return [{'package': 'p%d' % n, 'path': 'src/p%d' % n, 'fingerprint': fingerprint,
                 'tests': 'src/p%d/test' % n} for n in range(8)]
    state('SessionStart', start_payload(), workspace(packages=8, package_state=many('a')))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(packages=8, package_state=many('b')))
    assert output['reason'].count('python3 -m pytest') == 5
    assert 'and 3 more packages with tests' in output['reason']
    # The three that were not named are named at the next Stop, not taken as named.
    assert stored()['tests_shown'] == ['src/p%d' % n for n in range(5)]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(packages=8, package_state=many('c')))
    assert [n for n in range(8) if 'p%d: `cd src/p%d' % (n, n) in output['reason']] == [5, 6, 7]


@pytest.mark.parametrize('path,tests,expected', [
    ('src/demo', 'src/demo/test', 'cd src/demo && python3 -m pytest test -q'),
    ('demo', 'demo/tests', 'cd demo && python3 -m pytest tests -q'),
    ('src/group/demo', 'src/group/demo/test/unit', 'cd src/group/demo && python3 -m pytest test/unit -q'),
    # tests that are not below the package are named as they are, from the workspace root
    ('src/demo', 'src/demo_test', 'python3 -m pytest src/demo_test -q'),
    ('src/demo', 'src/demo', 'python3 -m pytest src/demo -q'),
    ('src/demo', 'elsewhere/test', 'python3 -m pytest elsewhere/test -q'),
])
def test_pytest_is_started_in_the_package_directory(path, tests, expected):
    assert hook.pytest_command(path, tests) == expected


def test_advise_mode_names_the_tests_to_the_user(state, monkeypatch):
    monkeypatch.setenv(hook.WORKSPACE_ENV, 'advise')
    state('SessionStart', start_payload(), workspace(package_state=states()))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')))
    assert set(output) == {'systemMessage'}
    assert 'cd src/demo && python3 -m pytest test -q` (in a built workspace' in output['systemMessage']


def test_package_of_a_finding_handed_over_now_is_named_before_it_is_changed(state):
    # The turn continues once: the tests of what is about to be fixed go into the same handover.
    state('SessionStart', start_payload(), workspace([], package_state=states()))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=states()))
    assert "executable 'other'" in output['reason']
    assert 'demo: `cd src/demo && python3 -m pytest test -q`' in output['reason']


def test_changed_packages_are_named_before_those_only_about_to_change(state):
    both = states() + [{'package': 'other', 'path': 'src/other', 'fingerprint': 'x', 'tests': 'src/other/test'}]
    state('SessionStart', start_payload(), workspace([], packages=2, package_state=both))
    now = [dict(both[0]), dict(both[1], fingerprint='y')]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], packages=2, package_state=now))
    reason = output['reason']
    assert reason.index('other: `cd src/other && python3 -m pytest') < reason.index('demo: `cd src/demo')


# ---------------------------------------------------------------- partial starts and earlier records

OTHER = {'package': 'other', 'path': 'src/other', 'fingerprint': 'x', 'tests': 'src/other/test'}


def stored(payload=None):
    return json.loads(hook._workspace_state_path((payload or stop_payload())['session_id']).read_text())


@pytest.mark.parametrize('note', [
    'time limit reached: 1 of 2 packages were checked',
    'more than 200 packages: only the first 200 were checked; not checked: 309 in artifacts/',
    'big: more than 300 files, not all were read',
    '3 further findings are not listed',
    '1 file could not be read or parsed, so what it declares was not checked: src/x/package.xml (not valid UTF-8)',
])
def test_a_partial_start_calls_nothing_new(state, note):
    # What the start did not list may have been there all along: no finding is
    # called new, no package counts as made in the session, and nothing is held
    # against a package the session did not change.
    state('SessionStart', start_payload(), workspace([ISSUE], checks_skipped=[note]))
    assert stored()['baseline_complete'] is False
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([ISSUE, SECOND], packages=2, package_state=[DEMO, OTHER]), completed())
    assert set(output) == {'systemMessage'}
    message = output['systemMessage']
    assert 'not reported when this conversation started' not in message
    assert 'src/demo/setup.py:1' in message and 'other:' not in message


def test_a_partial_start_still_tells_a_changed_package(state):
    # An archive that fills the package limit leaves the start partial; the
    # sources the session edits were still listed whole at both ends.
    note = 'more than 200 packages: only the first 200 were checked'
    state('SessionStart', start_payload(), workspace([ISSUE], packages=2, package_state=[DEMO, OTHER],
                                                     checks_skipped=[note]))
    changed = [dict(DEMO, fingerprint='bbbb', tests='src/demo/test'), OTHER]
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([ISSUE, SECOND], packages=2, package_state=changed, checks_skipped=[note]))
    reason = output['reason']
    assert output['decision'] == 'block'
    assert "src/demo/launch/demo.launch.py:7: executable 'other'" in reason and 'src/demo/setup.py:1' in reason
    assert 'not reported when this conversation started' not in reason
    assert 'demo: `cd src/demo && python3 -m pytest test -q`' in reason and 'other:' not in reason
    assert 'Skipped: more than 200 packages' in reason


def test_a_package_listed_at_one_end_only_is_neither_changed_nor_unchanged(state):
    # src/demo had too many files at the start: no fingerprint, so no comparison.
    state('SessionStart', start_payload(), workspace([ISSUE], package_state=[],
                                                     checks_skipped=['demo: more than 300 files, not all were read']))
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([ISSUE], package_state=[dict(DEMO, tests='src/demo/test')]), completed())
    assert set(output) == {'systemMessage'} and 'pytest' not in output['systemMessage']


def test_a_partial_stop_with_nothing_to_hand_over_is_said_once(state):
    note = 'time limit reached: QoS declarations were only partly compared, and none is reported'
    state('SessionStart', start_payload(), workspace())
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(checks_skipped=[note]), completed())
    assert set(output) == {'systemMessage'} and 'Skipped: ' + note in output['systemMessage']
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(checks_skipped=[note]), completed())
    assert output == {}


def test_a_note_on_packages_of_one_name_is_not_a_partial_check(state):
    note = "package name 'demo' is used by 2 directories (src/demo, archive/demo): colcon refuses ..."
    state('SessionStart', start_payload(), workspace(checks_skipped=[note]))
    assert stored()['baseline_complete'] is True
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([SECOND], checks_skipped=[note]))
    assert 'src/demo/setup.py:1: launch/ is not installed (not reported' in output['reason']


def legacy_record(**changes):
    """A record as 1.10.0 wrote it: keys from paths below the package's parent, no key_version."""
    old_issue = dict(ISSUE, file='demo/launch/demo.launch.py')
    record = {'baseline': [hook._finding_key(old_issue), hook._finding_key(ISSUE)],
              'packages': {'src/demo': 'aaaa'}, 'root': '/workspace',
              'shown': [hook._finding_key(old_issue), hook._finding_key(ISSUE)], 'advised': []}
    record.update(changes)
    path = hook._workspace_state_path('session-1')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))
    return path


def test_a_record_of_1_10_0_carries_no_finding_over(state):
    # The old keys do not say which copy of a package a finding came from, so a
    # finding they list is shown to the user once more instead of being hidden.
    legacy_record()
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE, SECOND]), completed())
    assert set(output) == {'systemMessage'}
    message = output['systemMessage']
    assert "src/demo/launch/demo.launch.py:7: executable 'other'" in message and 'src/demo/setup.py:1' in message
    assert 'not reported when this conversation started' not in message
    record = stored()
    assert record['key_version'] == hook.KEY_VERSION and record['baseline_complete'] is False
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE, SECOND]), completed())
    assert output == {}


def test_a_record_of_1_10_0_still_tells_a_changed_package(state):
    legacy_record()
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=CHANGED))
    assert output['decision'] == 'block' and "executable 'other'" in output['reason']
    assert 'not reported when this conversation started' not in output['reason']


def test_what_a_limit_cut_off_is_given_at_the_next_stop(state):
    many = [dict(ISSUE, message='finding %03d' % number) for number in range(30)]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(many))
    first = output['reason']
    assert first.count('[error]') == hook.HANDOVER_FINDINGS and hook.OMITTED in first
    assert len(stored()['shown']) == hook.HANDOVER_FINDINGS
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(many))
    second = output['reason']
    assert second.count('[error]') == 30 - hook.HANDOVER_FINDINGS and hook.OMITTED not in second
    assert 'finding 029' in second and 'finding 000' not in second


def test_what_the_user_was_not_shown_is_not_recorded_as_shown(state):
    many = [dict(ISSUE, message='finding %03d ' % number + 'y' * 300) for number in range(30)]
    state('SessionStart', start_payload(), workspace(many))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(many), completed())
    message = output['systemMessage']
    given = message.count('[error]')
    assert 0 < given < 30 and hook.OMITTED in message
    assert len(stored()['advised']) == given
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(many), completed())
    assert 'finding %03d' % given in output['systemMessage'] and 'finding 000' not in output['systemMessage']


def test_one_finding_in_several_places_is_one_line(state):
    issues = [ISSUE, dict(ISSUE, line=12), dict(ISSUE, line=3)]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(issues))
    assert output['reason'].count("executable 'other'") == 1
    assert "is not a console script (3 places: lines 3, 7, 12)" in output['reason']


def test_copies_of_a_package_are_told_apart(state):
    # The same text in an archived copy is another finding: its record does not hide the source's.
    archived = [{'package': 'demo', 'path': 'archive/demo', 'fingerprint': 'z', 'tests': 'archive/demo/test',
                 'workspace': '.', 'same_name': ['src/demo']}]
    copy = dict(ISSUE, file='archive/demo/launch/demo.launch.py')
    both = [dict(DEMO, tests='src/demo/test', same_name=['archive/demo'])] + archived
    state('SessionStart', start_payload(), workspace([copy], packages=2, package_state=both))
    changed = [dict(both[0], fingerprint='bbbb')] + archived
    now = workspace([copy, ISSUE], packages=2, package_state=changed)
    (output, _error, _status), _calls = state('Stop', stop_payload(), now)
    reason = output['reason']
    assert 'src/demo/launch/demo.launch.py:7' in reason and 'archive/demo' not in reason
    # two packages named demo: colcon cannot select one of them by name
    assert 'demo: `cd src/demo && python3 -m pytest test -q`' in reason and 'colcon test' not in reason
    assert "archive/demo/launch/demo.launch.py:7" in output['systemMessage']


@pytest.mark.parametrize('file,paths,expected', [
    ('src/a/b/x.py', ['src/a', 'src/a/b'], 'src/a/b'),
    ('src/ab/x.py', ['src/a'], None),
    ('src/a', ['src/a'], 'src/a'),
    ('pkg/x.py', ['.'], '.'),
    ('src/a/x.py', ['.', 'src/a'], 'src/a'),
    (None, ['src/a'], None),
])
def test_a_finding_belongs_to_the_package_with_the_longest_path(file, paths, expected):
    assert hook.package_of(file, paths) == expected


@pytest.mark.parametrize('report,partial', [
    ({'packages': 1, 'checks_skipped': [], 'package_state': [DEMO]}, False),
    ({'packages': 1, 'checks_skipped': [], 'package_state': []}, True),
    ({'packages': 0, 'checks_skipped': [], 'package_state': []}, False),
    ({'packages': 1, 'checks_skipped': ["package name 'demo' is used by 2 directories"], 'package_state': [DEMO]},
     False),
    ({'packages': 1, 'checks_skipped': ['qos: PyYAML is not installed'], 'package_state': [DEMO]}, False),
])
def test_what_makes_a_report_partial(report, partial):
    assert hook.report_is_partial(report) is partial


def test_notes_that_do_not_fit_wait_for_a_later_stop(state):
    notes = ['1 file could not be read or parsed, so what it declares was not checked: src/p%02d/' % n
             + 'z' * 300 + '.py (not valid UTF-8)' for n in range(14)]
    state('SessionStart', start_payload(), workspace([SECOND]))  # already there: shown to the user
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([SECOND], checks_skipped=notes),
                                              completed())
    first = output['systemMessage']
    given = [note for note in notes if note in first]
    assert 0 < len(given) < len(notes) and len(first) <= len('ROS 2 validation: ') + hook.MAX_FEEDBACK
    assert all(('Skipped: ' + note) in first for note in given)  # whole lines only
    assert len(stored()['skipped_shown']) == len(given)
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([SECOND], checks_skipped=notes),
                                              completed())
    assert notes[len(given)] in output['systemMessage'] and notes[0] not in output['systemMessage']


def test_a_note_too_long_for_the_room_is_shortened_and_the_next_comes_later(state):
    long = ('5 files could not be read or parsed, so what they declare was not checked: '
            + ', '.join('src/demo/demo/' + 'v' * 300 + '%d.py (not valid UTF-8)' % n for n in range(5)))
    short = 'time limit reached: 1 of 2 packages were checked'
    assert len(long) > hook.NOTES_ROOM
    state('SessionStart', start_payload(), workspace([]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([], checks_skipped=[long, short]),
                                              completed())
    first = output['systemMessage']
    assert 'Skipped: ' + long[:100] in first and long not in first and first.endswith(' ...')
    assert len(stored()['skipped_shown']) == 1
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([], checks_skipped=[long, short]),
                                              completed())
    assert output['systemMessage'].endswith('Skipped: ' + short) and long[:100] not in output['systemMessage']


def test_advice_holds_the_notes_after_long_tests_whole(state, monkeypatch):
    monkeypatch.setenv('ROS2_SKILL_WORKSPACE', 'advise')
    monkeypatch.setattr(hook, '_tests_text', lambda untested, report, root=None: hook.HANDOVER_TESTS + 'x' * 2500)
    monkeypatch.setattr(hook, 'untested_packages', lambda *args: [('src/demo', 'demo', 'test')])
    notes = ['1 file could not be read or parsed, so what it declares was not checked: src/p%02d/' % n
             + 'z' * 200 + '.py (not valid UTF-8)' for n in range(7)]
    state('SessionStart', start_payload(), workspace([]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([], checks_skipped=notes),
                                              completed())
    message = output['systemMessage']
    assert len(message) < len('ROS 2 validation: ') + hook.MAX_FEEDBACK
    given = [note for note in notes if note in message]
    assert 0 < len(given) < len(notes) and len(stored()['skipped_shown']) == len(given)
    assert all(('Skipped: ' + note) in message for note in given)


@pytest.mark.parametrize('tests', [0, 2000, 2600, 3000])
def test_one_message_holds_its_notes_whole_beside_findings_and_tests(state, monkeypatch, tests):
    monkeypatch.setenv('ROS2_SKILL_WORKSPACE', 'advise')
    if tests:
        monkeypatch.setattr(hook, '_tests_text', lambda untested, report, root=None: hook.HANDOVER_TESTS + 'x' * tests)
        monkeypatch.setattr(hook, 'untested_packages', lambda *args: [('src/demo', 'demo', 'test')])
    notes = ['1 file could not be read or parsed, so what it declares was not checked: src/p%02d/' % n
             + 'z' * 200 + '.py (not valid UTF-8)' for n in range(7)]
    many = [dict(ISSUE, message='finding %03d ' % number + 'x' * 250) for number in range(24)]
    state('SessionStart', start_payload(), workspace([]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(many, checks_skipped=notes),
                                              completed())
    message = output['systemMessage']
    assert len(message) < len('ROS 2 validation: ') + hook.MAX_FEEDBACK
    given = [note for note in notes if ('Skipped: ' + note) in message]
    shortened = [note for note in notes if ('Skipped: ' + note[:85]) in message and note not in given]
    assert len(shortened) <= 1 and not (given and shortened)  # only a lone first note is shortened
    assert len(stored()['skipped_shown']) == len(given + shortened) > 0


def test_a_finding_too_long_for_the_handover_leaves_the_notes_whole(state, monkeypatch):
    monkeypatch.setattr(hook, 'HANDOVER_FEEDBACK', 400)
    notes = ['1 file could not be read or parsed, so what it declares was not checked: src/p%02d/' % n
             + 'z' * 200 + '.py (not valid UTF-8)' for n in range(7)]
    state('SessionStart', start_payload(), workspace([]))
    long = dict(ISSUE, message='x' * 3000)
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([long], checks_skipped=notes),
                                              completed())
    message = output['systemMessage']
    assert 'decision' not in output and len(message) < len('ROS 2 validation: ') + hook.MAX_FEEDBACK
    given = [note for note in notes if ('Skipped: ' + note) in message]
    assert given and len(stored()['skipped_shown']) == len(given)


def test_an_unwritable_cache_sizes_the_list_for_one_message(state, monkeypatch):
    monkeypatch.setattr(hook, '_write_workspace_state', lambda path, record: False)
    many = [dict(ISSUE, message='finding %03d ' % number + 'x' * 250) for number in range(24)]
    note = 'time limit reached: 1 of 2 packages were checked'
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(many, checks_skipped=[note]),
                                              completed())
    message = output['systemMessage']
    assert 'decision' not in output and len(message) <= len('ROS 2 validation: ') + hook.MAX_FEEDBACK
    assert hook.OMITTED in message and message.endswith('Skipped: ' + note)


# --- several workspaces in one tree (contract 1.9.0) --------------------------------------------------------------

def unit_state(path, workspace, same=(), fingerprint='aaaa'):
    return {'package': 'demo', 'path': path, 'fingerprint': fingerprint, 'tests': path + '/test',
            'workspace': workspace, 'same_name': list(same) if same is not None else None}


def two_worktrees(fingerprint='aaaa'):
    return [unit_state('ws_a/src/demo', 'ws_a', ['ws_b/src/demo'], fingerprint),
            unit_state('ws_b/src/demo', 'ws_b', ['ws_a/src/demo'], fingerprint)]


@pytest.mark.parametrize('command,asked', [
    # started in ws_a, colcon finds ws_a/src/demo only
    ('cd ws_a && colcon test --packages-select demo', ['ws_b']),
    ('cd ws_a && colcon test', ['ws_b']),
    ('cd ws_b/src/demo && python3 -m pytest test -q', ['ws_a']),
    # started above both, the name is used twice: colcon selects neither
    ('colcon test --packages-select demo', ['ws_a', 'ws_b']),
    ('colcon test', ['ws_a', 'ws_b']),
    # two kinds of selection: which packages colcon takes needs the dependency graph
    ('cd ws_a && colcon test --packages-select demo --packages-up-to other', ['ws_a', 'ws_b']),
    # started outside the checked tree
    ('cd .. && colcon test', ['ws_a', 'ws_b']),
])
def test_a_colcon_run_reaches_only_the_workspace_it_was_started_in(state, tmp_path, command, asked):
    root = tmp_path / 'tree'
    root.mkdir()
    start, stop = start_payload(cwd=str(root)), stop_payload(cwd=str(root))
    report = {'root': str(root), 'package_state': two_worktrees(), 'packages': 2}
    state('SessionStart', start, workspace(**report))
    tool = dict(tool_payload('Bash', command=command), cwd=str(root))
    state('PreToolUse', tool, completed())
    changed = workspace(**dict(report, package_state=two_worktrees('bbbb')))
    (output, _error, _status), _calls = state('Stop', stop, changed, completed())
    lines = [line for line in output.get('reason', '').splitlines() if line.startswith('demo: ')]
    assert sorted(line.split('`')[1].split('/')[0].split()[-1] for line in lines) == asked
    # each copy is unique in its own workspace: colcon is named started there
    for line in lines:
        unit = line.split('`')[1].split('/')[0].split()[-1]
        assert f'(in a built workspace: `cd {unit} && colcon test --packages-select demo`)' in line


def test_a_copy_without_a_state_still_stops_colcon_from_selecting_by_name(state, tmp_path):
    # ws_b/src/demo has too many files and no state, but the hook lists it as a copy
    root = tmp_path / 'tree'
    root.mkdir()
    only = [unit_state('ws_a/src/demo', 'ws_a', ['ws_b/src/demo'])]
    report = {'root': str(root), 'packages': 2}
    state('SessionStart', start_payload(cwd=str(root)), workspace(package_state=only, **report))
    state('PreToolUse', dict(tool_payload('Bash', command='colcon test'), cwd=str(root)), completed())
    changed = [dict(only[0], fingerprint='bbbb')]
    (output, _error, _status), _calls = state('Stop', stop_payload(cwd=str(root)),
                                              workspace(package_state=changed, **report), completed())
    assert 'demo: `cd ws_a/src/demo && python3 -m pytest test -q`' in output['reason']


@pytest.mark.parametrize('same,unsearched', [(None, []), ([], None), ([], ['ws_a/src/old'])])
def test_what_is_not_known_keeps_the_tests_asked_for(state, tmp_path, same, unsearched):
    root = tmp_path / 'tree'
    root.mkdir()
    one = [unit_state('ws_a/src/demo', 'ws_a', same)]
    extra = {'root': str(root)} if unsearched is None else {'root': str(root), 'not_searched': unsearched}
    start = workspace(package_state=one, **extra)
    if unsearched is None:
        json_report = json.loads(start.stdout)
        json_report.pop('not_searched')
        start = subprocess.CompletedProcess([], 0, json.dumps(json_report), '')
    state('SessionStart', start_payload(cwd=str(root)), start)
    state('PreToolUse', dict(tool_payload('Bash', command='cd ws_a && colcon test'), cwd=str(root)), completed())
    changed = json.loads(start.stdout)
    changed['package_state'] = [dict(one[0], fingerprint='bbbb')]
    (output, _error, _status), _calls = state('Stop', stop_payload(cwd=str(root)),
                                              subprocess.CompletedProcess([], 0, json.dumps(changed), ''),
                                              completed())
    assert 'demo: `cd ws_a/src/demo && python3 -m pytest test -q`' in output['reason']
    assert 'colcon test --packages-select' not in output['reason']


def test_a_report_of_contract_1_8_0_is_read_without_the_new_fields(state):
    old = [{'package': 'demo', 'path': 'src/demo', 'fingerprint': 'aaaa', 'tests': 'src/demo/test'}]
    state('SessionStart', start_payload(), completed(packages=1, package_state=old))
    state('PreToolUse', tool_payload('Bash', command='colcon test --packages-select demo'), completed())
    changed = [dict(old[0], fingerprint='bbbb')]
    (output, error, status), _calls = state('Stop', stop_payload(), completed(packages=1, package_state=changed),
                                            completed())
    assert status == 0 and not error
    # nothing says colcon reached it: its tests are asked for, without a colcon command
    assert 'demo: `cd src/demo && python3 -m pytest test -q`' in output['reason']
    assert 'colcon test' not in output['reason']


def test_a_cwd_that_is_not_known_does_not_count_as_a_colcon_run():
    place = ('.', [])
    run = json.dumps({'kind': 'colcon', 'args': [], 'cwd': None})
    assert not hook._covers(run, '/ws', 'src/demo', 'demo', 'src/demo/test', place, [])
    run = json.dumps({'kind': 'colcon', 'args': [], 'cwd': '/ws'})
    assert hook._covers(run, '/ws', 'src/demo', 'demo', 'src/demo/test', place, [])
    assert not hook._covers(run, '/ws', 'src/demo', 'demo', 'src/demo/test', None, [])


@pytest.mark.parametrize('args,selected', [
    (['--packages-select', 'demo'], True), (['--packages-select', 'demo', 'other'], True),
    (['--packages-select', 'demo', '--packages-up-to', 'other'], False),
    (['--packages-up-to', 'demo', '--packages-above', 'demo'], False),
    (['--packages-select', 'demo', '--packages-skip', 'other'], True),
    (['--packages-select', 'demo', '--packages-skip', 'demo'], False),
])
def test_colcon_selections_are_combined_as_colcon_combines_them(args, selected):
    assert hook._colcon_selects(args, 'demo') is selected


def test_a_path_with_spaces_is_kept_and_quoted(state, tmp_path):
    root = tmp_path / 'my tree'
    root.mkdir()
    spaced = [unit_state('ws a/src/demo', 'ws a')]
    report = {'root': str(root)}
    state('SessionStart', start_payload(cwd=str(root)), workspace(package_state=spaced, **report))
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(cwd=str(root)),
        workspace(package_state=[dict(spaced[0], fingerprint='bbbb')], **report), completed())
    assert ("demo: `cd 'ws a/src/demo' && python3 -m pytest test -q` (in a built workspace: "
            "`cd 'ws a' && colcon test --packages-select demo`)") in output['reason']


@pytest.mark.parametrize('path', ['src/demo`x`', 'src/$(x)', 'src/a;b', "src/'a", '-rf', ' src', '/abs', 'a/../b',
                                  'src/a\nb', 'C:/x'])
def test_a_path_that_would_change_the_command_is_dropped(path):
    assert not hook._relative_path(path)


def test_commands_name_the_checked_root_when_it_is_not_the_sessions(state, tmp_path, monkeypatch):
    session, checked = tmp_path / 'session', tmp_path / 'elsewhere ws'
    session.mkdir()
    checked.mkdir()
    one = [unit_state('src/demo', '.')]
    state('SessionStart', start_payload(cwd=str(session)), workspace(package_state=one, root=str(checked)))
    state('PreToolUse', dict(tool_payload('Bash', command='cd src/demo && python3 -m pytest test -q'),
                             cwd=str(session)), completed())  # the session's own src/demo, not the checked one
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(cwd=str(session)),
        workspace(package_state=[dict(one[0], fingerprint='bbbb')], root=str(checked)), completed())
    folder = shlex_quote(str(checked / 'src' / 'demo'))
    assert f'demo: `cd {folder} && python3 -m pytest test -q`' in output['reason']
    assert f'`cd {shlex_quote(str(checked))} && colcon test --packages-select demo`' in output['reason']


def shlex_quote(text):
    import shlex
    return shlex.quote(text)


EXTERNAL = dict(ISSUE, file='src/third_party/lib/launch/x.launch.py', message='external finding')


def test_external_findings_follow_the_workspaces_own_under_a_heading(state):
    own = dict(SECOND, message='own finding')
    state('SessionStart', start_payload(), workspace([EXTERNAL, own]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([EXTERNAL, own]), completed())
    message = output['systemMessage']
    assert message.index('own finding') < message.index(hook.EXTERNAL_HEAD) < message.index('external finding')


def test_no_heading_without_external_findings(state):
    state('SessionStart', start_payload(), workspace([SECOND]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([SECOND]), completed())
    assert hook.EXTERNAL_HEAD not in output['systemMessage']


def test_the_heading_is_not_left_alone_when_its_finding_does_not_fit():
    groups = hook._grouped([dict(SECOND, message='own'), dict(EXTERNAL, severity='warning', message='x' * 500)])
    lines, given = hook._finding_lines(groups, None, 10, 200, hook._external())
    assert hook.EXTERNAL_HEAD not in lines and len(given) == 1 and lines[-1] == hook.OMITTED


def test_an_external_finding_the_session_changed_still_goes_to_the_model(state):
    third = {'package': 'lib', 'path': 'src/third_party/lib', 'fingerprint': 'aaaa', 'tests': None,
             'workspace': '.', 'same_name': []}
    state('SessionStart', start_payload(), workspace([EXTERNAL], packages=2, package_state=[DEMO, third]))
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([EXTERNAL], packages=2, package_state=[DEMO, dict(third, fingerprint='b')]),
        completed())
    assert 'external finding' in output['reason']


def test_a_held_external_error_is_handed_over_before_the_workspaces_own_warnings(state):
    # More held findings than a handover takes: the error goes first, though
    # the report lists findings in external code last.
    own = [dict(SECOND, message=f'own warning {number}') for number in range(hook.HANDOVER_FINDINGS + 2)]
    state('SessionStart', start_payload(), workspace([]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(own + [EXTERNAL]), completed())
    reason = output['reason']
    assert 'external finding' in reason
    assert reason.index('external finding') < reason.index('own warning 0')
    assert 'own warning %d' % (hook.HANDOVER_FINDINGS + 1) not in reason


@pytest.mark.parametrize('path', ['advise', 'no record can be kept', 'state cannot be stored'])
def test_findings_shown_to_the_user_put_external_code_under_its_heading(state, monkeypatch, path):
    # A held error in external code and a held warning of the workspace's own,
    # where everything goes to the user: the heading as in every notice.
    own = dict(SECOND, message='own warning')
    stop = stop_payload()
    if path == 'advise':
        monkeypatch.setenv(hook.WORKSPACE_ENV, 'advise')
        state('SessionStart', start_payload(), workspace([]))
    elif path == 'no record can be kept':
        stop = stop_payload(session_id='')  # no session id to keep a record under
    else:
        state('SessionStart', start_payload(), workspace([]))
        monkeypatch.setattr(hook, '_write_workspace_state', lambda *args: False)
    (output, _error, _status), _calls = state('Stop', stop, workspace([own, EXTERNAL]), completed())
    assert 'decision' not in output
    message = output['systemMessage']
    assert message.index('own warning') < message.index(hook.EXTERNAL_HEAD) < message.index('external finding')
    assert hook.USER_PREFACE not in message  # both are this session's: not the "already reported" part


def test_the_handover_to_the_model_stays_errors_first(state):
    own = dict(SECOND, message='own warning')
    state('SessionStart', start_payload(), workspace([]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([own, EXTERNAL]), completed())
    assert output['reason'].index('external finding') < output['reason'].index('own warning')


def test_the_reports_flag_says_what_is_external_without_a_package_state(state):
    own = dict(ISSUE, file='deps/launch/x.launch.py', message='own finding', external=False)
    marked = dict(SECOND, message='marked external', external=True)
    state('SessionStart', start_payload(), workspace([own, marked], package_state=[]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([own, marked], package_state=[]),
                                              completed())
    message = output['systemMessage']
    assert message.index('own finding') < message.index(hook.EXTERNAL_HEAD) < message.index('marked external')


def test_a_report_without_the_flag_is_read_by_the_path():
    external = hook._external()
    assert external(dict(ISSUE, file='src/third_party/x.py')) and not external(ISSUE)
    assert not external(dict(ISSUE, file='src/third_party/x.py', external=False))
    assert not external({'file': 7})


def test_what_fits_is_chosen_errors_first_and_shown_own_code_first():
    own = [dict(SECOND, message='own warning %d' % number) for number in range(10)]
    groups = hook._grouped(own + [dict(EXTERNAL, message='external error')])
    lines, given = hook._finding_lines(groups, None, 5, 10000, hook._external())
    assert len(given) == 5 and lines[-1] == hook.OMITTED
    assert lines.index('[warning] src/demo/setup.py:1: own warning 3') < lines.index(hook.EXTERNAL_HEAD)
    assert lines[lines.index(hook.EXTERNAL_HEAD) + 1].endswith('external error')
    assert 'own warning 4' not in '\n'.join(lines)


UNITS_NOTE = ('checked as 2 separate workspaces, one for each folder with its own src/ (ws_a/, ws_b/): '
              'package names, imports, interfaces and QoS are compared within each')


def test_a_note_alone_is_shown_once_and_is_not_a_partial_check(state):
    state('SessionStart', start_payload(), workspace(notes=[UNITS_NOTE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(notes=[UNITS_NOTE]), completed())
    assert output == {'systemMessage': 'ROS 2 validation: ' + hook.NOTICE_HEAD + 'Note: ' + UNITS_NOTE}
    assert 'Skipped' not in output['systemMessage']
    assert not hook.report_is_partial(json.loads(workspace(notes=[UNITS_NOTE]).stdout))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(notes=[UNITS_NOTE]), completed())
    assert output == {}


def test_a_note_goes_to_the_user_beside_a_handover(state):
    state('SessionStart', start_payload(), workspace(notes=[UNITS_NOTE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], notes=[UNITS_NOTE]),
                                              completed())
    assert output['decision'] == 'block' and UNITS_NOTE not in output['reason']
    assert output['systemMessage'].endswith('Note: ' + UNITS_NOTE)


def test_notes_past_their_room_come_back_later(state, monkeypatch):
    monkeypatch.setattr(hook, 'INFO_ROOM', len(UNITS_NOTE) + 10)
    second = 'to check without the package and file-count limits, run: python3 x --full'
    state('SessionStart', start_payload(), workspace())
    first, _calls = state('Stop', stop_payload(), workspace(notes=[UNITS_NOTE, second]), completed())
    assert second not in first[0]['systemMessage']
    again, _calls = state('Stop', stop_payload(), workspace(notes=[UNITS_NOTE, second]), completed())
    assert again[0]['systemMessage'].endswith('Note: ' + second)


def test_a_pytest_run_through_a_linked_root_counts(state, tmp_path):
    real = tmp_path / 'real_ws'
    (real / 'src' / 'demo' / 'test').mkdir(parents=True)
    linked = tmp_path / 'link_ws'
    linked.symlink_to(real)
    one = [unit_state('src/demo', '.')]
    report = {'root': os.path.realpath(linked)}  # the hook resolves the root, the session may not
    state('SessionStart', start_payload(cwd=str(linked)), workspace(package_state=one, **report))
    state('PreToolUse', dict(tool_payload('Bash', command='cd src/demo && python3 -m pytest test -q'),
                             cwd=str(linked)), completed())
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(cwd=str(linked)),
        workspace(package_state=[dict(one[0], fingerprint='bbbb')], **report), completed())
    assert 'No test of these packages' not in output.get('reason', '')


@pytest.mark.parametrize('args', [['--base', 'b', '--packages-select', 'demo'], ['--path', 'b/other'],
                                  ['--packages-sel', 'demo'], ['--packages-select', 'demo', '--packages-ign', 'x']])
def test_a_shortened_selection_option_is_not_taken_for_none(args):
    assert hook._colcon_selects(args, 'demo') is False


@pytest.mark.parametrize('args', [['--event-handlers', 'console_direct+'], ['--pytest-args', '-k', 'fast'],
                                  ['--return-code-on-test-failure', '--packages-select', 'demo']])
def test_other_colcon_options_still_select_every_package(args):
    assert hook._colcon_selects(args, 'demo') is True


@pytest.mark.parametrize('command,cwd', [
    ('(cd ws_b && colcon build --packages-select demo) && colcon test --packages-select demo', '/tree'),
    ('(cd ws_b; (cd src); ls) ; colcon test', '/tree'),
    ('cd ws_a && (cd ../ws_b) && colcon test', '/tree/ws_a'),
    ('cd - && colcon test', None),
    ('cd && colcon test', None),
    ('cd ~/ws && colcon test', None),
    ('pushd ws_a && colcon test', '/tree/ws_a'),
    ('cd ws_a && popd && colcon test', None),
    ('cd /abs/ws && colcon test', '/abs/ws'),
])
def test_the_directory_a_colcon_run_starts_in(command, cwd):
    run, = [run for run in hook.test_runs(command, '/tree') if run['kind'] == 'colcon']
    assert run['cwd'] == cwd


def test_an_absolute_cd_places_a_run_whose_directory_was_not_known():
    assert hook.test_runs('cd /ws && pytest', None) == [{'cwd': '/ws', 'kind': 'pytest', 'args': []}]


def test_a_note_too_long_for_its_room_is_shortened_and_does_not_hold_back_the_rest(state):
    excludes = ' '.join(f'--exclude mujoco_outputs/ink-speed-2026120{n:02d}/benchsource' for n in range(20))
    long_note = f'to check without the package and file-count limits, run: python3 x . {excludes} --full'
    assert len(long_note) > hook.INFO_ROOM
    notes = [long_note, UNITS_NOTE]
    state('SessionStart', start_payload(), workspace())
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(notes=notes), completed())
    message = output['systemMessage']
    assert 'Note: to check without' in message and ' ...' in message
    again, _calls = state('Stop', stop_payload(), workspace(notes=notes), completed())
    assert again[0]['systemMessage'].endswith('Note: ' + UNITS_NOTE)
    last, _calls = state('Stop', stop_payload(), workspace(notes=notes), completed())
    assert last[0] == {}


def test_a_short_note_after_one_that_does_not_fit_is_still_shown(state, monkeypatch):
    monkeypatch.setattr(hook, 'INFO_ROOM', len(UNITS_NOTE) + 40)
    middle = 'x' * (len(UNITS_NOTE) - 10)
    state('SessionStart', start_payload(), workspace())
    first, _calls = state('Stop', stop_payload(), workspace(notes=[UNITS_NOTE, middle, 'short']), completed())
    assert first[0]['systemMessage'].endswith('Note: ' + UNITS_NOTE + '\nNote: short')


@pytest.mark.parametrize('command', [
    'cd ~/ws/src/demo && pytest', 'cd $HOME/ws/src/demo && pytest', 'cd src/demo && cd - && pytest',
    'cd src/demo; pushd test; popd; pytest', 'case $x in a) cd src/demo;; esac; pytest',
])
def test_a_pytest_run_after_a_cd_that_cannot_be_followed_reaches_nothing(command):
    runs = [run for run in hook.test_runs(command, '/ws') if run['kind'] == 'pytest']
    assert runs and all(run.get('lost') for run in runs)
    assert not any(hook._covers(json.dumps(run), '/ws', 'src/demo', 'demo', 'src/demo/test') for run in runs)


def test_a_run_whose_directory_the_client_did_not_give_is_still_placed_in_the_root():
    run, = hook.test_runs('pytest', None)
    assert 'lost' not in run and hook._covers(json.dumps(run), '/ws', 'src/demo', 'demo', 'src/demo/test')


def test_a_package_reached_through_a_link_is_covered_from_inside_it(tmp_path):
    (tmp_path / 'repos' / 'demo' / 'test').mkdir(parents=True)
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'demo').symlink_to(tmp_path / 'repos' / 'demo')
    for command in ('cd src/demo && python3 -m pytest test -q', 'cd src/demo && pytest', 'pytest src/demo/test'):
        run, = hook.test_runs(command, str(tmp_path))
        assert hook._covers(json.dumps(run), str(tmp_path), 'src/demo', 'demo', 'src/demo/test'), command
    run, = hook.test_runs('cd src/demo && pytest --ignore test', str(tmp_path))
    assert not hook._covers(json.dumps(run), str(tmp_path), 'src/demo', 'demo', 'src/demo/test')
