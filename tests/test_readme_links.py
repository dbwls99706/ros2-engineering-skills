"""A visitor who follows the README ends up with a working installation.

The links of the README and of docs/ lead somewhere, each client is sent to its own
instructions, and those instructions install the skill where that client looks for it.
The wording, order and length of the text are free.

Commands are read from the documents as text and never given to a shell. The ones that
run here are compared with an exact list of arguments first, and run in a temporary home
directory. Commands for ROS 2 are never run.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

from tests.test_readme_figure import write_workspace

ROOT = Path(__file__).resolve().parents[1]
SKILL = 'ros2-engineering-skills'
DOCUMENTS = ['README.md'] + sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / 'docs').glob('*.md'))
FENCE = re.compile(r'^(?P<mark>```+|~~~+)(?P<language>\w*)[^\n]*\n(?P<code>.*?)^(?P=mark)[ ]*$', re.M | re.S)
LINK = re.compile(r'\[(?P<label>[^\]]*)\]\((?P<target>[^)\s]+)\)')
# The directory of the home directory in which each client looks for skills (docs/CLIENT_COMPATIBILITY.md).
CLIENTS = {'codex': '.agents', 'cursor': '.cursor', 'gemini': '.gemini'}
LABELS = {'codex': 'Codex', 'cursor': 'Cursor', 'gemini': 'Gemini CLI'}
PLUGIN = [['claude', 'plugin', 'marketplace', 'add', 'dbwls99706/ros2-engineering-skills'],
          ['claude', 'plugin', 'install', 'ros2-engineering@ros2-engineering-skills']]


def read(name):
    return (ROOT / name).read_text(encoding='utf-8')


def prose(text):
    """*text* without code, where a link is not a link."""
    return re.sub(r'`[^`\n]*`', '', FENCE.sub('', text))


def sections(text):
    """{anchor: text of the section} as GitHub names the headings, with the ids of <a> elements.

    A section ends at the next heading of its own level or of a higher one.
    """
    masked = FENCE.sub(lambda match: re.sub(r'[^\n]', ' ', match.group()), text)
    headings = [(len(match.group(1)), match.group(2), match.start(), match.end())
                for match in re.finditer(r'^(#{1,6}) +(.+?) *#*$', masked, re.M)]
    found, seen = {}, {}
    for index, (level, title, _start, end) in enumerate(headings):
        after = [start for other, _title, start, _end in headings[index + 1:] if other <= level]
        body = text[end:after[0] if after else len(text)]
        for anchor in re.findall(r'<a (?:id|name)="([^"]+)">', title):
            found[anchor] = body
        plain = LINK.sub(lambda match: match.group('label'), re.sub(r'<[^>]+>', '', title))
        slug = re.sub(r'[^\w\- ]', '', plain.lower()).strip().replace(' ', '-')
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        found[f'{slug}-{count}' if count else slug] = body
    return found


def commands(text):
    """The commands of the shell blocks of *text*, each as a list of arguments."""
    lines = [line for block in FENCE.finditer(text) if block.group('language') in ('', 'bash', 'console', 'sh', 'shell')
             for line in block.group('code').replace('\\\n', ' ').splitlines()]
    return [argv for argv in (shlex.split(line, comments=True) for line in lines) if argv]


def start_links():
    """{label: anchor} of the links to a part of the README that come before its first section."""
    top = read('README.md').split('\n## ')[0]
    return {match.group('label'): match.group('target')[1:]
            for match in LINK.finditer(prose(top)) if match.group('target').startswith('#')}


def section(label):
    links, found = start_links(), sections(read('README.md'))
    assert label in links, f'the top of the README has no link for {label}'
    assert links[label] in found, f'the link for {label} leads to no section'
    return found[links[label]]


def run(argv, home, cwd=ROOT):
    """Run a bundled script, given as the README writes it, with this Python and another home directory."""
    assert argv[0] == 'python3' and argv[1] in ('scripts/install_skill.py', 'scripts/workspace_checks.py'), argv
    environment = {**os.environ, 'HOME': str(home), 'USERPROFILE': str(home)}
    return subprocess.run([sys.executable, '-B', *argv[1:]], cwd=cwd, env=environment,
                          capture_output=True, text=True, encoding='utf-8', timeout=120, check=False)


@pytest.mark.parametrize('name', DOCUMENTS)
def test_every_relative_link_leads_to_a_file_and_a_section(name):
    text, broken = prose(read(name)), []
    pictures = re.findall(r'\b(?:src|srcset|href)="([^"\s]+)"', text)
    for target in [match.group('target') for match in LINK.finditer(text)] + pictures:
        if re.match(r'[a-z][a-z0-9+.-]*:', target):
            continue
        path, _, anchor = target.partition('#')
        file = (ROOT / name).parent / unquote(path) if path else ROOT / name
        if not file.exists() or (anchor and file.suffix == '.md'
                                 and anchor not in sections(file.read_text(encoding='utf-8'))):
            broken.append(target)
    assert not broken, f'{name}: {broken}'


def test_the_claude_code_link_leads_to_the_plugin():
    found = section('Claude Code')
    assert commands(found) == PLUGIN
    assert 'install_skill.py' not in found
    marketplace = json.loads(read('.claude-plugin/marketplace.json')) if (ROOT / '.claude-plugin').is_dir() else None
    if marketplace:
        assert PLUGIN[1][-1] == f"{marketplace['plugins'][0]['name']}@{marketplace['name']}"


def test_every_picture_has_a_text_alternative():
    """GitHub makes a link of a picture; without the text a screen reader has no name for it."""
    pictures = re.findall(r'<img\b[^>]*>', prose(read('README.md')))
    assert pictures
    for picture in pictures:
        assert re.search(r'\balt="[^"]+"', picture), picture


def test_the_names_a_visitor_types_are_right():
    readme = read('README.md')
    assert f'`/ros2-engineering:{SKILL}`' in section('Claude Code')
    assert f'`${SKILL}`' in section('Codex')
    # Without the first command the client compares the plugin with an old copy of the marketplace.
    assert [argv for argv in commands(readme) if argv[0] == 'claude' and 'update' in argv] == [
        ['claude', 'plugin', 'marketplace', 'update', SKILL], ['claude', 'plugin', 'update', PLUGIN[1][-1]]]
    hook = read('scripts/claude_hook.py')
    for name in set(re.findall(r'\bROS2_SKILL_\w+', readme)):
        assert f"'{name}'" in hook, name


def test_the_clone_is_the_directory_the_other_commands_start_in():
    clone = sections(read('README.md'))['set-up-a-clone']
    first, second = commands(clone)[:2]
    assert first == ['git', 'clone', f'https://github.com/dbwls99706/{SKILL}.git']
    assert second == ['cd', SKILL]
    for label in [*LABELS.values(), 'Standalone CLI']:
        # Somebody who follows the link at the top sees no other section: this one says where to start.
        before = section(label).split('```')[0]
        assert '](#set-up-a-clone)' in before, f'{label}: the clone is not named before the command'


@pytest.mark.parametrize('client', sorted(CLIENTS))
def test_the_commands_for_a_client_install_the_skill_for_that_client(client, tmp_path):
    # Without --client the installer uses its default, which is no client of its own.
    install = ['python3', 'scripts/install_skill.py', '--client', client]
    assert commands(section(LABELS[client])) == [install]
    result = run(install, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    installed = [path.parent.relative_to(tmp_path).as_posix() for path in tmp_path.rglob('SKILL.md')]
    assert installed == [f'{CLIENTS[client]}/skills/{SKILL}']

    verify = [argv for argv in commands(read('README.md')) if '--verify' in argv]
    assert len(verify) == 1 and verify[0][-1] in CLIENTS, verify
    assert verify[0] == ['python3', 'scripts/install_skill.py', '--verify', '--client', verify[0][-1]]
    result = run([*verify[0][:-1], client], tmp_path)
    assert result.returncode == 0 and json.loads(result.stdout)['status'] == 'clean', result.stdout


def test_the_standalone_command_checks_a_workspace(tmp_path):
    check = ['python3', 'scripts/workspace_checks.py', '~/ros2_ws']
    assert commands(section('Standalone CLI')) == [check]
    write_workspace(tmp_path / 'ros2_ws')
    result = run([*check[:-1], check[-1].replace('~', str(tmp_path))], tmp_path)
    assert result.returncode == 1 and "executable 'mapper_node'" in result.stdout, result.stdout + result.stderr


def test_documented_commands_use_scripts_and_options_that_exist():
    options = {}
    for name in ('README.md', 'docs/TOOLS.md', 'docs/CLIENT_COMPATIBILITY.md'):
        for argv in commands(read(name)):
            while re.match(r'[A-Z_]+=', argv[0]):
                argv = argv[1:]
            if argv[0] != 'python3' or not argv[1].startswith('scripts/'):
                continue
            script = ROOT / argv[1]
            assert script.is_file(), (name, argv)
            used = {word.split('=')[0] for word in argv[2:] if word.startswith('--')}
            if used and script not in options:
                shown = subprocess.run([sys.executable, '-B', str(script), '--help'], capture_output=True,
                                       text=True, encoding='utf-8', timeout=60, check=True).stdout
                options[script] = set(re.findall(r'--[a-z][a-z0-9-]*', shown))
            assert used <= options.get(script, set()), (name, argv)


def test_the_tools_reference_describes_every_tool():
    tools = {path.name for path in (ROOT / 'scripts').glob('*.py')
             if re.search(r'''^if __name__ == ['"]__main__['"]:''', path.read_text(encoding='utf-8'), re.M)}
    described = re.findall(r'^### `(\w+\.py)`\n\n(?=\w)', read('docs/TOOLS.md'), re.M)
    assert sorted(described) == sorted(tools)
