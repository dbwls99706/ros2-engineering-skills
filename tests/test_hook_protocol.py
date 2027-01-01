"""Protocol tests: no grants, no Stop loops, bounded failures, real JSON fields."""

import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import claude_hook as hook
from scripts import hook_contract
from tests.timing import cpu_clock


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


@pytest.mark.parametrize('mode', ['advise', 'ask'])
def test_pretooluse_fields_stay_within_the_feedback_bound(monkeypatch, mode):
    # A full summary must not push a field past MAX_FEEDBACK once its fixed head is added.
    issues = [{'file': 'n.py', 'line': i, 'severity': 'warning', 'message': 'm' * 600} for i in range(12)]
    monkeypatch.setattr(hook.subprocess, 'run', Mock(return_value=completed(issues=issues)))
    monkeypatch.setattr(hook, 'actuation_mode', lambda: mode)
    monkeypatch.setattr(hook, 'needs_confirmation', lambda report: True)
    result, error, status = hook.run_hook('PreToolUse', payload())
    assert status == 0 and not error
    fields = result['hookSpecificOutput']
    assert ('permissionDecisionReason' in fields) == (mode == 'ask')
    assert fields['additionalContext'].startswith('Static ROS 2 findings, not execution evidence.')
    for name in ('additionalContext', 'permissionDecisionReason'):
        assert len(fields.get(name, '')) <= hook.MAX_FEEDBACK, name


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
    changes.setdefault('left_out', [])
    changes.setdefault('bundle_version', '1.0.0')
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
    broken = dict(BROKEN_MANIFEST, file='/workspace/src/demo/package.xml')  # in the package the session changed
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, error, status), calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=CHANGED),
                                           changed_files(broken))
    # A finding in a package the session changed is given to the model with the handover, in one field only.
    assert status == 0 and not error and set(output) == {'decision', 'reason'}
    assert output['decision'] == 'block'
    assert "executable 'other' is not a console script" in output['reason']
    assert hook.CHANGED_FILES_PREFACE in output['reason']
    assert output['reason'].endswith(
        '[error] /workspace/src/demo/package.xml:0: Failed to parse package.xml: no element found')
    assert 'ROS 2 validation: ' not in output['reason']
    assert calls.call_count == 2
    assert 'decision' not in state('Stop', stop_payload(stop_hook_active=True))[0][0]


def test_a_changed_file_finding_outside_the_changed_packages_is_for_the_user(state):
    # src/second is not a package this session changed: its finding does not continue the turn.
    state('SessionStart', start_payload(), workspace([ISSUE]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE], package_state=CHANGED),
                                              changed_files(BROKEN_MANIFEST))
    assert output['decision'] == 'block' and 'Failed to parse package.xml' not in output['reason']
    assert output['systemMessage'].startswith('ROS 2 validation: [error] /workspace/src/second/package.xml:0: ')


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
    # to the model. The changed-file check: to the user, as src/second was not changed.
    other = {'package': 'other', 'path': 'src/other', 'fingerprint': 'x', 'tests': None}
    old = dict(ISSUE, file='src/other/launch/demo.launch.py')
    state('SessionStart', start_payload(), workspace([old], packages=2, package_state=[DEMO, other]))
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([old, SECOND], packages=2, package_state=[DEMO, other]),
        changed_files(BROKEN_MANIFEST))
    assert output['decision'] == 'block'
    assert 'src/demo/setup.py:1: launch/ is not installed (not reported' in output['reason']
    assert 'src/other/launch' not in output['reason']
    assert 'Failed to parse package.xml' not in output['reason']  # src/second was not changed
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
    real.write_text(json.dumps({'baseline': [], 'tree': 't0', 'shown': [hook_contract.finding_key(ISSUE)]}))
    path.unlink()
    path.symlink_to(real)
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([ISSUE]))
    assert 'not a console script' in output['systemMessage']  # shown, not hidden, and no block


@pytest.mark.parametrize('content', ['{broken', '[]', '{"shown": "all", "baseline": 5}',
                                     pytest.param('[' * 200000, id='nested too deeply')])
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


@pytest.mark.parametrize('name', ['copyright', 'demo'])
def test_tests_of_a_changed_generated_package_end_to_end(tmp_path, name):
    """A package can have the name of a lint test, and its own test is asked for all the same."""
    from scripts.create_package import create_python_package
    create_python_package(name, tmp_path / 'src')
    script = os.path.join(os.path.dirname(hook.__file__), 'claude_hook.py')
    env = {key: value for key, value in os.environ.items()
           if key not in (hook.DISABLE_ENV, hook.WORKSPACE_ENV, 'SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')}
    env['XDG_CACHE_HOME'] = str(tmp_path / 'cache')

    def run(event, **extra):
        payload = {'hook_event_name': event, 'cwd': str(tmp_path), 'session_id': 'generated', **extra}
        done = subprocess.run([hook.sys.executable, '-B', script, event], capture_output=True, text=True,
                              env=env, input=json.dumps(payload), timeout=60)
        assert done.returncode == 0 and done.stderr == ''
        return json.loads(done.stdout)

    assert run('SessionStart', source='startup') == {}
    node = tmp_path / 'src' / name / name / f'{name}_node.py'
    node.write_text(node.read_text(encoding='utf-8') + '# edited in the session\n', encoding='utf-8')
    output = run('Stop')
    assert output['decision'] == 'block'
    assert f'{name}: `cd src/{name} && python3 -m pytest test -q`' in output['reason']


@pytest.mark.parametrize('command,asked', [
    # these run no test, or none of demo's
    ('pytest --collectonly', True), ('command -v pytest', True), ('python3 tool.py -m pytest', True),
    ('env --chdir=src/clean python3 -m pytest', True),
    ('colcon test --packages-select demo --packages-select clean', True),
    ('colcon test --packages-select demo --pytest-args=--co', True),
    ('env -C src/demo command python3 -m pytest', True),
    ('pytest --collect-only', True), ('env -C src/clean python3 -m pytest', True),
    # nothing runs in a directory that is not there: src/demo has none named clean
    ('cd src/demo; cd clean && python3 -m pytest', True), ('cd src/demo; env -C clean python3 -m pytest', True),
    # nor when a path is not there: pytest ends with an error, whatever else the line names
    ('cd src/demo && python3 -m pytest src/demo/test -q', True),
    ('cd src/demo && python3 -m pytest src/clean/test -q', True), ('cd src/demo && pytest src/clean/test test', True),
    ('python3 -m pytest src/demo/tests -q', True), ('pytest src/demo/test/test_drvier.py', True),
    ('pytest --base-url http://localhost:8080/ -x src/demo/tests', True), ('pytest --verbose src/demo/tests', True),
    ('python3 -m unittest discover --start-directory src/demo/tests', True),
    # nor when colcon does not know the option
    ('colcon test --package-select demo', True),
    # no shell can be given these, and no path holds them
    ('cd "\0x" && pytest', True), ('env -C "\0x" pytest', True), ('pytest "src/\ud800"', True),
    # and these run them
    ('pytest', False), ('python3 -m pytest', False), ('env --chdir=src/demo python3 -m pytest', False),
    ('cd src/demo; cd test && python3 -m pytest', False),
    ('cd src/demo && pytest test/test_*.py', False), ('pytest src/demo/test/test_drive?.py', False),
    ('pytest src/demo/test/test_driver.py::test_it', False), ('pytest --reruns 1 src/demo', False),
    ('cd src/demo && pytest --reruns 1', False), ('cd src/demo && python3 -m unittest test.test_driver', False),
    ('pytest src/demo --base-url http://localhost:8080/', False), ('pytest src/demo --only-rerun a/b::c', False),
    ('colcon test --packages-select clean --packages-select demo', False),
])
def test_only_a_command_that_ran_the_tests_of_the_changed_package_ends_the_request(tmp_path, command, asked):
    from tests.test_workspace_checks import make_package
    tests = {'test/test_driver.py': 'def test_it():\n    assert True\n'}
    demo = make_package(tmp_path / 'src', files=tests)
    make_package(tmp_path / 'src', 'clean', files=tests)
    script = os.path.join(os.path.dirname(hook.__file__), 'claude_hook.py')
    env = {key: value for key, value in os.environ.items()
           if key not in (hook.DISABLE_ENV, hook.WORKSPACE_ENV, 'SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')}
    env['XDG_CACHE_HOME'] = str(tmp_path / 'cache')

    def run(event, **extra):
        payload = {'hook_event_name': event, 'cwd': str(tmp_path), 'session_id': 'two-packages', **extra}
        done = subprocess.run([hook.sys.executable, '-B', script, event], capture_output=True, text=True,
                              env=env, input=json.dumps(payload), timeout=60)
        assert done.returncode == 0 and done.stderr == ''
        return json.loads(done.stdout)

    assert run('SessionStart', source='startup') == {}
    driver = demo / 'demo' / 'driver.py'
    driver.write_text(driver.read_text() + '\n# edited in the session\n')
    assert run('PreToolUse', tool_name='Bash', tool_input={'command': command}) == {}
    reason = run('Stop').get('reason', '')
    assert ('demo: `cd src/demo && python3 -m pytest test -q`' in reason) is asked
    assert 'clean: ' not in reason  # nothing changed there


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
    'type pytest', 'hash pytest', 'builtin command -v pytest', 'python3 tool.py pytest',
    # no such module
    'python3 -m launch_test src/demo/test/x.launch.py', 'python3 -m colcon test',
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


@pytest.mark.parametrize('line', ['not json', '{"kind": "pytest"}', '[1, 2]', '{"kind": 3, "args": 4}',
                                  pytest.param('[' * 200000, id='nested too deeply')])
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
    {'package': 'demo', 'path': 'src/demo', 'fingerprint': 'b', 'tests': '../../etc'},
    {'package': 'demo', 'path': 'src/demo', 'fingerprint': 7, 'tests': 'src/demo/test'},
])
def test_malformed_package_states_never_reach_the_model(state, entry):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=[entry]), completed())
    if isinstance(entry, dict) and ';' in entry['package']:
        # The package changed, but no command holds its name: that is said, to the user only and without the name.
        assert set(output) == {'systemMessage'} and 'are not asked for' in output['systemMessage']
        assert 'demo' not in output['systemMessage']
    else:
        assert output == {}


def test_a_package_outside_the_workspace_is_said_without_its_path(state):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    entry = {'package': 'demo', 'path': '../outside', 'fingerprint': 'b', 'tests': 'src/demo/test'}
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=[entry]), completed())
    assert set(output) == {'systemMessage'} and 'outside' not in output['systemMessage']
    assert '1 packages are not followed because their path is not a plain relative path' in output['systemMessage']


def test_a_test_path_a_command_is_not_built_from_never_reaches_the_model(state):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    entry = {'package': 'demo', 'path': 'src/demo', 'fingerprint': 'b', 'tests': 'src/demo/test`; reboot`'}
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=[entry]), completed())
    assert output['decision'] == 'block'
    assert ('demo: no test command is shown, because its path holds characters this message does not show; run '
            '`python3 -m pytest -q` in the package directory') in output['reason'].split('\n')
    assert all(word not in json.dumps(output) for word in ('reboot', 'src/demo/test', 'test directory'))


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
    record = {'baseline': [hook_contract.finding_key(old_issue), hook_contract.finding_key(ISSUE)],
              'packages': {'src/demo': 'aaaa'}, 'root': '/workspace',
              'shown': [hook_contract.finding_key(old_issue), hook_contract.finding_key(ISSUE)], 'advised': []}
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
    # every package is listed, whatever its path
    ({'packages': 2, 'checks_skipped': [],
      'package_state': [dict(DEMO, path='src/' + 'd' * 221), dict(DEMO, path='src/demo (copy)')]}, False),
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


