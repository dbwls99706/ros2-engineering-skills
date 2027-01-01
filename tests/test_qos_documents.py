"""What the documents say about incompatible QoS holds only for DDS, and they have to say so.

`rmw_zenoh_cpp` does not refuse a match because of QoS. scripts/qos_checker.py judges by the
rules of DDS whatever middleware it is told, and only adds a warning.
"""
import ast
import json
import re
import shlex

import pytest

from scripts import qos_checker, rosbag2_qos_checker
from tests.doc_markdown import ROOT, commands, fences, inline_code, needs, paragraphs, parts, pictures, read, visible

DOCUMENTS = ['README.md', 'SKILL.md', 'docs/EXAMPLES.md', 'docs/QOS_CASE_STUDY.md', 'docs/TOOLS.md']
OFFERED = r'publisher|publishing|\boffered\b'
REQUESTED = r'subscri|\brequested\b'
CONFLICT = (r"incompatib|not compatible|mismatch|\brefuse|\breject|\bprevent|\bblock"
            r"|\b(?:cannot|can't|(?:do|does|will) not|don't|doesn't|won't|never)\s+(?:\w+\s+)?"
            r"(?:connect|communicat|match|receiv|satisf)")
# What is no text on the page: pictures, addresses and titles of links, HTML elements. Emphasis is not a word.
_INSIDE = r'\((?:[^()]|\([^()]*\))*\)'
UNSEEN = rf'!\[[^]]*\]{_INSIDE}|\]{_INSIDE}|</?[a-zA-Z](?:"[^"]*"|[^>"])*>|https?://\S+|[\[*]|(?<!\w)_+|_+(?!\w)'


def words(paragraph):
    """What a reader sees of one paragraph of paragraphs(): code in backticks stays as it is."""
    pieces = re.split(r'(`+[^`]*`+)', paragraph)
    pieces[::2] = [re.sub(UNSEEN, ' ', piece) for piece in pieces[::2]]
    return ' '.join(''.join(pieces).split())


def without_dds(text):
    """The statements about an incompatible publisher and subscriber that do not say they are about DDS.

    DDS may also be named in the paragraph or list item before or after, if that is about QoS too.
    The second value counts all statements.
    """
    found, count = [], 0
    for section in [part[1] for _title, chapter in parts(text, 2) for part in parts(chapter, 3)]:
        raw = paragraphs(section)
        units = [words(paragraph) for paragraph in raw]
        for index, paragraph in enumerate(raw):
            near = [other for other in units[max(index - 1, 0):index + 2]
                    if re.search(r'QoS|reliab|effort', other, re.I)]
            for unit in [units[index], *(alternative or '' for alternative, _files in pictures(paragraph))]:
                if not all(re.search(pattern, unit, re.I) for pattern in (OFFERED, REQUESTED, CONFLICT)):
                    continue
                count += 1
                if not re.search(r'\bDDS\b', ' '.join([unit, *near])):
                    found.append(unit)
    return found, count


def test_an_incompatible_pair_is_described_for_dds():
    results = {name: without_dds(read(name)) for name in DOCUMENTS}
    assert {name: found for name, (found, _count) in results.items() if found} == {}
    assert sum(count for _found, count in results.values()), 'no document describes such a pair any more'


def pairs_without_a_middleware(text):
    """The paragraphs and table rows on two policies that do not connect which name no middleware.

    The second value counts all such paragraphs and rows.
    """
    pairs = [unit for unit in paragraphs(re.sub(r'\n(?=\|)', '\n\n', text))  # each row of a table for itself
             if re.search(r'BEST_EFFORT|VOLATILE|DEADLINE|\bdeadline', unit) and all(
                 re.search(pattern, unit, re.I)
                 for pattern in (OFFERED + r'|\bpub\b', REQUESTED + r'|display|\bsub\b', CONFLICT))]
    return [unit for unit in pairs if not re.search(r'\bDDS\b|zenoh', unit)], len(pairs)


