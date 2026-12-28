"""R17: the identity each tool shows, and per-message GIDs, match upstream output.

Table rows in runtime-provenance.md are parsed into (tool, shown value) pairs and
compared with the strings the tools print at their release tags.
"""

import re

from tests.doc_fences import REFERENCES

# geometry2 tags 0.25.24 (Humble), 0.36.23 (Jazzy), 0.41.10, 0.45.12, 0.47.0:
#  tf2_ros/src/transform_listener.cpp  authority "Authority undetectable" (L75 / L111 / L89)
#  tf2_ros_py/tf2_ros/transform_listener.py  who = 'default_authority' (L131/L136, L151/L156)
#  tf2_tools/view_frames.py  'Broadcaster: ' + the Python listener's authority (L117-L129)
#  tf2_ros/src/tf2_monitor.cpp  "<no authority available>" (L72, L89 in 0.47.0)
TOOL_OUTPUT = {
    'cpp_listener': 'Authority undetectable',
    'py_listener': 'default_authority',
    'view_frames': 'default_authority',
    'tf2_monitor': '<no authority available>',
}
# rclpy MessageInfo publisher_gid: absent in 3.3.22 and 7.1.13 and 9.1.0; present from
# 9.1.1 (subscription.cpp, 9.1.8 L182-199), 10.0.12 and 11.1.0. rclcpp::MessageInfo
# exposes the rmw message info in 16.0.23 (message_info.hpp L43) and later.
RCLPY_GID = {'humble': False, 'jazzy': False, 'kilted': True, 'lyrical': True, 'rolling': True}


def tool_of(text):
    if 'view_frames' in text:
        return 'view_frames'
    if 'tf2_monitor' in text:
        return 'tf2_monitor'
    if 'C++' in text and 'TransformListener' in text:
        return 'cpp_listener'
    if 'Python' in text and 'listener' in text.lower():
        return 'py_listener'
    return None


def shown_pairs(text):
    """(tool, value) pairs: authority table rows and failure rows naming a tool and a placeholder."""
    pairs = []
    for line in text.splitlines():
        if not line.startswith('|'):
            continue
        cells = [c.strip() for c in line.strip('|').split('|')]
        values = re.findall(r'`"?(Authority undetectable|default_authority|<no authority available>)"?`', line)
        if not values:
            continue
        if len(cells) == 2 and tool_of(cells[0]):
            pairs.append((tool_of(cells[0]), values[0]))
            continue
        for clause in re.split(r'[,;:]\s+', ' '.join(cells)):
            value = re.search(r'(Authority undetectable|default_authority|<no authority available>)', clause)
            tool = tool_of(clause) or tool_of(cells[0])
            if value and tool:
                pairs.append((tool, value.group(1)))
    return pairs


def gid_claims(text):
    """{distro: available} for rclpy publisher_gid from the message-info bullet."""
    flat = ' '.join(text.split())
    bullet = re.search(r'Each received message carries the sending endpoint.s GID(.*?)(?= - |$)', flat)
    claims = {}
    if not bullet:
        return claims
    rclpy_part = bullet.group(1).split('rclpy', 1)[1] if 'rclpy' in bullet.group(1) else ''
    for clause in re.split(r'\s+\u2014\s+|;\s+|(?<=\.)\s+', rclpy_part):
        available = not re.search(r'\b(do not|does not|never|no)\b', clause)
        for distro in RCLPY_GID:
            if re.search(r'\b%s\b' % distro, clause, re.I):
                claims.setdefault(distro, set()).add(available)
    return {distro: values.pop() if len(values) == 1 else None for distro, values in claims.items()}


def _provenance():
    return (REFERENCES / 'runtime-provenance.md').read_text(encoding='utf-8')


class TestToolIdentity:
    def test_every_shown_value_is_what_the_tool_prints(self):
        pairs = shown_pairs(_provenance())
        assert {tool for tool, _ in pairs} >= {'cpp_listener', 'view_frames', 'tf2_monitor'}
        assert all(TOOL_OUTPUT[tool] == value for tool, value in pairs), pairs

    def test_rule_flags_the_old_failure_row(self):
        old = ('| `view_frames` broadcaster says nothing useful | ROS 2 stores `"Authority undetectable"` '
               '— there is no per-transform publisher identity | Use `ros2 topic info /tf -v` instead |')
        assert ('view_frames', 'Authority undetectable') in shown_pairs(old)


class TestMessageGid:
    def test_rclpy_gid_availability_matches_the_releases(self):
        claims = gid_claims(_provenance())
        assert set(claims) == set(RCLPY_GID), claims
        assert claims == RCLPY_GID

    def test_endpoint_is_not_presented_as_node_or_authentication(self):
        flat = ' '.join(_provenance().split())
        bullet = re.search(r'Each received message carries.*?(?= - |$)', flat).group(0)
        assert re.search(r'does not prove which node or process', bullet)
        assert 'not authentication' in bullet
