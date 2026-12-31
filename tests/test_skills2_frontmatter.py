"""Validate Agent Skills metadata and Claude Code plugin packaging."""

import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

from tests.doc_markdown import parts, read, source_versions
from tests.test_skill_contract import bundle as contract_bundle  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SKILL_MD = ROOT / 'SKILL.md'
PLUGIN_JSON = ROOT / '.claude-plugin' / 'plugin.json'
MARKETPLACE_JSON = ROOT / '.claude-plugin' / 'marketplace.json'
HOOKS_JSON = ROOT / 'hooks' / 'hooks.json'

ALLOWED_FIELDS = {
    'name', 'description', 'license', 'allowed-tools', 'metadata',
    'compatibility',
}
FORBIDDEN_LEGACY_FIELDS = {
    'context', 'classification', 'category', 'version',
    'deprecation-risk', 'hooks', 'evals',
}


def _parse_frontmatter():
    content = SKILL_MD.read_text(encoding='utf-8')
    match = re.match(r'^---\n(.*?)\n---', content, re.DOTALL)
    assert match is not None, 'SKILL.md must start with YAML frontmatter'
    metadata = yaml.safe_load(match.group(1))
    assert isinstance(metadata, dict)
    return metadata


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        assert key not in result, f'Duplicate JSON key: {key}'
        result[key] = value
    return result


def _load_json(path):
    with path.open('r', encoding='utf-8') as handle:
        return json.load(handle, object_pairs_hook=_reject_duplicate_keys)


class TestAgentSkillsMetadata:
    def test_only_standard_fields_are_top_level(self):
        metadata = _parse_frontmatter()
        assert set(metadata) <= ALLOWED_FIELDS
        assert not (set(metadata) & FORBIDDEN_LEGACY_FIELDS)

    def test_required_fields(self):
        metadata = _parse_frontmatter()
        assert metadata['name'] == 'ros2-engineering-skills'
        assert isinstance(metadata['description'], str)
        assert 1 <= len(metadata['description']) <= 1024
        assert metadata['license'] == 'Apache-2.0'

    def test_installed_directory_matches_skill_name(self, tmp_path):
        # Clients resolve a skill by its directory name, so the installer
        # must produce (and only accept) a directory named like SKILL.md. The
        # source checkout itself may live under any name.
        sys.path.insert(0, str(ROOT / 'scripts'))
        try:
            import install_skill
        finally:
            sys.path.pop(0)
        name = _parse_frontmatter()['name']
        assert install_skill.NAME == name
        result = install_skill.install(ROOT, tmp_path / name, dry_run=True)
        assert Path(result['target']).name == name
        with pytest.raises(ValueError, match='named ' + name):
            install_skill.install(ROOT, tmp_path / 'skill', dry_run=True)

    def test_compatibility_is_bounded(self):
        compatibility = _parse_frontmatter()['compatibility']
        assert isinstance(compatibility, str)
        assert len(compatibility) <= 500
        assert 'Python 3.10' in compatibility

    def test_custom_metadata_is_string_mapping(self):
        metadata = _parse_frontmatter()['metadata']
        assert isinstance(metadata, dict)
        assert metadata['author'] == 'dbwls99706'
        assert re.fullmatch(r'\d+\.\d+\.\d+', metadata['version'])
        assert all(isinstance(key, str) for key in metadata)
        assert all(isinstance(value, str) for value in metadata.values())


class TestPluginPackaging:
    def test_manifests_and_hooks_exist(self):
        for path in (PLUGIN_JSON, MARKETPLACE_JSON, HOOKS_JSON):
            assert path.is_file(), f'Missing packaging file: {path}'

    def test_plugin_manifest(self):
        plugin = _load_json(PLUGIN_JSON)
        assert plugin['name'] == 'ros2-engineering'
        assert plugin['displayName'] == 'ROS 2 Engineering'
        assert plugin['license'] == 'Apache-2.0'
        assert plugin['repository'].endswith('/ros2-engineering-skills')
        assert plugin['author']['email'] == 'yujinhong3@gmail.com'

    def test_root_skill_uses_default_plugin_discovery(self):
        plugin = _load_json(PLUGIN_JSON)
        assert 'skills' not in plugin
        assert SKILL_MD.is_file()
        assert not (ROOT / 'skills').exists()

    def test_marketplace_points_at_plugin_root(self):
        marketplace = _load_json(MARKETPLACE_JSON)
        assert marketplace['name'] == 'ros2-engineering-skills'
        assert len(marketplace['plugins']) == 1
        entry = marketplace['plugins'][0]
        assert entry['name'] == 'ros2-engineering'
        assert entry['source'] == './'
        assert entry['category'] == 'development'

    def test_hook_schema_and_scripts(self):
        config = _load_json(HOOKS_JSON)['hooks']
        assert set(config) == {'SessionStart', 'PreToolUse', 'Stop'}
        for event, groups in config.items():
            assert isinstance(groups, list) and groups
            for group in groups:
                assert isinstance(group.get('hooks'), list)
                for hook in group['hooks']:
                    assert hook['type'] == 'command'
                    assert 0 < hook['timeout'] <= 600
                    command = hook['command']
                    assert '${CLAUDE_PLUGIN_ROOT}' in command
                    script = command.split('/scripts/', 1)[1].split('.py', 1)[0]
                    assert (ROOT / 'scripts' / f'{script}.py').is_file(), (
                        f'{event} references a missing script: {script}.py'
                    )


