#!/usr/bin/env python3
"""Skills 2.0 Stop Hook — Post-execution validation for ros2-engineering-skills.

This hook runs when the skill execution stops. It validates that any generated
ROS 2 artifacts conform to the skill's engineering principles:

- Launch files: Python that compiles + a generate_launch_description that the
  launch loader can call
- package.xml: format 3, <name> and <license> elements with a text
- Nav2 parameter YAML: a *lightweight lint* for syntax and selected legacy
  identifiers (pre-Humble recovery naming, the pre-Galactic BT navigator
  parameter). It does NOT validate plugin exports, parameter types, BT XML
  contents, builds, or lifecycle behavior.

When the workspace is a git repository, validation is scoped to files that
are modified or untracked according to git — i.e. plausibly touched by this
session. A pre-existing broken launch file that is committed and untouched
must not make every Stop fail forever in a repo the skill never modified.
Outside a git repository (or if git is unavailable) all discovered files
are validated, as before.

A launch-named file is validated only where ROS context is confirmed for
that file: a valid ROS package manifest in its directory or above it, or a
launch import or entry point in its own text. `deploy.launch.py` in a web
project is not a ROS launch file, and a ROS package elsewhere in the same
repository does not make it one. Naming the workspace explicitly with
SKILL_WORKSPACE validates every launch-named file, as a manual run expects.

Execution logging is opt-in: a summary line is appended to .skill-runs.log
only when the SKILL_RUNS_LOG environment variable is set (see
_resolve_log_path). Without the opt-in the hook never writes to the
workspace, so a read-only session leaves the working tree untouched.

This hook is advisory by design and never prevents the session from
stopping. On a Stop hook, exit code 2 is the blocking code — it tells
Claude Code to keep going instead of stopping — so a validator that
exited 2 on findings would refuse to let the session end until the
workspace happened to lint clean. Exit code 1 reports the failure without
that risk, at the cost of being non-blocking (Claude Code proceeds).

Exit codes:
    0 — All checks passed (warnings/advisories do not fail the hook)
    1 — Validation errors found (reported to stdout as JSON); non-blocking.
        Also an argument this hook does not take: it says so on stderr and
        checks nothing. Not 2, for the reason above.
"""

import errno
import json
import os
import re
import subprocess
import sys
import threading
import time
import ast
import importlib.util
import warnings
from collections import ChainMap
from itertools import chain
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Mapping, MutableMapping, Optional


USAGE = """usage: SKILL_WORKSPACE=DIRECTORY python3 skill_stop_hook.py

Checks the launch files, package.xml files and Nav2 parameter files that Git lists as changed or new (all of them
without Git) and prints one JSON report.
The directory is SKILL_WORKSPACE, else `cwd` of the hook event on stdin, else CLAUDE_PROJECT_DIR, else the
current directory. SKILL_WORKSPACE also turns off the selection of files that belong to ROS.
SKILL_RUNS_LOG=1 or a file path adds a line to a log. The time is limited; the report says what was not checked.
For manual use see also launch_validator.py and workspace_checks.py.
Exit status: 0 without errors, 1 with errors or for an argument it does not take."""

# Maximum directory depth to walk (relative to workspace root).
# Keeps scan cost bounded for large workspaces with deeply nested vendor trees.
_MAX_SCAN_DEPTH = 6

# Directory names to always skip (in addition to hidden dirs).
_SKIP_DIRS = frozenset((
    'build', 'install', 'log', 'node_modules', '__pycache__',
    '.git', '.svn', 'venv', '.venv', 'third_party', 'vendor',
))

# Explicit distro ordering for distro-aware advisories. Never compare distro
# names as strings — alphabetical order matching release order is a
# coincidence, and unknown names (e.g. 'rolling') must mean "cannot order",
# not a silent wrong answer.
_DISTRO_ORDER = {
    'foxy': 1,
    'galactic': 2,
    'humble': 3,
    'iron': 4,
    'jazzy': 5,
    'kilted': 6,
    'lyrical': 7,
}

# PyYAML availability, resolved once at import. The Nav2 YAML lint needs it;
# when absent the lint is skipped and main() reports that in checks_skipped
# so "checks passed" and "checks never ran" are distinguishable.
try:
    import yaml as _yaml  # type: ignore[import-untyped]  # noqa: F401
    _HAVE_YAML = True
except ImportError:
    _HAVE_YAML = False

# Nav2 parameter files are kilobytes. Anything larger is not parsed at Stop:
# PyYAML's pure-Python loader needs about 12 s for a 9 MB recorded point list,
# which is the whole Stop budget, at every turn end.
_MAX_YAML_BYTES = 1024 * 1024

# Node names whose section marks a YAML file as a Nav2 parameter file.
_NAV2_KEY_HINTS = frozenset((
    'bt_navigator', 'controller_server', 'planner_server',
    'behavior_server', 'recoveries_server', 'local_costmap',
    'global_costmap', 'velocity_smoother', 'collision_monitor',
    'waypoint_follower', 'smoother_server', 'amcl',
))


def _inner_parts(dirpath, workspace):
    """The names of the directories from *workspace* down to *dirpath*; none for the workspace root itself."""
    rel = os.path.relpath(dirpath, workspace)
    return [] if rel == '.' else rel.split(os.sep)


def _excluded(dirpath, workspace):
    """True when no file in *dirpath* is checked, because of the name of a directory on the way to it."""
    return any(p.startswith('.') or p in _SKIP_DIRS for p in _inner_parts(dirpath, workspace))


def _should_skip(dirpath, workspace):
    """Return True if *dirpath* should be pruned from the walk."""
    return len(_inner_parts(dirpath, workspace)) > _MAX_SCAN_DEPTH or _excluded(dirpath, workspace)


def find_generated_launch_files(workspace):
    """Find all launch files in the workspace (depth-limited).

    Matches both official Python launch naming conventions
    (*.launch.py and *_launch.py).
    """
    launch_files = []
    for root, dirs, files in os.walk(workspace):
        if _should_skip(root, workspace):
            dirs.clear()  # prune subtree
            continue
        # In-place prune to avoid descending into skippable children
        dirs[:] = [d for d in dirs
                   if not d.startswith('.') and d not in _SKIP_DIRS]
        for f in files:
            if f.endswith('.launch.py') or f.endswith('_launch.py'):
                launch_files.append(os.path.join(root, f))
    return launch_files


# What the module-level name ends up bound to once the module has finished
# executing. The loader reads the attribute *after* that, so what matters is
# the final state, not whether some valid definition appeared at any point.
# The states and the rules down to _entry_state are the same code as in
# launch_validator.py; a test compares the two.
_MISSING = 'missing'
_SYNC = 'sync'                  # callable without arguments, and not a coroutine function
_ASYNC = 'async'                # calling it returns a coroutine
_NON_CALLABLE = 'non_callable'  # None, a literal, a container or a module
_ARGUMENTS = 'arguments'        # it cannot be called without arguments
_GENERATOR = 'generator'        # calling it returns a generator
_NO_RESULT = 'nothing'          # calling it returns None, on every path
_UNEVALUATED = 'unevaluated'    # an expression this check does not evaluate
_UNSEEN = 'unseen'              # a star import of another module may have bound it
# What the states of several execution paths come to (_entry_state).
_FAILS = 'fails'                # no path binds something the loader can use
_UNSET = 'unset'                # some path leaves the name unbound
_PARTLY = 'partly'              # always bound, but not on every path to something the loader can use
_MODULE = '.'                   # among the names of a module, what no name is: [its tree, its _descriptions()]
_TRIES = tuple(getattr(ast, name) for name in ('Try', 'TryStar') if hasattr(ast, name))
_ENTRY_NAMES = ('generate_launch_description', 'generate_test_description')

# Top-level packages whose import marks a module as launch code.
_LAUNCH_PACKAGES = frozenset(('launch', 'launch_ros', 'launch_testing',
                              'launch_xml', 'launch_yaml'))


def _is_falsy_literal(test: ast.AST) -> bool:
    return isinstance(test, ast.Constant) and not test.value


def _is_truthy_literal(test: ast.AST) -> bool:
    return isinstance(test, ast.Constant) and bool(test.value)


def _loop_never_runs(node: ast.AST) -> bool:
    """`for _ in []:` / `while False:` — a body that provably cannot run."""
    if isinstance(node, ast.While):
        return _is_falsy_literal(node.test)
    assert isinstance(node, ast.For)
    it = node.iter
    if isinstance(it, (ast.List, ast.Tuple, ast.Set)):
        return not it.elts
    if isinstance(it, ast.Dict):
        return not it.keys
    return isinstance(it, ast.Constant) and it.value in ('', b'')


def _descriptions(tree: ast.AST) -> tuple:
    """(how the file spells the class LaunchDescription of launch, the names that only hold objects of it).

    A name counts only when each of its bindings in the file, in any scope,
    says so. The star import of another package may bind any name.
    """
    bound: dict = {}
    read: set = set()  # id(target) of the assignments that are read as a whole
    for node in ast.walk(tree):
        names: list = []
        what: Any = None
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == '*' and (node.level or (node.module or '').partition('.')[0] not in _LAUNCH_PACKAGES):
                    return set(), set()
                same = not node.level and node.module in ('launch', 'launch.launch_description')
                bound.setdefault(alias.asname or alias.name, []).append(
                    'class' if same and alias.name == 'LaunchDescription' else None)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                module = alias.name if alias.asname else alias.name.partition('.')[0]
                bound.setdefault(alias.asname or module, []).append('module' if module == 'launch' else None)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names, what = [one.id for one in targets if isinstance(one, ast.Name)], node.value.func
            read.update(id(one) for one in targets)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load) and id(node) not in read:
            names = [node.id]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif not isinstance(node, ast.alias):  # a def, a class, `except ... as name`, and what `case` captures
            names = [name for name in (getattr(node, 'name', ''), getattr(node, 'rest', '')) if name]
        for name in names:
            bound.setdefault(name, []).append(what)
    classes = {name if found[0] == 'class' else f'{name}.LaunchDescription' for name, found in bound.items()
               if found[0] in ('class', 'module') and found.count(found[0]) == len(found)}
    return classes, {name for name, found in bound.items()
                     if all(isinstance(what, ast.AST) and ast.unparse(what) in classes for what in found)}


