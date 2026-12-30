"""Repository-level packaging and workflow regression tests."""

import functools
import json
from pathlib import Path
import re
import tempfile

import pytest

from scripts import create_package
from tests.doc_markdown import fences, linked_files, needs, paragraphs, parts, prose, read
from tests.test_qos_documents import words

ROOT = Path(__file__).resolve().parents[1]


def test_project_local_settings_are_not_committed():
    assert not (ROOT / '.claude' / 'settings.json').exists()
    assert not (ROOT / '.claude' / 'hooks' / 'no_ai_attribution.py').exists()


def test_gitignore_keeps_local_client_state_out():
    gitignore = (ROOT / '.gitignore').read_text(encoding='utf-8')
    assert '.claude/' in gitignore.splitlines()


def test_plugin_hooks_use_repository_scripts():
    path = ROOT / 'hooks' / 'hooks.json'
    with path.open('r', encoding='utf-8') as handle:
        hooks = json.load(handle)['hooks']
    for event, groups in hooks.items():
        for group in groups:
            for hook in group['hooks']:
                # -B keeps __pycache__ out of a provenance-tracked installation.
                assert hook['command'] == (
                    'python3 -B "${CLAUDE_PLUGIN_ROOT}/scripts/claude_hook.py" ' + event)
    adapter = (ROOT / 'scripts/claude_hook.py').read_text(encoding='utf-8')
    for script in ('skill_validate_hook.py', 'skill_stop_hook.py'):
        assert script in adapter and (ROOT / 'scripts' / script).is_file()


def test_ci_uses_standard_plugin_locations():
    github_dir = ROOT / '.github'
    if not github_dir.is_dir():
        pytest.skip('not a full checkout (.github absent)')
    workflow = (github_dir / 'workflows' / 'test.yml').read_text(encoding='utf-8')
    assert '.claude-plugin/plugin.json' in workflow
    assert 'hooks/hooks.json' in workflow
    assert '.claude/hooks/' not in workflow


# What the prompt of each example asks for, in whatever words: each of the first is in it, and none of the second.
PROMPTS = {
    'subscriber': ((r'\bsubscriber\b', r'\b(not|isnt|doesnt|never|no|nothing)\b', r'\b(receiv\w+|gets?|getting)\b',
                    r'\bsensor\b', r'\b(messages?|data)\b'), ()),
    'driver': ((r'\b(create|generate|make|write|build)\b', r'\bc\+\+', r'\bdriver\b', r'\bpackage\b', r'\blidar\b'),
               (r'\b(not|dont|never|without|no)\b',)),
}


def _example(examples, name):
    """{'without': text, 'with': text} of the one example whose prompt asks for this."""
    wanted, unwanted = PROMPTS[name]
    found = []
    for title, body in parts(examples, 2)[1:]:
        before, *answers = parts(body, 3)
        quote = ' '.join(re.findall(r'^ {0,3}> ?(.*)$', prose(before[1]), re.M))
        quote = re.sub(r"['\u2019]", '', quote.lower())
        if all(re.search(one, quote) for one in wanted) and not any(re.search(one, quote) for one in unwanted):
            found.append((title, answers))
    assert len(found) == 1, f'{name}: {len(found)} examples with this prompt'
    title, answers = found[0]
    texts = {}
    for kind in ('without', 'with'):
        bodies = [body for heading, body in answers if re.match(kind + r'\b.*\bskill\b', heading, re.I)]
        assert len(bodies) == 1, f'{title}: {len(bodies)} answers {kind} the skill'
        texts[kind] = bodies[0]
        assert paragraphs(bodies[0]) and ''.join(code for _language, code in fences(bodies[0])).strip(), (title, kind)
    return texts


# What the package of the driver example has, whatever the files are called.
DRIVER = {'node': r'src/\w+_node\.cpp', 'launch file': r'launch/\w+\.launch\.py', 'parameters': r'config/\w+\.yaml',
          'node test': r'test/test_\w+\.cpp', 'launch test': r'test/test_\w+\.py'}