def release_headings(changelog):
    """[(version, date or None)] of the visible release headings; ValueError for a heading that is none.

    `Unreleased` may stand first. Every heading counts, so that no other spelling is passed over.
    """
    found = []
    for index, (title, _text) in enumerate(parts(changelog, 2)[1:]):
        if title == 'Unreleased' and index == 0:
            continue
        match = re.fullmatch(r'(\d+\.\d+\.\d+)(?: - (\d{4}-\d{2}-\d{2}))?', title)
        if match is None:
            raise ValueError(f'not a release heading: {title}')
        if match[2]:
            date.fromisoformat(match[2])
        if match[1] in [version for version, _day in found]:
            raise ValueError(f'version {match[1]} has two headings')
        found.append((match[1], match[2]))
    if not found or found[0][1] is None:
        raise ValueError('the newest release has no date')
    return found


class TestVersionConsistency:
    def _hook_version(self, script, tmp_path, extra_args=()):
        result = subprocess.run(
            [sys.executable, str(ROOT / 'scripts' / script), *extra_args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)},
            timeout=10,
        )
        assert result.stdout, result.stderr
        report = json.loads(result.stdout)
        return str(report['version']), report['bundle_version']

    def test_all_bundle_release_surfaces_match(self):
        skill_version = str(_parse_frontmatter()['metadata']['version'])
        with (ROOT / 'evals' / 'eval.yaml').open(
                'r', encoding='utf-8') as handle:
            eval_version = str(yaml.safe_load(handle)['version'])
        plugin_version = str(_load_json(PLUGIN_JSON)['version'])
        marketplace_version = str(
            _load_json(MARKETPLACE_JSON)['plugins'][0]['version'])
        versions = {
            skill_version,
            eval_version,
            plugin_version,
            marketplace_version,
        }
        assert re.fullmatch(r'\d+\.\d+\.\d+', skill_version)
        assert versions == {skill_version}
        assert release_headings(read('CHANGELOG.md'))[0][0] == skill_version
        assert source_versions(read('README.md')) == [skill_version]

    RELEASES = '# Changelog\n\n## 1.2.3 - 2026-01-02\n\nText.\n\n## 1.2.2 - 2026-01-01\n\n## 1.0.0\n'

    @pytest.mark.parametrize('added', ['', '## Unreleased\n\n### Fixed\n\n'])
    def test_release_headings_are_read(self, added):
        text = self.RELEASES.replace('## 1.2.3', added + '## 1.2.3')
        assert release_headings(text) == [('1.2.3', '2026-01-02'), ('1.2.2', '2026-01-01'), ('1.0.0', None)]

    @pytest.mark.parametrize('old, new', [
        ('## 1.2.3 - 2026-01-02', '## 1.2.3 - 2026-02-30'), ('## 1.2.3 - 2026-01-02', '## 1.2.3 - 2026-13-01'),
        ('## 1.2.3 - 2026-01-02', '## 1.2.3'), ('## 1.2.3', '## [1.3.0] - 2026-01-03\n\n## 1.2.3'),
        ('## 1.2.3', '## v1.3.0 - 2026-01-03\n\n## 1.2.3'), ('## 1.2.3', '## Version 1.3.0 - 2026-01-03\n\n## 1.2.3'),
        ('## 1.0.0', '## 1.2.3 - 2025-01-01\n\n## 1.0.0'), ('## 1.0.0', '## Unreleased\n\n## 1.0.0'),
        ('## 1.2.2 - 2026-01-01', '## 1.2.2 (2026-01-01)'), (RELEASES, '# Changelog\n'),
    ])
    def test_a_heading_that_is_no_release_is_refused(self, old, new):
        with pytest.raises(ValueError):
            release_headings(self.RELEASES.replace(old, new))

    @pytest.mark.parametrize('hidden', [
        '<!--\n## 1.3.0 - 2026-01-03\n-->', '```text\n## 1.3.0 - 2026-01-03\n```', '~~~\n## 1.3.0 - 2026-01-03\n~~~'])
    def test_a_heading_that_is_not_shown_is_no_release(self, hidden):
        assert release_headings(self.RELEASES.replace('## 1.2.3', hidden + '\n\n## 1.2.3'))[0][0] == '1.2.3'

    @pytest.mark.parametrize('readme, seen', [
        ('Source version: **1.2.3** ([release notes](CHANGELOG.md#123---2026-01-01))', ['1.2.3']),
        ('Text.\n\nThe source version is in the notes. Source\nversion:   1.2.3.\n', ['1.2.3']),
        ('**Source version:** [1.2.3](CHANGELOG.md) <!-- Source version: **1.2.2** -->', ['1.2.3']),
        ('Source version: **1.2.2** <!-- Source version: **1.2.3** -->', ['1.2.2']),
        ('<!--\nSource version: **1.2.3**\n-->\n', []),
        ('```text\nSource version: **1.2.3**\n```\n', []),
        ('Source version: **1.2.3**\n\n## Notes\n\nSource version: **1.2.2**\n', ['1.2.3', '1.2.2']),
        ('Source version: **1.2.3-rc1**', ['1.2.3-rc1']),
        ('Source version: **1.2.30**', ['1.2.30']),
        ('<p title="Source version: 1.2.3">Text</p>', []),
    ])
    def test_only_the_visible_source_version_counts(self, readme, seen):
        assert source_versions(readme) == seen

    def test_hook_report_versions_are_independent_but_consistent(self, tmp_path):
        hook_versions = {
            self._hook_version('skill_workspace_hook.py', tmp_path),
            self._hook_version('skill_stop_hook.py', tmp_path),
            self._hook_version(
                'skill_validate_hook.py', tmp_path,
                extra_args=('--command', 'ros2 topic list')),
        }
        assert len(hook_versions) == 1
        hook_version, bundle_version = next(iter(hook_versions))
        assert re.fullmatch(r'\d+\.\d+\.\d+', hook_version)
        # The contract version is the module's; the bundle version is the release in SKILL.md.
        sys.path.insert(0, str(ROOT / 'scripts'))
        try:
            import hook_contract
        finally:
            sys.path.pop(0)
        assert hook_version == hook_contract.CONTRACT_VERSION
        assert bundle_version == str(_parse_frontmatter()['metadata']['version'])


