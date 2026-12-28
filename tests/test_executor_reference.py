"""R32, R33, R33-S1: component containers, EventsCBGExecutor releases and the WaitSet example.

- Container tables are parsed into (executable, distros) and compared with the
  rclcpp_components install targets at each rosdistro release tag.
- EventsCBGExecutor version statements are compared with the first rclcpp release per
  distro whose executors.hpp includes it.
- The WaitSet fence is compiled with g++ -fsyntax-only against stub rclcpp headers in the
  Jazzy-and-later and the Humble TimerBase shapes (tests/fixtures/rclcpp_waitset_stub).
"""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

from tests.check_5a_reference import events_cbg_available, expected_containers, humble_variant
from tests.doc_fences import REFERENCES, brace_body, fences, strip_cpp

STUB = Path(__file__).resolve().parent / 'fixtures' / 'rclcpp_waitset_stub'
DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')

# rclcpp_components/CMakeLists.txt install(TARGETS ...) at the rosdistro release tags:
#  16.0.23 (Humble): component_container, _mt, _isolated.
#  28.1.24 (Jazzy) / 29.5.12 (Kilted): + component_container_events_cbg (first in 28.1.20 / 29.5.9).
#  32.0.7 (Lyrical): component_container, plus _mt, _isolated and _event as deprecated wrappers
#   (src/component_container_mt.cpp etc. log that they are deprecated).
#  33.2.2 (Rolling): component_container only.
CONTAINERS = {
    'component_container': {d: 'yes' for d in DISTROS},
    'component_container_mt': {'humble': 'yes', 'jazzy': 'yes', 'kilted': 'yes', 'lyrical': 'deprecated'},
    'component_container_isolated': {'humble': 'yes', 'jazzy': 'yes', 'kilted': 'yes',
                                     'lyrical': 'deprecated'},
    'component_container_events_cbg': {'jazzy': 'yes', 'kilted': 'yes'},
    'component_container_event': {'lyrical': 'deprecated'},
}
# component_container.cpp 32.0.7 L39-41 / 33.2.2 L41-43 and the --isolated flag (L70).
EXECUTOR_TYPES = {'single-threaded', 'multi-threaded', 'events-cbg'}
# First rclcpp release whose rclcpp/executors.hpp includes events_cbg_executor.hpp:
# 28.1.20 (not 28.1.19), 29.5.9 (not 29.5.8), 32.0.0; Humble 16.0.23 has none.
EVENTS_CBG_FIRST = {'jazzy': (28, 1, 20), 'kilted': (29, 5, 9), 'lyrical': (32, 0, 0)}
RCLCPP_MAJOR = {28: 'jazzy', 29: 'kilted', 32: 'lyrical'}
CONTAINER_FILES = ('lifecycle-components.md', 'nodes-executors.md')


def container_rows(text):
    """{executable: {distro: 'yes'|'deprecated'}} from tables whose second column names distros."""
    rows = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')] if line.startswith('|') else []
        if len(cells) < 3 or not re.fullmatch(r'`component_container\w*`', cells[0]):
            continue
        distros = {}
        for part in re.split(r'[,;]', cells[1]):
            for name in re.findall(r'\b(Humble|Jazzy|Kilted|Lyrical|Rolling)\b', part):
                distros[name.lower()] = 'deprecated' if 'deprecated' in part else 'yes'
        if distros:
            rows[cells[0].strip('`')] = distros
    return rows


def _version(text):
    return tuple(int(x) for x in text.split('.'))


def events_cbg_claims(text):
    """{distro: first version} from statements that name EventsCBGExecutor with rclcpp versions."""
    flat = ' '.join(text.split())
    claims = {}
    for match in re.finditer(r'EventsCBGExecutor', flat):
        window = flat[match.end():match.end() + 200]
        window = re.split(r'(?<=[.!?])\s|\|', window)[0]
        for version in re.findall(r'\b(\d+\.\d+\.\d+)\+', window):
            major = _version(version)[0]
            if major in RCLCPP_MAJOR:
                claims.setdefault(RCLCPP_MAJOR[major], set()).add(_version(version))
    return claims


class TestComponentContainers:
    def test_tables_match_the_install_targets(self):
        for name in CONTAINER_FILES:
            rows = container_rows((REFERENCES / name).read_text(encoding='utf-8'))
            assert rows, name
            for executable, distros in rows.items():
                assert distros == CONTAINERS[executable], (name, executable, distros)

    def test_executor_type_values(self):
        text = (REFERENCES / 'lifecycle-components.md').read_text(encoding='utf-8')
        options = re.findall(r'--executor-type <([^>]+)>', text)
        assert options
        for option in options:
            assert set(option.replace('\\|', '|').split('|')) == EXECUTOR_TYPES

    def test_launch_and_run_names_exist_on_humble_to_lyrical(self):
        used = 0
        for fence in fences(('python', 'bash'), files=CONTAINER_FILES):
            code = '\n'.join(line.split('#', 1)[0] for line in fence.code.splitlines())
            for name in re.findall(r"executable='(component_container\w*)'|rclcpp_components "
                                   r"(component_container\w*)", code):
                executable = name[0] or name[1]
                used += 1
                assert all(d in CONTAINERS[executable] for d in DISTROS[:4]), (fence.where, executable)
        assert used

    def test_rule_rejects_a_table_without_rolling_caveat(self):
        old = '| `component_container_mt` | Humble, Jazzy, Kilted, Lyrical, Rolling | Multi | x |'
        assert container_rows(old)['component_container_mt'] != CONTAINERS['component_container_mt']