def test_a_reference_that_names_two_policies_names_the_middleware():
    """A table row or a paragraph is read alone: a rule for DDS explains no failure with rmw_zenoh_cpp."""
    results = {path.name: pairs_without_a_middleware(path.read_text(encoding='utf-8'))
               for path in sorted((ROOT / 'references').glob('*.md'))}
    assert {name: found for name, (found, _count) in results.items() if found} == {}
    # communication.md has the rules of both; the others apply them to a symptom.
    described = {name for name, (_found, count) in results.items() if count}
    assert {'communication.md', 'debugging.md', 'micro-ros.md', 'safety-estop.md'} <= described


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
    ('Over [DDS](https://example.org/middleware), a best effort publisher cannot satisfy a reliable subscriber.', True),
    ('Over _DDS_, a __best effort__ publisher cannot satisfy a reliable subscriber.', True),
    ('Over `DDS`, a best effort publisher cannot satisfy a reliable subscriber.', True),
    ('Over **DDS**, a `BEST_EFFORT` publisher does *not* [match](x.md) a `RELIABLE` subscriber.', True),
    ('A best effort publisher cannot satisfy a reliable subscriber over [the network](https://x.org/Fast-DDS).', False),
    ('A best effort publisher cannot satisfy a reliable subscriber ([QoS](x.md "The rules of DDS")).', False),
    ('A best effort publisher cannot satisfy a <a href="DDS.md" id="DDS">reliable</a> subscriber.', False),
    ('![Over DDS](x.png) A best effort publisher cannot satisfy a reliable subscriber.', False),
    ('See https://x.org/DDS/ : a best effort publisher cannot satisfy a reliable subscriber.', False),
    ('```text\nDDS\n```\n\nA best effort publisher cannot satisfy a reliable subscriber.', False),
    ('![A best effort publisher cannot satisfy a reliable subscriber.](x.png)', False),
    ('![Over DDS, a best effort publisher cannot satisfy a reliable subscriber.](x.png)', True),
])
def test_the_condition_may_be_written_in_different_ways(text, right):
    found, count = without_dds(f'## QoS\n\n{text}\n')
    assert count and bool(found) != right


BAG_METADATA = """rosbag2_bagfile_information:
  version: 5
  topics_with_message_count:
    - topic_metadata:
        name: /scan
        type: sensor_msgs/msg/LaserScan
        offered_qos_profiles: |
          - {history: 1, depth: 10, reliability: 1, durability: 2, liveliness: 1}
"""


@pytest.fixture
def check(capsys, monkeypatch, tmp_path):
    """The checkers themselves, called with arguments: (exit status, report). Input they refuse gives no report.

    A path among the arguments is never opened: the bag is always this one, with a reliable publisher.
    """
    bag, load = tmp_path / 'metadata.yaml', rosbag2_qos_checker.parse_metadata
    bag.write_text(BAG_METADATA, encoding='utf-8')
    monkeypatch.setattr(rosbag2_qos_checker, 'parse_metadata', lambda _path: load(str(bag)))

    def call(*arguments, tool=qos_checker):
        monkeypatch.setattr('sys.argv', ['checker', *arguments, '--json'])
        with pytest.raises(SystemExit) as end:
            tool.main()
        text = capsys.readouterr().out
        assert text.startswith('{'), f'{arguments}: not accepted'
        return end.value.code, json.loads(text)
    return call


def examples(text, script):
    return [argv[2:] for argv in commands(text) if argv[1:2] == [f'scripts/{script}']]


def described(text):
    """[(arguments, what the page says about them)] of the qos_checker.py commands that the page shows.

    That is said in the comments above and behind a command and, for the first one of a block, in the
    paragraph that introduces the block. A list item or table row with the options says it itself, if
    it states a result.
    """
    page, end, found = visible(text), 0, []
    for language, code in fences(text):
        start = page.index(code, end)
        end = start + len(code)
        note = words((paragraphs(page[:start]) or [''])[-1])
        note = note if re.search(r':$|\bexample\b', note) else ''
        for line in code.replace('\\\n', ' ').splitlines():
            command, comment = re.fullmatch(r'(.*?)(?:(?:^|\s)#(.*))?', line).groups('')
            note = f'{note} {comment}'
            if command.strip():
                found += [(argv, note) for argv in examples(f'``````{language}\n{command}\n``````', 'qos_checker.py')]
                note = ''
    items = [unit for unit in paragraphs(text) if re.match(r'(?:[-*+]|\d+[.)]) ', unit)]
    for item in items + re.findall(r'^ {0,3}\|.*', page, re.M):
        for code in inline_code(item):
            note = words(re.sub(r'\|\W*(\d)\W*(?=\|)', r'| exit status \1 ', item.replace(f'`{code}`', '')))
            if '--pub' in code and re.search(r'\bexit|compatib', note, re.I):
                found.append((shlex.split(code.split('qos_checker.py')[-1]), note))
    return found


