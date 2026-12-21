"""Executable rules for the code the references show (fence rules T5-T11, T16-T18 and ADJ-3).

Each rule reads fenced code with tests.doc_fences and judges what the code does,
not how the prose is worded. The upstream behaviour a rule relies on is cited
next to its fact table; docs/sources.json lists the same files.

Sub-commits after 5a append their own classes at the end of this file.
"""

import argparse
import ast
import re
import shlex

import pytest

from tests.doc_fences import REFERENCES, brace_body, clauses, fences, strip_cpp

# ---------------------------------------------------------------------------
# C++ helpers shared by the action and lifecycle rules.

_BLOCKING = re.compile(r'\.join\s*\(|\bsleep_for\s*\(|\bsleep_until\s*\(|\bspin_until_future_complete\s*\(')
_FUTURE_DECL = re.compile(
    r'(?:std::future|std::shared_future|SharedFuture|FutureAndRequestId)\s*(?:<[^;]*?>)?\s+(\w+)'
    r'|auto\s+(\w+)\s*=\s*(?:[\w:]+\s*(?:->|\.)\s*)*async_send_request\s*\(')
_THREAD_START = re.compile(r'std::j?thread\s*[({]|\.emplace_back\s*\(')
# A definition: a return type (or & / *) before the name, then the parameter list and a body.
_METHOD = (r'(?:[\w>]\s+|[&*]\s*)%s\s*\((?:[^()]|\([^()]*\))*\)\s*'
           r'(?:const\s*)?(?:override\s*)?(?:noexcept\s*)?\{')
_KEYWORDS = {'if', 'for', 'while', 'switch', 'catch', 'return', 'sizeof', 'decltype', 'static_cast',
             'dynamic_cast', 'reinterpret_cast', 'const_cast', 'alignof', 'noexcept'}


def _blank(code, start, end):
    return code[:start] + ''.join('\n' if c == '\n' else ' ' for c in code[start:end]) + code[end:]


def _without_thread_bodies(code):
    """Lambda bodies handed to std::thread / emplace_back run on another thread, not in the callback."""
    for match in reversed(list(_THREAD_START.finditer(code))):
        lam = re.compile(r'\[[^\]]*\]\s*(?:\([^)]*\))?\s*(?:mutable\s*)?\{').search(code, match.end())
        if lam and code[match.end():lam.start()].strip() == '':
            span = brace_body(code, lam.end() - 1)
            if span:
                code = _blank(code, span[0], span[1] + 1)
    return code


def _method_body(code, name):
    match = re.search(_METHOD % re.escape(name), code)
    if not match:
        return None
    span = brace_body(code, match.end() - 1)
    return code[span[0]:span[1] + 1] if span else None


def _call_args(code, open_paren):
    """Top-level comma-separated argument spans of the call whose '(' is at open_paren."""
    depth, start, spans = 0, open_paren + 1, []
    for i in range(open_paren, len(code)):
        c = code[i]
        if c in '([{':
            depth += 1
        elif c in ')]}':
            depth -= 1
            if depth == 0:
                spans.append((start, i))
                return spans
        elif c == ',' and depth == 1:
            spans.append((start, i))
            start = i + 1
    return spans


def server_callbacks(code):
    """[(kind, body)] for the goal/cancel/accepted callbacks of every create_server call.

    Lambda bodies are followed into the member functions they call in the same
    fence (transitively); lambdas started as threads are dropped first.
    """
    found = []
    for match in re.finditer(r'create_server\s*<[^>]*>\s*\(', code):
        args = _call_args(code, match.end() - 1)
        for kind, (a, b) in zip(('goal', 'cancel', 'accepted'), args[2:5]):
            text = code[a:b]
            bind = re.search(r'std::bind\s*\(\s*&\w+::(\w+)', text)
            pending = [bind.group(1)] if bind else []
            body = '' if bind else text
            seen = set()
            while True:
                for name in re.findall(r'(?<![\w.>:])([A-Za-z_]\w*)\s*\(', body):
                    if name not in seen and name not in _KEYWORDS:
                        pending.append(name)
                if not pending:
                    break
                name = pending.pop()
                if name in seen:
                    continue
                seen.add(name)
                method = _method_body(code, name)
                if method:
                    body += '\n' + method
            found.append((kind, _without_thread_bodies(body)))
    return found


def blocking_calls(body, code):
    """Blocking primitives in a callback body; get/wait count only on futures declared in the fence."""
    futures = {a or b for a, b in _FUTURE_DECL.findall(code)}
    hits = [m.group(0) for m in _BLOCKING.finditer(body)]
    for name in futures:
        hits += re.findall(r'\b%s\s*(?:\.|->)\s*(?:get|wait|wait_for)\s*\(' % re.escape(name), body)
    return hits


