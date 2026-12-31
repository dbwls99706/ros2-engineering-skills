"""Static generator regressions; actual compilation and transitions run in ROS CI."""

import ast
import sys
from types import SimpleNamespace

import pytest

from scripts.create_package import _render, create_cpp_package, create_python_package
from tests import check_generated_lifecycle as checker
from tests.check_generated_lifecycle import check_plain_rates
from tests.test_reference_gates_5d import install


@pytest.mark.parametrize('component', [False, True])
def test_component_registration_has_a_target_dependency(tmp_path, component):
    create_cpp_package('variant_probe', tmp_path, component=component)
    cmake = (tmp_path / 'variant_probe/CMakeLists.txt').read_text()
    target = 'target_link_libraries(${PROJECT_NAME}_lib PUBLIC rclcpp_components::component)'
    assert (target in cmake) is component
    assert ('ament_export_dependencies(rclcpp_components)' in cmake) is component


def test_lifecycle_parameter_declaration_is_not_repeated_on_configure(tmp_path):
    create_python_package('variant_probe', tmp_path, lifecycle=True)
    source = (tmp_path / 'variant_probe/variant_probe/variant_probe_node.py').read_text()
    tree = ast.parse(source)
    node = next(item for item in tree.body if isinstance(item, ast.ClassDef))
    methods = {item.name: item for item in node.body if isinstance(item, ast.FunctionDef)}

    def declares(method):
        return [item for item in ast.walk(method)
                if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                and item.func.attr == 'declare_parameter']

    assert len(declares(methods['__init__'])) == 1
    assert not declares(methods['on_configure'])
    for name in ('on_deactivate', 'on_cleanup', 'on_shutdown', 'on_error'):
        assert any(isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                   and item.func.attr == '_release_timer' for item in ast.walk(methods[name]))


class _ManagedNode:
    """rclpy.lifecycle.LifecycleNode as far as the generated node uses it. *results* maps the name of
    a callback to what its managed entities return; every other callback succeeds."""
    results = {}

    def __init__(self, _name):
        self.log, self.timers = [], []

    def declare_parameter(self, _name, _default):
        pass

    def get_parameter(self, _name):
        return SimpleNamespace(value=50.0)

    def create_timer(self, period, _callback):
        self.timers.append(period)
        return period

    def destroy_timer(self, timer):
        self.timers.remove(timer)

    def get_logger(self):
        return SimpleNamespace(info=self.log.append, error=self.log.append)

    def _result(self, name):
        return self.results.get(name, 'SUCCESS')

    def on_configure(self, _state):
        return self._result('on_configure')

    def on_activate(self, _state):
        return self._result('on_activate')

    def on_deactivate(self, _state):
        return self._result('on_deactivate')

    def on_error(self, _state):
        return self._result('on_error')


@pytest.fixture
def lifecycle_node(monkeypatch, tmp_path):
    """Makes the generated lifecycle node; its argument is the results of the managed entities."""
    codes = SimpleNamespace(SUCCESS='SUCCESS', FAILURE='FAILURE', ERROR='ERROR')
    install(monkeypatch, {
        'rclpy': {}, 'rclpy.signals': {'SignalHandlerOptions': None},
        'rclpy.executors': {'ExternalShutdownException': None, 'SingleThreadedExecutor': None},
        'rclpy.lifecycle': {'LifecycleNode': _ManagedNode, 'LifecycleState': None, 'TransitionCallbackReturn': codes}})
    create_python_package('state_probe', tmp_path, lifecycle=True)
    source = (tmp_path / 'state_probe/state_probe/state_probe_node.py').read_text()
    names = {'__name__': 'state_probe_node'}
    exec(compile(source, 'state_probe_node.py', 'exec'), names)  # noqa: S102 - code of the generator

    def make(**results):
        monkeypatch.setattr(_ManagedNode, 'results', results)
        return names['StateProbeNode']()
    return make


