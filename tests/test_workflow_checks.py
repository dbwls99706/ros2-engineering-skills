"""The CI steps that judge a client's output and the coverage of the unit tests fail when they should."""
import argparse
from collections import Counter
from copy import deepcopy
from fnmatch import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

from tests.check_client_listings import check_claude, check_gemini

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
VERSION = json.loads((ROOT / '.claude-plugin/plugin.json').read_text(encoding='utf-8'))['version']
posix_checkout = pytest.mark.skipif(os.name != 'posix' or not shutil.which('timeout') or not WORKFLOWS.is_dir(),
                                    reason='runs the bash steps of the workflows')

# What Claude Code 2.1.322 prints.
PLUGIN = {'id': 'ros2-engineering@inline', 'version': VERSION, 'scope': 'session', 'enabled': True,
          'installPath': str(ROOT)}
DETAILS = f'''ROS 2 Engineering (ros2-engineering) {VERSION}
  Description: Production-grade ROS 2 engineering guidance and validation tools.
  Source: ros2-engineering@inline

Component inventory
  Skills (1)  ros2-engineering-skills
  Agents (0)
  Hooks (3)  SessionStart, PreToolUse, Stop  (harness-only \u2014 no model context cost)
  MCP servers (0)

Per-component (rounded)
  component                always-on  on-invoke
  ros2-engineering-skills       ~170      ~4.1k
'''
# What Gemini CLI 0.58.0 prints; a description can have several lines.
SKILL_MD = '/tmp/a home/.gemini/skills/ros2-engineering-skills/SKILL.md'
OTHER = '''other-skill [Enabled]
  Description: two
lines

  Location:    /tmp/a home/.gemini/skills/other-skill/SKILL.md

'''
SKILL = f'''ros2-engineering-skills [Enabled]
  Description: ROS 2 engineering: rclcpp/rclpy.

  Location:    {SKILL_MD}

'''
HEADER = 'Discovered Agent Skills:\n\n'
NOTHING = 'No skills discovered.\n'


@pytest.mark.parametrize('entries,old,new,problem', [
    ([PLUGIN], '', '', None),
    ([{**PLUGIN, 'id': 'other@inline', 'installPath': '/x'}, {**PLUGIN, 'new_key': 1}], '', '', None),
    ([PLUGIN], 'SessionStart, PreToolUse, Stop  (', 'Stop,  PreToolUse, SessionStart (', None),
    ([PLUGIN], '  Skills (1)  ros2', '    Skills (1)     ros2', None),
    ([{**PLUGIN, 'enabled': False}], '', '', 'not enabled'),
    ([{**PLUGIN, 'enabled': 'false'}], '', '', 'not enabled'),
    ([{**PLUGIN, 'id': 'ros2-engineering-old@inline'}], '', '', '0 entries'),
    ([{**PLUGIN, 'id': 'other@inline', 'installPath': '/x/ros2-engineering'}], '', '', '0 entries'),
    ([PLUGIN, PLUGIN], '', '', '2 entries'),
    ([], '', '', '0 entries'),
    ([{**PLUGIN, 'version': '0.0.1'}], '', '', 'version'),
    ([{**PLUGIN, 'installPath': f'{ROOT}-old'}], '', '', 'loaded from'),
    ([{**PLUGIN, 'errors': ['Hook load failed']}], '', '', 'with errors'),
    ([PLUGIN], 'Stop  (', 'StopFailure  (', 'hook events'),
    ([PLUGIN], 'Hooks (3)  SessionStart, PreToolUse, Stop', 'Hooks (2)  SessionStart, PreToolUse', 'hook events'),
    ([PLUGIN], '(3)  SessionStart, PreToolUse, Stop', '(4)  SessionStart, PreToolUse, Stop, StopFailure',
     'hook events'),
    ([PLUGIN], 'Skills (1)', 'Skills (2)', 'counted'),
    ([PLUGIN], '  Skills (1)  ros2-engineering-skills', '  Skills (1)  ros2-engineering-skills-old', 'wrong skills'),
    # The name is still in the table of token costs.
    ([PLUGIN], '  Skills (1)  ros2-engineering-skills', '  Skills (0)', 'wrong skills'),
    ([PLUGIN], 'Source: ros2-engineering@inline', 'Source: other@inline', 'details are not of'),
])
def test_claude_must_load_this_plugin_with_its_skill_and_hooks(entries, old, new, problem):
    assert old in DETAILS
    details = DETAILS.replace(old, new) if old else DETAILS
    if problem is None:
        check_claude(json.dumps(entries), details)
    else:
        with pytest.raises(ValueError, match=problem):
            check_claude(json.dumps(entries), details)


