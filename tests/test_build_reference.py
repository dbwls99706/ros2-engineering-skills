"""R31: build and tracing commands in the references run as their upstream tools define them.

- The selective-build fence runs in bash against stub `git` and `colcon` tools that model
  colcon's package discovery and `colcon list` output (tests/fixtures/colcon_nested).
- `ros2 trace` command lines are parsed with argparse models of ros2trace per release.
- Statements about ament_target_dependencies() are parsed into per-distro status claims.
"""

import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess

import pytest

from tests.doc_fences import REFERENCES, fences

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'colcon_nested'
BUILD_FILES = ('workspace-build.md', 'engineering-principles.md', 'lifecycle-components.md',
               'migration-ros1.md', 'realtime.md', 'debugging.md')


# ---------------------------------------------------------------- selective build

def selective_build_fence(references=None):
    found = [f for f in fences('bash', files=['workspace-build.md'], references=references)
             if 'CHANGED_PKGS' in f.code and '--packages-above' in f.code]
    assert len(found) == 1, [f.where for f in found]
    return found[0].code


def run_selective_build(code, tmp_path):
    """Packages passed to `colcon build --packages-above`, or None if the build is skipped."""
    ws = tmp_path / 'ws'
    for line in (FIXTURE / 'layout.txt').read_text(encoding='utf-8').splitlines():
        if line.startswith('#') or not line.strip():
            continue
        name, path = line.split()
        (ws / path).mkdir(parents=True, exist_ok=True)
        (ws / path / 'package.xml').write_text('<package format="3"><name>%s</name></package>\n' % name,
                                               encoding='utf-8')
    for rel in (FIXTURE / 'changed.txt').read_text(encoding='utf-8').split():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text('', encoding='utf-8')
    stub_bin = tmp_path / 'bin'
    stub_bin.mkdir()
    for tool in ('colcon', 'git'):
        shutil.copy(FIXTURE / 'bin' / tool, stub_bin / tool)
        (stub_bin / tool).chmod(0o755)
    log = tmp_path / 'colcon.log'
    env = dict(os.environ, PATH='%s:%s' % (stub_bin, os.environ.get('PATH', '')),
               GIT_STUB_CHANGED=str(FIXTURE / 'changed.txt'), COLCON_STUB_LOG=str(log))
    subprocess.run(['bash', '-e', '-c', code], cwd=ws, env=env, check=True, timeout=60)
    return set(log.read_text(encoding='utf-8').split()) if log.exists() else None


# The package each changed file belongs to: its path is under that package's directory, and
# colcon does not discover packages inside a package (colcon-recursive-crawl 0.2.3).
EXPECTED_BUILD = {'a', 'ab', 'b'}


@pytest.mark.skipif(shutil.which('bash') is None or shutil.which('awk') is None, reason='bash/awk missing')
class TestSelectiveBuild:
    def test_fence_selects_the_packages_of_changed_files(self, tmp_path):
        assert run_selective_build(selective_build_fence(), tmp_path) == EXPECTED_BUILD

    def test_old_fence_misses_files_in_package_subdirectories(self, tmp_path):
        old = ('CHANGED_DIRS=$(git diff --name-only HEAD~1 | xargs -I{} dirname {} | sort -u)\n'
               'CHANGED_PKGS=$(colcon list -n --base-paths $CHANGED_DIRS 2>/dev/null | tr \'\\n\' \' \')\n'
               'if [ -n "$CHANGED_PKGS" ]; then\n  colcon build --packages-above $CHANGED_PKGS\nfi\n')
        assert run_selective_build(old, tmp_path) != EXPECTED_BUILD


# ---------------------------------------------------------------- ros2 trace

def _parser(prog):
    parser = argparse.ArgumentParser(prog=prog, exit_on_error=False, add_help=False)
    parser.error = lambda message: (_ for _ in ()).throw(argparse.ArgumentError(None, message))
    return parser