def packages_with_tests(size):
    """Changed packages whose test lines take about *size* characters: (state at the start, state at the stop)."""
    count = max(1, -(-size // 850))
    paths = ['src/p%d/' % number + 'q' * (size // count - 110) for number in range(count)]
    before = [dict(DEMO, package='p%d' % number, path=path, tests=path + '/test') for number, path in enumerate(paths)]
    return before, [dict(package, fingerprint='bbbb') for package in before]


def test_advice_holds_the_notes_after_long_tests_whole(state, monkeypatch):
    monkeypatch.setenv('ROS2_SKILL_WORKSPACE', 'advise')
    before, after = packages_with_tests(2500)
    notes = ['1 file could not be read or parsed, so what it declares was not checked: src/p%02d/' % n
             + 'z' * 200 + '.py (not valid UTF-8)' for n in range(7)]
    state('SessionStart', start_payload(), workspace([], packages=len(before), package_state=before))
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([], packages=len(after), package_state=after, checks_skipped=notes),
        completed())
    message = output['systemMessage']
    assert len(message) <= len('ROS 2 validation: ') + hook.MAX_FEEDBACK and after[0]['path'] in message
    given = [note for note in notes if note in message]
    assert 0 < len(given) < len(notes) and len(stored()['skipped_shown']) == len(given)
    assert all(('Skipped: ' + note) in message for note in given)


@pytest.mark.parametrize('tests', [0, 2000, 2600, 3000])
def test_one_message_holds_its_notes_whole_beside_findings_and_tests(state, monkeypatch, tests):
    monkeypatch.setenv('ROS2_SKILL_WORKSPACE', 'advise')
    before, after = packages_with_tests(tests) if tests else ([DEMO], [DEMO])
    notes = ['1 file could not be read or parsed, so what it declares was not checked: src/p%02d/' % n
             + 'z' * 200 + '.py (not valid UTF-8)' for n in range(7)]
    many = [dict(ISSUE, message='finding %03d ' % number + 'x' * 250) for number in range(24)]
    state('SessionStart', start_payload(), workspace([], packages=len(before), package_state=before))
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace(many, packages=len(after), package_state=after, checks_skipped=notes),
        completed())
    message = output['systemMessage']
    assert len(message) <= len('ROS 2 validation: ') + hook.MAX_FEEDBACK
    given = [note for note in notes if ('Skipped: ' + note) in message]
    shortened = [note for note in notes if ('Skipped: ' + note[:85]) in message and note not in given]
    assert len(shortened) <= 1 and not (given and shortened)  # only a lone first note is shortened
    assert len(stored()['skipped_shown']) == len(given + shortened) > 0
    assert 'finding 000' in message  # a finding is always given beside the notes and tests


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


@pytest.mark.parametrize('args,selected', [
    (['--packages-select', 'demo', '--packages-select', 'clean'], False),
    (['--packages-up-to', 'demo', '--packages-up-to', 'clean'], False),
    (['--packages-above', 'demo', '--packages-above', 'clean'], False),
    (['--packages-select=demo', '--packages-select=clean'], False),
    (['--packages-select', 'demo', '--packages-select=clean'], False),
    (['--packages-select', 'demo', '--packages-select'], False),
])
def test_a_selection_given_again_replaces_the_one_before(args, selected):
    # colcon-package-selection, select_skip.py and dependencies.py: nargs='*' without an append action
    assert hook._colcon_selects(args, 'demo') is selected


def test_a_package_only_the_first_selection_names_is_asked_for(state):
    assert demo_asked(state, 'colcon test --packages-select demo --packages-select clean')


@pytest.mark.parametrize('args', [
    ['demo'], ['--packages-select=clean', 'demo'], ['--packages-select', 'demo', '--', 'clean'], ['--', 'demo'],
    ['--merge-install', 'demo'], ['--abort-on-error', 'demo'], ['--return-code-on-test-failure', 'demo'],
    ['--pytest-with-coverage', 'demo'], ['--retest-until-pass', '2', 'demo'], ['--retest-until-pass=2', 'demo'],
    ['--test-result-base', 'results', 'demo'], ['--event-handlers=console_direct+', 'demo'],
    ['--package-select', 'demo'], ['--package-select=demo'],
])
def test_a_line_colcon_refuses_tests_nothing(args):
    # argparse: `unrecognized arguments: demo`, or the option that is not one of colcon's
    assert hook._colcon_selects(args, 'demo') is False


@pytest.mark.parametrize('args', [['--packages-skip', ' demo'], ['--packages-skip= demo']])
def test_a_skipped_name_is_read_without_the_space_in_front(args):
    # colcon-package-selection, argument.py: a package name is stripped on the left
    assert hook._colcon_selects(args, 'demo') is False


@pytest.mark.parametrize('args,selected', [
    (['--packages-select', 'clean', '--packages-select', 'demo'], True),
    (['--packages-select', 'demo', '--packages-skip', 'clean'], True),
    (['--packages-select', 'demo', '--packages-skip', 'demo'], False),
    (['--packages-select', 'demo', '--packages-up-to', 'demo'], False),
    (['--packages-select', 'demo', '--merge-install', '--event-handlers', 'console_direct+'], True),
    (['--retest-until-pass', '2', '--packages-select', 'demo', '--parallel-workers=2'], True),
    (['--pytest-args', '--cov=demo', 'x'], True),
    # colcon keeps the last list here too, and tests demo: every name skipped is taken as left out
    (['--packages-skip', 'demo', '--packages-skip', 'clean'], False),
])
def test_the_last_selection_counts_and_different_ones_are_still_combined(args, selected):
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


# --- the session's own tests: how a shell line is read (A2-3, H03, H04) -----------------------------------------

def demo_asked(state, command, tool='Bash', **changes):
    """Stop after *command* was issued in a session that changed src/demo: True when demo's tests are asked for."""
    state('SessionStart', start_payload(), workspace(package_state=states(**changes)))
    state('PreToolUse', tool_payload(tool, command=command), completed())
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(package_state=states('bbbb', **changes)))
    return 'demo: `cd src/demo && python3 -m pytest test -q`' in output.get('reason', '')


@pytest.mark.parametrize('command,kind,args', [
    ('colcon test \\\n --packages-select demo', 'colcon', ['--packages-select', 'demo']),
    ('python3 -m pytest \\\n src/demo/test -q', 'pytest', ['src/demo/test', '-q']),
    ('colcon build # x \\\ncolcon test --packages-select demo', 'colcon', ['--packages-select', 'demo']),
    ('echo hi # note\npytest src/demo', 'pytest', ['src/demo']),
])
def test_a_continued_or_commented_line_is_read_as_the_shell_reads_it(state, command, kind, args):
    # POSIX.1-2024 XCU 2.2.1 (a backslash before a newline joins the lines) and 2.3 (a comment runs to the newline)
    assert [(run['kind'], run['args']) for run in hook.test_runs(command, '/workspace')] == [(kind, args)]
    assert not demo_asked(state, command)


@pytest.mark.parametrize('command', [
    'cd src/other || cd ..; pytest',
    'if true; then cd src/other; fi; pytest src/demo/test',
    'cd src/other; if false; then cd ..; fi; pytest',
    'while false; do cd ..; done; cd src/other && pytest',
])
def test_a_cd_that_may_not_run_leaves_the_directory_unknown(state, command):
    assert demo_asked(state, command)


@pytest.mark.parametrize('command', ['{ cd src/demo; pytest; }', 'cd src/demo && pytest', 'cd src/demo; pytest',
                                     '! cd src/demo; pytest'])
def test_a_cd_in_a_brace_group_or_at_the_head_of_a_list_still_places_the_run(state, command):
    assert not demo_asked(state, command)


@pytest.mark.parametrize('command', ['{ cd src/demo; } | cat; pytest test', 'cat | { cd src/demo; }; pytest test',
                                     '{ cd src/demo; } & pytest test', '{ cd src/demo; } || true; pytest test'])
def test_a_cd_in_a_piped_backgrounded_or_alternative_brace_group_does_not_place_the_run(state, command):
    # XCU 2.9.2, 2.9.3: a group in a pipeline or in the background runs in a subshell; after `||` the cd may have failed
    assert demo_asked(state, command)


@pytest.mark.parametrize('command,cwd', [
    ('cd src/other; { cd ../demo; } | cat; pytest', None),
    ('cd src/other; { cd ../demo; } & pytest', '/ws/src/other'),
    ('cd src/other; { cd ../demo; } || true; pytest', None),
    ('cd src/other; { cd ../demo; } && pytest', '/ws/src/demo'),
    ('cd src/other; { cd ../demo; }\npytest', '/ws/src/demo'),
    ('cd src/other; { { cd ../demo; } }; pytest', '/ws/src/demo'),
    ('cd src/other; { (cd ../demo) }; pytest', '/ws/src/other'),
    ('cd src/other; for d in a; do { cd ../demo; } done; pytest', None),
    ('if { true; } then :; fi; cd src/demo && pytest', '/ws/src/demo'),
])
def test_a_cd_in_a_brace_group_lasts_only_where_the_group_runs_in_this_shell(command, cwd):
    # XCU 2.9.4: `{ list; }` runs in the current environment
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] == cwd and bool(run.get('lost')) == (cwd is None)


@pytest.mark.parametrize('command', ['{ cd src/demo; } pytest', '{ cd src/demo; } { pytest; }',
                                     '{ cd src/demo; } if true; then pytest; fi'])
def test_a_word_after_the_end_of_a_brace_group_is_not_read(command):
    # the shell refuses the line: nothing in it runs
    assert hook.test_runs(command, '/ws') == []


@pytest.mark.parametrize('command,cwd', [
    ('cd src/other && { true; }\ntrue &\npytest', '/ws/src/other'),
    ('cd src/other && true\ntrue &\npytest', '/ws/src/other'),
    ('cd src/other && { echo in other; }\nsleep 0 &\npytest', '/ws/src/other'),
    ('cd src/other && ( true )\ntrue &\npytest', '/ws/src/other'),
    ('cd src/other || { echo no; exit 1; }\ntrue &\npytest', '/ws/src/other'),
    ('true && cd src/other\ntrue &\npytest', None),
    ('cd src/other &&\ntrue &\npytest', '/ws'),  # the newline right after `&&` goes on: the list runs in the background
    ('cd src/other && ( true ) &&\npytest', '/ws/src/other'),
    ('cd src/other && ls |\ntail -3 &\npytest', '/ws'),  # so does the one after `|`
    ('ls |\ncd src/demo && pytest', None),  # the cd is in the pipeline
])
def test_only_a_newline_right_after_an_operator_continues_the_list(command, cwd):
    # XCU 2.9.3: an and-or list ends at a newline; after `&&`, `||` or `|` the line goes on (linebreak)
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] == cwd and bool(run.get('lost')) == (cwd is None)


@pytest.mark.parametrize('command', ['cd src/other || { echo no; exit 1; }\ntrue &\npytest',
                                     'cd src/other && { echo in other; }\nsleep 0 &\npytest'])
def test_a_list_that_ends_after_a_brace_group_does_not_credit_another_package(state, command):
    assert demo_asked(state, command)


@pytest.mark.parametrize('command,cwd', [
    ('true || { cd src/demo; pytest; }', None),
    ('false || { true; cd src/demo; pytest; }', None),
    ('cat | { cd src/demo; pytest; }', None),
    ('while false; do { cd src/demo; pytest; }; done', None),
    ('{ cd src/demo; pytest; } | cat', '/ws/src/demo'),
    ('true && { cd src/demo; pytest; }', '/ws/src/demo'),
    ('true || ( cd src/demo; pytest )', '/ws/src/demo'),  # a subshell: unchanged
])
def test_a_cd_in_a_brace_group_is_unknown_where_a_cd_in_its_place_would_be(command, cwd):
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] == cwd and bool(run.get('lost')) == (cwd is None)


@pytest.mark.parametrize('command', [
    'cd src/demo && if true\nthen :\nfi & pytest',
    'cd src/demo && while false\ndo :\ndone &\npytest',
    'cd src/demo && for i in 1\ndo :\ndone & pytest',
    'cd src/demo && if true; then :; fi & pytest',
    'cd src/demo && for i in 1 2; do :; done & pytest',
    'cd src/demo && case x in\nx) true;;\nesac & pytest',
])
def test_a_compound_command_is_one_command_of_the_list_around_it(command):
    # XCU 2.9.3, 2.9.4: a newline inside an open compound command ends a list inside it, not the and-or list
    # around it, and `&` after the command runs that whole list in the background
    assert hook.test_runs(command, '/ws') == [{'cwd': '/ws', 'kind': 'pytest', 'args': []}]


@pytest.mark.parametrize('command', ['cd src/demo && while sleep 0 & false; do :; done\npytest',
                                     'cd src/demo && if true & true; then :; fi; pytest'])
def test_a_command_in_the_background_inside_a_compound_command_leaves_the_list_around_it(command):
    assert hook.test_runs(command, '/ws') == [{'cwd': '/ws/src/demo', 'kind': 'pytest', 'args': []}]


@pytest.mark.parametrize('command,cwd', [
    ('if false; then for i in 1; do :; done; cd src/demo; fi; pytest', None),
    ('if false; then for i in 1; do :; done | cat\ncd src/demo\nfi\npytest', None),
    ('case x in a) true;; done) true;; esac; cd src/demo && pytest', '/ws/src/demo'),
    ('case x in x) (cd src/other); pytest;; esac', '/ws'),
])
def test_a_reserved_word_is_read_wherever_a_command_starts(command, cwd):
    # XCU 2.4, 2.10.2: a reserved word opens or closes a compound command as the first word of any command, also
    # after `then`, `do`, `{` or `!`; a pattern of case is no command, and only `esac` ends the case there
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] == cwd and bool(run.get('lost')) == (cwd is None)


