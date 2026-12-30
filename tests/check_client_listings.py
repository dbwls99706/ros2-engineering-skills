#!/usr/bin/env python3
"""Judge what a client printed about this skill; the CI steps run the client and save its output.

usage: check_client_listings.py claude PLUGIN_LIST_JSON PLUGIN_DETAILS
       check_client_listings.py gemini SKILLS_LIST SKILL_MD|absent
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVENTS = {'SessionStart', 'PreToolUse', 'Stop'}


def _need(condition, problem):
    if not condition:
        raise ValueError(problem)


def skill_name(root=ROOT):
    return re.search(r'^name:\s*(\S+)\s*$', (root / 'SKILL.md').read_text(encoding='utf-8'), re.M).group(1)


def _inventory(details, kind):
    """The names in the one `<kind> (<count>)  a, b  (note)` line of `claude plugin details`."""
    rows = re.findall(rf'^[ \t]*{kind} \((\d+)\)(.*)$', details, re.M)
    _need(len(rows) == 1, f'{len(rows)} inventory lines for {kind}')
    count, names = rows[0]
    names = [name.strip() for name in re.sub(r'\s\(.*\)\s*$', '', names).split(',') if name.strip()]
    _need(len(names) == int(count), f'{kind}: {count} counted, {names} named')
    return sorted(names)


def check_claude(listing, details, root=ROOT):
    """`claude plugin list --json` and `plugin details` show the plugin of *root*, enabled and complete."""
    manifest = json.loads((root / '.claude-plugin/plugin.json').read_text(encoding='utf-8'))
    declared = json.loads((root / 'hooks/hooks.json').read_text(encoding='utf-8'))['hooks']
    plugin = f"{manifest['name']}@inline"
    entries = [entry for entry in json.loads(listing) if entry.get('id') == plugin]
    _need(len(entries) == 1, f'{len(entries)} entries with the id {plugin}')
    entry = entries[0]
    _need(entry.get('enabled') is True, f'{plugin} is not enabled')
    _need(not entry.get('errors'), f"{plugin} loaded with errors: {entry.get('errors')}")
    _need(entry.get('version') == manifest['version'], f"version {entry.get('version')}, not {manifest['version']}")
    _need(Path(entry.get('installPath') or '/').resolve() == root.resolve(),
          f"loaded from {entry.get('installPath')}, not {root}")
    _need(re.findall(r'^[ \t]*Source:[ \t]*(.*\S)', details, re.M) == [plugin], f'the details are not of {plugin}')
    _need(_inventory(details, 'Skills') == [skill_name(root)], 'wrong skills')
    events = _inventory(details, 'Hooks')
    _need(events == sorted(declared) and EVENTS <= set(events), f'wrong hook events: {events}')


def check_gemini(listing, expected, name=None):
    """`gemini skills list` has one entry for the skill, enabled, at the path *expected*; or none for 'absent'."""
    name = name or skill_name()
    # An entry is "name [Enabled]", then its description, which can have several lines, and its location.
    parts = re.split(r'^[ \t]*(\S.*?)[ \t]+\[(Enabled|Disabled)\].*$', listing, flags=re.M)
    entries = list(zip(parts[1::3], parts[2::3], parts[3::3]))
    _need(entries or re.search(r'^No skills discovered\.', listing, re.M), 'this is not a list of skills')
    if expected == 'absent':
        _need(name not in listing, f'{name} is listed before its installation')
        return
    found = [(state, body) for listed, state, body in entries if listed == name]
    _need(len(found) == 1, f'{len(found)} entries for {name}')
    state, body = found[0]
    _need(state == 'Enabled', f'{name} is not enabled')
    locations = re.findall(r'^[ \t]*Location:[ \t]*(.*\S)', body, re.M)
    _need([Path(location) for location in locations] == [Path(expected)], f'{name} is at {locations}, not {expected}')


def main(argv):
    if len(argv) != 3 or argv[0] not in ('claude', 'gemini'):
        sys.exit(__doc__)
    client, first, second = argv
    text = Path(first).read_text(encoding='utf-8')
    try:
        if client == 'claude':
            check_claude(text, Path(second).read_text(encoding='utf-8'))
        else:
            check_gemini(text, second)
    except ValueError as error:
        sys.exit(f'{client}: {error}')
    print(f'{client}: as expected')


if __name__ == '__main__':
    main(sys.argv[1:])
