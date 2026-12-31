"""Synthetic transport fixtures only; these are not model benchmark captures."""

import json
import os
from datetime import datetime, timezone

import pytest

from scripts import verify_eval_capture as capture

NOW = datetime(2026, 9, 7, tzinfo=timezone.utc)


def save(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')


@pytest.fixture
def bundle(tmp_path):
    (tmp_path / 'prompt.md').write_text('Diagnose QoS using evidence.', encoding='utf-8')
    suite = {'schema_version': 1, 'trials': 1, 'cases': [
        {'id': 'qos', 'prompt': 'prompt.md', 'criteria': ['Check live endpoints.']}]}
    suite_path = tmp_path / 'suite.json'
    save(suite_path, suite)
    manifest = {'schema_version': 1, 'skill_revision': 'a' * 40,
                'suite_sha256': capture.digest(suite_path), 'client': 'synthetic-test',
                'client_version': 'test', 'model': 'not-a-model',
                'generation_parameters': {},
                'environment': dict.fromkeys(('os', 'ros_distro', 'rmw', 'workspace_revision',
                                              'tool_permissions'), 'test'), 'runs': []}
    for condition in ('on', 'off'):
        run = {'case_id': 'qos', 'trial': 1, 'condition': condition,
               'session_id': condition, 'skill_loaded': condition == 'on',
               'captured_at': '2026-09-06T00:00:00Z',
               'prompt_sha256': capture.digest(tmp_path / 'prompt.md')}
        for kind in ('output', 'trace'):
            path = tmp_path / (condition + '-' + kind + '.txt')
            path.write_text('Synthetic ' + kind, encoding='utf-8')
            run[kind] = {'path': path.name, 'sha256': capture.digest(path)}
        manifest['runs'].append(run)
    manifest_path = tmp_path / 'capture.json'
    save(manifest_path, manifest)
    return manifest_path, suite_path, manifest, suite


def check(bundle):
    manifest_path, suite_path, manifest, _ = bundle
    save(manifest_path, manifest)
    return capture.validate(manifest_path, suite_path, now=NOW)


def test_complete_pair_is_integrity_only(bundle):
    report = check(bundle)
    assert report['status'] == 'integrity_valid' and report['pairs_checked'] == 1
    assert 'authenticity' in report['boundary']
    assert 'score' not in report


@pytest.mark.parametrize('field,value', [('runs', []), ('runs', None), ('schema_version', True),
                                         ('schema_version', 3), ('skill_revision', 'main'),
                                         ('suite_sha256', '0' * 64), ('client', ''),
                                         ('model', None), ('environment', {}),
                                         ('generation_parameters', [])])
def test_bad_manifest_is_failure(bundle, field, value):
    bundle[2][field] = value
    assert check(bundle)['status'] == 'invalid'


@pytest.mark.parametrize('field,value', [('case_id', []), ('case_id', 'unknown'),
                                         ('trial', True), ('trial', 2), ('condition', []),
                                         ('condition', 'baseline'), ('skill_loaded', False),
                                         ('skill_loaded', 'true'), ('session_id', ''),
                                         ('captured_at', '2026-10-01T00:00:00Z'),
                                         ('captured_at', '2026-09-06'), ('captured_at', 'bad'),
                                         ('prompt_sha256', '0' * 64), ('output', []),
                                         ('trace', {'path': 'missing', 'sha256': '0' * 64})])
def test_bad_run_is_failure(bundle, field, value):
    bundle[2]['runs'][0][field] = value
    assert check(bundle)['status'] == 'invalid'


def test_no_partial_pairs(bundle):
    bundle[2]['runs'].pop()
    assert 'Missing paired runs' in check(bundle)['errors'][0]


def test_duplicate_session_rejected(bundle):
    bundle[2]['runs'][1]['session_id'] = 'on'
    assert 'isolated' in check(bundle)['errors'][0]


def test_duplicate_run_rejected(bundle):
    bundle[2]['runs'].append(bundle[2]['runs'][0])
    assert 'duplicate' in check(bundle)['errors'][0]


def test_modified_artifact_rejected(bundle):
    (bundle[0].parent / 'on-output.txt').write_text('tampered', encoding='utf-8')
    assert 'hash mismatch' in check(bundle)['errors'][0]


def test_shared_artifact_path_rejected(bundle):
    bundle[2]['runs'][1]['trace'] = bundle[2]['runs'][0]['trace']
    assert 'own output and trace' in check(bundle)['errors'][0]


def test_answer_cannot_be_its_own_trace(bundle):
    bundle[2]['runs'][0]['trace'] = bundle[2]['runs'][0]['output']
    assert 'separate' in check(bundle)['errors'][0]


@pytest.mark.parametrize('path', ['../secret', '/etc/passwd', 'C:/secret', 'a\\b', '', None])
def test_unsafe_paths_rejected(tmp_path, path):
    with pytest.raises(ValueError):
        capture.local_file(tmp_path, path)


def test_symlink_escape_rejected(tmp_path):
    root = tmp_path / 'bundle'
    root.mkdir()
    outside = tmp_path / 'secret.txt'
    outside.write_text('data', encoding='utf-8')
    (root / 'escape').symlink_to(outside)
    with pytest.raises(ValueError):
        capture.local_file(root, 'escape')


def test_blank_artifact_rejected(bundle):
    file = bundle[0].parent / 'on-output.txt'
    file.write_text('   ', encoding='utf-8')
    bundle[2]['runs'][0]['output']['sha256'] = capture.digest(file)
    assert 'Blank text' in check(bundle)['errors'][0]


@pytest.mark.parametrize('key,value', [('trials', 0), ('trials', True), ('cases', []),
                                       ('schema_version', 3), ('cases', [None]),
                                       ('cases', [{'id': 'qos', 'criteria': []}])])
def test_invalid_suite(bundle, key, value):
    bundle[3][key] = value
    save(bundle[1], bundle[3])
    bundle[2]['suite_sha256'] = capture.digest(bundle[1])
    assert check(bundle)['status'] == 'invalid'


def test_duplicate_suite_case(bundle):
    bundle[3]['cases'] *= 2
    save(bundle[1], bundle[3])
    bundle[2]['suite_sha256'] = capture.digest(bundle[1])
    assert 'Duplicate suite case' in check(bundle)['errors'][0]


def test_duplicate_json_keys(tmp_path):
    file = tmp_path / 'duplicate.json'
    file.write_text('{"a":1,"a":2}', encoding='utf-8')
    with pytest.raises(ValueError, match='Duplicate'):
        capture.load_object(file)


def test_missing_capture_is_nonzero(bundle, capsys):
    assert capture.main([str(bundle[0].with_name('missing.json')), '--suite', str(bundle[1])]) == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'invalid'


def test_cli_valid_capture(bundle, capsys):
    assert capture.main([str(bundle[0]), '--suite', str(bundle[1])]) == 0
    assert json.loads(capsys.readouterr().out)['pairs_checked'] == 1


@pytest.fixture
def v2_bundle(bundle):
    bundle[2]['schema_version'] = 2
    for run in bundle[2]['runs']:
        run['execution_status'] = 'completed'
        run['duration_seconds'] = 1.0
    return bundle


def test_v2_on_without_activation_is_an_outcome_not_discarded_data(v2_bundle):
    v2_bundle[2]['runs'][0]['skill_loaded'] = False
    report = check(v2_bundle)
    assert report['status'] == 'integrity_valid'
    assert report['pairs_checked'] == 1
    assert report['execution_outcomes'] == {'completed': 2, 'failed': 0, 'timed_out': 0}
    assert 'score' not in report


@pytest.mark.parametrize('status', ['failed', 'timed_out'])
@pytest.mark.parametrize('loaded', [False, True, None])
def test_v2_unsuccessful_attempt_can_have_no_output(v2_bundle, status, loaded):
    run = v2_bundle[2]['runs'][0]
    run.update(execution_status=status, error='Synthetic failure record', output=None, skill_loaded=loaded)
    report = check(v2_bundle)
    assert report['status'] == 'integrity_valid'
    assert report['pairs_checked'] == 1
    assert report['execution_outcomes'][status] == 1
    assert report['unknown_loading_observations'] == int(loaded is None)


def test_v2_actual_empty_response_keeps_its_own_hashed_artifact(v2_bundle):
    run = v2_bundle[2]['runs'][0]
    output = v2_bundle[0].parent / run['output']['path']
    output.write_bytes(b'')
    run['output']['sha256'] = capture.digest(output)
    assert check(v2_bundle)['status'] == 'integrity_valid'


def test_v2_missing_completed_output_is_not_an_empty_response(v2_bundle):
    v2_bundle[2]['runs'][0]['output'] = None
    assert check(v2_bundle)['status'] == 'invalid'


def test_v2_unknown_loading_is_not_inferred_from_condition(v2_bundle):
    v2_bundle[2]['runs'][0]['skill_loaded'] = None
    report = check(v2_bundle)
    assert report['status'] == 'integrity_valid'
    assert report['unknown_loading_observations'] == 1


def test_v2_control_contamination_still_fails(v2_bundle):
    v2_bundle[2]['runs'][1]['skill_loaded'] = True
    assert 'Control run' in check(v2_bundle)['errors'][0]


@pytest.mark.parametrize('status', [None, 'skipped', 'success', [], 1])
def test_v2_unknown_execution_status_fails(v2_bundle, status):
    v2_bundle[2]['runs'][0]['execution_status'] = status
    assert check(v2_bundle)['status'] == 'invalid'


@pytest.mark.parametrize('field', ['output', 'skill_loaded'])
def test_v2_missing_observation_field_is_not_assumed_null(v2_bundle, field):
    v2_bundle[2]['runs'][0].pop(field)
    assert check(v2_bundle)['status'] == 'invalid'


@pytest.mark.parametrize('bad', [True, -1, float('nan'), float('inf'), '1', None])
def test_v2_invalid_duration_is_not_measurement(v2_bundle, bad):
    v2_bundle[2]['runs'][0]['duration_seconds'] = bad
    assert check(v2_bundle)['status'] == 'invalid'


def test_v2_failure_needs_an_error_and_a_nonempty_trace(v2_bundle):
    run = v2_bundle[2]['runs'][0]
    run.update(execution_status='failed', output=None)
    assert check(v2_bundle)['status'] == 'invalid'
    run['error'] = 'Synthetic failure'
    trace = v2_bundle[0].parent / run['trace']['path']
    trace.write_bytes(b'')
    run['trace']['sha256'] = capture.digest(trace)
    assert check(v2_bundle)['status'] == 'invalid'


def test_v2_partial_pair_still_fails_even_when_the_only_attempt_failed(v2_bundle):
    run = v2_bundle[2]['runs'].pop()
    assert run['condition'] == 'off'
    v2_bundle[2]['runs'][0].update(execution_status='failed', error='Synthetic failure', output=None)
    assert 'Missing paired runs' in check(v2_bundle)['errors'][0]


def test_v2_failed_attempts_cannot_reuse_trace(v2_bundle):
    first, second = v2_bundle[2]['runs']
    for run in (first, second):
        run.update(execution_status='failed', error='Synthetic failure', output=None)
    second['trace'] = first['trace']
    assert 'own output and trace' in check(v2_bundle)['errors'][0]


def test_v1_cannot_hide_a_declared_execution_failure(bundle):
    bundle[2]['runs'][0]['execution_status'] = 'failed'
    assert 'use schema 2' in check(bundle)['errors'][0]


def test_large_integer_duration_does_not_crash(v2_bundle):
    v2_bundle[2]['runs'][0]['duration_seconds'] = 10 ** 400
    assert check(v2_bundle)['status'] == 'integrity_valid'


def test_deeply_nested_manifest_returns_invalid(bundle):
    bundle[0].write_text('{"data":' + '[' * 2000 + '0' + ']' * 2000 + '}')
    assert capture.validate(bundle[0], bundle[1], now=NOW)['status'] == 'invalid'


@pytest.mark.parametrize('value,valid', [('verified_checkout', True), ('asserted', True),
                                         ('guessed', False), (None, False)])
def test_optional_revision_binding_is_an_enum(v2_bundle, value, valid):
    v2_bundle[2]['skill_revision_binding'] = value
    report = check(v2_bundle)
    assert (report['status'] == 'integrity_valid') is valid


def link(bundle, target, source):
    """Make one artifact a hard link to another one, with the hash that belongs to it."""
    root, runs = bundle[0].parent, bundle[2]['runs']
    old, new = (root / runs[number][kind]['path'] for number, kind in (target, source))
    old.unlink()
    os.link(new, old)
    runs[target[0]][target[1]]['sha256'] = capture.digest(old)


@pytest.mark.parametrize('target,source,message', [
    ((1, 'trace'), (0, 'trace'), 'own output and trace'), ((1, 'output'), (0, 'output'), 'own output and trace'),
    ((1, 'trace'), (0, 'output'), 'own output and trace'), ((1, 'output'), (0, 'trace'), 'own output and trace'),
    ((0, 'trace'), (0, 'output'), 'separate files')])
def test_a_hard_link_is_the_same_artifact_under_another_name(v2_bundle, target, source, message):
    link(v2_bundle, target, source)
    assert message in check(v2_bundle)['errors'][0]


def test_a_link_between_two_trials_of_one_condition_is_refused(v2_bundle):
    v2_bundle[3]['trials'] = 2
    save(v2_bundle[1], v2_bundle[3])
    v2_bundle[2]['suite_sha256'] = capture.digest(v2_bundle[1])
    root, runs = v2_bundle[0].parent, v2_bundle[2]['runs']
    for number, run in enumerate(json.loads(json.dumps(runs))):
        run.update(trial=2, session_id='second-%d' % number)
        for kind in ('output', 'trace'):
            path = root / ('second-' + run[kind]['path'])
            path.write_text('Synthetic second ' + kind, encoding='utf-8')
            run[kind] = {'path': path.name, 'sha256': capture.digest(path)}
        runs.append(run)
    assert check(v2_bundle)['status'] == 'integrity_valid'
    link(v2_bundle, (2, 'output'), (0, 'output'))
    assert 'own output and trace' in check(v2_bundle)['errors'][0]


def test_equal_or_empty_answers_in_separate_files_are_allowed(v2_bundle):
    for run in v2_bundle[2]['runs']:
        path = v2_bundle[0].parent / run['output']['path']
        path.write_bytes(b'')
        run['output']['sha256'] = capture.digest(path)
    assert check(v2_bundle)['status'] == 'integrity_valid'


def test_without_inodes_the_paths_are_compared(v2_bundle, monkeypatch):
    real = os.stat

    def no_inode(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        return os.stat_result((info[0], 0, *info[2:10]))

    monkeypatch.setattr(capture.os, 'stat', no_inode)
    assert check(v2_bundle)['status'] == 'integrity_valid'
    v2_bundle[2]['runs'][1]['trace'] = v2_bundle[2]['runs'][0]['trace']
    assert 'own output and trace' in check(v2_bundle)['errors'][0]


@pytest.mark.parametrize('suite_change,manifest_change,message', [
    ({'schema_version': 3, 'trials': 900}, {'client': ' '}, 'Unsupported suite schema'),
    ({'trials': 900}, {'client': ' '}, 'client must be a string'),
    ({'trials': 900, 'cases': []}, {'runs': []}, 'Suite trials must be'),
    ({'cases': []}, {'runs': []}, 'Suite must declare'),
    ({}, {'runs': [], 'prompts': {}}, 'prompts must name exactly'),
    ({}, {'runs': []}, 'No captured runs')])
def test_the_first_of_several_faults_is_the_one_reported(v2_bundle, suite_change, manifest_change, message):
    v2_bundle[3].update(suite_change)
    save(v2_bundle[1], v2_bundle[3])
    v2_bundle[2].update(suite_sha256=capture.digest(v2_bundle[1]), **manifest_change)
    [error] = check(v2_bundle)['errors']
    assert message in error


@pytest.mark.parametrize('schema', [1, 2])
def test_recorded_prompt_digests_are_optional_and_checked_when_present(bundle, schema):
    bundle[2]['schema_version'] = schema
    for run in bundle[2]['runs']:
        run['execution_status'] = 'completed'
    assert check(bundle)['status'] == 'integrity_valid'
    bundle[2]['prompts'] = {'qos': capture.digest(bundle[0].parent / 'prompt.md')}
    assert check(bundle)['status'] == 'integrity_valid'
    bundle[2]['prompts']['qos'] = '0' * 64
    assert 'Prompt changed since init: qos' in check(bundle)['errors'][0]