@pytest.mark.parametrize('command', ['case x in a) true;; pytest) true;; esac', '{ cd src/demo; pytest',
                                     'if true; then\npytest'])
def test_a_case_pattern_or_a_line_the_shell_refuses_is_no_test_run(command):
    assert hook.test_runs(command, '/ws') == []


@pytest.mark.parametrize('command', ['time { cd src/demo; pytest; }', 'time -p { cd src/demo; }; pytest',
                                     '! time { cd src/demo; }; pytest', 'time ! { cd src/demo; }; pytest'])
def test_time_in_front_of_a_group_is_passed_over_like_a_negation(command):
    # bash: `time [-p]` is a reserved word in front of a pipeline, which still runs in this shell
    assert hook.test_runs(command, '/ws') == [{'cwd': '/ws/src/demo', 'kind': 'pytest', 'args': []}]


@pytest.mark.parametrize('command', ["eval '{ cd src/demo; }'; pytest", "eval 'cd src/demo' && pytest",
                                     "command eval 'cd ..'; pytest"])
def test_code_run_by_eval_leaves_the_directory_unknown(command):
    # the code it runs in this shell is not read here: it may change the directory
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] is None and run['lost']


@pytest.mark.parametrize('command,kind,cwd', [
    ('cd /ws && source install/setup.bash && colcon test --packages-select demo', 'colcon', '/ws'),
    ('. install/setup.bash; colcon test --packages-select demo', 'colcon', '/ws'),
    ('source /opt/ros/jazzy/setup.bash && cd src/demo && pytest', 'pytest', '/ws/src/demo'),
    ('builtin source install/setup.bash && command . install/local_setup.bash && pytest', 'pytest', '/ws'),
])
def test_a_sourced_setup_file_leaves_the_directory_as_it_was(command, kind, cwd):
    # the setup files colcon and ament generate change the directory only inside $(...)
    run, = hook.test_runs(command, '/ws')
    assert (run['kind'], run['cwd']) == (kind, cwd) and 'lost' not in run


# --- the other shells of the matcher: PowerShell (PowerShell, pwsh) and cmd ----------------------------------------

@pytest.mark.parametrize('command', [
    'colcon test --packages-select demo; if ($LASTEXITCODE -ne 0) { exit 1 }',
    'cd src/demo; python -m pytest test -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }',
    'if (Test-Path install) { . ./install/setup.ps1 }; colcon test --packages-select demo',
    'colcon test --packages-select demo; if ($?) { Write-Host ok } else { Write-Host failed }',
    'foreach ($p in "a","b") { echo $p }; colcon test --packages-select demo',
    '$at = (Get-Date).ToString(); pytest src/demo',  # `()` calls a method: no function is defined
    'colcon test `\n  --packages-select demo',  # the backtick joins the lines
    'pytest src/demo; Write-Host "`nexit code: $LASTEXITCODE"',
])
def test_a_run_in_a_powershell_line_with_a_block_is_recorded(state, command):
    assert not demo_asked(state, command, 'PowerShell')


@pytest.mark.parametrize('command,runs', [
    # a block that may not run
    ('if ($x) { pytest src/demo }', []),
    ('if ($x) {cd src/demo;pytest}', []),
    ('if ($x)\n{\n  colcon list\n  pytest src/demo\n}\nelse\n{\n  pytest src/demo\n}\npytest src/other',
     [('src/other', '/ws')]),
    ('if ($a) { if ($b) { ls; pytest src/demo; }; pytest src/demo; }', []),
    ('if (pytest src/other) { ls } elseif (pytest src/demo) { ls }', [('src/other', '/ws')]),
    ('foreach ($p in $list) { ls; pytest src/demo; }; pytest src/other', [('src/other', '/ws')]),
    ('function f { ls; pytest src/demo; }; ls', []),
    ('1..3 | ForEach-Object { ls; pytest src/demo; }', []),
    ('Invoke-Step do { ls; pytest src/demo; }', []),
    ('try { pytest src/other } catch { ls; pytest src/demo; }', [('src/other', '/ws')]),
    # one that runs where it stands
    ('try { cd src/demo; pytest } finally { cd ../.. }', [('', '/ws/src/demo')]),
    ('try\n{\n  pytest src/demo\n}\nfinally\n{\n  ls\n}', [('src/demo', '/ws')]),
    ('& { cd src/demo; pytest }', [('', '/ws/src/demo')]),
    ('do { pytest src/demo } while ($LASTEXITCODE -ne 0)', [('src/demo', '/ws')]),
    # a cd that may not have run, or that parentheses do not end
    ('cd src/demo; if ($x) { cd ../other }; pytest', [('', None)]),
    ('if ($x) { cd src/other } else { cd src/demo }\npytest', [('', None)]),
    ('(cd src/other); pytest', [('', None)]),
    # what PowerShell reads as text, and lines it refuses
    ('Write-Host "if {"; pytest src/demo; Write-Host \'}\'', [('src/demo', '/ws')]),
    ("$s = @'\npytest src/demo\nit's\n'@; if ($x) { ls }", []),
    ('<#\npytest src/demo\n#>\nif ($x) { ls }', []),
    ('pytest src/demo; if ($x) { ls', []),
    ('pytest src/demo }', []),
    ("pytest src/demo; $s = @'\nls", []),
    ('pytest src/demo; <# ls', []),
    # words that are no command, and a command whose arguments the line computes
    ("if ((ls) -eq 'pytest') { exit 0 }; Write-Host test", []),
    ('pytest (Join-Path src other)', []),
    # `*>` redirects every stream, outside quotes and at the start of a word
    ('pytest src/demo *> log.txt; Write-Host "*> x"; pytest "*>" src/oth*> x',
     [('src/demo', '/ws'), ('*> src/oth*', '/ws')]),
])
def test_a_powershell_line_is_not_read_with_the_words_of_a_posix_shell(command, runs):
    # about_If, about_Foreach, about_Functions, about_Try_Catch_Finally, about_Script_Blocks
    found = hook.test_runs(command, '/ws', 'pwsh')
    assert [(' '.join(run['args']), run['cwd']) for run in found] == runs
    assert all(bool(run.get('lost')) == (run['cwd'] is None) for run in found)


@pytest.mark.parametrize('command,cwd', [
    ('Set-Location src/other; pytest; if ($?) { exit 0 }', '/ws/src/other'),
    ('sl -Path src/other; pytest', '/ws/src/other'), ('CD src/other; & pytest', '/ws/src/other'),
    ('cd src/other && & pytest', '/ws/src/other'),  # `&` calls the command after it
    ('Push-Location src/other; Pop-Location; pytest', None),
    # -PassThru and -ErrorAction, a common parameter with the alias -EA, leave the target as it is
    ('Set-Location src/other -PassThru; pytest', '/ws/src/other'),
    ('cd src/other -ErrorAction Stop; pytest', '/ws/src/other'),
    ('cd src/other -ErrorAction:Stop; pytest', '/ws/src/other'),
    ('Set-Location -Path src/other -EA "Stop" -PassThru; pytest', '/ws/src/other'),
    ('Push-Location -ea 0 src/other `\n  -PassThru\npytest', '/ws/src/other'),
    ('if ($x) { cd src/other -ErrorAction Stop }; pytest', None),
    # `*>` redirects every stream (about_Redirection)
    ('cd src/other *> $null; pytest', '/ws/src/other'), ('cd src/other -EA Stop *>&1; pytest', '/ws/src/other'),
    ('Push-Location src/other *>> log.txt; pytest', '/ws/src/other'),
    ('cd src/other "*"> $null; pytest', None), ('cd src/other * > $null; pytest', None),
    # no directory, or a line PowerShell refuses, which leaves the directory as it was
    ('cd -ErrorAction Stop; pytest', None), ('cd -Path; pytest', None), ('cd src/other -ErrorAction; pytest', None),
    ('cd src/other -ErrorAction -PassThru; pytest', None), ('cd src/other -ErrorAction Never; pytest', None),
    ('cd src/other src/demo -ErrorAction Stop; pytest', None), ('cd src/other "-ErrorAction" Stop; pytest', None),
    ('cd src/other src/demo; pytest', None), ('cd -Path -ErrorAction Stop src/other; pytest', None),
    ('cd src/other -PassThru -passthru; pytest', None), ('cd src/other -EA Stop -ErrorAction:Stop; pytest', None),
    ('cd src/other -EA Suspend; pytest', None), ('cd src/other -EA 6; pytest', None),
])
def test_a_powershell_cmdlet_that_changes_the_directory_is_a_cd(state, command, cwd):
    # Set-Location: aliases cd, chdir and sl, one positional parameter; Push-Location: pushd; Pop-Location: popd
    run, = hook.test_runs(command, '/ws', 'PowerShell')
    assert run['cwd'] == cwd and bool(run.get('lost')) == (cwd is None)
    assert demo_asked(state, command, 'PowerShell')


@pytest.mark.parametrize('command,runs', [
    ('pytest src/demo & if errorlevel 1 exit /b 1', [('src/demo', '/ws')]),
    ('if exist x (cd src/other & pytest)', []),
    ('if exist x cd src/other & pytest src/demo', []),
    ('for %i in (a b) do ls & pytest src/demo', []),
    ('cd src/other & pytest', [('', '/ws/src/other')]),  # `&` runs one after the other
    ('(cd src/other) & pytest', [('', None)]),
])
def test_a_cmd_line_is_read_up_to_its_first_condition(command, runs):
    assert [(' '.join(run['args']), run['cwd']) for run in hook.test_runs(command, '/ws', 'cmd')] == runs


def test_a_package_tested_after_sourcing_its_workspace_is_not_asked_for_again(state):
    assert not demo_asked(state, 'cd /workspace && source install/setup.bash && colcon test --packages-select demo')


def test_a_cd_run_as_a_builtin_moves_the_directory():
    assert hook.test_runs('builtin cd src/demo && pytest', '/ws') == [
        {'cwd': '/ws/src/demo', 'kind': 'pytest', 'args': []}]


@pytest.mark.parametrize('command', ['for i in 1 2; do if test $i = 2; then\npytest\nfi; cd src/demo; done',
                                     'for i in 1 2; do\npytest\ncd src/demo\ndone'])
def test_a_test_run_in_a_loop_that_moves_the_directory_is_unknown(command):
    # its next pass starts where the last one left the shell
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] is None and run['lost']
    assert hook.test_runs('for i in 1 2; do (pytest; cd src/demo); done', '/ws') == [
        {'cwd': '/ws', 'kind': 'pytest', 'args': []}]


@pytest.mark.parametrize('command,cwd', [
    ('cd src/demo || exit 1\npytest', '/ws/src/demo'),
    ('cd src/demo || exit; pytest', '/ws/src/demo'),
    ('cd src/demo && colcon build || exit 1; pytest', '/ws/src/demo'),
    ('cd src && ls && cd demo || exit 2\npytest', '/ws/src/demo'),
    ('cd src/demo || { echo no; exit 1; }; pytest', '/ws/src/demo'),
    ('cd src/demo ||\n  exit 1\npytest', '/ws/src/demo'),
    ('cd src/demo || exit 1 && pytest', '/ws/src/demo'),
    ('cd src || exit 1 && cd demo; pytest', '/ws/src/demo'),
    ('cd src/demo || return; pytest', None),  # at top level `return` fails and the shell goes on
    ('cd src/demo || exit 1 | cat; pytest', None),  # in a pipeline `exit` ends a subshell
    ('cd src/demo || (exit 1); pytest', None),
    ('cd src/demo || exit 1 2; pytest', None),
    ('cd src/demo || { echo no && exit 1; }; pytest', None),
    ('cd src/demo || cd src/other || exit 1; pytest', None),
    ('cd src/demo && [ -d build ] || colcon build; pytest', None),
    ('! cd src/demo || exit 1; pytest', None),  # the negation succeeds only when the cd failed
])
def test_the_shell_goes_past_or_exit_only_when_the_list_before_it_succeeded(command, cwd):
    # `L || exit`: what follows runs only when L did, every cd in it included
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] == cwd and bool(run.get('lost')) == (cwd is None)


@pytest.mark.parametrize('command,cwd', [
    ('source /opt/ros/humble/setup.bash && cd src/demo\npytest', '/ws/src/demo'),
    ('cd src && cd demo\npytest', '/ws/src/demo'),
    ('cd src && . install/setup.sh && pushd demo; pytest', '/ws/src/demo'),
    ('[ -d src ] && cd src/demo\npytest', None),
    ('true && cd src/demo; pytest', None),
    ('cd src && ls && cd demo; pytest', None),
    ('source setup.bash | cat && cd src/demo; pytest', None),
    ('! cd src && cd demo; pytest', None),  # cd demo runs only when cd src failed
    ('! { cd src; } && cd demo; pytest', None),
])
def test_a_cd_after_commands_taken_to_succeed_moves_the_directory_after_the_list(command, cwd):
    # a cd and a sourced file are taken to succeed; any other command before the cd may fail and skip it
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] == cwd and bool(run.get('lost')) == (cwd is None)