def _gives_none(value: Optional[ast.AST], symbols: Mapping) -> bool:
    """*value* is None whatever happens: written so, or what a LaunchDescription gives back when it is added to."""
    if value is None or isinstance(value, ast.Constant):
        return value is None or value.value is None
    if isinstance(value, ast.IfExp):
        return _gives_none(value.body, symbols) and _gives_none(value.orelse, symbols)
    if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
            and value.func.attr in ('add_action', 'add_entity') and _MODULE in symbols):
        return False
    file = symbols[_MODULE]
    if len(file) == 1:
        file.append(_descriptions(file[0]))  # only for a file that needs it, and once
    classes, held = file[1]
    ld = value.func.value
    return isinstance(ld, ast.Name) and ld.id in held or isinstance(ld, ast.Call) and ast.unparse(ld.func) in classes


def _always_fails(body: list) -> bool:
    """*body* gives up on every path, on purpose: a function like this is not one that forgets its `return`."""
    for node in body:
        if isinstance(node, ast.If) and _always_fails(node.body) and _always_fails(node.orelse):
            return True
        if isinstance(node, ast.With) and _always_fails(node.body):
            return True
        if isinstance(node, _TRIES) and (_always_fails(node.finalbody) or all(
                _always_fails(part) for part in [node.body + node.orelse, *(one.body for one in node.handlers)])):
            return True
        if isinstance(node, ast.While) and _is_truthy_literal(node.test) and not any(
                isinstance(inner, (ast.Break, ast.Return)) for inner in ast.walk(node)):
            return True
    return _gives_up(body)


def _call_outcome(node: Any, symbols: Mapping) -> str:
    """What the loader's call of the def or lambda *node*, without arguments, comes to."""
    given = node.args
    if len(given.posonlyargs) + len(given.args) > len(given.defaults) or None in given.kw_defaults:
        return _ARGUMENTS
    body = node.body if isinstance(node.body, list) else [ast.Return(node.body)]
    given_back = []
    stack = list(body)
    while stack:
        inner = stack.pop()
        if isinstance(inner, (ast.Yield, ast.YieldFrom)):
            return _GENERATOR
        if isinstance(inner, ast.Return):
            given_back.append(inner.value)
        if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # Its body is its own; its defaults and decorators are evaluated out here.
            stack.extend(inner.args.defaults + [one for one in inner.args.kw_defaults if one is not None])
            stack.extend(getattr(inner, 'decorator_list', ()))
        elif isinstance(inner, ast.ClassDef):
            stack.extend(inner.bases + [keyword.value for keyword in inner.keywords] + inner.decorator_list)
        else:
            stack.extend(ast.iter_child_nodes(inner))
    if all(_gives_none(value, symbols) for value in given_back) and not _always_fails(body):
        return _NO_RESULT
    return _SYNC


def _bound_to(symbols: Mapping, name: str) -> frozenset:
    """The outcomes of *name* in *symbols*; a name nothing binds may still come from a star import."""
    return symbols.get(name, symbols.get('*', frozenset((_MISSING,))))


def _is_bound(symbols: Mapping, name: str) -> bool:
    """The statements of the module bind *name*, on some path at least."""
    return not _bound_to(symbols, name) <= {_MISSING, _UNSEEN}


def _classify_value(value: Optional[ast.AST], symbols: Mapping) -> frozenset:
    """The outcomes that assigning *value* leaves the target with; None is a value the file does not show."""
    if isinstance(value, ast.Lambda):
        return frozenset((_call_outcome(value, symbols),))
    if isinstance(value, (ast.Constant, ast.Dict, ast.List, ast.Tuple,
                          ast.Set, ast.JoinedStr)):
        return frozenset((_NON_CALLABLE,))
    if isinstance(value, ast.Name):
        # An alias is only as good as its target; a name this module never
        # bound (a star import) is assumed to be the callable it was meant to be.
        return symbols.get(value.id, frozenset((_SYNC,)))
    if isinstance(value, ast.IfExp):
        return _classify_value(value.body, symbols) | _classify_value(value.orelse, symbols)
    if isinstance(value, ast.NamedExpr):
        return _classify_value(value.value, symbols)
    if value is None or isinstance(value, (ast.Attribute, ast.Call, ast.Subscript)):
        return frozenset((_SYNC,))  # cannot resolve statically; assume a callable
    return frozenset((_UNEVALUATED,))


def _bind(target: ast.AST, value: Optional[ast.AST], symbols: MutableMapping) -> None:
    """Bind the names of the assignment target *target* to the parts of *value*."""
    bound = {}
    stack: list = [(target, value)]
    while stack:
        target, value = stack.pop()
        if isinstance(target, ast.Name):
            bound[target.id] = _classify_value(value, symbols)
        elif isinstance(target, ast.Starred):
            stack.append((target.value, ast.List(elts=[], ctx=ast.Load())))  # it collects a list
        elif isinstance(target, (ast.Tuple, ast.List)):
            values: list = [None] * len(target.elts)
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(values) and not any(
                    isinstance(one, ast.Starred) for one in target.elts + value.elts):
                values = list(value.elts)
            stack.extend(reversed(list(zip(target.elts, values))))  # bound from left to right
    symbols.update(bound)  # at once: `a, b = b, a`


def _bind_inside(statement: ast.AST, symbols: MutableMapping) -> None:
    """Bind the `:=` names in the expressions that *statement* itself evaluates."""
    stack: list = [(child, False) for child in ast.iter_child_nodes(statement)
                   if isinstance(child, (ast.expr, ast.withitem))][::-1]  # evaluated from left to right
    while stack:
        node, maybe = stack.pop()
        if isinstance(node, ast.Lambda):
            continue  # evaluated when it is called, in a scope of its own
        if isinstance(node, ast.NamedExpr):
            outcomes = _classify_value(node.value, symbols)
            symbols[node.target.id] = outcomes | _bound_to(symbols, node.target.id) if maybe else outcomes
        children = list(ast.iter_child_nodes(node))
        sure = len(children)  # so many of them, from the first, are evaluated whenever *node* is
        if isinstance(node, ast.BoolOp):
            sure = 2  # the operator and the first operand
        elif isinstance(node, ast.IfExp):
            sure = 1  # the condition
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            sure = 0
        stack.extend(reversed([(child, maybe or index >= sure) for index, child in enumerate(children)]))


def _always_matches(case: ast.match_case) -> bool:
    """`case _:` or `case name:`, also as the last alternative: no later case is tried."""
    pattern: Any = case.pattern
    while isinstance(pattern, ast.MatchOr) or isinstance(pattern, ast.MatchAs) and pattern.pattern is not None:
        pattern = pattern.patterns[-1] if isinstance(pattern, ast.MatchOr) else pattern.pattern
    return case.guard is None and isinstance(pattern, ast.MatchAs)


def _gives_up(body: list) -> bool:
    """*body* ends in `raise` or `sys.exit()`: the module is not loaded on this path, on purpose."""
    return any(isinstance(node, ast.Raise) or isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
               and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == 'exit'
               and isinstance(node.value.func.value, ast.Name) and node.value.func.value.id == 'sys'
               for node in body)


def _merge_paths(symbols: MutableMapping, paths: list) -> None:
    """Bind in *symbols* what the *paths* [(body, its bindings)] leave, with every outcome of each name."""
    kept = [found for body, found in paths if not _gives_up(body)] or [found for _body, found in paths]
    symbols.update({name: frozenset().union(*(_bound_to(found, name) for found in kept))
                    for name in set().union(*(found.maps[0] for _body, found in paths))})


def _in_steps(body: list, symbols: ChainMap) -> tuple:
    """(what *body* binds, what is bound when it is left on the way: by an exception, `break` or `continue`)."""
    done, partly = symbols.new_child(), symbols.new_child()
    for statement in body:
        step = _module_symbols([statement], done.new_child()).maps[0]
        partly.update({name: _bound_to(partly, name) | outcomes for name, outcomes in step.items()})
        done.update(step)
    return done, partly


def _module_symbols(body: list, symbols: Optional[ChainMap] = None) -> ChainMap:
    """Map every module-scope name to what it may be bound to after *body*, a set of the states above.

    Later bindings overwrite earlier ones, as the interpreter does. A def
    nested in a function or class binds nothing at module scope; a re-export
    (`from pkg.common import generate_launch_description`) or an alias does.
    `if`, `match`, `try` and loops bind only on some execution paths: a loop
    may run zero times and its `else` is skipped after `break`, while a loop
    over an empty literal provably never runs its body. Each path keeps only
    what it binds itself, in a map of its own over the names bound before it.
    """
    symbols = ChainMap({}) if symbols is None else symbols
    for node in body:
        _bind_inside(node, symbols)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.decorator_list:
                state = _SYNC  # what a decorator returns cannot be told; assume a callable
            else:
                state = _ASYNC if isinstance(node, ast.AsyncFunctionDef) else _call_outcome(node, symbols)
            symbols[node.name] = frozenset((state,))
        elif isinstance(node, ast.ClassDef):
            symbols[node.name] = frozenset((_SYNC,))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != '*':
                    symbols[alias.asname or alias.name] = frozenset((_SYNC,))
                elif _may_export_an_entry(node):
                    symbols['*'] = frozenset((_UNSEEN,))
                    for name in _ENTRY_NAMES:
                        if name in symbols:
                            symbols[name] |= {_UNSEEN}
        elif isinstance(node, ast.Import):
            for alias in node.names:
                # `import pkg as name` binds a module, which is not callable.
                symbols[alias.asname or alias.name.split('.')[0]] = frozenset((_NON_CALLABLE,))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _bind(target, node.value, symbols)
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:  # a bare annotation binds nothing
                _bind(node.target, node.value, symbols)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols[target.id] = frozenset((_MISSING,))
        elif isinstance(node, ast.If):
            if _is_falsy_literal(node.test):
                _module_symbols(node.orelse, symbols)
            elif _is_truthy_literal(node.test):
                _module_symbols(node.body, symbols)
            else:
                paths = []  # no comprehension: up to Python 3.11 it takes a frame more for each `elif`
                for branch in (node.body, node.orelse):
                    paths.append((branch, _module_symbols(branch, symbols.new_child())))
                _merge_paths(symbols, paths)
        elif isinstance(node, ast.Match):
            paths = []
            for case in node.cases:
                found = symbols.new_child()
                for pattern in ast.walk(case.pattern):
                    captured = getattr(pattern, 'rest', None) or getattr(pattern, 'name', None)
                    if captured:  # `*rest` and `**rest` collect a list and a dict
                        found[captured] = frozenset((_SYNC if isinstance(pattern, ast.MatchAs) else _NON_CALLABLE,))
                paths.append((case.body, _module_symbols(case.body, found)))
            if not _always_matches(node.cases[-1]):
                paths.append(([], symbols.new_child()))
            _merge_paths(symbols, paths)
        elif isinstance(node, _TRIES):
            done, failed = _in_steps(node.body, symbols)
            paths = [(node.body + node.orelse, _module_symbols(node.orelse, done))]
            for handler in node.handlers:
                found = failed.new_child()
                if handler.name:
                    found[handler.name] = frozenset((_NON_CALLABLE,))
                _module_symbols(handler.body, found)
                if handler.name:  # deleted when the handler is left
                    found[handler.name] = frozenset((_MISSING,))
                paths.append((handler.body, found))
            _merge_paths(symbols, paths)
            _module_symbols(node.finalbody, symbols)
        elif isinstance(node, ast.With):
            for item in node.items:
                if item.optional_vars is not None:
                    _bind(item.optional_vars, None, symbols)
            _module_symbols(node.body, symbols)
        elif isinstance(node, (ast.For, ast.While)):
            if _loop_never_runs(node):
                _module_symbols(node.orelse, symbols)
            else:
                turn = symbols.new_child()
                if isinstance(node, ast.For):
                    _bind(node.target, None, turn)
                done, left = _in_steps(node.body, turn)
                turn.update(done.maps[0])
                paths = [(node.body, turn)]
                if any(isinstance(inner, (ast.Break, ast.Continue)) for inner in ast.walk(node)):
                    paths.append(([], left))
                ended = symbols.new_child()  # after zero or more turns, without a break
                _merge_paths(ended, [([], symbols.new_child())] + paths)
                _module_symbols(node.orelse, ended)
                _merge_paths(symbols, [(node.orelse, ended)] + paths)
    return symbols


