"""Packaging contracts tested with isolated synthetic bundles and bad inputs."""

from datetime import date
import json
from pathlib import Path

import pytest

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
