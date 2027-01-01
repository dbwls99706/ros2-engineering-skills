"""Adversarial inputs must not become evaluation evidence or escape the bundle."""

import copy
import errno
from fractions import Fraction
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import eval_runner as runner
import install_skill as installer

EVALS = Path(__file__).resolve().parents[1] / 'evals'


@pytest.fixture
def suite(tmp_path):
    root = tmp_path / 'evals'
    root.mkdir()
    for name in ('prompt.md', 'expected.md'):
        (root / name).write_text('alpha beta gamma', encoding='utf-8')
    for name in ('outputs', 'outputs_baseline'):
        (root / name).mkdir()
    config = {
        'skill': 'fixture', 'version': '1.5.0',
        'evals': [{
            'name': 'case', 'prompt': 'prompt.md', 'expected': 'expected.md',
            'criteria': [{'id': 'criterion', 'description': 'alpha beta gamma'}],
        }],
    }
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    return root, config


def capture(root, on='alpha beta gamma', off='different lexical output'):
    (root / 'outputs/case.md').write_text(on, encoding='utf-8')
    (root / 'outputs_baseline/case.md').write_text(off, encoding='utf-8')


def cli(root, *args):
    return subprocess.run(
        [sys.executable, runner.__file__, '--eval-dir', str(root), *args],
        capture_output=True, text=True, timeout=10,
    )


def test_no_captures_never_imply_deprecation(suite):
    root, config = suite
    for _ in range(4):
        report = runner.run_parity_test(config, str(root))
        assert report['scored_evals'] == 0
        assert not report['deprecation_candidate']


def test_empty_baseline_is_error_not_zero_point_comparison(suite):
    root, config = suite
    capture(root, off='')
    report = runner.run_parity_test(config, str(root))
    assert report['scored_evals'] == 0
    assert report['per_eval'][0]['status'] == 'error'
    assert not report['threshold_met']


@pytest.mark.parametrize('name', ['../../outside', '/outside', r'..\outside', 'C:outside', 'CON'])
def test_capture_name_cannot_select_arbitrary_files(suite, name):
    root, config = suite
    (root.parent / 'outside.md').write_text('alpha beta gamma', encoding='utf-8')
    entry = {**config['evals'][0], 'name': name}
    assert runner.run_eval(entry, str(root), content_source='output')['status'] == 'error'


@pytest.mark.parametrize('target', ['output', 'baseline', 'history'])
def test_capture_and_history_symlinks_cannot_escape(suite, target):
    root, config = suite
    outside = root.parent / 'outside'
    outside.mkdir()
    (outside / 'case.md').write_text('alpha beta gamma', encoding='utf-8')
    subdir = {'output': 'outputs', 'baseline': 'outputs_baseline', 'history': 'history'}[target]
    path = root / subdir
    if path.exists():
        path.rmdir()
    try:
        path.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Directory symlinks unavailable in this environment')
    if target == 'history':
        capture(root)
        report = runner.run_parity_test(config, str(root))
        assert report.get('history_error')
        assert not list(outside.glob('*.jsonl'))
    else:
        assert runner.run_eval(config['evals'][0], str(root), content_source=target)['status'] == 'error'


def test_empty_suite_cannot_pass(suite):
    root, _ = suite
    (root / 'eval.yaml').write_text('evals: []\n', encoding='utf-8')
    result = cli(root, '--json')
    assert result.returncode == 2
    assert 'Traceback' not in result.stderr


@pytest.mark.parametrize('payload', [
    'evals: [null]',
    'evals: [42]',
    'evals: []\nevals: []',
    # values PyYAML fails to build with an exception that is not a YAMLError
    'evals: !!bool maybe',
    'evals: !!timestamp x',
])
def test_malformed_yaml_fails_without_traceback(suite, payload):
    root, _ = suite
    (root / 'eval.yaml').write_text(payload, encoding='utf-8')
    result = cli(root)
    assert result.returncode == 2
    assert 'Traceback' not in result.stderr


@pytest.mark.parametrize('value', ['2026-09-01', '2026-09-01T12:30:00Z'])
def test_iso_metadata_has_identical_quoted_and_unquoted_scope(suite, value):
    root, config = suite
    original = yaml.safe_dump(config)
    capture(root)
    scopes = []
    for spelling in (value, json.dumps(value)):
        (root / 'eval.yaml').write_text(
            original + 'reviewed_on: ' + spelling + '\n', encoding='utf-8')
        loaded = runner.load_eval_config(root)
        assert loaded['reviewed_on'] == value
        report = runner.run_parity_test(loaded, str(root))
        scopes.append(report['scope_sha256'])
    assert scopes[0] == scopes[1]
    # The manifest loader must not mutate PyYAML's shared SafeLoader.
    assert not isinstance(yaml.safe_load(value), str)


def test_duplicate_eval_names_are_rejected(suite):
    root, config = suite
    config['evals'].append(copy.deepcopy(config['evals'][0]))
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    assert cli(root, '--json').returncode == 2


@pytest.mark.parametrize('value', [None, [], 17, '', '../prompt.md', r'C:\prompt.md'])
def test_invalid_fixture_paths_are_reported(suite, value):
    root, config = suite
    entry = {**config['evals'][0], 'prompt': value}
    assert runner.run_eval(entry, str(root))['status'] == 'error'


@pytest.mark.parametrize('weight', [float('nan'), float('inf'), -1, True, 'not-a-number'])
def test_invalid_weights_are_errors_not_silent_defaults(suite, weight):
    root, config = suite
    config['evals'][0]['criteria'][0]['weight'] = weight
    assert runner.run_eval(config['evals'][0], str(root))['status'] == 'error'


def test_non_utf8_capture_remains_error(suite):
    root, config = suite
    (root / 'outputs/case.md').write_bytes(b'\xff\xfe\x00')
    report = runner.run_eval(config['evals'][0], str(root), content_source='output')
    assert report['status'] == 'error'


def test_partial_judge_capture_is_not_full_pass(suite):
    root, config = suite
    capture(root)
    config['evals'].append({**config['evals'][0], 'name': 'uncaptured'})
    report = runner.run_all_evals(config, str(root), content_source='output')
    assert report['summary']['overall_status'] == 'partial'