def _server_fences():
    found = [f for f in fences('cpp') if 'create_server<' in strip_cpp(f.code)]
    assert found, 'no action server fence found: the rule would pass vacuously'
    return found


class TestActionCallbacksDoNotBlock:
    """T5: rclcpp_action server callbacks run on the executor and must not block.

    rclcpp_action server.hpp: "All callbacks must be non-blocking" (16.0.23,
    28.1.24, 32.0.7, 33.2.2)."""

    def test_reference_server_callbacks_do_not_block(self):
        bad = []
        for fence in _server_fences():
            code = strip_cpp(fence.code)
            callbacks = server_callbacks(code)
            assert len(callbacks) >= 3, fence.where
            for kind, body in callbacks:
                hits = blocking_calls(body, code)
                if hits:
                    bad.append('%s %s callback: %s' % (fence.where, kind, hits))
        assert not bad, bad

    def test_rule_flags_a_join_in_the_accepted_callback(self):
        code = strip_cpp('''
          auto s = rclcpp_action::create_server<A>(this, "a",
            [this](auto, auto) { return ok(); },
            [this](auto) { return accept(); },
            [this](auto h) { if (t_.joinable()) { t_.join(); } t_ = std::thread{[this, h]() { run(h); }}; });
        ''')
        assert [kind for kind, body in server_callbacks(code) if blocking_calls(body, code)] == ['accepted']

    def test_rule_follows_member_calls_and_skips_thread_bodies(self):
        code = strip_cpp('''
          class S { void start() { server_ = rclcpp_action::create_server<A>(this, "a",
            [this](auto, auto) { return on_goal(); }, [this](auto) { return on_cancel(); },
            [this](auto h) { on_accepted(h); }); }
          GoalResponse on_goal() { std::this_thread::sleep_for(1s); return ACCEPT; }
          CancelResponse on_cancel() { return ACCEPT; }
          void on_accepted(H h) { workers_.emplace_back([this, h]() { std::this_thread::sleep_for(1s); }); }
          };
        ''')
        verdict = {kind: bool(blocking_calls(body, code)) for kind, body in server_callbacks(code)}
        assert verdict == {'goal': True, 'cancel': False, 'accepted': False}

    def test_future_get_counts_only_for_declared_futures(self):
        code = strip_cpp('''
          auto s = rclcpp_action::create_server<A>(this, "a",
            [this](auto, auto) { auto f = client_->async_send_request(r); f.get(); return ok(); },
            [this](auto) { return table_.get(); }, [this](auto h) { q_.push(h); });
        ''')
        verdict = {kind: bool(blocking_calls(body, code)) for kind, body in server_callbacks(code)}
        assert verdict == {'goal': True, 'cancel': False, 'accepted': False}


def _enclosing_header(code, index):
    """Text of the statement header that opens the innermost block around index."""
    depth = 0
    for i in range(index, -1, -1):
        if code[i] == '}':
            depth += 1
        elif code[i] == '{':
            if depth == 0:
                start = max(code.rfind(';', 0, i), code.rfind('}', 0, i), code.rfind('{', 0, i))
                return code[start + 1:i].strip()
            depth -= 1
    return ''


class TestActionSuccessFollowsGoalCheck:
    """T6: a goal reports SUCCEEDED only on a branch that decided it succeeded.

    A succeed() that runs unconditionally after a `while (rclcpp::ok() && ...)`
    loop reports success when the loop ended for shutdown. The runtime harness
    (test_action_reference_runtime.py) checks the full policy; this rule checks
    every server fence, including ones the harness does not build."""

    def test_succeed_is_reached_only_through_a_condition(self):
        bad = []
        for fence in _server_fences():
            code = strip_cpp(fence.code)
            for match in re.finditer(r'->\s*succeed\s*\(', code):
                header = _enclosing_header(code, match.start())
                if not re.match(r'(?:else\s+)?if\s*\(', header):
                    line = fence.line + code.count('\n', 0, match.start())
                    bad.append('%s:%d (block: %r)' % (fence.path.name, line, header[:40]))
        assert not bad, bad

    def test_rule_flags_succeed_after_the_loop(self):
        code = strip_cpp('void run() { try { while (rclcpp::ok() && !at_target()) { step(); }'
                         ' gh->succeed(r); } catch (...) { gh->abort(r); } }')
        assert _enclosing_header(code, code.index('->succeed')) == 'try'


