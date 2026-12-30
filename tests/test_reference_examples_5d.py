"""Tier A checks for the deployment, testing, rosbag2 and simulation references.

The documented examples are extracted from the reference fences and executed against
stubs or upstream argparse/format models (tests/reference_models_5d.py); nothing here
needs ROS 2. The live counterparts are the Tier B gates in
tests/reference_gates/5d-deploy-testing.sh.
"""
import ast
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import types
import unittest
import uuid
import warnings
from pathlib import Path

import pytest
import yaml

from tests import reference_models_5d as models
from tests.doc_fences import fences, join_continuations

ROOT = Path(__file__).resolve().parent.parent
REFS = ROOT / 'references'


def _fence(name, lang, *needles):
    """The single fence of `lang` in references/<name> containing every needle."""
    found = [f for f in fences(lang, files=[name]) if all(n in f.code for n in needles)]
    assert len(found) == 1, f'{name}: expected one {lang} fence with {needles}, found {len(found)}'
    return found[0]


# ---------------------------------------------------------------------------
# testing.md bag regression block (A5-3, P01, P04, F11)
# ---------------------------------------------------------------------------

_SHIM = r'''#!/usr/bin/env python3
"""ros2 stand-in for the bag regression block. Writes JSON events to $SHIM_STATE."""
import json, os, signal, sys, time

STATE = os.environ['SHIM_STATE']
SCENARIO = os.environ.get('SHIM_SCENARIO', 'exact')
LAYOUT = os.environ.get('SHIM_LAYOUT', 'jazzy')


def log(event, **extra):
    extra.update(event=event, pid=os.getpid(), t=time.monotonic())
    with open(os.path.join(STATE, 'events.jsonl'), 'a') as fh:
        fh.write(json.dumps(extra) + '\n')


def opt(args, name, default=None):
    return args[args.index(name) + 1] if name in args else default


def finalize(args):
    out = opt(args, '-o')
    if out:
        os.makedirs(out, exist_ok=True)
        open(os.path.join(out, 'metadata.yaml'), 'w').close()


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # an exited, not yet reaped recorder is not in the graph
        with open('/proc/%d/stat' % pid) as fh:
            return fh.read().split(')')[-1].split()[0] != 'Z'
    except OSError:
        return True


def paragraph(node, ns, typ, kind):
    lines = ['Node name: ' + node, 'Node namespace: ' + ns, 'Topic type: ' + typ]
    if LAYOUT != 'humble':
        lines.append('Topic type hash: RIHS01_00')
    lines += ['Endpoint type: ' + kind, 'GID: 01.02', 'QoS profile:', '  Reliability: RELIABLE']
    return '\n'.join(lines)


args = sys.argv[1:]
if args[:2] == ['bag', 'record']:
    node = opt(args, '--node-name', 'rosbag2_recorder')
    if '--node-name' in args:
        with open(os.path.join(STATE, 'recorder'), 'w') as fh:
            fh.write('%d %s\n' % (os.getpid(), node))
    log('record', argv=args)
    if SCENARIO == 'early-exit':
        sys.exit(1)

    def on_term(signum, frame):
        log('term')
        if SCENARIO == 'ignore-term':
            return
        finalize(args)
        sys.exit(3 if SCENARIO == 'recorder-rc3' else 0)

    if SCENARIO != 'no-handler':
        signal.signal(signal.SIGTERM, on_term)
    deadline = time.monotonic() + float(os.environ.get('SHIM_RECORD_LIFETIME', '4'))
    while time.monotonic() < deadline:
        time.sleep(0.02)
    log('record-selfexit')
    finalize(args)
    sys.exit(0)
if args[:2] == ['topic', 'info']:
    topic = [a for a in args[2:] if not a.startswith('-')][0]
    subs = []
    rec = os.path.join(STATE, 'recorder')
    node = 'rosbag2_recorder'
    if os.path.exists(rec):
        pid, node = open(rec).read().split()
        if SCENARIO != 'decoys' and alive(int(pid)):
            subs.append(paragraph(node, '/', 'std_msgs/msg/String', 'SUBSCRIPTION'))
    subs += [paragraph(node + '_old', '/', 'std_msgs/msg/String', 'SUBSCRIPTION'),
             paragraph(node, '/robot_1', 'std_msgs/msg/String', 'SUBSCRIPTION'),
             paragraph(node, '/', 'std_msgs/msg/Int32', 'SUBSCRIPTION')]
    pubs = [paragraph('system_under_test', '/', 'std_msgs/msg/String', 'PUBLISHER'),
            paragraph(node, '/', 'std_msgs/msg/String', 'PUBLISHER')]
    log('info', topic=topic)
    blocks = ['Type: std_msgs/msg/String', 'Publisher count: %d' % len(pubs)] + pubs
    blocks += ['Subscription count: %d' % len(subs)] + subs
    sys.stdout.write('\n\n'.join(blocks) + '\n\n')
    sys.exit(0)
if args[:2] == ['bag', 'play']:
    log('play', argv=args)
    if SCENARIO == 'play-fail':
        sys.exit(5)
    if SCENARIO == 'play-hang':
        time.sleep(10)
    if SCENARIO == 'kill-recorder':
        pid = int(open(os.path.join(STATE, 'recorder')).read().split()[0])
        os.kill(pid, signal.SIGKILL)
    sys.exit(0)
log('other', argv=args)
sys.exit(0)
'''


class _BagRun:
    def __init__(self, rc, events, elapsed, state):
        self.rc, self.events, self.elapsed, self.state = rc, events, elapsed, state

    def kinds(self):
        return [e['event'] for e in self.events]

    def first(self, kind):
        return next((e for e in self.events if e['event'] == kind), None)

    def recorder_pids(self):
        return {e['pid'] for e in self.events if e['event'] == 'record'}


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A reaped-later zombie still answers kill -0; read its state.
    try:
        with open(f'/proc/{pid}/stat') as fh:
            return fh.read().split(')')[-1].split()[0] != 'Z'
    except OSError:
        return True


def _run_bag_block(tmp_path, code, scenario, layout='jazzy', timeout_cmd=None, extra_env=None):
    """Run the block with a ros2 shim in its own session; tear down only that session."""
    bindir, state, work = tmp_path / 'bin', tmp_path / 'state', tmp_path / 'work'
    for d in (bindir, state, work):
        d.mkdir(exist_ok=True)
    shim = bindir / 'ros2'
    shim.write_text(_SHIM)
    shim.chmod(0o755)
    script = tmp_path / 'block.sh'
    # Scale the readiness poll down (50 x 0.2 s -> 5 x 0.2 s); nothing else is changed.
    script.write_text(code.replace('$(seq 1 50)', '$(seq 1 5)'))
    env = dict(os.environ, PATH=f'{bindir}{os.pathsep}{os.environ["PATH"]}', SHIM_STATE=str(state),
               SHIM_SCENARIO=scenario, SHIM_LAYOUT=layout, OUTPUT_DRAIN_S='0')
    env.update(extra_env or {})
    cmd = ['bash', str(script)]
    if timeout_cmd:
        cmd = ['timeout', '--signal=TERM', str(timeout_cmd)] + cmd
    start = time.monotonic()
    proc = subprocess.Popen(cmd, cwd=work, env=env, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        proc.communicate(timeout=30)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
    elapsed = time.monotonic() - start
    events_file = state / 'events.jsonl'
    events = [json.loads(line) for line in events_file.read_text().splitlines()] if events_file.exists() else []
    return _BagRun(proc.returncode, events, elapsed, state)


def _bag_block():
    return _fence('testing.md', 'bash', 'ros2 bag record', 'ros2 bag play').code


# A name of its own keeps a pattern meant for these from selecting a recorder that
# someone else runs on this machine, another run of these tests included.
DECOY = f'regression_recorder_{uuid.uuid4().hex}'


@pytest.fixture
def decoy_processes():
    """Processes this test did not ask the block to manage; their command lines carry
    the recorder name prefix a pgrep -f pattern would select."""
    procs = [subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', '--node-name', name],
                              start_new_session=True)
             for name in (DECOY + '_old', DECOY)]
    yield procs
    for p in procs:
        p.kill()
        p.wait()


