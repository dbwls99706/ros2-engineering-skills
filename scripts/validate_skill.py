#!/usr/bin/env python3
"""Read-only checks for this repository's portable skill and client adapters.

These are packaging checks, not a claim that any client invoked the skill.
Requires PyYAML for YAML parsing; --help works without third-party packages.
"""

import argparse
from datetime import date
import ipaddress
import json
from pathlib import Path, PurePosixPath
import re
import sys
from urllib.parse import unquote, urlsplit

FIELDS = {'name', 'description', 'license', 'compatibility', 'metadata',
          'allowed-tools'}
# Claude Code hook matchers (hooks reference, "Matcher patterns"): "*", "" or
# no matcher match every tool; one made only of these characters is a list of
# exact names split on | or , ; anything else is an unanchored JavaScript
# regular expression. docs/sources.json `claude-hooks-matcher`.
EXACT_MATCHER = re.compile(r'[A-Za-z0-9_\- ,|]*')
NAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*\Z')
# Codex reads "$" and the longest run of these characters as the name of a skill
# (codex-rs/skills/src/mentions.rs), so one of them after a name makes another name.
AFTER_MENTION = r'(?![A-Za-z0-9_:-])'
FRONTMATTER = re.compile(r'\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)', re.S)


def split_frontmatter(text):
    """Return (frontmatter object, body) for SKILL.md text."""
    match = FRONTMATTER.match(text)
    if not match:
        raise ValueError('SKILL.md must start with YAML frontmatter')
    return yaml_object(match.group(1)), text[match.end():]


def skill_frontmatter(path):
    """Parse the YAML frontmatter of a SKILL.md file with the validator's loader."""
    return split_frontmatter(Path(path).read_text(encoding='utf-8'))[0]


def pyyaml():
    """The yaml module; ValueError when there is none that can be used."""
    try:
        import yaml
        yaml.SafeLoader  # a plain directory named yaml on the path can be imported too
    except (ImportError, AttributeError) as exc:
        raise ValueError('PyYAML is required: python -m pip install -r '
                         'requirements.txt') from exc
    return yaml


def yaml_object(text):
    yaml = pyyaml()

    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(loader, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError('YAML keys must be unique strings')
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    UniqueLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        value = yaml.load(text, Loader=UniqueLoader)
    except yaml.YAMLError as exc:
        raise ValueError('Invalid YAML: ' + str(exc)) from exc
    except ValueError:
        raise  # this loader's own words ('YAML keys must be unique strings')
    except Exception as exc:  # noqa: BLE001 - PyYAML building a value (!!bool maybe: KeyError)
        # The words source_encoding.load_yaml uses (tests/test_workspace_units.py):
        # this module does not import it, the installers import this module.
        raise ValueError('YAML value that cannot be read: ' + type(exc).__name__) from exc
    if not isinstance(value, dict):
        raise ValueError('Expected a YAML object')
    return value


def json_object(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON key: ' + key)
            result[key] = value
        return result

    def constant(value):  # NaN, Infinity and -Infinity: Python reads them, other JSON readers do not
        raise ValueError('Nonstandard JSON value: ' + value)
    result = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique, parse_constant=constant)
    if not isinstance(result, dict):
        raise ValueError('Expected a JSON object: ' + str(path))
    return result


def bundled_file(root, relative):
    """Reject absolute, traversal, and escaping symlink references."""
    if not isinstance(relative, str):
        raise ValueError('Bundle reference must be a string')
    relative = unquote(relative.split('#', 1)[0])
    path = PurePosixPath(relative)
    if (not relative or '\\' in relative or path.is_absolute()
            or '..' in path.parts or urlsplit(relative).scheme):
        raise ValueError('Unsafe bundle reference: ' + relative)
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root.resolve()) or not candidate.is_file():
        raise ValueError('Missing or escaping bundle file: ' + relative)
    return candidate


DUE_SOON_DAYS = 14

