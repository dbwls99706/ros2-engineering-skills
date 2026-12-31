#!/usr/bin/env python3
"""Whether the shards of the unit tests together ran every test file once, and with this Python version.

usage: check_unit_evidence.py DIRECTORY

DIRECTORY has one directory for each shard with what its job kept: the version
of Python in test-environment.txt, and a pytest-results-N.xml and a
unit-tests.coverage.N for each process N that run_unit_tests.py started.
A green job says nothing about a shard that no job ran, and coverage says
nothing about a test file that nobody missed; this counts them.
"""
import re
import sys
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree

TESTS = Path(__file__).resolve().parent


def cases(report):
    """(dotted name, passed) of every test case in a JUnit report of pytest."""
    for case in ElementTree.parse(report).iter('testcase'):
        # A file that is skipped as a whole has no class name, only its own name.
        name = '.'.join(filter(None, (case.get('classname'), case.get('name'))))
        yield name, not any(case.find(tag) is not None for tag in ('failure', 'error', 'skipped'))


def numbers(directory, pattern):
    """The process numbers N in the names of these files; *pattern* has a * for N."""
    before, after = pattern.split('*')
    return {path.name[len(before):len(path.name) - len(after)] for path in directory.glob(pattern)}


def problems(directory, tests=TESTS, version=sys.version_info[:2]):
    """What is wrong with the evidence of the shards, one line each."""
    modules = {'.'.join(path.relative_to(tests.parent).with_suffix('').parts): path
               for path in tests.rglob('test_*.py')}
    found, ran_in = [], defaultdict(list)
    shards = sorted(path for path in directory.glob('*') if path.is_dir())
    for shard in shards:
        environment = shard / 'test-environment.txt'
        text = environment.read_text(encoding='utf-8') if environment.is_file() else ''
        ran_with = re.match(r'Python (\d+)\.(\d+)\.', text)
        if not ran_with or tuple(map(int, ran_with.groups())) != tuple(version):
            found.append(f'{shard.name}: ran with {text.splitlines()[:1]}, not with Python %d.%d' % tuple(version))
        reports, data = numbers(shard, 'pytest-results-*.xml'), numbers(shard, 'unit-tests.coverage.*')
        if not reports or reports != data:
            found.append(f'{shard.name}: test reports of the processes {sorted(reports)}, coverage of {sorted(data)}')
        for number in sorted(reports):
            here = set()
            try:
                names = [name for name, _passed in cases(shard / f'pytest-results-{number}.xml')]
            except ElementTree.ParseError as error:
                found.append(f'{shard.name}: pytest-results-{number}.xml: {error}')
                continue
            for name in names:
                parts = name.split('.')
                here.update(module for end in range(len(parts), 0, -1)
                            if (module := '.'.join(parts[:end])) in modules)
            if not here:
                found.append(f'{shard.name}: pytest-results-{number}.xml has no test of a test file')
            for module in here:
                ran_in[module].append(f'{shard.name} ({number})')
    if not shards:
        found.append(f'{directory}: no evidence of any shard')
    for module, path in sorted(modules.items()):
        if len(ran_in[module]) != 1:
            found.append(f'{path.relative_to(tests.parent).as_posix()}: '
                         + (f'ran more than once: {", ".join(ran_in[module])}' if ran_in[module] else 'did not run'))
    return found


def main(argv=None, **where):
    directory, = sys.argv[1:] if argv is None else argv
    found = problems(Path(directory), **where)
    print('\n'.join(found) or 'Every test file ran in exactly one process of one shard.')
    return bool(found)


if __name__ == '__main__':
    sys.exit(main())