class TestBagRegressionBlockMockRun:
    """P01/P04/F11: the CI block waits for exactly its own recorder, preserves exit codes,
    stops the recorder it started once and within a bound, and never signals other
    processes."""

    @pytest.mark.parametrize('layout', ['humble', 'jazzy'])
    def test_bag_regression_ready_accepts_only_its_own_recorder(self, tmp_path, layout, decoy_processes):
        run = _run_bag_block(tmp_path, _bag_block(), 'exact', layout)
        assert run.rc == 0, run.events
        record = next(e for e in run.events if e['event'] == 'record' and '--node-name' in e['argv'])
        play = run.first('play')
        assert play is not None and record['t'] < play['t']
        assert any(e['event'] == 'info' and record['t'] < e['t'] < play['t'] for e in run.events)
        assert '--wait-for-all-acked' in play['argv']
        assert run.kinds().count('term') == 1, 'the recorder must be stopped exactly once'
        assert not any(_alive(pid) for pid in run.recorder_pids())
        assert all(p.poll() is None for p in decoy_processes), 'a process the block did not start was signalled'

    @pytest.mark.parametrize('layout', ['humble', 'jazzy'])
    def test_bag_regression_ready_rejects_decoys(self, tmp_path, layout, decoy_processes):
        run = _run_bag_block(tmp_path, _bag_block(), 'decoys', layout)
        assert run.rc != 0
        assert 'play' not in run.kinds(), 'play started although only decoy subscriptions existed'
        assert not any(_alive(pid) for pid in run.recorder_pids())
        assert all(p.poll() is None for p in decoy_processes)

    @pytest.mark.parametrize('scenario, expected', [('recorder-rc3', 3), ('no-handler', 143), ('play-fail', 5)])
    def test_bag_regression_exit_paths(self, tmp_path, scenario, expected, decoy_processes):
        run = _run_bag_block(tmp_path, _bag_block(), scenario)
        assert run.rc == expected, (run.rc, run.kinds())
        assert not any(_alive(pid) for pid in run.recorder_pids())
        assert run.kinds().count('term') <= 1
        assert all(p.poll() is None for p in decoy_processes)

    def test_recorder_that_dies_early_fails_the_block(self, tmp_path):
        """The recorder exits 1 at once. Whether the readiness poll sees it gone, or it
        dies between the poll and play, the block must end with its status, never 0."""
        run = _run_bag_block(tmp_path, _bag_block(), 'early-exit')
        assert run.rc == 1, (run.rc, run.kinds())
        assert not any(_alive(pid) for pid in run.recorder_pids())

    def test_recorder_killed_during_play_fails_the_block(self, tmp_path, decoy_processes):
        run = _run_bag_block(tmp_path, _bag_block(), 'kill-recorder')
        assert run.rc == 137, (run.rc, run.kinds())
        assert all(p.poll() is None for p in decoy_processes)

    def test_recorder_ignoring_term_is_killed_within_the_bound(self, tmp_path):
        run = _run_bag_block(tmp_path, _bag_block(), 'ignore-term',
                             extra_env={'REC_STOP_S': '1', 'SHIM_RECORD_LIFETIME': '20'})
        assert run.rc == 137, (run.rc, run.kinds())
        assert run.elapsed < 10
        assert not any(_alive(pid) for pid in run.recorder_pids())

    def test_external_timeout_leaves_no_recorder(self, tmp_path):
        run = _run_bag_block(tmp_path, _bag_block(), 'play-hang', timeout_cmd=3)
        assert run.rc == 124
        assert 'record' in run.kinds()
        deadline = time.monotonic() + 5
        while any(_alive(pid) for pid in run.recorder_pids()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not any(_alive(pid) for pid in run.recorder_pids())

    def test_rule_unit_pattern_kill_hits_processes_it_did_not_start(self, tmp_path, decoy_processes):
        """The decoy check has teeth: a block that stops 'the recorder' by command-line
        pattern instead of by its own PID signals the decoys and is caught."""
        code = _bag_block()
        assert 'kill -TERM "$REC_PID"' in code
        mutated = code.replace('kill -TERM "$REC_PID"',
                               f"pkill -TERM -f -- '--node-name {DECOY}'; kill -TERM \"$REC_PID\"")
        _run_bag_block(tmp_path, mutated, 'exact')
        deadline = time.monotonic() + 3
        while all(p.poll() is None for p in decoy_processes) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert any(p.poll() is not None for p in decoy_processes)


# ---------------------------------------------------------------------------
# ros2 bag record argv across distros (A5-3)
# ---------------------------------------------------------------------------

def _record_commands(names=('testing.md', 'debugging.md', 'system-diagnostics.md')):
    found = []
    for f in fences('bash', files=list(names)):
        for line in join_continuations(f.code).splitlines():
            try:
                words = shlex.split(line, comments=True)
            except ValueError:
                continue
            for i in range(len(words) - 2):
                if words[i:i + 3] == ['ros2', 'bag', 'record']:
                    argv = []
                    for w in words[i + 3:]:
                        if w in ('&', '|', '&&', '||', ';', '<', '>'):
                            break
                        argv.append(w)
                    if '--help' not in argv:
                        found.append((f.where, argv))
    return found


class TestBagRecordArgv:
    """Every `ros2 bag record` command parses with the upstream options of Jazzy through
    Rolling, and its documented Humble spelling (topics positional) parses on Humble."""

    def test_record_commands_parse_on_every_distro(self):
        commands = _record_commands()
        assert len(commands) >= 8
        bad = []
        for where, argv in commands:
            for distro in models.DISTROS:
                cmd = models.humble_variant(argv) if distro == 'humble' else argv
                try:
                    models.parse_record(cmd, distro)
                except models.ArgvError as exc:
                    bad.append(f'{where} {distro}: {exc}: {" ".join(argv)}')
        assert not bad, '\n'.join(bad)

    def test_model_controls(self):
        with pytest.raises(models.ArgvError):
            models.parse_record(['/scan', '-o', 'x'], 'lyrical')
        with pytest.raises(models.ArgvError):
            models.parse_record(['-a', '--max-duration', '30'], 'jazzy')
        with pytest.raises(models.ArgvError):
            models.parse_record(['--topics', '/scan'], 'humble')
        assert models.parse_record(['/scan', '-o', 'x'], 'jazzy').topics_positional == ['/scan']
        variant = models.humble_variant(['-o', 'x', '--topics', '/a', '/b', '-d', '3'])
        assert variant == ['-o', 'x', '-d', '3', '/a', '/b']


# ---------------------------------------------------------------------------
# Stub execution helpers
# ---------------------------------------------------------------------------

def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def _exec_with_stubs(code, stubs, name='doc_example'):
    """Execute a fence with stub modules visible to its imports; return its namespace."""
    saved = {k: sys.modules.get(k) for k in stubs}
    sys.modules.update(stubs)
    try:
        namespace = {'__name__': name, '__file__': str(ROOT / 'test' / 'doc_example.py')}
        exec(compile(code, name, 'exec'), namespace)  # noqa: S102 - documented example under stubs
        return namespace
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


class _Recorder:
    """Generic call recorder: any attribute is a callable that records (name, args, kwargs)."""

    def __init__(self, name, log):
        self._name, self._log = name, log

    def __call__(self, *args, **kwargs):
        self._log.append((self._name, args, kwargs))
        return _Action(self._name, args, kwargs)


class _Action:
    def __init__(self, kind, args, kwargs):
        self.kind, self.args, self.kwargs = kind, args, kwargs


def _launch_stubs(log):
    """launch / launch_ros / launch_testing stand-ins that record the actions built."""
    actions = _module('launch.actions', ExecuteProcess=_Recorder('ExecuteProcess', log))
    launch = _module('launch', LaunchDescription=lambda items: list(items), actions=actions,
                     substitutions=_module('launch.substitutions', Command=lambda parts: ('Command', parts)))
    ros_actions = _module('launch_ros.actions', Node=_Recorder('Node', log))
    launch_ros = _module('launch_ros', actions=ros_actions)
    pdesc = _module('launch_ros.parameter_descriptions', ParameterValue=lambda v, value_type=None: ('PV', v))
    lt_actions = _module('launch_testing.actions', ReadyToTest=lambda: _Action('ReadyToTest', (), {}))
    markers = _module('launch_testing.markers', keep_alive=lambda fn: fn)
    launch_testing = _module('launch_testing', actions=lt_actions, markers=markers)
    return {'launch': launch, 'launch.actions': actions, 'launch.substitutions': launch.substitutions,
            'launch_ros': launch_ros, 'launch_ros.actions': ros_actions,
            'launch_ros.parameter_descriptions': pdesc, 'launch_testing': launch_testing,
            'launch_testing.actions': lt_actions, 'launch_testing.markers': markers}


def _run_testcase(cls, method, **kwargs):
    """Run one TestCase method (with launch_testing-style injected arguments); return error or None."""
    case = cls(method)
    if kwargs:
        bound = getattr(case, method)
        setattr(case, method, lambda: bound(**kwargs))
    result = unittest.TestResult()
    try:
        if hasattr(cls, 'setUpClass'):
            cls.setUpClass()
        case.run(result)
    finally:
        if hasattr(cls, 'tearDownClass'):
            cls.tearDownClass()
    problems = result.failures + result.errors
    return problems[0][1] if problems else None


# ---------------------------------------------------------------------------
# testing.md controller loading example (D08-S1, P03)
# ---------------------------------------------------------------------------

def _expand(name, node_ns, node_name):
    """rcl expand_topic_name (rcl 5.3.14 expand_topic_name.c L99-119) for the forms used."""
    ns = node_ns.rstrip('/') or ''
    if name.startswith('/'):
        return name
    if name.startswith('~'):
        return f'{ns}/{node_name}{name[1:]}'
    return f'{ns}/{name}'


def _remapped(name, node_ns, node_name, rules):
    """rcl remap (remap.c L128-149, L215-217): rule match on the expanded names."""
    expanded = _expand(name, node_ns, node_name)
    for src, dst in rules:
        if _expand(src, node_ns, node_name) == expanded:
            return _expand(dst, node_ns, node_name)
    return expanded


# controller_manager robot_description input per distro [ros2-control-cm-description-humble,
# ros2-control-cm-description-jazzy, ros2-control-cm-description-kilted,
# ros2-control-cm-description-lyrical, robot-state-publisher-description-humble,
# robot-state-publisher-description-rolling, ros2controlcli-controller-manager-humble,
# ros2controlcli-controller-manager-jazzy]:
# humble 2.54.4 controller_manager.cpp L287-299 reads the deprecated robot_description
# parameter, else L373-381 subscribes to ~/robot_description; jazzy 4.50.0 L767-777,
# kilted 5.21.0 L780-789, lyrical/rolling 6.14.0 L829-838 subscribe to the relative
# robot_description and accept no parameter. robot_state_publisher publishes the relative
# robot_description (3.0.3 L133 ... 3.6.4 L126). ros2controlcli list_controllers -c
# defaults to /controller_manager (2.54.4 api L94-100) or controller_manager resolved
# from the CLI node in / (4.50.0+ api L84-90).
_CM_SUB = {'humble': '~/robot_description', 'jazzy': 'robot_description', 'kilted': 'robot_description',
           'lyrical': 'robot_description', 'rolling': 'robot_description'}


def _controller_example():
    return _fence('testing.md', 'python', 'test_controller_loading').code


def _node_calls(code, namespace_value):
    """Node(...) keyword arguments of the example, with NAMESPACE substituted."""
    tree = ast.parse(code)
    consts = {'NAMESPACE': namespace_value}
    nodes = []
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and getattr(call.func, 'id', None) == 'Node':
            kw = {}
            for k in call.keywords:
                try:
                    kw[k.arg] = ast.literal_eval(k.value)
                except ValueError:
                    if isinstance(k.value, ast.Name) and k.value.id in consts:
                        kw[k.arg] = consts[k.value.id]
                    elif isinstance(k.value, ast.List):
                        kw[k.arg] = [ast.unparse(e) for e in k.value.elts]
                    else:
                        kw[k.arg] = ast.unparse(k.value)
            nodes.append(kw)
    return nodes


def _description_reaches_cm(code, distro, ns):
    nodes = _node_calls(code, ns)
    full_ns = '/' + ns if ns else '/'
    rsp = [n for n in nodes if n.get('executable') == 'robot_state_publisher']
    cm = [n for n in nodes if n.get('executable') == 'ros2_control_node']
    assert len(cm) == 1
    cm = cm[0]
    if distro == 'humble' and any('robot_description' in str(p) for p in cm.get('parameters', [])):
        return True  # deprecated parameter path, Humble only
    sub = _remapped(_CM_SUB[distro], full_ns if cm.get('namespace') else '/', 'controller_manager',
                    cm.get('remappings', []))
    pubs = {_expand('robot_description', full_ns if r.get('namespace') else '/', 'robot_state_publisher')
            for r in rsp}
    return sub in pubs


class TestControllerLoadingExample:
    @pytest.mark.parametrize('distro', models.DISTROS)
    @pytest.mark.parametrize('ns', ['', 'robot_1'])
    def test_controller_loading_description_resolves(self, distro, ns):
        assert _description_reaches_cm(_controller_example(), distro, ns), (
            f'{distro} ns={ns!r}: controller_manager never receives robot_description')

    def test_name_model_controls(self):
        assert _expand('~/robot_description', '/robot_1', 'controller_manager') == \
            '/robot_1/controller_manager/robot_description'
        assert _remapped('~/robot_description', '/', 'controller_manager',
                         [('~/robot_description', 'robot_description')]) == '/robot_description'
        assert _remapped('robot_description', '/r', 'cm', [('~/robot_description', 'x')]) == '/r/robot_description'

    @staticmethod
    def _run(stdout, ns=''):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return types.SimpleNamespace(stdout=stdout, returncode=0)

        code = _controller_example().replace("NAMESPACE = ''", f'NAMESPACE = {ns!r}')
        ns_dict = _exec_with_stubs(code, _launch_stubs([]))
        ns_dict['subprocess'] = types.SimpleNamespace(run=fake_run)
        cls = ns_dict['TestControllerLoading']
        method = next(m for m in vars(cls) if m.startswith('test_'))
        argnames = [a.arg for a in next(f for f in ast.walk(ast.parse(code))
                                        if isinstance(f, ast.FunctionDef) and f.name == method).args.args][1:]
        exited = types.SimpleNamespace(returncode=0)
        proc_info = type('ProcInfo', (), {'__getitem__': lambda self, key: exited,
                                          'assertWaitForShutdown': lambda self, **kw: None})()
        injected = {'proc_info': proc_info, 'spawn_jsb': object()}
        error = _run_testcase(cls, method, **{k: injected[k] for k in argnames if k in injected})
        return error, calls

    def test_state_is_compared_as_a_token(self):
        line = '\x1b[96mjoint_state_broadcaster\x1b[0m joint_state_broadcaster/JointStateBroadcaster  ' \
               '\x1b[96minactive\x1b[0m\n'
        error, _ = self._run(line)
        assert error is not None, "'inactive' must not pass as 'active'"
        good = line.replace('inactive', 'active')
        error, calls = self._run(good)
        assert error is None, error

    def test_list_controllers_targets_the_namespaced_manager(self):
        line = 'joint_state_broadcaster joint_state_broadcaster/JointStateBroadcaster  active\n'
        _, calls = self._run(line, ns='robot_1')
        argv = calls[-1]
        assert '-c' in argv and argv[argv.index('-c') + 1] == '/robot_1/controller_manager'


# ---------------------------------------------------------------------------
# testing.md launch_testing examples (D08: T14 a-d)
# ---------------------------------------------------------------------------

def _launch_test_fences(name='testing.md'):
    out = []
    for f in fences('python', files=[name]):
        try:
            tree = ast.parse(f.code)
        except SyntaxError:
            continue
        defines = any(isinstance(n, ast.FunctionDef) and n.name == 'generate_test_description'
                      for n in ast.walk(tree))
        testcase = any(isinstance(n, ast.ClassDef) and any('TestCase' in ast.unparse(b) for b in n.bases)
                       for n in ast.walk(tree))
        if defines or testcase:
            out.append((f, tree))
    return out


def _unbound_names(tree):
    import builtins
    bound = set(dir(builtins)) | {'__file__', '__name__'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == '*':
                    return None  # star import: abstain
                bound.add((alias.asname or alias.name).split('.')[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
        elif isinstance(node, ast.MatchAs) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchStar) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
    return sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)} - bound)


def _missing_fixture_attributes(tree):
    missing = []
    provided = set(dir(unittest.TestCase)) | {'proc_info', 'proc_output'}
    for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
        defined = set(provided)
        for node in ast.walk(cls):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) \
                    and isinstance(node.value, ast.Name) and node.value.id in ('self', 'cls'):
                defined.add(node.attr)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defined.add(node.name)
        for stmt in cls.body:
            if isinstance(stmt, ast.Assign):
                defined.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
        for node in ast.walk(cls):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) \
                    and isinstance(node.value, ast.Name) and node.value.id in ('self', 'cls') \
                    and node.attr not in defined:
                missing.append(f'{cls.name}.{node.attr}')
    return missing