@functools.lru_cache(maxsize=None)
def _generated(name):
    """({file}, source of the node) of the C++ package that the generator writes with its default options."""
    with tempfile.TemporaryDirectory() as directory:
        create_package.create_cpp_package(name, Path(directory))
        root = Path(directory) / name
        files = {path.relative_to(root).as_posix() for path in root.rglob('*') if path.is_file()}
        return files, (root / 'src' / f'{name}_node.cpp').read_text(encoding='utf-8')


def _files(code):
    """The files with an extension in a tree, one in a line: its first word, whole (test_x.py.bak is not test_x.py)."""
    names = re.findall(r'^[ \t│├└─|`+-]*(\S+)', code, re.M)
    return {name for name in names if re.search(r'\w\.\w', name)}


def _named(sentence, files):
    """({file}, {other name}): what the sentence names that is one of the files, also without its directory, and not.

    Links, sites and documents and scripts of this repository are neither.
    """
    text = re.sub(r'\[[^]]*\]\([^)]*\)|https?://\S+|\b[\w.-]+\.(?:org|com)\b', '', sentence)
    names = re.findall(r'(?<![\w./*-])[\w/-][\w./-]*\.[a-z]\w+', text)
    known = {name for name in names if [file for file in files if f'/{file}'.endswith(f'/{name}')]}
    ours = {name for name in names if ('/' in name and (ROOT / name).is_file()) or (ROOT / 'docs' / name).is_file()}
    return known, set(names) - known - ours


# What follows one of these, up to the next comma or statement, is said not to be generated. The check knows only
# these words. In NOT_WRITTEN only such words and other files stand before a file: "not the limits in params.yaml"
# says nothing about params.yaml itself.
_BUT = r"(?:\b(?:except(?:ion of)?|excluding|not|cannot|without|other than|apart from|instead of|rather than)\b|n't\b)"
LEFT_OUT = (_BUT + r'(?:(?!\b(?:it|script|generator|and) (?:\w+ )?(?:writes|creates|generates|adds)\b)[^,;])*'
            r'|\b(?:never|no)\b(?:(?!\b(?:and|it|to)\b)[^,;])*')
NOT_WRITTEN = (rf'(?:(?:{_BUT}|(?:never|no|generates?|writes?|creates?|adds?|the|an?|any|files?|and|or|nor)\b)\s*'
               r'|`?[\w./-]+\.\w+`?\s*)*')


def _check_generator(answer):
    """What the text says that create_package.py generates is what it writes; the other files are said to be added."""
    tree = [code for _language, code in fences(answer) if re.search(r'^\w+/$', code, re.M)][0]
    files, node = _generated(re.search(r'^(\w+)/$', tree, re.M).group(1))
    extra = _files(tree) - files
    sentences = re.split(r'(?<=[.;:])\s+', ' '.join(paragraphs(answer)))
    about = []
    for sentence in sentences:
        if not re.search(r'create_package|generat|scaffold|\b(?:[Ii]t|script) (?:also )?(?:writes|creates|adds)\b',
                         sentence):
            added = re.match(r'(.*?)\b(?:is|are|comes)\b.*\bagent (?:\w+ )?adds?\b', sentence)
            assert not added or not _named(added.group(1), files)[0], f'generated, not added: {sentence}'
            continue
        left_out, said = ' '.join(re.findall(LEFT_OUT, sentence)), re.sub(LEFT_OUT, '', sentence)
        about.append(said)
        assert not _named(said, files)[1] | {file for file in extra if file in said}, f'not generated: {sentence}'
        if re.search(r'\b(?:all|every|each|whole)(?: \w+)? (?:files?|package)\b|\bfiles above\b', said):
            assert not [file for file in extra if file not in left_out], f'not all generated: {sentence}'
        denied = ' '.join(re.match(NOT_WRITTEN, phrase).group() for phrase in re.findall(LEFT_OUT, sentence))
        assert not _named(denied, files)[0], f'generated, not left out: {sentence}'
        assert 'Python' in said or not re.search(r'(?<!Lifecycle)\bNode\b', said), f'another kind of node: {sentence}'
    for file in extra:
        assert [one for one in sentences if file in one], f'{file}: not said to be added'
    assert 'LifecycleNode' in node and [one for one in about if 'LifecycleNode' in one], 'the kind of node'


