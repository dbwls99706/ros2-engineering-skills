#!/usr/bin/env python3
"""What the three hook reports share: the contract version and the bundle version.

`version` in a hook report is the version of the report contract. It changes
only when the report changes. `bundle_version` is the release of this skill
that produced the report, read from SKILL.md, so a report says which installed
copy wrote it. Neither read can make a hook fail: a value that cannot be read
is None.

The workspace report also says, in `checks_skipped`, when it does not cover
the whole workspace. PARTIAL_NOTES are the words of those notes, so that the
adapter can tell a partial report from a whole one without a new field.
"""

import json
import re
from pathlib import Path

CONTRACT_VERSION = '1.10.0'
# Claude Code tools whose PreToolUse calls the hook must see: the shell tools
# Bash and PowerShell (tools-reference: "Match `Bash|PowerShell` in hooks
# that inspect shell commands"; PowerShell is on by default on Windows for
# claude.ai and Console accounts and opt-in on Linux, macOS and WSL) and the
# file tools whose content is checked. MultiEdit, pwsh and cmd in
# hooks/hooks.json are compatibility aliases, not required.
# docs/sources.json `claude-tools-reference`, `claude-hooks-matcher`.
PRE_TOOL_USE_TOOLS = ('Bash', 'Edit', 'Write', 'NotebookEdit', 'PowerShell')
# A note in checks_skipped that contains one of these says the result is partial.
PARTIAL_NOTES = ('time limit reached', 'more than ', 'could not be read or parsed',
                 'further findings are not listed')
_SEMVER = re.compile(r'\d+\.\d+\.\d+')
_FRONTMATTER = re.compile(r'\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)', re.S)
_METADATA_VERSION = re.compile(
    r'^metadata:[ \t]*\r?\n(?:[ \t]+.*\r?\n)*?[ \t]+version:[ \t]*["\']?([^"\'\s#]+)["\']?[ \t]*(?:#.*)?$', re.M)


def bundle_version(root=None):
    """The release in SKILL.md metadata, else in .claude-plugin/plugin.json, else None.

    *root* is the skill directory, by default the one this file is in. PyYAML
    is not needed: the hooks run without it.
    """
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    try:
        with open(root / 'SKILL.md', encoding='utf-8') as handle:
            text = handle.read(64 * 1024)
        block = _FRONTMATTER.match(text)
        found = _METADATA_VERSION.search(block.group(1) + '\n') if block else None
        if found and _SEMVER.fullmatch(found.group(1)):
            return found.group(1)
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    try:
        value = json.loads((root / '.claude-plugin' / 'plugin.json').read_text(encoding='utf-8'))['version']
        if isinstance(value, str) and _SEMVER.fullmatch(value):
            return value
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        pass
    return None


# A directory of one of these names holds code a workspace takes from
# elsewhere (vendored libraries, imported dependencies). Its findings are
# still reported, apart from the workspace's own, and a limit on how many
# findings are listed leaves them out first.
EXTERNAL_DIRS = frozenset(('third_party', 'thirdparty', 'third-party', '3rdparty', '3rd_party', 'vendor',
                           'vendored', 'external', 'externals', 'extern', 'deps'))


def is_external(file):
    """True when the workspace-relative *file* lies in a directory EXTERNAL_DIRS names."""
    if not isinstance(file, str):
        return False
    return any(part.lower() in EXTERNAL_DIRS for part in file.replace('\\', '/').split('/')[:-1])


def is_partial(notes):
    """True when a note of a workspace report says that the report does not cover everything."""
    return any(isinstance(note, str) and any(word in note for word in PARTIAL_NOTES) for note in notes)