def trace_parser(distro):
    """argparse model of `ros2 trace` for one distro.

    Humble ros2trace 4.1.2 registers only the `trace` command (setup.py L42) with the
    interactive options of tracetools_trace/tools/args.py L47-80; no verbs. Jazzy 8.2.7 and
    Kilted 8.6.1 add start/stop/pause/resume verbs (setup.py L47-51); start takes
    add_arguments_noninteractive and stop/pause/resume add_arguments_session_name, a
    mandatory positional session_name (args.py 8.2.7 L94-102). Lyrical 8.10.3 and Rolling 9.1.0
    use add_arguments_noninteractive_control: positional session_name plus -d (args.py L124-127).
    """
    parser = _parser('ros2 trace')
    parser.add_argument('-s', '--session-name')
    parser.add_argument('-p', '--path')
    parser.add_argument('-u', '--ust', nargs='*')
    parser.add_argument('-k', '--kernel', nargs='*')
    parser.add_argument('-c', '--context', nargs='*')
    parser.add_argument('-l', '--list', action='store_true')
    if distro == 'humble':
        return parser
    verbs = parser.add_subparsers(dest='verb', parser_class=argparse.ArgumentParser)
    for verb in ('start', 'stop', 'pause', 'resume'):
        sub = verbs.add_parser(verb, exit_on_error=False, add_help=False)
        sub.error = parser.error
        sub.add_argument('session_name')
        if distro in ('lyrical', 'rolling'):
            sub.add_argument('-d', '--dual-session', action='store_true')
        if verb == 'start':
            sub.add_argument('-p', '--path')
            sub.add_argument('-u', '--ust', nargs='*')
            sub.add_argument('-k', '--kernel', nargs='*')
    return parser


TRACE_DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')
# tracetools_trace/trace.py 4.1.2 L80 and L105: input('press enter to start...') and
# input('press enter to stop...').
HUMBLE_PROMPTS = ('start', 'stop')


def parses(distro, argv):
    try:
        args, extra = trace_parser(distro).parse_known_args(argv)
    except (argparse.ArgumentError, SystemExit):
        return False
    return not extra


def trace_commands(references=None):
    """(where, argv, comment-before) for each `ros2 trace` command line in a shell fence."""
    found = []
    for fence in fences(('bash', 'sh'), files=BUILD_FILES, references=references):
        comment = []
        for line in fence.code.splitlines():
            stripped = line.strip()
            if stripped.startswith('#'):
                comment.append(stripped.lstrip('# '))
                continue
            if stripped.startswith('ros2 trace'):
                found.append((fence.where, shlex.split(stripped, comments=True)[2:], ' '.join(comment)))
            if stripped:
                comment = []
    return found


class TestTraceCommands:
    def test_verb_commands_parse_on_every_distro_that_has_verbs(self):
        commands = trace_commands()
        assert commands
        for where, argv, _ in commands:
            supported = [d for d in TRACE_DISTROS if parses(d, argv)]
            assert supported and 'jazzy' in supported, (where, argv, supported)

    def test_humble_alternatives_parse_and_humble_has_no_verbs(self):
        checked = 0
        for where, argv, comment in trace_commands():
            if 'Humble' not in comment or argv[:1] not in (['start'], ['stop']):
                continue
            assert not parses('humble', argv), (where, argv)
            for alternative in re.findall(r'`(ros2 trace[^`]*)`', comment):
                checked += 1
                assert parses('humble', shlex.split(alternative)[2:]), (where, alternative)
            if 'waits for Enter' in comment:
                assert all(re.search(r'\b%s\b' % word, comment) for word in HUMBLE_PROMPTS), where
        assert checked

    def test_rule_rejects_stop_without_a_session_name(self):
        assert not any(parses(d, ['stop']) for d in TRACE_DISTROS)
        assert parses('jazzy', ['stop', 'my_trace'])
        assert parses('humble', ['-s', 'my_trace'])


# ---------------------------------------------------------------- ament_target_dependencies

