"""A visitor who follows the README ends up with a working installation.

The links and pictures of the README and of docs/ lead somewhere, each client is sent to
its own instructions, and those instructions install the skill where that client looks for
it. Only what a reader sees counts (tests/doc_markdown.py). The wording, order and length
of the text are free.

Commands are read from the documents as text. No text of a document is given to a shell or
run. Two things run here, both scripts of this repository, started by this Python in an
empty home directory (isolated()):

- the installer and the workspace check, with arguments that are written in this file and
  that the documents must repeat exactly;
- `--help` of the scripts in SHOW_HELP, to see which options they have.

No other script is started, and no other command: not the hooks that start their check
without looking at their arguments, and nothing for ROS 2.
"""
import importlib
import json
import os
import posixpath
import re
import site
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml

from tests.doc_markdown import (commands, fences, inline_code, linked_files, links, needs, paragraphs, parts,
                                pictures, prose, read, sections)
from tests.test_readme_figure import write_workspace

ROOT = Path(__file__).resolve().parents[1]
SKILL = 'ros2-engineering-skills'
DOCUMENTS = ['README.md'] + sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / 'docs').glob('*.md'))
# The directory of the home directory in which each client looks for skills (docs/CLIENT_COMPATIBILITY.md).
CLIENTS = {'codex': '.agents', 'cursor': '.cursor', 'gemini': '.gemini'}
LABELS = {'codex': 'Codex', 'cursor': 'Cursor', 'gemini': 'Gemini CLI'}
PLUGIN = [['claude', 'plugin', 'marketplace', 'add', 'dbwls99706/ros2-engineering-skills'],
          ['claude', 'plugin', 'install', 'ros2-engineering@ros2-engineering-skills']]


def start_links():
    """[(label, target)] of the links that come before the first section of the README."""
    top = links(parts(read('README.md'), 2)[0][1])
    assert not [target for label, target in top if not label and target.startswith('#')], 'write them as Markdown'
    return [(label.strip('*_ '), target) for label, target in top]


def section(label):
    """The section that the one link with this label at the top of the README leads to."""
    targets, found = [target for name, target in start_links() if name == label], sections(read('README.md'))
    assert len(targets) == 1, f'the top of the README has {len(targets)} links for {label}: {targets}'
    assert targets[0].startswith('#') and targets[0][1:] in found, f'the link for {label} leads to no section'
    return found[targets[0][1:]]


def isolated(home):
    """The environment for a script that runs here: nothing of the user, of a client or of a ROS 2 workspace.

    What the system needs, such as PATH and SystemRoot, stays. The packages come from this
    Python itself, never from the packages, settings or start-up code of the user.
    """
    own = ('AMENT_', 'CLAUDE', 'CODEX_', 'COLCON_', 'CURSOR_', 'GEMINI_', 'PYTHON', 'ROS', 'SKILL_', 'XDG_')
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith(own)}
    return {**environment, 'HOME': str(home), 'USERPROFILE': str(home), 'PYTHONNOUSERSITE': '1'}


def start(script, arguments, home, cwd):
    return subprocess.run([sys.executable, '-B', str(script), *arguments], cwd=cwd, env=isolated(home),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding='utf-8',
                          timeout=120, check=False)


def run(argv, home):
    """Run the installer or the workspace check from the clone, as the README tells to."""
    assert argv[0] == 'python3' and argv[1] in ('scripts/install_skill.py', 'scripts/workspace_checks.py'), argv
    return start(bundled(argv[1]), argv[2:], home, ROOT)


def bundled(name):
    """The file of a script of this repository. Any other path is refused, also one that only leads to it."""
    assert re.fullmatch(r'scripts/\w+\.py', name), f'{name}: not the path of a script in scripts/'
    file = ROOT / name
    assert file.is_file() and not file.is_symlink(), f'{name}: no such script'
    assert file.resolve() == ROOT.resolve() / name, f'{name}: outside this repository'
    return file.resolve()


@pytest.fixture(autouse=True, scope='module')
def packages_of_this_python():
    """isolated() leaves out the packages of the user, so PyYAML has to be a package of this Python."""
    assert not Path(yaml.__file__).is_relative_to(site.getusersitepackages()), (
        'PyYAML is installed for the user only: run the tests in a virtual environment with requirements.txt')


def broken_addresses(name, text, root=ROOT):
    """The relative links and pictures of a document that lead to no file of the repository, or to no section of it.

    As on GitHub, an address that starts with / starts in the root of the repository.
    """
    broken = []
    pages = [target for _label, target in links(text)]
    for target in pages + [address for _alternative, addresses in pictures(text) for address in addresses]:
        if re.match(r'//|[a-z][a-z0-9+.-]+:', target, re.I):
            continue
        path, _, anchor = target.partition('#')
        path = unquote(path.partition('?')[0])
        start_at = '' if path.startswith('/') else posixpath.dirname(name)
        inside = posixpath.normpath(posixpath.join(start_at, path.lstrip('/'))) if path else name
        file = root / inside
        if (not target or inside.split('/')[0] == '..' or not file.exists()
                or not file.resolve().is_relative_to(root.resolve())):
            broken.append(target)
        elif anchor and file.is_file() and file.suffix == '.md':
            if unquote(anchor) not in sections(text if inside == name else file.read_text(encoding='utf-8')):
                broken.append(target)
    return broken