# A host name: labels of any script, without the characters that end a host or cannot stand in one (WHATWG URL).
_LABEL = r'[^\s\x00-\x1f\x7f"#%/:<>?@\[\\\]^`{|}.]+'
_HOST_AND_PORT = re.compile(r'(?:\[[^][]*\]|[^][:]*)(?::[0-9]+)?')
_HOST = re.compile(_LABEL + r'(?:\.' + _LABEL + r')*\.?')


def is_https_url(text):
    """Whether text is an absolute HTTPS URL with a host and a usable port. Nothing is fetched."""
    if re.search(r'[\s\x00-\x1f\x7f]', text):
        return False  # urlsplit drops tabs, line breaks and leading blanks without a word
    try:
        url = urlsplit(text)
        host = url.hostname
        if url.scheme != 'https' or not host or url.port == 0 or not _HOST_AND_PORT.fullmatch(
                url.netloc.rpartition('@')[2]):
            return False
        if '[' in url.netloc:
            return ipaddress.ip_address(host).version == 6
        if host.rstrip('.').rpartition('.')[2].isdecimal():
            return ipaddress.ip_address(host.rstrip('.')).version == 4
    except ValueError:
        return False
    return _HOST.fullmatch(host) is not None


def check_sources(root, today):
    """Check the registry structure and return its review-date findings.

    Structural defects raise ValueError and are errors in every mode: a bad or
    future review date, a window that ends before it starts, a URL that
    is not a valid HTTPS URL, a duplicate id, or a missing covered file. A
    review that is merely past its date is returned rather than raised, so every
    overdue entry is reported and the caller decides whether that fails the run.
    """
    registry = json_object(bundled_file(root, 'docs/sources.json'))
    entries = registry.get('sources')
    if not isinstance(entries, list) or not entries:
        raise ValueError('Source registry is empty')
    seen = set()
    overdue, due_soon = [], []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('Source entry must be an object')
        key = entry.get('id')
        if not isinstance(key, str) or not key or key in seen:
            raise ValueError('Source ids must be nonempty and unique')
        seen.add(key)
        if not isinstance(entry.get('url'), str):
            raise ValueError('Source URL must be a string: ' + key)
        if not is_https_url(entry['url']):
            raise ValueError('Source must use a valid HTTPS URL: ' + key)
        try:
            reviewed = date.fromisoformat(entry['reviewed_on'])
            due = date.fromisoformat(entry['review_after'])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('Source review dates must be ISO dates: ' + key) from exc
        if reviewed > today or due <= reviewed:
            raise ValueError('Source review is future-dated or overdue: ' + key)
        covers = entry.get('covers')
        if not isinstance(covers, list) or not covers:
            raise ValueError('Source must identify covered files: ' + key)
        for target in covers:
            bundled_file(root, target)
        if today > due:
            overdue.append(key)
        elif (due - today).days <= DUE_SOON_DAYS:
            due_soon.append(key)
    return {'reviewed': len(entries), 'overdue': overdue, 'due_soon': due_soon}


# Regular-expression syntax that Python's re accepts and JavaScript's RegExp
# (no flags) rejects or reads another way: the escapes \A, \Z, \z, \a, \N and
# \U; the groups (?flags), (?P...), (?#...), (?>...) and (?(...); a
# possessive quantifier such as `*+`; the quantifier `{,n}`, which is text in
# JavaScript; a class that starts with `]`, which in JavaScript is the empty
# class `[]` or `[^]`; and a quantifier after a lookaround group, which
# JavaScript refuses after a lookbehind and accepts after a lookahead only
# through its web-compatibility grammar.
_PYTHON_ESCAPES = 'AZzaNU'
_PYTHON_GROUPS = 'aiLmsux-P#>('
_QUANTIFIER = re.compile(r'\{(\d*)(,?)(\d*)\}')