@pytest.mark.parametrize('listing,expected,problem', [
    (HEADER + SKILL, SKILL_MD, None),
    ('A warning.\n' + HEADER + OTHER + SKILL, SKILL_MD, None),
    (HEADER + SKILL.replace('Location:    ', 'Location: ').replace('  Desc', '    Desc') + OTHER, SKILL_MD, None),
    (HEADER + SKILL.replace('[Enabled]', '[Disabled]') + OTHER, SKILL_MD, 'not enabled'),
    (HEADER + SKILL.replace('skills/SKILL.md', 'skills-old/SKILL.md'), SKILL_MD, 'is at'),
    (HEADER + SKILL.replace('.gemini', '.agents'), SKILL_MD, 'is at'),
    (HEADER + SKILL.replace('.gemini', '.agents') + OTHER.replace('other-skill/', 'ros2-engineering-skills/'),
     SKILL_MD, 'is at'),
    (HEADER + SKILL.replace('  Location:', '  Path:') + OTHER, SKILL_MD, 'is at'),
    (HEADER + SKILL.replace('skills [', 'skills-old ['), SKILL_MD, '0 entries'),
    (HEADER + SKILL + SKILL, SKILL_MD, '2 entries'),
    (NOTHING, SKILL_MD, '0 entries'),
    (NOTHING, 'absent', None),
    (HEADER + OTHER, 'absent', None),
    (HEADER + SKILL.replace('[Enabled]', '[Disabled]'), 'absent', 'before its installation'),
    ('', 'absent', 'not a list'),
])
def test_gemini_must_list_the_installed_copy(listing, expected, problem):
    if problem is None:
        check_gemini(listing, expected)
    else:
        with pytest.raises(ValueError, match=problem):
            check_gemini(listing, expected)


SHELLS = {None: ['-e'], 'bash': ['--noprofile', '--norc', '-eo', 'pipefail']}  # as GitHub starts them


def _shell(step, *outer):
    """The shell of *step*, else the default of its job, else that of the workflow."""
    defaults = [part.get('defaults', {}).get('run', {}).get('shell') for part in outer]
    return next((shell for shell in (step.get('shell'), *defaults) if shell), None)


def _bash(step, *outer):
    return ['bash', *SHELLS[_shell(step, *outer)], '-c', step['run']]


def _enforced(*parts):
    """A failure of none of these jobs and steps is ignored, and none is left out."""
    conditions = [re.sub(r'^\$\{\{|\}\}$|\s', '', str(part.get('if', 'success()'))) for part in parts]
    return (not any(part.get('continue-on-error') for part in parts)
            and set(conditions) <= {'success()', 'always()', '!cancelled()'})


def _judging_step(workflow, job, command, edit=lambda job, step: None):
    """The shell command of the step that runs *command*; its failure must fail the job."""
    workflow = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding='utf-8'))
    job = workflow['jobs'][job]
    step = next(step for step in job['steps'] if command in step.get('run', ''))
    edit(job, step)
    assert _enforced(job, step)
    return _bash(step, job, workflow)


PLUGIN_STEP = 'plugin-validation', 'plugin details'
GEMINI_STEP = 'discovery', 'gemini skills list'


@posix_checkout
@pytest.mark.parametrize('where', [('test.yml', *PLUGIN_STEP), ('client-discovery.yml', *GEMINI_STEP)])
def test_a_judging_step_that_is_switched_off_is_found(where):
    assert 'plugin-validation' in _workflow()['jobs']['ci-gate']['needs']
    for edit in (lambda job, step: step.update({'continue-on-error': True}),
                 lambda job, step: step.update({'if': False}),
                 lambda job, step: job.update({'continue-on-error': True})):
        with pytest.raises(AssertionError):
            _judging_step(*where, edit)
    _judging_step(*where, lambda job, step: step.update({'if': '${{ success() }}', 'continue-on-error': False}))