# ---------------------------------------------------------------------------
# Lifecycle launch matchers (T9) and the C++ coordinator (T10).

class TestLifecycleMatcherTargetsOneAction:
    """T9: a ChangeState matcher must select one launch action.

    launch_ros LifecycleNode.node_name is the fully qualified name (humble
    lifecycle_node.py, namespace_utils.py), so a relative name never matches;
    a lambda returning a constant matches every lifecycle node."""

    @staticmethod
    def _violations(tree):
        bad = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.keyword) or node.arg != 'lifecycle_node_matcher':
                continue
            value = node.value
            if isinstance(value, ast.Lambda) and isinstance(value.body, ast.Constant):
                bad.append((value.lineno, 'constant lambda'))
            for sub in ast.walk(value):
                if (isinstance(sub, ast.Compare) and isinstance(sub.left, ast.Attribute)
                        and sub.left.attr == 'node_name'):
                    for comp in sub.comparators:
                        if isinstance(comp, ast.Constant) and isinstance(comp.value, str) \
                                and not comp.value.startswith('/'):
                            bad.append((sub.lineno, 'relative name %r' % comp.value))
        return bad

    def test_matchers_in_references_target_one_action(self):
        found, bad = 0, []
        for fence in fences('python'):
            if 'lifecycle_node_matcher' not in fence.code:
                continue
            tree = ast.parse(fence.code)  # a matcher fence that does not parse is a defect too
            found += 1
            bad += ['%s:%d %s' % (fence.path.name, fence.line + line - 1, why)
                    for line, why in self._violations(tree)]
        assert found >= 2, 'expected the lifecycle-components matchers'
        assert not bad, bad

    def test_rule_flags_constant_and_relative_matchers_only(self):
        tree = ast.parse('a(lifecycle_node_matcher=lambda node: True)\n'
                         "b(lifecycle_node_matcher=lambda node: node.node_name == 'lidar')\n"
                         "c(lifecycle_node_matcher=lambda node: node.node_name == '/robot1/lidar')\n"
                         'd(lifecycle_node_matcher=matches_action(lidar))\n')
        assert [why.split()[0] for _line, why in self._violations(tree)] == ['constant', 'relative']


_FUNCTION = re.compile(r'(?:^|[;}{])\s*(?P<ret>(?:[\w:]+(?:<[^;{}()]*>)?\s*[*&]?\s+)+)(?P<name>\w+)\s*'
                       r'\((?P<args>(?:[^()]|\([^()]*\))*)\)\s*(?:const\s*)?(?:override\s*)?\{', re.M)
_WAITS = re.compile(r'spin_until_future_complete\s*\(|\.wait_for\s*\(|\.wait\s*\(|\bspin\s*\(|\.get\s*\(\s*\)')


def cpp_functions(code):
    """[(return type, name, body)] for function definitions in stripped C++ code."""
    found = []
    for match in _FUNCTION.finditer(code):
        ret = ' '.join(match.group('ret').split())
        if ret.split()[0] in ('return', 'else', 'new', 'delete', 'throw', 'case'):
            continue
        span = brace_body(code, match.end() - 1)
        if span:
            found.append((ret, match.group('name'), code[span[0]:span[1] + 1]))
    return found


def _without_response_callbacks(code):
    for match in reversed(list(re.finditer(r'async_send_request\s*\(', code))):
        for start, end in _call_args(code, match.end() - 1)[1:]:
            code = _blank(code, start, end)
    return code


def coordinator_violations(code):
    bad = []
    for ret, name, body in cpp_functions(code):
        if 'async_send_request' not in body:
            continue
        if not re.search(r'->\s*success\b', body):
            bad.append((name, 'never reads ->success'))
        # A response callback runs after the future completed: get() there does not wait.
        if _WAITS.search(_without_response_callbacks(body)):
            if ret == 'void':
                bad.append((name, 'waits but returns void'))
            if 'remove_pending_request' not in body:
                bad.append((name, 'waits but never removes the pending request'))
    return bad


