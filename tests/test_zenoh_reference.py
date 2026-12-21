"""R13 / F08: the Zenoh setups in the references connect, and their config paths load.

The multi-robot fence is turned into a graph of routers and node sessions with
rmw_zenoh's default configs; robots must reach each other through it. Every
`ZENOH_*_CONFIG_URI` assignment is evaluated by real shells in a directory whose
name has spaces, and the value must name the config file the way
zenoh_config.cpp reads it: as a plain filesystem path.
"""

from collections import deque
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from tests.doc_fences import fences

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'zenoh_counterexample'
# rmw_zenoh_cpp config/DEFAULT_RMW_ZENOH_SESSION_CONFIG.json5 (0.1.11, 0.2.13, 0.6.10,
# 0.10.9, 0.14.2): mode "peer" (L12), connect ["tcp/localhost:7447"] (L52), multicast
# scouting disabled (L150). DEFAULT_RMW_ZENOH_ROUTER_CONFIG.json5: mode "router" (L13),
# empty connect block (L32), listen "tcp/[::]:7447" (L101).
DEFAULT_SESSION_CONNECT = ('tcp/localhost:7447',)
DEFAULT_ROUTER_CONNECT = ()
ROUTER_PORT = '7447'
# zenoh_config.cpp: the variable's value goes to zenoh::Config::from_file
# (0.2.13 L72, 0.14.2 L80), a path, not a URI.
CONFIG_VARIABLES = ('ZENOH_ROUTER_CONFIG_URI', 'ZENOH_SESSION_CONFIG_URI')


def _host_kind(label):
    label = label.lower()
    return 'central' if 'central' in label else 'robot' if 'robot' in label else None


def zenoh_hosts(code):
    """{host kind: {'router': connect endpoints or None, 'nodes': connect endpoints or None}}."""
    hosts, current, section_comments = {}, None, []
    for raw in code.splitlines():
        line = raw.strip()
        if line.startswith('#'):
            kind = _host_kind(line)
            if kind and not line.startswith('#   '):
                current, section_comments = kind, []
            section_comments.append(line)
            continue
        command, _, trailing = line.partition('#')
        kind = _host_kind(trailing) or current
        if not command.strip() or kind is None:
            continue
        host = hosts.setdefault(kind, {'router': None, 'nodes': None, 'router_config': None})
        if re.match(r'export ZENOH_ROUTER_CONFIG_URI=', command):
            endpoints = []
            for comment in section_comments:
                block = re.search(r'connect:\s*\{\s*endpoints:\s*\[([^\]]*)\]', comment)
                if block:
                    endpoints += re.findall(r'"([^"]+)"', block.group(1))
            host['router_config'] = tuple(endpoints)
        elif re.search(r'ros2 run rmw_zenoh_cpp rmw_zenohd', command):
            host['router'] = host['router_config'] if host['router_config'] is not None \
                else DEFAULT_ROUTER_CONNECT
        elif re.search(r'RMW_IMPLEMENTATION=rmw_zenoh_cpp', command):
            host['nodes'] = DEFAULT_SESSION_CONNECT
    return hosts


def robots_connected(hosts):
    """True when nodes on two robots built from the 'robot' host reach each other."""
    graph = {}

    def link(a, b):
        graph.setdefault(a, set()).add(b)
        graph.setdefault(b, set()).add(a)

    instances = {'central': ['central'], 'robot': ['robotA', 'robotB']}
    for kind, spec in hosts.items():
        for name in instances.get(kind, []):
            for role in ('router', 'nodes'):
                endpoints = spec[role]
                if endpoints is None:
                    continue
                graph.setdefault((name, role), set())
                for endpoint in endpoints:
                    target_host = name if 'localhost' in endpoint else (
                        'central' if 'central' in endpoint else None)
                    if target_host and endpoint.endswith(':' + ROUTER_PORT) \
                            and hosts.get(_host_kind(target_host) or 'robot', {}).get('router') is not None:
                        link((name, role), (target_host, 'router'))
    start, goal = ('robotA', 'nodes'), ('robotB', 'nodes')
    if start not in graph:
        return False
    seen, queue = {start}, deque([start])
    while queue:
        here = queue.popleft()
        if here == goal:
            return True
        for nxt in graph.get(here, ()):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return False


def _multi_robot_fences(references=None):
    found = [f for f in fences('bash', files=['multi-robot.md'], references=references)
             if 'rmw_zenohd' in f.code]
    assert found, 'no Zenoh fence in multi-robot.md'
    return found


class TestZenohMultiRobotGraph:
    def test_robots_reach_each_other(self):
        for fence in _multi_robot_fences():
            hosts = zenoh_hosts(fence.code)
            assert {'central', 'robot'} <= set(hosts), (fence.where, hosts)
            assert robots_connected(hosts), (fence.where, hosts)

    def test_counterexample_has_no_path(self):
        fence = _multi_robot_fences(FIXTURES)[0]
        hosts = zenoh_hosts(fence.code)
        assert hosts['robot']['router'] is None and not robots_connected(hosts)


def config_assignments(references=None, files=('communication.md', 'multi-robot.md')):
    found = []
    for fence in fences(('bash', 'sh'), files=list(files), references=references):
        for line in fence.code.splitlines():
            if re.match(r'\s*export (%s)=' % '|'.join(CONFIG_VARIABLES), line):
                found.append((fence.where, line.strip()))
    return found


def evaluate(shell, line, workdir):
    variable = re.match(r'export (\w+)=', line).group(1)
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(workdir)}
    result = subprocess.run([shell, '-c', '%s\nprintf "%%s" "$%s"' % (line, variable)],
                            cwd=workdir, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, (shell, line, result.stderr)
    return result.stdout


def load_config(value):
    """Model of zenoh::Config::from_file as rmw_zenoh calls it: open the path as given."""
    with open(value, encoding='utf-8') as handle:
        return handle.read()


def _shells():
    found = [shell for shell in ('bash', 'dash') if shutil.which(shell)]
    if not found:
        pytest.skip('no POSIX shell to evaluate the assignments')
    return found


class TestZenohConfigPaths:
    def test_assignments_name_a_loadable_file_from_a_path_with_spaces(self, tmp_path):
        assignments = config_assignments()
        assert assignments
        workdir = tmp_path / 'robot configs'
        workdir.mkdir()
        for shell in _shells():
            for where, line in assignments:
                for name in (None, 'zenoh config with spaces.json5'):
                    text = line
                    if name:
                        original = re.search(r'([\w.-]+\.json5)', line).group(1)
                        text = line.replace(original, name)
                    value = evaluate(shell, text, workdir)
                    assert not value.startswith('file:'), (where, shell, value)
                    assert os.path.isabs(value), (where, shell, value)
                    Path(value).write_text('{ mode: "client" }\n', encoding='utf-8')
                    assert load_config(value) == '{ mode: "client" }\n', (where, shell, value)
        # The router examples of communication.md and multi-robot.md and the session example.
        assert len(assignments) >= 3, assignments

    def test_counterexample_uri_does_not_load(self, tmp_path):
        (where, line), = config_assignments(FIXTURES, files=('communication.md',))
        workdir = tmp_path / 'robot configs'
        workdir.mkdir()
        (workdir / 'zenoh_client_config.json5').write_text('{}', encoding='utf-8')
        value = evaluate(_shells()[0], line, workdir)
        assert value.startswith('file://')
        with pytest.raises(OSError):
            load_config(value)
