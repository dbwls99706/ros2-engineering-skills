#!/usr/bin/env python3
"""Check that the gtests create_package.py writes were run: check_generated_gtests.py <build dir> <package>...

`colcon test-result` fails for a failed test, not for one that is missing, skipped or disabled. Every test below
has to be in the result file of its package exactly once, completed and without a failure. More tests may be there.
"""
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

# gtest suite and tests of each package that run_ros2_container_tests.sh generates.
NODE_TESTS = ('NodeCreation', 'PublishRateOverride', 'ManagedPublisherTransitions')
REQUIRED = {
    'test_cpp_pkg': ('TestCppPkgTest', NODE_TESTS),
    'test_component_pkg': ('TestComponentPkgTest', NODE_TESTS),
    'lifecycle_': ('LifecycleTest', NODE_TESTS),
    'test_hw_pkg': ('TestHwPkgTest', ('InterfaceCreation', 'OnInitWithEmptyInfo')),
    'test_iface_pkg': None,  # interfaces only, the generator writes no gtest
}


def problems(path, package):
    """What is wrong with the gtest result file *path* of *package*."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as error:
        return [f'no readable result: {error}']
    found = []
    if any(True for tag in ('failure', 'error') for _ in root.iter(tag)):
        found.append('the result has a failure or an error')
    suite, names = REQUIRED[package]
    for name in names:
        # ament's run_test.py puts the package name in front of the class name.
        cases = [case for case in root.iter('testcase')
                 if (case.get('classname'), case.get('name')) == (f'{package}.{suite}', name)]
        # gtest 1.10 (Humble) writes no <skipped> element; a skipped or disabled test always has another `result`.
        states = [f"{case.get('status')}/{case.get('result')}" + '/skipped' * (case.find('skipped') is not None)
                  for case in cases]
        if states != ['run/completed']:
            found.append(f'{suite}.{name} has to be completed once, found: {states or "nothing"}')
    return found


def main(build, *packages):
    failed = False
    for package in packages:
        if REQUIRED[package] is None:
            continue
        path = Path(build) / package / 'test_results' / package / f'test_{package}.gtest.xml'
        for problem in problems(path, package):
            failed = True
            print(f'{path}: {problem}', file=sys.stderr)
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:]))