class TestLifecycleCoordinatorChecksOutcome:
    """T10: a coordinator that sends ChangeState must read the outcome.

    lifecycle_msgs/srv/ChangeState returns `bool success`; rclcpp Client keeps an
    unanswered request until remove_pending_request() (client.hpp 16.0.23)."""

    def test_change_state_callers_check_success_and_clean_up(self):
        bad, found = [], 0
        for fence in fences('cpp'):
            code = strip_cpp(fence.code)
            if 'ChangeState' not in code or 'async_send_request' not in code:
                continue
            found += 1
            bad += ['%s %s: %s' % (fence.where, name, why) for name, why in coordinator_violations(code)]
        assert found, 'no ChangeState coordinator fence found'
        assert not bad, bad

    def test_rule_flags_the_unchecked_void_coordinator(self):
        code = strip_cpp('class O { void change_state(C c, uint8_t t) { auto f = c->async_send_request(r);'
                         ' rclcpp::spin_until_future_complete(n, f); } };')
        assert {why.split()[0] for _n, why in coordinator_violations(code)} == {'never', 'waits'}
        assert len(coordinator_violations(code)) == 3

    def test_callback_style_requester_needs_only_the_success_read(self):
        code = strip_cpp('void request(C c) { c->async_send_request(r, [this](F f) {'
                         ' if (!f.get()->success) { fail(); } }); }')
        assert coordinator_violations(code) == []


# ---------------------------------------------------------------------------
# T11: nested spin in rclcpp throws; in rclpy it depends on the release.

# rclcpp: spin_until_future_complete(node, ...) adds the node to a temporary
# executor; add_node throws std::runtime_error "Node '...' has already been
# added to an executor" when it belongs to one (executor.cpp 16.0.23, 28.1.24,
# 33.2.2). rclpy: Jazzy 7.1.9+ raises "Executor is already spinning"; 7.1.8,
# 9.1.3 and Humble do not (executors.py at those tags).
NESTED_SPIN_FACTS = {'rclcpp': {'throw'}, 'rclpy': {'throw', 'deadlock'}}


def _outcomes(text):
    found = set()
    if re.search(r'\bthrow|\braise', text):
        found.add('throw')
    if re.search(r'\bdeadlock', text):
        found.add('deadlock')
    return found


def nested_spin_claims():
    """(where, library, outcomes) for every statement about spin_until_future_complete."""
    claims = []
    for fence in fences('cpp'):
        if 'spin_until_future_complete(shared_from_this()' not in fence.code:
            continue
        comments = ' '.join(re.findall(r'//\s?(.*)', fence.code))
        for sentence in re.split(r'(?<=[.;])\s+', comments):
            if 'spin_until_future_complete' in sentence:
                claims.append((fence.where, 'rclcpp', _outcomes(sentence)))
    principles = (REFERENCES / 'engineering-principles.md').read_text(encoding='utf-8')
    for paragraph in re.split(r'\n\s*\n', principles):
        flat = ' '.join(paragraph.split())
        if 'spin_until_future_complete' not in flat or '|' in flat[:2]:
            continue
        for library, text in clauses(flat):
            if library:
                for part in re.split(r';\s+', text):
                    if 'spin_until_future_complete' in part:
                        claims.append(('engineering-principles.md', library, _outcomes(part)))
    return claims


class TestRclcppNestedSpinIsAnError:
    def test_claims_match_the_client_library_facts(self):
        claims = nested_spin_claims()
        assert any(library == 'rclcpp' for _w, library, _o in claims)
        bad = [(where, library, sorted(outcomes)) for where, library, outcomes in claims
               if not outcomes or not outcomes <= NESTED_SPIN_FACTS[library]]
        assert not bad, bad


# ---------------------------------------------------------------------------
# T16-T18 and the bag conversion command (migration-ros1.md).

# ros1_bridge parameter_bridge.cpp (611755f) reads these ROS 1 parameters.
BRIDGE_KEYS = {'topics', 'services_1_to_2', 'services_2_to_1', 'ros1_bridge'}
MIGRATION = 'migration-ros1.md'


def _bridge_section():
    text = (REFERENCES / MIGRATION).read_text(encoding='utf-8')
    start = text.index('## 2. ros1_bridge')
    return text[start:text.index('\n## 3.', start)]


class TestRos1BridgeFacts:
    def test_no_apt_bridge_package(self):
        # rosdistro 66c2fdd humble/distribution.yaml: ros1_bridge has no release version.
        for fence in fences(('bash', 'sh', 'dockerfile'), files=[MIGRATION]):
            for line in fence.code.splitlines():
                assert not re.search(r'\bapt(?:-get)?\b.*\bros-\w+-ros1-bridge\b', line), (fence.where, line)

    def test_bridge_yaml_keys_are_read_by_parameter_bridge(self):
        yaml = pytest.importorskip('yaml')
        checked = 0
        for fence in fences('yaml', files=[MIGRATION]):
            data = yaml.safe_load(fence.code)
            if isinstance(data, dict) and 'topics' in data:
                checked += 1
                assert set(data) <= BRIDGE_KEYS, (fence.where, sorted(set(data) - BRIDGE_KEYS))
        assert checked, 'no bridge configuration fence found'

    def test_configuration_is_loaded_into_ros1_before_the_bridge_starts(self):
        for fence in fences(('bash', 'sh'), files=[MIGRATION]):
            if 'parameter_bridge' not in fence.code:
                continue
            assert not re.search(r'--ros-args.*-p\s+(topics|services)', ' '.join(fence.code.split())), fence.where
            code = '\n'.join(line for line in fence.code.splitlines() if not line.lstrip().startswith('#'))
            run = code.index('parameter_bridge')
            assert 'rosparam load' in code[:run], fence.where

    def test_support_notice_names_jammy_and_noble(self):
        notice = ' '.join(_bridge_section().split('###')[0].split())
        # README support table (611755f L20-33): Jammy needs a source build, Noble is unsupported.
        assert re.search(r'Jammy[^.]*source', notice) and re.search(r'Noble[^.]*not supported', notice)