@pytest.mark.parametrize('command', ['cd /workspace || exit 1\ncolcon test --packages-select demo',
                                     'source /opt/ros/humble/setup.bash && cd /workspace/src\ncd demo && pytest test'])
def test_a_package_tested_after_a_cd_that_did_run_is_not_asked_for_again(state, command):
    assert not demo_asked(state, command)


@pytest.mark.parametrize('command,cwd,args', [
    ('ROS_DOMAIN_ID=$RANDOM colcon test --packages-select demo', '/ws', ['--packages-select', 'demo']),
    ('LD_LIBRARY_PATH=install/lib:$LD_LIBRARY_PATH pytest -q', '/ws', ['-q']),
    ('env PYTHONPATH=$PWD/src pytest', '/ws', []),
    ('DIR=$HOME cd src/demo && pytest', '/ws/src/demo', []),
])
def test_an_assignment_in_front_of_a_command_is_no_argument(command, cwd, args):
    # what the shell expands in it does not change which tests run
    run, = hook.test_runs(command, '/ws')
    assert (run['cwd'], run['args']) == (cwd, args) and 'lost' not in run
    assert hook.test_runs('ROS_DOMAIN_ID=1 pytest $TESTS', '/ws') == []


@pytest.mark.parametrize('command,runs', [
    ('status=(done failed); cd src/demo; pytest', [('/ws/src/demo', [])]),
    ('cmd=(pytest t2); cd src/demo; pytest t1', [('/ws/src/demo', ['t1'])]),
    ('cmd=(cd src/other); pytest', [('/ws', [])]),
    ('local -a dirs=(in out) n=1; pytest', [('/ws', [])]),
    ('declare -a x=(\n  done\n  esac\n); pytest', [('/ws', [])]),
    ('x+=(fi); pytest', [('/ws', [])]),
    ('x=(); pytest', [('/ws', [])]),
    ('x=(a) pytest', [('/ws', [])]),
    ('x=(a $(cd src/demo; pytest t3) b); pytest t1', [('/ws/src/demo', ['t3']), ('/ws', ['t1'])]),
    ('"done"; pytest', [('/ws', [])]),
    ("'fi' 2>/dev/null; pytest", [('/ws', [])]),
    ('\\esac; pytest', [('/ws', [])]),
])
def test_an_array_literal_holds_words_and_a_quoted_word_is_no_reserved_word(command, runs):
    # bash, Arrays: name=(...) assigns words; a $(...) in them still runs. XCU 2.4: a reserved word is unquoted
    found = hook.test_runs(command, '/ws')
    assert [(run['cwd'], run['args']) for run in found] == runs and not any('lost' in run for run in found)


@pytest.mark.parametrize('command', ['cd src/other && echo $(cd ..;) && pytest',
                                     'cd src/other && echo `cd ..` && pytest',
                                     'cd src/other && cat <(cd ..) && pytest',
                                     'cd src/other && echo $(cd ..;)\npytest'])
def test_a_cd_in_a_substitution_ends_with_it(command):
    run, = hook.test_runs(command, '/ws')
    assert run['cwd'] == '/ws/src/other' and 'lost' not in run


@pytest.mark.parametrize('command', ['cd a && ls && cd b; pytest', 'f() { cd src/demo; }; pytest', 'cd $DIR && pytest'])
def test_a_cd_that_is_not_followed_reaches_nothing(command):
    assert all(run.get('lost') for run in hook.test_runs(command, '/ws'))


HEREDOCS = [
    'cat <<EOF\ncolcon test --packages-select demo\nEOF',
    'cat <<-EOF\n\tcolcon test --packages-select demo\n\tEOF',
    "cat <<'EOF'\ncolcon test --packages-select demo\nEOF",
    'cat <<"EOF"\ncolcon test --packages-select demo\nEOF',
    'cat <<\\EOF\ncolcon test --packages-select demo\nEOF',
    'cat <<A <<B\nfirst\nA\ncolcon test --packages-select demo\nB',
    'cat <<EOF\ncolcon test --packages-select demo',
    'true;<<EOF cat\ncolcon test --packages-select demo\nEOF',
    'a|<<EOF cat\ncolcon test --packages-select demo\nEOF',
    'x=$(<<EOF cat\ncolcon test --packages-select demo\nEOF\n)',
    # a backslash ends a body line: the shell joins it with the terminator line (XCU 2.7.4); not read
    'cat <<EOF\nfoo\\\nEOF\ncolcon test --packages-select demo\nEOF',
]


@pytest.mark.parametrize('command', HEREDOCS)
def test_a_here_document_body_is_not_a_test_run(state, command):
    # POSIX.1-2024 XCU 2.7.4: the lines after the one with the operator are the document, input to the command
    assert hook.test_runs(command, '/workspace') == []
    assert demo_asked(state, command)


@pytest.mark.parametrize('command', [
    'cat <<EOF; colcon test --packages-select demo\nbody\nEOF',
    'cat <<EOF\nbody\nEOF\ncolcon test --packages-select demo',
    'echo "a<<b"; colcon test --packages-select demo',
])
def test_a_test_run_beside_a_here_document_still_counts(state, command):
    assert not demo_asked(state, command)


def test_a_here_string_is_not_a_test_run():
    assert hook.test_runs('cat <<<"colcon test --packages-select demo"', '/ws') == []


NOT_READ_WHOLE = [
    'colcon test --packages-skip ' + ' '.join('p%02d' % n for n in range(59)) + ' demo',
    'pytest ' + ' '.join('src/demo/t%02d.py' % n for n in range(60)) + ' --ignore=src/demo',
    'pytest ' + './' * 150 + 'src/other/test',
    'pytest src/demo/test ' + ' ' * 20000 + '--ignore=src/demo',
    'colcon test --packages-skip $SKIP',
    'colcon test --packages-skip "$(cat skip.txt)"',
    'pytest --ignore="$D" src',
    'cd src/demo && pytest -q $EXTRA',
]


@pytest.mark.parametrize('command', NOT_READ_WHOLE, ids=[
    '61 args', '60 targets', '310 characters', '20001 characters', '$SKIP', '$(cat)', '--ignore=$D', '$EXTRA'])
def test_a_test_command_not_read_whole_is_not_a_test_run(state, command):
    assert demo_asked(state, command)


@pytest.mark.parametrize('command', [
    'colcon test --packages-skip ' + ' '.join('p%02d' % n for n in range(58)),
    'pytest ' + './' * 140 + 'src/demo/test',
    'pytest src/demo/test' + ' ' * (20000 - len('pytest src/demo/test')),
])
def test_a_test_command_read_whole_still_counts(state, command):
    assert len(command) <= 20000 and not demo_asked(state, command)


def test_the_limits_on_a_test_command_are_where_1_12_1_cut_it():
    assert hook._read_whole(['x'] * 59) and not hook._read_whole(['x'] * 60)
    assert hook._read_whole(['x' * 299]) and not hook._read_whole(['x' * 300])


def test_a_cut_record_of_1_12_1_does_not_count(state):
    state('SessionStart', start_payload(), workspace(package_state=states()))
    cut = {'cwd': '/workspace', 'kind': 'colcon', 'args': ['--packages-skip'] + ['p%02d' % n for n in range(59)]}
    hook._log_append(hook._session_log(stop_payload(), '.tests'), [json.dumps(cut)])
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')))
    assert 'demo: `cd src/demo' in output['reason']


def test_a_cut_test_path_reaches_no_sibling_package(state):
    # The path names src/demoX; its first 300 characters name src/demo, a package beside it.
    word = './' * 146 + 'src/demoX/test'
    assert word[:300].endswith('/src/demo')
    assert demo_asked(state, 'pytest ' + word)


@pytest.mark.no_cover
def test_a_command_scan_stays_fast():
    command = ('cd src/a && pytest x; ' * 900)[:20000]
    used = cpu_clock()
    hook.test_runs(command, '/ws')
    assert used() < 0.5


# --- the session's own tests: which commands run them, and where ------------------------------------------------

def demo_reached(command, cwd='/ws'):
    """True when *command*, issued in *cwd*, counts as a test run of src/demo in the workspace /ws."""
    return any(hook._covers(json.dumps(run), '/ws', 'src/demo', 'demo', 'src/demo/test', ('.', []), [])
               for run in hook.test_runs(command, cwd))


def places(command, cwd='/ws'):
    """[(directory, whether it is unknown)] of the test runs in *command*."""
    return [(run['cwd'], bool(run.get('lost'))) for run in hook.test_runs(command, cwd)]


@pytest.mark.parametrize('command', [
    # the second spellings pytest has (main.py, fixtures.py, setuponly.py, setupplan.py), --cache-show, and a group of
    # letters with -h or -V in it (pytest 9 goes on after -vV, the releases before it do not)
    'pytest --collectonly src/demo', 'python3 -m pytest --funcargs', 'pytest --setuponly', 'pytest --setupplan',
    'pytest --cache-show', 'pytest --cache-show=x', 'pytest -qh', 'pytest -vV', 'python3 -m unittest -vh',
    # launch_testing prints the arguments of the launch file and returns
    'launch_test --show-args src/demo/test/x.launch.py', 'launch_test -vs src/demo/test/x.launch.py',
    # ctest lists the tests; argparse takes a shortened option; colcon takes off the space in front of an argument
    'colcon test --ctest-args -N', 'colcon test --ctest-args --show-only=json-v1', 'colcon test --hel',
    'colcon test --packages-select demo --pytest-args " --co"', 'colcon test --pytest-args " --help"',
    'colcon test --pytest-args -qh', 'colcon test --packages-select demo --ctest-args " -N"',
    'colcon test --ctest-args --print-labels',
    # the same written in one word with colcon's option, spelled out or shortened
    'colcon test --packages-select demo --pytest-args=--co', 'colcon test --pytest-args=" --collect-only"',
    'colcon test --ctest-args=-N', 'colcon test --pytest-a=-qh',
    # -V is the version for pytest, which is where colcon passes it
    'colcon test --pytest-args " -V"', 'colcon test --ctest-args " -V" --pytest-args -VV',
    'colcon test --ctest-args --output-on-failure --pytest-args -V', 'colcon test --ctest -V --pytest -V',
    # behind an option of a colcon plugin, -V is no argument of ctest
    'colcon test --ctest-args --output-on-failure --ignore-user-meta -V',
    'colcon test --ctest-args --output-on-failure --mixin debug -V',
    # the shell names the command
    'command -v pytest', 'command -V pytest', 'command -pv pytest',
])
def test_a_command_that_ends_without_running_a_test_is_no_test_run(state, command):
    assert demo_asked(state, command)


@pytest.mark.parametrize('command', [
    'python3 tool.py -m pytest', 'python3 -c "x" -m pytest', 'python3 - -m pytest', 'python3 -V -m pytest',
    'python3 -- tool.py -m pytest', 'python3 -h -m pytest', 'python3 tool.py -m unittest discover',
])
def test_dash_m_counts_only_among_the_interpreters_own_options(command):
    # CPython, Python/getopt.c: the options end at the first word that is none, `-` and `--` too, and at -c
    assert hook.test_runs(command, '/ws') == []


@pytest.mark.parametrize('command', ['python3 -Bm pytest src/demo', 'python3 -mpytest src/demo',
                                     'python3 -Im pytest src/demo', 'python3 -W -m -m pytest src/demo'])
def test_the_interpreters_options_before_dash_m_are_read_as_python_reads_them(command):
    assert hook.test_runs(command, '/ws') == [{'cwd': '/ws', 'kind': 'pytest', 'args': ['src/demo']}]


