"""Lifecycle bring-up examples in references/: parsed launch code and parsed YAML.

Upstream facts used here (docs/sources.json has the pinned files):
- rcl_lifecycle default_state_machine.c (rcl 5.3.14 Humble, 10.6.3 Rolling): the
  transitions that end in 'inactive' and 'active' (INCOMING below).
- launch_ros 0.19.14 on_state_transition.py: start_state/goal_state filter the
  TransitionEvent; launch 1.0.16 event_handler.py: handle_once defaults to False.
- launch_ros LifecycleNode (0.19.14 / 0.26.13) only drives an executable that
  serves the lifecycle services; the class the launch name refers to must exist.
- navigation2 lifecycle_manager.cpp (1.1.20 Humble, 1.3.14 Jazzy) L42-46: declared
  parameters and defaults; it reconnects and re-runs startup, it starts no process.
"""

import ast
import re

import pytest
import yaml

from tests.doc_fences import REFERENCES, fences, strip_cpp

# goal state -> [(start state, rcl transition, Humble 5.3.14 line)]; Rolling 10.6.3 is +1.
INCOMING = {
    'inactive': [
        ('configuring', 'TRANSITION_ON_CONFIGURE_SUCCESS', 272),
        ('cleaningup', 'TRANSITION_ON_CLEANUP_FAILURE', 352),
        ('activating', 'TRANSITION_ON_ACTIVATE_FAILURE', 416),
        ('deactivating', 'TRANSITION_ON_DEACTIVATE_SUCCESS', 464),
    ],
    'active': [
        ('activating', 'TRANSITION_ON_ACTIVATE_SUCCESS', 400),
        ('deactivating', 'TRANSITION_ON_DEACTIVATE_FAILURE', 480),
    ],
}

# nav2 lifecycle_manager.cpp 1.1.20 / 1.3.14 L42-46 (identical in both).
NAV2_LIFECYCLE_MANAGER_PARAMETERS = {
    'node_names': None,
    'autostart': False,
    'bond_timeout': 4.0,
    'bond_respawn_max_duration': 10.0,
    'attempt_respawn_reconnection': True,
}

# Fence files whose lifecycle activation handlers this sub-commit owns. The rule is
# file independent; references/lifecycle-components.md is corrected separately.
ACTIVATION_RULE_FILES = ['system-bringup.md']


def _keyword(call, name):
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _callee(call):
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', None)


def _emits_transition(node, transition):
    for call in ast.walk(node):
        if isinstance(call, ast.Call) and _callee(call) == 'ChangeState':
            value = _keyword(call, 'transition_id')
            if isinstance(value, ast.Attribute) and value.attr == transition:
                return True
    return False


def activation_handler_findings(code, where):
    """(where, problem) for every OnStateTransition that emits ACTIVATE ambiguously."""
    findings = []
    for call in ast.walk(ast.parse(code)):
        if not (isinstance(call, ast.Call) and _callee(call) == 'OnStateTransition'):
            continue
        if not _emits_transition(call, 'TRANSITION_ACTIVATE'):
            continue
        goal = _keyword(call, 'goal_state')
        if goal is not None and _literal(goal) is None:
            continue  # not decidable statically
        goal_state = _literal(goal) if goal is not None else None
        incoming = INCOMING.get(goal_state, [t for ts in INCOMING.values() for t in ts])
        if len(incoming) < 2:
            continue
        start = _keyword(call, 'start_state')
        if start is None:
            findings.append((where, 'goal_state=%r is entered by %d transitions (%s); '
                             'start_state is required' % (
                                 goal_state, len(incoming),
                                 ', '.join(t[1] for t in incoming))))
        elif _literal(start) is not None and _literal(start) not in {t[0] for t in incoming}:
            findings.append((where, 'no transition from %r ends in %r' % (
                _literal(start), goal_state)))
    return findings


def test_every_python_fence_in_bringup_parses():
    checked = fences('python', files=ACTIVATION_RULE_FILES)
    assert checked
    for fence in checked:
        ast.parse(fence.code, filename=fence.where)


def test_lifecycle_activation_trigger_is_unambiguous():
    findings = []
    handlers = 0
    for fence in fences('python', files=ACTIVATION_RULE_FILES):
        if 'OnStateTransition(' in fence.code:
            handlers += 1
        findings += activation_handler_findings(fence.code, fence.where)
    assert handlers, 'no activation handler was found; the rule would pass vacuously'
    assert not findings, findings