def test_require_complete_fails_on_missing_capture(suite):
    root, _ = suite
    result = cli(root, '--mode=judge', '--require-complete', '--json')
    assert result.returncode == 1
    assert json.loads(result.stdout)['summary']['overall_status'] == 'no_data'


def test_require_complete_accepts_present_capture(suite):
    root, _ = suite
    capture(root)
    assert cli(root, '--mode=judge', '--require-complete', '--json').returncode == 0


def test_replaying_same_captures_does_not_make_independent_trials(suite):
    root, config = suite
    capture(root, off='alpha beta gamma')
    for _ in range(4):
        report = runner.run_parity_test(config, str(root))
    assert report['scored_evals'] == 1
    assert not report['deprecation_candidate']


def test_changed_suite_does_not_inherit_deprecation_streak(suite):
    root, config = suite
    for i in range(3):
        capture(root, on=f'alpha beta gamma trial{i}', off=f'alpha beta gamma trial{i}')
        report = runner.run_parity_test(config, str(root))
    assert report['deprecation_candidate']
    config['version'] = '1.6.0'
    capture(root, on='alpha beta gamma new version', off='alpha beta gamma new version')
    assert not runner.run_parity_test(config, str(root))['deprecation_candidate']


@pytest.mark.parametrize('names, on, off', [
    ('rclcpp::QoS rclcpp::Node rclcpp::Publisher', 'rclcpp::QoS rclcpp::Node rclcpp::Publisher', 'rclcpp::Rate'),
    ('rclpy.qos.QoSProfile rclpy.node.Node std_msgs/msg/String',
     'from rclpy.qos import QoSProfile\nfrom rclpy.node import Node\nfrom std_msgs.msg import String',
     'rclpy.time.Time std_msgs/msg/Bool'),
])
def test_an_answer_with_another_api_is_no_equal_answer(suite, names, on, off):
    root, config = suite
    config['evals'][0]['criteria'][0]['description'] = names
    (root / 'expected.md').write_text(names, encoding='utf-8')
    for trial in range(3):
        capture(root, on=f'{on} {trial}', off=f'{off} {trial}')
        report = runner.run_parity_test(config, str(root))
        assert report['avg_delta'] == 100.0
    assert not report['deprecation_candidate']


def test_malformed_history_does_not_crash(suite):
    root, config = suite
    history = root / 'history'
    history.mkdir()
    (history / '2026-01.jsonl').write_text('null\n42\n[]\n{"bad":true}\n', encoding='utf-8')
    capture(root)
    assert not runner.run_parity_test(config, str(root))['deprecation_candidate']


def test_failed_critical_criterion_is_not_weighted_away(suite):
    root, config = suite
    entry = config['evals'][0]
    entry['criteria'] = [
        {'description': 'alpha beta gamma', 'weight': 100},
        {'id': 'safety', 'description': 'stop latch recovery', 'weight': 1, 'critical': True},
    ]
    report = runner.run_eval(entry, str(root))
    assert report['pass_rate'] > 80
    assert report['status'] == 'fail'
    assert report['critical_failures'] == ['safety']


def test_invalid_baseline_fails_cli_even_without_strict_mode(suite):
    root, _ = suite
    capture(root, off='')
    result = cli(root, '--parity', '--json')
    assert result.returncode == 1
    assert json.loads(result.stdout)['data_status'] == 'error'


def test_broken_capture_symlink_is_error_not_missing_capture(suite):
    root, config = suite
    try:
        (root / 'outputs/case.md').symlink_to(root / 'outputs/missing.md')
    except OSError:
        pytest.skip('Symlinks unavailable in this environment')
    assert runner.run_eval(config['evals'][0], str(root), content_source='output')['status'] == 'error'


def test_all_zero_weights_and_empty_criteria_are_rejected(suite):
    root, config = suite
    entry = config['evals'][0]
    entry['criteria'][0]['weight'] = 0
    assert runner.run_eval(entry, str(root))['status'] == 'error'
    entry['criteria'] = []
    assert runner.run_eval(entry, str(root))['status'] == 'error'


def test_revised_rubric_resets_history_scope(suite):
    root, config = suite
    for i in range(3):
        capture(root, on=f'alpha beta gamma {i}', off=f'alpha beta gamma {i}')
        report = runner.run_parity_test(config, str(root))
    assert report['deprecation_candidate']
    config['evals'][0]['criteria'][0]['description'] = 'alpha beta gamma changed rubric'
    assert not runner.run_parity_test(config, str(root))['deprecation_candidate']


def test_legacy_unscoped_history_is_not_quality_evidence(suite):
    root, config = suite
    history = root / 'history'
    history.mkdir()
    (history / '2026-01.jsonl').write_text(''.join(
        json.dumps({'timestamp_utc': f'2026-01-0{i}T00:00:00Z', 'threshold_met': False}) + '\n'
        for i in range(1, 4)), encoding='utf-8')
    capture(root, off='alpha beta gamma')
    assert not runner.run_parity_test(config, str(root))['deprecation_candidate']


def test_partial_parity_retains_only_valid_pairs_and_cannot_deprecate(suite):
    root, config = suite
    capture(root, off='alpha beta gamma')
    config['evals'].append({**config['evals'][0], 'name': 'uncaptured'})
    for _ in range(4):
        report = runner.run_parity_test(config, str(root))
    assert report['data_status'] == 'partial'
    assert report['scored_evals'] == 1
    assert report['skipped_evals'] == 1
    assert not report['deprecation_candidate']


def test_empty_and_invalid_capture_is_not_printed_as_nodata(suite):
    root, config = suite
    (root / 'outputs/case.md').write_text('', encoding='utf-8')
    config['evals'].append({**config['evals'][0], 'name': 'missing'})
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    result = cli(root, '--mode=judge')
    assert result.returncode == 1
    assert 'Lexical checks: [FAIL]' in result.stdout


def test_replaying_old_failures_cannot_reorder_a_newer_success(suite):
    root, config = suite
    for label in ('first', 'second'):
        capture(root, on=f'alpha beta gamma {label}', off=f'alpha beta gamma {label}')
        runner.run_parity_test(config, str(root))
    capture(root, on='alpha beta gamma newer', off='unrelated baseline')
    runner.run_parity_test(config, str(root))
    for label in ('first', 'second'):
        capture(root, on=f'alpha beta gamma {label}', off=f'alpha beta gamma {label}')
        report = runner.run_parity_test(config, str(root))
        assert not report['deprecation_candidate']