def check_results(text, check):
    """[(arguments, note, report)] of described(): each is accepted and gives the result that the note states."""
    found = []
    for arguments, note in described(text):
        status, report = check(*arguments)
        stated = re.findall(r'\b(?:exit\w*|status|code)\b[^.;:]*?\b(\d)\b', note, re.I)
        assert {int(number) for number in stated} <= {status}, f'{arguments} exits with {status}: {note}'
        causes = {error.split()[1].strip(':').lower() for error in report['errors']}
        if re.search(r'incompatib|not compatible|mismatch|\b(?:do|does|will) not match', note, re.I):
            named = {name for name in ('reliability', 'durability', 'deadline', 'liveliness') if name in note.lower()}
            assert causes and named in (causes, set()), f'{arguments}: the cause is {causes or None}: {note}'
        elif re.search(r'\bcompatible\b', note, re.I):
            assert not causes, f'{arguments} is not compatible: {note}'
        found.append((arguments, note, report))
    return found


def check_examples(text, check):
    # Refused input ends with the same status 1 as a mismatch, and so does a mismatch of another policy.
    assert [note for _arguments, note, report in check_results(text, check)
            if re.search(r'reliability\b.*(?:mismatch|incompatib)|(?:mismatch|incompatib).*reliability', note, re.I)
            and (report['publisher']['reliability'], report['subscriber']['reliability']) == ('best_effort', 'reliable')
            ], 'the mismatch of reliability'
    bags = examples(text, 'rosbag2_qos_checker.py')
    compared = [check(*arguments, tool=rosbag2_qos_checker)[1]['compared'] for arguments in bags]
    asked = [any(argument.startswith('--sub') for argument in arguments) for arguments in bags]
    assert any(asked) and compared == asked, f'the bag: {bags}'


def test_the_examples_give_what_the_reference_says(check):
    check_examples(read('docs/TOOLS.md'), check)


MISMATCH = 'qos_checker.py --pub best_effort --sub reliable\n'
BAG = 'metadata.yaml --sub reliable'
ANOTHER = '```bash\npython3 scripts/qos_checker.py --pub {} --sub {}\n```\n'


@pytest.mark.parametrize('line', [
    '--pub best_effort --sub reliabel', '--pub best_effort', '--sub reliable', '--pub --sub'])
def test_refused_input_is_not_taken_for_a_mismatch(line, check):
    with pytest.raises(AssertionError, match='not accepted'):
        check(*line.split())


@pytest.mark.parametrize('old,new,wrong', [
    (MISMATCH, 'qos_checker.py --sub reliable  --pub best_effort\n', None),
    (MISMATCH, 'qos_checker.py --pub=best_effort --sub=reliable\n', None),
    (MISMATCH, f'{MISMATCH}python3 scripts/qos_checker.py --pub reliable --sub reliable\n', None),
    (MISMATCH, f'{MISMATCH}```\n\nA reliable publisher is compatible:\n\n{ANOTHER.format("reliable", "best_effort")}'
               '```bash\n', None),
    (f'```bash\npython3 scripts/{MISMATCH}```', 'The reliability of these two is incompatible over DDS, so this exits '
     f'with 1:\n\n```bash\npython3 scripts/{MISMATCH}```', None),
    (BAG, 'metadata.yaml --sub=reliable', None),
    (BAG, 'metadata.yaml --sub "reliable, volatile, keep_last, 10"', None),
    (BAG, 'metadata.yaml --sub="reliable, volatile, keep_last, 10" --strict', None),
    (MISMATCH, 'qos_checker.py --pub reliable --sub reliable\n', 'exits with 0'),
    (MISMATCH, 'qos_checker.py --pub reliable --sub best_effort\n', 'exits with 0'),
    (MISMATCH, 'qos_checker.py --pub reliable --sub transient_local\n', "the cause is {'durability'}"),
    # A right example somewhere else does not stand in for it.
    (MISMATCH, 'qos_checker.py --pub reliable --sub transient_local\n```\n\nA DDS reliability mismatch:\n\n'
               f'{ANOTHER.format("best_effort", "reliable")}```bash\n', "the cause is {'durability'}"),
    (MISMATCH, 'qos_checker.py --pub best_effort --sub reliabel\n', 'not accepted'),
    (MISMATCH, 'qos_checker.py --pub best_effort\n', 'not accepted'),
    (MISMATCH, 'qos_audit.py ~/ros2_ws/src\n', 'the mismatch of reliability'),
    *[(BAG, f'metadata.yaml --sub{value}', 'not accepted') for value in (
        '=reliabel', ' "reliable garbage"', ' reliable garbage', ' "reliable, volatile, keep_last, ten"', '')],
    (BAG, 'metadata.yaml --sub ""', 'the bag|not accepted'), (BAG, 'metadata.yaml', 'the bag|not accepted'),
    (BAG, f'{BAG}\npython3 scripts/rosbag2_qos_checker.py bag --sub "reliable garbage"', 'not accepted'),
])
def test_the_examples_can_be_written_in_another_way_but_not_wrongly(old, new, wrong, check):
    text = read('docs/TOOLS.md')
    needs(old in text, old)
    if wrong:
        with pytest.raises(AssertionError, match=wrong):
            check_examples(text.replace(old, new), check)
    else:
        check_examples(text.replace(old, new), check)