@pytest.mark.parametrize('command', [
    'pytest --trace-config src/demo', 'pytest --setup-show src/demo', 'pytest --cache-clear src/demo',
    'pytest -xvs src/demo', 'pytest -rA src/demo', 'python3 -B -m pytest src/demo',
    'python3 -W error -m pytest src/demo', 'python3 -Werror -m pytest src/demo',
    'python3 --check-hash-based-pycs always -m pytest src/demo', 'launch_test -v src/demo/test/x.launch.py',
    'launch_test src/demo/test/x.launch.py use_sim_time:=true', 'colcon test --ctest-args -VV',
    'colcon test --packages-select demo --pytest-args=-q', 'colcon test --ctest-args=-VV',
    'colcon test --ctest-args=-V', 'colcon test --ctest-args "-R hello"', 'colcon test --ctest-args="-V -L unit"',
    'colcon test --ctest-args " -V"', 'colcon test --ctest-args=" -V"', 'colcon test --ctest-args -V',
    'colcon test --packages-select demo --ctest-args " -R" hello " -V"',
    # an option of ctest's own ends nothing: -V after it is still for ctest
    'colcon test --packages-select demo --ctest-args --output-on-failure -VV',
    'colcon test --ctest-args --timeout 300 -V', 'colcon test --ctest-args --rerun-failed -VV',
    'colcon test --ctest-args --output-on-failure -V --packages-select demo',
    'colcon test --ctest -VV', 'colcon test --ctest-arg=-V',
    'pytest -kharness src/demo',
    'command -p pytest src/demo', 'command -v pytest && pytest src/demo',
])
def test_options_that_do_run_the_tests_still_count(state, command):
    assert not demo_asked(state, command)


@pytest.mark.parametrize('command,cwd', [
    ('env --chdir=src/clean python3 -m pytest', '/ws/src/clean'), ('env -Csrc/clean pytest', '/ws/src/clean'),
    ('env -C src/clean pytest', '/ws/src/clean'), ('env -iC src/clean pytest', '/ws/src/clean'),
    ('env --chdir src/clean A=1 colcon test', '/ws/src/clean'),
    ('timeout -k 5 30 env -C src/clean pytest', '/ws/src/clean'),
    ('cd src; env -C clean colcon test', '/ws/src/clean'),
    # one env goes to the last directory given only (coreutils, env.c); a second env starts where the first one went
    ('env -C /ws/src/demo -C src/clean pytest', '/ws/src/clean'),
    ('env --chdir=/ws/src/demo --chdir=src/clean pytest', '/ws/src/clean'),
    ('env -C src env -C clean pytest', '/ws/src/clean'),
    # no directory that is written out
    ('env --chdir= pytest', None), ('env --chdir=~/ws pytest', None),
])
def test_env_starts_a_test_in_the_directory_it_names(command, cwd):
    assert places(command) == [(cwd, cwd is None)]


@pytest.mark.parametrize('command', [
    'env --chdir=src/clean python3 -m pytest', 'env -C src/clean pytest', 'env --chdir=src/clean colcon test',
    'env --chdir=src/demo --chdir=src/clean pytest', 'env --chd=src/clean pytest', 'sudo --chdir=src/clean pytest',
])
def test_a_test_started_in_another_package_does_not_credit_the_changed_one(state, command):
    assert demo_asked(state, command)


@pytest.mark.parametrize('command', [
    'env --chd=src/clean pytest', 'env -S pytest', 'env --help pytest', 'env -0 pytest', 'timeout --help pytest',
    # sudo refuses -D, -T and -C unless the sudoers file allows them; -i starts in the home directory, -l lists
    'sudo --chdir=src/demo pytest', 'sudo -Dsrc/demo pytest', 'sudo -T5 pytest', 'sudo -i pytest', 'sudo -l pytest',
    # no such command, and what timeout and stdbuf refuse
    '30 pytest', '-q pytest', 'nice A=1 pytest', 'time -v pytest', 'timeout pytest src/demo', 'stdbuf pytest',
    'timeout 30x pytest src/demo', 'env --debug=1 pytest', 'env - -C src/demo pytest',
    # the shell's own commands, which another program does not find
    'env -C src/demo command pytest', 'env exec pytest src/demo', 'timeout 30 command pytest src/demo',
    'exec command pytest src/demo', 'sudo exec pytest src/demo',
])
def test_a_word_in_front_that_is_not_read_makes_no_test_run(command):
    assert hook.test_runs(command, '/ws') == []


@pytest.mark.parametrize('command', [
    'PYTEST_ADDOPTS=--co pytest', 'env PYTEST_ADDOPTS=--co pytest', 'PYTEST_ADDOPTS="$OPTS" colcon test',
    'COLCON_DEFAULTS_FILE=ci.yaml colcon test', 'COLCON_HOME=/tmp/ci colcon test',
    'pytest --pyargs clean.tests', 'pytest @list.txt', 'pytest -o testpaths=src/clean',
    'pytest -otestpaths=src/clean', 'pytest --override-ini=testpaths=src/clean', 'pytest -o addopts=--co',
    # pytest 8 reads the file here too, and an earlier one refuses the expression
    'pytest src/demo -k @smoke', 'pytest -m @smoke src/demo',
    # a configuration file that is named may choose the tests, or run none (addopts, testpaths, python_files)
    'pytest -c only.ini', 'pytest -c only.ini src/demo', 'pytest -conly.ini', 'pytest -c=only.ini',
    'pytest -qc only.ini', 'pytest -qconly.ini', 'pytest --config-file only.ini src/demo',
    'python3 -m pytest -q --config-file=only.ini', 'pytest -W ignore -c only.ini', 'pytest -c pytest.ini',
    'pytest -c conf/dev/null', 'pytest -c /dev/null -c only.ini',
    # the other settings that choose tests, and `=` after a short option, which argparse takes off
    'pytest -o python_files=check_*.py', 'pytest -opython_classes=Check', 'pytest --override-ini python_functions=x',
    'pytest --override-ini=norecursedirs=src', 'pytest -o=addopts=--co', 'pytest -qo=addopts=--co',
    # behind colcon, which passes an argument on without the space in front of it
    'colcon test --pytest-args -c only.ini', 'colcon test --pytest-args " -c" only.ini',
    'colcon test --pytest-args=-conly.ini', 'colcon test --pytest-args=-c only.ini',
    'colcon test --packages-select demo --pytest-args -q --config-file=only.ini',
    'colcon test --pytest-args " -o" addopts=--co', 'colcon test --pytest-args " -opython_files=x"',
    'colcon test --pytest-a " -c" only.ini --event-handlers console_direct+',
    'colcon test --pytest-args @list.txt', 'colcon test --pytest-args " --pyargs" clean.tests',
    # unittest: a directory that is not read, -c, which is no file there, and `discover` after an option, a module name
    'python3 -m unittest discover -ssrc/clean', 'python3 -m unittest discover --start-directory=src/clean',
    'python3 -m unittest -c src.clean.test.test_x', 'python3 -m unittest -v discover',
    'python3 -m unittest -v discover -s src/demo/test', 'python3 -m unittest -s src/demo/test',
])
def test_a_test_command_whose_tests_are_chosen_elsewhere_is_no_test_run(command):
    assert hook.test_runs(command, '/ws') == []


@pytest.mark.parametrize('command', [
    # the word after an option is its value, not a path in src/demo
    'cd src/demo; pytest --tb short ../clean/test', 'cd src/demo; pytest --log-cli-level INFO ../clean/test',
    'cd src/demo; pytest -r A ../clean/test', 'cd src/demo; pytest -vk fast ../clean/test',
    'cd src/demo; python3 -m unittest discover --pattern "test_*.py" -s ../clean/test',
    'cd src/demo; python3 -m unittest discover -vp "test_*.py" -s ../clean/test',
    # nor is the pattern after the directory, or an argument of the launch file
    'cd src/demo; python3 -m unittest discover ../clean/test "test_*.py"',
    'cd src/demo; launch_test ../clean/test/x.launch.py use_sim_time:=true',
    # unittest starts in the last directory it is given
    'python3 -m unittest discover -s src/demo/test src/clean/test',
    'python3 -m unittest discover -s src/demo/test -s src/clean/test',
    'python3 -m unittest discover -vs src/demo/test src/clean/test',
    'python3 -m unittest discover --start-directory src/demo/test src/clean/test',
    # pytest leaves out every test whose name starts so, seen from the directory of its configuration file
    'pytest --deselect src/demo', 'pytest --deselect=src/demo/test', 'pytest --deselect src/de',
    'pytest --deselect src/demo/test/test_', 'cd src/demo && pytest --deselect src/demo/test',
])
def test_a_word_that_is_no_path_to_test_does_not_reach_the_package(command):
    assert hook.test_runs(command, '/ws') and not demo_reached(command)


@pytest.mark.parametrize('command', [
    'cd src/demo; cd -P ../clean; pytest', 'cd src/demo; cd -- ../clean; pytest', 'cd src/demo; pushd +1; pytest',
    'cd src/demo ../clean; pytest', 'cd src/clean; sudo cd ../demo; pytest', 'cd src/clean; env cd ../demo; pytest',
    'cd src/clean; sudo source x && cd ../demo; pytest', 'builtin command cd src/clean && pytest',
    'cd src/$P/..; pytest', 'cd src/demo; env command cd ../clean && pytest',
])
def test_a_cd_this_shell_does_not_make_as_written_leaves_the_directory_unknown(command):
    # a program of its own cannot move the shell, and an option or a second directory is not read
    assert places(command) == [(None, True)]


@pytest.mark.parametrize('command', ['cd src/clean && pytest', 'env --chdir=src/clean pytest'])
def test_a_directory_below_an_unknown_one_is_not_the_checked_root(command):
    assert places(command, cwd=None) == [(None, True)] and not demo_reached(command, cwd=None)


@pytest.mark.parametrize('command', [
    'sudo -E env "PATH=$PATH" pytest src/demo', 'sudo --preserve-env=PATH pytest src/demo',
    'timeout -k5 2m pytest src/demo', 'timeout --signal=KILL 30 pytest src/demo', 'nice -n 10 pytest src/demo',
    'nice -10 pytest src/demo', 'stdbuf -oL pytest src/demo', 'env -i pytest src/demo', 'env - pytest src/demo',
    'time -p pytest src/demo', 'exec pytest src/demo', 'env --chdir=src/demo python3 -m pytest',
    'nice -- pytest src/demo', 'command exec pytest src/demo', 'time -p command pytest src/demo',
    'exec env pytest src/demo',
    'command cd src/demo && pytest', 'PYTEST_ADDOPTS= pytest src/demo',
    'PYTEST_ADDOPTS=-q launch_test src/demo/test/x.launch.py',
    # no configuration file, or an option that only looks like one
    'pytest -c /dev/null', 'pytest -c=/dev/null', 'pytest -qc/dev/null src/demo', 'pytest --config-file=/dev/null',
    'pytest -c ""', 'pytest --config-file=', 'pytest -k test_c -c /dev/null', 'pytest -k -conly.ini src/demo',
    'pytest -m config-file src/demo', 'pytest --rootdir src/demo', 'pytest --confcutdir=src/demo src/demo',
    'pytest -o=addopts= src/demo', 'pytest -o log_level=INFO', 'pytest -olog_level=INFO', 'pytest -o python_files=',
    'colcon test --pytest-args " -c" /dev/null', 'colcon test --pytest-args " -q" --event-handlers console_direct+',
    'colcon test --pytest-args " -k" test_c', 'colcon test --pytest-args -o log_level=INFO',
    'colcon test --ctest-args " -c" only.ini', 'colcon test --pytest-args " -q" --ctest-args -C Release',
    'COLCON_HOME= colcon test', 'pytest src/demo -k smoke', 'pytest -o addopts= src/demo',
    'pytest --deselect src/demo/test/test_x.py::test_a',
    'python3 -m unittest discover -s src/demo/test', 'python3 -m unittest discover -vs src/demo/test',
    'python3 -m unittest discover src/demo/test "test_*.py" src/demo',
    'python3 -m unittest discover --pattern "test_*.py" -s src/demo/test',
    'python3 -m unittest discover -s src/demo/test --top-level-directory src/demo',
    'python3 -m unittest discover --durations=5 -s src/demo/test', 'python3 -m unittest -v src/demo/test/test_x.py',
])
def test_a_test_run_with_words_that_change_nothing_about_it_still_counts(state, command):
    assert not demo_asked(state, command)


@pytest.mark.parametrize('command', [
    'pytest --ignore=src/demo/test/test_x.py', 'pytest --ignore src/demo/test/test_x.py',
    'pytest --ignore=./src/demo/../demo/test/test_x.py', 'pytest --deselect src/demo/test/test_x.py::test_a',
    'pytest --deselect=src/demo/test/test_x.py::', 'pytest --deselect src/demo/test/test_x.py::test_',
    'pytest -k no_such_test', 'pytest -m no_such_mark', 'pytest --lf', 'pytest src/demo/test/test_flake8.py',
    'pytest src/demo/test/test_x.py -k no_such_test',
    'colcon test --pytest-args " -k" no_such_test', 'colcon test --pytest-args " --ignore" test/test_x.py',
    'colcon test --pytest-args " --deselect" test/test_x.py::', 'colcon test --ctest-args -R no_such_test',
])
def test_a_run_of_a_part_of_the_tests_counts_whatever_the_part_holds(command):
    # Decided per command: that the test left out is the only one would be known only from the test files.
    assert demo_reached(command)