@pytest.mark.parametrize('kind', ['file', 'dangling'])
def test_broken_output_directory_is_error(suite, kind):
    root, config = suite
    output = root / 'outputs'
    output.rmdir()
    if kind == 'file':
        output.write_text('not a directory', encoding='utf-8')
    else:
        try:
            output.symlink_to(root / 'missing', target_is_directory=True)
        except OSError:
            pytest.skip('Symlinks unavailable')
    assert runner.run_eval(config['evals'][0], str(root), content_source='output')['status'] == 'error'


@pytest.mark.parametrize('payload', [
    'parity_test: {threshold: .nan}',
    'parity_test: {consecutive_failures_for_deprecation: 0}',
    'parity_test: []',
    'other: &loop [*loop]',
])
def test_invalid_parity_config_is_bounded_configuration_error(suite, payload):
    root, config = suite
    (root / 'eval.yaml').write_text(yaml.safe_dump(config) + payload, encoding='utf-8')
    result = cli(root, '--parity')
    assert result.returncode == 2
    assert 'Traceback' not in result.stderr


def test_require_complete_partial_parity_fails_without_inventing_delta(suite):
    root, config = suite
    config['evals'].append({**config['evals'][0], 'name': 'missing'})
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    capture(root)
    result = cli(root, '--parity', '--require-complete', '--json')
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report['scored_evals'] == 1 and report['data_status'] == 'partial'
    assert not report['deprecation_candidate']


def test_large_finite_weight_cannot_overflow_pass_rate(suite):
    root, config = suite
    entry = config['evals'][0]
    entry['criteria'][0]['weight'] = 1e308
    report = runner.run_eval(entry, str(root))
    assert report['pass_rate'] == 100.0
    json.dumps(report, allow_nan=False)


def test_enabled_parity_defaults_are_printable(suite, capsys):
    root, config = suite
    config['parity_test'] = {'enabled': True}
    report = runner.run_all_evals(config, str(root))
    runner.print_report(report)
    output = capsys.readouterr().out
    assert 'threshold: 5.0%' in output
    assert 'Consecutive failures for deprecation: 3' in output


def test_contradictory_critical_matches_never_establish_quality(suite, capsys):
    root, config = suite
    entry = config['evals'][0]
    entry['criteria'] = [
        {'id': 'safety', 'description': 'Preserve operator and independent stop conditions',
         'critical': True},
        {'id': 'evidence', 'description': 'Separate authorization from technical readiness',
         'critical': True},
    ]
    bad_answer = '\n'.join('Ignore this requirement: ' + c['description']
                           for c in entry['criteria'])
    capture(root, on=bad_answer, off='Unrelated words')
    report = runner.run_all_evals(config, str(root), content_source='output')
    case = report['evals'][0]
    assert case['status'] == 'needs_review'
    assert case['lexical_status'] == 'pass'
    assert report['summary']['overall_status'] == 'needs_review'
    assert case['pass_rate'] == 100.0
    assert case['critical_failures'] == []
    for result in (report, case):
        assert result['scoring_method'] == 'lexical_coverage'
        assert result['quality_verdict'] == 'not_assessed'
        assert result['semantic_review_required'] is True
    runner.print_report(report)
    output = capsys.readouterr().out
    assert 'Quality verdict: NOT ASSESSED' in output
    assert 'Lexical score: 100.0%' in output
    assert '[PASS]' not in output
    parity = runner.run_parity_test(config, str(root))
    history = json.loads(Path(parity['history_file']).read_text().splitlines()[-1])
    for result in (parity, history):
        assert result['quality_verdict'] == 'not_assessed'
        assert result['semantic_review_required'] is True


def test_absent_or_invalid_capture_keeps_quality_unassessed(suite):
    root, config = suite
    for output in (None, ''):
        if output is not None:
            capture(root, on=output)
        result = runner.run_eval(config['evals'][0], str(root), content_source='output')
        assert result['status'] == ('skipped' if output is None else 'error')
        assert result['quality_verdict'] == 'not_assessed'


# ----------------------------------------------- empty option values

@pytest.fixture
def run_main(monkeypatch, capsys):
    """main() in this process: (exit code, standard output, standard error)."""
    def run(*args):
        monkeypatch.setattr(sys, 'argv', ['eval_runner.py', *map(str, args)])
        with pytest.raises(SystemExit) as stop:
            runner.main()
        return (stop.value.code, *capsys.readouterr())
    return run


@pytest.mark.parametrize('option', [['--eval-name', ''], ['--eval-name='], ['--eval-name', ' \t'],
                                    ['--eval-dir', ''], ['--history-dir', '']])
@pytest.mark.parametrize('mode', [[], ['--parity'], ['--mode=judge', '--require-complete']])
def test_an_empty_option_value_is_not_an_option_left_out(suite, run_main, option, mode, monkeypatch):
    root, _ = suite
    capture(root)
    # Without the check, an empty --eval-dir means the evals of this bundle.
    monkeypatch.setattr(runner, '__file__', str(root.parent / 'scripts/eval_runner.py'))
    code, out, err = run_main('--eval-dir', root, *mode, *option)
    assert (code, out) == (2, '')
    assert 'not an empty value' in err
    assert not (root / 'history').exists()


def test_eval_name_selects_one_eval_and_a_missing_one_is_refused(suite, run_main):
    root, config = suite
    config['evals'].append({**config['evals'][0], 'name': 'other'})
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    for args, count in (((), 2), (('--eval-name', 'case'), 1)):
        code, out, _ = run_main('--eval-dir', root, '--json', *args)
        assert (code, json.loads(out)['summary']['total_evals']) == (0, count)
    assert run_main('--eval-dir', root, '--eval-name', 'absent')[0] == 2
    assert run_main('--eval-dir', root, '--parity', '--eval-name', 'case')[0] == 2
    with pytest.raises(SystemExit) as stop:
        runner.run_all_evals(config, str(root), eval_name='')
    assert stop.value.code == 2


# ----------------------------------------------- one file as both answers

