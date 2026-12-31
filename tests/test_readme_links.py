"""A visitor who follows the README ends up with a working installation.

The links and pictures of the README and of docs/ lead somewhere, each client is sent to
its own instructions, and those instructions install the skill where that client looks for
it. Only what a reader sees counts (tests/doc_markdown.py). The wording, order and length
of the text are free.

Commands are read from the documents as text. No text of a document is given to a shell or
run. Scripts of this repository are started only with arguments that are written in this
file, by this Python in an empty home directory (isolated()). The arguments in a document
are read by the parser of the script they are for (parser_of()), which stops before the
script does anything with them.

No other script is started, and no other command: not the hooks that start their check
without looking at their arguments, and nothing for ROS 2.
"""
import argparse
import contextlib
import importlib
import io
import json
import os
import posixpath
import re
import site
import subprocess
import sys
import warnings
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

import pytest
import yaml

from scripts import claude_hook, create_package, skill_workspace_hook
from tests.doc_markdown import (POWERSHELL, SHELL, blocks, commands, expand, fences, inline_code, leaves, linked_files,
                                links, needs, paragraphs, parts, pictures, prose, read, sections, source_versions,
                                steps, unread_links, visible)
from tests.test_readme_figure import write_workspace

ROOT = Path(__file__).resolve().parents[1]
SKILL = 'ros2-engineering-skills'
GUIDE = 'docs/CLIENT_COMPATIBILITY.md'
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
    broken = unread_links(text)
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


def test_a_link_that_names_a_section_leads_to_it():
    readme = read('README.md')
    for label, target in links(readme):
        path, _, anchor = target.partition('#')
        if anchor and not re.match(r'[a-z]+:', path):
            # Other words than the name of a section say nothing here: "Windows notes" is the section Windows.
            words = '-'.join(word for word in re.findall(r'\w+', label.lower()) if word != 'notes')
            found = sections(read(path) if path else readme)
            assert found.get(words, found[anchor]) == found[anchor], f'{label}: leads to {target}'
    assert f'{GUIDE}#windows' in [target for _label, target in links(readme)]


def test_the_release_notes_are_those_of_the_version_that_the_readme_names():
    version = json.loads(read('.claude-plugin/plugin.json'))['version']
    changelog = read('CHANGELOG.md')
    newest, notes = next(part for part in parts(changelog, 2) if re.match(r'\d', part[0] or ''))
    assert re.fullmatch(rf'{re.escape(version)} - \d{{4}}-\d\d-\d\d', newest), (version, newest)
    named = [words for words in paragraphs(read('README.md')) if source_versions(words)]
    assert [source_versions(words) for words in named] == [[version]], named
    anchor = next(name for name, body in sections(changelog).items() if body == notes)
    assert [target for _label, target in links(named[0]) if target.startswith('CHANGELOG.md')] == [
        f'CHANGELOG.md#{anchor}']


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


def read_by(parser, words, where):
    """The options that an argument parser makes of the words. Its actions are plain, so nothing is opened or run.

    None after an option such as --help, which ends the program.
    """
    def refuse(message):
        raise AssertionError(f'{where}: {message}')

    class Ended(Exception):
        pass
    assert {action.type for action in parser._actions} <= {None, float, int, Path}, where
    assert {type(action).__module__ for action in parser._actions} == {'argparse'}, where
    parser.allow_abbrev, parser.error, parser.exit = False, refuse, mock.Mock(side_effect=Ended)
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            options = parser.parse_args(words)
        except Ended:
            return None
    assert not [word for word in words if re.fullmatch(r'(--[\w-]+=)?', word)], f'{where}: needs a value'
    return options


# The commands of Claude Code that change the marketplace or the plugin, each with a letter for its place in the order.
MANAGE = {'marketplace add': 'A', 'install': 'I', 'marketplace update': 'M', 'update': 'U', 'uninstall': 'X'}


def managed(argv):
    """(letter, scope) of a command that changes the marketplace or the plugin and names it right, else None."""
    verb = ' '.join(argv[2:4] if argv[2:3] == ['marketplace'] else argv[2:3])
    if verb in ('details', 'list', 'marketplace list', 'validate'):
        return None
    assert verb in (*MANAGE, 'disable', 'enable'), f'{argv}: no such command'
    marketplace, plugin = (json.loads(read(f'.claude-plugin/{name}.json')) for name in ('marketplace', 'plugin'))
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('name', choices=[
        re.sub(r'.*github\.com/', '', plugin['repository']) if verb == 'marketplace add' else
        marketplace['name'] if verb == 'marketplace update' else f"{plugin['name']}@{marketplace['name']}"])
    if verb != 'marketplace update':
        parser.add_argument('--scope', '-s', choices=['user', 'project', 'local'], default='user')
    if verb == 'uninstall':
        parser.add_argument('--keep-data', action='store_true')
    options = read_by(parser, argv[2 + len(verb.split()):], argv)
    return (MANAGE[verb], getattr(options, 'scope', None)) if verb in MANAGE else None


def test_the_plugin_is_named_right_and_managed_in_order():
    for name, needed in (('README.md', ('AI', 'MU')), (GUIDE, ('AI', 'MU', 'MXI'))):
        text = read(name)
        assert not [argv for argv in commands(text) if argv[0].startswith('/plugin')], 'typed in Claude Code, not here'
        found = [managed(argv) for argv in commands(text) if argv[:2] == ['claude', 'plugin']]
        found = [step for step in found if step]
        order = re.findall('AI|MU|MXI|.', ''.join(letter for letter, _scope in found))
        assert set(order) == set(needed), f'{name}: {order}'
        for (letter, scope), (_next, following) in zip(found, found[1:]):
            assert letter != 'X' or scope == following, f'{name}: removed from {scope}, installed for {following}'
        for code in inline_code(text):
            if re.match(r'(/|claude )plugin (marketplace )?\w+ .*\w[@/]', code):
                managed(['claude', *code.replace('claude ', '').lstrip('/').split()])


def test_the_check_for_pyyaml_imports_pyyaml():
    clone = sections(read('README.md'))['set-up-a-clone']
    check = 'python3 -c "import yaml"'
    assert ['python3', '-c', 'import yaml'] in commands(clone)
    assert check in inline_code(section('Claude Code'))
    for name in ('README.md', 'docs/CLIENT_COMPATIBILITY.md'):
        text = read(name)
        assert {argv[2] for argv in commands(text) if argv[:2] == ['python3', '-c']} == {'import yaml'}, name
        assert {code for code in inline_code(text) if code.startswith('python3 -c')} == {check}, name


