"""Compile and run the whole generated hardware package against a stub of ros2_control.

The scenarios are those of tests/hardware_consumer, which the ROS jobs run through the real
ResourceManager on every distribution. Here only that border is a stub: the generated header and
source are compiled as they are, once for each API that a supported distribution has.
"""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

from scripts import create_package as generator

CONSUMER = Path(__file__).resolve().parent / 'hardware_consumer'
EXPORT, PARAMS = 'HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES', 'HARDWARE_INTERFACE_HAS_PARAMS_API'
APIS = {'humble': (), 'jazzy-kilted': (EXPORT,), 'lyrical-rolling': (EXPORT, PARAMS)}


def run(tmp_path, macros):
    """Compile the package that is in tmp_path with the consumer's class and the stub, and run it."""
    pkg = tmp_path / 'test_hw_pkg'
    compiler = shutil.which('g++') or shutil.which('clang++')
    if compiler is None:
        pytest.skip('a C++ compiler is required')
    include = tmp_path / 'include'
    sources = [pkg / 'src/test_hw_pkg_hardware.cpp', CONSUMER / 'src/faulty_hardware.cpp', CONSUMER / 'stub/main.cpp']
    # Every header of a ROS package is the stub.
    for path in [*sources, *pkg.glob('include/*/*.hpp')]:
        for name in re.findall(r'^#include <((?:hardware_interface|pluginlib|rclcpp|rclcpp_lifecycle)/.*)>',
                               path.read_text(encoding='utf-8'), re.M):
            header = include / name
            header.parent.mkdir(parents=True, exist_ok=True)
            header.write_text('#include "ros2_control.hpp"\n', encoding='utf-8')
    built = subprocess.run(
        [compiler, '-std=c++17', '-Wall', '-Wextra', '-Werror',
         *[f'-D{macro}' for macro in macros], *[f'-I{path}' for path in (
             include, pkg / 'include', CONSUMER / 'src', CONSUMER / 'stub')],
         *map(str, sources), '-o', str(tmp_path / 'scenarios')], capture_output=True, text=True, timeout=120)
    assert built.returncode == 0, built.stdout + built.stderr
    return subprocess.run([str(tmp_path / 'scenarios')], capture_output=True, text=True, timeout=20)


@pytest.mark.parametrize('api', APIS)
def test_only_a_finite_command_of_an_active_hardware_is_a_target(tmp_path, api):
    generator.create_hardware_interface_package('test_hw_pkg', tmp_path)
    result = run(tmp_path, APIS[api])
    assert (result.returncode, result.stdout) == (0, '0 failed\n'), result.stdout + result.stderr