def test_generated_lifecycle_node_logs_the_states_it_reaches(lifecycle_node):
    node = lifecycle_node()
    assert node.log == ['Node created (unconfigured)']
    assert [node.on_configure(None), node.on_activate(None)] == ['SUCCESS', 'SUCCESS']
    assert node.log[-1] == 'Activated' and len(node.timers) == 1
    assert node.on_deactivate(None) == 'SUCCESS'
    assert node.log[-1] == 'Deactivated' and node.timers == []


@pytest.mark.parametrize('result', ['FAILURE', 'ERROR'])
def test_generated_lifecycle_node_that_is_not_deactivated_does_not_say_so(lifecycle_node, result):
    node = lifecycle_node(on_deactivate=result)
    node.on_configure(None)
    node.on_activate(None)
    assert node.on_deactivate(None) == result
    assert 'Deactivated' not in node.log
    if result == 'FAILURE':
        assert len(node.timers) == 1  # it is active again and has to go on working
    else:
        node.on_error(None)
        assert node.timers == []


LONG_NAMES = [
    'my_robot_driver', 'warehouse_arm_hardware', 'my_robot_battery_monitor', 'warehouse_inventory_monitor']


@pytest.mark.parametrize('name', LONG_NAMES)
def test_a_longer_name_makes_no_line_of_a_hardware_package_too_long_for_its_linter(name):
    # ament_cpplint and ament_uncrustify allow 100 columns.
    for path, text in _render(name, 'hardware_interface').items():
        if path.endswith(('.cpp', '.hpp')):
            assert [line for line in text.splitlines() if len(line) > 100] == [], path


@pytest.mark.parametrize('options', [
    {}, {'lifecycle': True}, {'robots': 2}, {'sros2': True}, {'lifecycle': True, 'robots': 2, 'sros2': True}])
@pytest.mark.parametrize('name', LONG_NAMES + ['warehouse_inventory_monitor_for_the_second_robot_arm_of_hall_3'])
def test_a_line_of_a_python_package_that_the_name_makes_too_long_is_excused(name, options):
    # ament_flake8 allows 99 columns; test/test_flake8.py of the package runs it.
    for path, text in _render(name, 'python', **options).items():
        if path.endswith('.py'):
            ast.parse(text)
            code = [line for line in text.splitlines() if not line.startswith('#')]
            assert [line for line in code if len(line) > 99 and not line.endswith('  # noqa: E501')] == [], path
            excused = [line.removesuffix('  # noqa: E501') for line in code if line.endswith('# noqa: E501')]
            assert all(len(line) > 99 for line in excused)


def test_ros_ci_covers_optional_generated_variants():
    from pathlib import Path
    script = (Path(__file__).parent / 'run_ros2_container_tests.sh').read_text()
    assert 'test_component_pkg --type cpp --component' in script
    assert 'test_lifecycle_pkg --type python --lifecycle' in script
    assert 'test_pkgs=(test_cpp_pkg test_component_pkg lifecycle_ test_iface_pkg test_hw_pkg)' in script
    assert 'check_generated_lifecycle.py" test_lifecycle_pkg --plain-package test_py_pkg' in script


READ = "            rate = self.get_parameter('publish_rate').value\n"
VALID = 'type(rate) not in (int, float) or not math.isfinite(rate) or rate <= 0'
INVALID_RATES = ['0.0', '-1.0', 'nan', 'inf', '1e-300', '1e+300']


