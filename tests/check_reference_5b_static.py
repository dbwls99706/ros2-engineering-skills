#!/usr/bin/env python3
"""Tier B tool gate for 5b (no node): real headers and the real sros2 CLI.

1. realtime.md: every realtime_tools fence labelled for the installed major
   compiles with -Werror against the installed headers (unlabelled = all majors).
2. hardware-interface.md (ros2_control 4.x and later; the doc says the examples
   are written against Jazzy): the SystemInterface example and the chainable
   controller compile with -Werror=deprecated-declarations.
3. security.md: rotate_certs.sh's bundle_for_robot/check_bundle run on a keystore
   made by `ros2 security`, with real openssl; robot A's bundle passes, and
   copying only the enclave directory (the old deployment) fails the check.
4. system-bringup.md: the heartbeat watchdog compiles with -Werror against the
   installed rclcpp; its behaviour is executed in tests/test_safety_reference.py.

Exit 77 with "SKIP: unreleased <apt-package>" only when a needed package is
recorded as having no apt candidate for this distro.
"""

import concurrent.futures
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.doc_fences import fences  # noqa: E402
from tests.test_realtime_reference import ALL_MAJORS, _named_majors, _wrap  # noqa: E402
from tests.test_safety_reference import watchdog_fence  # noqa: E402

DISTRO = os.environ.get('ROS_DISTRO', '')
PREFIX = Path('/opt/ros') / DISTRO
UNRELEASED = Path(os.environ.get('GATE_UNRELEASED', '/opt/ros2-test-unreleased.txt'))
NEEDED = ['realtime_tools', 'hardware_interface', 'controller_interface', 'control_toolbox', 'sros2']


def package_version(package):
    manifest = PREFIX / 'share' / package / 'package.xml'
    if not manifest.is_file():
        return None
    return ET.parse(manifest).getroot().findtext('version')


def require_packages():
    versions = {}
    for package in NEEDED:
        version = package_version(package)
        if version is None:
            apt = 'ros-%s-%s' % (DISTRO, package.replace('_', '-'))
            listed = UNRELEASED.is_file() and apt in UNRELEASED.read_text().split()
            if listed:
                print('SKIP: unreleased %s' % apt)
                sys.exit(77)
            print('FAIL: %s is not installed and not recorded as unreleased' % package)
            sys.exit(1)
        versions[package] = version
    return versions


def include_flags():
    base = PREFIX / 'include'
    flags = ['-isystem', str(base)]
    for child in sorted(base.iterdir()):
        # Only the include/<pkg>/<pkg>/ layout; a flat include/<pkg>/ dir may hold
        # names (errno.h, ...) that would shadow system headers.
        if (child / child.name).is_dir():
            flags += ['-isystem', str(child)]
    return flags


def compile_snippet(name, code, extra, standard):
    work = Path(tempfile.mkdtemp(prefix='5b-%s-' % name))
    source = work / (name + '.cpp')
    source.write_text(code, encoding='utf-8')
    command = ['g++', '-std=' + standard, '-fsyntax-only', '-Wall', '-Wextra'] + extra + [
        str(source)] + include_flags()
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    shutil.rmtree(work, ignore_errors=True)
    return name, result.returncode, result.stderr[-3000:]


def realtime_jobs(major):
    jobs = []
    for fence in (f for f in fences('cpp', files=['realtime.md'])
                  if '#include <realtime_tools/' in f.code):
        majors = _named_majors(fence.code) or set(ALL_MAJORS)
        if major in majors:
            jobs.append(('realtime-%s' % fence.where.replace(':', '-'), _wrap(fence.code),
                         ['-Werror', '-Wno-unused-variable', '-Wno-unused-but-set-variable',
                          '-Wno-unused-parameter']))
    if not jobs:
        print('FAIL: no realtime_tools fence is labelled for %d.x' % major)
        sys.exit(1)
    return jobs


def hardware_jobs(shim_dir):
    jobs = []
    for fence in fences('cpp', files=['hardware-interface.md']):
        if ('class MyRobotHardware : public hardware_interface::SystemInterface' in fence.code
                or 'public controller_interface::ChainableControllerInterface' in fence.code):
            jobs.append(('hardware-%s' % fence.where.replace(':', '-'), fence.code,
                         ['-Werror=deprecated-declarations', '-Wno-unused-parameter',
                          '-I', str(shim_dir)]))
    if len(jobs) != 2:
        print('FAIL: expected the SystemInterface and chainable controller fences, got %d' % len(jobs))
        sys.exit(1)
    return jobs