def changed(step, powershell):
    """[(variable, value or None)] of a command that sets variables for Claude Code or removes them.

    A plain NAME=value stays in the shell: a program that is started later does not get it.
    """
    line, words = ' '.join(step.written), step.words
    if powershell and 'ROS2_SKILL' in line:
        found = re.fullmatch(r'''\$env:(\w+) ?= ?(["'])([^"']*)\2''', line, re.I)
        removed = re.fullmatch(r'Remove-Item Env:\\?(\w+)', line, re.I)
        assert found or removed, f'cannot be read: {line}'
        return [found.group(1, 3)] if found else [(removed.group(1), None)]
    if words[0] == 'unset':
        return [(name, None) for name in words[1:]]
    if not re.search(r'^export\b.*\bROS2_SKILL_|\bROS2_SKILL_\w* ?=', line):
        return []
    others = [index for index, word in enumerate(words) if not re.match(r'\w+=', word)] or [0]
    assert others == [0] and words[0] == 'export' or others[0] and words[others[0]] == 'claude', (
        f'not passed to Claude Code: {line}')
    return [tuple(word.split('=', 1)) for word in (words[:others[0]] or words[1:])]


def settings(text):
    """[(whether it is PowerShell, variable, value or None)] of the commands of the visible blocks."""
    return [(language in POWERSHELL, *change) for language, code in fences(text) if language in SHELL + POWERSHELL
            for step in steps(language, code) for change in changed(step, language in POWERSHELL)]


def effect(variable, value):
    """What the hooks make of a value: the events that it turns off, or the mode. What they ignore is an error."""
    events = {event.lower(): event for event in json.loads(read('hooks/hooks.json'))['hooks']}
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(variable, value)
        if variable == claude_hook.DISABLE_ENV:
            names = {name.strip().lower() for name in value.split(',')} - {''}
            assert names and names <= {'all', *events}, f'{value}: the hooks ignore a name'
            off = {event for event in events.values() if claude_hook.hooks_disabled(event)}
            assert off == (set(events.values()) if 'all' in names else {events[name] for name in names}), value
            return off
        mode = {claude_hook.ACTUATION_ENV: claude_hook.actuation_mode,
                claude_hook.WORKSPACE_ENV: claude_hook.workspace_mode}.get(variable, lambda: value)()
        assert mode == value.strip().lower() or variable not in (
            claude_hook.ACTUATION_ENV, claude_hook.WORKSPACE_ENV), f'{value}: the hooks take it for {mode}'
        return mode


def test_the_settings_of_the_hooks_reach_them_and_do_what_the_readme_says():
    readme = read('README.md')
    found = [settings(f'```bash\n{code}```\n') for language, code in fences(readme) if language == 'bash']
    # Two separate choices: somebody who copies one block gets one of them.
    assert all(len(block) < 2 for block in found)
    assert {variable: effect(variable, value) for block in found for _shell, variable, value in block} == {
        'ROS2_SKILL_ACTUATION': 'ask', 'ROS2_SKILL_DISABLE_HOOKS': {'Stop'}}
    for label in ['Claude Code', *LABELS.values(), 'Standalone CLI']:
        assert not settings(section(label)), f'{label}: a setting is not a step of the installation'

    known = {value for hook in (claude_hook, skill_workspace_hook) for key, value in vars(hook).items()
             if key.endswith('_ENV')}
    for name in DOCUMENTS:
        text = read(name)
        shown = '\n'.join(inline_code(text) + [code for _language, code in fences(text)])
        assert set(re.findall(r'\bROS2_SKILL_\w+', shown)) <= known, name
        written = re.findall(r'''\b(ROS2_SKILL_\w+) ?= ?("[^"]*"|'[^']*'|[^\s"'`]+)''', shown)
        for variable, value in written + [(variable, value) for _shell, variable, value in settings(text) if value]:
            effect(variable, value.strip('"\''))


def test_a_setting_is_removed_where_it_was_set():
    for name in DOCUMENTS:
        for part in leaves(read(name)):
            found = settings(part) + [(False, code.split()[1], None) for code in inline_code(part)
                                      if re.fullmatch(r'unset ROS2_SKILL_\w+', code)]
            assert ({(shell, variable) for shell, variable, value in found if value is None}
                    <= {(shell, variable) for shell, variable, value in found if value is not None}), (name, found)


# Commands that prepare something for the next one: a clone, an installation or its check, or the settings of the hooks.
PREPARES = re.compile(r'\bgit (\S+ )*clone\b|\bclaude plugin (marketplace )?(add|install|uninstall|update)\b'
                      r'|\binstall_skill\.py\b|\bpip3? install\b|-m venv\b|(?<![${])\bROS2_SKILL_\w+')
# Words that start something else than a plain command, so that the ones behind them may not run.
STARTS = re.compile(r'[({!\[].*|case|do|else|eval|exec|exit|false|for|function|if|return|test|then|trap|until|while')
# Blocks in these languages are no commands. One in another language that is not read may not prepare anything.
DATA = ('diff', 'json', 'python', 'text', 'toml', 'yaml')


def unfit_steps(text):
    """The commands that a reader cannot copy: they do not all run in their order, or do not find the home directory."""
    found = []
    for language, code in fences(text):
        powershell = language in POWERSHELL
        block = steps(language, code) if language in SHELL + POWERSHELL else []
        if language not in (*SHELL, *POWERSHELL, *DATA) and PREPARES.search(code):
            found.append(f'{language}: these commands are not read')
        prepares = [step for step in block if PREPARES.search(' '.join(step.words))]
        if prepares:
            found += [step.written for step in block if step.after not in ('', '&&', ';')
                      or step.after == '&&' and step is block[-1] or STARTS.fullmatch(step.words[0])]
            found += [step.written for step in prepares if step.words[0] in ('echo', 'printf')]
            names = []
            for step in block:
                names += [variable for variable, _value in changed(step, powershell)]
                found += sorted({name for name in names if names.count(name) > 1})
                if 'claude' in step.words and 'plugin' not in step.words:  # this session got what was set before it
                    names = []
        for step in block:
            # The installer follows ~ itself: test_the_installer_does_what_its_options_say.
            tilde = '' if 'scripts/install_skill.py' in step.words else r'~(?=[/\\]|$)|'
            unread = re.compile(rf'(?:--?[\w-]+=|\w+=)?(?:{tilde}\$\{{?HOME\b)')
            for written in step.written:
                got = expand(written, '/home/a user', powershell)  # a space in it divides a word that is not quoted
                found += [written] if len(got) > 1 or unread.match(got[0]) else []
    return found