def _may_export_an_entry(star: ast.ImportFrom) -> bool:
    """The star import may bring an entry point: not from launch or the standard library.

    Nor from a relative module: the loader runs the file outside any package,
    where that import fails.
    """
    top = (star.module or '').partition('.')[0]
    return not star.level and top not in _LAUNCH_PACKAGES and top not in sys.stdlib_module_names


def _bound_unseen(tree: ast.AST, name: str) -> bool:
    """The module may bind *name* while it runs in a way that its statements do not show.

    `global` in a function, exec() at module level, or a write to globals()
    under this name or one that is not a literal.
    """
    def namespace(node: ast.AST, inside: bool) -> bool:
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.args
                and node.func.id in (('globals',) if inside else ('globals', 'locals', 'vars')))

    stack: list = [(tree, False)]
    while stack:
        node, inside = stack.pop()
        if isinstance(node, ast.Global) and name in node.names:
            return True
        if (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and namespace(node.value, inside)
                and (not isinstance(node.slice, ast.Constant) or node.slice.value == name)):
            return True
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in ('update', 'setdefault', '__setitem__'):
                if namespace(node.func.value, inside):
                    return True
            elif isinstance(node.func, ast.Name) and node.func.id == 'exec':
                if not inside or any(namespace(argument, inside) for argument in node.args[1:]):
                    return True
        inside = inside or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        stack.extend((child, inside) for child in ast.iter_child_nodes(node))
    return False


def _entry_state(tree: ast.Module, symbols: Mapping) -> str:
    """What the loader finds under generate_launch_description once it has run the module *tree*.

    One of the states above. _SYNC also stands for what the file does not
    tell: no finding is made of that. States that differ from path to path are
    _FAILS when no path gives the loader what it needs, _UNSET when one leaves
    the name unbound, and _PARTLY otherwise.
    """
    name = _ENTRY_NAMES[0]
    found = _bound_to(symbols, name)
    if found == {_SYNC} or _UNSEEN in found:
        return _SYNC
    if _MISSING in found and _is_bound(symbols, '__getattr__') or _bound_unseen(tree, name):
        return _SYNC  # a module-level __getattr__ answers for a name that is not bound
    if len(found) == 1 and _UNEVALUATED not in found:
        return next(iter(found))
    if not found & {_SYNC, _UNEVALUATED}:
        return _FAILS
    return _UNSET if _MISSING in found else _PARTLY


# Comments and strings. One that is not closed ends with the text (triple quotes) or with its line.
_PY_NO_CODE = re.compile(
    r'#[^\n]*'
    r'|"""(?:[^"\\]|\\.|"(?!""))*(?:"""|\\?\Z)'
    r"|'''(?:[^'\\]|\\.|'(?!''))*(?:'''|\\?\Z)"
    r'|"(?:[^"\\\n]|\\.)*"?'
    r"|'(?:[^'\\\n]|\\.)*'?", re.DOTALL)
# An import at the start of a line, behind the header of a block on that line,
# or behind a semicolon. A line that continues another one starts nothing.
_PY_IMPORT = re.compile(
    r'(?:^(?<!\\\n)(?:[ \t\f]*(?:try|else|finally|if|elif|except|with)\b[^\n;]*?:)?|;)(?:[ \t\f]|\\\n)*'
    r'(?:import(?:[ \t\f]|\\\n)+(?P<modules>(?:[^\n;\\]|\\\n)*)'
    r'|from(?:[ \t\f]|\\\n)+(?P<package>\w[\w.]*))', re.MULTILINE)
_PY_LISTED_NAME = re.compile(r'(?:^|,)[\s\\(]*([\w.]+)')


def _imports_launch(tree):
    """True when the module imports a launch package anywhere, functions included."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split('.')[0] in _LAUNCH_PACKAGES for alias in node.names):
                return True
        elif (isinstance(node, ast.ImportFrom) and not node.level and node.module
              and node.module.split('.')[0] in _LAUNCH_PACKAGES):
            return True
    return False


def _below_package(filepath):
    """*filepath* as seen from the package it is in, or as given when it is in none.

    The package is the outermost directory with a package.xml: packages do not
    hold packages, and one further in is a fixture of its tests.
    """
    path = Path(os.path.abspath(filepath))
    for folder in reversed(path.parents):
        if os.path.isfile(folder / 'package.xml'):
            return path.relative_to(folder)
    return Path(filepath)


def _is_test_module(filepath):
    """pytest-style module: `test_*.py`, or anything under test/ or tests/ of its package."""
    path = _below_package(filepath)
    return path.name.startswith('test_') or any(
        part in ('test', 'tests') for part in path.parts[:-1])


def _looks_like_launch_source(raw):
    """Whether the text names the entry point, or a statement in it imports a launch package.

    It is read without a parser, which rejects some of the files asked about.
    What stands in a comment or a string imports nothing.
    """
    text = raw.decode('utf-8-sig', errors='replace')
    if 'generate_launch_description' in text:
        return True
    if 'launch' not in text:
        return False
    text = _PY_NO_CODE.sub(lambda found: '\n' * found.group().count('\n') + '""',
                           text.replace('\r\n', '\n').replace('\r', '\n'))
    return any(module.split('.')[0] in _LAUNCH_PACKAGES for found in _PY_IMPORT.finditer(text)
               for module in ([found['package']] if found['modules'] is None
                              else _PY_LISTED_NAME.findall(found['modules'])))


def _not_a_launch_description(filepath, tree, symbols):
    """Name-matched files without an entry point that are provably something else.

    * A launch_testing module exports generate_test_description instead.
    * `_launch.py` is also an ordinary module name ending: a pytest
      `test_integrated_http_launch.py`, a `fake_launch.py` that impersonates
      the `ros2 launch` process for signal tests. Without an import of a
      launch package such a file cannot build a LaunchDescription, and a
      test module that merely imports `launch` is still a test. The
      unambiguous `.launch.py` convention stays strict.

    A `_launch.py` launch file that neither imports launch code nor binds
    the entry point is missed here; `ros2 launch` would fail on it too, and
    naming it `.launch.py` restores the strict check.
    """
    if _is_bound(symbols, 'generate_test_description'):
        return True
    if filepath.endswith('.launch.py'):
        return False
    return _is_test_module(filepath) or not _imports_launch(tree)


# Same rule as skill_validate_hook.py; the two scripts stay importable on
# their own, and tests/test_hook_ros_context.py holds them to one answer.
_MANIFEST_MAX_BYTES = 256 * 1024
_ANCESTOR_LIMIT = 8


def _is_ros_package_manifest(path):
    """True for a package.xml that declares an ament build, not merely the name."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > _MANIFEST_MAX_BYTES:
            return False
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError, ValueError, LookupError):
        return False
    if root.tag.rsplit('}', 1)[-1] != 'package':
        return False
    # The names in the namespace of the root, as hook_contract.manifest_tag reads them.
    names = {space + tag for space in ('', root.tag[:-len('package')]) for tag in ('buildtool_depend', 'build_type')}
    declared = [node.text for node in root.iter() if node.tag in names]
    return any(isinstance(text, str) and text.strip().startswith('ament_')
               for text in declared)


def _ros_package_above(path, stop_dir=''):
    """True when the file sits in, or below, a valid ROS package directory.

    The manifest is read from disk, not taken from the changed-file set: a
    package.xml committed long ago still makes a new launch file beside it a
    ROS launch file.
    """
    current = os.path.dirname(os.path.abspath(path))
    stop = os.path.abspath(stop_dir) if stop_dir else ''
    if stop:
        try:
            if os.path.commonpath([current, stop]) != stop:
                stop = ''
        except ValueError:  # different drives
            stop = ''
    for _ in range(_ANCESTOR_LIMIT):
        if _is_ros_package_manifest(os.path.join(current, 'package.xml')):
            return True
        parent = os.path.dirname(current)
        if current == stop or parent == current:
            break
        current = parent
    return False


def _workspace_is_explicit():
    """SKILL_WORKSPACE names the workspace on purpose: a manual or test run."""
    return bool(os.environ.get('SKILL_WORKSPACE'))