class TestLaunchTestExamples:
    def test_python_test_examples_bind_every_name(self):
        found = _launch_test_fences()
        assert len(found) >= 3
        bad = []
        for f, tree in found:
            unbound = _unbound_names(tree)
            if unbound:
                bad.append(f'{f.where}: {unbound}')
        assert not bad, '\n'.join(bad)

    def test_testcase_fixture_attributes_exist(self):
        bad = [f'{f.where}: {m}' for f, tree in _launch_test_fences() for m in _missing_fixture_attributes(tree)]
        assert not bad, '\n'.join(bad)

    def test_bind_check_controls(self):
        assert _unbound_names(ast.parse('import os\ntry:\n    pass\nexcept OSError as e:\n    print(e, os)\n')) == []
        assert _unbound_names(ast.parse('print(undefined_name)\n')) == ['undefined_name']
        assert _unbound_names(ast.parse('from x import *\nprint(y)\n')) is None
        tree = ast.parse('import unittest\nclass T(unittest.TestCase):\n    def test(self):\n        self.node.x()\n')
        assert _missing_fixture_attributes(tree) == ['T.node']


class _PlaybackWorld:
    """A launch graph for the playback example: player, detector, test node, virtual time."""

    PLAYER_UP_S, DETECTOR_UP_S, BAG_LENGTH_S = 0.5, 1.0, 0.5

    def __init__(self):
        self.now = 0.0
        self.paused, self.play_from = True, None
        self.subs = []
        self.resumed = False

    def launch(self, cmd):
        self.paused = '--start-paused' in cmd
        self.play_from = None if self.paused else 0.2  # an unpaused bag starts at launch

    def playing(self):
        return self.play_from is not None and self.play_from <= self.now < self.play_from + self.BAG_LENGTH_S

    def step(self, dt):
        self.now += dt
        if self.playing() and self.now >= self.DETECTOR_UP_S:
            for topic, cb in self.subs:
                if topic.lstrip('/') == 'detections':
                    cb(types.SimpleNamespace(detections=['person']))


def _playback_stubs(world):
    class Future:
        def __init__(self):
            self._done = False

        def done(self):
            return self._done

    class Client:
        def service_is_ready(self):
            return world.now >= world.PLAYER_UP_S

        def call_async(self, request):
            future = Future()
            if world.now >= world.PLAYER_UP_S:  # resume on a running player also succeeds
                future._done = True
                if world.paused:
                    world.paused, world.resumed, world.play_from = False, True, world.now
            return future

    class TestNode:
        def create_subscription(self, msg_type, topic, cb, qos):
            world.subs.append((topic, cb))
            return (topic, cb)

        def create_client(self, srv_type, name):
            assert name == '/rosbag2_player/resume'
            return Client()

        def count_publishers(self, topic):
            return int(topic.lstrip('/') == 'detections' and world.now >= world.DETECTOR_UP_S)

        def count_subscribers(self, topic):
            return int(world.now >= world.DETECTOR_UP_S)

        def destroy_client(self, client):
            pass

        def destroy_subscription(self, sub):
            world.subs.remove(sub)

        def destroy_node(self):
            pass

    rclpy = _module('rclpy', init=lambda: None, shutdown=lambda: None, create_node=lambda name: TestNode(),
                    spin_once=lambda node, timeout_sec=0.0: world.step(timeout_sec))
    srv = _module('rosbag2_interfaces.srv', Resume=type('Resume', (), {'Request': staticmethod(lambda: object())}))
    vision = _module('vision_msgs.msg', Detection2DArray=object)
    return {'rclpy': rclpy, 'rosbag2_interfaces': _module('rosbag2_interfaces', srv=srv),
            'rosbag2_interfaces.srv': srv, 'vision_msgs': _module('vision_msgs', msg=vision),
            'vision_msgs.msg': vision}


def _run_playback_example(code):
    log, world = [], _PlaybackWorld()
    ns = _exec_with_stubs(code, {**_launch_stubs(log), **_playback_stubs(world)})
    ns['generate_test_description']()
    play = [a for a in log if a[0] == 'ExecuteProcess' and 'play' in a[2].get('cmd', [])]
    assert play, 'the example launches no ros2 bag play'
    world.launch(play[0][2]['cmd'])
    ns['time'] = types.SimpleNamespace(monotonic=lambda: world.now, time=lambda: world.now,
                                       sleep=world.step)
    cls = next(v for v in ns.values() if isinstance(v, type) and issubclass(v, unittest.TestCase)
               and v is not unittest.TestCase)
    method = next(m for m in vars(cls) if m.startswith('test_'))
    return _run_testcase(cls, method), world


class TestPlaybackExample:
    def _code(self):
        return _fence('testing.md', 'python', 'ros2', 'bag', 'play', 'Resume').code

    def test_bag_playback_example_runs_with_stubs(self):
        error, world = _run_playback_example(self._code())
        assert error is None, error
        assert world.resumed, 'the player was never resumed'

    def test_rule_unit_without_start_paused_the_short_bag_is_missed(self):
        code = self._code()
        assert "'--start-paused'" in code
        error, world = _run_playback_example(code.replace(", '--start-paused'", ''))
        assert error is not None and 'No detections' in error, error
        assert not world.resumed


# ---------------------------------------------------------------------------
# simulation.md launch_testing motion test (P02)
# ---------------------------------------------------------------------------

class _OdomWorld:
    """A simulated differential-drive base: odometry at 10 Hz in sim time, driven by /cmd_vel."""

    def __init__(self, x0=0.0, yaw0=0.0, moves=True, stamps_advance=True, publishes=True):
        self.now, self.x, self.y, self.yaw = 0.0, x0, 0.0, yaw0
        self.moves, self.stamps_advance, self.publishes = moves, stamps_advance, publishes
        self.cmd, self.subs, self.commands, self.next_odom = 0.0, [], [], 0.1

    def publish_cmd(self, twist):
        self.commands.append(twist.linear.x)
        self.cmd = twist.linear.x

    def step(self, dt):
        self.now += dt
        if self.moves:
            self.x += self.cmd * dt * math.cos(self.yaw)
            self.y += self.cmd * dt * math.sin(self.yaw)
        while self.publishes and self.now + 1e-9 >= self.next_odom:
            stamp = self.next_odom if self.stamps_advance else 0.0
            msg = types.SimpleNamespace(
                header=types.SimpleNamespace(stamp=types.SimpleNamespace(
                    sec=int(stamp), nanosec=int(round((stamp - int(stamp)) * 1e9)))),
                pose=types.SimpleNamespace(pose=types.SimpleNamespace(
                    position=types.SimpleNamespace(x=self.x, y=self.y, z=0.0),
                    orientation=types.SimpleNamespace(x=0.0, y=0.0, z=math.sin(self.yaw / 2),
                                                      w=math.cos(self.yaw / 2)))))
            for topic, cb in self.subs:
                if topic == '/odom':
                    cb(msg)
            self.next_odom += 0.1


def _sim_stubs(world):
    class Twist:
        def __init__(self):
            self.linear = types.SimpleNamespace(x=0.0, y=0.0, z=0.0)
            self.angular = types.SimpleNamespace(x=0.0, y=0.0, z=0.0)

    class Publisher:
        def __init__(self, topic):
            self.topic = topic

        def publish(self, msg):
            if self.topic == '/cmd_vel':
                world.publish_cmd(msg)

    class SimNode:
        def create_publisher(self, msg_type, topic, qos):
            return Publisher(topic)

        def create_subscription(self, msg_type, topic, cb, qos):
            world.subs.append((topic, cb))
            return (topic, cb)

        def destroy_subscription(self, sub):
            world.subs.remove(sub)

        def destroy_publisher(self, pub):
            pass

        def destroy_node(self):
            pass

    rclpy = _module('rclpy', init=lambda: None, shutdown=lambda: None, create_node=lambda name: SimNode(),
                    spin_once=lambda node, timeout_sec=0.0: world.step(timeout_sec))
    geometry = _module('geometry_msgs.msg', Twist=Twist)
    nav = _module('nav_msgs.msg', Odometry=object)
    return {'rclpy': rclpy, 'geometry_msgs': _module('geometry_msgs', msg=geometry), 'geometry_msgs.msg': geometry,
            'nav_msgs': _module('nav_msgs', msg=nav), 'nav_msgs.msg': nav}


def _sim_motion_code():
    return _fence('simulation.md', 'python', 'class TestSimulation').code


def _run_sim_motion(code, **world_kwargs):
    world = _OdomWorld(**world_kwargs)
    marks = _module('pytest', mark=types.SimpleNamespace(launch_test=lambda fn: fn))
    ns = _exec_with_stubs(code, {**_launch_stubs([]), **_sim_stubs(world), 'pytest': marks})
    ns['time'] = types.SimpleNamespace(monotonic=lambda: world.now, time=lambda: world.now, sleep=world.step)
    cls = ns['TestSimulation']
    method = next(m for m in vars(cls) if m.startswith('test_'))
    return _run_testcase(cls, method), world


class TestSimMotionJudgement:
    @pytest.mark.parametrize('x0, yaw0', [(0.0, 0.0), (0.0, math.pi), (2.0, math.pi), (-3.0, math.pi / 2)])
    def test_robot_that_drives_forward_passes(self, x0, yaw0):
        error, _ = _run_sim_motion(_sim_motion_code(), x0=x0, yaw0=yaw0)
        assert error is None, error

    def test_cleanup_publishes_a_zero_command(self):
        _, world = _run_sim_motion(_sim_motion_code())
        assert world.commands and world.commands[-1] == 0.0

    @pytest.mark.parametrize('x0', [0.0, 2.0])
    def test_robot_that_never_moves_fails(self, x0):
        error, _ = _run_sim_motion(_sim_motion_code(), x0=x0, moves=False)
        assert error is not None and 'move' in error, error

    def test_stale_stamps_fail(self):
        error, _ = _run_sim_motion(_sim_motion_code(), stamps_advance=False)
        assert error is not None and 'stamp' in error, error

    def test_missing_odometry_fails(self):
        error, _ = _run_sim_motion(_sim_motion_code(), publishes=False)
        assert error is not None


# ---------------------------------------------------------------------------
# deployment.md HealthMonitor (R16)
# ---------------------------------------------------------------------------

# rmw qos_profiles.h [rmw-qos-profiles-humble, rmw-qos-profiles-rolling]: sensor_data is
# KEEP_LAST 5 BEST_EFFORT VOLATILE (6.1.4 L25-35), default is KEEP_LAST 10 RELIABLE
# VOLATILE (L51-61). rclpy turns an integer depth into QoSProfile(depth=n) over the
# default profile (node.py 3.3.22 L1193-1199, 11.1.0 L1436-1442) [rclpy-qos-depth-humble,
# rclpy-qos-depth-rolling].
_SENSOR_DATA = object()


def _effective_qos(qos_or_depth):
    from scripts.qos_checker import Durability, History, QoSProfile, Reliability
    if qos_or_depth is _SENSOR_DATA:
        return QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5)
    if isinstance(qos_or_depth, int):
        return QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, qos_or_depth)
    raise AssertionError(f'unmodelled QoS argument {qos_or_depth!r}')


class _Clocks:
    """ROS time (driven by /clock under use_sim_time) and the host's steady time, in ns."""

    def __init__(self, ros_ns):
        self.ros = list(ros_ns)  # successive ROS-time readings; the last one repeats
        self.steady = 0

    def ros_now(self):
        return self.ros.pop(0) if len(self.ros) > 1 else self.ros[0]


class _Time:
    def __init__(self, ns):
        self.nanoseconds = ns

    def __sub__(self, other):
        return types.SimpleNamespace(nanoseconds=self.nanoseconds - other.nanoseconds)


def _health_stubs(clocks, subs):
    class ClockType:
        ROS_TIME, SYSTEM_TIME, STEADY_TIME = 'ros', 'system', 'steady'

    class Clock:
        def __init__(self, clock_type=ClockType.SYSTEM_TIME):
            self.clock_type = clock_type

        def now(self):
            if self.clock_type == ClockType.STEADY_TIME:
                return _Time(clocks.steady)
            if self.clock_type == ClockType.ROS_TIME:
                return _Time(clocks.ros_now())
            raise AssertionError('system time is neither ROS time nor monotonic')

    class Node:
        def __init__(self, name):
            self.name = name

        def get_clock(self):
            return Clock(clock_type=ClockType.ROS_TIME)

        def create_service(self, srv_type, name, cb):
            return (name, cb)

        def create_subscription(self, msg_type, topic, cb, qos):
            subs.append((topic, cb, qos))
            return (topic, cb)

    clock_mod = _module('rclpy.clock', Clock=Clock, ClockType=ClockType)
    node_mod = _module('rclpy.node', Node=Node)
    qos_mod = _module('rclpy.qos', qos_profile_sensor_data=_SENSOR_DATA, QoSProfile=object)
    sensor = _module('sensor_msgs.msg', JointState=object, LaserScan=object)
    srvs = _module('std_srvs.srv', Trigger=object)
    return {'rclpy': _module('rclpy', clock=clock_mod, node=node_mod, qos=qos_mod), 'rclpy.clock': clock_mod,
            'rclpy.node': node_mod, 'rclpy.qos': qos_mod, 'sensor_msgs': _module('sensor_msgs', msg=sensor),
            'sensor_msgs.msg': sensor, 'std_srvs': _module('std_srvs', srv=srvs), 'std_srvs.srv': srvs}