def _program(directory, name, text):
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text('#!/bin/bash\n' + text, encoding='utf-8')
    path.chmod(0o755)


@posix_checkout
@pytest.mark.parametrize('enabled,failing,passes', [
    (True, '', True), (False, '', False), (True, 'list', False), (True, 'details', False)])
def test_the_plugin_step_needs_the_right_output_and_exit_status(tmp_path, enabled, failing, passes):
    temp = tmp_path / 'runner temp'
    _program(tmp_path / 'bin', 'claude', '''[[ " $* " == *" list "* ]] && phase=list || phase=details
printf '%s' "${!phase}"
[[ $phase != "$failing" ]]
''')
    temp.mkdir()
    result = subprocess.run(
        _judging_step('test.yml', *PLUGIN_STEP), cwd=ROOT, capture_output=True, timeout=30,
        env={**os.environ, 'PATH': f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}", 'RUNNER_TEMP': str(temp),
             'list': json.dumps([{**PLUGIN, 'enabled': enabled}]), 'details': DETAILS, 'failing': failing})
    assert (result.returncode == 0) == passes, result.stderr


@posix_checkout
@pytest.mark.parametrize('before,after,status,passes', [
    (NOTHING, SKILL, 0, True), (NOTHING, SKILL, 1, False), (SKILL, SKILL, 0, False),
    (NOTHING, SKILL.replace('skills/SKILL.md', 'skills-old/SKILL.md'), 0, False), (NOTHING, NOTHING, 0, False)])
def test_the_gemini_step_needs_the_right_output_and_exit_status(tmp_path, before, after, status, passes):
    """The installer is replaced: this is about how the step judges the two listings."""
    temp = tmp_path / 'runner temp'
    temp.mkdir()
    installed = '"$RUNNER_TEMP/installed"'
    _program(tmp_path / 'bin', 'gemini', f'''[[ $1 == --version ]] && exit 0
[[ -e {installed} ]] || {{ printf '%s' "$before"; exit 0; }}
printf '%s' "$after"; exit {status}
''')
    _program(tmp_path / 'bin', 'python', f'''[[ $1 == scripts/install_skill.py ]] && exec touch {installed}
exec "{sys.executable}" "$@"
''')
    home = str(temp / 'gemini-discovery-home')
    result = subprocess.run(
        _judging_step('client-discovery.yml', *GEMINI_STEP), cwd=ROOT, capture_output=True,
        timeout=30, env={**os.environ, 'PATH': f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
                         'RUNNER_TEMP': str(temp), 'before': before, 'after': after.replace('/tmp/a home', home)})
    assert (result.returncode == 0) == passes, result.stderr


# Each of these has its own floor; for the others only the total counts. A new script needs a decision here.
OWN_FLOOR = {'benchmark_capture', 'claude_hook', 'install_skill', 'measure_context', 'skill_stop_hook',
             'skill_validate_hook', 'skill_workspace_hook', 'source_encoding', 'validate_skill',
             'verify_eval_capture', 'workspace_checks'}
TOTAL_ONLY = {'create_package', 'eval_runner', 'hook_contract', 'launch_supervisor', 'launch_validator',
              'qos_audit', 'qos_checker', 'rosbag2_qos_checker'}
PYTHONS = ['3.10', '3.11', '3.12', '3.13', '3.14']
REPORT = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
REPORT.add_argument('--fail-under', type=float, default=0)
REPORT.add_argument('--include')
REPORT.add_argument('--omit')


def _calls(shell, directory, failing=0):
    """The exit status of a step and the python commands it gave; command number *failing* exits with 1."""
    log = directory / 'calls'
    log.write_text('')
    # Only these programs are on PATH: the step can start nothing else.
    result = subprocess.run(shell, cwd=directory, capture_output=True, timeout=30,
                            env={'PATH': str(directory / 'bin'), 'LOG': str(log), 'FAILING': str(failing),
                                 'RUNNER_TEMP': str(directory), 'GITHUB_STEP_SUMMARY': str(directory / 'summary')})
    return result.returncode, [line.rstrip('\t').split('\t') for line in log.read_text().splitlines()]