# What a look at a path answers when nothing that can be read is there (any more), not when it is kept from us.
_ABSENT = frozenset((errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ELOOP))
_GONE: list = []  # what a check returns for a file that is no longer there: there was nothing to check


def _is_absent(error):
    return isinstance(error, (FileNotFoundError, NotADirectoryError)) or error.errno in _ABSENT


def _not_read(filepath, error):
    """What a check says of a file it could not open: nothing when it is gone, else that it was not read."""
    return _GONE if _is_absent(error) else [
        {'file': filepath, 'severity': 'unread', 'message': error.strerror or type(error).__name__}]


def _launch_file_in_scope(filepath, workspace):
    """Whether an automatic run should validate this launch-named file.

    This only selects files. validate_launch_file_syntax() is unchanged and
    stays strict for everything it is given.
    """
    if _ros_package_above(filepath, workspace):
        return True
    try:
        with open(filepath, 'rb') as fh:
            return _looks_like_launch_source(fh.read())
    except OSError as error:
        return not _is_absent(error)  # the check says that it could not be read


def _syntax_issue(filepath, error):
    """The finding for a file that Python cannot parse or compile, at the line it names."""
    issue = {'file': filepath, 'severity': 'error', 'message': f'Syntax error: {error}'}
    if isinstance(getattr(error, 'lineno', None), int):
        issue['line'] = error.lineno
    return issue


# The findings about the entry point, by what _entry_state() says of it.
_ENTRY_FINDINGS = {
    _MISSING: ('error', 'Missing generate_launch_description function'),
    _ASYNC: ('error', 'generate_launch_description resolves to a coroutine function — the '
                      'launch loader calls it directly and would get a '
                      'coroutine, not a LaunchDescription'),
    _NON_CALLABLE: ('error', 'generate_launch_description ends up bound to something that is not '
                             'callable — the launch loader calls whatever the '
                             'module exports under that name'),
    _ARGUMENTS: ('error', 'generate_launch_description requires arguments — the launch '
                          'loader calls it without any'),
    _GENERATOR: ('error', 'generate_launch_description contains yield — the launch loader '
                          'calls it directly and would get a generator, not a LaunchDescription'),
    _NO_RESULT: ('error', 'generate_launch_description returns None on every path — the launch loader '
                          'needs the LaunchDescription; end the function with `return ld`, because '
                          'add_action() and add_entity() return None'),
    _FAILS: ('error', 'generate_launch_description is not a function that the launch loader '
                      'can call without arguments to get a LaunchDescription, on any execution path'),
    # Only some execution paths fail. Not provably broken, so a warning rather
    # than an error: the hook must not fail a launch file whose guard is
    # always true in practice.
    _UNSET: ('warning', 'generate_launch_description is only bound on some execution paths '
                        '— the launch loader fails on any path that '
                        'leaves it unset'),
    _PARTLY: ('warning', 'generate_launch_description is not shown to be a function that the '
                         'launch loader can call without arguments to get a LaunchDescription '
                         'on every execution path'),
}


def validate_launch_file_syntax(filepath):
    """Check that a launch file compiles and exports a generate_launch_description the loader can call."""
    issues = []
    strict = filepath.endswith('.launch.py')
    try:
        with open(filepath, 'rb') as fh:
            raw = fh.read()
    except OSError as error:
        return _not_read(filepath, error)
    try:
        # Decode as the launch loader's import does (PEP 263 coding line,
        # strict UTF-8 otherwise). Undecodable source is a finding, not a
        # UnicodeDecodeError that aborts the whole hook. A `_launch.py` the
        # parser rejects is still judged by its text, so a launch file with
        # a syntax error is reported rather than skipped.
        source = (_source_encoding() or importlib.util).decode_source(raw)
        tree = ast.parse(source, filename=filepath)
    except (UnicodeError, LookupError) as e:  # LookupError: a coding line names no text codec
        if strict or _looks_like_launch_source(raw):
            issues.append({
                'file': filepath,
                'severity': 'error',
                'message': f'Source cannot be decoded for import (encoding): {e}',
            })
        return issues
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        # ValueError: a NUL byte, on Python before 3.12; the other two: too deeply nested
        if strict or _looks_like_launch_source(raw):
            issues.append(_syntax_issue(filepath, e))
        return issues
    # `await` in a plain def or `break` outside a loop: Python parses it, but
    # the import of the file fails all the same.
    encoding = _source_encoding()
    failure = encoding.compile_failure(source, tree, filepath) if encoding is not None else None
    rejected = isinstance(failure, (SyntaxError, ValueError))
    if rejected and strict:
        return [_syntax_issue(filepath, failure)]
    try:
        symbols = _module_symbols(tree.body, ChainMap({_MODULE: [tree]}))
    except RecursionError:  # Python reads it; this walk of the branches is not that deep
        return [{'file': filepath, 'severity': 'skipped', 'message': 'nested too deeply for this check'}]
    if rejected:  # the tree tells what kind of `_launch.py` file it is, as launch_validator selects them
        launch = (_is_bound(symbols, 'generate_launch_description')
                  or _imports_launch(tree) and not _is_test_module(filepath))
        return [_syntax_issue(filepath, failure)] if launch else issues
    if failure is not None:
        issues.append({'file': filepath, 'severity': 'skipped',
                       'message': f"not known whether Python compiles it ({str(failure) or 'out of memory'})"})
    state = _entry_state(tree, symbols)
    if state in _ENTRY_FINDINGS and not (
            state == _MISSING and _not_a_launch_description(filepath, tree, symbols)):
        severity, message = _ENTRY_FINDINGS[state]
        issues.append({'file': filepath, 'severity': severity, 'message': message})
    return issues


def validate_package_xml(filepath):
    """Check that a package.xml uses format 3 and has required elements."""
    issues = []
    try:
        import xml.etree.ElementTree as ET
        tree = ET.parse(filepath)
        root = tree.getroot()
        contract = _contract()
        texts: dict = {'name': [], 'license': []}  # of the elements, without what is inside another element
        for child in root:
            tag = contract.manifest_tag(child, root) if contract is not None else child.tag
            if tag in texts:
                texts[tag].append((child.text or '') + ''.join(inner.tail or '' for inner in child))
        empty = {tag for tag, found in texts.items() if not all(text.strip() for text in found)}
        fmt = root.attrib.get('format')
        if fmt is None:
            issues.append({
                'file': filepath,
                'severity': 'warning',
                'message': 'package.xml uses format 1 (no format attribute), recommend format 3',
            })
        elif fmt.strip() != '3':
            issues.append({
                'file': filepath,
                'severity': 'warning',
                'message': f'package.xml uses format {fmt}, recommend format 3',
            })
        # catkin_pkg refuses an empty name or license as it refuses a missing one.
        for tag, severity in (('name', 'error'), ('license', 'warning')):
            if not texts[tag] or tag in empty:
                issues.append({
                    'file': filepath,
                    'severity': severity,
                    'message': f'package.xml has an empty <{tag}> element' if texts[tag]
                    else f'package.xml missing <{tag}> element',
                })
    except OSError as error:
        return _not_read(filepath, error)
    except Exception as e:
        issues.append({
            'file': filepath,
            'severity': 'error',
            'message': f'Failed to parse package.xml: {e}',
        })
    return issues


def find_package_xmls(workspace):
    """Find all package.xml files in the workspace (depth-limited)."""
    results = []
    for root, dirs, files in os.walk(workspace):
        if _should_skip(root, workspace):
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs
                   if not d.startswith('.') and d not in _SKIP_DIRS]
        for f in files:
            if f == 'package.xml':
                results.append(os.path.join(root, f))
    return results


def find_yaml_files(workspace):
    """Find all YAML files in the workspace (depth-limited)."""
    results = []
    for root, dirs, files in os.walk(workspace):
        if _should_skip(root, workspace):
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs
                   if not d.startswith('.') and d not in _SKIP_DIRS]
        for f in files:
            if f.endswith(('.yaml', '.yml')):
                results.append(os.path.join(root, f))
    return results


def _distro_at_least(distro, minimum):
    """Order a distro name against *minimum* using the explicit table.

    Returns True/False when both sides are known, and None when the distro
    is unset or not in _DISTRO_ORDER (e.g. 'rolling') — callers must treat
    None as "cannot decide", not as either boolean.
    """
    rank = _DISTRO_ORDER.get((distro or '').strip().lower())
    if rank is None:
        return None
    return rank >= _DISTRO_ORDER[minimum]


def _walk_yaml(node, sections, values):
    """Collect the node sections and string scalars from a parsed YAML tree.

    A section is a mapping that holds `ros__parameters`, also with nothing in
    it: (node name, parameters). The name may stand behind its namespaces in
    one key, `/robot/amcl`, as rcl_yaml_param_parser takes it. Any other key
    names no node: a parameter, a topic, a service of another program's file.

    Each mapping and sequence is visited once: an alias is the same object
    wherever it is used, so a recursive alias (`a: &x [1, *x]`) ends and an
    alias used many times over is read once, not once per use.
    """
    seen = set()
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, (dict, list)):
            if id(item) in seen:
                continue
            seen.add(id(item))
        if isinstance(item, dict):
            for k, v in item.items():
                if isinstance(k, str) and isinstance(v, dict) and 'ros__parameters' in v:
                    given = v['ros__parameters']
                    sections.append((k.rpartition('/')[2], given if isinstance(given, dict) else {}))
                stack.append(v)
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str):
            values.append(item)