def _no_measurement(text):
    """The text denies, in one phrase, that the examples are measured output of a model, and nowhere says they are.

    "not" has to belong to "measured". Only small words may stand between them.
    """
    denial = re.compile(r"(?:\b(?:not|never|no)|n't)(?: (?:an?|any|the|been|that|were|actual(?:ly)?|real|model|outputs?"
                        r"|results?|of|from))* measured\b(?: (?!but\b)[\w-]+){0,4}", re.I)
    denied = [phrase for phrase in denial.findall(text) if re.search(r'\bmodel', phrase)]
    claim = r'\b(?:are|is|were|was|but|show)(?: (?:all|also|both|the|actual(?:ly)?|real))* measured\b'
    return bool(denied) and not re.search(claim, denial.sub('', text))


def _check_examples(examples, readme):
    """Both examples have their prompt, a common answer and the answer with the skill, wherever they are."""
    # The guess comes first in one, the look at the running graph in the other.
    answers = _example(examples, 'subscriber')
    code = {kind: '\n'.join(code for _language, code in fences(text)) for kind, text in answers.items()}
    assert 'qos_profile_sensor_data' in code['without'], 'the guess'
    for command in ('ros2 topic list', 'ros2 topic type /camera/image_raw',
                    'ros2 topic info /camera/image_raw -v', 'ros2 node list --no-daemon'):
        assert command in code['with'].splitlines(), command
        assert command not in code['without'].splitlines(), command
    answers = _example(examples, 'driver')
    code = {kind: '\n'.join(code for _language, code in fences(text)) for kind, text in answers.items()}
    for part, path in DRIVER.items():
        here = {kind: [file for file in _files(text) if re.fullmatch(path, file)] for kind, text in code.items()}
        assert here['with'] and not here['without'], part
    _check_generator(answers['with'])
    introduction = [words(paragraph) for paragraph in paragraphs(parts(examples, 2)[0][1])]
    assert _no_measurement('\n'.join(introduction)), 'the examples are not measurements'
    assert 'docs/EXAMPLES.md' in linked_files(readme), 'the link to them'


def test_workflow_examples_are_kept_and_reachable_from_the_readme():
    _check_examples(read('docs/EXAMPLES.md'), read('README.md'))


def _replaced(old, new, count=1):
    def change(text):
        needs(old in text, old)
        return text.replace(old, new, count)
    return change


def _in_order(*order):
    """The document with only these examples: the one that asks for S or D (see PROMPTS), or a new text."""
    def change(text):
        starts = [match.start() for match in re.finditer(r'^## ', text, re.M)] + [len(text)]
        found = [text[start:end].rstrip() for start, end in zip(starts, starts[1:])]
        asks = {name: [one for one in found if re.search(f'^> .*{word}', one, re.M)]
                for name, word in (('S', 'subscriber'), ('D', 'LiDAR'))}
        needs(asks['S'] and asks['D'], 'the words of the prompts')
        return '\n\n'.join([text[:starts[0]].rstrip(), *[asks[one][0] if one in asks else one for one in order]])
    return change