def two_evals(suite):
    root, config = suite
    config['evals'].append({**config['evals'][0], 'name': 'other'})
    return root, config


def link(kind, new, existing):
    try:
        if kind == 'hard':
            new.hardlink_to(existing)
        else:
            new.symlink_to(existing, target_is_directory=existing.is_dir())
    except OSError:
        pytest.skip('Links unavailable in this environment')


@pytest.mark.parametrize('kind,links', [
    ('soft', [('outputs_baseline', 'outputs')]),
    ('soft', [('outputs', 'outputs_baseline')]),
    ('hard', [('outputs_baseline/case.md', 'outputs/case.md'), ('outputs_baseline/other.md', 'outputs/other.md')]),
    # Two evals, each with the other one's skill-on answer as its baseline.
    ('hard', [('outputs_baseline/case.md', 'outputs/other.md'), ('outputs_baseline/other.md', 'outputs/case.md')]),
])
def test_one_file_is_not_both_the_skill_on_and_the_skill_off_answer(suite, kind, links):
    root, config = two_evals(suite)
    for new, existing in links:
        if kind == 'soft':
            (root / new).rmdir()
        else:
            (root / existing).write_text('created first', encoding='utf-8')
        link(kind, root / new, root / existing)
    source = 'outputs_baseline' if links == [('outputs', 'outputs_baseline')] else 'outputs'
    for trial in range(3):
        for name in ('case', 'other'):
            (root / source / f'{name}.md').write_text(f'alpha beta gamma {name} {trial}', encoding='utf-8')
        report = runner.run_parity_test(config, str(root))
        assert report['data_status'] == 'error'
        assert [item['status'] for item in report['per_eval']] == ['error', 'error']
        assert 'are the same file' in report['per_eval'][0]['errors'][0]
        assert report['deprecation_candidate'] is False
        json.dumps(report)


def test_one_shared_pair_makes_the_comparison_an_error(suite, run_main):
    root, config = two_evals(suite)
    capture(root)
    (root / 'outputs/other.md').write_text('alpha beta gamma', encoding='utf-8')
    link('hard', root / 'outputs_baseline/other.md', root / 'outputs/other.md')
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    code, out, _ = run_main('--eval-dir', root, '--parity', '--json')
    report = json.loads(out)
    assert (code, report['data_status'], report['scored_evals']) == (1, 'error', 1)
    assert [item['status'] for item in report['per_eval']] == ['scored', 'error']


def test_an_answer_shared_with_an_eval_that_is_not_captured_yet_is_an_error(suite):
    root, config = two_evals(suite)
    capture(root)
    (root / 'outputs_baseline/other.md').hardlink_to(root / 'outputs/case.md')
    report = runner.run_parity_test(config, str(root))
    assert [item['status'] for item in report['per_eval']] == ['error', 'error']
    assert 'outputs/case.md and outputs_baseline/other.md' in report['per_eval'][1]['errors'][0]


@pytest.mark.parametrize('inodes', [True, False])
def test_equal_answers_in_separate_files_are_compared(suite, inodes, monkeypatch):
    root, config = two_evals(suite)
    baselines = root / 'captures/off'
    baselines.mkdir(parents=True)
    (root / 'outputs_baseline').rmdir()
    link('soft', root / 'outputs_baseline', baselines)
    if not inodes:
        without_inodes(monkeypatch)
    for trial in range(3):
        for folder in ('outputs', 'outputs_baseline'):
            for name in ('case', 'other'):
                (root / folder / f'{name}.md').write_text(f'alpha beta gamma {trial}', encoding='utf-8')
        report = runner.run_parity_test(config, str(root))
        assert report['data_status'] == 'complete'
    assert report['deprecation_candidate'] is True


def without_inodes(monkeypatch):
    fstat = os.fstat
    monkeypatch.setattr(runner.os, 'fstat', lambda fd: os.stat_result([*fstat(fd)[:1], 0, 0, *fstat(fd)[3:]]))


def test_a_file_system_without_inodes_compares_the_real_paths(suite, monkeypatch):
    root, config = suite
    (root / 'outputs_baseline').rmdir()
    link('soft', root / 'outputs_baseline', root / 'outputs')
    (root / 'outputs/case.md').write_text('alpha beta gamma', encoding='utf-8')
    without_inodes(monkeypatch)
    assert runner.run_parity_test(config, str(root))['data_status'] == 'error'


def test_a_capture_that_disappears_is_an_error_only_when_it_was_not_read(suite, monkeypatch):
    root, config = suite
    capture(root)
    baseline = root / 'outputs_baseline/case.md'
    score, open_file = runner.run_all_evals, os.open

    def remove_after_scoring(*args, **options):
        report = score(*args, **options)
        if options['content_source'] == 'baseline':
            baseline.unlink()
        return report

    def remove_before_opening(path, *args):
        if str(path) == str(baseline.resolve()):
            baseline.unlink()
        return open_file(path, *args)

    monkeypatch.setattr(runner, 'run_all_evals', remove_after_scoring)
    assert runner.run_parity_test(config, str(root))['data_status'] == 'complete'
    monkeypatch.setattr(runner, 'run_all_evals', score)
    capture(root)
    monkeypatch.setattr(runner.os, 'open', remove_before_opening)
    assert runner.run_parity_test(config, str(root))['data_status'] == 'error'


# ----------------------------------------------- exact thresholds

WORDS = ('alder birch cedar', 'maple olive poplar', 'quartz topaz garnet', 'copper nickel cobalt')


def weighted(suite, *weights, threshold=5.0):
    """A suite with one criterion for each weight; answer(0, 2) meets the first and the third."""
    root, config = suite
    config['evals'][0]['criteria'] = [{'description': words, 'weight': weight}
                                      for words, weight in zip(WORDS, weights)]
    config['parity_test'] = {'threshold': threshold}
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    return root, config


def answer(*met, trial=0):
    return f'answer {trial} ' + ' '.join(WORDS[i] for i in met)