def _health_monitor(ros_ns=(0,)):
    clocks, subs = _Clocks(ros_ns), []
    code = _fence('deployment.md', 'python', 'class HealthMonitor').code
    ns = _exec_with_stubs(code, _health_stubs(clocks, subs))
    return ns['HealthMonitor'](), clocks, subs


def _check(monitor):
    response = monitor.health_callback(None, types.SimpleNamespace(success=None, message=None))
    return response.success, response.message


class TestHealthMonitorClockAndQos:
    def _receive_all(self, subs):
        for _, cb, _ in subs:
            cb(object())

    @pytest.mark.parametrize('ros_ns', [(0,), (5_000_000_000, 1_000_000_000)], ids=['sim-paused', 'time-jumps-back'])
    def test_silent_topics_are_reported_whatever_ros_time_does(self, ros_ns):
        monitor, clocks, subs = _health_monitor(ros_ns)
        self._receive_all(subs)
        clocks.steady += 5_000_000_000  # both topics silent for 5 s of host time
        ok, message = _check(monitor)
        assert ok is False and '/joint_states: timeout' in message and '/scan: timeout' in message, message

    def test_controls_fresh_and_never_received(self):
        monitor, clocks, subs = _health_monitor()
        assert _check(monitor) == (False, '/joint_states: never received; /scan: never received')
        self._receive_all(subs)
        clocks.steady += 500_000_000
        assert _check(monitor) == (True, 'OK')

    def test_scan_subscription_matches_best_effort_and_reliable_publishers(self):
        from scripts.qos_checker import Durability, History, QoSProfile, Reliability, check_compatibility
        _, _, subs = _health_monitor()
        scan = [_effective_qos(qos) for topic, _, qos in subs if topic == '/scan']
        assert len(scan) == 1
        for reliability in (Reliability.BEST_EFFORT, Reliability.RELIABLE):
            publisher = QoSProfile(reliability, Durability.VOLATILE, History.KEEP_LAST, 5)
            assert check_compatibility(publisher, scan[0]).compatible, reliability

    def test_qos_model_controls(self):
        from scripts.qos_checker import Durability, History, QoSProfile, Reliability, check_compatibility
        best_effort = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5)
        assert not check_compatibility(best_effort, _effective_qos(10)).compatible
        assert check_compatibility(best_effort, _effective_qos(_SENSOR_DATA)).compatible


# ---------------------------------------------------------------------------
# system-diagnostics.md: ordering stopped topics from a bag (R18)
# ---------------------------------------------------------------------------

S = 1_000_000_000


def _overdue_ns():
    return _exec_with_stubs(_fence('system-diagnostics.md', 'python', 'def overdue').code, {})


