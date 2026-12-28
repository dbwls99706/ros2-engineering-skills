"""R15: the CLI daemon statements follow ros2cli's port rule and verb arguments."""

import re
import shlex

from tests.doc_fences import REFERENCES, fences


def daemon_port(domain_id):
    # ros2cli/daemon/__init__.py get_port(): 11511 + ROS_DOMAIN_ID
    # (0.18.21 L34-35, 0.32.14 L35-36, 0.43.0 L32-33).
    return 11511 + int(domain_id)


# A changed variable makes the daemon stale only if the daemon the next CLI call
# reaches is the old one. ROS_DOMAIN_ID selects another port, so another daemon;
# is_daemon_running() checks connectivity only (daemon.py 0.32.14 L66-72), so a
# changed RMW or discovery variable keeps reaching the old daemon.
def makes_daemon_stale(variable):
    return daemon_port(0) == daemon_port(0 if variable != 'ROS_DOMAIN_ID' else 1)


# Verbs that call ros2cli.node.strategy.add_arguments and so accept --no-daemon
# (ros2node/verb/list.py imports it at L17 and calls it at L28 in 0.32.14 and 0.43.0;
# add_arguments defines --no-daemon at strategy.py 0.18.21 L78 ... 0.43.0 L85).
NO_DAEMON_VERBS = {('node', 'list')}
FILES = ('deployment.md', 'runtime-provenance.md')


def stale_causes(text):
    """Variables a sentence names as making the daemon show old data."""
    causes = []
    for sentence in re.split(r'(?<=[.!?])\s+', ' '.join(text.split())):
        stale = re.search(r'old configuration|until it is restarted|stale|restart', sentence)
        if 'daemon' in sentence and stale and 'change' in sentence:
            causes += re.findall(r'`(ROS_DOMAIN_ID|RMW_IMPLEMENTATION|ROS_[A-Z_]+)`', sentence)
            if re.search(r'discovery (variables|env)', sentence):
                causes.append('ROS_AUTOMATIC_DISCOVERY_RANGE')
    return causes


class TestDaemonFacts:
    def test_stale_causes_follow_the_port_rule(self):
        checked = 0
        for name in FILES:
            causes = stale_causes((REFERENCES / name).read_text(encoding='utf-8'))
            checked += len(causes)
            assert all(makes_daemon_stale(variable) for variable in causes), (name, causes)
        assert checked

    def test_port_statements_match(self):
        for name in FILES:
            text = ' '.join((REFERENCES / name).read_text(encoding='utf-8').split())
            for base in re.findall(r'port (\d+) \+ `ROS_DOMAIN_ID`', text):
                assert int(base) == daemon_port(0), (name, base)

    def test_no_daemon_commands_use_verbs_that_accept_it(self):
        found = 0
        for fence in fences(('bash', 'sh'), files=list(FILES) + ['debugging.md']):
            for line in fence.code.splitlines():
                if '--no-daemon' in line and line.strip().startswith('ros2 '):
                    argv = shlex.split(line, comments=True)
                    found += 1
                    assert (argv[1], argv[2]) in NO_DAEMON_VERBS, (fence.where, line)
        assert found

    def test_rule_flags_the_domain_id_as_a_stale_cause(self):
        old = ('If you change `ROS_DOMAIN_ID` or `RMW_IMPLEMENTATION` after the daemon starts, CLI '
               'commands will show data from the old configuration until the daemon is restarted.')
        assert not all(makes_daemon_stale(v) for v in stale_causes(old))
