"""R14: what the references say about the discovery variables, per release.

Statements are split into (distribution, status) claims and compared with a
fact table taken from rcl at the release tags.
"""

import re

from tests.doc_fences import REFERENCES, fences

DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')
# ROS_LOCALHOST_ONLY: rcl 5.3.14 localhost.c reads it (Humble); rcl 9.2.12 init.c
# L157-176 warns "deprecated but still honored" (Jazzy); rcl CHANGELOG "Removed
# deprecated localhost_only (#1169)" at 10.1.5 L149 (Kilted), also 10.4.6 and 10.6.3.
LOCALHOST_ONLY = {'humble': 'supported', 'jazzy': 'deprecated', 'kilted': 'removed',
                  'lyrical': 'removed', 'rolling': 'removed'}
# ROS_AUTOMATIC_DISCOVERY_RANGE: rcl discovery_options.c exists at 9.2.12 and 10.1.5,
# not at 5.3.14; an unset variable selects SUBNET. The Jazzy tutorial
# (Improved-Dynamic-Discovery.rst L33-41) defines the four values; OFF ignores
# ROS_STATIC_PEERS; SYSTEM_DEFAULT leaves the middleware's own settings.
RANGE_VALUES = {'LOCALHOST', 'SUBNET', 'OFF', 'SYSTEM_DEFAULT'}
RANGE_DEFAULT = 'SUBNET'
RANGE_DISTROS = {'jazzy', 'kilted', 'lyrical', 'rolling'}


def _names(text):
    found = [d for d in DISTROS if re.search(r'\b%s\b' % d, text, re.I)]
    if re.search(r'\bJazzy\+', text):
        found = sorted(set(found) | {'jazzy', 'kilted', 'lyrical', 'rolling'}, key=DISTROS.index)
    return found


def status_claims(text):
    """{distro: status} from text that names releases with removed/deprecated/plain status."""
    claims = {}
    for part in re.split(r'(?<=[.;)])\s+|;\s*|\(\s*|,\s*(?=removed|deprecated)', ' '.join(text.split())):
        names = _names(part)
        if not names:
            continue
        if re.search(r'removed|no effect', part, re.I):
            status = 'removed'
        elif re.search(r'deprecat', part, re.I):
            status = 'deprecated'
        else:
            status = 'supported'
        for name in names:
            claims.setdefault(name, status)
    return claims


def localhost_only_statements():
    deployment = (REFERENCES / 'deployment.md').read_text(encoding='utf-8')
    row = next(line for line in deployment.splitlines() if line.startswith('| `ROS_LOCALHOST_ONLY`'))
    purpose = row.split('|')[2]
    found = [('deployment.md table', purpose)]
    match = re.search(r'\*\*`ROS_LOCALHOST_ONLY` by release:\*\*(.*?)\n\n', deployment, re.S)
    if match:
        found.append(('deployment.md by release', match.group(1)))
    bullet = re.search(r'^- Limit (?:DDS )?discovery scope.*?(?=^- |\Z)', deployment, re.M | re.S)
    if bullet:
        found.append(('deployment.md performance list', bullet.group(0).partition('ROS_LOCALHOST_ONLY')[2]))
    note = re.search(r'\*\*Note:\*\*[^\n]*ROS_LOCALHOST_ONLY[^\n]*', deployment)
    if note:
        found.append(('deployment.md note', note.group(0)))
    for fence in fences('bash', files=['communication.md', 'deployment.md']):
        lines = fence.code.splitlines()
        for index, line in enumerate(lines):
            if line.startswith('export ROS_LOCALHOST_ONLY'):
                comment = []
                for previous in reversed(lines[:index]):
                    if not previous.startswith('#'):
                        break
                    comment.insert(0, previous.lstrip('# '))
                found.append((fence.where, ' '.join(comment)))
    return found


class TestLocalhostOnly:
    def test_every_statement_matches_rcl(self):
        statements = localhost_only_statements()
        assert len(statements) >= 3
        for where, text in statements:
            claims = status_claims(text)
            assert claims, (where, text)
            wrong = {d: s for d, s in claims.items() if LOCALHOST_ONLY[d] != s}
            assert not wrong, (where, wrong, text)

    def test_rule_flags_the_old_note(self):
        claims = status_claims('`ROS_LOCALHOST_ONLY` is deprecated in Jazzy+ but still works.')
        assert claims['kilted'] == 'deprecated' != LOCALHOST_ONLY['kilted']


def range_examples():
    """{value: comment} for the ROS_AUTOMATIC_DISCOVERY_RANGE examples in deployment.md."""
    for fence in fences('bash', files=['deployment.md']):
        values = re.findall(r'^export ROS_AUTOMATIC_DISCOVERY_RANGE=(\w+)', fence.code, re.M)
        if len(values) >= 4:
            examples, comment = {}, []
            for line in fence.code.splitlines():
                if line.startswith('#'):
                    comment.append(line.lstrip('# '))
                elif line.startswith('export ROS_AUTOMATIC_DISCOVERY_RANGE='):
                    examples[line.split('=', 1)[1].split()[0]] = ' '.join(comment)
                    comment = []
            return examples
    return None


class TestDiscoveryRange:
    def test_values_and_their_semantics(self):
        examples = range_examples()
        assert set(examples) == RANGE_VALUES
        defaults = {value for value, comment in examples.items() if 'default' in comment.lower()}
        assert defaults == {RANGE_DEFAULT}
        # OFF ignores static peers: a comment that offers peers for OFF contradicts rcl.
        off = examples['OFF'].lower()
        assert 'peer' not in off or 'ignored' in off
        assert 'no restriction' not in examples['SYSTEM_DEFAULT'].lower()

    def test_section_names_the_first_release(self):
        text = (REFERENCES / 'deployment.md').read_text(encoding='utf-8')
        heading = re.search(r'^### Discovery range control \(([^)]*)\)', text, re.M).group(1)
        assert set(_names(heading.split(';')[0])) == RANGE_DISTROS
        assert 'not in Humble' in heading

    def test_zenoh_reads_none_of_the_variables(self):
        # Improved-Dynamic-Discovery.rst (jazzy) L25 sends rmw_zenoh users to its own
        # configuration; rmw_zenoh_cpp has no reader for these variables.
        for name in ('deployment.md', 'communication.md'):
            text = ' '.join((REFERENCES / name).read_text(encoding='utf-8').split())
            assert re.search(r'rmw_zenoh_cpp`? (reads none of these variables|;)|do not apply to `rmw_zenoh_cpp`',
                             text), name