@pytest.mark.parametrize('name', DOCUMENTS)
def test_the_commands_of_a_block_can_be_copied(name):
    assert not unfit_steps(read(name))


def requirement(text):
    """(name, conditions) of a package such as 'PyYAML>=6,<7'. Spaces and the order of the conditions are free."""
    name, conditions = re.fullmatch(r'\s*([\w.-]+)(.*)', text).groups()
    return name.lower(), frozenset(re.sub(r'\s', '', conditions).split(','))


def test_the_virtual_environment_is_the_one_that_is_used_and_gets_the_requirements():
    needed = [requirement(line) for line in read('requirements.txt').splitlines() if re.match(r'\w', line)]
    made = []
    for name in ('README.md', GUIDE):
        text = read(name)
        found = [(language, code) for language, code in fences(text) if language in SHELL + POWERSHELL]
        for language, code in found + [('bash', code) for code in inline_code(text) if ' -m pip install ' in code]:
            powershell, state, folder = language in POWERSHELL, [], None
            for step in steps(language, code):
                words, last = step.words, expand(step.written[-1], '/home/a user', powershell)[0]
                if [word for word in words[1:-1] if word not in ('-3', '--clear', '--upgrade-deps')] == ['-m', 'venv']:
                    state, folder = ['made'], last
                elif re.search(r'activate(\.ps1)?$', last, re.I):
                    end = '\\Scripts\\Activate.ps1' if powershell else '/bin/activate'
                    assert state == ['made'] and last == folder + end, f'{name}: {last} is not in {folder}'
                    assert words[:-1] in ([], ['.']) if powershell else words[:-1] in (['source'], ['.']), words
                    # PowerShell only shows a path that starts with a variable or a quotation mark, without & or a dot.
                    assert words[:-1] or step.written[-1][0] not in '$"\'' or f'& {step.written[-1]}' in code, words
                    state.append('active')
                elif 'install' in words and 'pip' in words:
                    assert not re.search(r'[<>]', re.sub(r"""'[^']*'|"[^"]*\"""", '', ' '.join(step.written))), words
                    # Another Python, such as that of `py -3` or `sudo`, does not fill the environment that is active.
                    assert 'active' not in state or re.fullmatch(
                        r'python|pip' if powershell else '(python|pip)3?', words[0]), words
                    packages = [word for word in words[words.index('install') + 1:]
                                if word not in ('-U', '--upgrade', '-q', '--quiet')]
                    assert packages == ['-r', 'requirements.txt'] or [*map(requirement, packages)] == needed, words
                    state.append('filled')
            if 'made' in state:
                assert state == ['made', 'active', 'filled'], (name, state)
                made.append(powershell)
    assert set(made) == {False, True}, 'one for Bash and one for PowerShell'


def test_the_clone_is_the_directory_the_other_commands_start_in():
    for text in (sections(read('README.md'))['set-up-a-clone'], read(GUIDE)):
        found = commands(text)
        assert [found[index:index + 2] for index, argv in enumerate(found) if argv[:2] == ['git', 'clone']] == [
            [['git', 'clone', f'https://github.com/dbwls99706/{SKILL}.git'], ['cd', SKILL]]]
    for label in [*LABELS.values(), 'Standalone CLI']:
        # Somebody who follows the link at the top sees no other section: this one says where to start.
        before = [target for text, target in links(blocks(section(label))[0][0]) if text.strip()]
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
    home = tmp_path / 'a user'
    (_before, language, code), = blocks(section('Standalone CLI'))
    step, = steps(language, code)
    assert step.words[:-1] == ['python3', 'scripts/workspace_checks.py']
    (workspace,), check = expand(step.written[-1], str(home)), step.words[:-1]
    assert re.fullmatch(re.escape(str(home)) + r'/\w+', workspace), f'{step.written[-1]}: not in the home directory'
    write_workspace(home / 'ros2_ws')
    result = run([*check, str(home / 'ros2_ws')], home)
    assert result.returncode == 1 and "executable 'mapper_node'" in result.stdout, result.stdout + result.stderr
    # What the script gets from "~/ros2_ws" in quotation marks: it does not look for the home directory itself.
    assert run([*check, '~/ros2_ws'], home).returncode == 2


# The scripts whose options are read here: each was read, and its main() makes a parser and calls parse_args()
# before it does anything else. A script does not come here because a document names it. The two hook scripts
# skill_stop_hook.py and skill_workspace_hook.py have no options and start their check whatever they are given.
SHOW_HELP = {'create_package.py', 'eval_runner.py', 'install_skill.py', 'launch_validator.py', 'qos_audit.py',
             'qos_checker.py', 'rosbag2_qos_checker.py', 'skill_validate_hook.py', 'validate_skill.py',
             'verify_eval_capture.py', 'workspace_checks.py'}

# What a script refuses after its parser took the options, and arguments that show it.
REFUSED = [
    ('install_skill.py', lambda given: given.target and given.project, '--target a --project b'),
    ('install_skill.py', lambda given: given.discard_local_changes and not given.force, '--discard-local-changes'),
    ('install_skill.py', lambda given: given.verify and given.force, '--verify --force'),
    ('install_skill.py', lambda given: given.verify and given.dry_run, '--verify --dry-run'),
    ('create_package.py', lambda given: create_package._option_problem(
        given.type, given.component, given.lifecycle, given.robots, given.sros2), 'a_b --type python --component'),
    ('qos_checker.py', lambda given: given.preset and (given.pub or given.sub), '--preset sensor --sub reliable'),
    ('qos_checker.py', lambda given: not given.preset and not (given.pub and given.sub), '--pub reliable'),
    ('rosbag2_qos_checker.py', lambda given: given.strict and not given.sub, 'metadata.yaml --strict'),
    ('eval_runner.py', lambda given: (given.history_dir or given.no_history) and not given.parity, '--no-history'),
]
# The options that name something to read. The path of a reader is absolute, or starts with ~, $ or path/to/.
INPUTS = ('file', 'manifest', 'metadata', 'path', 'root', 'suite')


def parser_of(script):
    """The parser of a script, taken from its main() at the call of parse_args(). Nothing after that call runs."""
    assert script.name in SHOW_HELP, f'{script.name}: its options cannot be checked, see SHOW_HELP'
    module, found = importlib.import_module(f'scripts.{script.stem}'), []

    class Reached(BaseException):
        pass

    def stop(parser, *_arguments):
        found.append(parser)
        raise Reached
    with warnings.catch_warnings(), mock.patch.object(argparse.ArgumentParser, 'parse_args', stop):
        with pytest.raises(Reached):
            module.main()
    return found[0]