@pytest.mark.parametrize('name', DOCUMENTS)
def test_every_relative_link_and_picture_leads_somewhere(name):
    assert not broken_addresses(name, read(name))


def test_the_claude_code_link_leads_to_the_plugin():
    found = section('Claude Code')
    assert 'claude plugin list' in inline_code(found) + [' '.join(argv) for argv in commands(found)]
    assert commands(found) == PLUGIN
    assert 'install_skill.py' not in found
    marketplace = json.loads(read('.claude-plugin/marketplace.json')) if (ROOT / '.claude-plugin').is_dir() else None
    if marketplace:
        assert PLUGIN[1][-1] == f"{marketplace['plugins'][0]['name']}@{marketplace['name']}"


def without_alternative(text):
    """The pictures that a screen reader has no words for. GitHub makes a link of each picture, so all need them."""
    shown = pictures(text)
    return [addresses for alternative, addresses in shown if alternative is not None and not alternative.strip()]


@pytest.mark.parametrize('name', DOCUMENTS)
def test_every_picture_has_a_text_alternative(name):
    assert not without_alternative(read(name))


def test_the_names_a_visitor_types_are_right():
    names = {'Claude Code': f'/ros2-engineering:{SKILL}', 'Codex': f'${SKILL}', 'Cursor': SKILL, 'Gemini CLI': SKILL}
    for label, name in names.items():
        assert name in inline_code(section(label)), label
        assert not [code for code in inline_code(section(label)) if SKILL in code and code != name], label
    # Gemini CLI has no name to type for a skill, only this list.
    assert [code for code in inline_code(section('Gemini CLI')) if code.startswith('/')] == ['/skills list']


def test_public_anchors_still_lead_to_their_part():
    # Links from outside use these. They are kept when a heading gets another name.
    found = sections(read('README.md'))
    install = commands(found['installation'])
    assert PLUGIN[0] in install and PLUGIN[1] in install
    assert {argv[-1] for argv in install if argv[1:3] == ['scripts/install_skill.py', '--client']} == set(CLIENTS)
    assert commands(found['claude-code-plugin']) == PLUGIN
    included = prose(found['what-is-included']).lower()
    assert not commands(found['what-is-included'])
    assert [word for word in ('qos', 'launch', 'references', 'package generation') if word not in included] == []


def test_the_plugin_is_updated_after_its_marketplace():
    # Without the first command the client compares the plugin with an old copy of the marketplace.
    readme = read('README.md')
    update = [['claude', 'plugin', 'marketplace', 'update', SKILL], ['claude', 'plugin', 'update', PLUGIN[1][-1]]]
    client = [argv for argv in commands(readme) if argv[0] == 'claude']
    assert [argv for argv in client if 'update' in argv] == update
    assert [argv for argv in client if 'update' not in argv] == PLUGIN
    for label in ['Claude Code', *LABELS.values(), 'Standalone CLI']:
        assert not [argv for argv in commands(section(label)) if argv in update], label


def test_the_check_for_pyyaml_imports_pyyaml():
    clone = sections(read('README.md'))['set-up-a-clone']
    check = 'python3 -c "import yaml"'
    assert ['python3', '-c', 'import yaml'] in commands(clone)
    assert check in inline_code(section('Claude Code'))
    for name in ('README.md', 'docs/CLIENT_COMPATIBILITY.md'):
        text = read(name)
        assert {argv[2] for argv in commands(text) if argv[:2] == ['python3', '-c']} == {'import yaml'}, name
        assert {code for code in inline_code(text) if code.startswith('python3 -c')} == {check}, name


def settings(text):
    """[(variable, value)] of the shell commands that set a variable of the plugin for Claude Code.

    A plain NAME=value stays in the shell: a program that is started later does not get it.
    """
    found = []
    for argv in commands(text):
        for index, word in enumerate(argv):
            name, sign, value = word.partition('=')
            if re.fullmatch(r'ROS2_SKILL_\w+', name) and sign:
                assert argv[0] == 'export' or argv[index + 1:] == ['claude'], f'not passed to Claude Code: {argv}'
                found.append((name, value))
    return found