def python_only_syntax(pattern):
    """Whether Python's re would read *pattern* differently from JavaScript's RegExp."""
    i, n, quantifier = 0, len(pattern), False
    groups, lookaround = [], False  # open groups (True for a lookaround)
    while i < n:
        char, after = pattern[i], pattern[i + 1:i + 2]
        follows_quantifier, quantifier = quantifier, False
        follows_lookaround, lookaround = lookaround, False
        if follows_lookaround:
            match = _QUANTIFIER.match(pattern, i)
            if char in '*+?' or (match and match.group(1)):
                return True
        if char == '\\':
            if after and after in _PYTHON_ESCAPES:
                return True
            i += 2
        elif char == '[':
            i += 2 if after == '^' else 1
            if pattern[i:i + 1] == ']':
                return True
            while i < n and pattern[i] != ']':
                if pattern[i] == '\\' and pattern[i + 1:i + 2] and pattern[i + 1] in _PYTHON_ESCAPES:
                    return True
                i += 2 if pattern[i] == '\\' else 1
            i += 1
        elif char == '(' and after == '?':
            if pattern[i + 2:i + 3] and pattern[i + 2] in _PYTHON_GROUPS:
                return True
            groups.append(pattern[i + 2:i + 3] in ('=', '!')
                          or pattern[i + 2:i + 4] in ('<=', '<!'))
            i += 2
        elif char == '(':
            groups.append(False)
            i += 1
        elif char == ')':
            lookaround = bool(groups) and groups.pop()
            i += 1
        elif char == '+' and follows_quantifier:
            return True
        elif char == '{':
            match = _QUANTIFIER.match(pattern, i)
            if match and match.group(2) and not match.group(1):
                return True
            quantifier = bool(match and match.group(1))
            i = match.end() if match and quantifier else i + 1
        else:
            quantifier = char in '*+?'
            i += 1
    return False


def matched_tools(matcher, tools):
    """The names in *tools* that a hook *matcher* selects, or None when Python cannot tell.

    The client tests a regular expression with JavaScript's
    RegExp.prototype.test. It is evaluated here with Python's re only when
    both engines read it the same way: a pattern with syntax that only Python
    has or reads its own way (python_only_syntax), and one that Python
    rejects, such as a JavaScript named group, is not guessed at.
    """
    if matcher is None or matcher in ('', '*'):
        return set(tools)
    if not isinstance(matcher, str):
        return None
    if EXACT_MATCHER.fullmatch(matcher):
        names = {part.strip() for part in re.split(r'[|,]', matcher)}
        return {tool for tool in tools if tool in names}
    if python_only_syntax(matcher):
        return None
    try:
        pattern = re.compile(matcher)
    except re.error:
        return None
    return {tool for tool in tools if pattern.search(tool)}