def _source_encoding():
    """The source_encoding module, which ships next to this hook; None when it cannot be imported."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import source_encoding
        return source_encoding
    except ImportError:  # pragma: no cover - ships next to this file
        return None
    finally:
        sys.path.pop(0)


def _yaml_loader():
    """source_encoding.load_yaml; None when it cannot be imported."""
    return getattr(_source_encoding(), 'load_yaml', None)


def validate_nav2_yaml(filepath):
    """Lightweight Nav2 YAML lint: syntax plus selected legacy identifiers.

    Scope (deliberately narrow — this is a lint, not semantic validation):
    - YAML syntax errors, reported only for files whose path mentions nav2
      (an unparseable file cannot be classified by content, and failing the
      hook on arbitrary broken YAML would be a false positive).
    - Distro-aware advisories (severity: warning) on parsed files that look
      like Nav2 parameter files:
        * pre-Humble recovery naming (recoveries_server / nav2_recoveries/)
        * pre-Galactic BT navigator parameter (default_bt_xml_filename) of
          bt_navigator, a wildcard, or a node that has plugin_lib_names too
      Node names are those of the sections, whatever namespace they are in.
      Advisories are suppressed when ROS_DISTRO orders below the rename
      boundary (the identifier is valid there) and annotated with a
      confirm-the-target-distro note when ROS_DISTRO is unset or unknown.

    It does NOT verify plugin exports, parameter types, BT XML contents,
    that the stack builds, or lifecycle behavior. Working with parsed names
    and values means commented-out mentions are never flagged.

    The file is read as rcl reads a parameter file (source_encoding.load_yaml):
    keys as written and an unquoted date as text. Only text that is not YAML
    is a syntax error; a value that cannot be built (a custom tag, `!!bool
    maybe`) leaves the file unlinted and says so (severity 'skipped'): rcl of
    Humble and Jazzy reads custom tags without an error.

    Requires PyYAML; returns no issues when it is unavailable (main()
    surfaces that condition via checks_skipped).
    """
    issues = []
    if not _HAVE_YAML:
        return issues

    nav2_path = 'nav2' in filepath.lower()
    try:
        with open(filepath, 'rb') as fh:
            raw = fh.read(_MAX_YAML_BYTES + 1)
    except OSError as error:
        return _not_read(filepath, error)
    # Only a file that mentions a Nav2 marker can produce a finding below, so
    # the pure-Python parse is skipped for everything else (map dumps,
    # recorded point lists, calibration files) instead of repeating it at
    # every Stop. Decoding with replacement keeps a non-UTF-8 file from
    # raising here; PyYAML reports its own encoding errors as YAMLError.
    text = raw.decode('utf-8', errors='replace')
    if not nav2_path and 'nav2_' not in text and not any(
            hint in text for hint in _NAV2_KEY_HINTS):
        return issues
    if len(raw) > _MAX_YAML_BYTES:
        return [{
            'file': filepath,
            'severity': 'skipped',
            'message': f'larger than {_MAX_YAML_BYTES} bytes; not parsed',
        }]
    load_yaml = _yaml_loader()
    if load_yaml is None:  # pragma: no cover - ships next to this file
        return [{'file': filepath, 'severity': 'skipped', 'message': 'loader unavailable'}]
    docs, failure = load_yaml(raw, 'ros_params')
    if failure is not None:
        if failure.syntax and nav2_path:
            issues.append({
                'file': filepath,
                'severity': 'error',
                'message': f'YAML syntax error: {failure}',
            })
        elif not failure.syntax:
            issues.append({'file': filepath, 'severity': 'skipped', 'message': str(failure)})
        return issues

    sections: list = []
    values: list = []
    for doc in docs:
        _walk_yaml(doc, sections, values)
    names = {name for name, _given in sections}

    looks_like_nav2 = bool(names & _NAV2_KEY_HINTS) or any(
        v.startswith('nav2_') for v in values)
    if not looks_like_nav2:
        return issues

    distro = os.environ.get('ROS_DISTRO')

    uses_legacy_recovery = ('recoveries_server' in names or
                            any('nav2_recoveries/' in v for v in values))
    at_least_humble = _distro_at_least(distro, 'humble')
    if uses_legacy_recovery and at_least_humble is not False:
        msg = ('pre-Humble recovery naming (recoveries_server / '
               'nav2_recoveries/): renamed to behavior_server / '
               'nav2_behaviors/ in Humble — this configuration is ignored '
               'or fails to load on Humble and newer')
        if at_least_humble is None:
            msg += ' (ROS_DISTRO unset/unknown — confirm the target distro)'
        issues.append({
            'file': filepath,
            'severity': 'warning',
            'message': msg,
        })

    at_least_galactic = _distro_at_least(distro, 'galactic')
    uses_legacy_bt = any('default_bt_xml_filename' in given and (
        name in ('bt_navigator', '*', '**') or 'plugin_lib_names' in given) for name, given in sections)
    if uses_legacy_bt and at_least_galactic is not False:
        msg = ('pre-Galactic BT navigator parameter '
               '(default_bt_xml_filename): Galactic and newer use '
               'default_nav_to_pose_bt_xml / default_nav_through_poses_bt_xml'
               ' — the old name is silently ignored')
        if at_least_galactic is None:
            msg += ' (ROS_DISTRO unset/unknown — confirm the target distro)'
        issues.append({
            'file': filepath,
            'severity': 'warning',
            'message': msg,
        })

    return issues


def _resolve_log_path(workspace):
    """Return the execution-log path if logging is opted in, else None.

    SKILL_RUNS_LOG unset or empty  -> no logging. A read-only session must
        not dirty the working tree, so opt-in is the default-off.
    '0' / 'false' / 'no' / 'off' (any case) -> no logging either; './off' is
        the way to a file of such a name.
    '1' / 'true' / 'yes' (any case) -> default '.skill-runs.log' in the
        workspace root (the pre-1.2 behavior).
    any other value                 -> treated as a file path; relative
        paths resolve against the workspace root.
    """
    raw = os.environ.get('SKILL_RUNS_LOG', '').strip()
    if not raw or raw.lower() in ('0', 'false', 'no', 'off'):
        return None
    if raw.lower() in ('1', 'true', 'yes'):
        return os.path.join(workspace, '.skill-runs.log')
    if os.path.isabs(raw):
        return raw
    return os.path.join(workspace, raw)


def _resolve_workspace():
    """Pick the workspace path to scan, preferring explicit signals.

    Real Claude Code (verified 2026-05-21) sends Stop-event payloads via
    stdin including a `cwd` field naming the workspace root. We prefer that
    over `os.getcwd()` because the hook process may be invoked from a
    different working directory than the user's actual project root.

    Resolution order:
      1. SKILL_WORKSPACE env var (explicit override, used by pytest)
      2. stdin JSON payload `cwd` (real Claude Code)
      3. CLAUDE_PROJECT_DIR env var (Claude Code sets this for hooks)
      4. os.getcwd() fallback
    """
    explicit = os.environ.get('SKILL_WORKSPACE')
    if explicit:
        return explicit

    cwd = None
    if not sys.stdin.isatty():
        try:
            raw = sys.stdin.read()
            if raw.strip():
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    cwd = payload.get('cwd')
                    if cwd and os.path.isdir(cwd):
                        return cwd
        except Exception:  # noqa: BLE001 - workspace detection is best-effort
            # Deliberately broad: a malformed or unreadable payload must
            # fall through to the env/cwd resolution below, never crash the
            # hook. (Listing JSONDecodeError/OSError alongside Exception, as
            # this used to, was redundant - Exception already covers them.)
            pass

    project_dir = os.environ.get('CLAUDE_PROJECT_DIR')
    if project_dir and os.path.isdir(project_dir):
        return project_dir

    try:
        return os.getcwd()
    except OSError:
        # The directory was removed under the session (a deleted worktree): there is nothing to check in it.
        if isinstance(cwd, str) and os.path.isabs(cwd):
            return cwd
        raise


# The changed-file set comes from Git (S5). Git output is read as bytes and
# decoded as the file system names files (os.fsdecode, PEP 383), so a name
# that is not UTF-8 is still found. A submodule or a repository inside the
# workspace (vcs import, a clone under src/) is listed by its own status,
# down to _REPO_DEPTH levels; outside every repository the files are walked.
# So are the files of a repository whose changes Git cannot list, or not in
# time. All of it ends at a deadline; what was not listed is said in a note.
_GIT_SECONDS = 6.0
_STOP_SECONDS = 9.0
# How long the report still waits for the file that is being checked when the time ends.
_GRACE_SECONDS = 1.5
# What a walk leaves of the Stop time, so that the files it found are checked.
_CHECK_SECONDS = 1.0
_MAX_REPOS = 256
_REPO_DEPTH = 4
# What a note about Git adds when every file the scan lists is checked instead.
_UNCHANGED_TOO = '; files were checked whether changed or not'
_ITS_FILES = '; its files were checked whether changed or not'
# Why the changes in a repository are not known: no answer in time, or no answer Git could give.
_LATE = 'time limit reached: the changes in %s were not listed'
_UNREAD = 'changed files: git could not list the changes in %s'
# Repositories one note names, and the characters it gives them (a Stop shows whole notes, claude_hook.NOTES_ROOM);
# it counts the others.
_NAMED = 40
_NAMES_ROOM = 1000


def _kind(path):
    """The check a file gets by its name: launch file (0), package.xml (1), YAML file (2), or None."""
    name = os.path.basename(path)
    return (0 if name.endswith(('.launch.py', '_launch.py')) else 1 if name == 'package.xml'
            else 2 if name.endswith(('.yaml', '.yml')) else None)


class _Closed:
    """What a run below *root* was kept from reading, told at the end in one note for each reason.

    *files* a check would have read, and *folders* that could not be listed, so
    that what changed in them is not known; each is a path with the reason.
    *inside* are names that git gave from within a submodule it does not name.
    """

    def __init__(self, root):
        self.root = root
        self.files, self.folders, self.inside = {}, {}, {}

    def __bool__(self):
        return bool(self.files or self.folders or self.inside)

    def folder(self, error):
        """The onerror of os.walk. A directory no file is checked in is not missed."""
        path = error.filename or self.root
        if not _is_absent(error) and not _excluded(path, self.root):
            self.folders.setdefault(path, error.strerror or type(error).__name__)

    def look(self, path):
        """Note the file at *path* when it may be there and cannot be looked at."""
        try:
            os.stat(path)
        except OSError as error:
            if not _is_absent(error):
                self.files.setdefault(path, error.strerror or type(error).__name__)

    def _told(self, everything):
        """(files, folders) to tell: {path: reason}. A file in a directory that is told is not told again."""
        folders = dict(self.folders) if everything else {}
        files = {path: reason for path, reason in dict(self.files).items()
                 if not any(str(folder) in folders for folder in Path(path).parents)
                 and (everything or _kind(path) == 1 or 'nav2' in os.path.relpath(path, self.root).lower())}
        inside = dict(self.inside) if everything else {}
        for name, (reason, folder) in inside.items():
            path = os.path.join(self.root, name)
            if not (any(inside.get(str(above), ('', False))[1] for above in Path(name).parents)
                    or any(known.endswith(os.sep + name) for known in [*self.files, *self.folders])):
                (folders if folder else files).setdefault(path, reason + ', in a submodule')
        return files, folders

    def notes(self, everything):
        """The notes. Without *everything* only for a package.xml and for files whose path names nav2.

        claude_hook._names_known reads the paths back from these notes.
        """
        notes = []
        for found, one, many in zip(self._told(everything), (
                '1 file could not be read and was not checked',
                '1 directory could not be listed, and what changed in it is not known'), (
                '%d files could not be read and were not checked',
                '%d directories could not be listed, and what changed in them is not known')):
            for reason in sorted(set(found.values())):
                paths = sorted(path for path in found if found[path] == reason)
                notes.append('changed files: %s (%s): %s' % (
                    one if len(paths) == 1 else many % len(paths), _text(reason), _names(paths, self.root)))
        return notes


class _Listing:
    """What one enumeration below *root* shares: its deadlines, the repositories met and the notes it leaves."""

    def __init__(self, root, deadline, notes, walk_deadline=None, closed=None):
        self.root = root
        self.deadline = deadline
        self.walk_deadline = deadline if walk_deadline is None else walk_deadline  # once Git is done
        self.notes = notes
        self.repos = 0
        # Left for when Git is done: (repository, _LATE or _UNREAD), whose files are then walked, and the
        # ignored directories no time was left to look for repositories in.
        self.unlisted, self.unsearched = [], []
        self.tracked = set()  # the tracked files Git listed: they are checked before the new ones
        self.closed = closed if closed is not None else _Closed(root)
        self.marked = []  # (directory with COLCON_IGNORE, nesting level): the repositories in them are asked last
        self.over = []  # the repositories past _MAX_REPOS

    def note(self, text):
        if text not in self.notes:
            self.notes.append(text)

    def expired(self):
        return time.monotonic() >= self.deadline


def _shown(path):
    """*path* as a report shows it (hook_contract.display_path)."""
    contract = _contract()
    return contract.display_path(path) if contract is not None else path


def _names(paths, root):
    """The repositories *paths*, relative to *root*, as one note names them."""
    names = [_shown(os.path.relpath(path, root)) for path in paths[:_NAMED]]
    while len(', '.join(names)) > _NAMES_ROOM:
        names.pop()
    return ', '.join(names + ['%d more' % (len(paths) - len(names))] * (len(paths) > len(names)))


# Set for a hook that Git runs, for example, these name the repository of the workspace. Git prefers them to the
# directory it is asked in, so they are kept from the calls for a repository further in. Settings such as
# GIT_CONFIG_COUNT stay: without safe.directory Git does not read a checkout of another user.
_GIT_LOCATION = frozenset((
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_IMPLICIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_PREFIX',
    'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_SHALLOW_FILE', 'GIT_GRAFT_FILE'))


def _git(args, cwd, listing, nested=False):
    """git in *cwd*, its output as bytes, within what is left of the deadline (at most 10 s a call).

    With *nested* the repository is the one *cwd* lies in, whatever the variables of the workspace's name.
    """
    left = listing.deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired(['git'] + args, 0)
    environment = {name: value for name, value in os.environ.items()
                   if not (nested and name.upper() in _GIT_LOCATION)}
    environment['LC_ALL'] = 'C'  # see _closed_to_git
    return subprocess.run(['git', '--no-optional-locks', '-C', cwd] + args, capture_output=True,
                          timeout=min(10.0, left), env=environment)


def _git_above(path):
    """True when *path* or a directory above it holds .git, or GIT_DIR or GIT_WORK_TREE is set."""
    if os.environ.get('GIT_DIR') or os.environ.get('GIT_WORK_TREE'):
        return True
    current = os.path.abspath(path)
    while True:
        if os.path.lexists(os.path.join(current, '.git')):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


# What `git status` writes to stderr, with exit status 0, of a directory it cannot open (dir.c, open_cached_dir)
# and of a tracked file it cannot look at (diff-lib.c, run_diff_files: perror).
_GIT_CLOSED = re.compile(rb"warning: could not open directory '(?P<folder>.+)': (?P<why>.+)"
                         rb'|(?!warning: |error: |fatal: )(?P<file>.+): (?P<reason>[^:]+)')


def _closed_to_git(stderr, root, listing):
    """Take from *stderr* of a `git status` what it could not look at: it does not list those changes."""
    for line in stderr.splitlines():
        said = _GIT_CLOSED.fullmatch(line)
        if said is None or said['folder'] is None and _kind(os.fsdecode(said['file'])) is None:
            continue
        name = os.path.normpath(os.fsdecode(said['folder'] or said['file']))
        path = os.path.join(root, name)
        try:
            if listing.expired():
                raise OSError(errno.EACCES, os.fsdecode(said['why'] or said['reason']), path)
            if said['folder'] is None:
                os.stat(path)
            else:
                os.scandir(path).close()
        except OSError as error:
            if not _is_absent(error):
                if said['folder'] is None:
                    if not _excluded(os.path.dirname(path), listing.root):
                        listing.closed.files.setdefault(path, error.strerror)
                else:
                    listing.closed.folder(error)
                continue
        # Not here: the status of a submodule, which git runs itself, names its files from its own root.
        if not _excluded(name if said['folder'] else os.path.dirname(name) or '.', '.'):
            listing.closed.inside.setdefault(
                name, (os.fsdecode(said['why'] or said['reason']), said['folder'] is not None))


def _repo_changes(cwd, paths, listing, depth):
    """Add to *paths* the files Git lists as changed or new under *cwd*; None, or why it did not (_LATE, _UNREAD).

    --no-optional-locks: a plain `git status` refreshes and rewrites
    .git/index under index.lock. Run at every Stop, that made a concurrent
    `git add`/`git commit` in the same repository fail with "index.lock:
    File exists" (16 of 890 adds in one measurement), and it writes into a
    workspace the hook must otherwise leave alone. `-z` leaves every path
    verbatim and `--no-renames` keeps each record to one path field.
    `--ignored=matching` names the ignored directories, in which a
    repository of its own (a clone under an ignored src/) is looked for.
    `--ignore-submodules=none`: the settings that keep a changed submodule
    out of the list (submodule.<name>.ignore, diff.ignoreSubmodules) do not
    apply here. Only the workspace itself (*depth* 0) follows GIT_DIR and the
    variables like it.
    """
    listing.repos += 1
    if listing.repos > _MAX_REPOS:
        listing.over.append(cwd)
        return None
    try:
        top = _git(['rev-parse', '--show-toplevel'], cwd, listing, depth > 0)
        status = _git(['status', '--porcelain', '-z', '--untracked-files=all', '--no-renames',
                       '--ignored=matching', '--ignore-submodules=none', '--', '.'], cwd,
                      listing, depth > 0) if top.returncode == 0 else None
    except subprocess.TimeoutExpired:
        return _LATE
    except (OSError, subprocess.SubprocessError):
        return _UNREAD
    if status is None or status.returncode != 0:
        return _UNREAD
    # Git ends the path with one newline (on Windows too); any other one belongs to the directory's name.
    root = os.fsdecode(top.stdout.removesuffix(b'\n'))
    _closed_to_git(status.stderr, root, listing)
    deeper = cut = False
    for record in status.stdout.split(b'\0'):
        if len(record) < 4:
            continue
        path = os.path.abspath(os.path.join(root, os.fsdecode(record[3:])))
        if record[:2] == b'!!':
            inner = []
            if record.endswith(b'/'):
                # *cwd* may itself be inside the ignored directory: then only *cwd* is looked through
                folder = cwd if (cwd + os.sep).startswith(path + os.sep) else path
                if listing.expired():
                    listing.unsearched.append(folder)
                else:
                    inner = _repositories_in(folder, listing, depth + 1)
        else:
            # Only a name that can be a directory is looked up on disk: Git ends an untracked one with a slash, and
            # a tracked one may be a submodule. Past the deadline a tracked name is taken for a file.
            untracked = record[:2] == b'??'
            cut = cut or not untracked and listing.expired()
            if (record.endswith(b'/') if untracked else not cut) and (
                    os.path.isdir(path) and os.path.lexists(os.path.join(path, '.git'))):
                # a submodule or a repository of its own, unless no file is checked there
                inner = [] if _excluded(path, listing.root) else [path]
            else:
                paths.add(path)
                if not untracked:
                    listing.tracked.add(path)
                continue
        if depth >= _REPO_DEPTH:
            deeper = deeper or bool(inner)
            continue
        for repository in inner:
            _nested(repository, paths, listing, depth + 1)
    if cut:
        listing.note('time limit reached: repositories in %s were not all looked for' % _shown(cwd))
    if deeper:
        listing.note('changed files: the repositories in %s were not listed: they are nested more than %d levels '
                     'deep' % (_shown(cwd), _REPO_DEPTH))
    return None


def _nested(path, paths, listing, depth):
    """The changes of the repository at *path*; when Git does not tell them, its files are walked later."""
    why = _repo_changes(path, paths, listing, depth)
    if why is not None:
        listing.unlisted.append((path, why))


def _walk_unlisted(paths, listing, take):
    """Add to *paths* every file of the repositories whose changes Git did not list, until the walk deadline.

    This comes after every repository was asked, so that no walk takes time
    from Git, and after *take* had the files Git did list, so that no file
    that need not have changed takes the time of one that did; of those, the
    changed ones come before the new ones, and the new ones a walk would not
    reach (_MAX_SCAN_DEPTH) last: they may be the many files of a data set.
    Of the files walked, those of the
    smallest repository are taken first. Several repositories that did not
    answer in time share one note (a slow disk makes all of them late), which
    names those not walked or not taken whole, and several that Git cannot
    read (a workspace another user owns) share one that names them.
    """
    take(sorted(listing.tracked))
    new = [path for path in sorted(paths - listing.tracked) if _kind(path) is not None]
    deep = {path for path in new if _should_skip(os.path.dirname(path), listing.root)}
    take([path for path in new if path not in deep])
    take([path for path in new if path in deep])
    listing.deadline = listing.walk_deadline
    several = [why for _path, why in listing.unlisted].count(_UNREAD) > 1
    walked = []
    for path, why in chain(listing.unlisted, ((path, _LATE) for folder in listing.unsearched
                                              for path in _repositories_in(folder, listing, 1))):
        files = set()
        if why == _UNREAD and not several or not walked or not listing.expired():
            files = set(_walk_files(path, listing)) - paths
        paths |= files
        # A walk the deadline ended says so itself: then not all of its files were checked.
        walked.append((path, why, sorted(files), listing.expired()))
    left = set(take([file for item in sorted(walked, key=lambda item: len(item[2])) for file in item[2]]))
    late, cut, unread, whole = [], [], [], True
    for path, why, files, ended in walked:
        ended = ended or not left.isdisjoint(files)
        if why == _UNREAD:
            unread.append(path)
            whole = whole and not ended
        else:
            late.append(path)
            cut += [path] if ended else []
    if several:
        listing.note(_UNREAD % ('repositories below %s (%s)' % (_shown(listing.root), _names(unread, listing.root)))
                     + (_ITS_FILES.replace('its', 'their') if whole else '; not all of their files were checked'))
    elif unread:
        listing.note(_UNREAD % _shown(unread[0]) + (_ITS_FILES if whole else ''))
    if len(late) == 1:
        listing.note(_LATE % _shown(late[0]) + ('' if cut else _ITS_FILES))
    elif late:
        checked = _ITS_FILES.replace('its', 'their') + (', but not all of those in ' if cut else '')
        listing.note(_LATE % ('repositories below ' + _shown(listing.root))
                     + (checked if len(cut) < len(late) else '; not all files were checked in ')
                     + _names(cut, listing.root))


def _repositories_in(folder, listing, depth, later=True):
    """The repositories below *folder* (an ignored directory), outside the directories no file is checked in.

    What colcon built or installed is left out: the directory holds
    COLCON_IGNORE and the file colcon marks its kind with (colcon-core,
    verb/__init__.py). Any other directory with COLCON_IGNORE may hold sources
    this session changed. It is often an archive of many clones, so with
    *later* it is put aside (_ask_marked), to take no time from the others.
    """
    found = []
    for root, dirs, files in os.walk(folder, onerror=listing.closed.folder):
        if listing.expired():
            listing.note('time limit reached: repositories in %s were not all looked for' % _shown(folder))
            break
        ignored = 'COLCON_IGNORE' in files
        if (_should_skip(root, listing.root)
                or ignored and ('.built_by' in files or '.colcon_install_layout' in files)):
            dirs.clear()
            continue
        if ignored and later and depth <= _REPO_DEPTH:
            listing.marked.append((root, depth))
            dirs.clear()
            continue
        if '.git' in dirs or '.git' in files:
            found.append(root)
            dirs.clear()
            continue
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in _SKIP_DIRS)
    return found


def _ask_marked(paths, listing, take):
    """Add to *paths* the changes in the repositories below the directories with COLCON_IGNORE.

    They come after all other files were checked and have a limit on
    repositories of their own, so that an archive never hides a change that is
    found without it.
    """
    listing.repos = 0
    while listing.marked:
        folders, listing.marked = listing.marked, []
        listing.unlisted, listing.unsearched, listing.tracked = [], [], set()
        if listing.expired():
            listing.note('time limit reached: repositories were not looked for in '
                         + _names([folder for folder, _depth in folders], listing.root))
            return
        found = set()
        for folder, depth in folders:
            for repository in _repositories_in(folder, listing, depth, later=False):
                _nested(repository, found, listing, depth)
        found -= paths
        _walk_unlisted(found, listing, take)
        paths |= found


def _walk_files(folder, listing, repositories=None):
    """The files under *folder* the scan reaches; a repository met on the way is added to *repositories*."""
    found = []
    for root, dirs, files in os.walk(folder, onerror=listing.closed.folder):
        if listing.expired():
            listing.note('time limit reached: files below %s were not all listed' % _shown(root))
            break
        if repositories is not None and root != folder and ('.git' in dirs or '.git' in files):
            repositories.append(root)
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs if not _should_skip(os.path.join(root, d), listing.root)]
        found.extend(os.path.join(root, name) for name in files)
    return found


def _finish(paths, listing, take):
    """What is left to do once Git was asked for the changes; returns *paths* with what this adds."""
    _walk_unlisted(paths, listing, take)
    _ask_marked(paths, listing, take)
    if listing.over:
        listing.note('changed files: more than %d repositories, the changes in %s were not listed' % (
            _MAX_REPOS, _shown(listing.over[0]) if len(listing.over) == 1
            else '%d of them (%s)' % (len(listing.over), _names(listing.over, listing.root))))
    return paths


def _git_touched_paths(workspace, notes=None, deadline=None, walk_deadline=None, take=lambda files: (), closed=None):
    """Return absolute paths of the files changed or new in the workspace, or None when that is unknown.

    In a Git work tree, what `git status` lists, in every submodule and
    repository inside it too. Outside any work tree (a colcon workspace whose
    packages are separate clones), the changes of each repository found, and
    every file outside them. None means the set is unknown (Git missing, no
    repository at all, or one whose status Git cannot read, or not in time):
    the caller then checks every file it finds. The files of a repository
    further in that Git cannot list are all returned, changed or not:
    *walk_deadline* (by default *deadline*) ends that walk. What the deadlines
    leave unlisted is said in *notes*. *take* is called with the files as they
    become known, first with all that Git listed, and returns those it did not get to.
    *closed* (_Closed) gets what could not be read.
    """
    listing = _Listing(workspace, deadline if deadline is not None else time.monotonic() + _GIT_SECONDS,
                       notes if notes is not None else [], walk_deadline, closed)
    paths = set()
    try:
        inside = _git(['rev-parse', '--is-inside-work-tree'], workspace, listing)
    except subprocess.TimeoutExpired:
        listing.note('time limit reached: the changed files were not listed' + _UNCHANGED_TOO)
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    if inside.returncode == 0 and inside.stdout.strip() == b'true':
        why = _repo_changes(workspace, paths, listing, 0)
        if why is None:
            return _finish(paths, listing, take)
        listing.note(why % _shown(workspace) + _UNCHANGED_TOO)
        return None
    if _git_above(workspace):
        listing.note('changed files: git could not read the repository of %s' % _shown(workspace) + _UNCHANGED_TOO)
        return None
    repositories = []
    paths.update(_walk_files(workspace, listing, repositories))
    if not repositories:
        return None  # no repository at all: nothing tells what changed
    for repository in repositories:
        _nested(repository, paths, listing, 1)
    return _finish(paths, listing, take)


def _validation_files(workspace, notes=None, deadline=None, walk_deadline=None, check=None, closed=None):
    """Select changed candidates without a walk; scan once when Git is unknown.

    *deadline* ends the Git listing; *walk_deadline* (by default *deadline*)
    ends that scan, and the walk of the repositories Git could not list, so a
    Git that used up its time still leaves them time of their own. *notes*
    collects what either deadline left unlisted.
    *check* gets each file as soon as it is selected, with the place of its
    list in the result, so a slow disk leaves some files checked and not all
    of them only looked up. It answers False when the time is over: from then
    on a file is selected by its name alone.
    When the scan too runs out of time, or its files are not all checked, the
    note about Git no longer says that files were checked.
    *closed* (_Closed) gets what could not be read.
    """
    workspace = os.path.realpath(workspace)
    closed = closed if closed is not None else _Closed(workspace)
    marked = len(notes) if notes is not None else 0
    selected = ([], [], [])

    def take(paths):
        """Select from *paths* and check what is selected; return the files the time was over for."""
        named, left = ([], [], []), []
        for path in paths:
            kind = _kind(path)
            # The directories a scan leaves out hold no candidate either when Git names the file. The depth of a
            # scan only limits how far it walks: a changed file is a candidate at any depth.
            if kind is not None and not _excluded(os.path.dirname(path), workspace):
                named[kind].append(path)  # the file system is not asked yet: a scan may list every file
        for kind, files in enumerate(named):
            for path in files:
                # A deleted file, directory, FIFO, or escaping link is not a candidate.
                if not left and not (os.path.isfile(path) and Path(os.path.realpath(path)).is_relative_to(workspace)):
                    closed.look(path)
                    continue
                selected[kind].append(path)
                if check is not None and not check(kind, path):
                    left.append(path)
        return left

    if notes is None and deadline is None:
        touched = _git_touched_paths(workspace)
        take(sorted(touched or ()))
    else:
        touched = _git_touched_paths(workspace, notes, deadline, walk_deadline, take, closed)
    if touched is None:
        candidates, ended = [], False
        walk_deadline = deadline if walk_deadline is None else walk_deadline
        for root, dirs, files in os.walk(workspace, onerror=closed.folder):
            ended = walk_deadline is not None and time.monotonic() >= walk_deadline
            if ended:
                _Listing(workspace, walk_deadline, notes if notes is not None else []).note(
                    'time limit reached: files below %s were not all listed' % _shown(root))
                break
            dirs[:] = [d for d in dirs
                       if not _should_skip(os.path.join(root, d), workspace)]
            candidates.extend(os.path.join(root, name) for name in files)
        if (take(candidates) or ended) and notes is not None:
            notes[marked:] = [note[:-len(_UNCHANGED_TOO)] if note.endswith(_UNCHANGED_TOO) else note
                              for note in notes[marked:]]
    return selected


def _contract():
    """hook_contract from this directory, or None when it cannot be loaded."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import hook_contract
    except ImportError:  # pragma: no cover - ships next to this file
        return None
    finally:
        sys.path.pop(0)
    return hook_contract