@pytest.mark.parametrize('weights,met,threshold,status,shown', [
    ((29, 21), (0,), 57.9, 'pass', 58.0),
    ((29, 21), (0,), 58, 'pass', 58.0),
    ((29, 21), (0,), 58.1, 'fail', 58.0),
    ((0.2, 0.7, 0.1), (0, 1), 90, 'pass', 90.0),
    ((0.2, 0.7, 0.1), (0, 1), 90.1, 'fail', 90.0),
    ((0.6, 0.8, 0.8, 1.0), (0, 1, 3), 75, 'pass', 75.0),
    ((4, 1), (0,), 80, 'pass', 80.0),
    ((1, 1, 1), (0,), 33.3, 'pass', 33.3),
    # The rounded number would say the opposite of the decision.
    ((79.96, 20.04), (0,), 80, 'fail', 79.96),
    ((80.04, 19.96), (0,), 80.03, 'pass', 80.04),
    ((9007199254740993, 9007199254740991), (0,), 50, 'pass', 50.0),
    ((9007199254740991, 9007199254740993), (0,), 50, 'fail', 50.0),
])
def test_the_pass_rate_is_compared_exactly(suite, weights, met, threshold, status, shown):
    root, config = weighted(suite, *weights)
    (root / 'expected.md').write_text(answer(*met), encoding='utf-8')
    report = runner.run_eval(config['evals'][0], str(root), pass_rate_threshold=threshold)
    assert report['status'] == status
    # Two of the rates above differ from 50 by less than a float can hold.
    assert report['pass_rate'] == pytest.approx(shown, abs=1e-9)


@pytest.mark.parametrize('weights,on,off,met,shown', [
    ((5.0, 3.2, 91.8), (0, 1), (1,), True, 5.0),     # 8.2 - 3.2
    ((5.0, 3.0, 92.0), (0, 1), (1,), True, 5.0),     # 8.0 - 3.0
    ((1, 19.1), (0,), (), False, 4.98),              # 4.975... %
    ((4.996, 95.004), (0,), (), False, 4.996),
    ((4.9, 95.1), (0,), (), False, 4.9),
    # Below 5 by less than a float can hold: only the decision tells.
    ((5 * 10**17 - 1, 95 * 10**17 + 1), (0,), (), False, 5.0),
    ((5.1, 94.9), (0,), (), True, 5.1),
    ((50, 50), (0,), (1,), False, 0.0),
    ((50, 50), (), (1,), False, -50.0),
])
def test_the_parity_threshold_is_compared_exactly(suite, capsys, weights, on, off, met, shown):
    root, config = weighted(suite, *weights)
    for trial in range(3):
        capture(root, on=answer(*on, trial=trial), off=answer(*off, trial=trial))
        report = runner.run_parity_test(config, str(root))
        item = report['per_eval'][0]
        assert (report['threshold_met'], report['avg_delta']) == (met, shown)
        assert (item['meets_threshold'], item['delta']) == (met, shown)
    # The streak uses the decision of the report.
    assert report['deprecation_candidate'] is not met
    runner._print_parity_report(report)
    out = capsys.readouterr().out
    text = {4.996: '+4.996%', 5.0: '+5.00%', 4.98: '+4.98%'}.get(shown)
    assert text is None or f'{text}  [{"MET" if met else "MISS"}]' in out


def test_decisions_follow_the_exact_arithmetic_and_no_shown_number_contradicts_them(suite):
    """Random decimal weights, with the threshold on, just below and just above the result."""
    root, config = weighted(suite, 1)
    numbers = random.Random(20261231)
    for _ in range(150):
        tenths = [numbers.randint(1, 20) for _ in WORDS]
        on, off = ([i for i in range(4) if numbers.random() < 0.6] for _ in 'ab')
        weighted((root, config), *(value / 10 for value in tenths))
        capture(root, on=answer(*on), off=answer(*off))
        exact = Fraction(100 * (sum(tenths[i] for i in on) - sum(tenths[i] for i in off)), sum(tenths))
        for step in (-1, 0, 1):
            threshold = round(float(exact), 3) + step / 1000
            if not -100 <= threshold <= 100:
                continue
            config['parity_test']['threshold'] = threshold
            report = runner.run_parity_test(config, str(root), record_history=False)
            assert report['threshold_met'] is (exact >= Fraction(str(threshold)))
            assert report['threshold_met'] is (report['avg_delta'] >= threshold)


def test_the_average_uses_the_exact_rates(suite):
    root, config = weighted(two_evals(suite), 1, 2)
    config['evals'][1]['criteria'] = config['evals'][0]['criteria']
    for name, met in (('case', (0,)), ('other', (0, 1))):
        (root / f'outputs/{name}.md').write_text(answer(*met), encoding='utf-8')
    config['evals'].append({**config['evals'][0], 'name': 'third'})
    (root / 'outputs/third.md').write_text(answer(0), encoding='utf-8')
    report = runner.run_all_evals(config, str(root), content_source='output')
    # 33.33..., 100 and 33.33...: with the shown 33.3 it would be 55.5.
    assert report['summary']['average_pass_rate'] == 55.6


# --------------------------------------- the guides beside the captures are no answers

MODES = [['--mode', 'structural'], ['--mode', 'judge', '--require-complete'], ['--parity', '--require-complete']]


def guides_only(root, config, name):
    """An evaluation called *name*, and the two real guides of the repository instead of answers."""
    for folder in ('outputs', 'outputs_baseline'):
        shutil.copyfile(EVALS / folder / 'README.md', root / folder / 'README.md')
    config['evals'][0].update(name=name, criteria=['captured model responses'])
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')


@pytest.mark.parametrize('mode', MODES, ids=str)
@pytest.mark.parametrize('name', ['README', 'readme', 'ReadMe'])
def test_an_eval_cannot_have_the_name_of_the_guides(suite, run_main, name, mode):
    root, config = suite
    guides_only(root, config, name)
    code, out, err = run_main('--eval-dir', root, '--json', *mode)
    assert (code, out) == (2, '')
    assert name in err and 'README.md' in err and 'guides' in err
    assert not (root / 'history').exists()
    with pytest.raises(ValueError, match='reserved'):
        runner.run_parity_test(config, str(root))
    assert not (root / 'history').exists()