def check_command(argv):
    """(name, options) of a command that starts a script of this repository, as that script reads its arguments.

    An argument that the script would refuse is an error, and so is a path into this repository
    that leads to no file or directory of it. Other commands are left alone, and give None.
    """
    while argv and re.match(r'\w+=', argv[0]):
        argv = argv[1:]
    if argv[:2] == ['py', '-3']:  # the launcher on Windows
        argv = ['py', *argv[2:]]
    starts = [index for index, word in enumerate(argv) if re.fullmatch(r'(?:.*/)?(?:python[\d.]*|py)', word)]
    if 0 not in starts or argv[1:2] in ([], ['-c'], ['-m']):
        hidden = argv if starts else argv[:1]
        assert not [word for word in hidden if re.search(r'scripts/.*\.py', word)], f'{argv}: cannot be checked'
        return None
    if re.fullmatch(r'(examples|tests)/\w+\.py', argv[1]):
        assert (ROOT / argv[1]).is_file() and argv[2:] in ([], ['']), f'{argv}: not in scripts/, cannot be checked'
        return None
    script = bundled(argv[1])
    if not argv[2:] and script.name not in SHOW_HELP:
        return None
    output = next((index for index, word in enumerate(argv) if re.match(r'\d?>', word)), len(argv))
    options = read_by(parser_of(script), argv[2:output], argv)
    if options is None:
        return None
    for name, refuses, _example in REFUSED:
        assert name != script.name or not refuses(options), f'{argv}: the script refuses these options together'
    for name in INPUTS:
        given = getattr(options, name, None) or []
        for path in [str(path) for path in (given if isinstance(given, list) else [given])]:
            if (name == 'suite' or re.search(r'[/\\]', path)) and not re.match(r'[/\\~$]|path[/\\]to[/\\]|\w:', path):
                file = (ROOT / path).resolve()
                assert file.is_relative_to(ROOT.resolve()) and file.exists(), f'{path}: no such file'
    return script.name, options


def test_documented_commands_use_scripts_and_options_that_exist():
    # The other documents also start tests, and scripts that are not in SHOW_HELP: those are left alone there.
    pages = ('README.md', 'docs/TOOLS.md', GUIDE, 'docs/SKILL_CONTRACT.md')
    others = {f'scripts/{path.name}' for path in (ROOT / 'scripts').glob('*.py') if path.name not in SHOW_HELP}
    used = [check_command(argv) for name in DOCUMENTS for argv in commands(read(name))
            if name in pages or {word for word in argv if word.startswith('scripts/')} - others]
    assert {'install_skill.py', 'workspace_checks.py'} <= {found[0] for found in used if found}


@pytest.mark.parametrize('name,_refuses,line', REFUSED)
def test_the_script_itself_refuses_what_is_refused_here(name, _refuses, line, tmp_path):
    with pytest.raises(AssertionError, match='refuses these options together'):
        check_command(['python3', f'scripts/{name}', *line.split()])
    result = start(bundled(f'scripts/{name}'), line.split(), tmp_path, tmp_path)
    assert result.returncode == (1 if line == '--pub reliable' else 2), result.stdout + result.stderr
    assert 'usage: ' in result.stdout + result.stderr and not list(tmp_path.iterdir())


def action(options):
    """What the installer does with these options."""
    return ('verify' if options.verify else 'preview' if options.dry_run else
            'discard' if options.discard_local_changes else 'update' if options.force else 'install')


# How the words before a command say what it is for.
PURPOSE = {'preview': r'\bwithout (?:writ|install|chang)|\bpreview|\bdry[- ]run\b',
           'verify': r'\bto (?:check|verify)\b', 'install': r'\binstall\b',
           'update': r'\b(?:to|for an?) (?:update|upgrade)\b|\breplace the\b',
           'discard': r'\b(?:lost|los(?:e|es|ing)|discard\w*|delet\w+|eras\w+|overrid\w+|overwrit\w+)\b'}


def installer_blocks(text):
    """[(the purposes that the words before it name, options)] of the commands that start the installer."""
    found = []
    for before, language, code in blocks(text):
        words = prose((paragraphs(before) or [''])[-1])
        purposes = {name for name, pattern in PURPOSE.items() if re.search(pattern, words, re.I)}
        if language in SHELL + POWERSHELL:
            used = [check_command(step.words) for step in steps(language, code)]
            found += [(purposes, use[1]) for use in used if use and use[0] == 'install_skill.py']
    return found


def test_a_command_of_the_installer_does_what_the_words_before_it_say():
    # Where the words name no purpose, only a check of the copy that is there can stand. The README also
    # says no more than "run" before the installation for a client: another test compares those commands.
    for name, needed, silent in (('README.md', {'install', 'verify'}, {'install', 'verify'}),
                                 (GUIDE, {'preview', 'install', 'verify', 'update'}, {'verify'})):
        found = [(purposes, action(options)) for purposes, options in installer_blocks(read(name))]
        assert needed <= {does for _purposes, does in found}, name
        for purposes, does in found:
            assert does in (purposes if does == 'discard' else purposes - {'discard'} or silent), (name, purposes, does)


def test_local_changes_are_not_discarded_without_a_word():
    """The first command with --force on a page stops at local changes, whatever the words around it say.

    A later sentence with the other option must speak of the loss. Whether what it says is true is not read.
    """
    option = '--discard-local-changes'
    for name in ('README.md', GUIDE, 'docs/TOOLS.md'):
        text = read(name)
        forced = [code for code in re.findall(r'`[^`\n]+`|^.*\.py .*$', visible(text), re.M) if '--force' in code]
        assert option not in ''.join(forced[:1]), f'{name}: {forced[0]}'
        for sentence in [part for words in paragraphs(text) for part in re.split(r'(?<=[.:!?])\s+', words)]:
            if option in sentence and not re.search(rf'\b(?:do not|never) (?:add|use)\b.*{option}', sentence, re.I):
                says = prose(sentence)
                assert re.search(PURPOSE['discard'], says, re.I), sentence
                assert not re.search(r'\b(?:to|for an?) (?:update|upgrade)\b', says, re.I), sentence


def test_the_commands_of_a_section_are_for_the_same_installation():
    # Without --project the installer takes the home directory, and reports or replaces another copy.
    for name in ('README.md', GUIDE):
        for part in leaves(read(name)):
            places = {(options.project, options.target, options.target or options.client)
                      for _purposes, options in installer_blocks(part)}
            assert len(places) < 2, (name, places)
    project = installer_blocks(sections(read(GUIDE))['project-installs'])
    assert project and all(options.project or options.target for _purposes, options in project)