@pytest.mark.parametrize('command', [
    'pytest --ignore=src/demo/test', 'pytest --ignore src/demo', 'pytest "--ignore-glob=*test_x*"',
    'pytest --deselect src/demo/test/test_x.py', 'pytest src/clean',
])
def test_a_run_that_leaves_the_package_out_by_its_words_does_not_count(command):
    assert hook.test_runs(command, '/ws') and not demo_reached(command)


@pytest.mark.parametrize('command', [
    'timeout -s KILL 30 pytest src/demo', 'stdbuf -o L pytest src/demo', 'env -u A pytest src/demo',
    'sudo -u me pytest src/demo', 'exec -a tests pytest src/demo', '\\time -f %e pytest src/demo',
    'env -C src/demo pytest', 'pytest --tb short', 'pytest -vk fast',
])
def test_a_value_in_a_word_of_its_own_is_read_with_its_option(command):
    assert demo_reached(command)


# --- hooks_disabled (I03h) ---------------------------------------------------------------------------------------

def test_deeply_nested_manifest_does_not_disable_or_crash_hooks(tmp_path, monkeypatch):
    monkeypatch.delenv(hook.DISABLE_ENV, raising=False)
    (tmp_path / 'INSTALL_PROVENANCE.json').write_text('[' * 100000)
    assert hook.hooks_disabled('PreToolUse', root=tmp_path) is False
    skill = tmp_path / 'skill'
    (skill / 'scripts').mkdir(parents=True)
    for script in Path(hook.__file__).parent.glob('*.py'):
        (skill / 'scripts' / script.name).write_bytes(script.read_bytes())
    (skill / 'INSTALL_PROVENANCE.json').write_text('[' * 100000)
    result = subprocess.run([sys.executable, '-B', str(skill / 'scripts' / 'claude_hook.py'), 'Stop'],
                            input=json.dumps({'hook_event_name': 'Stop', 'cwd': str(tmp_path / 'empty'),
                                              'session_id': 's1', 'stop_hook_active': True}),
                            capture_output=True, text=True, timeout=60,
                            env={**os.environ, 'XDG_CACHE_HOME': str(tmp_path / 'cache')})
    assert result.returncode == 0 and 'Traceback' not in result.stderr
    assert isinstance(json.loads(result.stdout), dict)


# --- a start with no package is recorded (H01, S3) ---------------------------------------------------------------

def test_empty_workspace_start_is_recorded_whole(state):
    state('SessionStart', start_payload(), workspace(packages=0))
    record = stored()
    assert record['packages'] == {} and record['packages_complete'] is True and record['baseline_complete'] is True
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states()))
    assert 'demo: `cd src/demo && python3 -m pytest test -q`' in output['reason']


def test_empty_start_then_empty_stop_keeps_the_start(state):
    state('SessionStart', start_payload(), workspace(packages=0))
    before = stored()
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(packages=0))
    assert output == {} and stored() == before
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states()))
    assert 'demo: `cd src/demo' in output['reason']


def test_partial_empty_start_claims_no_new_package(state):
    state('SessionStart', start_payload(), workspace(packages=0, checks_skipped=['time limit reached: x']))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states()))
    assert 'demo:' not in output.get('reason', '')


def test_a_start_record_from_another_root_claims_nothing(state, tmp_path):
    first, second = tmp_path / 'x', tmp_path / 'y'
    first.mkdir()
    second.mkdir()
    state('SessionStart', start_payload(cwd=str(first)), workspace(packages=0, root=str(first)))
    (output, _error, _status), _calls = state('Stop', stop_payload(cwd=str(second)),
                                              workspace(package_state=states(), root=str(second)))
    assert 'demo:' not in output.get('reason', '')


def test_a_refused_scan_is_not_recorded(state, monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    state('SessionStart', start_payload(cwd=str(tmp_path)), workspace(packages=0, root=str(tmp_path)))
    assert not hook._workspace_state_path('session-1').exists()


def test_a_start_cut_only_by_the_findings_limit_still_knows_every_package(state):
    state('SessionStart', start_payload(), workspace([ISSUE], checks_skipped=['3 further findings are not listed']))
    record = stored()
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([ISSUE], packages=2, package_state=[DEMO, OTHER]))
    assert 'other: `cd src/other && python3 -m pytest test -q`' in output.get('reason', '')
    assert record['baseline_complete'] is False and record['packages_complete'] is True


# --- a package is followed whatever its path (H05) -------------------------------------------------------------

def long_path(length, word='pkg'):
    head = 'src/' + word + '/'
    return head + 'd' * (length - len(head))


@pytest.mark.parametrize('path', [long_path(199), long_path(200), long_path(201), long_path(225),
                                  long_path(199, '로봇 ws'), long_path(225, '로봇 ws')],
                         ids=['199', '200', '201', '225', 'ko 199', 'ko 225'])
def test_a_changed_package_is_followed_and_its_tests_named_whatever_its_path_length(state, path):
    package = dict(DEMO, path=path, tests=path + '/test')
    state('SessionStart', start_payload(), workspace(package_state=[package]))
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(package_state=[dict(package, fingerprint='b')]))
    line = 'demo: `cd {} && python3 -m pytest test -q` (in a built workspace: `colcon test --packages-select demo`)'
    assert line.format(shlex.quote(path)) in output['reason'].split('\n')
    assert stored()['tests_shown'] == [hook_contract.record_key(path)]
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(package_state=[dict(package, fingerprint='c')]))
    assert output == {}


def test_two_long_packages_with_a_long_common_prefix_stay_apart(state):
    common = 'src/' + 'c' * 210
    one, two = dict(DEMO, path=common + 'a' * 5, tests=common + 'a' * 5 + '/test'), dict(
        DEMO, package='other', path=common + 'b' * 15, tests=common + 'b' * 15 + '/test')
    state('SessionStart', start_payload(), workspace(packages=2, package_state=[one, two]))
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(packages=2, package_state=[dict(one, fingerprint='b'), two]))
    assert 'demo: `cd ' + one['path'] in output['reason'] and 'other:' not in output['reason']


def test_a_finding_made_in_a_long_path_package_is_handed_over(state):
    package = dict(DEMO, path=long_path(225))
    state('SessionStart', start_payload(), workspace(package_state=[package]))
    found = dict(SECOND, file=package['path'] + '/setup.py')
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace([found], package_state=[dict(package, fingerprint='b')]))
    assert output['decision'] == 'block' and package['path'] + '/setup.py:1' in output['reason']


def test_a_package_made_beside_a_long_path_package_counts_as_changed(state):
    package = dict(DEMO, path=long_path(225))
    state('SessionStart', start_payload(), workspace(package_state=[package]))
    record = stored()
    made = dict(OTHER, path='src/made', tests='src/made/test')
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(packages=2, package_state=[package, made]))
    assert 'other: `cd src/made && python3 -m pytest test -q`' in output.get('reason', '')
    assert record['packages_complete'] is True


def test_a_line_too_long_to_show_names_the_package_and_why(state):
    path = long_path(1500)
    package = dict(DEMO, path=path, tests=path + '/test')
    state('SessionStart', start_payload(), workspace(package_state=[package]))
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(package_state=[dict(package, fingerprint='b')]))
    assert ('demo: no test command is shown, because the package path is 1500 characters long, more than one line '
            'here holds; run `python3 -m pytest -q` in the package directory') in output['reason'].split('\n')
    assert path not in output['reason'] and stored()['tests_shown'] == [hook_contract.record_key(path)]


@pytest.mark.parametrize('path', ['src/demo (copy)', "src/it's", 'src/a`b', 'src/$(x)', 'src/caf\udce9'])
def test_a_path_a_command_is_not_built_from_is_followed_and_named_without_it(state, path):
    package = dict(DEMO, path=path, tests=path + '/test')
    state('SessionStart', start_payload(), workspace(package_state=[package]))
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(package_state=[dict(package, fingerprint='b')]))
    assert ('demo: no test command is shown, because its path holds characters this message does not show; run '
            '`python3 -m pytest -q` in the package directory') in output['reason'].split('\n')
    assert path not in json.dumps(output, ensure_ascii=False) and '\\udc' not in json.dumps(output)


def test_two_packages_of_one_name_say_so_when_no_command_is_shown(state):
    one, two = dict(DEMO, path='src/a (1)', tests='src/a (1)/test'), dict(DEMO, path='src/b', tests='src/b/test')
    state('SessionStart', start_payload(), workspace(packages=2, package_state=[one, two]))
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(packages=2, package_state=[dict(one, fingerprint='b'), two]))
    assert '(one of 2 packages of that name)' in output['reason']


@pytest.mark.parametrize('path', ['/abs', 'a/../b', '../x', 'C:/x', 'src\\demo', 'src/a\nb', '', '\ud800',
                                  'src//a', 'src/./a'])
def test_a_path_that_is_not_one_plain_relative_path_is_not_followed(path):
    assert not hook_contract.package_path(path)
    assert hook._package_states({'package_state': [dict(DEMO, path=path)]}) == {}


def test_packages_not_followed_are_said_once_without_their_path(state):
    refused = [dict(DEMO, path='../outside'), dict(DEMO, path='/abs/demo')]
    state('SessionStart', start_payload(), workspace(package_state=states()))
    for _ in range(2):
        (output, _error, _status), _calls = state('Stop', stop_payload(),
                                                  workspace(packages=3, package_state=states() + refused))
        if _ == 0:
            message = output['systemMessage']
            assert ('Note: 2 packages are not followed because their path is not a plain relative path' in message
                    and 'outside' not in message and '/abs' not in message)
        else:
            assert output == {}


def test_a_record_holds_long_paths_under_a_bounded_key(state):
    paths = ['src/' + '\U0001F916' * 150 + '%03d' % n for n in range(200)]
    many = [dict(DEMO, package='p%d' % n, path=path, tests=None) for n, path in enumerate(paths)]
    state('SessionStart', start_payload(), workspace(packages=200, package_state=many))
    record = stored()
    assert len(record['packages']) == 200 and all(len(json.dumps(key)) <= 210 for key in record['packages'])
    assert len(hook._workspace_state_path('session-1').read_bytes()) <= 200 * 120 + 4096


def test_a_record_of_1_12_1_does_not_call_a_package_it_could_not_hold_new(state):
    # 1.12.1 left out every package whose path its pattern refused, and still called the start whole.
    long = dict(DEMO, package='far', path=long_path(225), tests=long_path(225) + '/test')
    copy = dict(DEMO, package='copy', path='src/demo (copy)', tests='src/demo (copy)/test')
    path = hook._workspace_state_path('session-1')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'key_version': 2, 'baseline': [], 'baseline_complete': True,
                                'packages': {'src/demo': 'aaaa'}, 'root': '/workspace', 'shown': [], 'advised': []}))
    (output, _error, _status), _calls = state('Stop', stop_payload(),
                                              workspace(packages=3, package_state=states() + [long, copy]))
    assert output == {}


# --- the Stop output is composed once, every field bounded (S6: H02, H06, N07) -----------------------------------

REASON_MAX = len(hook.HANDOVER_PREFACE) + hook.HANDOVER_FEEDBACK
MESSAGE_MAX = len('ROS 2 validation: ') + hook.MAX_FEEDBACK


def bounded(output):
    """The Stop output keeps every field within its bound, with one prefix and one heading in the message."""
    assert len(output.get('reason', '')) <= REASON_MAX
    message = output.get('systemMessage', '')
    assert len(message) <= MESSAGE_MAX
    assert message.count('ROS 2 validation: ') <= 1 and message.count(hook.NOTICE_HEAD) <= 1
    return output.get('reason', '') + '\n' + message


@pytest.mark.parametrize('mode', ['handover', 'advise'])
def test_h02_a_finding_longer_than_the_room_is_shortened_and_the_next_is_given(state, monkeypatch, mode):
    monkeypatch.setenv(hook.WORKSPACE_ENV, mode)
    long = dict(ISSUE, message='first `quoted` ' + 'x' * 9000 + ' end of the first')
    short = dict(SECOND, message='the second finding')
    state('SessionStart', start_payload(), workspace([]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([long, short], package_state=CHANGED))
    text = bounded(output)
    assert 'first `quoted` xxx' in text and 'characters omitted; scripts/workspace_checks.py gives the whole' in text
    assert 'end of the first' in text and 'the second finding' in text
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([long, short], package_state=CHANGED))
    assert output == {}