def test_the_settings_of_the_hooks_reach_them_and_do_what_the_readme_says(monkeypatch):
    readme = read('README.md')
    blocks = [settings(f'```bash\n{code}```\n') for language, code in fences(readme) if language == 'bash']
    # Two separate choices: somebody who copies one block gets one of them.
    assert sorted(block for block in blocks if block) == [
        [('ROS2_SKILL_ACTUATION', 'ask')], [('ROS2_SKILL_DISABLE_HOOKS', 'Stop')]]
    for label in ['Claude Code', *LABELS.values(), 'Standalone CLI']:
        assert not settings(section(label)), f'{label}: a setting is not a step of the installation'

    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    hook = importlib.import_module('claude_hook')
    events = json.loads(read('hooks/hooks.json'))['hooks']
    for name in DOCUMENTS:
        text = read(name)
        shown = inline_code(text) + [code for _language, code in fences(text)]
        written = [part.split('=') for part in re.findall(r'\bROS2_SKILL_\w+=\w+', '\n'.join(shown))]
        for variable, value in written + [list(pair) for pair in settings(text)]:
            assert variable in (getattr(hook, key) for key in dir(hook) if key.endswith('_ENV')), (name, variable)
            monkeypatch.setenv(variable, value)
            if variable == hook.ACTUATION_ENV:
                assert hook.actuation_mode() == value, (name, value)
            if variable == hook.DISABLE_ENV:
                assert [event for event in events if hook.hooks_disabled(event)] == [value], (name, value)
            monkeypatch.delenv(variable)


def test_the_clone_is_the_directory_the_other_commands_start_in():
    clone = sections(read('README.md'))['set-up-a-clone']
    first, second = commands(clone)[:2]
    assert first == ['git', 'clone', f'https://github.com/dbwls99706/{SKILL}.git']
    assert second == ['cd', SKILL]
    for label in [*LABELS.values(), 'Standalone CLI']:
        # Somebody who follows the link at the top sees no other section: this one says where to start.
        before = [target for _label, target in links(section(label).split('```')[0])]
        assert '#set-up-a-clone' in before, f'{label}: the clone is not named before the command'


def verify_command():
    """(argv, client) of the command that checks an installation, and the client that its section uses as the example.

    The section says which name in the command to replace for another client. That name is the example.
    """
    text = sections(read('README.md'))['verify-and-update']
    guides = [words for words in paragraphs(text) if set(CLIENTS) <= set(inline_code(words))]
    assert len(guides) == 1, 'one paragraph names the word to replace and what to replace it with'
    example = set(re.findall(r'\b(?:replace|change|instead of|in place of)\s+`(\w+)`', guides[0], re.I))
    found = [argv for argv in commands(text) if '--verify' in argv]
    assert len(example) == len(found) == 1, (example, found)
    assert found[0][:2] == ['python3', 'scripts/install_skill.py']
    assert sorted(found[0][2:]) == sorted(['--verify', '--client', *example]), found[0]
    return found[0], *example