def test_the_installer_does_what_its_options_say(tmp_path):
    def installer(*options):
        result = run(['python3', 'scripts/install_skill.py', *options], tmp_path)
        return result.returncode, json.loads(result.stdout)
    skill = tmp_path / 'x' / SKILL / 'SKILL.md'
    where = ['--target', f'~/x/{SKILL}']  # as from quotation marks: the installer follows ~ itself
    assert installer(*where, '--dry-run')[0] == 0 and not list(tmp_path.iterdir())
    assert installer(*where)[0] == 0 and skill.is_file()
    assert installer(*where, '--verify')[1]['status'] == 'clean'
    skill.write_text('mine', encoding='utf-8')
    assert installer(*where, '--force')[0] == 1 and skill.read_text(encoding='utf-8') == 'mine'
    assert installer(*where, '--force', '--discard-local-changes')[0] == 0
    assert skill.read_text(encoding='utf-8') != 'mine'


def test_the_readme_leads_to_what_was_moved_out_of_it():
    # A link that leads nowhere is found by test_every_relative_link_and_picture_leads_somewhere.
    readme = read('README.md')
    assert 'docs/EXAMPLES.md' in linked_files(readme)
    # Links to single sections of these two do not show that there is a page for the rest.
    assert {'docs/TOOLS.md', 'docs/CLIENT_COMPATIBILITY.md'} <= linked_files(readme, whole=True)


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
NESTED = '[data](docs/bad_(x(y)).md)'
DRY_RUN = 'install_skill.py --client codex --dry-run'
_SCOPE = r'(?: --scope \w+)?'
REINSTALL = rf'(claude plugin uninstall){_SCOPE} (\S+){_SCOPE}(\nclaude plugin install){_SCOPE} (\S+){_SCOPE}$'
VENV = r'~/\.venvs/ros2-engineering-skills'
settings_of_the_hooks = test_the_settings_of_the_hooks_reach_them_and_do_what_the_readme_says
installation_of_a_section = test_the_commands_of_a_section_are_for_the_same_installation
virtual_environment = test_the_virtual_environment_is_the_one_that_is_used_and_gets_the_requirements


