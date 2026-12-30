"""Pin the 5b Tier B gates: literal limits inside the 5b budget, correct kinds, packages.

A gate that creates a node must be declared `node` (EXCLUDED on Rolling, where the
middleware does not load in the test image); a `tool` gate must not create one.
"""

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
GATES = ROOT / 'tests/reference_gates/5b-control-safety.sh'
PACKAGES = ROOT / 'tests/ros2_reference_packages.txt'
BUDGET = 270          # 5b share of the reference suite, seconds
PER_GATE_OVERHEAD = 25  # 10 s kill grace + 15 s start/teardown (tests/test_ros2_ci.py)
CHECKERS = [('5b-control-mock', 'node', 'tests/check_reference_5b_control.py'),
            ('5b-safety-runtime', 'node', 'tests/check_reference_5b_safety.py'),
            ('5b-static', 'tool', 'tests/check_reference_5b_static.py')]


def declared():
    gates = []
    for line in GATES.read_text().splitlines():
        match = re.match(r'^gate_or_skip\s+(\S+)\s+(node|tool)\s+(\d+)\s+python3\s+"\$ROOT/(\S+)"$', line)
        if line.startswith('gate_or_skip'):
            assert match, line
            gates.append((match.group(1), match.group(2), int(match.group(3)), ROOT / match.group(4)))
    return gates


def creates_node(path, seen=None):
    """True when the checker, or a local module it imports, starts rclpy or `ros2 run`."""
    seen = seen or set()
    if path in seen:
        return False
    seen.add(path)
    text = path.read_text()
    if re.search(r'rclpy\.init\(|\'ros2\', \'run\'', text):
        return True
    for module in re.findall(r'^from tests\.(\w+) import', text, re.M):
        if creates_node(ROOT / 'tests' / (module + '.py'), seen):
            return True
    return False


def test_5b_gates_start_the_checker_they_are_named_for():
    assert sorted((name, kind, checker.relative_to(ROOT).as_posix())
                  for name, kind, _, checker in declared()) == CHECKERS


def test_5b_gates_fit_their_budget():
    gates = declared()
    assert len(gates) == len(CHECKERS)
    assert sum(limit + PER_GATE_OVERHEAD for _, _, limit, _ in gates) <= BUDGET


def test_5b_gate_kinds_match_what_the_checkers_start():
    for name, kind, _, checker in declared():
        assert checker.is_file(), name
        assert (kind == 'node') is creates_node(checker), (name, kind)


def test_5b_checker_packages_are_listed():
    text = PACKAGES.read_text()
    assert '# 5b' in text
    listed = set(re.findall(r'^ros-\{distro\}-(\S+)$', text.split('# 5b', 1)[1], re.M))
    used = set()
    for _, _, _, checker in declared():
        source = checker.read_text()
        used |= {name.replace('_', '-') for name in re.findall(
            r"'(controller_manager|controller_interface|control_toolbox|realtime_tools|"
            r"diagnostic_aggregator|sros2|forward_command_controller|joint_state_broadcaster)'",
            source)}
        used |= set(re.findall(r"'(controller-manager|forward-command-controller|"
                               r"joint-state-broadcaster)'", source))
    assert used and used <= listed, sorted(used - listed)
