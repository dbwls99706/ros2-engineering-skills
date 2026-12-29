"""What the documents say about incompatible QoS holds only for DDS, and they have to say so.

`rmw_zenoh_cpp` does not refuse a match because of QoS. scripts/qos_checker.py judges by the
rules of DDS whatever middleware it is told, and only adds a warning.
"""
import json
import re

import pytest

from scripts import qos_checker
from tests.doc_markdown import commands, needs, paragraphs, parts, read

DOCUMENTS = ['README.md', 'SKILL.md', 'docs/EXAMPLES.md', 'docs/QOS_CASE_STUDY.md', 'docs/TOOLS.md']
OFFERED = r'publisher|publishing|\boffered\b'
REQUESTED = r'subscri|\brequested\b'
CONFLICT = (r"incompatib|not compatible|mismatch|\brefuse|\breject|\bprevent|\bblock"
            r"|\b(?:cannot|can't|(?:do|does|will) not|don't|doesn't|won't|never)\s+(?:\w+\s+)?"
            r"(?:connect|communicat|match|receiv|satisf)")


def without_dds(text):
    """The statements about an incompatible publisher and subscriber that do not say they are about DDS.

    DDS may also be named in the paragraph or list item before or after, if that is about QoS too.
    The second value counts all statements.
    """
    found, count = [], 0
    for section in [part[1] for _title, chapter in parts(text, 2) for part in parts(chapter, 3)]:
        units = paragraphs(section)
        for index, unit in enumerate(units):
            if not all(re.search(words, unit, re.I) for words in (OFFERED, REQUESTED, CONFLICT)):
                continue
            count += 1
            near = [other for other in units[max(index - 1, 0):index + 2]
                    if re.search(r'QoS|reliab|effort', other, re.I)]
            if not re.search(r'\bDDS\b', ' '.join([unit, *near])):
                found.append(unit)
    return found, count


def test_an_incompatible_pair_is_described_for_dds():
    results = {name: without_dds(read(name)) for name in DOCUMENTS}
    assert {name: found for name, (found, _count) in results.items() if found} == {}
    assert sum(count for _found, count in results.values()), 'no document describes such a pair any more'


def test_dds_somewhere_else_is_not_enough():
    text = re.sub(r'\bDDS\b', 'ROS 2', '\n'.join(read(name) for name in DOCUMENTS))
    assert without_dds(text)[0]
    # In a paragraph of its own in every section, which is not about QoS.
    assert without_dds(re.sub(r'^(#+ .*)$', r'\1\n\nCyclone DDS is installed.\n', text, flags=re.M))[0]


@pytest.mark.parametrize('text,right', [
    ('A best effort publisher cannot satisfy a reliable subscriber.', False),
    ('The subscriber requested more than the publisher offers, so they never connect.', False),
    ('A best effort publisher is not compatible with a reliable subscriber.', False),
    ('A reliable subscriber does not receive data from a best effort publisher.', False),
    ('Over DDS, a best effort publisher cannot satisfy a reliable subscriber.', True),
    ('These are the QoS rules of DDS.\n\nA best effort publisher does not match a reliable subscriber.', True),
    ('- QoS over DDS:\n- a best effort publisher does not match a reliable subscriber', True),
    ('DDS is a standard.\n\nA best effort publisher does not match a reliable subscriber.', False),
    ('The QoS rules of DDS.\n\n## Next\n\nA best effort publisher does not match a reliable subscriber.', False),
    ('<!-- DDS --> A best effort publisher cannot match a reliable subscriber.', False),
])
def test_the_condition_may_be_written_in_different_ways(text, right):
    found, count = without_dds(f'## QoS\n\n{text}\n')
    assert count and bool(found) != right


@pytest.fixture
def check(capsys, monkeypatch):
    """The checker itself, called with arguments: (exit status, report). Input it refuses gives no report."""
    def call(*arguments):
        monkeypatch.setattr('sys.argv', ['qos_checker.py', *arguments, '--json'])
        with pytest.raises(SystemExit) as end:
            qos_checker.main()
        text = capsys.readouterr().out
        assert text.startswith('{'), f'{arguments}: not accepted'
        return end.value.code, json.loads(text)
    return call


def examples(text, script):
    return [argv[2:] for argv in commands(text) if argv[1:2] == [f'scripts/{script}']]


def check_examples(text, check):
    # Refused input ends with the same status 1 as a mismatch.
    verdicts = [check(*arguments) for arguments in examples(text, 'qos_checker.py')]
    assert (1, False) in [(status, report['compatible']) for status, report in verdicts], 'the mismatch'
    profiles = re.findall(r'--sub[= ](\S+)', '\n'.join(map(' '.join, examples(text, 'rosbag2_qos_checker.py'))))
    assert profiles and all(check('--pub', profile, '--sub', profile) for profile in profiles)


def test_the_examples_give_what_the_reference_says(check):
    check_examples(read('docs/TOOLS.md'), check)


MISMATCH = 'qos_checker.py --pub best_effort --sub reliable\n'
BAG = 'metadata.yaml --sub reliable'


@pytest.mark.parametrize('line', [
    '--pub best_effort --sub reliabel', '--pub best_effort', '--sub reliable', '--pub --sub'])
def test_refused_input_is_not_taken_for_a_mismatch(line, check):
    with pytest.raises(AssertionError, match='not accepted'):
        check(*line.split())


@pytest.mark.parametrize('old,new,right', [
    (MISMATCH, 'qos_checker.py --sub reliable  --pub best_effort\n', True),
    (MISMATCH, 'qos_checker.py --pub=best_effort --sub=reliable\n', True),
    (MISMATCH, f'{MISMATCH}python3 scripts/qos_checker.py --pub reliable --sub reliable\n', True),
    (BAG, 'metadata.yaml --sub=reliable', True),
    (MISMATCH, 'qos_checker.py --pub reliable --sub reliable\n', False),
    (MISMATCH, 'qos_checker.py --pub best_effort --sub reliabel\n', False),
    (MISMATCH, 'qos_checker.py --pub best_effort\n', False), (BAG, 'metadata.yaml --sub=reliabel', False),
])
def test_the_examples_can_be_written_in_another_way_but_not_wrongly(old, new, right, check):
    text = read('docs/TOOLS.md')
    needs(old in text, old)
    if right:
        check_examples(text.replace(old, new), check)
    else:
        with pytest.raises(AssertionError):
            check_examples(text.replace(old, new), check)


def test_naming_zenoh_changes_neither_the_verdict_nor_the_exit_status(check):
    pair = ['--pub', 'best_effort', '--sub', 'reliable']
    status, plain = check(*pair)
    with_zenoh, report = check(*pair, '--dds-vendor', 'zenoh')
    assert status == with_zenoh == 1 and plain['compatible'] is report['compatible'] is False
    assert len(report['vendor_warnings']) > len(plain['vendor_warnings'])
    # The reader is told so where the tool is described.
    about = dict(parts(read('docs/TOOLS.md'), 3))['`qos_checker.py`']
    assert '`--dds-vendor zenoh`' in about and '`rmw_zenoh_cpp`' in about