QUESTION = "> My ROS 2 subscriber isn't receiving any sensor messages. Help me fix it."
LOOK = 'ros2 topic info /camera/image_raw -v\n'
PACKAGE = re.search(r'^(\w+)/$', read('docs/EXAMPLES.md'), re.M).group(1)
LAUNCH_TEST = re.search(r'test/test_\w+\.py', read('docs/EXAMPLES.md')).group()
GENERATED = f'the files above except `{LAUNCH_TEST}`, and'
DISCLAIMER = 'They are illustrations, not measured model outputs.'
ANOTHER = """## A node that stops

> My node stops without a message. What should I check?

### Without the skill

```text
## Not a heading
### With the skill
```

### With the skill

Read its log."""


@pytest.mark.parametrize('change', [
    pytest.param(_in_order('D', 'S'), id='other order'),
    pytest.param(_in_order('S', 'D', ANOTHER), id='a third example'),
    pytest.param(_in_order('S', ANOTHER, 'D'), id='an example in between'),
    pytest.param(_replaced('A subscriber receives no sensor messages', 'No messages arrive'), id='other title'),
    pytest.param(_replaced(QUESTION, '> Help me fix this: my ROS 2 subscriber\n> does not get any sensor data!'),
                 id='other words'),
    pytest.param(_replaced(LAUNCH_TEST, 'test/test_other.py', 9), id='another name for the launch test'),
    pytest.param(_replaced(PACKAGE, 'other_lidar', 99), id='another name for the package'),
    pytest.param(_replaced(GENERATED, f'and the files above, but not `{LAUNCH_TEST}`, and'),
                 id='generator reworded'),
    pytest.param(_replaced('above except', 'above excluding'), id='excluding'),
    pytest.param(_replaced('above except', 'above other than'), id='other than'),
    pytest.param(_replaced('and a `README.md`', 'and the files `README.md` and `params.yaml`'), id='files named'),
    pytest.param(_replaced('The driver code', 'The agent adds the limits to `config/params.yaml`. The driver code'),
                 id='a generated file edited later'),
    pytest.param(_replaced('above except', 'above with the exception of'), id='with the exception of'),
    pytest.param(_replaced('The driver code', 'See docs/TOOLS.md on the generator. It generates code for '
                           'the distributions on docs.ros.org. The driver code'), id='other names'),
    pytest.param(_replaced('The driver code', 'It generates a package, but not the limits in `config/params.yaml`, and '
                           'it does not overwrite `package.xml`. The driver code'), id='what a generated file lacks'),
    pytest.param(_replaced('├── config/params.yaml', '├── config/params.yaml  # for x.launch.py, 3.8'),
                 id='a file in a comment'),
    pytest.param(_replaced('the starting point.', 'the starting point, see [TOOLS.md](TOOLS.md).'), id='a link'),
    pytest.param(_replaced(f'├── {LAUNCH_TEST}', f'├── {LAUNCH_TEST}  # added later'), id='a comment in the tree'),
    pytest.param(_replaced(DISCLAIMER, 'They were not\nmeasured on a model.'), id='shorter disclaimer'),
    pytest.param(_replaced(DISCLAIMER, 'These are **not** actual measured outputs of a model, but illustrations.'),
                 id='disclaimer reworded'),
    pytest.param(_replaced('is an example of what the agent then adds', 'comes from the agent'), id='agent reworded'),
    pytest.param(_replaced('`scripts/create_package.py` can create the starting point.',
                           '`scripts/create_package.py` can create the starting point for every supported distribution.'
                           '\nFor Python, it generates a plain `Node`.'), id='more about the generator'),
    pytest.param(lambda text: f'{text}\n```bash\nros2 launch my_lidar_driver bringup.launch.py\n```\n', id='a command'),
    pytest.param(_replaced('```bash\n', '```bash\n## not a heading\n'), id='heading in code'),
    pytest.param(lambda text: f'{text}\n<!--\n## A subscriber\n\n{QUESTION}\n-->\n', id='comment'),
])
def test_the_examples_can_be_edited_and_moved(change):
    _check_examples(change(read('docs/EXAMPLES.md')), read('README.md'))