def unit_job_problems(workflow, tmp_path):
    """What keeps the unit test job from testing every Python version with both coverage floors."""
    job = workflow['jobs']['unit-tests']
    matrix = job['strategy']['matrix']
    problems = []
    if sorted(matrix['python-version'], key=str) != PYTHONS or 'exclude' in matrix:
        problems.append('versions')
    setup = [step.get('with', {}).get('python-version', '') for step in job['steps']
             if step.get('uses', '').startswith('actions/setup-python@')]
    if [''.join(version.split()) for version in setup] != ['${{matrix.python-version}}']:
        problems.append('setup')
    if 'unit-tests' not in workflow['jobs']['ci-gate']['needs']:
        problems.append('not required')

    _program(tmp_path / 'bin', 'python', '''printf '%s\\t' "$@" >> "$LOG"; echo >> "$LOG"
count=0; while read -r _; do count=$((count + 1)); done < "$LOG"
[[ $count != "$FAILING" ]]
''')
    for name in ('bash', 'timeout', 'tee'):
        if not (tmp_path / 'bin' / name).exists():
            (tmp_path / 'bin' / name).symlink_to(shutil.which(name))
    steps = [step for step in job['steps']
             if any(command in step.get('run', '') for command in ('run_unit_tests.py', '-m coverage'))]
    commands = []
    if not _enforced(job, *steps):
        problems.append('not enforced')
    if {_shell(step, job, workflow) for step in steps} - set(SHELLS):
        return [*problems, 'shell']  # nothing is known about when such a step fails
    for step in steps:
        shell = _bash(step, job, workflow)
        status, calls = _calls(shell, tmp_path)
        if status or any(_calls(shell, tmp_path, number)[0] == 0 for number in range(1, len(calls) + 1)):
            problems.append('exit status')
        commands += calls

    scripts = sorted((ROOT / 'scripts').glob('*.py'))
    total, own = False, set()
    order = []
    for command in commands:
        order.append('test' if command[0] == 'tests/run_unit_tests.py' else ' '.join(command[1:3]))
        if order[-1] != 'coverage report':
            continue
        options, others = REPORT.parse_known_args(command[3:])
        if options.fail_under < 90 or options.omit or any(not word.startswith('-') for word in others):
            continue
        if options.include is None:
            total = True
        else:
            matched = [path.stem for path in scripts
                       if any(fnmatch(name, pattern) for pattern in options.include.split(',')
                              for name in (str(path), path.relative_to(ROOT).as_posix()))]
            own.update(matched if len(matched) == 1 else ())
    counted = Counter(order)
    if (counted['test'], counted['coverage combine']) != (1, 1) \
            or [name for name in order if name in ('test', 'coverage combine', 'coverage report')][:2] \
            != ['test', 'coverage combine']:
        problems.append('order')
    if not total:
        problems.append('total')
    if own != OWN_FLOOR:
        problems.append('own floor')
    return sorted(set(problems))


def _workflow():
    return yaml.safe_load((WORKFLOWS / 'test.yml').read_text(encoding='utf-8'))


def test_every_script_has_a_coverage_policy():
    assert not OWN_FLOOR & TOTAL_ONLY
    assert OWN_FLOOR | TOTAL_ONLY == {path.stem for path in (ROOT / 'scripts').glob('*.py')}


@posix_checkout
def test_the_unit_job_tests_every_version_with_both_coverage_floors(tmp_path):
    assert unit_job_problems(_workflow(), tmp_path) == []


def _job(**keys):
    return lambda job: job.update(keys)


def _on_step(command, **keys):
    return lambda job: next(step for step in job['steps'] if command in step.get('run', '')).update(keys)


def _in_step(command, old, new):
    def edit(job):
        step = next(step for step in job['steps'] if command in step.get('run', ''))
        assert old in step['run']
        step['run'] = step['run'].replace(old, new)
    return edit


def _versions(*versions, **more):
    return _job(strategy={'matrix': {'python-version': list(versions), **more}})


def _without(command):
    return lambda job: job.update(steps=[step for step in job['steps'] if command not in step.get('run', '')])