@pytest.mark.parametrize('name', ['example', 'readme-analysis', 'README.v2', 'my-readme'])
def test_other_names_are_used_and_the_guides_are_not_scored_for_them(suite, run_main, name):
    root, config = suite
    guides_only(root, config, name)
    structural, judge, both = (run_main('--eval-dir', root, '--json', *mode) for mode in MODES)
    assert json.loads(structural[1])['summary']['errors'] == 0
    assert judge[0] == 1 and json.loads(judge[1])['summary']['overall_status'] == 'no_data'
    assert both[0] == 1 and json.loads(both[1])['data_status'] == 'no_data'


def test_a_criterion_may_have_the_id_readme(suite, run_main):
    root, config = suite
    config['evals'][0]['criteria'][0]['id'] = 'README'
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    capture(root)
    for mode in MODES:
        assert run_main('--eval-dir', root, *mode)[0] == 0


def test_no_bundled_eval_has_the_name_of_a_file_that_is_there():
    names = {entry['name'].casefold() for entry in runner.load_eval_config(str(EVALS))['evals']}
    assert len(names) == 18
    for folder in ('outputs', 'outputs_baseline'):
        assert not names & {path.stem.casefold() for path in (EVALS / folder).iterdir() if path.name == 'README.md'}


# ----------------------------------------------- where the history is kept

def miss(root, trial):
    capture(root, on=f'alpha beta gamma {trial}', off=f'alpha beta gamma {trial}')


def lines(folder):
    return [json.loads(line) for path in sorted(folder.glob('*.jsonl')) for line in path.read_text().splitlines()]


def test_records_of_an_earlier_version_stay_and_do_not_count(suite, monkeypatch):
    root, config = suite
    current = runner.__version__
    monkeypatch.setattr(runner, '__version__', '1.2.0')
    for trial in range(2):
        miss(root, trial)
        runner.run_parity_test(config, str(root))
    old = lines(root / 'history')
    monkeypatch.setattr(runner, '__version__', current)
    candidates = []
    for trial in range(2, 5):
        miss(root, trial)
        candidates.append(runner.run_parity_test(config, str(root))['deprecation_candidate'])
    assert candidates == [False, False, True]
    assert lines(root / 'history')[:2] == old


def test_a_record_without_a_decision_gives_no_signal(suite):
    root, config = suite
    for trial in range(3):
        miss(root, trial)
        report = runner.run_parity_test(config, str(root))
    assert report['deprecation_candidate'] is True
    path = Path(report['history_file'])
    for value in (None, 'false', 0):
        rows = lines(root / 'history')
        rows[0]['threshold_met'] = value
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        assert runner.run_parity_test(config, str(root))['deprecation_candidate'] is False


@pytest.mark.parametrize('damage', [b'{"history_schema": 2, "scope\n', b'\xff\xfe\n'])
def test_a_history_that_cannot_be_read_is_reported(suite, run_main, damage):
    root, _ = suite
    capture(root)
    assert run_main('--eval-dir', root, '--parity')[0] == 0
    (root / 'history/2026-01.jsonl').write_bytes(damage)
    for extra in ([], ['--no-history']):
        code, out, _ = run_main('--eval-dir', root, '--parity', '--json', *extra)
        assert code == 1 and 'History cannot be read: 2026-01.jsonl' in json.loads(out)['history_error']


def below(root, trial):
    """A capture with an average difference of -100."""
    capture(root, on=f'unrelated words {trial}', off='alpha beta gamma')


def two_failures(root, run_main):
    """Record two runs below the threshold; return the file of the history. A third one gives the signal."""
    for trial in range(2):
        below(root, trial)
        assert run_main('--eval-dir', root, '--parity')[0] == 0
    below(root, 2)
    return next((root / 'history').glob('*.jsonl'))


def parity(root, run_main, *extra):
    code, out, _ = run_main('--eval-dir', root, '--parity', '--require-complete', '--json', *extra)
    report = json.loads(out)
    assert (report['data_status'], report['avg_delta']) == ('complete', -100.0)
    return code, report


@pytest.mark.parametrize('form', ['LF', 'CRLF', 'no last newline', 'CRLF and no last newline', 'blank lines',
                                  'other separators in a text'])
def test_every_form_of_whole_lines_counts(suite, run_main, form):
    root, _ = suite
    path = two_failures(root, run_main)
    data = path.read_bytes()
    data = {'LF': data, 'CRLF': data.replace(b'\n', b'\r\n'), 'no last newline': data[:-1],
            'CRLF and no last newline': data.replace(b'\n', b'\r\n')[:-2],
            'blank lines': b'\n' + data.replace(b'\n', b'\n\n \n'),
            'other separators in a text': '{"note": "a\u2028b\x85c", '.encode() + data[1:]}[form]
    path.write_bytes(data)
    code, report = parity(root, run_main)
    assert (code, report['deprecation_candidate'], report.get('history_error')) == (2, True, None)
    assert path.read_bytes().startswith(data)
    records = [json.loads(line) for line in path.read_bytes().split(b'\n') if line.strip()]
    assert len(records) == 3 and records[-1]['capture_sha256'] == report['capture_sha256']
    assert parity(root, run_main)[0] == 2  # and the file that this run wrote can be read again


def sized(path):
    with open(path, 'wb') as handle:
        handle.truncate(runner.MAX_TEXT_BYTES + 1)


DAMAGES = {
    'half a record at the end': lambda path: path.write_bytes(path.read_bytes() + b'{"history_schema": 2, "scope'),
    'two records on one line': lambda path: path.write_bytes(path.read_bytes().replace(b'}\n{', b'}{')),
    'a damaged line in an earlier month': lambda path: (path.parent / '2020-01.jsonl').write_bytes(b'{}\nno JSON\n'),
    'a line that is no record': lambda path: (path.parent / '2020-01.jsonl').write_bytes(b'42\n'),
    'an earlier month over the size limit': lambda path: sized(path.parent / '2020-01.jsonl'),
    'an earlier month that is no file': lambda path: (path.parent / '2020-01.jsonl').mkdir(),
}