# ament_cmake ament_cmake_target_dependencies at the rosdistro release tags:
#  1.3.16 (Humble) and 2.5.8 (Jazzy) ship it; 2.7.6 (Kilted) emits message(DEPRECATION) at
#  ament_target_dependencies.cmake L87; 2.8.10 (Lyrical) and 2.9.4 (Rolling) no longer
#  include ament_target_dependencies.cmake from ament_cmake_target_dependencies-extras.cmake.
ATD_STATUS = {'humble': 'available', 'jazzy': 'available', 'kilted': 'deprecated',
              'lyrical': 'removed', 'rolling': 'removed'}
_STATUS_WORD = re.compile(r'deprecat\w*|remov\w*|gone|no longer ship|will be')
_DISTRO = re.compile(r'\b(Humble|Jazzy|Kilted|Lyrical|Rolling)\b')


def atd_statements(text):
    """Prose blocks, table cells and comment blocks that mention ament_target_dependencies."""
    statements = []
    body = re.sub(r'^([ \t]*)(`{3,}|~{3,})[^\n]*\n.*?^\1\2[ \t]*$', '', text, flags=re.S | re.M)
    for block in re.split(r'\n\s*\n|\n(?=\s*- )', body):
        if block.lstrip().startswith('|'):
            statements += [cell for row in block.splitlines() for cell in row.split('|')[1:-1]
                           if not row.strip('|').split('|')[0].strip().startswith('`ament_target')]
        else:
            statements.append(block)
    for fence in re.finditer(r'^[ \t]*`{3,}[^\n]*\n(.*?)^[ \t]*`{3,}', text, re.S | re.M):
        comment = []
        for line in fence.group(1).splitlines() + ['']:
            if line.strip().startswith('#'):
                comment.append(line.strip().lstrip('#'))
            elif comment:
                statements.append(' '.join(comment))
                comment = []
    return [' '.join(s.split()) for s in statements if 'ament_target_dependencies' in s]


def atd_claims(statement):
    """{distro: status} the statement asserts, one status word per clause span."""
    claims = {}
    for clause in re.split(r'[;.:()\u2014]', statement):
        words = [(m.start(), m.group(0)) for m in _STATUS_WORD.finditer(clause)]
        if not words:
            continue
        for distro in _DISTRO.finditer(clause):
            before = [w for pos, w in words if pos < distro.start()]
            word = before[-1] if before else words[0][1]
            status = ('deprecated' if word.startswith('deprecat') else
                      'future' if word == 'will be' else 'removed')
            claims[distro.group(1).lower()] = status
    return claims


class TestAmentTargetDependencies:
    def test_status_claims_match_the_releases(self):
        checked = 0
        for name in BUILD_FILES:
            for statement in atd_statements((REFERENCES / name).read_text(encoding='utf-8')):
                claims = atd_claims(statement)
                checked += len(claims)
                assert all(ATD_STATUS[d] == s for d, s in claims.items()), (name, statement, claims)
                if 'deprecat' in statement:
                    assert {'lyrical', 'rolling'} <= {d for d, s in claims.items() if s == 'removed'}, \
                        (name, statement)
        assert checked

    def test_cmake_fences_do_not_call_it(self):
        # Every reference, not only the build guides: an example that calls it fails to
        # configure on Lyrical and Rolling.
        for fence in fences('cmake'):
            code = '\n'.join(line.split('#', 1)[0] for line in fence.code.splitlines())
            assert 'ament_target_dependencies(' not in code, fence.where

    def test_rule_flags_a_future_removal(self):
        old = ('```cmake\n# NOTE: ament_target_dependencies() is deprecated in Kilted (2025.05) and will\n'
               '# be removed in a future release.\n```\n')
        claims = [atd_claims(s) for s in atd_statements(old)]
        assert claims and not all({'lyrical', 'rolling'} <= {d for d, s in c.items() if s == 'removed'}
                                  for c in claims)