def shebang_violations(files):
    bad = []
    for fence in fences(None, files=files):
        for number, line in enumerate(fence.code.splitlines()):
            if line.startswith('#!') and number > 0:
                bad.append('%s:%d' % (fence.path.name, fence.line + number))
    return bad


class TestShebangOnFirstLine:
    """T17: a kernel reads `#!` only from the first two bytes of a file."""

    def test_shebangs_are_first(self):
        # Every reference: the deployment OTA and entrypoint scripts are files too.
        assert shebang_violations([path.name for path in sorted(REFERENCES.glob('*.md'))]) == []

    def test_rule_flags_a_late_shebang(self, tmp_path):
        (tmp_path / 'x.md').write_text('```bash\n# entrypoint.sh\n#!/bin/bash\n```\n')
        fence = fences(None, references=tmp_path)[0]
        assert fence.code.splitlines()[1].startswith('#!')


def dockerfile_violations(code):
    """Stage rules for one Dockerfile; None when the file is ambiguous (duplicate stage names)."""
    stages = []
    for line in code.splitlines():
        match = re.match(r'\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?', line, re.I)
        if match:
            stages.append({'image': match.group(1), 'name': (match.group(2) or '').lower(), 'body': ''})
        elif stages:
            stages[-1]['body'] += line + '\n'
    names = [stage['name'] for stage in stages if stage['name']]
    if len(names) != len(set(names)):
        return None  # BuildKit rejects duplicate stage names; nothing to judge
    bad = []
    used = {stage['image'].lower() for stage in stages}
    for stage in stages:
        used |= {name.lower() for name in re.findall(r'COPY\s+--from=(\S+)', stage['body'], re.I)}
    for stage in stages[:-1]:
        if stage['name'] and stage['name'] not in used:
            bad.append('stage %s is never used' % stage['name'])
    local = set(names)
    for stage in stages:
        if re.search(r'apt(?:-get)?\s+install[^\n]*\bros-\w+-', stage['body']) and not (
                re.match(r'(ros|osrf/ros)[:/]', stage['image']) or stage['image'].lower() in local
                or 'packages.ros.org' in stage['body']):
            bad.append('stage from %s installs ROS packages without a ROS apt source' % stage['image'])
    return bad


class TestDockerfileStages:
    """T18 for the files this sub-commit owns."""

    def test_migration_dockerfiles_are_consistent(self):
        found = fences('dockerfile', files=[MIGRATION])
        assert found
        for fence in found:
            assert dockerfile_violations(fence.code) in ([], None), fence.where

    def test_rule_flags_the_unused_stage_and_the_plain_ubuntu_ros_install(self):
        code = ('FROM ros:noetic AS ros1_stage\nFROM ubuntu:20.04 AS bridge\n'
                'RUN apt-get install -y ros-noetic-ros-base\n')
        assert len(dockerfile_violations(code)) == 2

    def test_rule_abstains_on_duplicate_stage_names(self):
        assert dockerfile_violations('FROM ros:jazzy AS base\nFROM ros:jazzy AS base\n') is None


def rosbags_convert_parser():
    # rosbags v0.11.11 src/rosbags/convert/cli.py L138-153 (d5b852f): --src and --dst are
    # required options; there is no positional input.
    parser = argparse.ArgumentParser(prog='rosbags-convert', exit_on_error=False)
    parser.add_argument('--src', nargs='*', required=True)
    parser.add_argument('--dst', required=True)
    return parser