@pytest.mark.parametrize('handler, ambiguous', [
    ("OnStateTransition(target_lifecycle_node=n, goal_state='inactive', entities=[EmitEvent("
     "event=ChangeState(lifecycle_node_matcher=m, transition_id=Transition.TRANSITION_ACTIVATE))])",
     True),
    ("OnStateTransition(target_lifecycle_node=n, start_state='configuring', goal_state='inactive',"
     " entities=[EmitEvent(event=ChangeState(lifecycle_node_matcher=m,"
     " transition_id=Transition.TRANSITION_ACTIVATE))])", False),
    ("OnStateTransition(target_lifecycle_node=n, start_state='activating', goal_state='inactive',"
     " entities=[EmitEvent(event=ChangeState(lifecycle_node_matcher=m,"
     " transition_id=Transition.TRANSITION_ACTIVATE))])", False),
    ("OnStateTransition(target_lifecycle_node=n, goal_state=GOAL, entities=[EmitEvent("
     "event=ChangeState(lifecycle_node_matcher=m, transition_id=Transition.TRANSITION_ACTIVATE))])",
     False),  # abstain: goal_state is not a literal
    ("OnStateTransition(target_lifecycle_node=n, goal_state='active', entities=[EmitEvent("
     "event=ChangeState(lifecycle_node_matcher=m, transition_id=Transition.TRANSITION_CONFIGURE))])",
     False),  # emits no ACTIVATE
])
def test_activation_rule_controls(handler, ambiguous):
    assert bool(activation_handler_findings(handler, 'synthetic')) is ambiguous


