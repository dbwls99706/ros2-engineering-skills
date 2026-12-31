#!/usr/bin/env python3
"""Run the tests of the Python tools whose result depends on Windows: locks, and replacing files and directories.

usage: run_windows_tests.py [pytest option...]

The other tests need POSIX tools, permissions or links. Each entry of SELECTED
has to run: pytest refuses a file, class or test that is not there, and an entry
of which everything was skipped fails here. A -k expression would leave out a
renamed test without a word.
"""
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.check_unit_evidence import cases  # noqa: E402

BENCHMARK, RECORDS = 'tests/test_benchmark_capture.py::', 'tests/test_benchmark_records.py::'
INSTALLER = 'tests/test_portable_installer.py::'
SELECTED = (
    # The JSON files of an experiment.
    BENCHMARK + 'TestInit',
    BENCHMARK + 'TestGradeSheetAndScore::test_save_json_leaves_the_target_and_no_temporary_file_when_rename_fails',
    BENCHMARK + 'TestGradeSheetAndScore::test_score_keeps_unknowns_and_separates_execution_failures',
    # The lock of an experiment, and what a failed or killed call leaves behind.
    RECORDS + 'TestInitFails',
    RECORDS + 'TestTwoAddRunsAtOnce',
    RECORDS + 'TestAddRunFails',
    RECORDS + 'TestForceReplacesAtTheEnd',
    # The lock of the parity history.
    'tests/test_eval_integrity.py::test_the_windows_lock_is_behind_the_records',
    'tests/test_eval_integrity.py::test_several_processes_append_whole_lines',
    # Replacing the files of a generated package.
    'tests/test_generator_writes.py',
    # Replacing an installation with install_skill.py.
    INSTALLER + 'test_force_replaces_only_skill',
    INSTALLER + 'test_force_alone_refuses_a_drifted_install',
    INSTALLER + 'test_force_with_discard_replaces_a_drifted_install',
    INSTALLER + 'test_validation_failure_preserves_previous_install',
    INSTALLER + 'test_rename_failure_restores_previous_install',
    INSTALLER + 'test_double_rename_failure_preserves_recoverable_backup',
    INSTALLER + 'test_backup_rename_failure_leaves_original',
    INSTALLER + 'test_an_interruption_of_the_swap_loses_nothing',
    INSTALLER + 'test_backup_cleanup_failure_is_reported_without_rollback',
    INSTALLER + 'test_installer_lock_refuses_concurrent_writer',
    INSTALLER + 'test_target_rechecked_after_lock_is_acquired',
    INSTALLER + 'test_a_target_that_appears_during_the_build_is_not_moved_aside',
    INSTALLER + 'test_verify_is_clean_after_install',
)
# It makes symbolic links, which not every Windows user may do.
LEFT_OUT = (RECORDS + 'TestAddRunFails::test_nothing_is_written_through_a_link_out_of_the_experiment',)


def without_a_passed_test(selected, report):
    """The entries of *selected* of which no test passed."""
    passed = [name for name, result in cases(report) if result]
    dotted = {entry: entry.replace('.py', '').replace('/', '.').replace('::', '.') for entry in selected}
    return [entry for entry, name in dotted.items()
            if not any(test == name or test.startswith((name + '.', name + '[')) for test in passed)]


def main(argv=None, selected=SELECTED, left_out=LEFT_OUT, root=ROOT):
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / 'report.xml'
        status = subprocess.call(
            [sys.executable, '-m', 'pytest', *selected, *(f'--deselect={name}' for name in left_out),
             f'--junitxml={report}', *(sys.argv[1:] if argv is None else argv)], cwd=root)
        if status:
            return status
        nothing = without_a_passed_test(selected, report)
    for entry in nothing:
        print(f'run_windows_tests.py: no test of {entry} passed', file=sys.stderr)
    return bool(nothing)


if __name__ == '__main__':
    sys.exit(main())