class TestSkillSizeBudget:
    def test_skill_md_under_500_lines(self):
        line_count = len(SKILL_MD.read_text(encoding='utf-8').splitlines())
        assert line_count <= 500

    def test_quick_cli_reference_remains_external(self):
        skill = SKILL_MD.read_text(encoding='utf-8')
        debugging = (ROOT / 'references' / 'debugging.md').read_text(
            encoding='utf-8')
        skill_commands = (
            'ros2 node list', 'ros2 topic info', 'ros2 service list',
            'ros2 action list', 'ros2 param list', 'ros2 interface show',
            'ros2 control list_controllers', 'ros2 lifecycle list',
            'ros2 bag record', 'ros2 bag play',
        )
        assert sum(command in skill for command in skill_commands) <= 2
        assert 'Quick CLI reference' in debugging
        required = (
            'ros2 node list', 'ros2 topic info /topic_name -v',
            'ros2 lifecycle list', 'ros2 bag play my_bag --clock',
        )
        for command in required:
            assert command in debugging


class TestFrontmatterValues:
    """A value PyYAML fails to build is a validation error, not a traceback."""

    @pytest.mark.parametrize('text,error', [
        pytest.param('metadata:\n  version: !!bool maybe\n', 'KeyError', id='bool-maybe'),
        pytest.param('reviewed: !!timestamp garbage\n', 'AttributeError', id='timestamp-garbage'),
    ])
    def test_frontmatter_value_that_cannot_build_is_a_value_error(self, text, error):
        sys.path.insert(0, str(ROOT / 'scripts'))
        try:
            import validate_skill
        finally:
            sys.path.pop(0)
        with pytest.raises(ValueError) as raised:
            validate_skill.yaml_object(text)
        assert str(raised.value) == 'YAML value that cannot be read: ' + error

    @pytest.mark.parametrize('text,message', [
        ('a: 1\na: 2\n', 'YAML keys must be unique strings'),
        ('? [a]\n: 1\n', 'YAML keys must be unique strings'),
        ('a: [unclosed\n', 'Invalid YAML: '),
    ])
    def test_own_yaml_errors_keep_their_wording(self, text, message):
        sys.path.insert(0, str(ROOT / 'scripts'))
        try:
            import validate_skill
        finally:
            sys.path.pop(0)
        with pytest.raises(ValueError) as raised:
            validate_skill.yaml_object(text)
        assert str(raised.value).startswith(message)

    def test_validate_cli_reports_frontmatter_value_that_cannot_build(self, request):
        root = request.getfixturevalue('contract_bundle')
        skill = root / 'SKILL.md'
        skill.write_text(skill.read_text(encoding='utf-8').replace(
            'license: Apache-2.0', 'license: !!timestamp garbage'), encoding='utf-8')
        result = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'scripts' / 'validate_skill.py'), '--root', str(root)],
            capture_output=True, text=True, timeout=60)
        assert result.returncode == 1 and 'Traceback' not in result.stderr
        report = json.loads(result.stdout)
        assert report['status'] == 'fail'
        assert any('YAML value that cannot be read' in error for error in report['errors'])