def watchdog_jobs():
    fence = watchdog_fence()
    return [('watchdog-%s' % fence.where.replace(':', '-'), fence.code,
             ['-Werror', '-Wno-unused-parameter'])]


def rotation_functions():
    code = next(f.code for f in fences('bash', files=['security.md']) if 'rotate_certs.sh' in f.code)
    found = []
    for name in ('check_bundle', 'bundle_for_robot'):
        match = re.search(r'^%s\(\) \{\n.*?^\}\n' % name, code, re.S | re.M)
        if not match:
            print('FAIL: rotate_certs.sh defines no %s()' % name)
            sys.exit(1)
        found.append(match.group(0))
    return '\n'.join(found)


def check_rotation_bundle():
    work = Path(tempfile.mkdtemp(prefix='5b-keystore-'))
    try:
        keystore = work / 'keystore'
        env = dict(os.environ, HOME=str(work))
        subprocess.run(['ros2', 'security', 'create_keystore', str(keystore)],
                       check=True, capture_output=True, text=True, timeout=60, env=env)
        for enclave in ('/fleet/robot_a/driver', '/fleet/robot_b/driver'):
            subprocess.run(['ros2', 'security', 'create_enclave', str(keystore), enclave],
                           check=True, capture_output=True, text=True, timeout=60, env=env)
        functions = rotation_functions()
        script = 'set -euo pipefail\nSTAGING=%s\n%s\n' % (keystore, functions)
        good = subprocess.run(['bash', '-c', script + 'bundle_for_robot %s /fleet/robot_a/driver\n'
                               % (work / 'bundle-a')], capture_output=True, text=True, timeout=60)
        if good.returncode != 0:
            print('FAIL: robot A bundle from a real sros2 keystore was rejected:\n' + good.stderr)
            return False
        keys = sorted(str(p.relative_to(work / 'bundle-a')) for p in (work / 'bundle-a').rglob('*key.pem'))
        if keys != ['enclaves/fleet/robot_a/driver/key.pem']:
            print('FAIL: robot A bundle holds %r' % keys)
            return False
        # The old deployment: only the enclave directory, links not followed.
        old = work / 'old-a/enclaves/fleet/robot_a/driver'
        old.parent.mkdir(parents=True)
        shutil.copytree(keystore / 'enclaves/fleet/robot_a/driver', old, symlinks=True)
        (old / 'key.pem').chmod(0o600)
        bad = subprocess.run(['bash', '-c', script + 'check_bundle %s /fleet/robot_a/driver\n'
                              % (work / 'old-a')], capture_output=True, text=True, timeout=60)
        if bad.returncode == 0:
            print('FAIL: an enclave-only copy with dangling sros2 links passed check_bundle')
            return False
        # A tool that is missing or a wrong mode fails too; the reason must be a dangling link.
        if not any('missing ' + link.name in bad.stderr for link in old.iterdir() if link.is_symlink()):
            print('FAIL: the enclave-only copy was rejected for another reason than its links:\n' + bad.stderr)
            return False
        print('OK: rotation bundle (real sros2 %s keystore, openssl verify/smime) complete; '
              'enclave-only copy rejected: %s' % (package_version('sros2'), bad.stderr.strip()))
        return True
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    if not DISTRO or not PREFIX.is_dir():
        print('FAIL: source a ROS distribution first')
        return 1
    versions = require_packages()
    print('versions: %r' % versions)
    rt_major = int(versions['realtime_tools'].split('.')[0])
    rc_major = int(versions['hardware_interface'].split('.')[0])
    standard = 'c++20' if rc_major >= 5 else 'c++17'
    shim = Path(tempfile.mkdtemp(prefix='5b-shim-'))
    (shim / 'my_robot_driver').mkdir()
    shutil.copy(ROOT / 'tests/fixtures/hwi_stub/include/my_robot_driver/serial_protocol.hpp',
                shim / 'my_robot_driver/serial_protocol.hpp')
    jobs = realtime_jobs(rt_major) + watchdog_jobs()
    if rc_major >= 4:
        jobs += hardware_jobs(shim)
    else:
        print('NOTE: hardware-interface.md examples target ros2_control 4.x and later; '
              'ros2_control %s is checked by the mock-hardware gate only' % versions['hardware_interface'])
    ok = True
    with concurrent.futures.ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        for name, code, stderr in pool.map(lambda job: compile_snippet(job[0], job[1], job[2], standard),
                                           jobs):
            print('%s: %s' % ('OK' if code == 0 else 'FAIL', name))
            if code != 0:
                ok = False
                print(stderr)
    shutil.rmtree(shim, ignore_errors=True)
    ok = check_rotation_bundle() and ok
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