def _text(value):
    """A text a JSON report can carry: a character that stands for a byte that is not UTF-8 is shown escaped."""
    if not isinstance(value, str) or not any('\ud800' <= char <= '\udfff' for char in value):
        return value
    return ''.join('\\x%02x' % (ord(char) - 0xdc00) if '\udc80' <= char <= '\udcff'
                   else '\\u%04x' % ord(char) if '\ud800' <= char <= '\udfff' else char for char in value)


# What only a ROS manifest says, read as text because the file may not parse: a mistyped end tag, an unescaped `&`.
_ROS_MANIFEST_TEXT = (r"""<package\s+format\s*=\s*["'][123]["']\s*>"""
                      r'|<(?:buildtool_depend|build_type)\b[^<>]*>\s*(?:ament_|catkin)')


def _ros_evidence(path):
    """Signs that the directory of the package.xml at *path* is a ROS package, when its shape does not tell.

    A ROS package above it, what the manifest says as text, a CMakeLists.txt
    that calls ament_package() or catkin_package(), or a setup.py that
    installs the ament index marker.
    """
    folder = os.path.dirname(os.path.abspath(path))
    if _ros_package_above(folder):
        return True
    for name, mark in (('package.xml', _ROS_MANIFEST_TEXT),
                       ('CMakeLists.txt', r'(?:ament|catkin)_package\('), ('setup.py', 'ament_index')):
        try:
            with open(os.path.join(folder, name), 'rb') as handle:
                text = handle.read(_MANIFEST_MAX_BYTES).decode('utf-8', 'replace')
        except OSError:
            continue
        if re.search(mark, text):
            return True
    return False


