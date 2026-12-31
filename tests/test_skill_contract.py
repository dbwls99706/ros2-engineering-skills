"""Packaging contracts tested with isolated synthetic bundles and bad inputs."""

from datetime import date
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from scripts import hook_contract
from scripts import validate_skill as contract
from tests.doc_markdown import linked_files, paragraphs, read

TODAY = date(2026, 9, 7)
ROOT = Path(__file__).resolve().parents[1]


def save(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / 'ros2-engineering-skills'
    for directory in ('scripts', 'references', '.claude-plugin', 'hooks', 'agents', 'docs'):
        (root / directory).mkdir(parents=True, exist_ok=True)
    (root / 'SKILL.md').write_text('''---
name: ros2-engineering-skills
description: Use for ROS 2 node development; not web applications.
license: Apache-2.0
compatibility: Python 3.10 or newer
metadata:
  version: "1.3.0"
---
# ROS 2
Read `references/test.md` and [a reference](references/test.md#example).
''', encoding='utf-8')
    (root / 'LICENSE').write_text('Synthetic license fixture', encoding='utf-8')
    (root / 'references/test.md').write_text('# Example\n', encoding='utf-8')
    for name in ('claude_hook.py', 'skill_workspace_hook.py', 'workspace_checks.py',
                 'skill_validate_hook.py', 'skill_stop_hook.py', 'hook_contract.py', 'source_encoding.py'):
        (root / 'scripts' / name).write_text('pass\n', encoding='utf-8')
    save(root / '.claude-plugin/plugin.json', {'name': 'ros2-engineering', 'version': '1.3.0'})
    save(root / '.claude-plugin/marketplace.json', {'plugins': [{
        'name': 'ros2-engineering', 'version': '1.3.0', 'source': './'}]})
    save(root / 'hooks/hooks.json', {'hooks': {event: [{'hooks': [{
        'type': 'command', 'timeout': 10,
        'command': 'python3 -B "${CLAUDE_PLUGIN_ROOT}/scripts/claude_hook.py" ' + event,
    }]}] for event in ('SessionStart', 'PreToolUse', 'Stop')}})
    (root / 'agents/openai.yaml').write_text('''interface:
  display_name: "ROS 2 Engineering"
  short_description: "ROS 2 development"
  default_prompt: "Use $ros2-engineering-skills for this task"
policy:
  allow_implicit_invocation: true
''', encoding='utf-8')
    save(root / 'docs/sources.json', {'sources': [{
        'id': 'spec', 'url': 'https://agentskills.io/specification',
        'reviewed_on': '2026-09-07', 'review_after': '2026-12-06',
        'covers': ['SKILL.md'],
    }]})
    return root


def change(root, name, update):
    path = root / name
    value = json.loads(path.read_text(encoding='utf-8'))
    update(value)
    save(path, value)


def test_valid_bundle(bundle):
    result = contract.validate(bundle, installed=True, sources=True, today=TODAY)
    assert result['status'] == 'pass' and result['errors'] == []
    assert result['metrics']['sources_reviewed'] == 1
    assert result['scope'] == 'static packaging only'


def test_skill_frontmatter_helper(bundle):
    meta = contract.skill_frontmatter(bundle / 'SKILL.md')
    assert meta['name'] == 'ros2-engineering-skills'
    assert meta['metadata']['version'] == '1.3.0'
    (bundle / 'SKILL.md').write_text('no frontmatter\n', encoding='utf-8')
    with pytest.raises(ValueError, match='frontmatter'):
        contract.skill_frontmatter(bundle / 'SKILL.md')


@pytest.mark.parametrize('text', ['no frontmatter', '\ufeff---\nname: test\n---\n',
                                  '---\n[]\n---\nbody', '---\nname: a\nname: b\n---\nbody',
                                  '---\n? [a,b]\n: c\n---\nbody', '---\nname: [\n---\nbody'])
def test_bad_frontmatter(bundle, text):
    (bundle / 'SKILL.md').write_text(text, encoding='utf-8')
    assert contract.validate(bundle)['status'] == 'fail'


@pytest.mark.parametrize('replacement', ['Bad-Name', '-bad', 'bad--name', 'bad-', 'a' * 65, '123: []'])
def test_bad_names(bundle, replacement):
    path = bundle / 'SKILL.md'
    path.write_text(path.read_text().replace('name: ros2-engineering-skills', 'name: ' + replacement))
    assert contract.validate(bundle)['status'] == 'fail'


@pytest.mark.parametrize('field,value', [('description', '""'), ('description', '4'),
                                         ('description', 'a' * 1025), ('compatibility', 'a' * 501),
                                         ('compatibility', '[]'), ('allowed-tools', '[]'),
                                         ('license', 'true'), ('hooks', '{}'), ('context', 'fork')])
def test_metadata_types_and_portability(bundle, field, value):
    path = bundle / 'SKILL.md'
    lines = [line for line in path.read_text().splitlines() if not line.startswith(field + ':')]
    lines.insert(1, field + ': ' + value)
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    assert contract.validate(bundle)['status'] == 'fail'


def test_custom_metadata_values_must_be_strings(bundle):
    path = bundle / 'SKILL.md'
    path.write_text(path.read_text().replace('version: "1.3.0"', 'version: 3'))
    assert contract.validate(bundle)['status'] == 'fail'


VERSIONS = {  # each place of the version, and the words that name it in a report
    'SKILL.md': 'metadata.version in SKILL.md',
    '.claude-plugin/plugin.json': 'version in .claude-plugin/plugin.json',
    '.claude-plugin/marketplace.json': 'plugins[0].version in .claude-plugin/marketplace.json',
}


def set_version(root, place, value):
    """Write another version in one of the VERSIONS; 'absent' removes it."""
    if place == 'SKILL.md':
        text = (root / place).read_text(encoding='utf-8')
        line = '' if value == 'absent' else '  version: ' + json.dumps(value) + '\n'
        (root / place).write_text(text.replace('  version: "1.3.0"\n', '  other: x\n' + line), encoding='utf-8')
        return

    def update(manifest):
        entry = manifest['plugins'][0] if 'plugins' in manifest else manifest
        entry.update(version=value)
        if value == 'absent':
            del entry['version']
    change(root, place, update)


@pytest.mark.parametrize('value', ['absent', None, '', ' ', '\n'])
@pytest.mark.parametrize('places', [*([place] for place in VERSIONS), list(VERSIONS)],
                         ids=['skill', 'plugin', 'marketplace', 'all'])
def test_a_version_that_is_missing_everywhere_is_not_the_same_version(bundle, places, value):
    for place in places:
        set_version(bundle, place, value)
    report = contract.validate(bundle)
    assert report['status'] == 'fail'
    for place in places:
        if place == 'SKILL.md' and value is None:  # stops at the type, as for a number
            assert report['errors'] == ['metadata must map strings to strings']
            break
        assert [error for error in report['errors'] if VERSIONS[place] in error], (place, report)
    portable = contract.validate(bundle, portable=True)
    assert portable['status'] == ('fail' if 'SKILL.md' in places else 'pass'), portable


def test_a_portable_copy_has_a_version_without_the_plugin_files(bundle):
    for place in list(VERSIONS)[1:]:
        (bundle / place).unlink()
    assert contract.validate(bundle, portable=True)['errors'] == []
    path = bundle / 'SKILL.md'
    path.write_text(path.read_text(encoding='utf-8').replace('metadata:\n  version: "1.3.0"\n', ''), encoding='utf-8')
    assert contract.validate(bundle, portable=True)['errors'] == [
        'Repository policy: metadata.version in SKILL.md must be a nonempty string']


@pytest.mark.parametrize('module', ['', 'raise ImportError("a library is missing")\n', None],
                         ids=['empty', 'cannot-start', 'plain-directory'])
def test_a_pyyaml_that_cannot_be_used_counts_as_none(bundle, module):
    # A directory of that name on the path is a package for Python too.
    (bundle.parent / 'modules/yaml').mkdir(parents=True)
    if module is not None:
        (bundle.parent / 'modules/yaml/__init__.py').write_text(module, encoding='utf-8')
    command = [sys.executable, '-B', str(ROOT / 'scripts/validate_skill.py'), '--root', str(bundle)]
    if module is None:  # an installed package goes before a plain directory, unless there is none
        command[1:1] = ['-S']
    done = subprocess.run(command, capture_output=True, text=True, timeout=60,
                          env={**os.environ, 'PYTHONPATH': str(bundle.parent / 'modules')})
    assert done.returncode == 1 and done.stderr == ''
    assert json.loads(done.stdout)['errors'] == ['PyYAML is required: python -m pip install -r requirements.txt']


def test_empty_body(bundle):
    path = bundle / 'SKILL.md'
    path.write_text(path.read_text().split('# ROS 2')[0])
    assert contract.validate(bundle)['status'] == 'fail'


def test_line_budget_is_enforced(bundle):
    path = bundle / 'SKILL.md'
    path.write_text(path.read_text() + '\n' * 501)
    assert contract.validate(bundle)['status'] == 'fail'


def test_byte_budget_is_not_claimed_as_token_count(bundle):
    path = bundle / 'SKILL.md'
    path.write_text(path.read_text() + 'text ' * 6000)
    report = contract.validate(bundle)
    assert report['status'] == 'pass'
    assert 'bytes are not tokens' in report['warnings'][0]


def test_installation_name_not_checkout_alias(bundle):
    moved = bundle.with_name('arbitrary-checkout')
    bundle.rename(moved)
    assert contract.validate(moved)['status'] == 'pass'
    assert contract.validate(moved, installed=True)['status'] == 'fail'


@pytest.mark.parametrize('relative', ['../secret', '/etc/passwd', 'C:/secret', 'file:///tmp/a',
                                      'references\\x', '%2e%2e/secret', 'missing.md', ''])
def test_unsafe_reference(bundle, relative):
    with pytest.raises(ValueError):
        contract.bundled_file(bundle, relative)


def test_escaping_symlink(bundle):
    outside = bundle.parent / 'secret'
    outside.write_text('text')
    (bundle / 'references/link.md').symlink_to(outside)
    with pytest.raises(ValueError):
        contract.bundled_file(bundle, 'references/link.md')


def test_a_root_that_is_a_link_to_itself_is_reported(tmp_path):
    root = tmp_path / 'loop'
    root.symlink_to(root.name)
    report = contract.validate(root)
    assert report['status'] == 'fail' and report['errors']


def test_broken_router_link(bundle):
    (bundle / 'references/test.md').unlink()
    assert contract.validate(bundle)['status'] == 'fail'


@pytest.mark.parametrize('field,value', [('name', 'wrong'), ('version', '9.0.0'),
                                         ('skills', './'), ('hooks', './hooks/hooks.json')])
def test_bad_plugin_contract(bundle, field, value):
    change(bundle, '.claude-plugin/plugin.json', lambda d: d.update({field: value}))
    assert contract.validate(bundle)['status'] == 'fail'


@pytest.mark.parametrize('plugins', [[], None, [None], [{}, {}], [{}]])
def test_bad_marketplace(bundle, plugins):
    change(bundle, '.claude-plugin/marketplace.json', lambda d: d.update(plugins=plugins))
    assert contract.validate(bundle)['status'] == 'fail'


@pytest.mark.parametrize('groups', [None, [], [{}], [{'hooks': []}], [{'hooks': [None]}],
                                    [{'hooks': [{'type': 'http'}]}]])
def test_bad_hook_groups(bundle, groups):
    change(bundle, 'hooks/hooks.json', lambda d: d['hooks'].update(PreToolUse=groups))
    assert contract.validate(bundle)['status'] == 'fail'


@pytest.mark.parametrize('event', ['SessionStart', 'PreToolUse', 'Stop'])
def test_every_hook_event_is_required(bundle, event):
    change(bundle, 'hooks/hooks.json', lambda d: d['hooks'].pop(event))
    report = contract.validate(bundle)
    assert report['status'] == 'fail'
    assert report['errors'] == ['Expected SessionStart, PreToolUse and Stop hook groups']


def test_unknown_hook_event_is_rejected(bundle):
    change(bundle, 'hooks/hooks.json', lambda d: d['hooks'].update(
        UserPromptSubmit=d['hooks']['Stop']))
    assert contract.validate(bundle)['status'] == 'fail'


@pytest.mark.parametrize('script', ['skill_workspace_hook.py', 'workspace_checks.py', 'source_encoding.py'])
def test_session_start_scripts_must_be_bundled(bundle, script):
    (bundle / 'scripts' / script).unlink()
    assert contract.validate(bundle)['status'] == 'fail'


def test_this_checkout_passes_its_own_validator():
    # The synthetic bundle above cannot notice that the real hooks.json, the
    # manifests and the validator have drifted apart.
    report = contract.validate(ROOT)
    assert report['errors'] == [] and report['status'] == 'pass'


@pytest.mark.parametrize('value', [0, 601, True, '10'])
def test_bad_hook_timeout(bundle, value):
    change(bundle, 'hooks/hooks.json', lambda d: d['hooks']['Stop'][0]['hooks'][0].update(timeout=value))
    assert contract.validate(bundle)['status'] == 'fail'


def test_duplicate_json_rejected(bundle):
    (bundle / '.claude-plugin/plugin.json').write_text('{"name":1,"name":2}')
    assert contract.validate(bundle)['status'] == 'fail'


@pytest.mark.parametrize('yaml', ['[]', 'policy: {}', 'interface: {}',
                                  'interface:\n  display_name: x\n  short_description: x\n  default_prompt: wrong'])
def test_bad_codex_metadata(bundle, yaml):
    (bundle / 'agents/openai.yaml').write_text(yaml)
    assert contract.validate(bundle)['status'] == 'fail'


NAMED = 'Use $ros2-engineering-skills'


@pytest.mark.parametrize('prompt,named', [
    (NAMED, True), (NAMED + ' for this task', True), (NAMED + '.', True), (NAMED + ', then stop', True),
    (NAMED + "'s checks", True), (NAMED + '/references', True), (NAMED + '\nfor this task', True),
    (NAMED + '\uc73c\ub85c \uac80\ud1a0', True), (NAMED + '\u00e9', True),
    ('Use `$ros2-engineering-skills`, please', True), ('Use **$ros2-engineering-skills**', True),
    ('($ros2-engineering-skills)', True), ('[$ros2-engineering-skills](skill://x) now', True),
    ('$other$ros2-engineering-skills', True), (NAMED + '-old, now $ros2-engineering-skills', True),
    (NAMED + '-old for this task', False), (NAMED + '-v2', False), (NAMED + 'X', False), (NAMED + '2', False),
    (NAMED + '_x', False), (NAMED + '-', False), (NAMED + ': review this', False), (NAMED + ':review', False),
    ('Use $ros2-engineering:ros2-engineering-skills', False), ('Use ros2-engineering-skills', False),
    ('Use $ROS2-engineering-skills', False), ('Use $ros2-engineering-skill', False)])
def test_the_codex_prompt_names_this_skill_and_no_other(bundle, prompt, named):
    # Codex takes the longest run of these characters after "$" for the name.
    path = bundle / 'agents/openai.yaml'
    text = path.read_text(encoding='utf-8')
    path.write_text(text.replace('"Use $ros2-engineering-skills for this task"', json.dumps(prompt)), encoding='utf-8')
    for portable in (False, True):
        report = contract.validate(bundle, portable=portable)
        assert (report['errors'] == []) is named, report
        assert named or report['errors'][0].startswith(
            'Codex default_prompt must mention $ros2-engineering-skills as a separate name')


@pytest.mark.parametrize('field,value', [('review_after', '2026-09-06'),
                                         ('reviewed_on', '2026-09-08'), ('reviewed_on', 'bad'),
                                         ('id', ''), ('url', 'http://example.com'), ('covers', [])])
def test_bad_source_registry(bundle, field, value):
    change(bundle, 'docs/sources.json', lambda d: d['sources'][0].update({field: value}))
    assert contract.validate(bundle, sources=True, today=TODAY)['status'] == 'fail'


BAD_URLS = [
    '', 'http://example.org/', 'https:', 'https://', 'https:///path', 'https://:443', 'https://:443/x',
    'https://user@/x',
    'https://example.org:bad/path', 'https://example.org:65536/', 'https://example.org:0/', 'https://example.org:+443/',
    'https://example.org:4_4/', 'https://example.org:443:443/', 'https://bad host/path', 'https://example.org/a b',
    ' https://example.org/', 'https://example.org/\n', 'https://exa\tmple.org/', 'https://a..b/',
    'https://.example.org/',
    'https://example.org\\x/', 'https://[::1/', 'https://[::1]x/', 'https://[1.2.3.4]/', 'https://[zz]/',
    'https://1.2.3.999/', 'https://300.1.1.1/', 'https://1.2.3/']
GOOD_URLS = [
    'https://example.org', 'https://example.org/a/b?c=d#e', 'https://example.org?x=1', 'https://example.org:8443/',
    'https://example.org./x', 'HTTPS://EXAMPLE.org/', 'https://user@example.org/', 'https://a_b.example.org/',
    'https://192.0.2.1/', 'https://1.example.org/', 'https://a.b.c1/', 'https://[::1]:443/x', 'https://[2001:db8::1]/',
    'https://\ud55c\uad6d.example/', 'https://\u0939\u093f\u0928\u094d\u0926\u0940.example/',
    'https://b\u00fccher.example/',
    'https://example.org/a_(b)']


@pytest.mark.parametrize('overdue', ['error', 'warn'])
@pytest.mark.parametrize('url', BAD_URLS)
def test_a_source_url_nobody_can_open_is_refused(bundle, url, overdue):
    change(bundle, 'docs/sources.json', lambda d: d['sources'][0].update({'url': url}))
    name = json.loads((bundle / 'docs/sources.json').read_text(encoding='utf-8'))['sources'][0]['id']
    report = contract.validate(bundle, sources=True, today=TODAY, overdue=overdue)
    assert report['status'] == 'fail'
    assert report['errors'] == ['Source must use a valid HTTPS URL: ' + name]


@pytest.mark.parametrize('url', GOOD_URLS)
def test_every_valid_https_url_is_accepted(bundle, url):
    change(bundle, 'docs/sources.json', lambda d: d['sources'][0].update({'url': url}))
    assert contract.validate(bundle, sources=True, today=TODAY)['errors'] == []


JSON_FILES = ['.claude-plugin/plugin.json', '.claude-plugin/marketplace.json', 'hooks/hooks.json', 'docs/sources.json']


@pytest.mark.parametrize('relative', JSON_FILES)
@pytest.mark.parametrize('written,value', [
    ('NaN', 'NaN'), ('Infinity', 'Infinity'), ('-Infinity', '-Infinity'), ('[{"deep": NaN}]', 'NaN'),
    ('null', None), ('"NaN"', None), ('"Infinity"', None), ('1e3', None)])
def test_only_standard_json_is_accepted(bundle, relative, written, value):
    path = bundle / relative
    path.write_text(path.read_text(encoding='utf-8').rstrip()[:-1] + ', "x-note": ' + written + '}', encoding='utf-8')
    report = contract.validate(bundle, sources=True, today=TODAY)
    assert report['errors'] == ([] if value is None else ['Nonstandard JSON value: ' + value])


def test_duplicate_source_ids(bundle):
    change(bundle, 'docs/sources.json', lambda d: d['sources'].append(d['sources'][0]))
    assert contract.validate(bundle, sources=True, today=TODAY)['status'] == 'fail'


def _three_sources(bundle, due):
    def update(registry):
        base = registry['sources'][0]
        registry['sources'] = [
            {**base, 'id': name, 'review_after': after}
            for name, after in zip(('first', 'second', 'third'), due)]
    change(bundle, 'docs/sources.json', update)


def test_every_overdue_source_is_reported(bundle):
    _three_sources(bundle, ('2026-12-06', '2026-12-09', '2027-03-01'))
    result = contract.validate(bundle, sources=True, today=date(2026, 12, 10))
    assert result['status'] == 'fail'
    assert result['errors'] == [
        'Source review is future-dated or overdue: first',
        'Source review is future-dated or overdue: second']
    assert result['metrics']['sources_overdue'] == 2
    assert result['metrics']['sources_reviewed'] == 3


def test_overdue_sources_can_be_reported_without_failing(bundle):
    _three_sources(bundle, ('2026-12-06', '2026-12-09', '2027-03-01'))
    result = contract.validate(bundle, sources=True, today=date(2026, 12, 10),
                               overdue='warn')
    assert result['status'] == 'pass' and result['errors'] == []
    assert [w for w in result['warnings'] if 'overdue' in w] == [
        'Source review is future-dated or overdue: first',
        'Source review is future-dated or overdue: second']
    assert result['metrics']['sources_overdue'] == 2


def test_reviews_due_soon_are_announced(bundle):
    _three_sources(bundle, ('2026-12-06', '2026-12-09', '2027-03-01'))
    result = contract.validate(bundle, sources=True, today=date(2026, 11, 25))
    assert result['status'] == 'pass'
    assert result['warnings'] == [
        'Source review is due within 14 days: first',
        'Source review is due within 14 days: second']
    assert result['metrics']['sources_due_soon'] == 2
    assert result['metrics']['sources_overdue'] == 0


@pytest.mark.parametrize('field,value', [
    ('review_after', '2026-09-06'), ('review_after', '2026-09-07'),
    ('reviewed_on', '2026-09-08'), ('reviewed_on', 'bad'), ('review_after', None),
    ('id', ''), ('url', 'http://example.com'), ('covers', []),
    ('covers', ['references/missing.md'])])
def test_structural_source_defects_fail_in_warn_mode(bundle, field, value):
    change(bundle, 'docs/sources.json', lambda d: d['sources'][0].update({field: value}))
    result = contract.validate(bundle, sources=True, today=TODAY, overdue='warn')
    assert result['status'] == 'fail' and result['errors']


def test_unknown_overdue_mode_is_rejected(bundle):
    result = contract.validate(bundle, sources=True, today=TODAY, overdue='ignore')
    assert result['status'] == 'fail'


def test_cli_overdue_modes(bundle, capsys, monkeypatch):
    class Later(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 7)
    monkeypatch.setattr(contract, 'date', Later)
    assert contract.main(['--root', str(bundle), '--check-sources']) == 1
    assert json.loads(capsys.readouterr().out)['errors'] == [
        'Source review is future-dated or overdue: spec']
    assert contract.main(['--root', str(bundle), '--check-sources', '--overdue', 'warn']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'pass' and report['metrics']['sources_overdue'] == 1


def test_cli_report(bundle, capsys):
    assert contract.main(['--root', str(bundle), '--installed']) == 0
    assert json.loads(capsys.readouterr().out)['scope'] == 'static packaging only'


def test_cli_missing_bundle(tmp_path, capsys):
    assert contract.main(['--root', str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)['errors']


# --- PreToolUse matcher coverage ----------------------------------------------

def _pre_tool_use(bundle, *matchers):
    def update(document):
        group = document['hooks']['PreToolUse'][0]
        groups = []
        for matcher in matchers:
            groups.append(dict(group, matcher=matcher) if matcher is not None else dict(group))
        document['hooks']['PreToolUse'] = groups
    change(bundle, 'hooks/hooks.json', update)
    return contract.validate(bundle)


def _matcher_warnings(report):
    return [warning for warning in report['warnings'] if warning.startswith('PreToolUse matcher')]


@pytest.mark.parametrize('matcher, missing', [
    ('Edit|Write', 'Bash, NotebookEdit, PowerShell'),
    ('Bash', 'Edit, Write, NotebookEdit, PowerShell'),
    ('Edit, Write, Bash', 'NotebookEdit, PowerShell'),
    ('^Edit$|^Write$|^Bash$', 'NotebookEdit, PowerShell'),
    # Unanchored: Edit.* also selects NotebookEdit.
    ('Edit.*|Bash', 'Write, PowerShell'),
    ('Read', 'Bash, Edit, Write, NotebookEdit, PowerShell'),
    ('Edit|Write|NotebookEdit|Bash', 'PowerShell'),
])
def test_pretooluse_matcher_must_cover_required_tools(bundle, matcher, missing):
    report = _pre_tool_use(bundle, matcher)
    assert report['status'] == 'fail'
    assert report['errors'] == ['PreToolUse matcher does not cover: ' + missing]


@pytest.mark.parametrize('matchers', [
    (None,), ('*',), ('',), ('.*',),
    ('Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell|pwsh|cmd',),
    ('Notebook.*|Bash|Edit|Write|PowerShell',),
    ('Edit,Write,NotebookEdit,Bash,PowerShell',),
    ('Bash|PowerShell', 'Edit|Write|NotebookEdit'),
    ('Read', None),
])
def test_matchers_that_cover_every_required_tool_pass(bundle, matchers):
    report = _pre_tool_use(bundle, *matchers)
    assert report['status'] == 'pass' and report['errors'] == []
    assert _matcher_warnings(report) == []


@pytest.mark.parametrize('matchers', [
    # JavaScript named groups, an invalid pattern and a value that is not a
    # string: Python cannot tell what the client selects.
    ('(?<t>Bash)|Edit|Write|NotebookEdit|PowerShell',), ('[',), ('Bash', '['), (5,),
    # Python reads these its own way: the client's RegExp.prototype.test
    # selects none of the tools (`\\Z` is the letter Z), or throws.
    ('^(Bash|Edit|Write|NotebookEdit|PowerShell)\\Z',),
    ('\\A(Bash|Edit|Write|NotebookEdit|PowerShell)',),
    ('(?i)bash|edit|write|notebookedit|powershell',),
    ('(?P<t>Bash)|Edit|Write|NotebookEdit|PowerShell',),
    ('(?>Bash|Edit|Write|NotebookEdit|PowerShell)',),
    ('(Bash|Edit|Write|NotebookEdit|PowerShell)*+',),
    ('x{,1}(Bash|Edit|Write|NotebookEdit|PowerShell)',),
    ('[]Bash]|Edit|Write|NotebookEdit|PowerShell',),
    # A quantified lookbehind is an error in JavaScript; a quantified
    # lookahead is accepted there only by its web-compatibility grammar.
    ('(?<=^)*(Bash|Edit|Write|NotebookEdit|PowerShell)',),
    ('(?<!x){2}(Bash|Edit|Write|NotebookEdit|PowerShell)',),
    ('(?=[A-Z])+(Bash|Edit|Write|NotebookEdit|PowerShell)',),
])
def test_matchers_python_cannot_evaluate_are_warned_not_failed(bundle, matchers):
    report = _pre_tool_use(bundle, *matchers)
    assert report['status'] == 'pass' and report['errors'] == []
    assert _matcher_warnings(report) == [
        'PreToolUse matcher is not evaluable in Python; tool coverage not checked']


def test_an_unevaluable_group_beside_full_coverage_is_not_warned(bundle):
    report = _pre_tool_use(bundle, '[', 'Bash|Edit|Write|NotebookEdit|PowerShell')
    assert report['status'] == 'pass' and _matcher_warnings(report) == []


@pytest.mark.parametrize('pattern', [
    '\\\\Z|Bash', '\\+\\+', '(?:Bash)+|(?=E)Edit', 'Ba+?sh', 'x{2,3}|[\\]]+', '[a]{}', '(?<=B)ash',
    # A quantifier after a group that holds a lookaround, or after text that
    # only looks like one.
    '((?=B)B)+ash', '\\(?=x\\)+', '[(?=]*Bash',
])
def test_regular_expressions_both_engines_read_alike_are_evaluated(pattern):
    assert not contract.python_only_syntax(pattern)


@pytest.mark.parametrize('event,field', [
    # `if` narrows a PreToolUse handler to one permission rule and turns a
    # Stop or SessionStart handler off; `async` cannot block; `args` runs
    # another command.
    ('PreToolUse', {'if': 'Edit(*.ts)'}),
    ('Stop', {'if': 'Bash(true)'}),
    ('SessionStart', {'if': 'Bash(true)'}),
    ('PreToolUse', {'async': True}),
    ('PreToolUse', {'args': ['-c', 'exit 0']}),
])
def test_hook_handler_fields_beyond_the_command_are_rejected(bundle, event, field):
    change(bundle, 'hooks/hooks.json', lambda d: d['hooks'][event][0]['hooks'][0].update(field))
    report = contract.validate(bundle)
    assert report['status'] == 'fail'
    assert report['errors'] == ['Unexpected hook command: ' + event]


def _adapter_event(tool, tool_input):
    payload = {'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': tool_input,
               'cwd': '/ws'}
    return subprocess.run([sys.executable, '-B', str(ROOT / 'scripts/claude_hook.py'), 'PreToolUse'],
                          input=json.dumps(payload), capture_output=True, text=True, timeout=15)


def test_every_required_tool_reaches_a_check_through_the_adapter():
    # A required tool that no check reads would make the coverage rule empty.
    source = 'import rclpy\ntime.sleep(5)\n'
    inputs = {
        'Bash': {'command': 'rm -rf /'},
        'PowerShell': {'command': 'rm -rf /'},
        'Edit': {'file_path': '/ws/src/p/p/node.py', 'old_string': 'x', 'new_string': source},
        'Write': {'file_path': '/ws/src/p/p/node.py', 'content': source},
        'NotebookEdit': {'notebook_path': '/ws/node.ipynb', 'new_source': source},
    }
    assert set(inputs) == set(hook_contract.PRE_TOOL_USE_TOOLS)
    for tool, tool_input in inputs.items():
        result = _adapter_event(tool, tool_input)
        if tool in ('Bash', 'PowerShell'):
            assert result.returncode == 2 and 'rm -rf /' in result.stderr, tool
        else:
            assert result.returncode == 0, tool
            context = json.loads(result.stdout)['hookSpecificOutput']['additionalContext']
            # An Edit of a file that cannot be read has no file line to point at,
            # so it is reported at line 0 (the file-level convention).
            line = ':0: ' if tool == 'Edit' else ':2: '
            assert any(row.startswith('[') and line in row for row in context.splitlines()), tool


def _backticked(sentence):
    return set(sentence.split('`')[1::2])


def test_shipped_matcher_and_client_compatibility_agree():
    hooks = json.loads((ROOT / 'hooks/hooks.json').read_text(encoding='utf-8'))['hooks']
    names = set()
    for group in hooks['PreToolUse']:
        names |= set(re.split(r'[|,]', group['matcher']))
    required = set(hook_contract.PRE_TOOL_USE_TOOLS)
    assert required <= names
    text = ' '.join((ROOT / 'docs/CLIENT_COMPATIBILITY.md').read_text(encoding='utf-8').split())
    sentences = text.split('. ')
    aliases = [s for s in sentences if 'compatibility aliases' in s]
    cover = [s for s in sentences if 'must cover' in s]
    assert len(aliases) == 1 and len(cover) == 1
    assert _backticked(aliases[0]) == names - required
    assert _backticked(cover[0].split('must cover', 1)[1].split(';', 1)[0]) == required


# The hook-report contract (CONTRACT_VERSION) is the set of report keys, their
# types and the actuation states. These pins hold on 1.12.1 as well: a key
# added, removed or retyped here is a contract change and moves the version.
STOP_REPORT_KEYS = {'bundle_version', 'checks_skipped', 'hook', 'issues', 'issues_count', 'status', 'version'}
VALIDATE_REPORT_KEYS = STOP_REPORT_KEYS | {'actuation', 'mode'}
ACTUATION_KEYS = {'status', 'confidence', 'reasons'}
ACTUATION_STATES = {'none', 'detected', 'not_evaluated', 'off'}


def _hook_report(script, *args, stdin=None, env=None):
    result = subprocess.run([sys.executable, str(ROOT / 'scripts' / script), *args], input=stdin,
                            capture_output=True, text=True, timeout=60, env={**os.environ, **(env or {})})
    return json.loads(result.stdout)


def _common_fields(report, hook):
    assert report['hook'] == hook and hook.startswith('ros2-engineering-skills:')
    assert report['version'] == hook_contract.CONTRACT_VERSION
    assert report['bundle_version'] is None or isinstance(report['bundle_version'], str)
    assert report['status'] in ('pass', 'fail')
    assert isinstance(report['issues'], list) and isinstance(report['issues_count'], int)
    assert isinstance(report['checks_skipped'], list)
    assert all(isinstance(note, str) for note in report['checks_skipped'])


@pytest.mark.parametrize('broken', [False, True])
def test_stop_report_keys_are_the_contract(tmp_path, broken):
    if broken:
        (tmp_path / 'launch').mkdir()
        (tmp_path / 'launch' / 'bad.launch.py').write_text('def wrong_name():\n    return None\n', encoding='utf-8')
    report = _hook_report('skill_stop_hook.py', env={'SKILL_WORKSPACE': str(tmp_path)})
    assert set(report) == STOP_REPORT_KEYS
    _common_fields(report, 'ros2-engineering-skills:stop')
    assert report['status'] == ('fail' if broken else 'pass')
    assert bool(report['issues']) is broken


def test_validate_report_keys_are_the_contract(tmp_path):
    def event(command):
        payload = {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
                   'tool_input': {'command': command}, 'cwd': str(tmp_path)}
        return _hook_report('skill_validate_hook.py', stdin=json.dumps(payload))

    reports = [
        event("ros2 topic pub /cmd_vel geometry_msgs/msg/Twist '{}'"),
        event('ros2 topic list'),
        event('ros2 service call $SRV std_srvs/srv/Trigger'),
        _hook_report('skill_validate_hook.py', '--command', 'ros2 lifecycle set /driver activate'),
        _hook_report('skill_validate_hook.py', '--command', "ros2 topic pub /cmd_vel geometry_msgs/msg/Twist '{}'",
                     env={'ROS2_SKILL_ACTUATION': 'off'}),
    ]
    seen = set()
    for report in reports:
        assert set(report) == VALIDATE_REPORT_KEYS
        _common_fields(report, report['hook'])
        assert report['mode'] in ('manual', 'event')
        actuation = report['actuation']
        assert set(actuation) == ACTUATION_KEYS
        assert actuation['status'] in ACTUATION_STATES
        assert actuation['confidence'] in (None, 'high', 'low')
        assert (actuation['confidence'] is not None) is (actuation['status'] == 'detected')
        assert isinstance(actuation['reasons'], list)
        seen.add(actuation['status'])
    assert seen == ACTUATION_STATES
    assert [report['mode'] for report in reports] == ['event'] * 3 + ['manual'] * 2


# ------------------------------------------------------------ release notes

# The release whose notes explain the installers as they are now. A later one does not have to repeat it.
INSTALLER_RELEASE = '1.13.0'


def _releases():
    """[(version, date, section)] of the dated releases in CHANGELOG.md, the newest first."""
    text = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
    return re.findall(r'^## (\d+\.\d+\.\d+) - (\d{4}-\d{2}-\d{2})\n(.*?)(?=^## |\Z)', text, re.M | re.S)


def _latest_release():
    """(summary, section) of the newest CHANGELOG release; the summary with whitespace normalized."""
    section = _releases()[0][2]
    return ' '.join(section.strip().split('\n\n', 1)[0].split()), section


def _check_heading(version, day, section):
    """The day exists, and the sentence that gives the source bundle version, if there is one, gives this version.

    A sentence that starts in another way can compare with an older version.
    """
    date.fromisoformat(day)
    given = re.search(r'(?:\A|[.:;]\s|\n\n)\s*(?:[-*]\s+)?(?:(?:This\s+is\s+)?Source\s+bundle\s+version(?:\s+is\b)?'
                      r'|The\s+source\s+bundle\s+version\s+is\b)[\W_]*v?(\d+\.\d+\.\d+)', section, re.I)
    assert given is None or given.group(1) == version, f'{given.group(1)} in the notes of {version}'


def test_release_headings_have_a_real_date_and_the_version_of_their_notes():
    for release in _releases():
        _check_heading(*release)


@pytest.mark.parametrize('version,day,text', [
    ('1.13.1', '2026-12-30', 'Source bundle version 1.13.1. It corrects documents.'),
    ('1.14.0', '2028-02-29', 'Source bundle\nversion **1.14.0**, a minor release.'),
    ('1.13.1', '2026-12-30', 'Compared with source bundle version 1.13.0, two texts change.\n'
                             'Source bundle version 1.13.1.'),
    ('1.13.1', '2026-12-30', 'This release corrects defects of 1.13.0.'),
    ('1.13.1', '2026-12-30', 'It replaces source bundle version 1.13.0. The source bundle version 1.13.0 had a bug.'),
])
def test_right_release_headings_pass(version, day, text):
    _check_heading(version, day, text)


@pytest.mark.parametrize('version,day,text', [
    ('1.13.1', '2026-02-31', 'Source bundle version 1.13.1.'), ('1.13.1', '2026-02-29', ''),
    ('1.13.1', '2026-13-01', ''),
    ('1.13.1', '2026-12-30', '\nSource bundle version 1.13.0. An audit of 1.13.1.'),
    ('1.14.0', '2026-12-30', 'A minor release. Source\nbundle version 1.13.1.'),
    *[('1.13.1', '2026-12-30', text) for text in (
        'Source bundle version is 1.13.0.', 'The source bundle version is **1.13.0**.',
        'Source bundle version v1.13.0.', 'This is source bundle version 1.13.0.',
        '### Changed\n\n- Source bundle version 1.13.0.')],
])
def test_wrong_release_headings_are_found(version, day, text):
    with pytest.raises((AssertionError, ValueError)):
        _check_heading(version, day, text)


def _excluded_by_runner():
    """{suite: distributions on which its runner excludes steps}, read from the runners.

    The reference suite excludes every gate of kind `node` on the distributions
    gate_or_skip names (tests/ros2_gate_lib.sh); the core suite leaves out the
    steps it guards with `!= <distro>` and those an `== <distro>` block marks
    `[EXCLUDED]` (tests/run_ros2_container_tests.sh).
    """
    tests = ROOT / 'tests'
    library = (tests / 'ros2_gate_lib.sh').read_text(encoding='utf-8')
    reference = set(re.findall(r'if \[\[ "\$kind" == node && "\$ROS_DISTRO" == (\w+) \]\]; then\s*\n'
                               r'\s*gate_record EXCLUDED\b', library))
    runner = (tests / 'run_ros2_container_tests.sh').read_text(encoding='utf-8')
    core = set(re.findall(r'^\s*if \[\[ "\$ROS_DISTRO" != (\w+) \]\]; then$', runner, re.M))
    for distro, block in re.findall(r'^\s*if \[\[ "\$ROS_DISTRO" == (\w+) \]\]; then$(.*?)^\s*fi$',
                                    runner, re.M | re.S):
        if '[EXCLUDED]' in block:
            core.add(distro)
    return {'core': core, 'reference': reference}


def _suites():
    """({suite: distributions of its CI job}, distributions of all jobs in ROS containers)."""
    import yaml
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'test.yml').read_text(encoding='utf-8'))
    suites, distros = {}, set()
    for job in workflow['jobs'].values():
        matrix = ((job.get('strategy') or {}).get('matrix') or {}).get('ros_distro') or ()
        distros.update(matrix)
        for step in job.get('steps', ()):
            if matrix and 'tests/run_ros2_tests.sh' in step.get('run', ''):
                suites[(step.get('env') or {}).get('ROS_TEST_SUITE', 'core')] = set(matrix)
    return suites, distros


SUITES = (('core', 'core suite'), ('reference', 'reference gate'))
REACH = r'(?:(?!\band\b)[^,;])*'
NEGATION = (r"(?:\b(?:not(?! only\b)|never|no|none|neither|nothing|nowhere|without(?= being\b)|hardly)\b|n't\b)"
            + REACH)
NOT_EXECUTED = rf'(?:{NEGATION}|\b(?:cannot|rarely|fail(?:s|ed)? to)\b{REACH})\b(?:executed|run on any)\b'
SKIPPED = (r'(?<!that )(?<!which )\b(?:is|are|was|were|has been|have been)(?: \w+)? skipped\b'
           r'|\bskipped (?:every|each|all)\b|\b(?:gate|step|suite|distribution)s? failed\b')
# The words before the result of a suite. Any other word between them, such as "never", changes what it says.
RESULT = (r'\b(?:(?:is|are|was|were|has been|have been)(?: (?:all|also|both|each|now|then|fully|successfully))?'
          r'|CI|gates?|steps?|nodes?|others?|rest) %s')


def _check_gate_summary(summary):
    # docs/RELEASING.md step 1: the summary names, for the ROS container gates,
    # the distributions executed, skipped and excluded. Each suite's sentence
    # names every distribution of its CI job once, in a clause that says what
    # the suite's runner does there: the steps that create a node excluded and
    # the others executed, or every step executed. That is read word for word.
    # In any other sentence only the few opposites above are known, not the
    # language: a contradiction in other words there is not found.
    (suites, distros), excluded = _suites(), _excluded_by_runner()
    assert distros
    assert sorted(name for name in distros if name.capitalize() not in summary) == []
    assert all(status in summary for status in ('executed', 'skipped', 'excluded'))
    assert set(suites) == set(excluded) == {'core', 'reference'}
    sentences = re.split(r'(?<=\.)\s+(?=[A-Z])', summary)
    named = '|'.join(['gate', 'suite', 'distribution', *(name.capitalize() for name in distros)])
    for sentence in sentences:
        if not re.search(named, sentence):
            continue
        for clause in re.sub(r'\([^)]*\)', '', sentence).split(';'):
            assert not re.search(NOT_EXECUTED, clause, re.I), f'not executed: {clause}'
            clause = re.sub(NEGATION, '', clause, flags=re.I)
            assert not re.search(SKIPPED, clause, re.I), f'skipped: {clause}'
            assert not re.search(r'\b(?:every|each|all|others?|rest)\b(?:(?!node)[^,;])*\b(?:is|are|was|were) '
                                 r'excluded\b', clause, re.I), f'excluded: {clause}'
    for suite, phrase in SUITES:
        assert excluded[suite] and excluded[suite] <= suites[suite], (suite, excluded[suite])
        found = [sentence for sentence in sentences if phrase in sentence]
        assert len(found) == 1, (phrase, found)
        clauses = found[0].split(';')
        for distro in sorted(suites[suite]):
            claims = [clause for clause in clauses if re.search(r'\b%s\b' % distro.capitalize(), clause)]
            assert len(claims) == 1, (suite, distro, claims)
            claim = re.sub(r' ?\([^)]*\)', '', claims[0])
            assert re.search(RESULT % r'executed\b', claim), f'{distro} without executed: {claim}'
            if distro in excluded[suite]:
                assert re.search(RESULT % r'exclude[ds]\b', claim) and 'node' in claim, (
                    f'{distro} without excluded: {claim}')
                assert not re.search(r"(?:\b(?:not|never|no|without)|n't)(?: \w+){0,2} nodes?\b", claim), claim
            else:
                assert 'exclud' not in claims[0], (suite, distro, claim)


def test_release_summary_names_the_container_gate_result_of_every_distribution():
    _check_gate_summary(_latest_release()[0])


def _gate_summary():
    """A summary with the results of the CI jobs and runners of today."""
    suites, excluded = _suites()[0], _excluded_by_runner()
    text = 'CI reports each gate as executed, skipped or excluded; a skipped or excluded distribution is not a pass.'
    for suite, phrase in SUITES:
        whole, part = (', '.join(sorted(name.capitalize() for name in names))
                       for names in (suites[suite] - excluded[suite], excluded[suite]))
        text += (f' Every step of the {phrase} is executed on {whole}; on {part} the steps that create a node are '
                 'excluded and the others are executed; none is skipped.')
    return text


@pytest.mark.parametrize('old,new,wrong', [
    ('', '', None), ('; none is skipped', '; no step is skipped and all others are executed', None),
    ('Every step of the core suite is', 'All steps of the core suite were', None),
    ('the steps that create a node are excluded', 'each step that creates a node is excluded', None),
    (' CI', ' The Gazebo test is not executed. CI', None), ('; none is skipped', '', None),
    *[(' CI', f' {text} CI', None) for text in (
        'A gate that is skipped is not a pass.', 'The gates are not only built but executed.',
        'Without hardware every gate is executed in a container.')],
    ('excluded and the others are executed', 'excluded and the others executed', None),
    ('Every step of the core suite is executed', 'CI executed every step of the core suite', None),
    ('steps that create a node are excluded', 'steps that cannot run and create a node were all excluded', None),
    *[('is executed', wrong, 'not executed|without executed') for wrong in (
        'cannot be executed', 'is rarely executed', 'failed to be executed', 'is seldom executed')],
    ('a node are excluded', 'a node are never excluded', 'without excluded'),
    ('create a node', 'create no node', 'no node'),
    ('create a node', "don't create a node", 'create a node'),
    *[(' CI', f' {text} CI', reason) for text, reason in (
        ('Every distribution has been skipped.', 'skipped'), ('CI skipped every distribution.', 'skipped'),
        ('The gates did not run on any distribution.', 'not executed'),
        ('Every reference step failed on Humble.', 'skipped'))],
    ('step of the reference gate is executed', 'step of the reference gate is never executed', 'not executed'),
    ('Every step of the core suite is executed', 'No step of the core suite is executed', 'not executed'),
    ('the others are executed', "the others aren't executed", 'not executed'),
    ('none is skipped', 'every distribution is skipped', 'skipped'),
    (' CI', ' Every distribution was skipped. CI', 'skipped'),
    ('a node are excluded and the others are executed', 'a node are executed and the others are excluded', 'excluded'),
    ('Every step of the core suite is executed', 'Every step of the core suite is excluded', 'excluded'),
    ('Jazzy', 'Iron', 'jazzy'), ('is executed on Humble', 'is executed on Humble, Rolling', 'rolling'),
])
def test_the_opposite_of_a_gate_result_is_found(old, new, wrong):
    text = ' ' + _gate_summary()
    assert old in text
    if wrong:
        with pytest.raises(AssertionError, match=wrong):
            _check_gate_summary(text.replace(old, new))
    else:
        _check_gate_summary(text.replace(old, new))


def _installer_passages():
    """(file, text) of each paragraph a reader of the installer docs sees, and of the items in the release notes.

    'CHANGELOG.md' is the release with the explanation; a newer one has its version added to that name.
    """
    releases = _releases()
    since = [version for version, _day, _section in releases].index(INSTALLER_RELEASE)
    passages = [(f'CHANGELOG.md {version}' if version != INSTALLER_RELEASE else 'CHANGELOG.md', ' '.join(item.split()))
                for version, _day, section in releases[:since + 1]
                for item in re.split(r'^- ', section, flags=re.M)]
    for name in ('README.md', CLIENT_DOC):
        passages += [(name, text) for text in paragraphs(read(name))]
    return passages


def _minimum_python():
    """The oldest Python of the copy installers. Both check a copy with python3, the interpreter of every hook."""
    found = {re.search(pattern, (ROOT / name).read_text(encoding='utf-8'), re.M).group(1) for name, pattern in (
        ('install.sh', r'^MINIMUM_PYTHON="(3\.\d+)"$'), ('install.ps1', r"^\$MinimumPython = '(3\.\d+)'$"))}
    assert len(found) == 1, found
    hooks = json.loads((ROOT / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
    assert {handler['command'].split()[0] for groups in hooks.values() for group in groups
            for handler in group['hooks']} == {'python3'}
    return found.pop()


def _wrong_about_the_runtime_check(text, minimum):
    """The sentences of a passage that contradict the installers.

    Only sentences about an installer, the runtime check or the hooks are read, whether or not they name
    the right version or interpreter. These are four facts, not an understanding of the text.
    """
    least, wrong, before = int(minimum.split('.')[1]), [], ''
    for sentence in re.split(r'(?<=[.;:])\s+', text):
        def says(pattern):
            return re.findall(pattern, sentence)
        versions = [int(minor) for minor in says(r'(?:older|earlier) than (?:Python )?3\.(\d+)')
                    + says(r'3\.(\d+)(?:\+| (?:or|and) (?:later|newer|above))')]
        versions += [int(minor) + 1 for minor in says(r'3\.(\d+) (?:or|and) (?:older|earlier|below)')]
        old = says(r'\b(?:older|earlier) (?:than |(?:versions? of )?Python|one\b)') or [
            minor for minor in says(r'\b3\.(\d+)') if int(minor) < least]
        # install.ps1 alone takes `python`, and only where there is no python3.
        fallback = (says(r'install\.ps1') and not says(r'install\.sh')
                    and re.search(r'(?:without|no|missing) `python3`|`python3` is missing', before + sentence, re.I))
        if says(r'\binstallers?\b|\binstall\.(?:sh|ps1)|\b(?:runtime|that) check\b|\bhooks?\b') and (
                [minor for minor in versions if minor != least]
                and says(r'support|requir|\bneed|\b(?:runtime|that) check\b|\bskip some\b|\bcopy\b')
                or says(r'`python`') and not fallback
                and says(r'\bcheck|\bfall|\bautomatic|\binstead\b|\bthen `python`')
                or old and says(r'(?<!not )(?<!un)\b(?:support|works?\b)')
                or old and says(r'\bhooks?\b(?:(?!\b(?:not|cannot|never)\b).)*(?<!some or )'
                                r'\b(?:all|every)\b.*\bchecks?\b')):
            wrong.append(sentence)
        before = sentence
    return wrong


def _explains_the_runtime_check(text, minimum):
    return ('with `python3`' in text and f'older than Python {minimum}' in text and 'not supported' in text
            and 'hooks skip some or all of their checks with it' in text)


def _runtime_check_problems():
    """(file, sentence) of what the documents say wrong, and (file, None) where the explanation is missing."""
    passages, minimum = _installer_passages(), _minimum_python()
    wrong = [(name, sentence) for name, text in passages for sentence in _wrong_about_the_runtime_check(text, minimum)]
    # The README may leave the explanation to the client document.
    return wrong + [(name, None) for name in ('CHANGELOG.md', CLIENT_DOC)
                    if not [text for other, text in passages if other == name and '`install.ps1`' in text
                            and _explains_the_runtime_check(text, minimum)]]


CLIENT_DOC = 'docs/CLIENT_COMPATIBILITY.md'
RUNTIME_CHECK = ('Both installers run the runtime check with `python3`. When it is older than Python 3.10, which is '
                 'not supported, the hooks skip some or all of their checks with it.')


def test_installer_docs_describe_the_runtime_check_as_the_installers_do_it():
    assert _runtime_check_problems() == []
    assert CLIENT_DOC in linked_files(read('README.md'))


def _change(monkeypatch, name, old, new):
    """Reading *name* gives *new* for *old*, or with *new* as a last paragraph when *old* is None."""
    original = Path.read_text

    def changed(path, *args, **kwargs):
        text = original(path, *args, **kwargs)
        if path != ROOT / name:
            return text
        if old is None:
            return f'{text}\n\n{new}\n'
        result, count = re.subn(r'\s+'.join(map(re.escape, old.split())), lambda _match: new, text)
        assert count, old
        return result
    monkeypatch.setattr(Path, 'read_text', changed)


@pytest.mark.parametrize('name,old,new,found', [
    *[(name, *case) for name in ('CHANGELOG.md', CLIENT_DOC) for case in (
        ('check with `python3`', 'check with `python`', '`python`'),
        ('older than Python 3.10', 'older than Python 3.9', '3.9'),
        ('which is not supported', 'which also works', 'works'),
        ('hooks skip some or all of their checks', 'hooks run all of their checks', 'run all'),
        ('check with `python3`', 'check with `python3`, then `python`', 'then `python`'),
        ('which is not supported,', '', None))],
    *[('README.md', None, *case) for case in (
        (RUNTIME_CHECK.replace('python3', 'python'), '`python`'),
        (RUNTIME_CHECK.replace('3.10', '3.9'), '3.9'),
        (RUNTIME_CHECK.replace('python3', 'python').replace('3.10', '3.9'), '`python`'),
        (RUNTIME_CHECK.replace('python3', 'python').replace('3.10', '3.9'), '3.9'),
        ('`install.sh` and `install.ps1` run the runtime check with `python`.', '`python`'),
        ('The installers also support Python 3.9.', '3.9'), ('The installers need Python 3.9 or newer.', '3.9'),
        ('The installers support older versions of Python.', 'older versions'),
        ('The installers do not support Python 3.10 and older.', '3.10 and older'),
        ('With an older Python, the hooks run every check.', 'every check'),
        ('If `python3` fails, the installers automatically use `python`.', 'automatically'))],
])
def test_a_wrong_claim_about_the_runtime_check_is_found_in_the_document(monkeypatch, name, old, new, found):
    _change(monkeypatch, name, old, new)
    assert [where for where, sentence in _runtime_check_problems()
            if where == name and (sentence is None if found is None else found in (sentence or ''))]


@pytest.mark.parametrize('name,old,new', [
    ('README.md', None, RUNTIME_CHECK), ('README.md', None, RUNTIME_CHECK.replace(' ', '\n')),
    ('README.md', None, 'Without `python3`, `install.ps1` checks the copy with `python` 3.10 or later.'),
    ('README.md', None, 'Python 3.9 and older are not supported by the installers.'),
    ('README.md', None, 'With an older Python, the hooks do not run all of their checks.'),
    ('README.md', None, 'The installer supports replacing an older installation.'),
    ('README.md', None, 'For the installer, activate the environment, then use `python`.'),
    ('README.md', None, 'Ubuntu 20.04 came with Python 3.8, and `python` works in a virtual environment.'),
    ('README.md', None, f'<!-- {RUNTIME_CHECK.replace("3.10", "3.9")} -->'),
    (CLIENT_DOC, 'Both run that check with', '\n\nBoth `install.sh` and `install.ps1` run that check with'),
])
def test_a_right_or_unrelated_statement_about_python_passes(monkeypatch, name, old, new):
    _change(monkeypatch, name, old, new)
    assert _runtime_check_problems() == []


@pytest.mark.parametrize('item,found', [
    ('The documents are clearer.', []), (RUNTIME_CHECK, []),
    (RUNTIME_CHECK.replace('3.10', '3.9'), ['3.9']), ('The installers also support Python 3.9.', ['3.9']),
])
def test_a_later_release_need_not_explain_the_installers_but_may_not_be_wrong(monkeypatch, item, found):
    version, day, _section = _releases()[0]
    _change(monkeypatch, 'CHANGELOG.md', f'## {version} - {day}',
            f'## 99.0.0 - 2099-01-01\n\nSource bundle version 99.0.0.\n\n- {item}\n\n## {version} - {day}\n')
    problems = _runtime_check_problems()
    assert [name for name, _sentence in problems] == ['CHANGELOG.md 99.0.0'] * len(found)
    assert all(words in sentence for words, (_name, sentence) in zip(found, problems))
    # The explanation is still read where it is.
    _change(monkeypatch, 'CHANGELOG.md', 'older than Python 3.10', 'older than Python 3.9')
    assert 'CHANGELOG.md' in [name for name, _sentence in _runtime_check_problems()]


def _wrong_about_verify():
    """[(file, text)] of the passages about these keys that leave out a fact or contradict one, later releases too."""
    # tests/test_portable_installer.py: --verify accepts them in a field it does
    # not check, and refuses an empty path or an object where a string or a
    # digest belongs (`"installer": {"": 1}`, a file-table value `{"": 1}`).
    found = [(name, text) for name, text in _installer_passages()
             if 'ConvertFrom-Json' in text and '`--verify`' in text]
    assert {'CHANGELOG.md', CLIENT_DOC} <= {name for name, _text in found}
    return [(name, text) for name, text in found
            if 'a field it does not check' not in text or 'where it expects a string or a digest' not in text
            or 'unless the file table has an empty path' in text
            or re.search(r'`--verify` (?:refuses|rejects)[^.,]* a field it does not check', text)]


def test_installer_docs_say_what_verify_does_with_the_keys_convertfrom_json_refuses():
    assert _wrong_about_verify() == []


@pytest.mark.parametrize('item,right', [
    ('The `--verify` option is described more clearly.', True),
    ('`--verify` accepts a key that `ConvertFrom-Json` refuses in a field it does not check, and refuses it where it '
     'expects a string or a digest.', True),
    ('`--verify` accepts every key that `ConvertFrom-Json` refuses.', False),
])
def test_a_later_release_may_not_be_wrong_about_verify(monkeypatch, item, right):
    version, day, _section = _releases()[0]
    _change(monkeypatch, 'CHANGELOG.md', f'## {version} - {day}',
            f'## 99.0.0 - 2099-01-01\n\nSource bundle version 99.0.0.\n\n- {item}\n\n## {version} - {day}\n')
    assert [name for name, _text in _wrong_about_verify()] == ([] if right else ['CHANGELOG.md 99.0.0'])


def test_release_notes_and_the_reference_agree_on_the_runtime_image_build_tools():
    from tests.test_reference_examples_5d import _BASE_HAS_BUILD_TOOLS, _dockerfiles, _image_variant, _stages
    stages = [_stages(block.code) for block in _dockerfiles('deployment.md')]
    has_tools = {_BASE_HAS_BUILD_TOOLS.get(_image_variant(found[-1]['image'])) for found in stages if len(found) >= 2}
    assert has_tools
    _summary, section = _latest_release()
    for bullet in (' '.join(item.split()) for item in re.split(r'^- ', section, flags=re.M)[1:]):
        if 'runtime image' not in bullet:
            continue
        if re.search(r'\bno build tools\b', bullet):
            assert has_tools == {False}, bullet
        if re.search(r'\b(?:contains|has) build tools\b', bullet):
            assert True in has_tools, bullet


# Kinds of command that 1.12.1 passed and that are reported as not evaluated
# since 1.13.0, so that `ask` asks for them, with the words that name each kind
# in docs/CLIENT_COMPATIBILITY.md.
NEWLY_ASKED = (
    ("launch-helper ros2 topic pub /cmd_vel geometry_msgs/msg/Twist '{}'", "a program outside the hook's tables"),
    ('ros2 service call /ctl/set_parameters rcl_interfaces/srv/SetParameters "$REQ"',
     'a service request that cannot be read'),
    ('ros2 service call --stdin /test/get_config rcl_interfaces/srv/SetParameters',
     'a service request that cannot be read'),
    ('ros2 service call /dashboard_client/power_on std_srvs/srv/Trigger',
     'a service call whose name has an action verb'),
    ('ros2 param load /ctl params.yaml', '`ros2 param load`'),
    ("ros2 topic pub /enable std_msgs/msg/Bool '{data: true}'", 'a `Bool` published to a name with an action verb'),
    ("ros2 topic pub --frobnicate /chatter std_msgs/msg/String '{}'", 'an unrecognized ros2 option'),
    ('trap "$CLEANUP" EXIT; ros2 topic echo /odom --once',
     'a `trap` action or a `coproc` whose command name is known only at run time'),
    ('coproc "$CMD"; ros2 topic list',
     'a `trap` action or a `coproc` whose command name is known only at run time'),
    ('sg dialout -c "$CMD"; ros2 topic list', 'where `sg` reads its group or its command'),
    ('sg "$GROUP" -c \'ros2 topic list\'', 'where `sg` reads its group or its command'),
    ('env -S "python3 $NODE"; ros2 topic list', 'an `env -S` string that holds a run-time part or a backslash'),
    ("env -S 'python3 \\_node'; ros2 topic list", 'an `env -S` string that holds a run-time part or a backslash'),
    ('ros2 run --prefix "$DEBUGGER" my_pkg my_node', 'a `ros2 run --prefix` with a run-time part'),
    ('ros2 control load_controller --set-state "$STATE" jtc', 'a `--set-state` of `ros2 control load_controller`'),
)


@pytest.mark.parametrize('command,kind', NEWLY_ASKED)
def test_client_compatibility_lists_each_kind_of_command_ask_now_asks(command, kind):
    report = _hook_report('skill_validate_hook.py', '--command', command, env={'ROS2_SKILL_ACTUATION': 'ask'})
    assert report['actuation']['status'] == 'not_evaluated', report['actuation']
    paragraphs = [' '.join(p.split()) for p in
                  (ROOT / 'docs' / 'CLIENT_COMPATIBILITY.md').read_text(encoding='utf-8').split('\n\n')]
    found = [p for p in paragraphs if 'also asks where these commands used to pass' in p]
    assert len(found) == 1
    listed = re.split(r'(?<=\.) (?=[A-Z])', found[0])[0]
    assert kind in listed, listed