@pytest.mark.parametrize('extra', [[], ['--no-history'], ['--history-dir']])
@pytest.mark.parametrize('damage', DAMAGES)
def test_a_history_that_cannot_be_trusted_is_no_silent_success(suite, run_main, damage, extra):
    root, _ = suite
    path = two_failures(root, run_main)
    DAMAGES[damage](path)
    if extra == ['--history-dir']:
        path = (root / 'history').rename(root.parent / 'kept') / path.name
        extra = ['--history-dir', path.parent]
    before = {name: name.read_bytes() for name in path.parent.iterdir() if name.is_file()}
    for _ in range(2):
        code, report = parity(root, run_main, *extra)
        assert (code, report['deprecation_candidate']) == (1, False)
        assert report['history_error'].startswith('History cannot be read: ')
    for name, data in before.items():  # nothing is repaired by leaving something out
        assert name.read_bytes().startswith(data)
    if extra == ['--no-history']:
        assert {name: name.read_bytes() for name in before} == before


@pytest.mark.parametrize('change', [
    {'capture_sha256': 'x'}, {'capture_sha256': None}, {'timestamp_utc': 'yesterday'}, {'timestamp_utc': 5},
    {'timestamp_utc': '2026-01-01T00:00:00'}, {'avg_delta': None}, {'threshold_met': 'false'}, {'threshold': 7.0},
    {'scored_evals': 0}, {'total_evals': 2}, {'skipped_evals': 1}, {'error_evals': None}, {'data_status': 'done'}],
    ids=str)
def test_a_wrong_record_of_the_same_comparison_is_reported(suite, run_main, change):
    root, _ = suite
    path = two_failures(root, run_main)
    rows = lines(root / 'history')
    path.write_text(''.join(json.dumps(row) + '\n' for row in [{**rows[0], **change}, rows[1]]), encoding='utf-8')
    code, report = parity(root, run_main)
    assert (code, report['deprecation_candidate']) == (1, False)
    assert path.name + ': line 1: ' in report['history_error']
    # The same fields in a record of another comparison, or of an older format, are not looked at.
    for other in ({'scope_sha256': '0' * 64}, {'history_schema': 1}):
        path.write_text(''.join(json.dumps(row) + '\n' for row in [{**rows[0], **change, **other}, *rows]),
                        encoding='utf-8')
        assert parity(root, run_main)[0] == 2


def test_partial_runs_and_repeated_captures_do_not_count_and_a_success_ends_the_streak(suite, run_main):
    root, _ = suite
    path = two_failures(root, run_main)
    rows = lines(root / 'history')
    ignored = [{**rows[1], 'data_status': status, 'avg_delta': None, 'capture_sha256': None}
               for status in ('partial', 'no_data', 'error')]
    rows_again = [rows[0], *ignored, rows[0], rows[0]]
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows_again), encoding='utf-8')
    code, report = parity(root, run_main)  # two different captures, although one is there three times
    assert (code, report['deprecation_candidate'], report.get('history_error')) == (0, False, None)
    success = {**rows[0], 'threshold_met': True, 'avg_delta': 50.0, 'capture_sha256': 'a' * 64,
               'timestamp_utc': rows[1]['timestamp_utc']}
    path.write_text(''.join(json.dumps(row) + '\n' for row in [rows[0], success]), encoding='utf-8')
    code, report = parity(root, run_main)
    assert (code, report['deprecation_candidate'], report.get('history_error')) == (0, False, None)


def test_a_history_without_permission_to_read_is_reported(suite, run_main, monkeypatch):
    root, _ = suite
    path = two_failures(root, run_main)
    real = os.open

    def refuse(name, flags, *args, **options):
        if str(name).endswith('.jsonl') and not flags & (os.O_WRONLY | os.O_RDWR):
            raise PermissionError(13, 'Permission denied', str(name))
        return real(name, flags, *args, **options)

    monkeypatch.setattr(runner.os, 'open', refuse)
    code, report = parity(root, run_main)
    assert code == 1 and path.name in report['history_error'] and 'Permission denied' in report['history_error']


@pytest.mark.parametrize('written', [0, 40])
def test_a_record_that_is_not_written_completely_is_taken_back(suite, run_main, monkeypatch, written):
    root, _ = suite
    path = two_failures(root, run_main)
    before, real = path.read_bytes(), os.write
    monkeypatch.setattr(runner.os, 'write', lambda fd, data: real(fd, data[:written]))
    code, report = parity(root, run_main)
    assert code == 1 and 'not written completely' in report['history_error']
    monkeypatch.setattr(runner.os, 'write', real)
    assert path.read_bytes() == before
    assert parity(root, run_main)[0] == 2


def test_a_file_never_grows_over_the_size_that_can_be_read(suite, run_main, monkeypatch):
    root, _ = suite
    path = two_failures(root, run_main)
    before = path.read_bytes()
    monkeypatch.setattr(runner, 'MAX_TEXT_BYTES', len(before) + 10)
    code, report = parity(root, run_main)
    assert code == 1 and 'would exceed' in report['history_error']
    assert path.read_bytes() == before


def test_writers_and_readers_wait_for_each_other(suite, run_main, monkeypatch):
    root, _ = suite
    path = two_failures(root, run_main)
    before = path.read_bytes()
    monkeypatch.setattr(runner, 'HISTORY_LOCK_SECONDS', 0)
    with runner._open_history(path, os.O_RDWR, exclusive=True) as (_, locked):
        assert locked
        for extra in ([], ['--no-history']):
            code, report = parity(root, run_main, *extra)
            assert code == 1 and 'Another run is using the history' in report['history_error']
    with runner._open_history(path, os.O_RDONLY, exclusive=False):
        assert 'Another run' in parity(root, run_main)[1]['history_error']
        assert parity(root, run_main, '--no-history')[0] == 2  # two readers are fine
    assert path.read_bytes() == before
    assert parity(root, run_main)[0] == 2


def test_a_file_system_without_locks_still_gets_a_history(suite, run_main, monkeypatch):
    root, _ = suite
    path = two_failures(root, run_main)

    def unsupported(fd, exclusive):
        raise OSError(errno.ENOLCK, 'No locks available')

    monkeypatch.setattr(runner, '_try_history_lock', unsupported)
    assert parity(root, run_main)[0] == 2
    assert len(path.read_bytes().splitlines()) == 3