def add(block, language='bash'):
    return lambda text: f'{text}\n\n```{language}\n{block}\n```\n'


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
    *[(settings_of_the_hooks, 'README.md', edit) for edit in (
        swap('export ', ''), swap('=Stop', '=stop-hook'), swap('=ask', '=yes'), swap('=Stop', '=all'))],
    *[(settings_of_the_hooks, GUIDE, edit) for edit in (
        rewrite('(ACTUATION = "ask)', r'\1s'), rewrite('ACTUATION = "ask"', 'ACTUATION ='),
        rewrite(r'(\$env:ROS2_SKILL_ACTU)A', r'\1'), rewrite(r'(Env:ROS2_SKILL_ACTUATIO)N$', r'\1'),
        swap('`unset ROS2_SKILL_ACTUATION`', '`unset ROS2_SKILL_ACTUATIO`'))],
    (test_a_setting_is_removed_where_it_was_set, GUIDE, rewrite('(Env:ROS2_SKILL_)ACTUATION$', r'\1DISABLE_HOOKS')),
    (test_a_setting_is_removed_where_it_was_set, GUIDE, rewrite(r'^\$env:ROS2_SKILL_ACTUATION = "ask"$', 'claude')),
    *[(test_the_plugin_is_named_right_and_managed_in_order, GUIDE, edit) for edit in (
        rewrite(REINSTALL, r'\1 typo@other\3 \4'), rewrite(REINSTALL, r'\1 \2\3 ros2-engineering@ros2-engineering'),
        rewrite(REINSTALL, r'\1 --scope project \2\3 \4'), rewrite(REINSTALL, r'\1 \2\3 --scope=local \4'),
        rewrite(REINSTALL, r'\1 --force \2\3 \4'), rewrite(REINSTALL, r'\1 \2'),
        rewrite(r'^claude plugin market\S+ update \S+\n(?=\S+ \S+ uni)', ''),
        rewrite(r'^(claude plugin marketplace update .*\n)(claude plugin update .*\n)', r'\2\1'),
        rewrite(r'^(claude plugin marketplace update )', r'\1--scope user '), rewrite('^claude plugin update .*', ''),
        rewrite('^claude plugin install', '/plugin install'), rewrite('(`/plugin install ros2)-engineering@', r'\1@'),
        add('claude plugin disable typo@other'))],
    *[(virtual_environment, GUIDE, edit) for edit in (
        rewrite(rf'(-m venv ){VENV}', r'\1~/.venvs/typo'), rewrite(rf'(-m venv ){VENV}', r'\1"~/.venvs/ros2"'),
        rewrite(r'(-m venv \$HOME\\)\.venvs', r'\1envs'), rewrite('/bin/activate', '/Scripts/activate'),
        rewrite(r'Scripts\\Activate.ps1', r'bin\\Activate.ps1'), rewrite('^source (.*activate)$', r'\1'),
        rewrite(r'^& (.*Activate\.ps1)$', r'\1'), rewrite('^python -m pip', 'py -3 -m pip'),
        rewrite('^python3 -m pip', 'sudo python3 -m pip'), rewrite('^python3 -m pip', '/usr/bin/python3 -m pip'),
        *[rewrite(rf"{line} -m pip install '[^']*'", f'{line} -m pip install {package}') for line, package in (
            ('python3', "'PyYAML>=7,<6'"), ('python3', 'PyYAML>=6,<7'), ('python', 'PyYAML'),
            ('python', "'PyYML>=6,<7'"))])],
    *[(test_a_command_of_the_installer_does_what_the_words_before_it_say, GUIDE, swap(DRY_RUN, DRY_RUN.replace(
        '--dry-run', new))) for new in ('--force', '', '--verify')],
    *[(test_a_command_of_the_installer_does_what_the_words_before_it_say, GUIDE, rewrite('--verify --target', new))
      for new in ('--force --target', '--target', '--dry-run --target')],
    (test_a_command_of_the_installer_does_what_the_words_before_it_say, GUIDE, lambda text: re.sub(
        r'(install_skill\.py --client codex)( --dry-run)?$', lambda found: found.group(1) + (
            '' if found.group(2) else ' --dry-run'), text, flags=re.M)),
    (test_a_command_of_the_installer_does_what_the_words_before_it_say, GUIDE, swap(
        '/path/to/project --force', '/path/to/project --force --discard-local-changes')),
    (test_local_changes_are_not_discarded_without_a_word, 'README.md', swap(
        '`--force`.', '`--force --discard-local-changes`.')),
    (test_local_changes_are_not_discarded_without_a_word, 'README.md', swap(
        '`--force`.', '`--force --discard-local-changes`; no file of yours is lost.')),
    (test_local_changes_are_not_discarded_without_a_word, 'README.md', lambda text: text +
     '\nFor an update, use `--force --discard-local-changes`. Nothing is lost.\n'),
    *[(test_documented_commands_use_scripts_and_options_that_exist, page, swap(
        '--suite evals/', new)) for page, new in (
        ('docs/EVIDENCE_CAPTURE.md', '--suite evlas/'), ('docs/BENCHMARK_RUNBOOK.md', '--suit evals/'),
        ('docs/TOOLS.md', '--suite '))],
    *[(test_the_clone_is_the_directory_the_other_commands_start_in, GUIDE, edit) for edit in (
        rewrite(f'^cd {SKILL}$', 'cd ros2-skills'), rewrite(f'^cd {SKILL}\n', ''),
        rewrite(r'skills\.git$', 'skill.git'))],
    *[(installation_of_a_section, GUIDE, edit) for edit in (
        swap('--project /path/to/project --force', '--force'), swap(' --project /path/to/project', ''),
        swap('--client codex --project /path/to/project --force', '--client cursor --project /path/to/project --force'),
        swap(DRY_RUN, f'{DRY_RUN} --project /path/to/project'))],
    *[(test_the_clone_is_the_directory_the_other_commands_start_in, 'README.md', rewrite(
        r'In \[the clone\]\(#set-up-a-clone\), run:\s+```bash\n([^`]*codex\n)```', new)) for new in (
            '~~~bash\n\\1~~~\n\nin [the clone](#set-up-a-clone)', '<!-- [the clone](#set-up-a-clone) -->\n~~~\n\\1~~~',
            '```\n[the clone](#set-up-a-clone)\n\\1```', '[](#set-up-a-clone)\n\n```bash\n\\1```')],
    (test_a_link_that_names_a_section_leads_to_it, 'README.md', swap(f'{GUIDE}#windows', f'{GUIDE}#recovery')),
    (test_a_link_that_names_a_section_leads_to_it, 'README.md', swap(f'{GUIDE}#recovery', f'{GUIDE}#windows')),
    *[(test_the_release_notes_are_those_of_the_version_that_the_readme_names, 'README.md', edit) for edit in (
        rewrite(r'CHANGELOG\.md#[\w-]+', f'CHANGELOG.md#{list(sections(read("CHANGELOG.md")))[-1]}'),
        rewrite(r'(Source version: \*\*\d+\.)\d+', r'\g<1>0'))],
    (test_the_release_notes_are_those_of_the_version_that_the_readme_names, 'CHANGELOG.md', rewrite(
        r'\A(.*?^## [\d.]+ - \d{4}-)\d\d-\d\d$', r'\g<1>13-01')),
    (test_public_anchors_still_lead_to_their_part, 'README.md', swap('<a id="installation"></a>', '')),
    (test_public_anchors_still_lead_to_their_part, 'README.md', lambda text: swap(
        '## Safety', '## <a id="installation"></a>Safety')(swap('<a id="installation"></a>', '')(text))),
    (test_public_anchors_still_lead_to_their_part, 'README.md', swap('### Claude Code plugin', '### The plugin')),
    (test_public_anchors_still_lead_to_their_part, 'README.md', swap('## What is included', '## Contents')),
    (test_the_readme_leads_to_what_was_moved_out_of_it, 'README.md', rewrite(
        r'\[([^\]]*)\]\(docs/TOOLS\.md\)', r'\1')),
    *[(test_the_readme_leads_to_what_was_moved_out_of_it, 'README.md', rewrite(MOVED % page, new)) for page, new in (
        ('EXAMPLES', r'`\g<0>`'), ('EXAMPLES', r'!\g<0>'), ('EXAMPLES', r'<!-- \g<0> -->'), ('TOOLS', r'\1'),
        ('CLIENT_COMPATIBILITY', r'\1'), ('EXAMPLES', '\n\n```\n\\g<0>\n```\n\n'), ('EXAMPLES', 'docs/EXAMPLES.md'),
        ('EXAMPLES', '[](docs/EXAMPLES.md)'), ('EXAMPLES', '[ ](docs/EXAMPLES.md "More")'),
        ('EXAMPLES', '[<!-- more -->&nbsp;](docs/EXAMPLES.md)'), ('EXAMPLES', '<a href="docs/EXAMPLES.md"> </a>'))],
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
        check()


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
        '[others](/docs/EXAMPLES.md)', '[others](./docs/EXAMPLES%2Emd)', '[`EXAMPLES.md`](docs/EXAMPLES.md)',
        '[![Others](docs/assets/title-logo.svg)](docs/EXAMPLES.md)', '<a href="docs/EXAMPLES.md">others</a>')],
    (settings_of_the_hooks, 'README.md', swap('=Stop', '="STOP, stop"')),
    (settings_of_the_hooks, GUIDE, rewrite('(ACTUATION) = "ask"', r"\1='ask'")),
    *[(test_the_plugin_is_named_right_and_managed_in_order, GUIDE, rewrite(REINSTALL, new)) for new in (
        r'\1 \2\3 \4  # now', r'\1 --scope user \2\3 \4 --scope user', r'\1 --scope=project \2 \3 \4  -s project',
        r'\1 --keep-data \2  # first\3 \4')],
    (test_the_plugin_is_named_right_and_managed_in_order, GUIDE, add(f'claude plugin disable {PLUGIN_NAME}')),
    (virtual_environment, GUIDE, rewrite('-m venv ~', '-m venv --clear ~')),
    (virtual_environment, GUIDE, rewrite('^python3 -m pip install', 'pip install --quiet')),
    (virtual_environment, GUIDE, rewrite(r'^& (.*Activate\.ps1)$', r'. \1')),
    (virtual_environment, GUIDE, rewrite('venvs/ros2-engineering-skills', 'venvs/ros')),
    (virtual_environment, GUIDE, rewrite(rf'source {VENV}', 'source "${HOME}/.venvs/ros2-engineering-skills"')),
    (virtual_environment, GUIDE, rewrite("'PyYAML>=6,<7'", '"pyyaml < 7, >= 6"')),
    (test_a_command_of_the_installer_does_what_the_words_before_it_say, GUIDE, rewrite(
        r'To see where[^`]*?:\n', 'For a preview:\n')),
    *[(test_a_command_of_the_installer_does_what_the_words_before_it_say, GUIDE, swap(old, new)) for old, new in (
        ('To install it in your home directory:', 'If the preview is right, install it:'),
        ('and to update:', 'and to replace the old copy:'), ('To check the installed files:', 'Are they complete?'))],
    *[(test_local_changes_are_not_discarded_without_a_word, 'README.md', lambda text, words=words: f'{text}\n{words}\n')
      for words in ('Do not use `--discard-local-changes` to update.',
                    '`--force --discard-local-changes` erases what you changed.')],
    (test_local_changes_are_not_discarded_without_a_word, 'README.md', lambda text: text +
     '\nUse `--force --discard-local-changes` only when you want to lose what you changed.\n'),
    (installation_of_a_section, GUIDE, rewrite('/path/to/project', '/path/to/another')),
    (installation_of_a_section, GUIDE, swap(
        '--client codex --project /path/to/project --force', '--force --project=/path/to/project --client=codex')),
    (test_the_clone_is_the_directory_the_other_commands_start_in, 'README.md', rewrite('^```(bash)?$', r'~~~\1')),
    *[(test_a_link_that_names_a_section_leads_to_it, 'README.md', edit) for edit in (
        swap('[Windows notes]', '[on Windows]'), swap('[Windows notes]', '[PowerShell commands]'),
        swap('[Python environments]', '[Python on Windows and Linux]'))],
    *[(test_the_release_notes_are_those_of_the_version_that_the_readme_names, 'README.md', rewrite(
        r'(Source version: )\*\*([\d.]+)\*\*', new)) for new in (
            r'\1`\2`', r'\1\2.', r'[All](CHANGELOG.md#x)\n\n\1\2')],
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
    ('[x](docs/bad_(x(y)).md) ![x](https://example.com/a_(b(c)).svg)', ['docs/bad_(x(y)).md']),
    ('[x](docs/bad_(x.md)', ['[x](docs/bad_(x.md)']), ('[x](README.md) `[x](a(b.md)`\n\n```\n[x](a b.md)\n```\n', []),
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