class TestEventsCbgVersions:
    def test_version_statements_match_the_first_release(self):
        checked = 0
        for name in ('nodes-executors.md', 'engineering-principles.md', 'lifecycle-components.md'):
            for distro, versions in events_cbg_claims((REFERENCES / name).read_text(encoding='utf-8')).items():
                checked += 1
                assert versions == {EVENTS_CBG_FIRST[distro]}, (name, distro, versions)
        assert checked

    def test_gate_expectations_use_the_same_facts(self):
        # tests/check_5a_reference.py decides what the 5a-tools/5a-build gates expect from the
        # installed version; it must agree with the fact tables above.
        releases = {'humble': (16, 0, 23), 'jazzy': (28, 1, 24), 'kilted': (29, 5, 12),
                    'lyrical': (32, 0, 7), 'rolling': (33, 2, 2)}
        for distro, version in releases.items():
            assert expected_containers(version) == {name for name, where in CONTAINERS.items() if distro in where}
        for distro, first in EVENTS_CBG_FIRST.items():
            before = first[:2] + (first[2] - 1,) if first[2] else (first[0] - 1, 0, 0)
            assert events_cbg_available(first) and not events_cbg_available(before), distro
        assert not events_cbg_available(releases['humble'])

    def test_rule_rejects_a_wrong_first_release(self):
        assert events_cbg_claims('EventsCBGExecutor ships with rclcpp 28.1.19+ on Jazzy.') == {
            'jazzy': {(28, 1, 19)}}


# ---------------------------------------------------------------- WaitSet example

def waitset_fence():
    found = [f for f in fences('cpp', files=['nodes-executors.md']) if 'rclcpp::WaitSet wait_set' in f.code]
    assert len(found) == 1
    return found[0]


def unguarded_timer_runs(code):
    """execute_callback() calls not inside an if-block whose condition calls call()."""
    stripped = strip_cpp(code)
    bad = []
    for match in re.finditer(r'->execute_callback\(', stripped):
        guarded = False
        for block in re.finditer(r'\bif\s*\(([^{};]*->call\(\)[^{};]*)\)\s*\{', stripped):
            span = brace_body(stripped, block.end() - 1)
            if span and span[0] < match.start() < span[1]:
                guarded = True
        if not guarded:
            bad.append(stripped.count('\n', 0, match.start()) + 1)
    return bad


def syntax_check(code, tmp_path, humble=False):
    source = tmp_path / 'waitset.cpp'
    source.write_text(code, encoding='utf-8')
    command = ['g++', '-std=c++17', '-fsyntax-only', '-I', str(STUB), str(source)]
    if humble:
        command.insert(1, '-DRCLCPP_STUB_HUMBLE_TIMER')
    return subprocess.run(command, capture_output=True, text=True, timeout=120)


_needs_gxx = pytest.mark.skipif(shutil.which('g++') is None, reason='g++ not installed')


class TestWaitSetExample:
    def test_timer_runs_only_after_call(self):
        assert unguarded_timer_runs(waitset_fence().code) == []
        assert unguarded_timer_runs(humble_variant(waitset_fence().code)) == []

    def test_rule_flags_execute_without_call(self):
        assert unguarded_timer_runs('void f() {\n  if (ready) {\n    timer->execute_callback();\n  }\n}\n')

    @_needs_gxx
    def test_fence_compiles_with_the_jazzy_timer_api(self, tmp_path):
        result = syntax_check(waitset_fence().code, tmp_path)
        assert result.returncode == 0, result.stderr

    @_needs_gxx
    def test_humble_alternative_compiles_with_the_humble_timer_api(self, tmp_path):
        result = syntax_check(humble_variant(waitset_fence().code), tmp_path, humble=True)
        assert result.returncode == 0, result.stderr

    @_needs_gxx
    @pytest.mark.parametrize('humble', [False, True])
    def test_stub_models_the_timer_api(self, tmp_path, humble):
        # Control, independent of the docs: the stub accepts a callable, rejects
        # nullptr (GenericTimer's enable_if) and only offers the call()/
        # execute_callback() shapes of the selected release.
        def program(callback, run):
            return ('#include <rclcpp/rclcpp.hpp>\n'
                    'int main(int argc, char ** argv)\n{\n  rclcpp::init(argc, argv);\n'
                    '  auto node = std::make_shared<rclcpp::Node>("n");\n'
                    '  auto timer = node->create_wall_timer(std::chrono::seconds(1), %s);\n'
                    '  %s\n  return 0;\n}\n' % (callback, run))
        jazzy_run = 'if (auto data = timer->call()) {timer->execute_callback(data);}'
        humble_run = 'if (timer->call()) {timer->execute_callback();}'
        good, other = (humble_run, jazzy_run) if humble else (jazzy_run, humble_run)
        assert syntax_check(program('[]() {}', good), tmp_path, humble).returncode == 0
        assert syntax_check(program('nullptr', good), tmp_path, humble).returncode != 0
        assert syntax_check(program('[]() {}', other), tmp_path, humble).returncode != 0