class TestRosbagsConvertCommand:
    def test_commands_parse_with_the_upstream_options(self):
        commands = []
        for fence in fences(('bash', 'sh'), files=[MIGRATION]):
            for line in fence.code.splitlines():
                if line.strip().startswith('rosbags-convert'):
                    commands.append((fence.where, shlex.split(line, comments=True)[1:]))
        assert commands
        for where, argv in commands:
            namespace, extra = rosbags_convert_parser().parse_known_args(argv)
            assert not extra and namespace.src, (where, argv)

    def test_parser_rejects_a_positional_input(self):
        namespace, extra = rosbags_convert_parser().parse_known_args(['in.bag', '--src', 'x', '--dst', 'out'])
        assert extra == ['in.bag']


# ---------------------------------------------------------------------------
# ADJ-3: Command joins its list without separators, then splits shell-style
# (launch command.py 1.0.16 L91-96, 3.4.13 L92-98, 3.11.0 L98-104;
# perform_substitutions_impl.py L26 ''.join).

_PLACEHOLDER = '\x00SUB{}\x00'


def command_argv(call):
    """argv of a Command([...]) call node; substitutions become opaque placeholders."""
    items = call.args[0].elts if call.args and isinstance(call.args[0], ast.List) else None
    if items is None:
        return None
    parts = []
    for index, item in enumerate(items):
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            parts.append(item.value)
        else:
            parts.append(_PLACEHOLDER.format(index))
    return shlex.split(''.join(parts))


def _command_calls(tree):
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)
            and getattr(node.func, 'id', getattr(node.func, 'attr', None)) == 'Command']


class TestCommandSubstitutionJoin:
    def test_command_substitution_join(self):
        text = (REFERENCES / 'launch-system.md').read_text(encoding='utf-8')
        rows = [line for line in text.splitlines() if line.startswith('| `Command(')]
        assert len(rows) == 1
        python_cell, xml_cell = [cell.strip().strip('`') for cell in rows[0].strip('|').split('|')[:2]]
        python_argv = command_argv(ast.parse(python_cell).body[0].value)
        xml_argv = shlex.split(re.match(r"\$\(command '(.*)'\)", xml_cell).group(1))
        assert python_argv == xml_argv == ['cmd', 'args']

    def test_launch_fences_keep_the_command_name_separate(self):
        checked = 0
        for fence in fences('python'):
            if 'Command(' not in fence.code:
                continue
            for call in _command_calls(ast.parse(fence.code)):
                argv = command_argv(call)
                if not argv:
                    continue
                checked += 1
                assert '\x00' not in argv[0], (fence.where, argv)
        assert checked

    def test_join_model_matches_the_old_cell(self):
        assert command_argv(ast.parse("Command(['cmd', 'args'])").body[0].value) == ['cmdargs']


# ---------------------------------------------------------------- A5-1 content filters

_CFT_DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')
# is_cft_enabled set by each RMW at the rosdistro release tags (Humble / Jazzy / Kilted / Lyrical /
# Rolling):
#  rmw_fastrtps_cpp 6.2.11 / 8.4.6 / 9.3.6 / 9.4.12 / 9.6.3 subscription.cpp:
#    is_cft_enabled = filtered_topic_ != nullptr (8.4.6 L451);
#  rmw_fastrtps_dynamic_cpp 6.2.11 / 8.4.6 / 9.3.6 / 9.4.12: is_cft_enabled = false (8.4.6 L362);
#    no Rolling release;
#  rmw_connextdds 0.11.6 / 0.22.4 / 1.1.2 / 1.2.9 / 1.3.3 rmw_subscription.cpp:
#    is_cft_enabled = sub_impl->is_cft_enabled() (0.22.4 L198);
#  rmw_cyclonedds_cpp 1.3.6 / 2.2.4 / 4.0.4 / 4.1.7 / 4.2.3 rmw_node.cpp: false (2.2.4 L3064);
#  rmw_zenoh_cpp 0.1.11 / 0.2.13 / 0.6.10 / 0.10.9 / 0.14.2 rmw_zenoh.cpp: false (0.2.13 L1004).
CFT_SUPPORT = {
    'rmw_fastrtps_cpp': {d: True for d in _CFT_DISTROS},
    'rmw_fastrtps_dynamic_cpp': {d: False for d in _CFT_DISTROS[:4]},
    'rmw_connextdds': {d: True for d in _CFT_DISTROS},
    'rmw_cyclonedds_cpp': {d: False for d in _CFT_DISTROS},
    'rmw_zenoh_cpp': {d: False for d in _CFT_DISTROS},
}
# First distro whose client library takes content filter options: rclcpp 16.0.23 (Humble)
# SubscriptionOptions content_filter_options (subscription_base.hpp L42 include); rclpy 7.1.13
# (Jazzy) create_subscription(content_filter_options=...) (node.py L1594), absent in rclpy 3.3.22.
CFT_API_FIRST = {'rclcpp': 'humble', 'rclpy': 'jazzy'}