def example_parser(_script):
    parser = argparse.ArgumentParser()
    parser.add_argument('path', nargs='*')
    parser.add_argument('-n', '--number', type=float, help='a number, not --hidden')
    parser.add_argument('--level', choices=['a', 'b'])
    parser.add_argument('--all', action='store_true')
    parser.add_argument('--file', nargs='+')
    parser.add_argument('--dest')
    return parser


@pytest.fixture
def started(monkeypatch):
    """What would have been started. Nothing is."""
    calls = []

    def note(argv, **options):
        calls.append((argv, options))
        return subprocess.CompletedProcess(argv, 0, '', '')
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
        check_command(['python3', *line.split()])
    assert not started and not list(tmp_path.iterdir())


@pytest.mark.parametrize('line', [
    'env python3 scripts/skill_stop_hook.py --help', 'timeout 5 python3 -B scripts/skill_stop_hook.py --help',
    'python3 -m runpy scripts/skill_stop_hook.py', '/usr/bin/python3 scripts/skill_stop_hook.py --help',
])
def test_a_script_behind_another_command_is_refused(line, started):
    with pytest.raises(AssertionError):
        check_command(line.split())
    assert not started


@pytest.mark.parametrize('line', [
    'ros2 topic pub /cmd_vel geometry_msgs/msg/Twist "{}"', 'ros2 launch my_robot bringup.launch.py', 'git clone x',
    'claude plugin list', 'python3 -c "import yaml"', 'python3 -m pip install -r requirements.txt',
])
def test_other_commands_are_never_started(line, started):
    for argv in commands(f'```bash\n{line}\n```\n'):
        assert check_command(argv) is None
    assert not started


@pytest.mark.parametrize('line,fits', [
    ('--number 3 --level=a', True), ('-n -3', True), ('--number -0.5 path -', True), ('-h', True),
    ('--all --level a', True), ('--all evals/benchmark_suite.json /path/to/x ~/ros2_ws path/to/x', True),
    ('--file a.py b.py --all', True), ('--file', False), ('--file --all', False), ('--file=', False),
    ('--number', False), ('--number --all', False), ('--number=', False), ('--level c', False), ('--level=c', False),
    ('--number evals/typo.json', False), ('--number=evals/typo.json', False), ('evals/../../outside.json', False),
    ('-- --anything', True), ('--colour red', False), ('--level=a --colour=red', False), ('-x', False),
    ('--hidden', False), ('--numbe 3', False), ('--all=yes', False), ('--file=a.py --dest docs/new', True),
    ('--file evlas/x.json', False), ('evlas/x.json', False), ('--all > docs/new.txt', True),
])
def test_only_the_options_of_the_script_are_accepted(line, fits, started, monkeypatch):
    monkeypatch.setitem(globals(), 'parser_of', example_parser)
    argv = ['NAME=value', 'python3', 'scripts/launch_validator.py', *line.split()]
    if fits:
        check_command(argv)
    else:
        with pytest.raises(AssertionError, match='unrecognized|expected|ignored|invalid|needs a value|no such file'):
            check_command(argv)
    assert not started


@pytest.mark.parametrize('name', sorted(SHOW_HELP))
def test_a_parser_is_taken_from_a_script_and_nothing_else_of_it_runs(name, started, tmp_path, monkeypatch, capfd):
    monkeypatch.chdir(tmp_path)
    original, filters = argparse.ArgumentParser.parse_args, list(warnings.filters)
    parser = parser_of(ROOT / 'scripts' / name)
    assert argparse.ArgumentParser.parse_args is original and warnings.filters == filters
    assert read_by(parser, ['--help'], name) is None
    with pytest.raises(AssertionError, match='unrecognized'):
        read_by(parser_of(ROOT / 'scripts' / name), ['x', '--suite', 'x', '--no-such-option'], name)
    assert not started and not list(tmp_path.iterdir()) and capfd.readouterr() == ('', '')