def _swap_reports(job):
    where = [number for number, step in enumerate(job['steps']) if 'coverage report' in step.get('run', '')]
    first, second = (job['steps'][number] for number in where)
    combine = 'python -m coverage combine\n'
    first['run'], second['run'] = combine + second['run'], first['run'].replace(combine, '')


OWN, TOTAL, TESTS = 'for module in', '--show-missing', 'run_unit_tests.py'


@posix_checkout
@pytest.mark.parametrize('edit,problems', [
    (_versions('3.10', '3.11', '3.13', '3.14'), ['versions']),
    (_versions('3.12'), ['versions']),
    (_versions(3.1, '3.11', '3.12', '3.13', '3.14'), ['versions']),
    (_versions(*PYTHONS, exclude=[{'python-version': '3.12'}]), ['versions']),
    (lambda job: job['steps'][1]['with'].update({'python-version': '3.12'}), ['setup']),
    (_in_step(OWN, 'python -m coverage report --include="*/${module}.py" --fail-under=90', 'true'), ['own floor']),
    (_in_step(OWN, 'claude_hook ', ''), ['own floor']),
    (_in_step(OWN, 'claude_hook ', 'claude_hooks '), ['own floor']),
    (_in_step(OWN, '=90', '=80'), ['own floor']),
    (_in_step(OWN, ' --fail-under=90', ''), ['own floor']),
    # All of them together over 90% says nothing about one of them.
    (_on_step(OWN, run='python -m coverage report --fail-under=90 --include=' + ','.join(
        f'*/{name}.py' for name in sorted(OWN_FLOOR))), ['own floor']),
    (_in_step(OWN, '=90', '=90 || true'), ['exit status']),
    (_without(OWN), ['own floor']),
    (_in_step(TOTAL, '=90', '=9'), ['total']),
    (_in_step(TOTAL, '=90', '=90 --omit="*/qos_audit.py"'), ['total']),
    (_in_step(TOTAL, 'python -m coverage report', 'echo python -m coverage report'), ['total']),
    (_in_step(TOTAL, '=90', '=90 | tee report.txt'), ['exit status']),
    (_in_step(TESTS, 'set -o pipefail\n', ''), ['exit status']),
    (_in_step(TESTS, 'pytest-output.log', 'pytest-output.log || true'), ['exit status']),
    (_in_step(TOTAL, 'python -m coverage combine\n', ''), ['order']),
    (_on_step(OWN, **{'continue-on-error': True}), ['not enforced']),
    (_on_step(TESTS, **{'if': False}), ['not enforced']),
    (_on_step(TOTAL, **{'if': "matrix.python-version == '3.12'"}), ['not enforced']),
    (_job(**{'continue-on-error': '${{ true }}'}), ['not enforced']),
    (_job(defaults={'run': {'shell': 'bash {0}'}}), ['shell']),  # without -e only the last module counts
    # The same checks in another form.
    (_versions('3.14', '3.13', '3.12', '3.11', '3.10'), []),
    (_in_step(OWN, 'skill_validate_hook skill_stop_hook', 'skill_stop_hook \\\n  skill_validate_hook'), []),
    (_in_step(OWN, '--include="*/${module}.py" --fail-under=90',
              '--fail-under 90 --include "scripts/$module.py"'), []),
    (_job(defaults={'run': {'shell': 'bash'}}), []),
    (_on_step(OWN, **{'if': '${{ !cancelled() }}'}), []),
    (_in_step(TOTAL, 'python -m coverage xml', 'python -m coverage report --format=markdown >> "$GITHUB_STEP_SUMMARY"\n'
              'python -m coverage xml'), []),
    (_in_step(TOTAL, '--show-missing --fail-under=90', '--fail-under=90 -m\npython --version'), []),
    (_on_step(OWN, shell='bash', name='Coverage of each module', **{'continue-on-error': False}), []),
    (_swap_reports, []),
])
def test_a_weaker_unit_job_is_found(tmp_path, edit, problems):
    workflow = deepcopy(_workflow())
    edit(workflow['jobs']['unit-tests'])
    assert unit_job_problems(workflow, tmp_path) == problems
