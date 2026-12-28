"""R24: the domain-ID ranges in multi-robot.md follow from the RTPS port formula.

The safe sets are computed, not copied: a domain is usable when all its ports
fit in 16 bits, and clear of the OS ephemeral range when none of the ports for
participant 0 fall inside it.
"""

import re

from tests.doc_fences import REFERENCES

# RTPS well-known ports: PB 7400 + DG 250 * domain, offsets d0 0, d1 10, d2 1,
# d3 11, PG 2 per participant (ROS 2 docs About-Domain-ID.rst, humble = jazzy,
# L32-34 and L71-72).
PB, DG, PG, OFFSETS = 7400, 250, 2, (0, 10, 1, 11)
# Ephemeral ranges from About-Domain-ID.rst L49-50 (Linux) and L56-57/L63-64.
EPHEMERAL = {'Linux': (32768, 60999), 'macOS and Windows': (49152, 65535)}


def ports(domain, participant=0):
    base = PB + DG * domain
    return [base + OFFSETS[0], base + OFFSETS[2],
            base + OFFSETS[1] + PG * participant, base + OFFSETS[3] + PG * participant]


def max_domain():
    return max(d for d in range(1000) if max(ports(d)) <= 65535)


def clear_domains(system):
    low, high = EPHEMERAL[system]
    return {d for d in range(max_domain() + 1) if not any(low <= p <= high for p in ports(d))}


def max_processes(domain, system='Linux'):
    low = EPHEMERAL[system][0]
    return max(p for p in range(200) if max(ports(domain, p)) < low) + 1


def _ranges(text):
    found = set()
    for a, b in re.findall(r'(\d+)-(\d+)', text):
        found |= set(range(int(a), int(b) + 1))
    return found


def domain_claims(text):
    flat = ' '.join(text.split())
    sentence = next(s for s in re.split(r'(?<=\.) ', flat) if 'ephemeral' in s or 'Linux' in s)
    linux = re.search(r'are ([\d\- and]+?) on Linux', sentence) or re.search(r'([\d\- and]+?) on Linux', sentence)
    other = re.search(r'([\d\-]+) on macOS', sentence)
    highest = re.search(r'(\d+) is the highest ID', flat)
    procs = re.search(r'domain (\d+) on Linux, at most (\d+) processes', flat)
    return {
        'Linux': _ranges(linux.group(1)) if linux else None,
        'macOS and Windows': _ranges(other.group(1)) if other else None,
        'highest': int(highest.group(1)) if highest else None,
        'processes': (int(procs.group(1)), int(procs.group(2))) if procs else None,
    }


def _paragraph():
    text = (REFERENCES / 'multi-robot.md').read_text(encoding='utf-8')
    return next(p for p in text.split('\n\n') if p.startswith('Limitation:') and 'domain' in p)


class TestDomainIdRanges:
    def test_ranges_match_the_port_formula(self):
        claims = domain_claims(_paragraph())
        assert claims['Linux'] == clear_domains('Linux')
        assert claims['macOS and Windows'] == clear_domains('macOS and Windows')
        assert claims['highest'] == max_domain() == 232
        domain, count = claims['processes']
        assert count == max_processes(domain)

    def test_formula_reproduces_the_upstream_table(self):
        assert clear_domains('Linux') == set(range(0, 102)) | set(range(215, 233))
        assert clear_domains('macOS and Windows') == set(range(0, 167))
        assert max_processes(101) == 54

    def test_rule_flags_the_old_linux_range(self):
        old = ('Limitation: ROS 2 restricts domain IDs to 0-101 on Linux and 0-166 on macOS/Windows '
               '(the raw DDS maximum is 232).')
        assert domain_claims(old)['Linux'] != clear_domains('Linux')