@pytest.mark.parametrize('change,reason', [
    (_in_order('D'), 'subscriber: 0 examples'),
    (_in_order('S'), 'driver: 0 examples'),
    (_in_order('S', 'D', 'S'), 'subscriber: 2 examples'),
    (_replaced(QUESTION, ''), 'subscriber: 0 examples'),
    (_replaced(QUESTION, f'<!--\n{QUESTION}\n-->'), 'subscriber: 0 examples'),
    (_replaced("isn't receiving any", 'is receiving all'), 'subscriber: 0 examples'),
    (_replaced('> Create a', '> Do not create a'), 'driver: 0 examples'),
    (_replaced('> Create a C++', '> Create a Python'), 'driver: 0 examples'),
    (_replaced('### Without the skill', '### Before'), '0 answers without the skill'),
    (_replaced('### With the skill', '<!-- ### With the skill -->'), '0 answers with the skill'),
    (lambda text: re.sub(r'(?ms)(^### Without the skill\n).*?(?=^### With )', r'\1\n', text, count=1), "'without')"),
    (lambda text: re.sub(r'(?ms)(^### With the skill\n).*?(?=^## |\Z)', r'\1\n', text, count=1), "'with')"),
    (_replaced(LOOK, ''), LOOK.strip()),
    (_replaced(LOOK, '# ' + LOOK), LOOK.strip()),
    # In the other example, and in the answer without the skill.
    (lambda text: _replaced(LOOK, '')(_in_order('S', 'D')(text)) + f'\n```bash\n{LOOK}```\n', LOOK.strip()),
    (lambda text: _replaced('```python\n', '```python\n' + LOOK)(_replaced(LOOK, '')(text)), LOOK.strip()),
    (_replaced(f'├── {LAUNCH_TEST}\n', ''), 'launch test'),
    (_replaced('├── config/params.yaml\n', ''), 'parameters'),
    (_replaced(GENERATED, 'the files above, and'), 'not all generated'),
    (_replaced(GENERATED, f'`{LAUNCH_TEST}`, and'), 'not generated'),
    (_replaced(GENERATED, f'`{LAUNCH_TEST}` but not the driver code, and'), 'not generated'),
    (_replaced(GENERATED, 'the files above except `config/params.yaml`, and'), 'not all generated'),
    (_replaced('`LifecycleNode`, the files', '`Node`, not a `LifecycleNode`, the files'), 'another kind of node'),
    (_replaced(GENERATED, 'all files above, and'), 'not all generated'),
    (_replaced(f'test/test_{PACKAGE}.cpp', 'test/test_driver.cpp'), 'not all generated'),
    (_replaced('a\n`LifecycleNode`, the files', 'the files'), 'the kind of node'),
    (lambda text: re.sub(r'(?ms)^`scripts/create_package.py` can.*?(?=^## |\Z)', '', text), 'not said to be added'),
    *[(_replaced(LAUNCH_TEST, LAUNCH_TEST + end, count), 'launch test')
      for end in ('.bak', '.disabled', '~', '.py') for count in (1, 9)],
    (_replaced(f'src/{PACKAGE}_node.cpp', f'src/{PACKAGE}_node.cpp.old'), 'node'),
    (_replaced('config/params.yaml', 'config/params.yaml.orig'), 'parameters'),
    (_replaced('a `README.md`', 'a `missing.txt`'), 'not generated'),
    *[(_replaced(LAUNCH_TEST, new), 'launch test')
      for new in (f'# {LAUNCH_TEST} is not here', f'{LAUNCH_TEST},v', f'{LAUNCH_TEST}#', f'x.md  # no {LAUNCH_TEST}')],
    (_replaced(GENERATED, f'the files above except `{LAUNCH_TEST}` and `config/params.yaml`, and'),
     'generated, not left out'),
    *[(_replaced('The driver code', f'{text}. The driver code'), reason) for text, reason in (
        ('It does not generate config/params.yaml', 'generated, not left out'),
        (f'With no more work it also writes {LAUNCH_TEST}', 'not generated'),
        (f'It needs no option to generate {LAUNCH_TEST}', 'not generated'),
        (f'Apart from that it generates {LAUNCH_TEST}', 'not generated'),
        (f"The generator doesn't ask and writes {LAUNCH_TEST}", 'not generated'),
        ('It generates CHANGELOG.md', 'not generated'))],
    (_replaced('it generates a\n', 'it cannot generate a\n'), 'the kind of node'),
    (_replaced(f'test `{LAUNCH_TEST}` is', 'test `config/params.yaml` is'), 'generated, not added'),
    (_replaced('a `README.md`', 'a `README.md` and missing.txt'), 'not generated'),
    (_replaced('generates a\n`LifecycleNode`', 'generates no\n`LifecycleNode`'), 'the kind of node'),
    (_replaced('it generates a\n', "it doesn't generate a\n"), 'the kind of node'),
    (_replaced('not measured model outputs', 'measured model outputs'), 'not measurements'),
    *[(_replaced(DISCLAIMER, text), 'not measurements') for text in (
        'They are not illustrations but measured model outputs.',
        'They are not typical examples but measured model outputs.',
        'They are measured model outputs, not illustrations.',
        'They are not only measured but model outputs.',
        'They are measured model outputs. <!-- They are not measured model outputs. -->',
        'They are [model outputs](x.md "not measured model outputs").',
        'They are not shown. They are measured model outputs.',
        f'{DISCLAIMER} In fact, they are all measured.')],
    (lambda text: _replaced(DISCLAIMER, '')(text) + f'\n{DISCLAIMER}\n', 'not measurements'),
])
def test_a_lost_part_of_an_example_is_found(change, reason):
    with pytest.raises(AssertionError, match=re.escape(reason)):
        _check_examples(change(read('docs/EXAMPLES.md')), read('README.md'))