def says_zenoh_decides(text):
    """The statements that --dds-vendor changes the result. This knows a few verbs, not the language."""
    parts_of_it = [part for unit in paragraphs(text) for sentence in re.split(r'(?<=[.;:])\s+', words(unit))
                   if '--dds-vendor' in sentence for part in re.split(r'[,;]\s|\b(?:and|but|while)\b', sentence)]
    return [part for part in parts_of_it if re.search(
        r'\b(?:revers|flip|invert|overrul|overrid|chang|alter|affect|accept|approv|pass(?:es)?\b|ignor|skip)', part)
        and not re.search(r"\b(?:no|not|never|neither|nothing|without|only)\b|n't\b", part)]


PAIR = '`--pub best_effort --sub reliable'
ZENOH = 'python3 scripts/qos_checker.py --pub best_effort --sub reliable --dds-vendor zenoh\n'


@pytest.mark.parametrize('text,wrong', [
    (f'- {PAIR} --dds-vendor zenoh`: `INCOMPATIBLE`, exit status 1.', None),
    (f'| {PAIR} --dds-vendor zenoh` | `INCOMPATIBLE` | 1 |', None),
    ('```bash\n# Still exits with 1\n' + ZENOH + '```', None),
    ('```bash\npython3 scripts/qos_checker.py --dds-vendor=zenoh --preset sensor  # compatible, exit 0\n```', None),
    ('`--dds-vendor zenoh` only adds a warning and changes neither the verdict nor the exit status.', None),
    ('The verdict stays the same with `--dds-vendor zenoh`, which does not change the exit status.', None),
    (f'- {PAIR} --dds-vendor zenoh`: `COMPATIBLE`.', 'not compatible'),
    (f'- {PAIR} --dds-vendor zenoh`: exit status 0.', 'exits with 1'),
    (f'| {PAIR} --dds-vendor zenoh` | 0 |', 'exits with 1'),
    (f'| {PAIR} --dds-vendor zeno` | 1 |', 'not accepted'),
    ('```bash\n# Exits with 0\n' + ZENOH + '```', 'exits with 1'),
    ('`--dds-vendor zenoh` reverses the verdict and\nchanges neither.', 'reverses'),
    ('With `--dds-vendor zenoh`, the tool accepts the pair.', 'accepts'),
    ('- `--pub PROFILE --sub PROFILE`: the two profiles.', None),
])
def test_what_is_said_about_the_vendor_option_is_what_it_does(text, wrong, check):
    def verify():
        found = check_results(text, check)
        assert says_zenoh_decides(text) == []
        assert 'PROFILE' in text or not text.startswith(('-', '|', '`' * 3)) or found, 'not read'
    if wrong:
        with pytest.raises(AssertionError, match=wrong):
            verify()
    else:
        verify()


