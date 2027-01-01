"""Refuse to start a ROS gate outside the isolated test container.

The gates that start nodes, publish commands or load mock hardware are meant for
tests/run_ros2_tests.sh: a container with --network none and no device. Run directly
on a robot's or a developer's machine they would join whatever ROS graph is there. A
gate calls refused() before it starts a process, a node or a publisher. The core suite runs
this file (`python3 tests/gate_isolation.py core`) before its first gate.

This looks at what the process can observe, not at a variable: the interfaces of its
network namespace, the mark a container engine leaves, and device files. It does not
prove isolation. A robot process in the same network namespace would still be
reachable, and neither ROS_DOMAIN_ID nor a localhost-only setting separates it.
"""

import fcntl
import glob
import os
import socket
import struct
import sys

CONTAINER_MARKS = ('/.dockerenv', '/run/.containerenv')  # Docker, Podman
DEVICES = ('/dev/ttyS*', '/dev/ttyUSB*', '/dev/ttyACM*', '/dev/ttyAMA*', '/dev/ttyTHS*',
           '/dev/i2c-*', '/dev/spidev*', '/dev/gpiochip*', '/dev/bus/usb')
UDP_TABLES = ('/proc/net/udp', '/proc/net/udp6')
SIOCGIFFLAGS, IFF_UP, IFF_LOOPBACK = 0x8913, 0x1, 0x8  # Linux netdevice(7)


def interfaces_up():
    """Names of the interfaces that are up in this network namespace, loopback aside."""
    names = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as query:
        for _, name in socket.if_nameindex():
            answer = fcntl.ioctl(query, SIOCGIFFLAGS, struct.pack('40s', name.encode()))
            flags = struct.unpack_from('H', answer, 16)[0]
            if flags & IFF_UP and not flags & IFF_LOOPBACK:
                names.append(name)
    return names


def domain_ports(domain):
    """UDP ports of this ROS domain (DDS: 7400 + 250 * domain) that something here has open."""
    ports = set()
    for table in filter(os.path.exists, UDP_TABLES):
        with open(table, encoding='ascii') as lines:
            ports |= {int(line.split()[1].rpartition(':')[2], 16) for line in list(lines)[1:]}
    first = 7400 + 250 * domain
    return sorted(port for port in ports if first <= port < first + 250)


def problem(domain=None):
    """What contradicts an isolated test container, or None. With a domain, an open DDS port of it does."""
    interfaces = interfaces_up()
    if interfaces:
        return 'network interfaces are up: %s' % ', '.join(interfaces)
    if not any(map(os.path.exists, CONTAINER_MARKS)):
        return 'this is not a container'
    devices = [path for pattern in DEVICES for path in glob.glob(pattern)]
    if devices:
        return 'devices are present: %s' % ', '.join(devices)
    ports = domain_ports(domain) if domain is not None else []
    if ports:
        return 'another participant uses ROS domain %d (UDP %s)' % (domain, ', '.join(map(str, ports)))
    return None


def refused(domain=None, suite='reference'):
    """True, with the reason printed, when a gate of this suite must not start."""
    found = problem(domain)
    if found is None:
        return False
    print('FAIL: not started, %s.\n'
          'Run it with: ROS_TEST_SUITE=%s bash tests/run_ros2_tests.sh DISTRO (a container with '
          '--network none and no device).\n'
          'ROS_DOMAIN_ID and localhost settings do not replace that. Passing this check is no proof '
          'either: a robot process in the same network namespace would still be reachable.' % (found, suite))
    return True


if __name__ == '__main__':
    sys.exit(refused(suite=sys.argv[1]))