def failed_rates(monkeypatch, tmp_path, edit, declare):
    """check_plain_rates() on the generated plain node after *edit*(source): the rates it fails.

    *declare*(rate) runs inside the stand-in for rclpy, when the node declares its parameter."""
    class Node:
        def __init__(self, _name, context, parameter_overrides):
            self.rate = parameter_overrides[0].value

        def declare_parameter(self, _name, _default):
            declare(self.rate)

        def get_parameter(self, _name):
            return SimpleNamespace(value=self.rate)

        def create_timer(self, period, _callback):
            if not 0 < period < 2 ** 63 / 1e9:
                raise ValueError('publish_rate gives no timer period')
            return SimpleNamespace(timer_period_ns=int(period * 1e9))

        def get_logger(self):
            return SimpleNamespace(info=lambda _text: None)

        def destroy_node(self):
            pass

    install(monkeypatch, {
        'rclpy': {'init': lambda context: None}, 'rclpy.node': {'Node': Node}, 'rclpy.signals': {
            'SignalHandlerOptions': None},
        'rclpy.executors': {'ExternalShutdownException': None, 'SingleThreadedExecutor': None},
        'rclpy.context': {'Context': lambda: SimpleNamespace(try_shutdown=lambda: None)},
        'rclpy.parameter': {'Parameter': lambda _name, value: SimpleNamespace(value=value)}})
    create_python_package('rate_probe', tmp_path)
    path = tmp_path / 'rate_probe/rate_probe/rate_probe_node.py'
    source = path.read_text()
    assert READ in source and VALID in source
    path.write_text(edit(source))
    monkeypatch.syspath_prepend(str(tmp_path / 'rate_probe'))
    for name in ('rate_probe', 'rate_probe.rate_probe_node'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    records = check_plain_rates('rate_probe')
    assert [record['rate'] for record in records] == [*INVALID_RATES, '17.0']
    return [record['rate'] for record in records if record['status'] != 'pass']


def fails_unless_17(error):
    def declare(rate):
        if rate != 17.0:
            raise error
    return declare


@pytest.mark.parametrize('edit', [
    lambda source: source,
    lambda source: source.replace('publish_rate must be finite and positive', 'give publish_rate as Hz above 0'),
    lambda source: source.replace(READ, READ + '            check(rate)\n') + (
        f"\n\ndef check(rate):\n    if {VALID}:\n        raise ValueError('publish_rate')\n"),
], ids=['generated', 'other-words', 'validation-in-a-function'])
def test_plain_rate_check_accepts_the_validation_of_the_generator(monkeypatch, tmp_path, edit):
    assert failed_rates(monkeypatch, tmp_path, edit, lambda _rate: None) == []


@pytest.mark.parametrize('edit,declare,failed', [
    (('', ''), fails_unless_17(ValueError('publish_rate: unknown context')), INVALID_RATES),
    (('', ''), fails_unless_17(RuntimeError('publish_rate')), INVALID_RATES),
    ((READ, READ + "            if rate != 17.0:\n                raise ValueError('no such robot')\n"),
     None, INVALID_RATES),
    ((READ, READ + '            self.create_timer(1 if rate == 17.0 else 0, None)\n'), None, INVALID_RATES),
    ((READ, READ + '            self.create_timer(1, None)\n'), None, INVALID_RATES),
    ((' or not 1.0 <= period * 1e9 < 2.0 ** 63', ''), None, ['1e-300', '1e+300']),
    (('create_timer(period', 'create_timer(2 * period'), None, ['17.0']),
    (('self.create_timer(period', 'super().create_timer(period'), None, ['17.0']),
], ids=['value-error-in-rclpy', 'runtime-error', 'unrelated-value-error', 'value-error-in-the-timer',
        'timer-before-the-refusal', 'range-check-gone', 'wrong-period', 'timer-not-recorded'])
def test_plain_rate_check_needs_the_refusal_of_the_parameter(monkeypatch, tmp_path, edit, declare, failed):
    def change(source):
        assert edit[0] in source
        return source.replace(*edit)

    assert failed_rates(monkeypatch, tmp_path, change, declare or (lambda _rate: None)) == failed


@pytest.mark.parametrize('status', ['pass', 'fail'])
def test_a_failed_plain_rate_fails_the_check(monkeypatch, status):
    monkeypatch.setattr(checker, 'exercise', lambda *_args: {'status': 'pass'})
    monkeypatch.setattr(checker, 'check_plain_rates', lambda _package: [{'status': status}])
    monkeypatch.setattr(checker.importlib, 'import_module', lambda _name: SimpleNamespace(LifeNode=None))
    install(monkeypatch, {'rclpy': {'get_rmw_implementation_identifier': lambda: 'none'}})
    assert checker.main(['life', '--plain-package', 'plain']) == int(status != 'pass')