@pytest.mark.parametrize('line,fits', [
    ('workspace_checks.py . --full', True), ('workspace_checks.py . --full=false', False),
    ('workspace_checks.py --full', False), ('qos_audit.py --strict', False), ('launch_validator.py', False),
    ('rosbag2_qos_checker.py --sub reliable', False), ('rosbag2_qos_checker.py path/to/bag --sub=reliable', True),
    ('validate_skill.py --check-sources=no', False), ('validate_skill.py --portable --check-sources', True),
    ('install_skill.py --verify --client codex --force', False), ('install_skill.py --force --client=codex', True),
    ('skill_validate_hook.py --file=a.py b.py', False), ('skill_validate_hook.py --file a.py b.py', True),
    ('verify_eval_capture.py /path/to/capture.json --suite evals/benchmark_suite.json', True),
    ('verify_eval_capture.py /path/to/capture.json --suite evlas/benchmark_suite.json', False),
    ('verify_eval_capture.py /path/to/capture.json', False), ('create_package.py --type cpp', False),
    ('create_package.py my_driver --dest new/src', True), ('create_package.py my_driver --type rust', False),
])
def test_a_command_is_read_as_its_script_reads_it(line, fits, started, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    if fits:
        assert check_command(['python3', *f'scripts/{line}'.split()])[0] == line.split()[0]
    else:
        with pytest.raises(AssertionError, match='required|ignored explicit|unrecognized|refuses|invalid|no such file'):
            check_command(['python3', *f'scripts/{line}'.split()])
    assert not started and not list(tmp_path.iterdir())


@pytest.mark.parametrize('language,code,fits', [
    *[('bash', code, True) for code in (
        'git clone x\ncd x', 'git clone x && cd x', 'git clone x &&\ncd x', 'git clone x; cd x',
        'git clone \\\n  "a || b" \'c & d\'', 'git clone x  # not a || b', 'ls ~/x | wc -l || true',
        'cd ~/x', 'cd "$HOME/x"', 'cd "${HOME}/x y"', 'X=~/x python3 y', "bash -c 'cd $HOME/x'",
        'export ROS2_SKILL_ACTUATION=ask && claude', 'echo "one moment"\ngit clone x', 'echo "$ROS2_SKILL_ACTUATION"',
        'export ROS2_SKILL_ACTUATION=ask\nclaude\nunset ROS2_SKILL_ACTUATION',
        'python3 scripts/install_skill.py --target "~/x"')],
    *[('bash', code, False) for code in (
        'git clone x || cd x', 'git clone x &&', 'claude plugin marketplace add x || claude plugin install y',
        'claude plugin marketplace update x | claude plugin update y', 'export ROS2_SKILL_ACTUATION=ask | cat',
        'export ROS2_SKILL_ACTUATION=ask && unset ROS2_SKILL_ACTUATION',
        'export ROS2_SKILL_ACTUATION=ask\nexport ROS2_SKILL_ACTUATION=off',
        'python3 scripts/install_skill.py --client codex &', 'if git clone x; then cd x; fi', '(git clone x)',
        '[ -d x ] && git clone x', 'test -d x && git clone x', 'echo git clone x',
        'cd "~/x"', "cd '~/x'", "cd '$HOME/x'", 'cd \\~/x', 'cd $HOME/x', 'x --dest=~/x',
        'python3 scripts/install_skill.py --target \'$HOME/x\'')],
    *[('powershell', code, True) for code in ('py -3 -m venv $HOME\\x\n& $HOME\\x\\y.ps1', 'cd "$HOME\\x"')],
    *[('powershell', code, False) for code in (
        'py -3 -m venv ~\\x', "cd '$HOME\\x'", 'python -m pip install x | Out-Null')],
    ('zsh', 'git clone x && cd x', True), ('zsh', 'git clone x ||\ncd x', False), ('bat', 'git clone x', False),
    ('bat', 'dir', True), ('json', '{"env": {"ROS2_SKILL_ACTUATION": "ask"}}', True),
])
def test_only_a_block_that_can_be_copied_is_accepted(language, code, fits):
    assert bool(unfit_steps(f'```{language}\n{code}\n```\n')) != fits


EVERY = {'SessionStart', 'PreToolUse', 'Stop'}


@pytest.mark.parametrize('language,code,does', [
    *[('bash', f'export ROS2_SKILL_DISABLE_HOOKS={value}', off) for value, off in (
        ('Stop', {'Stop'}), ('stop', {'Stop'}), ('STOP', {'Stop'}), ('Stop,PreToolUse', {'Stop', 'PreToolUse'}),
        ('PreToolUse,Stop', {'Stop', 'PreToolUse'}), ('" stop, Stop ,"', {'Stop'}), ('all', EVERY), ('All,Stop', EVERY),
        ('Stop,PreToolUs', None), ('Stopp', None), ('""', None), ('Stop, PreToolUse', None))],
    ('bash', 'ROS2_SKILL_ACTUATION=off claude', 'off'), ('bash', 'ROS2_SKILL_ACTUATION=ask', None),
    ('bash', 'ROS2_SKILL_ACTUATION=off claude --continue --model=x', 'off'),
    *[('bash', line, None) for line in ('export ROS2_SKILL_ACTUATION = ask', 'export ROS2_SKILL_ACTUATION ask',
                                        '$env:ROS2_SKILL_ACTUATION = "ask"', 'claude ROS2_SKILL_ACTUATION=ask')],
    ('bash', 'ROS2_SKILL_ACTUATION=asks claude', None),
    ('powershell', '$env:ROS2_SKILL_ACTUATION = "ask"', 'ask'),
    ('powershell', "$Env:ROS2_SKILL_ACTUATION='ask'", 'ask'),
    ('powershell', '$env:ROS2_SKILL_DISABLE_HOOKS = "stop, PreToolUse"', {'Stop', 'PreToolUse'}),
    *[('powershell', f'$env:ROS2_SKILL_ACTUATION = {value}', None) for value in ('"asks"', 'ask', '""', '')],
    ('powershell', 'export ROS2_SKILL_ACTUATION=ask', None),
])
def test_a_setting_does_what_the_hooks_make_of_it(language, code, does):
    def result():
        return [effect(variable, value) for _shell, variable, value in settings(f'```{language}\n{code}\n```\n')]
    if does:
        assert result() == [does]
    else:
        with pytest.raises(AssertionError, match='not passed|cannot be read|the hooks'):
            result()


def test_a_script_is_started_away_from_the_user(started, tmp_path, monkeypatch):
    for name in ('PYTHONPATH', 'PYTHONSTARTUP', 'ROS_DOMAIN_ID', 'CLAUDE_CONFIG_DIR', 'XDG_CACHE_HOME',
                 'SKILL_WORKSPACE'):
        monkeypatch.setenv(name, 'of-the-user')
    start(bundled(CHECKER), ['--help'], tmp_path, tmp_path)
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
        check_command(['python3', CHECKER, '--help'])
    assert not started
