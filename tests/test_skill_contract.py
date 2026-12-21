"""Packaging contracts tested with isolated synthetic bundles and bad inputs."""

from datetime import date
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from scripts import hook_contract
from scripts import validate_skill as contract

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


@pytest.mark.parametrize('field,value', [('review_after', '2026-09-06'),
                                         ('reviewed_on', '2026-09-08'), ('reviewed_on', 'bad'),
                                         ('id', ''), ('url', 'http://example.com'), ('covers', [])])
def test_bad_source_registry(bundle, field, value):
    change(bundle, 'docs/sources.json', lambda d: d['sources'][0].update({field: value}))
    assert contract.validate(bundle, sources=True, today=TODAY)['status'] == 'fail'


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