def test_naming_zenoh_changes_neither_the_verdict_nor_the_exit_status(check):
    pair = ['--pub', 'best_effort', '--sub', 'reliable']
    status, plain = check(*pair)
    with_zenoh, report = check(*pair, '--dds-vendor', 'zenoh')
    assert status == with_zenoh == 1 and plain['compatible'] is report['compatible'] is False
    assert len(report['vendor_warnings']) > len(plain['vendor_warnings'])
    # The reader is told so where the tool is described, and sees the result of a pair that does not match.
    about = dict(parts(read('docs/TOOLS.md'), 3))['`qos_checker.py`']
    assert '`--dds-vendor zenoh`' in about and '`rmw_zenoh_cpp`' in about
    assert says_zenoh_decides(read('docs/TOOLS.md')) == []
    assert [arguments for arguments, note, shown in check_results(about, check)
            if 'zenoh' in ' '.join(arguments) and not shown['compatible'] and re.search(r'\b1\b', note)]


RMW = 'get_rmw_implementation_identifier'


def check_reproduction(text):
    """The commands of the experiment name an example that exists and the call that tells the middleware.

    The text around them names no script that does not exist either.

    The code after -c is only read, never run.
    """
    scripts, calls = [], []
    for argv in commands(text):
        if argv[0] not in ('python', 'python3'):
            continue
        if argv[1:2] == ['-c']:
            tree = ast.parse(argv[2])
            names = {}
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    module = f'{node.module}.' if isinstance(node, ast.ImportFrom) else ''
                    names.update((name.asname, module + name.name) if name.asname else
                                 (name.name.split('.')[0], module + name.name.split('.')[0]) for name in node.names)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    first, dot, rest = ast.unparse(node.func).partition('.')
                    calls.append(names.get(first, '' if dot else first) + dot + rest)
        else:
            scripts += [word for word in argv[1:] if word.endswith('.py')]
    assert scripts and all(name.startswith('examples/') for name in scripts), f'the script: {scripts}'
    scripts += re.findall(r'\b(?:examples|scripts)/[\w/]+\.py\b', '\n'.join(inline_code(text)))
    assert [name for name in scripts if not (ROOT / name).is_file()] == [], f'the script: {scripts}'
    assert 'print' in calls and {name for name in calls if name.startswith('rclpy.')} in (
        {f'rclpy.{RMW}'}, {f'rclpy.utilities.{RMW}'}), f'the middleware: {calls}'


def test_the_experiment_can_be_repeated_with_the_commands_of_the_case_study():
    check_reproduction(read('docs/QOS_CASE_STUDY.md'))


@pytest.mark.parametrize('code,script,wrong', [
    (f'"import rclpy; print(rclpy.{RMW}())"', 'examples/qos_roundtrip.py', None),
    (f"'import rclpy as ros;  print( ros.{RMW}() )'", '"examples/qos_roundtrip.py"', None),
    (f'"from rclpy import {RMW} as name; print(name())"', '-B examples/qos_roundtrip.py', None),
    (f'"import rclpy; print(rclpy.{RMW}())"', 'examples/qos_roundttrip.py', 'the script'),
    (f'"import rclpy; print(rclpy.{RMW}())"', '--version', 'the script'),
    (f'"import rclpy; print(rclpy.{RMW}())"', 'scripts/qos_checker.py', 'the script'),
    (f'"import rclpy; print(rclpy.{RMW}())"',
     'examples/qos_roundtrip.py\n```\n\n`examples/qos_roundttrip.py`\n\n```bash', 'the script'),
    ('"import rclpy; print(rclpy.get_wrong_implementation_identifier())"', 'examples/qos_roundtrip.py', 'middleware'),
    (f'"import rclpy; print(rclpy.{RMW})"', 'examples/qos_roundtrip.py', 'middleware'),
    (f'"import rclpy; print(\'rclpy.{RMW}()\')"', 'examples/qos_roundtrip.py', 'middleware'),
    (f'"import rclpy; rclpy.init(); print(rclpy.{RMW}())"', 'examples/qos_roundtrip.py', 'middleware'),
    (f'"print(rclpy.{RMW}())"', 'examples/qos_roundtrip.py', 'middleware'),
])
def test_a_wrong_command_of_the_experiment_is_found(code, script, wrong):
    text = f'```bash\npython3 -c {code}\n```\n\n```bash\n# Publishes test data.\npython3 {script}\n```\n'
    if wrong:
        with pytest.raises(AssertionError, match=wrong):
            check_reproduction(text)
    else:
        check_reproduction(text)