def test_a_lost_link_to_the_examples_is_found():
    for other in (r'[\1](docs/ROS_CI.md)', r'<!-- \g<0> -->', r'`\g<0>`'):
        readme = re.sub(r'\[([^]]*)\]\((?:\.?/)?docs/EXAMPLES\.md[^)]*\)', other, read('README.md'))
        with pytest.raises(AssertionError, match='the link to them'):
            _check_examples(read('docs/EXAMPLES.md'), readme)


def _check_sources_commands(name):
    github_dir = ROOT / '.github'
    if not github_dir.is_dir():
        pytest.skip('not a full checkout (.github absent)')
    text = (github_dir / 'workflows' / name).read_text(encoding='utf-8')
    commands = [line.strip() for line in text.splitlines()
                if 'validate_skill.py' in line and '--check-sources' in line
                and not line.lstrip().startswith('#')]
    assert commands, name + ' must check source review dates'
    return commands


@pytest.mark.parametrize('name', ['source-review.yml', 'release-gate.yml'])
def test_review_and_release_gates_fail_on_overdue_sources(name):
    # The default mode is the strict one; these gates must not opt out of it.
    for command in _check_sources_commands(name):
        assert '--overdue' not in command, command


def test_pull_request_gate_only_reports_overdue_sources():
    for command in _check_sources_commands('test.yml'):
        assert '--overdue warn' in command, command


def test_release_gate_runs_before_a_tag_exists():
    github_dir = ROOT / '.github'
    if not github_dir.is_dir():
        pytest.skip('not a full checkout (.github absent)')
    yaml = pytest.importorskip('yaml')
    workflow = yaml.safe_load(
        (github_dir / 'workflows' / 'release-gate.yml').read_text(encoding='utf-8'))
    triggers = workflow.get('on') or workflow.get(True)
    assert 'main' in triggers['push']['branches']
    assert triggers['push']['tags'] == ['v*']
    assert 'workflow_dispatch' in triggers
    # The gate reports; it must never publish or write to the repository.
    assert workflow['permissions'] == {'contents': 'read'}