def lifecycle_class_node_names():
    """Node names that a lifecycle class shown in references/ passes to its base."""
    names = set()
    for fence in fences(('cpp', 'c++')):
        code = fence.code
        stripped = strip_cpp(code)
        if not re.search(r'class\s+\w+\s*:\s*public\s+(?:rclcpp_lifecycle::)?LifecycleNode\b',
                         stripped):
            continue
        for match in re.finditer(r'\bLifecycleNode\s*\(', stripped):
            literal = re.match(r'\s*"([^"]+)"', code[match.end():])
            if literal:
                names.add(literal.group(1))
    for fence in fences('python'):
        try:
            tree = ast.parse(fence.code)
        except SyntaxError:
            continue
        for cls in ast.walk(tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            bases = {getattr(b, 'id', getattr(b, 'attr', None)) for b in cls.bases}
            if 'LifecycleNode' not in bases:
                continue
            for call in ast.walk(cls):
                if (isinstance(call, ast.Call) and _callee(call) == '__init__' and call.args
                        and _literal(call.args[0])):
                    names.add(_literal(call.args[0]))
    return names


def launch_lifecycle_nodes():
    """(where, literal name or None) for every launch_ros LifecycleNode action."""
    found = []
    for fence in fences('python'):
        try:
            tree = ast.parse(fence.code)
        except SyntaxError:
            continue
        for call in ast.walk(tree):
            if (isinstance(call, ast.Call) and _callee(call) == 'LifecycleNode'
                    and _keyword(call, 'package') is not None):
                name = _keyword(call, 'name')
                found.append((fence.where, _literal(name) if name is not None else None))
    return found


def test_launch_lifecycle_node_is_self_evidenced():
    defined = lifecycle_class_node_names()
    actions = launch_lifecycle_nodes()
    assert actions, 'no launch LifecycleNode was found; the rule would pass vacuously'
    missing = [(where, name) for where, name in actions
               if name is not None and name not in defined]
    assert not missing, (
        'launch LifecycleNode must drive a lifecycle class shown in references/ '
        '(a plain vendor Node has no change_state service): %r' % missing)


def test_lifecycle_processor_is_found_as_a_control():
    # lifecycle-components.md defines LidarProcessor("lidar_processor") and launches it.
    assert 'lidar_processor' in lifecycle_class_node_names()
    assert any(name == 'lidar_processor' for _, name in launch_lifecycle_nodes())


def _h3_sections(text):
    """(title, prose without fences, [yaml fence bodies]) per H2/H3 section."""
    sections = []
    title, prose, yamls, in_fence, fence_lang, body = '', [], [], False, '', []
    for line in text.splitlines():
        if not in_fence and re.match(r'#{2,3} ', line):
            sections.append((title, '\n'.join(prose), yamls))
            title, prose, yamls = line, [], []
            continue
        fence = re.match(r'\s*(```+|~~~+)\s*(\w*)', line)
        if fence and not in_fence:
            in_fence, fence_lang, body = True, fence.group(2).lower(), []
            continue
        if fence and in_fence:
            if fence_lang in ('yaml', 'yml'):
                yamls.append('\n'.join(body))
            in_fence = False
            continue
        (body if in_fence else prose).append(line)
    sections.append((title, '\n'.join(prose), yamls))
    return sections


def _manager_parameters(document):
    if not isinstance(document, dict):
        return []
    found = []
    for key, value in document.items():
        if isinstance(value, dict):
            parameters = value.get('ros__parameters')
            if (str(key).endswith('lifecycle_manager') and isinstance(parameters, dict)
                    and 'node_names' in parameters):
                found.append(parameters)
            found += _manager_parameters(value)
    return found


PROCESS_START = re.compile(r'\b(?:respawn|restart|relaunch)(?:s|es|ed|ing)?\b', re.I)
NEGATION = re.compile(r"\b(?:never|not|no|doesn't|cannot)\b", re.I)
OTHER_ACTOR = re.compile(r'respawn\s*=\s*True|\bsupervisor\b|\bsystemd\b', re.I)


def manager_claim_findings(prose):
    """Clauses that attribute process (re)starts to the lifecycle manager.

    A paragraph that names the lifecycle manager is about it; within it, a clause
    with a (re)start verb is a claim the manager starts processes, unless the
    clause negates it or names the component that does (launch respawn=True or a
    supervisor). Fact: lifecycle_manager.cpp only reconnects and re-runs startup.
    """
    findings = []
    for paragraph in re.split(r'\n\s*\n|\n(?=\|)', prose):
        if not re.search(r'lifecycle[_ ]manager', paragraph, re.I):
            continue
        for clause in re.split(r'(?<=[.;:])\s+|\s+—\s+', ' '.join(paragraph.split())):
            words = re.sub(r'`[^`]*`', ' ', clause)
            if (PROCESS_START.search(words) and not NEGATION.search(words)
                    and not OTHER_ACTOR.search(clause)):
                findings.append(clause.strip())
    return findings


def test_nav2_lifecycle_manager_does_not_respawn():
    findings = []
    configs = 0
    for path in sorted(REFERENCES.glob('*.md')):
        for title, prose, yamls in _h3_sections(path.read_text(encoding='utf-8')):
            findings += ['%s %s: %s' % (path.name, title, c) for c in manager_claim_findings(prose)]
            for body in yamls:
                try:
                    document = yaml.safe_load(body)
                except yaml.YAMLError:
                    continue
                for parameters in _manager_parameters(document):
                    configs += 1
                    unknown = set(parameters) - set(NAV2_LIFECYCLE_MANAGER_PARAMETERS)
                    assert not unknown, '%s %s: undeclared parameters %s' % (
                        path.name, title, sorted(unknown))
                    effective = dict(NAV2_LIFECYCLE_MANAGER_PARAMETERS, **parameters)
                    if float(effective['bond_timeout']) <= 0:
                        continue
                    text = re.sub(r'`[^`]*`', lambda m: m.group(0).strip('`'), prose)
                    if not (re.search(r'\bbond\b', text) and OTHER_ACTOR.search(text)):
                        findings.append(
                            '%s %s: bond_timeout=%s needs every node to create a bond and '
                            'leaves process restarts to launch respawn or a supervisor; the '
                            'section states neither' % (path.name, title, effective['bond_timeout']))
    assert configs, 'no lifecycle_manager YAML was found; the rule would pass vacuously'
    assert not findings, findings


@pytest.mark.parametrize('prose, claims', [
    ('Use `nav2_lifecycle_manager` — it configures nodes in order, respawns on failure.', True),
    ('The lifecycle manager restarts crashed drivers.', True),
    ('`nav2_lifecycle_manager` reconnects to nodes that come back; launch `respawn=True` '
     'restarts the process.', False),
    ('The lifecycle_manager never restarts a process.', False),
    ('| Nodes not active | Check `ros2 lifecycle list`; use `nav2_lifecycle_manager` |', False),
    ('A driver that crashes is restarted by systemd.', False),  # no manager named
])
def test_manager_claim_controls(prose, claims):
    assert bool(manager_claim_findings(prose)) is claims