def _is_kept(path):
    """True when the file at *path* is there and cannot be opened: the check then says so."""
    try:
        with open(path, 'rb'):
            return False
    except OSError as error:
        return not _is_absent(error)


def _ros_around(closed, workspace, deadline):
    """Whether what could not be read may matter to ROS: a ROS package holds it, or is anywhere in *workspace*.

    A data directory of another user in a web project is not worth a word at
    every Stop. The walk ends at *deadline*, and with the question open it is told.
    """
    contract = _contract()
    if any(time.monotonic() >= deadline or _ros_package_above(path, workspace)
           for path in chain(closed.files, closed.folders)):
        return True
    for root, dirs, files in os.walk(workspace):
        if time.monotonic() >= deadline:
            return True
        if 'package.xml' in files and (contract is None or contract.ros_manifest_shape(
                os.path.join(root, 'package.xml')) is True):
            return True
        dirs[:] = sorted((d for d in dirs if not _should_skip(os.path.join(root, d), workspace)),
                         key=lambda name: name != 'src')
    return False


def _manifest_in_scope(path, notes):
    """Whether an automatic run checks this package.xml (hook_contract.ros_manifest_shape).

    A package.xml of another kind (PEAR, PECL) is left alone. One whose kind
    the file does not tell is checked when something else marks a ROS
    package there, and otherwise named in *notes* as not checked.
    """
    contract = _contract()
    shape = contract.ros_manifest_shape(path) if contract is not None else True
    if shape is True or (shape is None and (_is_kept(path) or _ros_evidence(path))):
        return True
    if shape is None:
        notes.append('package_xml: %s: not checked: nothing marks it as a ROS package manifest' % _shown(path))
    return False