@pytest.mark.parametrize('client', sorted(CLIENTS))
def test_the_commands_for_a_client_install_the_skill_for_that_client(client, tmp_path):
    # Without --client the installer uses its default, which is no client of its own.
    install = ['python3', 'scripts/install_skill.py', '--client', client]
    assert commands(section(LABELS[client])) == [install]
    result = run(install, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    installed = [path.parent.relative_to(tmp_path).as_posix() for path in tmp_path.rglob('SKILL.md')]
    assert installed == [f'{CLIENTS[client]}/skills/{SKILL}']

    # Nothing else is installed in this home directory. The command of the example runs as it is written.
    verify, example = verify_command()
    result = run([client if word == example else word for word in verify], tmp_path)
    assert result.returncode == 0 and json.loads(result.stdout)['status'] == 'clean', result.stdout


def test_the_standalone_command_checks_a_workspace(tmp_path):
    check = ['python3', 'scripts/workspace_checks.py', '~/ros2_ws']
    assert commands(section('Standalone CLI')) == [check]
    write_workspace(tmp_path / 'ros2_ws')
    result = run([*check[:-1], str(tmp_path / 'ros2_ws')], tmp_path)
    assert result.returncode == 1 and "executable 'mapper_node'" in result.stdout, result.stdout + result.stderr


# The scripts that may be started with --help: each was read, and handles its arguments before it does anything
# else. A script does not come here because a document names it. The two hook scripts skill_stop_hook.py and
# skill_workspace_hook.py have no options and start their check whatever they are given.
SHOW_HELP = {'create_package.py', 'install_skill.py', 'launch_validator.py', 'qos_audit.py', 'qos_checker.py',
             'rosbag2_qos_checker.py', 'skill_validate_hook.py', 'validate_skill.py', 'verify_eval_capture.py',
             'workspace_checks.py'}


def options_of(script, home):
    """{option: what must follow it} from the help of a script: None, a list of words, or [] for any word."""
    assert script.name in SHOW_HELP, f'{script.name}: its options cannot be checked, see SHOW_HELP'
    result = start(script, ['--help'], home, home)
    assert result.returncode == 0, result.stderr
    # Each option starts a line that is indented by two spaces; the text that explains it is indented more.
    lines = re.findall(r'^  (-.*?)(?:  .*)?$', result.stdout, re.M)
    found = {}
    for line in lines:
        value = re.search(r' (?:\{(.+)\}|[A-Z][A-Z_]*)(?: \[.*\])?$', line)
        follows = None if value is None else (value.group(1) or '').split(',') if value.group(1) else []
        found.update(dict.fromkeys(re.findall(r'(?:^|, )(--?\w[\w-]*)', line), follows))
    return found


def options_in(arguments):
    """[(option, the word after it or None)]: no `-`, no negative number, and nothing after `--`."""
    words = arguments[:arguments.index('--')] if '--' in arguments else arguments
    marked = [word.startswith('-') and word != '-' and not re.fullmatch(r'-\d+|-\d*\.\d+', word) for word in words]
    found = []
    for index, word in enumerate(words):
        if marked[index]:
            option, joined, value = word.partition('=')
            after = words[index + 1] if words[index + 1:] and not marked[index + 1] else None
            found.append((option, value if joined else after))
    return found


def paths_in(arguments):
    """The arguments, or values of `--option=value`, that name something in a directory of this repository."""
    words = [word.partition('=')[2] or word if word.startswith('-') else word for word in arguments]
    return [word for word in words if '/' in word and word[0] not in '/~' and (ROOT / word.split('/')[0]).is_dir()]


def check_command(argv, home, known):
    """A command that starts a script of this repository names one that exists, with options that it has.

    An option that needs a value has one, and a path into this repository leads to a file or directory of it.
    Other commands are left alone. *known* keeps the options of the scripts seen so far.
    """
    while argv and re.match(r'\w+=', argv[0]):
        argv = argv[1:]
    starts = [index for index, word in enumerate(argv) if re.fullmatch(r'(?:.*/)?(?:python[\d.]*|py)', word)]
    if 0 not in starts or argv[1:2] in ([], ['-c'], ['-m']):
        hidden = argv if starts else argv[:1]
        assert not [word for word in hidden if re.search(r'scripts/.*\.py', word)], f'{argv}: cannot be checked'
        return
    if re.fullmatch(r'(examples|tests)/\w+\.py', argv[1]):
        assert (ROOT / argv[1]).is_file() and not options_in(argv[2:]), f'{argv}: not in scripts/, cannot be checked'
        return
    script = bundled(argv[1])
    used = options_in(argv[2:])
    if used and script not in known:
        known[script] = options_of(script, home)
    for option, value in used:
        assert option in known[script], f'{argv[1]} has no {option}'
        follows = known[script][option]
        assert follows is None or value and (not follows or value in follows), f'{argv[1]}: {option} needs a value'
    for path in paths_in(argv[2:]):
        file = (ROOT / path).resolve()
        assert file.is_relative_to(ROOT.resolve()) and file.exists(), f'{path}: no such file'


def test_documented_commands_use_scripts_and_options_that_exist(tmp_path):
    known = {}
    for name in ('README.md', 'docs/TOOLS.md', 'docs/CLIENT_COMPATIBILITY.md'):
        for argv in commands(read(name)):
            check_command(argv, tmp_path, known)
    assert {'install_skill.py', 'workspace_checks.py'} <= {script.name for script in known}


def test_the_readme_leads_to_what_was_moved_out_of_it():
    # A link that leads nowhere is found by test_every_relative_link_and_picture_leads_somewhere.
    assert {'docs/EXAMPLES.md', 'docs/TOOLS.md', 'docs/CLIENT_COMPATIBILITY.md'} <= linked_files(read('README.md'))


def described_tools(text):
    """The names in the headings of the tools, marked where no words follow before the next heading."""
    found = []
    for title, body in parts(text, 3):
        name = re.fullmatch(r'\W*`(\w+\.py)`\W*', title or '')
        if name:
            says = [words for words in paragraphs(body) if not words.startswith('#') and re.search(r'\w', prose(words))]
            found.append(name.group(1) if says else f'{name.group(1)}: no description')
    return found


def test_the_tools_reference_describes_every_tool():
    tools = {path.name for path in (ROOT / 'scripts').glob('*.py')
             if re.search(r'''^if __name__ == ['"]__main__['"]:''', path.read_text(encoding='utf-8'), re.M)}
    described = described_tools(read('docs/TOOLS.md'))
    assert sorted(described) == sorted(tools)


# ---------------------------------------------------------------------------
# The checks above find what they are for, and leave harmless edits alone.
# ---------------------------------------------------------------------------

def edited(monkeypatch, name, edit):
    """Let the checks of this file read *name* as *edit* changes it."""
    original = read
    text = edit(original(name))
    needs(text != original(name), 'the edit changes nothing')
    monkeypatch.setitem(globals(), 'read', lambda other: text if other == name else original(other))


def swap(old, new):
    def edit(text):
        needs(old in text, old)
        return text.replace(old, new)
    return edit


def rewrite(pattern, new):
    def edit(text):
        needs(re.search(pattern, text, re.M | re.S), pattern)
        return re.sub(pattern, new, text, flags=re.M | re.S)
    return edit


START = '[Codex](#codex)'
VERIFY = 'install_skill.py --verify --client codex'
VERIFY_BLOCK = f'```bash\npython3 scripts/{VERIFY}\n```'
TO_REPLACE = r'For Cursor or\s+Gemini CLI, replace `codex` with `cursor` or `gemini`:'
MOVED = r'\[([^\]]*)\]\((?:\.?/)?docs/%s\.md[^)]*\)'
PLUGIN_NAME = 'ros2-engineering@ros2-engineering-skills'


@pytest.mark.parametrize('check,name,edit', [
    (test_the_claude_code_link_leads_to_the_plugin, 'README.md', swap('claude plugin list', 'claude plugin lst')),
    (test_the_names_a_visitor_types_are_right, 'README.md', swap('`/ros2-engineering:', '`/ros2-engineer:')),
    (test_the_names_a_visitor_types_are_right, 'README.md', swap('`$ros2-engineering-skills`', '`$ros2-skills`')),
    (test_the_names_a_visitor_types_are_right, 'README.md', swap('`/skills list`', '`/skill list`')),
    (test_the_plugin_is_updated_after_its_marketplace, 'README.md', swap(f'update {PLUGIN_NAME}', 'update ros2')),
    (test_the_plugin_is_updated_after_its_marketplace, 'README.md', lambda text: re.sub(
        r'(claude plugin marketplace update .*\n)(claude plugin update .*\n)', r'\2\1', text)),
    (test_the_check_for_pyyaml_imports_pyyaml, 'README.md', swap('"import yaml"', '"import pyyaml"')),
    (test_the_check_for_pyyaml_imports_pyyaml, 'README.md', swap('python3 -c "import yaml"\n```', '```\n<!-- -->')),
    (test_the_settings_of_the_hooks_reach_them_and_do_what_the_readme_says, 'README.md', swap('export ', '')),
    (test_the_settings_of_the_hooks_reach_them_and_do_what_the_readme_says, 'README.md', swap('=Stop', '=stop-hook')),
    (test_the_settings_of_the_hooks_reach_them_and_do_what_the_readme_says, 'README.md', swap('=ask', '=yes')),
    (test_public_anchors_still_lead_to_their_part, 'README.md', swap('<a id="installation"></a>', '')),
    (test_public_anchors_still_lead_to_their_part, 'README.md', lambda text: swap(
        '## Safety', '## <a id="installation"></a>Safety')(swap('<a id="installation"></a>', '')(text))),
    (test_public_anchors_still_lead_to_their_part, 'README.md', swap('### Claude Code plugin', '### The plugin')),
    (test_public_anchors_still_lead_to_their_part, 'README.md', swap('## What is included', '## Contents')),
    *[(test_the_readme_leads_to_what_was_moved_out_of_it, 'README.md', rewrite(MOVED % page, new)) for page, new in (
        ('EXAMPLES', r'`\g<0>`'), ('EXAMPLES', r'!\g<0>'), ('EXAMPLES', r'<!-- \g<0> -->'), ('TOOLS', r'\1'),
        ('CLIENT_COMPATIBILITY', r'\1'), ('EXAMPLES', '\n\n```\n\\g<0>\n```\n\n'), ('EXAMPLES', 'docs/EXAMPLES.md'))],
    (test_the_tools_reference_describes_every_tool, 'docs/TOOLS.md', swap('### `measure_context.py`\n', '')),
    (test_the_tools_reference_describes_every_tool, 'docs/TOOLS.md', swap(
        '### `measure_context.py`\n', '<!--\n### `measure_context.py`\n-->\n')),
    (test_the_tools_reference_describes_every_tool, 'docs/TOOLS.md', swap(
        '### `measure_context.py`\n', '```\n### `measure_context.py`\n```\n')),
    (test_the_tools_reference_describes_every_tool, 'docs/TOOLS.md', swap(
        '### `measure_context.py`\n', '### `measure_context.py`\n\n### `measure_context.py`\n\nTwice.\n')),
    (test_the_tools_reference_describes_every_tool, 'docs/TOOLS.md', swap(
        '### `measure_context.py`\n', '### `measure_context.py`\n\n```\nCounts.\n```\n\n## Sizes\n')),
])
def test_a_wrong_edit_is_found(check, name, edit, monkeypatch):
    edited(monkeypatch, name, edit)
    with pytest.raises((AssertionError, KeyError)):
        check(monkeypatch) if 'settings' in check.__name__ else check()


@pytest.mark.parametrize('edit', [
    swap(VERIFY, VERIFY.replace('codex', 'cursor')), swap(VERIFY, VERIFY.replace('codex', 'gemini')),
    swap(VERIFY, VERIFY.replace('codex', 'copilot')), swap(VERIFY, 'install_skill.py --verify'),
    swap(VERIFY, 'install_skill.py --client codex'), swap(VERIFY_BLOCK, f'<!--\n{VERIFY_BLOCK}\n-->'),
    lambda text: swap('## Safety\n', f'## Safety\n\n{VERIFY_BLOCK}\n')(swap(VERIFY_BLOCK, '')(text)),
    rewrite(TO_REPLACE, 'For Codex or Gemini CLI, replace `cursor` with `codex` or `gemini`:'),
    rewrite(TO_REPLACE, 'For Cursor or Gemini CLI, replace `cursor` with `codex` or `gemini`:'),
])
def test_an_example_that_does_not_fit_its_explanation_is_found(edit, monkeypatch):
    edited(monkeypatch, 'README.md', edit)
    with pytest.raises(AssertionError):
        verify_command()


@pytest.mark.parametrize('edit,example', [
    (swap(VERIFY, 'install_skill.py  --client codex  --verify'), 'codex'),
    (rewrite(TO_REPLACE, r'This one is for Codex. \g<0>'), 'codex'),
    (rewrite(TO_REPLACE, 'For Cursor or Gemini CLI, change `codex` to `cursor` or `gemini`:'), 'codex'),
    (rewrite(TO_REPLACE, 'With Cursor and Gemini CLI: use `cursor` or `gemini`\ninstead of `codex`.'), 'codex'),
    (lambda text: rewrite(r'### Verify and update\n.*?(?=^## )', '')(rewrite(TO_REPLACE, r'\g<0>')(text))
     + '\n## Verify and update\n' + sections(text)['verify-and-update'], 'codex'),
    (lambda text: rewrite(TO_REPLACE, 'For Codex or Gemini CLI, replace `cursor` with `codex` or `gemini`:')(
        swap(VERIFY, VERIFY.replace('codex', 'cursor'))(text)), 'cursor'),
])
def test_another_example_or_wording_is_accepted(edit, example, monkeypatch):
    edited(monkeypatch, 'README.md', edit)
    argv, found = verify_command()
    assert found == example and example in argv


@pytest.mark.parametrize('edit', [
    swap(START, f'[Codex](#cursor) · {START}'), swap(START, f'{START} · [Codex](#cursor)'),
    swap(START, f'{START} · [**Codex**](#cursor)'), swap(START, f'{START} · <a href="#cursor">Codex</a>'),
    swap(START, '[Codex](#cursor)'), swap(START, 'Codex'), swap(START, f'<!-- {START} -->'),
])
def test_a_wrong_link_at_the_top_is_found(edit, monkeypatch):
    edited(monkeypatch, 'README.md', edit)
    with pytest.raises(AssertionError):
        assert commands(section('Codex')) == [['python3', 'scripts/install_skill.py', '--client', 'codex']]


@pytest.mark.parametrize('check,name,edit', [
    (test_the_names_a_visitor_types_are_right, 'README.md', swap('## Safety\n', f'## Safety\n\n{START}\n')),
    (test_the_names_a_visitor_types_are_right, 'README.md', swap(START, '[**Codex**](#codex)')),
    (test_public_anchors_still_lead_to_their_part, 'README.md', swap('</a>Quick start', '</a>Install')),
    *[(test_the_readme_leads_to_what_was_moved_out_of_it, 'README.md', rewrite(MOVED % 'EXAMPLES', new)) for new in (
        '[others](docs/EXAMPLES.md "More")', "[others](docs/EXAMPLES.md 'More')", '[**all**](docs/EXAMPLES.md#one)',
        '[others](/docs/EXAMPLES.md)', '[others](./docs/EXAMPLES%2Emd)')],
    (test_the_plugin_is_updated_after_its_marketplace, 'README.md', lambda text: rewrite(
        r'### Claude Code plugin\n.*?(?=^##)', '')(text).replace(
            '## Try it\n', re.search(r'(?ms)^### Claude Code plugin\n.*?(?=^##)', text).group() + '## Try it\n')),
    *[(test_the_tools_reference_describes_every_tool, 'docs/TOOLS.md', swap('Counts the selected', new)) for new in (
        '**Counts** the selected', '[Counts](CONTEXT_BUDGET.md) the selected', '- Counts the selected',
        '`Counts` the selected', '<!-- note -->\nCounts the selected')],
])
def test_a_harmless_edit_passes(check, name, edit, monkeypatch):
    edited(monkeypatch, name, edit)
    check()


@pytest.fixture
def repository(tmp_path):
    """A small repository, with a file beside it that no link may reach."""
    root = tmp_path / 'repo'
    (root / 'docs').mkdir(parents=True)
    (root / 'README.md').write_text('# Top\n', encoding='utf-8')
    (root / 'docs/EXAMPLES.md').write_text('# Examples\n\n## One\n', encoding='utf-8')
    (root / 'docs/a b.md').write_text('text\n', encoding='utf-8')
    (tmp_path / 'outside.md').write_text('# Outside\n', encoding='utf-8')
    return root


@pytest.mark.parametrize('name,target', [
    ('README.md', 'docs/EXAMPLES.md'), ('README.md', '/docs/EXAMPLES.md'), ('README.md', '/docs/EXAMPLES.md#one'),
    ('README.md', '#top'), ('README.md', 'docs/a%20b.md'), ('README.md', 'docs/'),
    ('README.md', 'HTTPS://example.com/x'),
    ('docs/EXAMPLES.md', '../README.md#top'), ('docs/EXAMPLES.md', '/README.md'), ('docs/EXAMPLES.md', 'a%20b.md'),
    ('docs/EXAMPLES.md', '../docs/./EXAMPLES.md#one'),
])
def test_a_link_inside_the_repository_is_accepted(name, target, repository):
    assert broken_addresses(name, f'{read(name, repository)}\n[x]({target})\n', repository) == []


@pytest.mark.parametrize('name,target', [
    ('README.md', 'docs/MISSING.md'), ('README.md', '/tmp'), ('README.md', '/docs/EXAMPLES.md#two'),
    ('README.md', '#two'), ('README.md', '../outside.md'), ('README.md', '../repo/README.md'),
    ('README.md', '%2e%2e/outside.md'),
    ('README.md', '..%2Foutside.md'), ('README.md', '/../outside.md'), ('docs/EXAMPLES.md', '../../outside.md'),
    ('docs/EXAMPLES.md', 'README.md'), ('README.md', 'ABSOLUTE'), ('README.md', ''),
    *[('README.md', f'docs/MISSING.md {title}') for title in ('"More"', "'More'")],
])
def test_a_link_that_leaves_the_repository_or_leads_nowhere_is_found(name, target, repository):
    target = target.replace('ABSOLUTE', (repository.parent / 'outside.md').as_posix())
    assert broken_addresses(name, f'{read(name, repository)}\n[x]({target})\n', repository) == [target.split(' ')[0]]


def test_a_link_through_a_symbolic_link_must_stay_in_the_repository(repository):
    try:
        (repository / 'out.md').symlink_to(repository.parent / 'outside.md')
        (repository / 'in.md').symlink_to(repository / 'README.md')
    except OSError:
        pytest.skip('this system does not allow symbolic links')
    assert broken_addresses('README.md', '[x](out.md) [y](in.md)', repository) == ['out.md']


@pytest.mark.parametrize('text,targets', [
    ('[![Test](https://example.com/badge.svg)](docs/MISSING.md)', ['docs/MISSING.md']),
    ('[![Test](missing.svg)](README.md)', ['missing.svg']),
    ('<a href="missing.md"><img src="missing.svg" alt="x"></a>', ['missing.md', 'missing.svg']),
    ('<picture><source srcset="wide.svg"><img src="README.md" alt="x"></picture>', ['wide.svg']),
    ('<!-- [x](missing.md) --> `[x](missing.md)`', []),
])
def test_the_target_of_a_badge_is_checked_and_not_only_its_picture(text, targets, repository):
    assert sorted(broken_addresses('README.md', text, repository)) == sorted(targets)


@pytest.mark.parametrize('text,missing', [
    ('![ ](a.svg)', 1), ('![](a.svg)', 1), ('[![\t](a.svg)](b)', 1), ('<img src="a.svg">', 1),
    ('<img src="a.svg" alt=" ">', 1), ('![Logo](a.svg) <img src="a.svg" alt="Logo">', 0),
    ('<picture><source srcset="b.svg"><img src="a.svg" alt="x"></picture>', 0),
    ('<!-- ![](a.svg) --> `![](a.svg)`', 0),
])
def test_a_picture_without_words_is_found(text, missing):
    assert len(without_alternative(text)) == missing


HELP = """usage: x [-h]

options:
  -h, --help            show this help message and exit
  -n N, --number N      a number, not --hidden
  --level {a,b}         a level
  --all                 no value
  --file PATH [PATH ...]
                        one or more files
"""


@pytest.fixture
def started(monkeypatch):
    """What would have been started. Nothing is."""
    calls = []

    def note(argv, **options):
        calls.append((argv, options))
        return subprocess.CompletedProcess(argv, 0, HELP, '')
    monkeypatch.setattr(subprocess, 'run', note)
    return calls


CHECKER = 'scripts/qos_checker.py'


@pytest.mark.parametrize('line', [
    'scripts/skill_stop_hook.py --help', 'scripts/skill_workspace_hook.py --help', 'scripts/claude_hook.py --help',
    'scripts/launch_supervisor.py --help', 'scripts/missing.py --help', 'scripts/missing.py',
    './scripts/qos_checker.py -n 1', 'scripts/../scripts/qos_checker.py -n 1', '../scripts/qos_checker.py',
    '/usr/lib/scripts/x.py --help', f'{ROOT.as_posix()}/{CHECKER} --help', 'scripts/sub/x.py --help',
    'examples/qos_roundtrip.py --help', '-B scripts/x.py',
])
def test_a_script_that_was_not_reviewed_is_refused_and_not_started(line, started, tmp_path):
    with pytest.raises(AssertionError):
        check_command(['python3', *line.split()], tmp_path, {})
    assert not started


@pytest.mark.parametrize('line', [
    'env python3 scripts/skill_stop_hook.py --help', 'timeout 5 python3 -B scripts/skill_stop_hook.py --help',
    'python3 -m runpy scripts/skill_stop_hook.py', '/usr/bin/python3 scripts/skill_stop_hook.py --help',
])
def test_a_script_behind_another_command_is_refused(line, started, tmp_path):
    with pytest.raises(AssertionError):
        check_command(line.split(), tmp_path, {})
    assert not started


@pytest.mark.parametrize('line', [
    'ros2 topic pub /cmd_vel geometry_msgs/msg/Twist "{}"', 'ros2 launch my_robot bringup.launch.py', 'git clone x',
    'claude plugin list', 'python3 -c "import yaml"', 'python3 -m pip install -r requirements.txt',
])
def test_other_commands_are_never_started(line, started, tmp_path):
    for argv in commands(f'```bash\n{line}\n```\n'):
        check_command(argv, tmp_path, {})
    assert not started


@pytest.mark.parametrize('line,fits', [
    ('--number 3 --level=a', True), ('-n -3', True), ('--number -0.5 path -', True), ('-h', True),
    ('--all --level a', True), ('--all evals/benchmark_suite.json /path/to/x ~/ros2_ws path/to/x', True),
    ('--file a.py b.py --all', True), ('--file', False), ('--file --all', False), ('--file=', False),
    ('--number', False), ('--number --all', False), ('--number=', False), ('--level c', False), ('--level=c', False),
    ('--number evals/typo.json', False), ('--number=evals/typo.json', False), ('evals/../../outside.json', False),
    ('-- --anything', True), ('--colour red', False), ('--level=a --colour=red', False), ('-x', False),
    ('--hidden', False), ('--numbe 3', False),
])
def test_only_the_options_of_the_script_are_accepted(line, fits, started, tmp_path):
    argv = ['NAME=value', 'python3', CHECKER, *line.split()]
    if fits:
        check_command(argv, tmp_path, {})
    else:
        with pytest.raises(AssertionError, match='has no|needs a value|no such file'):
            check_command(argv, tmp_path, {})
    # The arguments of the document are never passed on.
    assert {tuple(call) for call, _options in started} <= {
        (sys.executable, '-B', str((ROOT / CHECKER).resolve()), '--help')}


def test_a_script_is_started_away_from_the_user(started, tmp_path, monkeypatch):
    for name in ('PYTHONPATH', 'PYTHONSTARTUP', 'ROS_DOMAIN_ID', 'CLAUDE_CONFIG_DIR', 'XDG_CACHE_HOME',
                 'SKILL_WORKSPACE'):
        monkeypatch.setenv(name, 'of-the-user')
    check_command(['python3', CHECKER, '--number', '3'], tmp_path, {})
    (_argv, options), = started
    assert options['env']['HOME'] == options['env']['USERPROFILE'] == str(options['cwd']) == str(tmp_path)
    assert 'of-the-user' not in options['env'].values() and options['env']['PYTHONNOUSERSITE'] == '1'
    assert options['stdin'] is subprocess.DEVNULL and options['timeout'] and not options.get('shell')


@pytest.mark.parametrize('link', [CHECKER, 'scripts'])
def test_a_script_behind_a_symbolic_link_is_refused(link, started, tmp_path, monkeypatch):
    outside, root = tmp_path / 'outside', tmp_path / 'repo'
    for folder in (outside, (root / link).parent):
        folder.mkdir(parents=True)
    (outside / 'qos_checker.py').write_text('', encoding='utf-8')
    try:
        (root / link).symlink_to(outside if link == 'scripts' else outside / 'qos_checker.py')
    except OSError:
        pytest.skip('this system does not allow symbolic links')
    monkeypatch.setitem(globals(), 'ROOT', root)
    with pytest.raises(AssertionError, match='no such script|outside this repository'):
        check_command(['python3', CHECKER, '--help'], tmp_path, {})
    assert not started