def cft_table(text):
    """{rmw: {distro: supported}} from the 'RMW implementation support' table."""
    table = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')] if line.startswith('| `rmw_') else []
        if len(cells) != 3 or cells[1] not in ('Supported', 'Not supported'):
            continue
        checked = re.sub(r'\([^)]*not released[^)]*\)', '', cells[2])
        table[cells[0].strip('`')] = {d.lower(): cells[1] == 'Supported'
                                      for d in re.findall(r'\b(Humble|Jazzy|Kilted|Lyrical|Rolling)\b', checked)}
    return table


def cft_failure_rows(text):
    """(cause RMWs, fix RMWs) for troubleshooting rows about content filters."""
    rows = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')] if line.startswith('|') else []
        if len(cells) == 3 and re.search(r'content filter', cells[0], re.I):
            rows.append((set(re.findall(r'`(rmw_\w+)`', cells[1])), set(re.findall(r'`(rmw_\w+)`', cells[2]))))
    return rows


def unguarded_filter_examples(code):
    """Filter fields whose callback does not re-check them; None when the fence cannot be judged."""
    expression = re.search(r'filter_expression\s*=\s*["\']([^"\']+)["\']', code)
    field = expression and re.match(r'\s*([A-Za-z_][\w.]*)\s*(?:=|<|>|!=|<>|LIKE)', expression.group(1))
    if not field:
        return None
    access = re.escape(field.group(1))
    guarded = re.search(r'\bif\b[^\n]*\bmsg(?:->|\.)%s\b' % access, code) or 'is_cft_enabled' in code.split(
        'filter_expression')[0]
    return [] if guarded else [field.group(1)]


class TestContentFilterFacts:
    def _text(self):
        return (REFERENCES / 'communication.md').read_text(encoding='utf-8')

    def test_rmw_table_matches_the_sources(self):
        assert cft_table(self._text()) == CFT_SUPPORT

    def test_failure_row_uses_the_table(self):
        table = cft_table(self._text())
        unsupported = {rmw for rmw, cells in table.items() if not any(cells.values())}
        supported = {rmw for rmw, cells in table.items() if all(cells.values())}
        rows = cft_failure_rows(self._text())
        assert rows
        for cause, fix in rows:
            assert cause == unsupported and fix and fix <= supported, (cause, fix)

    def test_filter_examples_recheck_the_condition(self):
        judged = 0
        for fence in fences(('cpp', 'python'), files=['communication.md']):
            if 'filter_expression' not in fence.code or 'create_subscription' not in fence.code:
                continue
            missing = unguarded_filter_examples(fence.code)
            if missing is None:
                continue
            judged += 1
            assert missing == [], (fence.where, missing)
        assert judged >= 3

    def test_heading_range(self):
        headings = re.findall(r'Content-filtered topics \((rclcpp): (\w+)\+; (rclpy): (\w+)\+\)', self._text())
        assert headings
        for heading in headings:
            assert {heading[0]: heading[1].lower(), heading[2]: heading[3].lower()} == CFT_API_FIRST

    def test_rules_flag_the_old_shapes(self):
        assert cft_table('| `rmw_cyclonedds_cpp` | Supported | Humble |') != {
            'rmw_cyclonedds_cpp': CFT_SUPPORT['rmw_cyclonedds_cpp']}
        old = ('options.content_filter_options.filter_expression = "temperature > %0";\n'
               'auto sub = create_subscription<T>("t", 10, [this](const T::SharedPtr msg) {\n'
               '  RCLCPP_WARN(get_logger(), "%f", msg->temperature);\n}, options);\n')
        assert unguarded_filter_examples(old) == ['temperature']


# ---------------------------------------------------------------- A5-2 service introspection

_CREATE = re.compile(r'\bauto\s+(\w+)\s*=\s*(?:this->)?(create_(?:service|client|subscription|publisher|'
                     r'wall_timer|timer|generic_subscription)\b)')


def dropped_entities(code):
    """Entities a complete Node class creates into a constructor local and never keeps."""
    stripped = strip_cpp(code)
    found = []
    for cls in re.finditer(r'\bclass\s+(\w+)\s*:\s*public\s+rclcpp(?:_lifecycle)?::\w*Node\b', stripped):
        name = cls.group(1)
        ctor = re.search(r'\b%s\s*\([^)]*\)\s*:[^{]*\{' % name, stripped[cls.end():])
        if not ctor:
            continue
        span = brace_body(stripped, cls.end() + ctor.end() - 1)
        body = stripped[span[0]:span[1]]
        for local in _CREATE.finditer(body):
            rest = body[local.end():]
            kept = re.search(r'(push_back|emplace_back|insert)\(\s*(std::move\()?%s\b|\w+_\s*=\s*(std::move\()?%s\b'
                             % (local.group(1), local.group(1)), rest)
            if not kept:
                found.append(local.group(1))
    return found