@pytest.mark.parametrize('mode', ['handover', 'advise'])
def test_h02_consecutive_stops_always_make_progress(state, monkeypatch, mode):
    monkeypatch.setenv(hook.WORKSPACE_ENV, mode)
    sizes = [9000, 50, 3000, 7000, 400, 1200, 6900, 20, 4000, 2500] * 4
    issues = [dict(ISSUE, line=number + 1, message='finding %02d ' % number + 'x' * size)
              for number, size in enumerate(sizes)]
    state('SessionStart', start_payload(), workspace([]))
    seen = set()
    for _stop in range(40):
        (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(issues, package_state=CHANGED))
        if not output:
            break
        text = bounded(output)
        given = {number for number in range(len(issues)) if 'finding %02d ' % number in text} - seen
        assert given  # every Stop gives something new
        seen |= given
    assert output == {} and seen == set(range(len(issues)))


def test_h02_a_finding_in_many_places_is_one_bounded_line(state):
    issues = [dict(ISSUE, line=number) for number in range(1, 2001)]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(issues))
    line, = [line for line in bounded(output).split('\n') if "executable 'other'" in line]
    assert line.endswith('(2000 places: lines 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12 and 1988 more)')
    assert len(line) <= hook.ITEM_ROOM


@pytest.mark.parametrize('room', range(150, 1101, 50))
def test_h02_a_shortened_line_keeps_its_quotes_paired(room):
    message = ' '.join('`ros2 run demo node_%d`' % number for number in range(300))
    line = hook._compact('[error] src/demo/x.py:1: ', message, '', 'launch', room)
    assert len(line) <= max(room, len('[error] src/demo/x.py:1: (launch) ') + len(hook.COMPACT_MARK) + 4)
    assert line.count('`') % 2 == 0


def told_in(text, packages):
    """The paths of *packages* whose tests *text* asks for: by command, or by name with why no command is shown."""
    lines = text.split('\n')
    return [package['path'] for package in packages
            if any('`cd {} && python3 -m pytest test -q`'.format(package['path']) in line
                   or line.startswith(package['package'] + ': no test command is shown') for line in lines)]


@pytest.mark.parametrize('mode,size,count', [('handover', 150, 6), ('handover', 600, 24), ('advise', 150, 2),
                                             ('advise', 250, 24)])
def test_h06_tests_are_named_within_the_budget_and_only_those_named_are_recorded(
        state, monkeypatch, mode, size, count):
    monkeypatch.setenv(hook.WORKSPACE_ENV, mode)
    before, after = packages_with_tests(4500)
    issues = [dict(ISSUE, file=after[0]['path'] + '/launch/x.launch.py', message='finding %03d ' % number + 'x' * size)
              for number in range(count)]
    state('SessionStart', start_payload(), workspace([], packages=len(before), package_state=before))
    told = []
    for _stop in range(len(after) + 1):
        (output, _error, _status), _calls = state('Stop', stop_payload(),
                                                  workspace(issues, packages=len(after), package_state=after))
        text = bounded(output)
        assert ('decision' in output) == (mode == 'handover' and bool(output))
        now = told_in(text, after)
        assert not set(now) & set(told)  # a package is asked for once
        told += now
        assert stored()['tests_shown'] == [hook_contract.record_key(path) for path in told]
        if size == 150 and _stop == 0:  # a few findings
            # beside a few findings the tests are named by whole commands, as many as fit
            assert 0 < len(now) < len(after)
            assert all('`cd {} && python3 -m pytest test -q`'.format(path) in text for path in now)
    assert sorted(told) == sorted(package['path'] for package in after)


def test_n07_every_field_is_bounded_under_pressure(state):
    before, after = packages_with_tests(4500)
    issues = [dict(ISSUE, file=after[0]['path'] + '/launch/x.launch.py', message='finding %03d ' % number + 'x' * 600)
              for number in range(40)]
    old = [dict(SECOND, file='src/old/setup.py', message='old %03d ' % number + 'y' * 600) for number in range(40)]
    notes = ['note %02d ' % number + 'z' * 290 for number in range(12)]
    changed = [{'file': '/workspace/' + after[0]['path'] + '/f%02d.py' % number, 'line': 1, 'severity': 'error',
                'message': 'changed %02d ' % number + 'w' * 1500} for number in range(20)]
    state('SessionStart', start_payload(), workspace(old, packages=len(before), package_state=before))
    for mode in ('handover', 'advise'):
        os.environ[hook.WORKSPACE_ENV] = mode
        try:
            (output, _error, _status), _calls = state(
                'Stop', stop_payload(session_id='session-1'),
                workspace(issues + old, packages=len(after), package_state=after, checks_skipped=notes),
                changed_files(*changed))
        finally:
            del os.environ[hook.WORKSPACE_ENV]
        bounded(output)
        assert ('decision' in output) == (mode == 'handover')


def test_n07_the_safety_cut_of_a_message_is_never_needed(state, monkeypatch):
    texts = []
    real = hook.notice
    monkeypatch.setattr(hook, 'notice', lambda message: texts.append(message) or real(message))
    monkeypatch.setenv(hook.WORKSPACE_ENV, 'advise')
    issues = [dict(ISSUE, message='finding %03d ' % number + 'x' * 900) for number in range(40)]
    changed = [{'file': '/elsewhere/f%02d.py' % number, 'line': 1, 'severity': 'error',
                'message': 'w' * 1500} for number in range(20)]
    notes = ['note %02d ' % number + 'z' * 290 for number in range(12)]
    state('Stop', stop_payload(), workspace(issues, checks_skipped=notes), changed_files(*changed))
    assert texts and all(len(text) <= hook.MAX_FEEDBACK for text in texts)


def test_n07_twenty_changed_file_findings_are_given_over_two_stops(state):
    changed = [{'file': '/elsewhere/f%02d.py' % number, 'line': 1, 'severity': 'error',
                'message': 'changed finding %02d' % number} for number in range(20)]
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([]), changed_files(*changed))
    first = bounded(output)
    assert [n for n in range(20) if 'finding %02d' % n in first] == list(range(hook.STOP_ITEMS))
    assert hook.STOP_OMITTED in first
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([]), changed_files(*changed))
    assert [n for n in range(20) if 'finding %02d' % n in bounded(output)] == list(range(hook.STOP_ITEMS, 20))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([]), changed_files(*changed))
    assert output == {}


def test_n07_the_same_launch_error_from_both_checks_is_given_once(state):
    launch = {'file': 'src/demo/launch/demo.launch.py', 'line': 3, 'severity': 'error', 'check': 'launch',
              'message': 'Python syntax error: invalid syntax'}
    same = dict(launch, file='/workspace/src/demo/launch/demo.launch.py')
    del same['check']
    state('SessionStart', start_payload(), workspace([]))
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([launch], package_state=CHANGED),
                                              changed_files(same))
    assert bounded(output).count('Python syntax error: invalid syntax') == 1 and output['decision'] == 'block'


def test_n07_a_partial_check_that_found_no_package_is_said_beside_a_long_advisory(state):
    long = [{'file': '/elsewhere/f%02d.py' % number, 'line': 1, 'severity': 'warning', 'message': 'v' * 900}
            for number in range(5)]
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([], packages=0, checks_skipped=['time limit reached: no package found']),
        changed_files(*long))
    message = bounded(output)
    assert 'workspace check was partial and found no package. Skipped: time limit reached: no package found' in message
    assert '/elsewhere/f00.py:1' in message


# --- what the changed-file check did not check: every reason is given --------------------------------------------

def reasons(count, size=0):
    return ['package_xml: /elsewhere/p%02d%s/package.xml: not checked' % (number, 'd' * size)
            for number in range(count)]


def stop_with(state, notes, *issues):
    """The bounded text of one Stop whose changed-file check leaves *notes*."""
    (output, _error, _status), _calls = state(
        'Stop', stop_payload(), workspace([]),
        completed(1 if issues else 0, status='fail' if issues else 'pass', issues=list(issues), checks_skipped=notes))
    assert 'decision' not in output
    return bounded(output)


def lines_of(text, notes):
    lines = text.replace('ROS 2 validation: ', '').split('\n')
    return [note for note in notes if 'Skipped: ' + note in lines]


@pytest.mark.parametrize('count,size', [(1, 0), (12, 0), (13, 0), (15, 0), (40, 0), (13, 240), (9, 900)])
def test_every_reason_for_a_check_left_out_is_given_once(state, count, size):
    notes, given = reasons(count, size), []
    for _stop in range(count + 1):
        text = stop_with(state, notes)
        now = lines_of(text, notes)
        given += now
        assert len(now) <= hook.STOP_ITEMS
        assert (hook.STOP_OMITTED in text) == (len(given) < count)  # what waits is said
        if not now:
            break
    assert given == notes and not text.strip()


def test_a_reason_longer_than_its_room_is_shortened_and_holds_nothing_back(state):
    long = 'nav2_yaml: /elsewhere/' + 'd' * 6000 + '/nav2_params.yaml: larger than 1048576 bytes'
    notes = [long] + reasons(13)
    texts = [stop_with(state, notes) for _stop in range(4)]
    line, = [line for text in texts for line in text.split('\n') if 'nav2_params.yaml: larger than' in line]
    assert 'Skipped: nav2_yaml: /elsewhere/ddd' in line and 'characters omitted; the validator gives the whole' in line
    assert [note for text in texts for note in lines_of(text, notes)] == notes[1:]
    assert not texts[-1].strip()


def test_only_the_reason_that_changed_is_given_again(state):
    notes = reasons(13) + ['nav2_yaml: /elsewhere/a.yaml: not checked']
    while stop_with(state, notes).strip():
        pass
    notes[-1] = 'nav2_yaml: /elsewhere/b.yaml: not checked'
    text = stop_with(state, notes)
    assert lines_of(text, notes) == notes[-1:]
    assert not stop_with(state, notes).strip()


def test_a_reason_that_changes_at_every_stop_does_not_hold_back_the_others(state):
    # the count in it makes each report another one, and what was given before is given again
    notes, given = reasons(20), set()
    for stop in range(3):
        now = ['time limit reached: %d changed files were not checked' % (stop + 5)] + notes
        text = stop_with(state, now)
        assert lines_of(text, now)[0] == now[0]
        given |= set(lines_of(text, now))
    assert given >= set(notes)


def test_a_file_edited_at_every_stop_does_not_hold_back_the_findings_after_the_limit(state, tmp_path):
    edited, given = tmp_path / 'a.launch.py', set()
    for stop in range(3):
        edited.write_text('#' * stop)
        issues = [{'file': str(edited), 'line': number, 'severity': 'error', 'message': 'finding %02d.' % number}
                  for number in range(20)]
        text = stop_with(state, [], *issues)
        given |= {number for number in range(20) if 'finding %02d.' % number in text}
    assert given == set(range(20))


@pytest.mark.parametrize('count,more', [(12, []), (13, reasons(13)[12:])])
def test_a_record_of_1_12_1_holds_back_no_reason_it_did_not_give(state, count, more):
    notes = reasons(count)
    report = json.loads(completed(checks_skipped=notes).stdout)
    path = hook._advisory_state_path('session-1')
    path.parent.mkdir(parents=True)
    path.write_text(hook._advisory_fingerprint(report, hook.summarize(report)))
    given = [note for _stop in range(3) for note in lines_of(stop_with(state, notes), notes)]
    assert given == more


# --- one definition of what a record holds, shared by the adapter and the workspace hook (S1) ----------------------

def test_the_adapter_and_the_workspace_hook_share_one_record_form(tmp_path, monkeypatch):
    from scripts import skill_workspace_hook as workspace_hook
    long = 'src/' + 'd' * 230
    scope = {'version': 1, 'root': str(tmp_path), 'packages': {
        hook_contract.record_key('src/demo'): 'a', hook_contract.record_key(long): 'b'},
        'packages_complete': True, 'baseline': None, 'shown': []}
    assert hook_contract.record_key(long).startswith('/sha256/') and hook_contract.record_key('src/demo') == 'src/demo'
    assert workspace_hook._session_scope({hook.SCOPE_KEY: scope}, str(tmp_path), workspace_hook._modules()[2]) == scope
    monkeypatch.setenv('HOME', str(tmp_path))
    for path in (str(tmp_path), os.sep, str(tmp_path / 'ws')):
        assert workspace_hook._too_broad(path) == hook_contract.too_broad(path)
    assert hook.SCOPE_KEY == workspace_hook.SCOPE_KEY and hook.SCOPE_ENV == workspace_hook.SCOPE_ENV


def test_a_repeated_stop_leaves_the_record_as_it_was(state):
    state('SessionStart', start_payload(), workspace([ISSUE]))
    state('Stop', stop_payload(), workspace([ISSUE, SECOND], package_state=CHANGED))
    before = hook._workspace_state_path('session-1').read_bytes()
    now = workspace([ISSUE, SECOND, dict(SECOND, line=9, message='new')], package_state=CHANGED)
    (output, _error, _status), _calls = state('Stop', stop_payload(stop_hook_active=True), now)
    assert 'decision' not in output and hook._workspace_state_path('session-1').read_bytes() == before


