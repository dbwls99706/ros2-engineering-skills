"""R12: the `ros2 topic info -v` sample in debugging.md is judged with the RMW rule.

The sample is parsed into endpoints; rmw_dds_common's compatibility check
decides which pair is incompatible, and the "mismatch" marker must sit on the
field that the rule names. GIDs are checked against RMW_GID_STORAGE_SIZE.
"""

import re

from tests.doc_fences import REFERENCES, fences

# rmw_dds_common src/qos.cpp qos_profile_check_compatible: the only reliability
# error is a BEST_EFFORT publisher with a RELIABLE subscription (1.6.0 L100-103,
# 3.1.1/5.0.0/6.0.0 L113-116, 6.1.3 L123-126); the only durability error is a
# VOLATILE publisher with a TRANSIENT_LOCAL subscription (same function).
INCOMPATIBLE = {
    'Reliability': {('BEST_EFFORT', 'RELIABLE')},
    'Durability': {('VOLATILE', 'TRANSIENT_LOCAL')},
}
# rmw/include/rmw/types.h RMW_GID_STORAGE_SIZE: 24u in 6.1.4 (Humble, L42),
# 16u in 7.3.4 (Jazzy, L44) and 7.11.4 (Rolling, L45).
GID_BYTES = {'humble': 24, 'jazzy': 16, 'kilted': 16, 'lyrical': 16, 'rolling': 16}
DEBUGGING = 'debugging.md'


def parse_endpoints(text):
    """[{'type', 'gid', 'qos': {field: value}, 'marked': {field}}] from `topic info -v` output."""
    endpoints = []
    for block in re.split(r'\n(?=Node name:)', text):
        kind = re.search(r'^Endpoint type: (\w+)', block, re.M)
        if not kind:
            continue
        gid = re.search(r'^GID: (\S+)', block, re.M)
        qos, marked = {}, set()
        for field, value, rest in re.findall(r'^  ([A-Z][\w ()]*?): (\S+)(.*)$', block, re.M):
            qos[field] = value
            if 'mismatch' in rest:
                marked.add(field)
        endpoints.append({'type': kind.group(1), 'gid': gid.group(1) if gid else None,
                          'qos': qos, 'marked': marked})
    return endpoints


def incompatible_fields(publisher, subscription):
    return {field for field, pairs in INCOMPATIBLE.items()
            if (publisher['qos'].get(field), subscription['qos'].get(field)) in pairs}


def _samples():
    found = [fence for fence in fences(None, files=[DEBUGGING]) if 'Endpoint type:' in fence.code]
    assert found, 'no ros2 topic info -v sample in debugging.md'
    return found


class TestQosSample:
    def test_mismatch_marker_matches_the_rmw_rule(self):
        for fence in _samples():
            endpoints = parse_endpoints(fence.code)
            publishers = [e for e in endpoints if e['type'] == 'PUBLISHER']
            subscriptions = [e for e in endpoints if e['type'] == 'SUBSCRIPTION']
            assert publishers and subscriptions, fence.where
            expected = set()
            for subscription in subscriptions:
                for publisher in publishers:
                    expected |= incompatible_fields(publisher, subscription)
            marked = set().union(*(e['marked'] for e in subscriptions))
            assert marked == expected, (fence.where, marked, expected)
            assert not any(e['marked'] for e in publishers), fence.where

    def test_gids_have_a_released_storage_size(self):
        for fence in _samples():
            for endpoint in parse_endpoints(fence.code):
                gid = endpoint['gid']
                # rclpy topic_endpoint_info.py: '.'.join(format(x, '02x') ...) (3.3.22 L161, 7.1.13 L183)
                assert re.fullmatch(r'[0-9a-f]{2}(\.[0-9a-f]{2})*', gid), (fence.where, gid)
                assert len(gid.split('.')) in set(GID_BYTES.values()), (fence.where, gid)

    def test_prose_rules_match_the_rmw_rule(self):
        text = ' '.join((REFERENCES / DEBUGGING).read_text(encoding='utf-8').split())
        claims = []
        for pub, sub in re.findall(r'publisher is `(\w+)` and subscriber is `(\w+)`, no messages', text):
            claims.append(((pub, sub), False))
        for pub, sub in re.findall(r'\(`(\w+)` publisher, `(\w+)` subscriber\) is compatible', text):
            claims.append(((pub, sub), True))
        assert claims
        for pair, compatible in claims:
            assert (pair not in INCOMPATIBLE['Reliability']) == compatible, (pair, compatible)

    def test_gid_size_claim_matches_rmw(self):
        text = ' '.join((REFERENCES / DEBUGGING).read_text(encoding='utf-8').split())
        claims = re.findall(r'(\d+) bytes on (Humble|Jazzy)', text)
        assert {distro.lower(): int(size) for size, distro in claims} == {'humble': 24, 'jazzy': 16}

    def test_rule_flags_the_reversed_sample(self):
        old = ('Node name: a\nEndpoint type: PUBLISHER\nGID: 01.02\nQoS profile:\n  Reliability: RELIABLE\n'
               '\nNode name: b\nEndpoint type: SUBSCRIPTION\nGID: 01.03\nQoS profile:\n'
               '  Reliability: BEST_EFFORT         <- mismatch!\n')
        publisher, subscription = parse_endpoints(old)
        assert incompatible_fields(publisher, subscription) == set() != subscription['marked']