class TestServiceIntrospectionExample:
    def test_node_classes_keep_what_they_create(self):
        checked = 0
        for fence in fences('cpp', files=['communication.md']):
            if re.search(r'class\s+\w+\s*:\s*public\s+rclcpp::Node', fence.code):
                checked += 1
                assert dropped_entities(fence.code) == [], fence.where
        assert checked

    def test_demo_parameter_is_attributed_to_the_demo_node(self):
        text = (REFERENCES / 'communication.md').read_text(encoding='utf-8').splitlines()
        hits = [i for i, line in enumerate(text) if 'service_configure_introspection' in line]
        assert hits
        for i in hits:
            window = '\n'.join(text[max(0, i - 3):i + 4])
            assert re.search(r'demo_nodes_cpp|introspection_service\b', window), i + 1

    def test_api_and_cli_pins(self):
        text = (REFERENCES / 'communication.md').read_text(encoding='utf-8')
        assert re.search(r'srv\.configure_introspection\(', text)
        echo = [f for f in fences('bash', files=['communication.md']) if 'ros2 service echo' in f.code]
        assert echo and all('Jazzy+' in f.code for f in echo)
        principles = (REFERENCES / 'engineering-principles.md').read_text(encoding='utf-8')
        row = re.search(r'^\| Service introspection\s*\|\s*(\w+)', principles, re.M)
        # rclcpp 16.0.23 (Humble) Service has no configure_introspection(); 28.1.24 has it.
        assert row and row.group(1) == 'No'

    def test_rule_controls(self):
        local = ('class A : public rclcpp::Node {\n public:\n  A() : Node("a") {\n'
                 '    auto srv = create_service<S>("s", cb);\n  }\n};\n')
        member = local.replace('auto srv = create_service<S>("s", cb);',
                               'auto srv = create_service<S>("s", cb);\n    srv_ = srv;')
        pushed = local.replace('auto srv = create_service<S>("s", cb);',
                               'auto srv = create_service<S>("s", cb);\n    services_.push_back(srv);')
        assert dropped_entities(local) == ['srv']
        assert dropped_entities(member) == [] and dropped_entities(pushed) == []
        assert dropped_entities('auto srv = node->create_service<S>("s", cb);\n') == []


# --- Every numbered section listed in a contents list exists ----------------------
# Same-cause guard for the communication.md edit that dropped the Services examples
# and the "## 4. Actions" heading while the contents list still named them.

def _title(text):
    """Section title without link markup, code ticks or surrounding space."""
    return re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text).replace('`', '').strip()


def contents_and_sections(text):
    """({number: title} from '## Table of contents', {number: title} from '## N. ...')."""
    listed = {}
    block = re.search(r'^## Table of contents\n((?:\n|[ \t]*(?:\d+\.|-) .*\n)+)', text, re.M)
    for match in re.finditer(r'^(\d+)\. (.+)$', block.group(1) if block else '', re.M):
        listed[int(match.group(1))] = _title(match.group(2))
    sections, inside = {}, False
    for line in text.splitlines():
        if re.match(r'[ \t]*(`{3,}|~{3,})', line):
            inside = not inside
        elif not inside:
            heading = re.match(r'## (\d+)\. (.+)$', line)
            if heading:
                sections[int(heading.group(1))] = _title(heading.group(2))
    return listed, sections


class TestContentsListMatchesSections:
    def test_listed_sections_exist(self):
        checked = 0
        for path in sorted(REFERENCES.glob('*.md')):
            listed, sections = contents_and_sections(path.read_text(encoding='utf-8'))
            if not listed:
                continue
            checked += 1
            assert sorted(listed) == sorted(sections), (path.name, sorted(listed), sorted(sections))
            for number, title in listed.items():
                heading = sections[number]
                assert title.startswith(heading) or heading.startswith(title), (path.name, number, title, heading)
        assert checked >= 10

    def test_rule_flags_a_dropped_section(self):
        text = ('## Table of contents\n\n1. Topics\n2. Services\n3. Actions\n\n'
                '## 1. Topics\n\n```text\n## 2. Services\n```\n\n## 3. Actions\n')
        listed, sections = contents_and_sections(text)
        assert sorted(listed) == [1, 2, 3] and sorted(sections) == [1, 3]