class TestOverdueGroups:
    def test_slow_healthy_topic_is_not_called_stopped(self):
        ns = _overdue_ns()
        end = 100 * S
        # /diagnostics (1 Hz) last arrived 1.5 s ago: within 3 periods, healthy.
        last = {'/odom': end - S // 100, '/scan': end - S // 20, '/robot_state': end - S // 20,
                '/diagnostics': end - 3 * S // 2}
        assert ns['overdue'](last, end) == ([], [])

    def test_rule_unit_earliest_last_message_picks_the_healthy_slow_topic(self):
        # The superseded rule ("the topic whose last message is earliest is the cause")
        # on the same data names a topic that is still publishing at its nominal rate.
        end = 100 * S
        last = {'/odom': end - S // 100, '/scan': end - S // 20, '/robot_state': end - S // 20,
                '/diagnostics': end - 3 * S // 2}
        assert min(last, key=last.get) == '/diagnostics'

    def test_simultaneous_stop_is_one_group_and_earlier_stop_comes_first(self):
        ns = _overdue_ns()
        end = 100 * S
        last = {'/scan': 80 * S, '/odom': 90 * S, '/robot_state': 90 * S + S // 2, '/diagnostics': 99 * S}
        never, groups = ns['overdue'](last, end)
        assert never == []
        assert groups == [['/scan'], ['/odom', '/robot_state']]

    def test_never_received_topics_are_listed_apart(self):
        ns = _overdue_ns()
        never, groups = ns['overdue']({'/odom': 10 * S}, 11 * S)
        assert never == ['/diagnostics', '/robot_state', '/scan']
        assert groups == [['/odom']]

    def test_gap_longer_than_the_allowed_misses_counts_as_stopped(self):
        ns = _overdue_ns()
        # /odom still arrives, but 0.1 s apart instead of 0.02 s: 4 misses at the window end.
        never, groups = ns['overdue']({'/odom': 10 * S - S // 10, '/scan': 10 * S, '/robot_state': 10 * S,
                                       '/diagnostics': 10 * S}, 10 * S)
        assert groups == [['/odom']] and never == []


# ---------------------------------------------------------------------------
# debugging.md bag inspection sample (ADJ-8) and SequentialReader loop (R19)
# ---------------------------------------------------------------------------

def _bag_info_sample():
    """The documented `ros2 bag info` output: a text fence, or comment lines after the command."""
    found = [f for f in fences(None, files=['debugging.md'])
             if 'Topic information:' in f.code and 'Messages:' in f.code]
    assert len(found) == 1, [f.where for f in found]
    fence = found[0]
    if fence.lang == 'text':
        return '\n'.join(line for line in fence.code.splitlines() if not line.startswith('#'))
    after = fence.code.split('ros2 bag info', 1)[1].splitlines()[1:]
    lines = [re.sub(r'^# ?', '', line) for line in after if line.startswith('#')]
    return '\n'.join(line for line in lines if not line.startswith('Output'))


_HUMBLE_INFO = '''
Files:             b_0.db3
Bag size:          1.2 MiB
Storage id:        sqlite3
Duration:          2.000000000s
Start:             Jan  1 1970 00:00:01.000000000 (1.000000000)
End:               Jan  1 1970 00:00:03.000000000 (3.000000000)
Messages:          3
Topic information: Topic: /b | Type: std_msgs/msg/String | Count: 2 | Serialization Format: cdr
                   Topic: /a | Type: std_msgs/msg/String | Count: 1 | Serialization Format: cdr
'''
_KILTED_INFO = '''
Files:             b_0.mcap
Bag size:          1.2 MiB
Storage id:        mcap
ROS Distro:        kilted
Duration:          2.000000000s
Start:             Jan  1 1970 00:00:01.000000000 (1.000000000)
End:               Jan  1 1970 00:00:03.000000000 (3.000000000)
Messages:          3
Topic information: Topic: /a | Type: std_msgs/msg/String | Count: 1 | Serialization Format: cdr
                   Topic: /b | Type: std_msgs/msg/String | Count: 2 | Serialization Format: cdr
Services:          0
Service information:
Actions:           0
Action information:
'''


def _bag_info_problems(text):
    fields, topics = models.parse_bag_info(text)
    problems = []
    if not topics:
        problems.append('no topic rows')
    if int(fields.get('Messages', -1)) != sum(t['count'] for t in topics):
        problems.append('Messages is not the sum of the topic counts')
    if not re.fullmatch(r'\d+\.\d{9}s', fields.get('Duration', '')):
        problems.append('Duration is not printed with nine decimals')
    storage = fields.get('Storage id')
    files = fields.get('Files', '')
    if storage not in models.STORAGE_SUFFIX or not files.endswith(models.STORAGE_SUFFIX[storage]):
        problems.append(f'Files {files!r} does not match Storage id {storage!r}')
    distro = fields.get('ROS Distro')
    if distro is not None and [t['name'] for t in topics] != sorted(t['name'] for t in topics):
        problems.append('Jazzy and later sort topics by name')
    if distro is not None and distro in models.DEFAULT_STORAGE and storage != models.DEFAULT_STORAGE[distro]:
        problems.append(f'{distro} records {models.DEFAULT_STORAGE[distro]} by default')
    return problems


class TestBagInfoSample:
    def test_documented_sample_is_upstream_output(self):
        try:
            problems = _bag_info_problems(_bag_info_sample())
        except ValueError as exc:
            problems = [str(exc)]
        assert not problems, problems

    def test_parser_controls(self):
        assert _bag_info_problems(_HUMBLE_INFO) == []
        assert _bag_info_problems(_KILTED_INFO) == []
        assert _bag_info_problems(_KILTED_INFO.replace('Messages:          3', 'Messages:          4')) \
            == ['Messages is not the sum of the topic counts']
        assert _bag_info_problems(_KILTED_INFO.replace('b_0.mcap', 'b_0.db3')) \
            == ["Files 'b_0.db3' does not match Storage id 'mcap'"]
        with pytest.raises(ValueError):
            models.parse_bag_info('Topic information:\n  /scan  5000 msgs : sensor_msgs/msg/LaserScan\n')


class _Reader:
    """rosbag2_py.SequentialReader read surface of one distro (READER_API)."""

    def __init__(self, distro, messages, calls):
        self._distro, self._messages, self._calls = distro, list(messages), calls

    def open(self, storage_options, converter_options):
        self._calls.append(('open', storage_options.get('storage_id')))

    def has_next(self):
        return bool(self._messages)

    def __getattr__(self, name):
        if name not in models.READER_API[self._distro]:
            raise AttributeError(name)

        def read():
            self._calls.append((name,))
            if name in models.READER_DEPRECATED.get(self._distro, ()):
                warnings.warn('read_next is deprecated, use read_next_ext', DeprecationWarning, stacklevel=2)
            topic, data, recv = self._messages.pop(0)
            return (topic, data, recv) if name == 'read_next' else (topic, data, recv, recv + 1)
        return read


def _reader_stubs(distro, messages, calls):
    bag = _module('rosbag2_py', SequentialReader=lambda: _Reader(distro, messages, calls),
                  StorageOptions=lambda **kw: kw, ConverterOptions=lambda **kw: kw)
    ser = _module('rclpy.serialization', deserialize_message=lambda data, t: types.SimpleNamespace(ranges=data))
    sensor = _module('sensor_msgs.msg', LaserScan=object)
    return {'rosbag2_py': bag, 'rclpy': _module('rclpy', serialization=ser), 'rclpy.serialization': ser,
            'sensor_msgs': _module('sensor_msgs', msg=sensor), 'sensor_msgs.msg': sensor}


def _run_reader(code, distro):
    calls, printed = [], []
    messages = [('/scan', [0.0] * 3, 1_000_000_000), ('/tf', b'', 1_500_000_000), ('/scan', [0.0] * 4, 2 * S)]
    stubs = _reader_stubs(distro, messages, calls)
    with warnings.catch_warnings():
        warnings.simplefilter('error', DeprecationWarning)
        saved = {k: sys.modules.get(k) for k in stubs}
        sys.modules.update(stubs)
        try:
            exec(compile(code, 'doc_example', 'exec'), {'__name__': 'doc_example', 'print': printed.append})
        finally:
            for key, value in saved.items():
                if value is None:
                    sys.modules.pop(key, None)
                else:
                    sys.modules[key] = value
    return calls, printed


class TestBagReaderAcrossDistros:
    def _code(self):
        return _fence('debugging.md', 'python', 'SequentialReader', 'has_next').code

    @pytest.mark.parametrize('distro', models.DISTROS)
    def test_reader_loop_runs_on_each_distro_api(self, distro):
        calls, printed = _run_reader(self._code(), distro)
        assert printed == ['t=1.000s, ranges=3 points', 't=2.000s, ranges=4 points']
        used = {c[0] for c in calls if c[0] != 'open'}
        assert used <= models.READER_API[distro] - models.READER_DEPRECATED.get(distro, set())

    def test_reader_table_controls(self):
        assert set(models.READER_API) == set(models.DISTROS)
        assert 'read_next' not in models.READER_API['rolling']
        legacy = 'while reader.has_next():\n    topic, data, timestamp = reader.read_next()\n'
        with pytest.raises(AttributeError):
            _run_reader('from rosbag2_py import SequentialReader\nreader = SequentialReader()\n' + legacy, 'rolling')
        with pytest.raises(DeprecationWarning):
            _run_reader('from rosbag2_py import SequentialReader\nreader = SequentialReader()\n' + legacy, 'lyrical')


# ---------------------------------------------------------------------------
# ros2 lifecycle invocations (R20) and ros2 doctor (DEC6-c, A5-7)
# ---------------------------------------------------------------------------

_SHELL_OPERATORS = ('&', '|', '&&', '||', ';', '<', '>', '2>', '2>&1', '>/dev/null')
_FENCE_BLOCK = re.compile(r'^([ \t]*)(`{3,}|~{3,})[^\n]*\n.*?^\1\2[ \t]*$', re.S | re.M)


def _invocations(prefix, files=None):
    """(where, argv after prefix) for every `prefix ...` in bash fences and inline code spans."""
    prefix = list(prefix)
    found = []

    def scan(where, text):
        try:
            words = shlex.split(text, comments=True)
        except ValueError:
            return
        for i in range(len(words) - len(prefix) + 1):
            if words[i:i + len(prefix)] == prefix:
                argv = []
                for w in words[i + len(prefix):]:
                    if w in _SHELL_OPERATORS:
                        break
                    argv.append(w)
                found.append((where, argv))

    for f in fences('bash', files=files):
        for line in join_continuations(f.code).splitlines():
            scan(f.where, line)
    paths = [ROOT / 'references' / n for n in files] if files else sorted((ROOT / 'references').glob('*.md'))
    for path in paths:
        text = _FENCE_BLOCK.sub(lambda m: '\n' * m.group(0).count('\n'), path.read_text(encoding='utf-8'))
        for m in re.finditer(r'`([^`\n]+)`', text):
            if not m.group(1).startswith(' '.join(prefix)):
                continue
            argv = shlex.split(m.group(1))[len(prefix):]
            if argv:  # a bare command name is a mention, not an invocation
                found.append((f'{path.name}:{text.count(chr(10), 0, m.start()) + 1}', argv))
    return found


class TestLifecycleCliArgv:
    def test_every_lifecycle_invocation_parses_on_every_distro(self):
        found = _invocations(['ros2', 'lifecycle'])
        assert len(found) >= 10
        bad = []
        for where, argv in found:
            for distro in models.DISTROS:
                try:
                    models.parse_lifecycle(argv, distro)
                except models.ArgvError as exc:
                    bad.append(f'{where} {distro}: {exc}: ros2 lifecycle {" ".join(argv)}')
        assert not bad, '\n'.join(bad)

    def test_model_controls(self):
        for distro in models.DISTROS:
            with pytest.raises(models.ArgvError):
                models.parse_lifecycle(['list'], distro)
            assert models.parse_lifecycle(['get'], distro).node_name is None
            assert models.parse_lifecycle(['list', '/n'], distro).node_name == '/n'
            with pytest.raises(models.ArgvError):
                models.parse_lifecycle(['set', '/n'], distro)
        assert models.parse_lifecycle(['get', '/n', '--timeout', '2'], 'rolling').timeout == 2.0
        with pytest.raises(models.ArgvError):
            models.parse_lifecycle(['get', '/n', '--timeout', '2'], 'humble')

    def test_known_valid_invocations_are_found(self):
        found = {(w.split(':')[0], ' '.join(a)) for w, a in _invocations(['ros2', 'lifecycle'])}
        assert ('lifecycle-components.md', 'list /lidar_processor') in found
        assert ('debugging.md', 'list /node_name') in found


def _text_fence(name, *needles):
    return _fence(name, 'text', *needles).code


class TestDoctorReference:
    def test_doctor_invocations_parse_on_every_distro(self):
        found = _invocations(['ros2', 'doctor'])
        assert len(found) >= 3
        bad = []
        for where, argv in found:
            for distro in models.DISTROS:
                try:
                    models.doctor_parser(distro).parse_args(argv)
                except models.ArgvError as exc:
                    bad.append(f'{where} {distro}: {exc}: ros2 doctor {" ".join(argv)}')
        assert not bad, '\n'.join(bad)

    def test_summary_samples_match_run_checks_output(self):
        healthy = _text_fence('debugging.md', 'checks passed').strip()
        assert healthy == f'All {models.DOCTOR_CHECK_COUNT} checks passed'
        problem = [line for line in _text_fence('debugging.md', 'Failed modules').splitlines() if line.strip()]
        summary = [line for line in problem if re.fullmatch(r'\d+/\d+ check\(s\) failed', line)]
        assert len(summary) == 1, problem
        failed, total = map(int, re.match(r'(\d+)/(\d+)', summary[0]).groups())
        assert total == models.DOCTOR_CHECK_COUNT
        modules = [line for line in problem if line.startswith('Failed modules: ')]
        assert len(modules) == 1, problem
        categories = modules[0].split()[2:]
        assert set(categories) <= models.DOCTOR_CATEGORIES and len(categories) == failed <= total
        findings = [line for line in problem if line not in summary + modules]
        assert findings and all(re.fullmatch(r'\S+\.py: \S+: UserWarning: .+', line) for line in findings), findings

    def test_report_sample_is_format_print_output(self):
        sample = _text_fence('debugging.md', 'distribution name')
        sections = models.parse_doctor_report(sample)
        values = {name: value for _, items in sections for name, value in items}
        distro = values.get('distribution name')
        assert distro in models.DISTROS
        assert {h for h, _ in sections} <= models.DOCTOR_REPORTS[distro]

    def test_model_controls(self):
        with pytest.raises(models.ArgvError):
            models.doctor_parser('jazzy').parse_args(['--report', '--include-network'])
        with pytest.raises(models.ArgvError):
            models.doctor_parser('humble').parse_args(['--exclude-packages'])
        with pytest.raises(models.ArgvError):
            models.doctor_parser('jazzy').parse_args(['--report', '--report-failed'])
        with pytest.raises(ValueError):
            models.parse_doctor_report('NETWORK CONFIGURATION\n  inet addr: 192.168.1.100\n')
        assert models.parse_doctor_report('\n   RMW MIDDLEWARE\nmiddleware name    : rmw_fastrtps_cpp\n') \
            == [('RMW MIDDLEWARE', [('middleware name', 'rmw_fastrtps_cpp')])]
        assert models.doctor_padding(['topic']) == 8 and models.doctor_padding(['distribution name']) == 21


# ---------------------------------------------------------------------------
# Shell structure helpers for CI, OTA and compose checks (D11, D12, D13, ADJ-6)
# ---------------------------------------------------------------------------

_SEPARATORS = {';', '&&', '||', '|', '&', '{', '}', '(', ')', '((', '))', '\n'}
_KEYWORDS_COND = {'if', 'elif', 'while', 'until'}
_KEYWORDS_END_COND = {'then', 'do'}
_KEYWORDS_OTHER = {'else', 'fi', 'done', '!', 'esac'}


def _shell_tokens(line):
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return None


def _is_redirect(tok):
    return bool(tok) and set(tok) <= set('<>&') and ('<' in tok or '>' in tok)


def _simple_commands(line):
    """Simple commands of one logical shell line with their list/pipeline context.

    Each item: words (assignments and redirections removed), assigns, redirects
    [(op, target)], prev/next operator, captured (inside $(...)), condition (in an
    if/elif/while/until condition).
    """
    tokens = _shell_tokens(line)
    if tokens is None:
        return None
    out, stack = [], []
    state = {'cur': [], 'redirects': [], 'prev': None, 'cond': False}

    def flush(next_op):
        words = list(state['cur'])
        assigns = []
        while words and re.match(r'^[A-Za-z_]\w*=', words[0]):
            assigns.append(words.pop(0))
        if words or assigns or state['redirects']:
            out.append({'words': words, 'assigns': assigns, 'redirects': state['redirects'],
                        'prev': state['prev'], 'next': next_op, 'captured': 'capture' in stack,
                        'condition': state['cond']})
        state['cur'], state['redirects'] = [], []
        state['prev'] = next_op

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == '(' and state['cur'] and state['cur'][-1].endswith('$'):
            prefix = state['cur'][-1][:-1]
            state['cur'][-1:] = [prefix] if prefix else []
            flush('$(')
            stack.append('capture')
        elif tok == ')' and stack:
            flush(')')
            stack.pop()
        elif _is_redirect(tok):
            if state['cur'] and state['cur'][-1].isdigit():
                state['cur'].pop()
            target = tokens[i + 1] if i + 1 < len(tokens) else ''
            state['redirects'].append((tok, target))
            i += 1
        elif tok in _SEPARATORS:
            flush(tok)
            if tok == '(':
                stack.append('sub')
        elif not state['cur'] and tok in _KEYWORDS_COND:
            state['cond'] = True
        elif not state['cur'] and tok in _KEYWORDS_END_COND:
            state['cond'] = False
        elif not state['cur'] and tok in _KEYWORDS_OTHER:
            pass
        else:
            state['cur'].append(tok)
        i += 1
    flush(None)
    return out


def _bash_blocks(name):
    """Logical lines of each bash fence of references/<name>, as (fence, [line, ...])."""
    return [(f, join_continuations(f.code).splitlines()) for f in fences('bash', files=[name])]


def _workflow_runs(name):
    """(fence, job id, job, step, shell, run) for every run step of every container job."""
    found = []
    for f in fences('yaml', files=[name]):
        try:
            doc = yaml.safe_load(f.code)
        except yaml.YAMLError:
            continue  # abstain: not parseable YAML
        if not isinstance(doc, dict) or not isinstance(doc.get('jobs'), dict):
            continue
        wf_shell = ((doc.get('defaults') or {}).get('run') or {}).get('shell')
        for job_id, job in doc['jobs'].items():
            if not isinstance(job, dict):
                continue
            job_shell = ((job.get('defaults') or {}).get('run') or {}).get('shell')
            for step in job.get('steps') or []:
                if isinstance(step, dict) and 'run' in step:
                    shell = step.get('shell') or job_shell or wf_shell
                    found.append((f, job_id, job, step, shell, step['run']))
    return found


# GitHub Actions [gha-container-default-shell]: docs 92b5c4d
# data/reusables/actions/jobs/section-running-jobs-in-a-container.md L6: "The default
# shell for run steps inside a container is sh instead of bash". Without a container
# the Linux default is bash -e {0}.
def _effective_shell(job, shell):
    if shell:
        return shell
    return 'sh' if job.get('container') else 'bash'


_BASH_ONLY = re.compile(r'(?:^|[;&|\s])(?:source\s|\[\[\s)')


class TestContainerWorkflowShell:
    FILES = ('simulation.md', 'testing.md')

    def _checked(self):
        rows = []
        for name in self.FILES:
            for f, job_id, job, step, shell, run in _workflow_runs(name):
                if job.get('container') and _BASH_ONLY.search(run):
                    rows.append((f'{f.where} {job_id}/{step.get("name", "?")}', _effective_shell(job, shell)))
        return rows

    def test_bash_syntax_in_container_jobs_runs_under_bash(self):
        rows = self._checked()
        assert len(rows) >= 2, rows
        bad = [where for where, shell in rows if not str(shell).startswith('bash')]
        assert not bad, bad

    def test_shell_resolution_controls(self):
        assert _effective_shell({'container': 'x'}, None) == 'sh'
        assert _effective_shell({'container': 'x'}, 'bash') == 'bash'
        assert _effective_shell({}, None) == 'bash'
        assert _BASH_ONLY.search('a && source /opt/ros/jazzy/setup.bash')
        assert not _BASH_ONLY.search('. /opt/ros/jazzy/setup.sh')


# Result-independent commands [ros2doctor-cli-humble, ros2doctor-cli-jazzy,
# ros2doctor-cli-rolling, ros2topic-list-exit-humble, ros2node-list-exit-humble,
# ros2topic-echo-timeout-jazzy]: `ros2 doctor --report` returns None after printing
# (doctor.py 0.18.21 L50-54, 0.32.14 L56-60, 0.43.0 L57-63); `ros2 topic list` and
# `ros2 node list` print and return None whatever the graph holds (ros2topic list.py
# 0.18.21 L53-79, ros2node list.py); Jazzy and later `ros2 topic echo --timeout` resolve
# the future with True on timeout and exit 0 (echo.py 0.32.14 L194-195, L212-217,
# L260-281). Their exit status gates nothing unless the output is read.
_RESULT_INDEPENDENT = (
    ('ros2 topic echo --timeout', lambda w: w[:3] == ['ros2', 'topic', 'echo'] and
        any(a == '--timeout' or a.startswith('--timeout=') for a in w[3:])),
    ('ros2 doctor --report', lambda w: w[:2] in (['ros2', 'doctor'], ['ros2', 'wtf']) and
        any(a in ('--report', '-r') for a in w[2:])),
    ('ros2 topic list', lambda w: w[:3] == ['ros2', 'topic', 'list']),
    ('ros2 node list', lambda w: w[:3] == ['ros2', 'node', 'list']),
)


def _ros2_part(words):
    """The ros2 command inside a wrapper such as `timeout 30 docker run ... ros2 ...`."""
    return words[words.index('ros2'):] if 'ros2' in words else []


def _result_independent_gates(lines, last_is_gate=False):
    bad = []
    logical = [line for line in lines if line.strip() and not line.strip().startswith('#')]
    for idx, line in enumerate(logical):
        cmds = _simple_commands(line)
        if not cmds:
            continue
        for k, cmd in enumerate(cmds):
            words = _ros2_part(cmd['words'])
            rows = [name for name, match in _RESULT_INDEPENDENT if match(words)]
            if not rows:
                continue
            consumed = cmd['next'] == '|' or cmd['captured']
            last = last_is_gate and idx == len(logical) - 1 and k == len(cmds) - 1
            gate = cmd['condition'] or cmd['prev'] in ('&&', '||') or cmd['next'] in ('&&', '||') or last
            if gate and not consumed:
                bad.append(f'{rows[0]}: {line.strip()}')
    return bad


class TestResultIndependentGates:
    FILES = ('deployment.md', 'simulation.md')

    def test_no_gate_depends_on_a_result_independent_exit_status(self):
        bad = []
        for name in self.FILES:
            for f, lines in _bash_blocks(name):
                bad += [f'{f.where}: {b}' for b in _result_independent_gates(lines)]
            for f, job_id, job, step, shell, run in _workflow_runs(name):
                lines = join_continuations(run).splitlines()
                bad += [f'{f.where} {job_id}: {b}' for b in _result_independent_gates(lines, last_is_gate=True)]
        assert not bad, '\n'.join(bad)

    def test_controls(self):
        # system-bringup.md bringup_check.sh gates on coreutils timeout and consumed output.
        checked = [b for f, lines in _bash_blocks('system-bringup.md') for b in _result_independent_gates(lines)]
        assert checked == []
        assert _result_independent_gates(['ros2 doctor --report']) == []          # interactive use
        assert _result_independent_gates(['ros2 topic echo --once --timeout 5 /x']) == []
        assert _result_independent_gates(['ros2 topic echo /x --once --timeout 30'], last_is_gate=True)
        assert _result_independent_gates(['if ! docker exec c ros2 topic list > /dev/null 2>&1; then'])
        assert _result_independent_gates(['timeout 30 docker run --rm img ros2 doctor --report > /dev/null || exit 1'])
        assert _result_independent_gates(['ros2 node list | grep -qx /n || exit 1']) == []
        assert _result_independent_gates(['msg=$(ros2 topic echo --once --timeout 5 /x) || exit 1']) == []
        assert _result_independent_gates(['timeout 10 ros2 topic echo --once /x > /dev/null || exit 1']) == []


def _shebang_problems(name):
    return [f'{f.where}+{i}' for f in fences('bash', files=[name])
            for i, line in enumerate(f.code.splitlines()) if i > 0 and line.startswith('#!')]


class TestShebangOnFirstLine:
    def test_deployment_shell_blocks_put_the_shebang_on_line_one(self):
        assert _shebang_problems('deployment.md') == []

    def test_control(self, tmp_path):
        (tmp_path / 'x.md').write_text('```bash\n# server\nls\n#!/bin/bash\nset -e\n```\n```bash\n#!/bin/bash\n```\n')
        found = [f'{f.where}+{i}' for f in fences('bash', references=tmp_path)
                 for i, line in enumerate(f.code.splitlines()) if i > 0 and line.startswith('#!')]
        assert found == ['x.md:2+2']


# ---------------------------------------------------------------------------
# deployment.md compose, OTA and Dockerfile consistency (D12 T21/T22, ADJ-6, D13 T23)
# ---------------------------------------------------------------------------

def _compose_files(name):
    out = []
    for f in fences('yaml', files=[name]):
        try:
            doc = yaml.safe_load(f.code)
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict) and isinstance(doc.get('services'), dict):
            out.append((f, doc))
    return out


def _dockerfiles(name):
    return [f for f in fences('dockerfile', files=[name]) if re.search(r'^FROM\s', f.code, re.M)]


def _env(service):
    env = service.get('environment') or {}
    if isinstance(env, list):
        env = dict(item.split('=', 1) if '=' in item else (item, None) for item in env)
    return {k: (None if v is None else str(v)) for k, v in env.items()}


def _mount_targets(service):
    targets = []
    for vol in service.get('volumes') or []:
        if isinstance(vol, dict):
            targets.append(vol.get('target', ''))
        else:
            parts = str(vol).split(':')
            targets.append(parts[1] if len(parts) > 1 else parts[0])
    return [t.rstrip('/') for t in targets if t]


def _under(path, roots):
    return any(path == r or path.startswith(r + '/') for r in roots)


def _copy_destinations(dockerfile_fences):
    dests = []
    for f in dockerfile_fences:
        for line in join_continuations(f.code).splitlines():
            words = line.split()
            if words and words[0].upper() in ('COPY', 'ADD'):
                args = [w for w in words[1:] if not w.startswith('--')]
                if len(args) >= 2:
                    dests.append(args[-1])
    return dests


def _dockerfile_env(dockerfile_fences, key):
    for f in dockerfile_fences:
        for line in f.code.splitlines():
            m = re.match(rf'^ENV\s+{key}[= ](\S+)', line)
            if m:
                return m.group(1)
    return None


def _compose_commands(lines):
    """(cmd, rest) for docker compose / docker-compose invocations; rest = words after compose."""
    found = []
    for line in lines:
        for cmd in _simple_commands(line) or []:
            w = cmd['words']
            if w[:2] == ['docker', 'compose']:
                found.append((cmd, w[2:]))
            elif w[:1] == ['docker-compose']:
                found.append((cmd, w[1:]))
    return found


_EXEC_VALUE_OPTS = {'-e', '--env', '-u', '--user', '-w', '--workdir', '--index', '--format', '-f', '--env-file'}


def _first_operand(args):
    i = 0
    while i < len(args):
        a = args[i]
        if a in _EXEC_VALUE_OPTS:
            i += 2
        elif a.startswith('-'):
            i += 1
        else:
            return i
    return None


# docker/compose v2.29.0 [compose-container-naming-v2]: pkg/compose/convergence.go
# L311-321 names containers <project>-<service>-<n> unless container_name is set, and
# `docker compose exec` takes a service name (cmd/compose/exec.go L53-57, L84-98)
# [compose-exec-service-v2]; a `VAR=value` prefix reaches only that one command, while .env
# in the project directory is loaded by every command (cmd/compose/compose.go L373-381)
# [compose-exec-loads-project] unless COMPOSE_ENV_FILES names other files
# [compose-env-files-variable]; ${VAR:?msg} fails when VAR is unset
# (compose-spec 12-interpolation.md L15-18) [compose-spec-interpolation]. moby
# daemon/exec.go L132 runs exec with Cmd[0] as the entrypoint, so the image
# ENTRYPOINT is not run [moby-exec-no-entrypoint]. Cyclone DDS reads CYCLONEDDS_URI
# when it creates a participant (cyclonedds 0.10.5 dds_participant.c L110)
# [cyclonedds-uri-env]; the RMW is chosen by RMW_IMPLEMENTATION (rmw_implementation
# functions.cpp 2.15.8 L79-103) [rmw-implementation-selection].
def _compose_problems(name):
    composes, dockerfiles = _compose_files(name), _dockerfiles(name)
    if not composes:
        return None  # abstain: no compose YAML in the document
    problems = []
    services = {s: svc for _, doc in composes for s, svc in doc['services'].items()}
    container_names = {svc.get('container_name') for svc in services.values() if svc.get('container_name')}
    compose_text = '\n'.join(f.code for f, _ in composes)
    interpolated = set(re.findall(r'\$\{(\w+)', compose_text))
    required = set(re.findall(r'\$\{(\w+):\?', compose_text))
    blocks = _bash_blocks(name)
    delivered = set()
    # The env files that the commands load: .env, or those that COMPOSE_ENV_FILES names.
    loaded = {'.env', './.env'} | {name for f, _ in blocks for value in re.findall(
        r'\bCOMPOSE_ENV_FILES=([^\s"\']+)', f.code) for name in value.split(',')}
    for _, lines in blocks:
        for line in lines:
            for cmd in _simple_commands(line) or []:
                if cmd['words'][:1] == ['export']:
                    delivered |= {w.split('=', 1)[0] for w in cmd['words'][1:]}
                written = {target for op, target in cmd['redirects'] if op in ('>', '>>')}
                if loaded & (written | set(cmd['words'][1:])):
                    delivered |= {w.split('=', 1)[0] for w in cmd['words'][1:] if '=' in w}
    copied = _copy_destinations(dockerfiles)
    uses_compose = False
    for f, lines in blocks:
        for line in lines:
            for cmd in _simple_commands(line) or []:
                w = cmd['words']
                if w[:2] in (['docker', 'exec'], ['docker', 'inspect']):
                    i = _first_operand(w[2:])
                    if i is not None and w[2 + i] not in container_names:
                        problems.append(f'{f.where}: docker {w[1]} {w[2 + i]} names no container_name')
        for cmd, rest in _compose_commands(lines):
            uses_compose = True
            for assign in cmd['assigns']:
                var = assign.split('=', 1)[0]
                if var not in interpolated:
                    problems.append(f'{f.where}: {var} is not interpolated by the compose file')
            if rest[:1] == ['exec']:
                i = _first_operand(rest[1:])
                if i is None:
                    continue
                svc = rest[1 + i]
                if svc not in services:
                    problems.append(f'{f.where}: compose exec {svc} is not a service')
                    continue
                if not dockerfiles:
                    continue
                mounts = _mount_targets(services[svc])
                for path in (w for w in rest[2 + i:] if w.startswith('/')):
                    if not (path in copied or _under(path, mounts)
                            or any(d.endswith('/') and path.startswith(d) for d in copied)):
                        problems.append(f'{f.where}: {path} is neither copied into the image nor mounted')
    if uses_compose:
        problems += [f'{v} is required (:?) but never exported or written to a loaded env file'
                     for v in sorted(required - delivered)]
    default_rmw = _dockerfile_env(dockerfiles, 'RMW_IMPLEMENTATION')
    for f, doc in composes:
        by_domain = {}
        for s, svc in doc['services'].items():
            env = _env(svc)
            rmw = env.get('RMW_IMPLEMENTATION') or default_rmw or 'default'
            uri = env.get('CYCLONEDDS_URI')
            if uri is not None and rmw != 'rmw_cyclonedds_cpp':
                problems.append(f'{f.where}: {s} sets CYCLONEDDS_URI but runs {rmw}')
            if uri is not None and uri.startswith('file://') and not _under(uri[len('file://'):], _mount_targets(svc)):
                problems.append(f'{f.where}: {s} CYCLONEDDS_URI {uri} is not inside a mount')
            by_domain.setdefault(env.get('ROS_DOMAIN_ID', '0'), set()).add(rmw)
        problems += [f'{f.where}: domain {d} mixes {sorted(r)}' for d, r in by_domain.items() if len(r) > 1]
    return problems


class TestComposeConsistency:
    def test_deployment_compose_and_scripts_agree(self):
        assert _compose_problems('deployment.md') == []

    def test_controls(self, tmp_path, monkeypatch):
        refs = tmp_path / 'references'
        refs.mkdir()
        compose = ('```yaml\nservices:\n  driver:\n    image: r/i:${IMAGE_TAG:?set}\n'
                   '    environment:\n      - RMW_IMPLEMENTATION=rmw_cyclonedds_cpp\n'
                   '      - CYCLONEDDS_URI=file:///config/c.xml\n    volumes:\n      - ./config:/config:ro\n```\n')
        docker = '```dockerfile\nFROM ros:jazzy\nCOPY docker/check.sh /opt/robot/check.sh\n```\n'
        cases = {
            'ok': compose + docker + '```bash\necho "IMAGE_TAG=$1" > .env\ndocker compose up -d driver\n'
                                     'docker compose exec -T driver /opt/robot/check.sh\n```\n',
            'prefix_only': compose + docker + '```bash\nIMAGE_TAG=v2 docker compose up -d driver\n```\n',
            'own_file': (compose + docker + '```bash\nexport COMPOSE_ENV_FILES=.env,tag.env\n'
                         'save tag.env "IMAGE_TAG=$1"\ndocker compose up -d driver\n```\n'),
            'file_not_loaded': (compose + docker
                                + '```bash\necho "IMAGE_TAG=$1" > tag.env\ndocker compose up -d driver\n```\n'),
            'not_copied': (compose + docker
                           + '```bash\nexport IMAGE_TAG=v2\ndocker compose exec -T driver /opt/x.sh\n```\n'),
            'bad_name': compose + docker + '```bash\nexport IMAGE_TAG=v2\ndocker exec my_robot_driver ls\n```\n',
            'no_rmw': compose.replace('      - RMW_IMPLEMENTATION=rmw_cyclonedds_cpp\n', ''),
            'no_mount': compose.replace('    volumes:\n      - ./config:/config:ro\n', ''),
        }
        found = {}
        for case, text in cases.items():
            (refs / f'{case}.md').write_text(text)
        original = fences
        monkeypatch.setattr(sys.modules[__name__], 'fences',
                            lambda lang=None, files=None, references=None: original(lang, files, refs))
        for case in cases:
            found[case] = _compose_problems(f'{case}.md')
        assert found['ok'] == found['own_file'] == []
        assert found['prefix_only'] == found['file_not_loaded'] == [
            'IMAGE_TAG is required (:?) but never exported or written to a loaded env file']
        assert any('/opt/x.sh' in p for p in found['not_copied'])
        assert any('my_robot_driver' in p for p in found['bad_name'])
        assert any('runs default' in p for p in found['no_rmw'])
        assert any('not inside a mount' in p for p in found['no_mount'])


def _rollback_problems(lines):
    """A check run after the first deployment must run again after the last one."""
    functions, body_of, current = {}, set(), None
    for idx, line in enumerate(lines):
        m = re.match(r'^\s*(\w+)\s*\(\)\s*\{\s*$', line)
        if m:
            current = m.group(1)
            functions[current] = []
            body_of.add(idx)
            continue
        if current is not None:
            body_of.add(idx)
            if line.strip() == '}':
                current = None
            else:
                functions[current].append(line)

    deployers = set()

    def deploys(words):
        return (words[:3] == ['docker', 'compose', 'up'] or words[:2] == ['docker-compose', 'up']
                or bool(words[:1] and words[0] in deployers))

    deployers |= {name for name, body in functions.items()
                  if any(deploys(c['words']) for line in body for c in _simple_commands(line) or [])}
    sequence = [c for idx, line in enumerate(lines) if idx not in body_of for c in _simple_commands(line) or []]
    positions = [k for k, c in enumerate(sequence) if c['words'] and deploys(c['words'])]
    if len(positions) < 2:
        return []

    def identity(words):
        return words[0] if words[0] in functions else tuple(words[:2])

    checks = {identity(c['words']) for c in sequence[positions[0] + 1:positions[1]]
              if c['words'] and not deploys(c['words'])
              and (c['condition'] or c['prev'] in ('&&', '||') or c['next'] in ('&&', '||'))}
    after = {identity(c['words']) for c in sequence[positions[-1] + 1:] if c['words']}
    return sorted(str(c) for c in checks - after)


class TestOtaRollbackRechecks:
    def test_ota_script_rechecks_after_rollback(self):
        blocks = [lines for f, lines in _bash_blocks('deployment.md') if any('compose up' in ln for ln in lines)]
        assert blocks
        assert [p for lines in blocks for p in _rollback_problems(lines)] == []

    def test_controls(self):
        old = ['IMAGE_TAG="${NEW_TAG}" docker-compose up -d --force-recreate',
               'if ! docker exec my_robot_driver ros2 topic list > /dev/null 2>&1; then',
               '  IMAGE_TAG="${OLD_TAG}" docker-compose up -d --force-recreate', '  exit 1', 'fi']
        assert _rollback_problems(old) == ["('docker', 'exec')"]
        good = ['deploy() {', '  docker compose up -d', '}', 'healthy() {', '  check', '}',
                'if deploy a && healthy; then exit 0; fi', 'if deploy b && healthy; then exit 1; fi', 'exit 2']
        assert _rollback_problems(good) == []


# ---------------------------------------------------------------------------
# OTA update and boot checks, run against stand-ins in a temporary directory
# ---------------------------------------------------------------------------

# Models what the script relies on: a variable of the environment wins over the env files
# and a later file over an earlier one [compose-interpolation-precedence,
# compose-env-files-variable]; an unset ${IMAGE_TAG:?} stops the command. FAULTS is a list
# of <step>:<tag>; the state of the "robot" is stack.json and every call goes to log.jsonl.
_DOCKER_SHIM = r'''#!%s -IS
import json, os, sys
STATE, FAULTS, args = os.environ['SHIM_STATE'], os.environ['FAULTS'].split(), sys.argv[1:]
with open(STATE + '/stack.json') as fh:
    stack = json.load(fh)


def log(**entry):
    with open(STATE + '/log.jsonl', 'a') as fh:
        fh.write(json.dumps(entry) + '\n')


def fail(step, tag):
    if step + ':' + tag in FAULTS:
        sys.exit(1)


def show(fields):
    text = args[args.index('-f') + 1]
    for key, value in fields.items():
        text = text.replace('{{' + key + '}}', value)
    sys.exit('unknown field in ' + text if '{{' in text else print(text))


if args[0] == 'pull':
    fail('pull', args[1].split(':')[1])
elif args[0] == 'run':
    fail('run', next(a for a in args if a.startswith('registry.')).split(':')[1])
elif args[:2] == ['image', 'inspect']:
    tag = args[-1].split(':')[1]
    fail('missing', tag)
    show({'.Id': 'sha256:' + tag}) if '-f' in args else None
elif args[:2] == ['container', 'inspect'] or args[0] == 'inspect':
    service = args[-1].removeprefix('id-')
    tag = stack[service]
    # Running stays true between the restarts: docs/sources.json `moby-restarting-state`
    state = next((s for s in ('dead', 'loop') if s + ':' + tag in FAULTS and service == 'navigation'), '')
    show({'.State.Running': 'false' if state == 'dead' else 'true', '.RestartCount': '5' if state == 'loop' else '0',
          '.State.Status': {'dead': 'exited', 'loop': 'restarting'}.get(state, 'running'), '.Image': 'sha256:' + tag,
          '.Config.Image': 'registry.example.com/my_robot:' + tag})
elif args[0] == 'compose':
    args.pop(0)
    files = []
    while args[0] == '--env-file':
        files.append(args[1])
        del args[:2]
    files = files or [f for f in os.environ.get('COMPOSE_ENV_FILES', '').split(',') if f]
    env = {}
    for name in files or ['.env'] * os.path.isfile('.env'):
        with open(name) as fh:
            env.update(line.strip().split('=', 1) for line in fh if '=' in line)
    env.update(os.environ)
    tag = env.get('IMAGE_TAG') or sys.exit('required variable IMAGE_TAG is missing a value')
    if args[0] == 'up':
        log(step='up', tag=tag, other=env.get('OTHER'))
        fail('up', tag)
        if 'stay:' + tag not in FAULTS:
            stack.update({service: tag for service in args[1:] if service in stack})
            with open(STATE + '/stack.json', 'w') as fh:
                json.dump(stack, fh)
    elif args[0] == 'ps':
        print('id-' + args[-1])
    elif args[0] == 'exec':
        if args[1:] != ['-T', 'driver', '/entrypoint.sh', '/opt/robot/health_check.sh']:
            sys.exit('not the health check in the environment of the driver: ' + ' '.join(args))
        with open('current_tag') as fh:
            log(step='health', tag=stack['driver'], recorded=fh.read().strip())
        if 'lock:' + stack['driver'] in FAULTS:  # from now on current_tag cannot be written
            os.remove('current_tag')
            os.mkdir('current_tag')
        fail('health', stack['driver'])
    else:
        sys.exit('unexpected compose command ' + args[0])
else:
    sys.exit('unexpected docker command ' + args[0])
''' % sys.executable

# Prints the node list and then 20,000 other names, as a large graph does.
_ROS2_SHIM = r'''#!%s -IS
import os, sys
if sys.argv[1:3] == ['node', 'list']:
    print(os.environ['NODES'], *('/other_%%d' %% i for i in range(20000)), sep='\n')
''' % sys.executable


def _run_with_shims(tmp_path, code, shims, args=(), **env):
    """Run a script of the documents. Its PATH holds the stand-ins and a few file tools only."""
    bindir, script = tmp_path / 'bin', tmp_path / 'script.sh'
    bindir.mkdir()
    for name, body in {'sleep': '#!/bin/sh\n', **shims}.items():
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    for tool in ('cat', 'grep', 'mv', 'timeout'):
        (bindir / tool).symlink_to(shutil.which(tool))
    script.write_text(code)
    return subprocess.run([shutil.which('bash'), str(script), *args], cwd=tmp_path, timeout=30,
                          env={'PATH': str(bindir), 'HOME': str(tmp_path), **env},
                          capture_output=True, text=True)


_KEEP = 'OTHER=keep\n'
# case: (faults, exit status, tag that runs afterwards, what differs from the plain start)
_OTA_CASES = {
    'success': ('', 0, 'v2', {}),
    'inherited tag': ('', 0, 'v2', {'env': {'IMAGE_TAG': 'pinned'}}),
    'old tag in .env': ('', 0, 'v2', {'.env': _KEEP + 'IMAGE_TAG=v0\n'}),
    'no .env': ('', 0, 'v2', {'.env': None}),
    'pull fails': ('pull:v2', 2, 'v1', {}),
    'pre-flight fails': ('run:v2', 2, 'v1', {}),
    'no rollback image': ('missing:v1', 2, 'v1', {}),
    'no known-good tag': ('', 2, 'v1', {'current_tag': None}),
    'empty known-good tag': ('', 2, 'v1', {'current_tag': '\n'}),
    'up fails': ('up:v2', 1, 'v1', {}),
    'unhealthy': ('health:v2', 1, 'v1', {}),
    'unhealthy, inherited tag': ('health:v2', 1, 'v1', {'env': {'IMAGE_TAG': 'pinned'}}),
    'old containers stay': ('stay:v2', 1, 'v1', {}),
    'a service is down': ('dead:v2', 1, 'v1', {}),
    'crash loop': ('loop:v2', 1, 'v1', {}),
    'recorded tag again': ('', 0, 'v1', {'start': 'v2', 'to': 'v1'}),
    'both unhealthy': ('health:v2 health:v1', 2, 'v1', {}),
    'rollback not applied': ('dead:v2 stay:v1', 2, 'v2', {}),
    'rollback up fails': ('health:v2 up:v1', 2, 'v2', {}),
    'tag file not writable': ('', 2, 'v1', {'tag file': None}),
    'state not writable': ('lock:v2', 2, 'v1', {}),
}


def _ota_script():
    return _fence('deployment.md', 'bash', 'ota_update.sh NEW_TAG', 'compose up').code


def _ota_problems(tmp_path, code, case):
    """What one case of the table shows when the update script runs, from v1 to v2 if the case names no other tags."""
    faults, status, runs, changed = _OTA_CASES[case]
    start, target = changed.get('start', 'v1'), changed.get('to', 'v2')
    robot, state = tmp_path / 'robot', tmp_path / 'state'
    robot.mkdir(parents=True)
    state.mkdir()
    (state / 'stack.json').write_text(json.dumps(dict.fromkeys(('driver', 'perception', 'navigation'), start)))
    files = {'.env': _KEEP, 'current_tag': 'v1\n'}
    files.update((k, v) for k, v in changed.items() if k in files)
    for name, text in files.items():
        if text is not None:
            (robot / name).write_text(text)
    if 'tag file' in changed:  # root ignores file modes; nobody can write over a directory
        (robot / re.search(r'COMPOSE_ENV_FILES=([\w.]+)$', code, re.M).group(1)).mkdir()
    code, moved = re.subn(r'^cd /opt/robot\b', f'cd {shlex.quote(str(robot))}', code, flags=re.M)
    assert moved == 1, 'the script does not enter the project directory once'
    run = _run_with_shims(tmp_path, code, {'docker': _DOCKER_SHIM}, [target], SHIM_STATE=str(state),
                          FAULTS=faults, **changed.get('env', {}))
    log_file = state / 'log.jsonl'
    log = [json.loads(line) for line in log_file.read_text().splitlines()] if log_file.exists() else []
    stack = set(json.loads((state / 'stack.json').read_text()).values())
    recorded = (robot / 'current_tag').read_text() if (robot / 'current_tag').is_file() else None
    problems = []
    if run.returncode != status:
        problems.append(f'exit status {run.returncode}, expected {status}: {run.stderr}')
    if stack != {runs}:
        problems.append(f'{stack} runs, expected {runs}')
    if recorded != (target + '\n' if status == 0 else None if 'lock' in faults else files['current_tag']):
        problems.append(f'current_tag is {recorded!r}')
    if ((robot / '.env').read_text() if (robot / '.env').exists() else None) != files['.env']:
        problems.append('.env was changed')
    if any(e['step'] == 'up' and e['other'] != ('keep' if files['.env'] else None) for e in log):
        problems.append('compose does not get the other settings of .env')
    if any(e['step'] == 'health' and e['recorded'] != 'v1' for e in log):
        problems.append('current_tag was changed before the check')
    return problems


class TestOtaUpdateMockRun:
    @pytest.mark.parametrize('case', _OTA_CASES)
    def test_exit_status_matches_what_runs_and_what_is_recorded(self, tmp_path, case):
        assert _ota_problems(tmp_path, _ota_script(), case) == []

    @pytest.mark.parametrize('old, new, case', [
        ('unset IMAGE_TAG\n', '', 'inherited tag'),
        ('    runs_tag "$1" &&\n', '', 'old containers stay'),
        ('{{.State.Status}}', 'running', 'a service is down'),
        ("{{.State.Status}} {{.RestartCount}} {{.Image}}' \"$container\")\" \\\n      = \"running 0",
         "{{.State.Running}} {{.Image}}' \"$container\")\" \\\n      = \"true", 'crash loop'),
        ('driver /entrypoint.sh ', 'driver ', 'success'),
        ('exec -T driver', 'exec -T perception', 'success'),
        ('health_check.sh &&\n', 'health_check.sh\n', 'unhealthy'),
        ('write_file image.env', 'write_file .env', 'success'),
        ('COMPOSE_ENV_FILES=.env,image.env', 'COMPOSE_ENV_FILES=image.env', 'success'),
        ('COMPOSE_ENV_FILES=.env,image.env', 'COMPOSE_ENV_FILES=image.env,.env', 'old tag in .env'),
        ('  write_file image.env', '  write_file current_tag "$1" &&\n  write_file image.env', 'success'),
        ('write_file current_tag "$1"\n', 'write_file current_tag "$1" || true\n', 'state not writable'),
        ('  exit 1\n', '  exit 0\n', 'unhealthy'),
        ('|| refuse "cannot pull ${NEW_TAG}"', '', 'pull fails'),
    ])
    def test_wrong_edit_is_found(self, tmp_path, old, new, case):
        code = _ota_script()
        assert old in code
        assert _ota_problems(tmp_path, code.replace(old, new), case)

    @pytest.mark.parametrize('case', ['success', 'unhealthy', 'state not writable'])
    def test_harmless_edit_passes(self, tmp_path, case):
        code = _ota_script().replace('switch_to', 'activate').replace('successful.', 'done')
        code = code.replace('&& mv -fT "$1.new" "$1"', '|| return 1\n  mv -fT "$1.new" "$1"')
        assert _ota_problems(tmp_path, code.replace('image.env', 'tag.env'), case) == []


# colcon-bash 8bd92d3 prefix_chain.bash.em L11 [colcon-prefix-chain-trace] reads
# COLCON_TRACE without a default.
_SETUP_BASH = 'if [ -n "$COLCON_TRACE" ]; then echo trace; fi\nexport SOURCED="$SOURCED+"\n'


def _graph_check(tmp_path, code, listed=lambda node: node, setup=_SETUP_BASH):
    """Run a boot or health check whose stand-in ros2 lists the required nodes as `listed` says."""
    for path in ('opt/ros/jazzy/setup.bash', 'opt/robot/ws/install/setup.bash'):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text(setup)
    code = code.replace('/opt/', f'{tmp_path}/opt/')
    code, waits = re.subn(r'SECONDS \+ \d+', 'SECONDS + 0', code)  # one poll, no waiting
    assert waits == 1
    nodes = re.search(r'^REQUIRED_NODES=\((.*)\)$', code, re.M).group(1).split()
    return _run_with_shims(tmp_path, code, {'ros2': _ROS2_SHIM}, ROS_DISTRO='jazzy',
                           NODES='\n'.join(map(listed, nodes)))


class TestGraphCheckMockRun:
    SCRIPTS = (('system-bringup.md', 'bringup_check.sh'), ('deployment.md', 'docker/health_check.sh ->'))

    @pytest.mark.parametrize('name, needle', SCRIPTS)
    def test_large_graph_passes_and_similar_names_do_not(self, tmp_path, name, needle):
        code = _fence(name, 'bash', needle, 'REQUIRED_NODES').code
        run = _graph_check(tmp_path / 'ok', code)
        assert run.returncode == 0 and 'OK' in run.stdout, run.stderr
        for i, listed in enumerate((lambda n: n + '_old', lambda n: '/robot_1' + n)):
            run = _graph_check(tmp_path / str(i), code, listed)
            assert run.returncode == 1 and 'never appeared' in run.stdout + run.stderr
        quiet = re.sub(r'grep -Fx (\S+) > /dev/null', r'grep -Fqx \1', code)
        assert quiet != code and _graph_check(tmp_path / 'quiet', quiet).returncode == 1

    def test_environment_that_cannot_be_sourced_stops_the_boot_check(self, tmp_path):
        code = _fence('system-bringup.md', 'bash', 'bringup_check.sh').code
        assert _graph_check(tmp_path / 'broken', code, setup='return 3\n').returncode == 3
        no_distro = _graph_check(tmp_path / 'missing', code.replace('ROS_DISTRO', 'ROS_DISTRO_X'))
        assert no_distro.returncode != 0 and 'OK' not in no_distro.stdout
        early = code.replace('set -eo pipefail', 'set -euo pipefail')
        assert early != code and 'COLCON_TRACE' in _graph_check(tmp_path / 'early', early).stderr


_STOPS_READING = re.compile(r'\|\s*(?:head\b|grep\s+(?:-\S+\s+)*(?:-[A-Za-z]*[qm]|--(?:quiet|silent|max-count)\b))')


def _strict_mode_problems(code):
    """Lines that source an environment under `set -u`, or end a pipe early under pipefail."""
    on, bad = set(), []
    for line in join_continuations(code).splitlines():
        for sign, flags, name in re.findall(r'([-+])(\w+)(?:\s+(pipefail|nounset))?',
                                            line.split('#')[0] if re.match(r'\s*set\s+[-+]', line) else ''):
            options = {name} | ({'nounset'} if 'u' in flags else set())
            on = on | options if sign == '-' else on - options
        if line.lstrip().startswith('#'):
            continue
        if 'nounset' in on and re.match(r'\s*(?:source|\.)\s+\S*setup\.(?:ba)?sh', line):
            bad.append(line.strip())
        if 'pipefail' in on and _STOPS_READING.search(line):
            bad.append(line.strip())
    return bad


class TestStrictModeShellBlocks:
    def test_all_documents(self):
        blocks = [f for base in (REFS, ROOT / 'docs', ROOT) for f in fences(('bash', 'sh'), references=base)]
        assert sum('pipefail' in f.code for f in blocks) >= 4
        assert [f'{f.where}: {p}' for f in blocks for p in _strict_mode_problems(f.code)] == []

    def test_controls(self):
        source, quiet = 'source /opt/ros/jazzy/setup.bash\n', 'ros2 node list | grep -qx /n\n'
        for wrong in ('set -euo pipefail\n' + source, 'set -o nounset\n' + source, 'set -euo pipefail\n' + quiet,
                      'set -o pipefail\nros2 topic list | head -1\n'):
            assert len(_strict_mode_problems(wrong)) == 1, wrong
        for fine in (source + 'set -euo pipefail\n', 'set -eu\nset +u\n' + source + 'set -u\n', 'set -e\n' + quiet,
                     'set -euo pipefail\nros2 node list | grep -Fx /n > /dev/null\ngrep -q x <<< "$y"\n',
                     'set -euo pipefail\n# not ' + quiet):
            assert _strict_mode_problems(fine) == [], fine


# rosdep [rosdep-dependency-types]: f073f7f src/rosdep2/main.py L399-403 adds
# -t/--dependency-types; without it every type except doc is installed. osrf
# docker_images e853b4a ros/manifest.yaml lists ros:<distro> as an alias of the
# ros-base tag [osrf-ros-image-aliases], whose Dockerfile L3-17 installs build-essential, colcon and rosdep and
# runs rosdep init; ros-core does neither [osrf-ros-base-image, osrf-ros-core-image].
_BASE_HAS_BUILD_TOOLS = {'ros-base': True, 'ros-core': False}


def _image_variant(image):
    m = re.match(r'^(?:osrf/)?ros:([a-z]+)(?:-(ros-core|ros-base|perception|desktop|desktop-full))?(?:-\w+)?$', image)
    if not m:
        return None
    return m.group(2) or 'ros-base'


def _stages(code):
    stages = []
    for line in join_continuations(code).splitlines():
        m = re.match(r'^FROM\s+(?:--\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?', line, re.I)
        if m:
            stages.append({'image': m.group(1), 'name': m.group(2), 'lines': []})
        elif stages:
            stages[-1]['lines'].append(line)
    return stages


def _runtime_stage_problems(code):
    stages = _stages(code)
    if len(stages) < 2:
        return []
    names = {s['name'] for s in stages[:-1] if s['name']} | {str(i) for i in range(len(stages) - 1)}
    last = stages[-1]
    if not any(re.match(rf'^COPY\s+--from=({"|".join(map(re.escape, names))})\s', ln) for ln in last['lines']):
        return []  # not a runtime stage by structure
    problems = []
    for line in last['lines']:
        for cmd in _simple_commands(line.removeprefix('RUN ')) or []:
            w = cmd['words']
            if w[:2] == ['rosdep', 'install'] and not any(
                    a in ('-t', '--dependency-types') or a.startswith('--dependency-types=') for a in w):
                problems.append('runtime rosdep install without --dependency-types')
    for stage in stages:
        variant = _image_variant(stage['image'])
        claims = [ln for ln in stage['lines'] if ln.lstrip().startswith('#') and 'no build tools' in ln.lower()]
        if claims and _BASE_HAS_BUILD_TOOLS.get(variant):
            problems.append(f'{stage["image"]} ({variant}) has build tools, the stage claims none')
    return problems


class TestRuntimeStage:
    def test_deployment_runtime_stage_installs_exec_dependencies_only(self):
        found = [f for f in _dockerfiles('deployment.md') if len(_stages(f.code)) >= 2]
        assert found
        assert [p for f in found for p in _runtime_stage_problems(f.code)] == []

    def test_controls(self):
        base = 'FROM ros:jazzy AS builder\nRUN colcon build\nFROM ros:jazzy-ros-core\n'
        assert _runtime_stage_problems(base + 'COPY --from=builder /a /a\nRUN rosdep install --from-paths s -y\n')
        assert _runtime_stage_problems(base + 'COPY --from=0 /a /a\nRUN rosdep install -t exec --from-paths s\n') == []
        assert _runtime_stage_problems(base + 'RUN rosdep install --from-paths s -y\n') == []  # no COPY --from
        claimed = _runtime_stage_problems('FROM ros:jazzy AS b\nFROM ros:jazzy AS deploy\n# no build tools\n'
                                          'COPY --from=b /a /a\n')
        assert claimed == ['ros:jazzy (ros-base) has build tools, the stage claims none']
        assert _image_variant('ros:jazzy') == 'ros-base' and _image_variant('ros:jazzy-ros-core-noble') == 'ros-core'


# ---------------------------------------------------------------------------
# runtime-provenance.md: who decides where each file comes from (ADJ-7)
# ---------------------------------------------------------------------------

def _markdown_tables(name):
    tables, current = [], None
    for line in (ROOT / 'references' / name).read_text(encoding='utf-8').splitlines():
        if line.startswith('|'):
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            if current is None:
                current = {'header': cells, 'rows': []}
                tables.append(current)
            elif not all(set(c) <= set('-: ') for c in cells):
                current['rows'].append(cells)
        else:
            current = None
    return tables


def _provenance_facts(cells):
    located, decides = cells[1].lower(), cells[2].lower()
    if 'ros2 launch' in decides:
        decider = 'ros2 launch'
    elif 'launch process' in decides:
        decider = 'launch'
    elif 'built the path' in decides or 'builds the path' in decides:
        decider = 'path'
    elif 'that process' in decides or 'container' in decides:
        decider = 'loading process'
    else:
        decider = None
    return {'index': 'ament index' in located.split(';')[0], 'decider': decider}


class TestProvenanceTable:
    def test_table_matches_upstream_lookup(self):
        tables = [t for t in _markdown_tables('runtime-provenance.md')
                  if [h.lower() for h in t['header'][:1]] == ['file'] and len(t['header']) == 3]
        assert len(tables) == 1
        rows = {}
        for cells in tables[0]['rows']:
            key = next((k for k in models.PROVENANCE_ROWS if cells[0].lower().startswith(k)), None)
            assert key is not None, cells[0]
            rows[key] = _provenance_facts(cells)
        assert rows == models.PROVENANCE_ROWS

    def test_fact_extraction_controls(self):
        assert _provenance_facts(['Parameter YAML', 'ament index of the share directory', 'the launch process']) \
            == {'index': True, 'decider': 'launch'}
        assert _provenance_facts(['Launch file', 'path opened as given', 'the `ros2 launch` process']) \
            == {'index': False, 'decider': 'ros2 launch'}