def required_pre_tool_use_tools():
    """hook_contract.PRE_TOOL_USE_TOOLS of the scripts next to this file."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import hook_contract
    finally:
        sys.path.pop(0)
    return hook_contract.PRE_TOOL_USE_TOOLS


def check_pre_tool_use_matchers(groups, errors, warnings):
    """The PreToolUse groups together must select every required tool.

    A narrower matcher silently turns off the destructive-command and
    actuation checks for the tools it leaves out.
    """
    required = required_pre_tool_use_tools()
    covered, unknown = set(), False
    for group in groups:
        names = matched_tools(group.get('matcher'), required)
        if names is None:
            unknown = True
        else:
            covered |= names
    missing = [tool for tool in required if tool not in covered]
    if missing and unknown:
        warnings.append('PreToolUse matcher is not evaluable in Python; tool coverage not checked')
    elif missing:
        errors.append('PreToolUse matcher does not cover: ' + ', '.join(missing))


def validate(root, installed=False, sources=False, today=None, portable=False,
             overdue='error'):
    root = Path(root).absolute()
    errors, warnings = [], []
    metrics = {}
    try:
        text = bundled_file(root, 'SKILL.md').read_text(encoding='utf-8')
        meta, body = split_frontmatter(text)
        if set(meta) - FIELDS:
            raise ValueError('Nonportable frontmatter fields: '
                             + ', '.join(sorted(set(meta) - FIELDS)))
        name = meta.get('name')
        if not isinstance(name, str) or not 1 <= len(name) <= 64 or not NAME.fullmatch(name):
            raise ValueError('Skill name must be 1-64 lowercase kebab-case characters')
        if root.name != name:
            (errors if installed else warnings).append(
                'Installed directory name must match skill name: ' + name)
        for field, limit, required in (('description', 1024, True),
                                       ('compatibility', 500, False)):
            value = meta.get(field)
            if (required or field in meta) and (
                not isinstance(value, str) or not value.strip() or len(value) > limit
            ):
                raise ValueError(field + ' must be a nonempty string <= ' + str(limit))
        for field in ('license', 'allowed-tools'):
            if field in meta and (not isinstance(meta[field], str) or not meta[field].strip()):
                raise ValueError(field + ' must be a nonempty string')
        custom = meta.get('metadata', {})
        if not isinstance(custom, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in custom.items()
        ):
            raise ValueError('metadata must map strings to strings')
        # Optional in the Agent Skills specification. The installer records it.
        if not custom.get('version', '').strip():
            errors.append('Repository policy: metadata.version in SKILL.md must be a nonempty string')
        if not body.strip():
            raise ValueError('Skill instructions are empty')
        metrics.update(lines=len(text.splitlines()), body_bytes=len(body.encode('utf-8')))
        if metrics['lines'] > 500:
            errors.append('Repository policy: SKILL.md exceeds 500 lines')
        if metrics['body_bytes'] > 24000:
            warnings.append('Large skill body; review against the recommended 5000-token '
                            'budget with the target tokenizer (bytes are not tokens)')
        refs = set(re.findall(r'`((?:references|scripts|docs)/[^`\s]+\.(?:md|py|json))`', body))
        for link in re.findall(r'\[[^\]]*\]\(([^)]+)\)', body):
            if not urlsplit(link).scheme and not link.startswith('#'):
                refs.add(link)
        for relative in refs:
            bundled_file(root, relative)
        metrics['referenced_files'] = len(refs)
        bundled_file(root, 'LICENSE')
        if not portable:
            plugin = json_object(bundled_file(root, '.claude-plugin/plugin.json'))
            market = json_object(bundled_file(root, '.claude-plugin/marketplace.json'))
            if plugin.get('name') != 'ros2-engineering':
                errors.append('Unexpected Claude plugin name')
            entries = market.get('plugins')
            if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
                raise ValueError('Marketplace must contain exactly one plugin entry')
            # Before the comparisons, for which two missing versions are the same.
            for field, manifest in (('version in .claude-plugin/plugin.json', plugin),
                                    ('plugins[0].version in .claude-plugin/marketplace.json', entries[0])):
                version = manifest.get('version')
                if not isinstance(version, str) or not version.strip():
                    errors.append(field + ' must be a nonempty string')
            if plugin.get('version') != custom.get('version'):
                errors.append('Plugin and skill versions differ')
            # Root SKILL.md and hooks/hooks.json use default plugin discovery.
            if 'skills' in plugin or 'hooks' in plugin:
                errors.append('Do not duplicate default root skill or hooks registration')
            if (entries[0].get('name') != plugin.get('name')
                    or entries[0].get('version') != plugin.get('version')
                    or entries[0].get('source') != './'):
                errors.append('Marketplace entry does not match the local plugin')
            hooks = json_object(bundled_file(root, 'hooks/hooks.json')).get('hooks')
            if not isinstance(hooks, dict) or set(hooks) != {'SessionStart', 'PreToolUse', 'Stop'}:
                raise ValueError('Expected SessionStart, PreToolUse and Stop hook groups')
            for event, groups in hooks.items():
                if not isinstance(groups, list) or not groups:
                    raise ValueError('Missing hook groups: ' + event)
                for group in groups:
                    if not isinstance(group, dict) or not isinstance(group.get('hooks'), list):
                        raise ValueError('Invalid hook group: ' + event)
                    if not group['hooks']:
                        raise ValueError('Empty hook group: ' + event)
                    for hook in group['hooks']:
                        # -B keeps __pycache__ out of a provenance-tracked
                        # installation; the pre-1.7.1 form is still accepted.
                        expected = {
                            'python3 -B "${CLAUDE_PLUGIN_ROOT}/scripts/claude_hook.py" ' + event,
                            'python3 "${CLAUDE_PLUGIN_ROOT}/scripts/claude_hook.py" ' + event,
                        }
                        # Any other field changes when or how the handler runs:
                        # `if` narrows it to one permission rule (and on Stop or
                        # SessionStart turns it off), `async` keeps it from
                        # blocking, `args` replaces the shell command.
                        if (not isinstance(hook, dict) or hook.get('type') != 'command'
                                or hook.get('command') not in expected
                                or set(hook) - {'type', 'command', 'timeout'}):
                            raise ValueError('Unexpected hook command: ' + event)
                        timeout = hook.get('timeout')
                        if type(timeout) not in (int, float) or not 0 < timeout <= 600:
                            raise ValueError('Invalid hook timeout: ' + event)
            check_pre_tool_use_matchers(hooks['PreToolUse'], errors, warnings)
            for script in ('claude_hook.py', 'skill_workspace_hook.py', 'workspace_checks.py',
                           'skill_validate_hook.py', 'skill_stop_hook.py', 'hook_contract.py',
                           'source_encoding.py'):
                bundled_file(root, 'scripts/' + script)
        config = yaml_object(bundled_file(root, 'agents/openai.yaml').read_text(encoding='utf-8'))
        interface = config.get('interface')
        if not isinstance(interface, dict):
            raise ValueError('Codex interface metadata is missing')
        for field in ('display_name', 'short_description', 'default_prompt'):
            if not isinstance(interface.get(field), str) or not interface[field].strip():
                raise ValueError('Codex interface.' + field + ' is empty')
        if not re.search(r'\$' + name + AFTER_MENTION, interface['default_prompt']):
            errors.append('Codex default_prompt must mention $' + name + ' as a separate name: '
                          'a letter, digit, "_", "-" or ":" right after it makes it another name')
        policy = config.get('policy')
        if not isinstance(policy, dict) or type(policy.get('allow_implicit_invocation')) is not bool:
            errors.append('Codex invocation policy must use a Boolean')
        if sources:
            if overdue not in ('error', 'warn'):
                raise ValueError('overdue must be "error" or "warn"')
            dates = check_sources(root, today or date.today())
            metrics.update(sources_reviewed=dates['reviewed'],
                           sources_overdue=len(dates['overdue']),
                           sources_due_soon=len(dates['due_soon']))
            # Only the maintainer can clear an overdue review by rereading the
            # source, so a pull request may report it without failing on it.
            # The weekly review and the release gate keep the default.
            (errors if overdue == 'error' else warnings).extend(
                'Source review is future-dated or overdue: ' + key
                for key in dates['overdue'])
            warnings.extend('Source review is due within %d days: %s' % (DUE_SOON_DAYS, key)
                            for key in dates['due_soon'])
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        errors.append(str(exc))  # RuntimeError: a link loop, up to Python 3.12
    return {'status': 'fail' if errors else 'pass', 'scope': 'static packaging only',
            'errors': errors, 'warnings': warnings, 'metrics': metrics}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument('--installed', action='store_true', help='enforce the installation directory name')
    parser.add_argument('--check-sources', action='store_true', help='check source review dates, not remote contents')
    parser.add_argument('--portable', action='store_true',
                        help='validate knowledge-only installation without Claude plugin files')
    parser.add_argument('--overdue', choices=('error', 'warn'), default='error',
                        help='with --check-sources: how a review past its date is reported; '
                             'structural registry defects are errors in both modes')
    args = parser.parse_args(argv)
    if args.root:
        report = validate(Path(args.root), args.installed, args.check_sources, portable=args.portable,
                          overdue=args.overdue)
    else:  # Path('') is the current directory, which nobody asked about
        report = {'status': 'fail', 'scope': 'static packaging only',
                  'errors': ['--root needs a path, not an empty value'], 'warnings': [], 'metrics': {}}
    print(json.dumps(report, indent=2))
    return int(report['status'] == 'fail')


if __name__ == '__main__':
    sys.exit(main())