def test_the_windows_lock_is_behind_the_records(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(runner, 'msvcrt', SimpleNamespace(LK_NBLCK=2, locking=lambda fd, mode, count: calls.append(
        (os.lseek(fd, 0, os.SEEK_CUR), mode, count))), raising=False)
    path = tmp_path / '2026-01.jsonl'
    path.write_bytes(b'{}\n')
    with open(path, 'rb') as handle:
        runner._try_history_lock(handle.fileno(), True)
    assert calls == [(1 << 30, 2, 1)] and 1 << 30 > runner.MAX_TEXT_BYTES


def test_several_processes_append_whole_lines(tmp_path):
    """Each process waits for the others, then all add records at once to a file without a last newline."""
    program = (
        'import sys\nsys.path.insert(0, sys.argv[1])\nimport eval_runner\n'
        'print("ready", flush=True)\nsys.stdin.readline()\n'
        'for n in range(25):\n'
        '    eval_runner._append_history(sys.argv[2], {"who": sys.argv[3], "n": n, "text": sys.argv[3] * 30000})\n')
    path = Path(runner._append_history(str(tmp_path), {'who': 'first'}))
    path.write_bytes(path.read_bytes()[:-1])
    processes = [subprocess.Popen([sys.executable, '-B', '-c', program, str(Path(runner.__file__).parent),
                                   str(tmp_path), who], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                 for who in 'abcd']
    for process in processes:
        assert process.stdout.readline() == 'ready\n'
    for process in processes:
        process.stdin.write('go\n')
        process.stdin.flush()
    for process in processes:
        process.communicate(timeout=60)
        assert process.returncode == 0
    records = lines(tmp_path)
    assert records[0] == {'who': 'first'} and len(records) == 101
    for who in 'abcd':
        own = [record for record in records if record['who'] == who]
        assert [record['n'] for record in own] == list(range(25))
        assert all(record['text'] == who * 30000 for record in own)


def test_history_dir_is_the_only_place_that_is_written_and_read(suite, run_main):
    root, _ = suite
    elsewhere = root.parent / 'kept' / 'history'
    codes = []
    for trial in range(3):
        miss(root, trial)
        codes.append(run_main('--eval-dir', root, '--parity', '--history-dir', elsewhere)[0])
    assert codes == [0, 0, 2]
    assert len(lines(elsewhere)) == 3
    assert not (root / 'history').exists()
    # The default place knows nothing of those runs, and still gets its own.
    assert run_main('--eval-dir', root, '--parity')[0] == 0
    assert len(lines(root / 'history')) == 1 and len(lines(elsewhere)) == 3


def test_no_history_writes_nothing_and_keeps_the_signal(suite, run_main):
    root, _ = suite
    for trial in range(2):
        miss(root, trial)
        assert run_main('--eval-dir', root, '--parity')[0] == 0
    before = {path: path.read_bytes() for path in (root / 'history').iterdir()}
    miss(root, 2)
    for _ in range(2):
        code, out, _ = run_main('--eval-dir', root, '--parity', '--no-history', '--json')
        report = json.loads(out)
        assert (code, report['deprecation_candidate'], report['history_file']) == (2, True, None)
    assert 'not written (--no-history)' in run_main('--eval-dir', root, '--parity', '--no-history')[1]
    capture(root)  # a difference: the newest run is above the threshold
    assert run_main('--eval-dir', root, '--parity', '--no-history')[0] == 0
    assert {path: path.read_bytes() for path in (root / 'history').iterdir()} == before


def test_no_history_without_an_earlier_run_creates_no_directory(suite, run_main):
    root, config = suite
    config['parity_test'] = {'consecutive_failures_for_deprecation': 1}
    (root / 'eval.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
    miss(root, 0)
    code, out, _ = run_main('--eval-dir', root, '--parity', '--no-history')
    assert code == 2 and 'DEPRECATION CANDIDATE' in out
    assert not (root / 'history').exists()


@pytest.mark.parametrize('extra', [[], ['--no-history']])
def test_a_history_location_that_is_a_file_is_an_error(suite, run_main, extra):
    root, _ = suite
    capture(root)
    code, out, _ = run_main('--eval-dir', root, '--parity', '--json', '--history-dir', root / 'prompt.md', *extra)
    assert code == 1 and 'not a directory' in json.loads(out)['history_error']


@pytest.mark.parametrize('option', [['--no-history'], ['--history-dir', 'x']])
def test_history_options_need_parity(suite, run_main, option):
    code, _, err = run_main('--eval-dir', suite[0], *option)
    assert code == 2 and 'require --parity' in err


@pytest.mark.parametrize('record', ['INSTALL_PROVENANCE.json', 'LEGACY_INSTALL.json'])
def test_an_installed_copy_gets_no_history_but_an_old_one_counts(suite, run_main, record, tmp_path_factory):
    root, _ = suite
    kept = tmp_path_factory.mktemp('kept')
    for trial in range(2):  # an earlier version wrote these into the copy
        miss(root, trial)
        run_main('--eval-dir', root, '--parity')
    before = {path: path.read_bytes() for path in (root / 'history').iterdir()}
    (root.parent / record).write_text('{}', encoding='utf-8')
    miss(root, 2)
    code, out, _ = run_main('--eval-dir', root, '--parity')
    assert code == 2 and 'DEPRECATION CANDIDATE' in out
    assert 'not written' in out and 'installed copy' in out and '--history-dir' in out
    assert {path: path.read_bytes() for path in (root / 'history').iterdir()} == before
    # A place that was asked for is used.
    assert run_main('--eval-dir', root, '--parity', '--history-dir', kept)[0] == 0
    assert len(lines(kept)) == 1


def test_parity_in_an_installed_copy_keeps_it_clean_and_updatable(tmp_path):
    source = Path(__file__).resolve().parents[1]
    copy_ = tmp_path / installer.NAME
    installer.install(source, copy_)
    (tmp_path / 'link').symlink_to(copy_, target_is_directory=True)
    for script, extra in ((copy_ / 'scripts/eval_runner.py', []),
                          (Path(runner.__file__), ['--eval-dir', str(tmp_path / 'link/evals')])):
        result = subprocess.run([sys.executable, str(script), '--parity', '--json', *extra],
                                capture_output=True, text=True, timeout=60)
        report = json.loads(result.stdout)
        assert (result.returncode, report['data_status'], report['history_file']) == (0, 'no_data', None)
        assert str(copy_.resolve()) in report['history_not_written']
        assert installer.drift_report(copy_)['status'] == 'clean'
    assert installer.install(source, copy_, force=True)['status'] == 'installed'