def _report_versions():
    """(contract version, the function that gives the bundle version by a deadline: hook_contract.read_release)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import hook_contract
        return hook_contract.CONTRACT_VERSION, hook_contract.read_release()
    except ImportError:  # pragma: no cover - ships next to this file
        return '1.11.0', lambda deadline: None
    finally:
        sys.path.pop(0)


class _Run:
    """What the check has found so far. The thread that works fills it; main() copies it, also while that one waits."""

    def __init__(self):
        self.issues, self.skipped, self.notes = [], [], []
        self.checked, self.unchecked, self.yaml = [0, 0, 0], 0, False
        self.closed, self.everything = None, True


def _check(state, workspace, start, deadline):
    """The check of *workspace*, into *state*."""
    contract = _contract()
    closed = contract.unreadable_root(workspace) if contract is not None and _workspace_is_explicit() else None
    if closed:
        state.notes.append(closed)
        return
    root = os.path.realpath(workspace)
    scope_root = None if _workspace_is_explicit() else root
    state.closed = _Closed(root)

    def check(kind, path):
        """Check one launch file (0), package.xml (1) or YAML file (2); False when the time is over."""
        if time.monotonic() >= deadline:
            state.unchecked += 1
            return False
        if scope_root is not None and (kind == 0 and not _launch_file_in_scope(path, scope_root)
                                       or kind == 1 and not _manifest_in_scope(path, state.skipped)):
            return True
        found = (validate_launch_file_syntax, validate_package_xml, validate_nav2_yaml)[kind](path)
        if found is _GONE:
            return True
        for issue in found:
            if issue['severity'] == 'unread':
                state.closed.files.setdefault(path, issue['message'])
                return True
            if issue['severity'] == 'skipped':
                step = 'launch' if kind == 0 else 'nav2_yaml'
                state.skipped.append(f"{step}: {_shown(issue['file'])}: {_text(issue['message'])}")
            else:
                state.issues.append(issue)
        state.checked[kind] += 1
        return True

    state.yaml = bool(_validation_files(workspace, state.notes, min(start + _GIT_SECONDS, deadline),
                                        deadline - _CHECK_SECONDS, check, state.closed)[2])
    state.everything = (scope_root is None or not state.closed or any(state.checked[:2])
                        or _ros_around(state.closed, root, deadline))


def _in_thread(work, name):
    """*work* started on a thread of its own, or done here when the system allows no further thread."""
    thread = threading.Thread(target=work, name=name, daemon=True)
    try:
        thread.start()
    except RuntimeError:
        work()
        return None
    return thread


def _finished(thread, until):
    """Wait for *thread* (_in_thread) until the time.monotonic() value *until*; True when it is done."""
    if thread is not None:
        thread.join(max(until - time.monotonic(), 0.0))
    return thread is None or not thread.is_alive()


def _append_log(log_path, entry):
    try:
        with open(log_path, 'a', encoding='utf-8') as lf:
            lf.write(json.dumps(entry) + '\n')
    except OSError:
        pass  # logging is best-effort; never fail the hook over it


def main():
    warnings.filterwarnings('ignore', category=SyntaxWarning)  # what Python says about the files under check
    start = time.monotonic()
    deadline = start + _STOP_SECONDS
    contract, release = _report_versions()
    workspace = _resolve_workspace()
    state, errors = _Run(), []

    def work():
        try:
            _check(state, workspace, start, deadline)
        except BaseException as error:
            errors.append(error)

    # One call that a slow disk keeps waiting cannot be cut short from inside, and would cost the whole report: the
    # caller stops this process after 12 seconds. So the work is left at the end of its time, with what it found.
    finished = _finished(_in_thread(work, 'stop check'), deadline + _GRACE_SECONDS)
    if errors:
        raise errors[0]
    all_issues, notes, checked = list(state.issues), list(state.notes), list(state.checked)
    # Distinguish "no findings" from "check never ran": the key is always
    # present so consumers get a stable schema, and the PyYAML entry is
    # only added when there was actually YAML in scope to check.
    # What holds for the whole check comes before the single files: a reader may show only the first notes.
    checks_skipped = list(notes)
    if state.yaml and not _HAVE_YAML:
        checks_skipped.append('nav2_yaml: PyYAML is not installed')
    if state.unchecked:
        # Not all of them need have changed when a note says that Git did not tell every change.
        files = 'files' if notes else 'changed files'
        checks_skipped.append(f'time limit reached: {state.unchecked} {files} were not checked')
    if not finished:
        checks_skipped.append('time limit reached: the check was stopped while it waited for the disk; '
                              'what it had found is reported')
    if state.closed is not None:
        checks_skipped += state.closed.notes(state.everything)
    checks_skipped += list(state.skipped)
    # A name that is not UTF-8, or that holds a backslash, is shown as
    # hook_contract.display_path shows it; from_display gives the file back.
    all_issues = [dict(issue, file=_shown(issue['file']), message=_text(issue['message']))
                  for issue in all_issues]

    result = {
        'hook': 'ros2-engineering-skills:stop',
        'version': contract,
        'bundle_version': release(deadline),
        'issues_count': len(all_issues),
        'issues': all_issues,
        'checks_skipped': checks_skipped,
        'status': 'fail' if any(
            i['severity'] == 'error' for i in all_issues
        ) else 'pass',
    }

    # --- Execution log (opt-in) ---
    # Append a summary so the next session can see what was validated and
    # what issues were found. Only when SKILL_RUNS_LOG is set: without the
    # opt-in the hook must not write into the workspace at all (a read-only
    # session would otherwise end with a dirtied working tree).
    log_path = _resolve_log_path(workspace)
    writer = None
    if log_path is not None:
        from datetime import datetime, timezone
        # Severity-tagged summaries (errors first) so warning-only runs
        # still leave detail in the log. error_summaries is retained one
        # release for consumers of the pre-1.2 log format.
        ordered = sorted(
            all_issues,
            key=lambda i: 0 if i['severity'] == 'error' else 1)
        log_entry = {
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'status': result['status'],
            'issues_count': result['issues_count'],
            'launch_files_checked': checked[0],
            'package_xmls_checked': checked[1],
            'yaml_files_checked': checked[2],
            'checks_skipped': checks_skipped,
            'issue_summaries': [
                f"[{i['severity']}] {i['file']}: {i['message']}"
                for i in ordered
            ][:5],  # keep log concise
            'error_summaries': [
                i['message'] for i in all_issues
                if i['severity'] == 'error'
            ][:5],
        }
        writer = _in_thread(lambda: _append_log(log_path, log_entry), 'stop log')

    print(json.dumps(result, indent=2))
    _finished(writer, deadline + _GRACE_SECONDS)

    if result['status'] != 'fail':
        sys.exit(0)

    # Exit 1 is non-blocking, and for a non-blocking failure Claude Code
    # surfaces stderr — not the stdout JSON above. Without this the user
    # sees a bare "hook error" with no indication of which file is broken,
    # so the errors are repeated on the channel that is actually shown.
    for issue in all_issues:
        if issue['severity'] == 'error':
            print(f"{issue['file']}: {issue['message']}", file=sys.stderr)
    sys.exit(1)


def run():
    """The command: its arguments, the report, then out, even past a step that is still waiting on the disk."""
    contract = _contract()
    status = contract.answer_arguments(sys.argv[1:], USAGE) if contract is not None else None
    if status is None:
        try:
            main()
        except SystemExit as done:
            status = done.code
    sys.stdout.flush()
    sys.stderr.flush()
    if threading.active_count() > 1:
        os._exit(status)  # a thread left waiting must not hold the process open
    sys.exit(status)


if __name__ == '__main__':
    run()