# --- a session record that holds what can be no path ---------------------------------------------------------------

NO_PATH = {'nul': '/workspace\0', 'surrogate': '/work\ud800space'}


@pytest.mark.parametrize('value', NO_PATH.values(), ids=NO_PATH)
@pytest.mark.parametrize('key', ['checked_root', 'root'])
def test_a_recorded_root_that_is_no_path_does_not_stop_the_check(state, tmp_path, key, value):
    # os.path.realpath() raises for such a text. The start is then one of an unknown root: with checked_root it
    # tells nothing apart, and the findings are handed over once as they are without a start.
    root = str(tmp_path)
    state('SessionStart', start_payload(cwd=root), workspace([ISSUE], root=root))
    path = hook._workspace_state_path('session-1')
    path.write_text(json.dumps(dict(stored(), **{key: value})))
    stop = workspace([ISSUE, SECOND], root=root, package_state=CHANGED)
    (output, _error, status), calls = state('Stop', stop_payload(cwd=root), stop)
    assert status == 0 and output['decision'] == 'block'
    assert ISSUE['message'] in output['reason'] and SECOND['message'] in output['reason']
    known = key == 'root'  # checked_root still says which root the start is of
    assert ('not reported when this conversation started' in output['reason']) is known
    sent = json.loads(calls.call_args_list[0][1]['input'])
    assert (hook.SCOPE_KEY in sent) is known
    (output, _error, _status), _calls = state('Stop', stop_payload(cwd=root), stop)
    assert 'decision' not in output  # given once


@pytest.mark.parametrize('recorded,command,asked', [
    (NO_PATH['nul'], 'pytest src/other', True), (NO_PATH['surrogate'], 'pytest src/other', True),
    (NO_PATH['nul'], 'pytest src/demo/test', False),
    ('/gone', 'pytest src/other', True), ('/gone', 'cd /gone/src/demo && pytest', False)])
def test_a_report_without_a_usable_root_is_read_against_the_directory_of_the_session(state, recorded, command, asked):
    # The recorded one when it can be a path, or the one that was checked. With none at all every command would do.
    state('SessionStart', start_payload(), workspace(package_state=states()))
    path = hook._workspace_state_path('session-1')
    path.write_text(json.dumps(dict(stored(), root=recorded)))
    state('PreToolUse', tool_payload('Bash', command=command), completed())
    (output, _error, status), _calls = state(
        'Stop', stop_payload(), workspace(package_state=states('bbbb'), root='/no/such/dir'))
    assert status == 0 and ('src/demo && python3 -m pytest test -q`' in output.get('reason', '')) is asked


@pytest.fixture
def client(tmp_path, monkeypatch):
    """One event of a session in tmp_path/'ws', as the client gives it: to a process of its own."""
    for name in (hook.DISABLE_ENV, hook.WORKSPACE_ENV, 'SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))

    def run(event, **extra):
        done = subprocess.run([sys.executable, '-B', hook.__file__, event], capture_output=True, text=True, timeout=60,
                              input=json.dumps(dict(extra, hook_event_name=event, cwd=str(tmp_path / 'ws'),
                                                    session_id='session-1')))
        assert (done.returncode, done.stderr) == (0, '')
        return json.loads(done.stdout)
    return run


@pytest.mark.parametrize('value', NO_PATH.values(), ids=NO_PATH)
def test_a_recorded_root_that_is_no_path_end_to_end(tmp_path, client, value):
    # More findings than the report holds, so that the workspace hook reads the root of the start too.
    from tests.test_workspace_hook import crowded
    crowded(tmp_path / 'ws')
    assert client('SessionStart', source='startup') == {}
    path = hook._workspace_state_path('session-1')
    path.write_text(json.dumps(dict(stored(), checked_root=value, root=value)))
    assert "executable 'other' is not a console script of tp00" in client('Stop').get('reason', '')


@pytest.mark.parametrize('command,asked', [
    ('pytest src/demo -k "\ud55c\uae00"', False), ('pytest src/demo/test/test_driver.py::test_\ud55c', False),
    ('pytest src/demo src/\ud55c', True)], ids=['expression', 'name of a test', 'directory'])
def test_a_test_command_the_locale_of_the_hook_cannot_encode(tmp_path, monkeypatch, client, command, asked):
    # A shell starts it all the same. Only a directory is asked of the disk, and one that cannot be is none.
    from tests.test_workspace_checks import make_package
    package = make_package(tmp_path / 'ws' / 'src', files={'test/test_driver.py': 'def test_it():\n    assert True\n'})
    for name, value in (('LC_ALL', 'C'), ('PYTHONUTF8', '0'), ('PYTHONCOERCECLOCALE', '0')):  # ASCII, nothing else
        monkeypatch.setenv(name, value)
    assert client('SessionStart', source='startup') == {}
    (package / 'demo' / 'driver.py').write_text((package / 'demo' / 'driver.py').read_text() + '\n# edited\n')
    assert client('PreToolUse', tool_name='Bash', tool_input={'command': command}) == {}
    assert ('No test of these packages was run' in client('Stop').get('reason', '')) is asked


@pytest.mark.parametrize('damage', [
    {'args': ['src/\0x']}, {'args': ['src/demo/test', '--ignore', '\ud800']}, {'cwd': '/workspace\0'},
    {'cwd': '/\ud800'}, {'kind': 'colcon', 'args': [], 'cwd': '/workspace\0'},
    {'args': ['src/demo/test', '-k', 'a\0']}],
    ids=['argument', 'ignored path', 'directory', 'directory, surrogate', 'colcon', 'expression'])
def test_a_recorded_run_that_names_no_path_is_no_test_run(state, damage):
    # A shell never ran such a command. The record is kept for the whole session, so it must not end every Stop.
    state('SessionStart', start_payload(), workspace(package_state=states()))
    run = dict({'kind': 'pytest', 'args': ['src/demo/test'], 'cwd': '/workspace'}, **damage)
    hook._log_append(hook._session_log(stop_payload(), '.tests'), [json.dumps(run)])
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace(package_state=states('bbbb')))
    assert output['decision'] == 'block' and 'demo: `cd src/demo && python3 -m pytest test -q`' in output['reason']


@pytest.mark.parametrize('command,cwd,kept', [
    ('python3 -m pytest "src/\0x"', '/workspace', 0), ('cd "src/\0x" && pytest', '/workspace', 0),
    ('pytest "src/\ud800"', '/workspace', 0), ('pytest src/demo/test', '/workspace\0', 0),
    ('colcon test', '/workspace/\ud800', 0), ('pytest src/demo/test -k "a\0"', '/workspace', 0),
    ('pytest src/demo/test', '/workspace', 1), ('pytest "src/\udcff"', '/workspace', 1)])
def test_a_test_command_that_names_no_path_is_not_recorded(state, command, cwd, kept):
    # \udcff is how Python reads a byte that is not UTF-8 (os.fsdecode): a file may be named so.
    state('PreToolUse', dict(tool_payload('Bash', command=command), cwd=cwd), completed())
    assert len(hook._log_lines(hook._session_log(stop_payload(), '.tests'))) == kept


@pytest.mark.parametrize('exists', [False, True], ids=['no workspace', 'workspace'])
@pytest.mark.parametrize('event', ['SessionStart', 'Stop'])
def test_a_client_directory_that_is_no_path_does_not_stop_the_check(state, tmp_path, monkeypatch, event, exists):
    # SKILL_WORKSPACE names the directory to check, so the client's is only compared with it. When that one does
    # not exist, the report has no usable root, and the client's directory stands in.
    root = tmp_path / 'ws'
    monkeypatch.setenv('SKILL_WORKSPACE', str(root))
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    if exists:
        root.mkdir()
    payload = dict(start_payload() if event == 'SessionStart' else stop_payload(), cwd='/workspace\0')
    (output, _error, status), _calls = state(event, payload, workspace([ISSUE], root=str(root)))
    assert status == 0 and (ISSUE['message'] in output.get('reason', '')) is (event == 'Stop'), output


# --- no home directory to keep a record in -------------------------------------------------------------------------

@pytest.fixture
def homeless(monkeypatch):
    """No HOME, no XDG_CACHE_HOME and no entry in the user database, as in a container started with any uid."""
    import pwd
    monkeypatch.delenv('HOME', raising=False)
    monkeypatch.delenv('XDG_CACHE_HOME', raising=False)
    monkeypatch.setattr(pwd, 'getpwuid', Mock(side_effect=KeyError('no such uid')))


def test_without_a_home_directory_a_destructive_command_is_still_refused(homeless):
    # The record of test commands is kept on the way to the validator; it must never cost the check.
    output, error, status = hook.run_hook('PreToolUse', tool_payload('Bash', command='rm -rf /'))
    assert status == 2 and output is None and error


def test_without_a_home_directory_the_findings_go_to_the_user(monkeypatch, homeless):
    answers = [workspace([ISSUE]), workspace([ISSUE]), completed(issues=[SECOND])]
    monkeypatch.setattr(hook.subprocess, 'run', Mock(side_effect=answers))
    assert hook.run_hook('SessionStart', start_payload()) == ({}, '', 0)
    output, _error, status = hook.run_hook('Stop', stop_payload())
    assert status == 0 and 'decision' not in output  # nothing can be remembered, so the turn is not continued
    assert ISSUE['message'] in output['systemMessage'] and SECOND['message'] in output['systemMessage']


# --- the root is not asked for again and again ----------------------------------------------------------------------

@pytest.mark.parametrize('linked', [False, True], ids=['root', 'link to the root'])
def test_the_adapter_asks_the_disk_about_the_root_a_few_times_only(state, tmp_path, monkeypatch, linked):
    # Each of these calls waits when the disk is slow, and only the client's time limit holds the adapter itself.
    root, link = tmp_path / 'ws', tmp_path / 'link'
    root.mkdir()
    link.symlink_to(root)
    cwd = str(link if linked else root)
    asked = {'stat': 0, 'lstat': 0}

    def counted(name):
        original = getattr(os, name)

        def call(path, *args, **kwargs):
            if path == str(root):
                asked[name] += 1
            return original(path, *args, **kwargs)
        return call

    def run(event, payload, *reports):
        asked.update(stat=0, lstat=0)
        (output, _error, _status), _calls = state(event, payload, *reports)
        return output, dict(asked)

    for name in asked:
        monkeypatch.setattr(os, name, counted(name))
    _output, start = run('SessionStart', start_payload(cwd=cwd), workspace([ISSUE], root=str(root)))
    found = [dict(SECOND, file=str(root / 'src' / 'demo' / 'setup.py'), line=line) for line in range(5)]
    output, stop = run('Stop', stop_payload(cwd=cwd), workspace([ISSUE], root=str(root), package_state=CHANGED),
                       changed_files(*found))
    assert ISSUE['message'] in output['reason'] and SECOND['message'] in output['reason']
    # At Stop: is it still there (as the session names it, and as the report does), the root itself, the changed
    # file in it, and, when the session came in through a link, whether both are one directory.
    assert (start, stop) == ({'stat': 1, 'lstat': 1}, {'stat': 1, 'lstat': 4} if linked else {'stat': 2, 'lstat': 2})


def test_only_packages_the_session_changed_are_compared_with_its_test_runs(state, monkeypatch):
    # The comparison resolves paths for every run and every package it is asked about.
    many = [{'package': 'p%02d' % n, 'path': 'src/p%02d' % n, 'fingerprint': 'a', 'tests': 'src/p%02d/test' % n}
            for n in range(20)]
    state('SessionStart', start_payload(), workspace(packages=20, package_state=many))
    state('PreToolUse', tool_payload('Bash', command='pytest src/p02/test'), completed())
    covers, asked = hook._covers, []
    monkeypatch.setattr(hook, '_covers', lambda run, root, path, *args: asked.append(path) or covers(
        run, root, path, *args))
    now = [dict(one, fingerprint='b') if one['package'] in ('p01', 'p02') else one for one in many]
    fixing = dict(ISSUE, file='src/p03/setup.py', message='new')
    (output, _error, _status), _calls = state('Stop', stop_payload(), workspace([fixing], packages=20,
                                                                                package_state=now))
    assert 'p01: `cd src/p01 && ' in output['reason'] and 'p03: `cd src/p03 && ' in output['reason']
    assert 'p02: `' not in output['reason']
    assert sorted(set(asked)) == ['src/p01', 'src/p02', 'src/p03']


def test_two_findings_on_one_line_name_the_line_once():
    issue = {'severity': 'warning', 'file': 'a.py', 'line': 6, 'message': 'twice', 'check': 'c'}
    assert hook._finding_parts('key', [issue, issue], None)[2] == ' (2 on this line)'
