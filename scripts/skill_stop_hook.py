#!/usr/bin/env python3
"""Skills 2.0 Stop Hook — Post-execution validation for ros2-engineering-skills.

This hook runs when the skill execution stops. It validates that any generated
ROS 2 artifacts conform to the skill's engineering principles:

- Launch files: valid Python + generate_launch_description present
- package.xml: format 3, <name> and <license> elements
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
    1 — Validation errors found (reported to stdout as JSON); non-blocking
"""

import json
import os
import re
import subprocess
import sys
import time
import ast
import importlib.util
import warnings
from itertools import chain
import xml.etree.ElementTree as ET
from pathlib import Path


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

# Top-level keys that mark a YAML file as a Nav2 parameter file.
_NAV2_KEY_HINTS = frozenset((
    'bt_navigator', 'controller_server', 'planner_server',
    'behavior_server', 'recoveries_server', 'local_costmap',
    'global_costmap', 'velocity_smoother', 'collision_monitor',
    'waypoint_follower', 'smoother_server', 'amcl',
))


def _should_skip(dirpath, workspace):
    """Return True if *dirpath* should be pruned from the walk."""
    rel = os.path.relpath(dirpath, workspace)
    if rel == '.':
        return False  # never skip the workspace root itself
    parts = rel.split(os.sep)
    if len(parts) > _MAX_SCAN_DEPTH:
        return True
    return any(p.startswith('.') or p in _SKIP_DIRS for p in parts)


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
_MISSING = 'missing'
_SYNC = 'sync'              # callable and not a coroutine function — good
_ASYNC = 'async'            # returns a coroutine, not a LaunchDescription
_NON_CALLABLE = 'non_callable'   # bound, but to None/a literal/a module
_UNKNOWN = 'unknown'        # depends on a branch we cannot evaluate


def _classify_value(value, symbols):
    """State that assigning *value* leaves the target in."""
    if isinstance(value, ast.Lambda):
        return _SYNC
    if isinstance(value, (ast.Constant, ast.Dict, ast.List, ast.Tuple,
                          ast.Set, ast.JoinedStr)):
        # None, strings, numbers, containers — bound but uncallable.
        return _NON_CALLABLE
    if isinstance(value, ast.Name):
        # An alias is only as good as its target, so `x = None` followed by
        # `generate_launch_description = x` is just as broken as assigning
        # None directly, and aliasing a local `async def` is as broken as
        # declaring the entry point async. A name this module never bound
        # (a star-import, say) is unresolvable, so assume the author meant
        # a callable rather than inventing a failure.
        return symbols.get(value.id, _SYNC)
    if isinstance(value, (ast.Attribute, ast.Call, ast.Subscript)):
        return _SYNC  # cannot resolve; assume the author meant a callable
    return _UNKNOWN


def _is_falsy_literal(test):
    """True for `if False:` / `if 0:` — a branch that never runs."""
    return isinstance(test, ast.Constant) and not test.value


def _is_truthy_literal(test):
    return isinstance(test, ast.Constant) and bool(test.value)


def _merge_symbols(variants):
    """Combine per-branch symbol tables; disagreement means unknown."""
    merged = {}
    for name in set().union(*(set(v) for v in variants)):
        states = {v.get(name, _MISSING) for v in variants}
        merged[name] = states.pop() if len(states) == 1 else _UNKNOWN
    return merged


def _module_symbols(body, symbols=None):
    """Map every module-scope name to what it is bound to after *body*.

    Statements are processed in order and later bindings overwrite earlier
    ones, because that is what the interpreter does: a file that defines
    the entry point and then rebinds it to None exports None. Stopping at
    the first valid definition — as this check used to — accepts exactly
    that file.

    Only module-scope statements bind module attributes, so `if`/`try`/
    `with` are descended into but functions and classes are not. Tracking
    every name rather than just the entry point is what lets an alias be
    resolved through however many hops it takes.
    """
    if symbols is None:
        symbols = {}

    for node in body:
        if isinstance(node, ast.FunctionDef):
            symbols[node.name] = _SYNC
        elif isinstance(node, ast.AsyncFunctionDef):
            symbols[node.name] = _ASYNC
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                # Cannot see the other module; assume a real function.
                symbols[alias.asname or alias.name] = _SYNC
        elif isinstance(node, ast.Import):
            for alias in node.names:
                # `import pkg as name` binds a module, which is not callable.
                bound = alias.asname or alias.name.split('.')[0]
                symbols[bound] = _NON_CALLABLE
        elif isinstance(node, ast.Assign):
            value_state = _classify_value(node.value, symbols)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols[target.id] = value_state
        elif isinstance(node, ast.AnnAssign):
            # A bare annotation (`generate_launch_description: object`)
            # binds nothing — it neither creates nor destroys a binding.
            if node.value is not None and isinstance(node.target, ast.Name):
                symbols[node.target.id] = _classify_value(node.value, symbols)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols.pop(target.id, None)
        elif isinstance(node, ast.If):
            # A literal test means one branch is dead code; otherwise both
            # are reachable and a name is definite only where they agree.
            if _is_falsy_literal(node.test):
                _module_symbols(node.orelse, symbols)
            elif _is_truthy_literal(node.test):
                _module_symbols(node.body, symbols)
            else:
                taken = _module_symbols(node.body, dict(symbols))
                skipped = _module_symbols(node.orelse, dict(symbols))
                symbols.clear()
                symbols.update(_merge_symbols([taken, skipped]))
        elif isinstance(node, ast.Try):
            # The body may abort part-way, so a binding made there is not
            # guaranteed. Definite only where every path agrees.
            variants = [_module_symbols(node.body + node.orelse,
                                        dict(symbols))]
            for handler in node.handlers:
                variants.append(_module_symbols(handler.body, dict(symbols)))
            symbols.clear()
            symbols.update(_merge_symbols(variants))
            _module_symbols(node.finalbody, symbols)
        elif isinstance(node, ast.With):
            _module_symbols(node.body, symbols)
        elif isinstance(node, (ast.For, ast.While)):
            # A loop body runs zero or more times and `else` runs only when
            # the loop was not left by `break`, so neither is a certain
            # binding. Over an empty literal (`for _ in []`) the body
            # provably never runs and only `else` executes.
            if _loop_never_runs(node):
                _module_symbols(node.orelse, symbols)
            else:
                variants = [
                    _module_symbols(node.orelse, dict(symbols)),              # zero iterations
                    _module_symbols(node.body + node.orelse, dict(symbols)),  # ran, no break
                    _module_symbols(node.body, dict(symbols)),                # ran, break
                ]
                symbols.clear()
                symbols.update(_merge_symbols(variants))

    return symbols


def _loop_never_runs(node):
    """True for `for _ in []:` / `while False:` — a body that cannot run."""
    if isinstance(node, ast.While):
        return _is_falsy_literal(node.test)
    it = node.iter
    if isinstance(it, (ast.List, ast.Tuple, ast.Set)):
        return not it.elts
    if isinstance(it, ast.Dict):
        return not it.keys
    return isinstance(it, ast.Constant) and it.value in ('', b'')


# Top-level packages whose import marks a module as launch code.
_LAUNCH_PACKAGES = frozenset(('launch', 'launch_ros', 'launch_testing',
                              'launch_xml', 'launch_yaml'))
_LAUNCH_SOURCE_HINT = re.compile(
    r'^\s*(?:from|import)\s+launch(?:_ros|_testing|_xml|_yaml)?\b'
    r'|generate_launch_description', re.MULTILINE)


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
    """Raw-text fallback for files the parser rejects."""
    return bool(_LAUNCH_SOURCE_HINT.search(raw.decode('utf-8-sig', errors='replace')))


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
    if symbols.get('generate_test_description', _MISSING) != _MISSING:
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
    except OSError:
        return False


def validate_launch_file_syntax(filepath):
    """Check that a launch file is valid Python and has generate_launch_description."""
    issues = []
    entry = 'generate_launch_description'
    strict = filepath.endswith('.launch.py')
    try:
        with open(filepath, 'rb') as fh:
            raw = fh.read()
    except OSError:
        return issues  # File may have been removed during session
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
            issue = {
                'file': filepath,
                'severity': 'error',
                'message': f'Syntax error: {e}',
            }
            if isinstance(getattr(e, 'lineno', None), int):
                issue['line'] = e.lineno
            issues.append(issue)
        return issues
    try:
        symbols = _module_symbols(tree.body)
    except RecursionError:  # Python reads it; this walk of the branches is not that deep
        return [{'file': filepath, 'severity': 'skipped', 'message': 'nested too deeply for this check'}]
    state = symbols.get(entry, _MISSING)
    if state == _MISSING and _not_a_launch_description(filepath, tree, symbols):
        return issues
    if state == _ASYNC:
        issues.append({
            'file': filepath,
            'severity': 'error',
            'message': (f'{entry} resolves to a coroutine function — the '
                        f'launch loader calls it directly and would get a '
                        f'coroutine, not a LaunchDescription'),
        })
    elif state == _NON_CALLABLE:
        issues.append({
            'file': filepath,
            'severity': 'error',
            'message': (f'{entry} ends up bound to something that is not '
                        f'callable — the launch loader calls whatever the '
                        f'module exports under that name'),
        })
    elif state == _UNKNOWN:
        # Only some execution paths bind it. Not provably broken, so a
        # warning rather than an error: the hook must not fail a launch
        # file whose guard is always true in practice.
        issues.append({
            'file': filepath,
            'severity': 'warning',
            'message': (f'{entry} is only bound on some execution paths '
                        f'— the launch loader fails on any path that '
                        f'leaves it unset'),
        })
    elif state != _SYNC:
        issues.append({
            'file': filepath,
            'severity': 'error',
            'message': 'Missing generate_launch_description function',
        })
    return issues


def validate_package_xml(filepath):
    """Check that a package.xml uses format 3 and has required elements."""
    issues = []
    try:
        import xml.etree.ElementTree as ET
        tree = ET.parse(filepath)
        root = tree.getroot()
        # Elements by their local name: a manifest may declare a default namespace.
        tags = {child.tag.rsplit('}', 1)[-1] for child in root if isinstance(child.tag, str)}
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
        if 'name' not in tags:
            issues.append({
                'file': filepath,
                'severity': 'error',
                'message': 'package.xml missing <name> element',
            })
        if 'license' not in tags:
            issues.append({
                'file': filepath,
                'severity': 'warning',
                'message': 'package.xml missing <license> element',
            })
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


def _walk_yaml(node, keys, values):
    """Collect all mapping keys and string scalars from a parsed YAML tree.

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
                if isinstance(k, str):
                    keys.add(k)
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
        * pre-Galactic BT navigator parameter (default_bt_xml_filename)
      Advisories are suppressed when ROS_DISTRO orders below the rename
      boundary (the identifier is valid there) and annotated with a
      confirm-the-target-distro note when ROS_DISTRO is unset or unknown.

    It does NOT verify plugin exports, parameter types, BT XML contents,
    that the stack builds, or lifecycle behavior. Working with parsed keys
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
    except OSError:
        return issues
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

    keys = set()
    values = []
    for doc in docs:
        _walk_yaml(doc, keys, values)

    looks_like_nav2 = bool(keys & _NAV2_KEY_HINTS) or any(
        v.startswith('nav2_') for v in values)
    if not looks_like_nav2:
        return issues

    distro = os.environ.get('ROS_DISTRO')

    uses_legacy_recovery = ('recoveries_server' in keys or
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
    if 'default_bt_xml_filename' in keys and at_least_galactic is not False:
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
    '1' / 'true' / 'yes' (any case) -> default '.skill-runs.log' in the
        workspace root (the pre-1.2 behavior).
    any other value                 -> treated as a file path; relative
        paths resolve against the workspace root.
    """
    raw = os.environ.get('SKILL_RUNS_LOG', '').strip()
    if not raw:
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

    return os.getcwd()


# The changed-file set comes from Git (S5). Git output is read as bytes and
# decoded as the file system names files (os.fsdecode, PEP 383), so a name
# that is not UTF-8 is still found. A submodule or a repository inside the
# workspace (vcs import, a clone under src/) is listed by its own status,
# down to _REPO_DEPTH levels; outside every repository the files are walked.
# So are the files of a repository whose changes Git cannot list, or not in
# time. All of it ends at a deadline; what was not listed is said in a note.
_GIT_SECONDS = 6.0
_STOP_SECONDS = 9.0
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


class _Listing:
    """What one enumeration below *root* shares: its deadlines, the repositories met and the notes it leaves."""

    def __init__(self, root, deadline, notes, walk_deadline=None):
        self.root = root
        self.deadline = deadline
        self.walk_deadline = deadline if walk_deadline is None else walk_deadline  # once Git is done
        self.notes = notes
        self.repos = 0
        # Left for when Git is done: (repository, _LATE or _UNREAD), whose files are then walked, and the
        # ignored directories no time was left to look for repositories in.
        self.unlisted, self.unsearched = [], []
        self.tracked = set()  # the tracked files Git listed: they are checked before the new ones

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


def _git(args, cwd, listing):
    """git in *cwd*, its output as bytes, within what is left of the deadline (at most 10 s a call)."""
    left = listing.deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired(['git'] + args, 0)
    return subprocess.run(['git', '--no-optional-locks', '-C', cwd] + args, capture_output=True,
                          timeout=min(10.0, left))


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
    apply here.
    """
    listing.repos += 1
    if listing.repos > _MAX_REPOS:
        listing.note('changed files: more than %d repositories, the changes in %s were not listed'
                     % (_MAX_REPOS, _shown(cwd)))
        return None
    try:
        top = _git(['rev-parse', '--show-toplevel'], cwd, listing)
        status = _git(['status', '--porcelain', '-z', '--untracked-files=all', '--no-renames',
                       '--ignored=matching', '--ignore-submodules=none', '--', '.'], cwd,
                      listing) if top.returncode == 0 else None
    except subprocess.TimeoutExpired:
        return _LATE
    except (OSError, subprocess.SubprocessError):
        return _UNREAD
    if status is None or status.returncode != 0:
        return _UNREAD
    # Git ends the path with one newline (on Windows too); any other one belongs to the directory's name.
    root = os.fsdecode(top.stdout.removesuffix(b'\n'))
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
                    inner = _repositories_in(folder, listing)
        else:
            # Only a name that can be a directory is looked up on disk: Git ends an untracked one with a slash, and
            # a tracked one may be a submodule. Past the deadline a tracked name is taken for a file.
            untracked = record[:2] == b'??'
            cut = cut or not untracked and listing.expired()
            if (record.endswith(b'/') if untracked else not cut) and (
                    os.path.isdir(path) and os.path.lexists(os.path.join(path, '.git'))):
                # a submodule or a repository of its own, unless no file is checked there
                inner = [] if _should_skip(path, listing.root) else [path]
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
    changed ones come before the new ones. Of the files walked, those of the
    smallest repository are taken first. Several repositories that did not
    answer in time share one note (a slow disk makes all of them late), which
    names those not walked or not taken whole, and several that Git cannot
    read (a workspace another user owns) share one that names them.
    """
    take(sorted(listing.tracked))
    take(sorted(paths - listing.tracked))
    listing.deadline = listing.walk_deadline
    several = [why for _path, why in listing.unlisted].count(_UNREAD) > 1
    walked = []
    for path, why in chain(listing.unlisted, ((path, _LATE) for folder in listing.unsearched
                                              for path in _repositories_in(folder, listing))):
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


def _repositories_in(folder, listing):
    """The repositories below *folder* (an ignored directory), outside the directories no file is checked in."""
    found = []
    for root, dirs, files in os.walk(folder):
        if listing.expired():
            listing.note('time limit reached: repositories in %s were not all looked for' % _shown(folder))
            break
        if 'COLCON_IGNORE' in files or _should_skip(root, listing.root):
            dirs.clear()
            continue
        if '.git' in dirs or '.git' in files:
            found.append(root)
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in _SKIP_DIRS]
    return found


def _walk_files(folder, listing, repositories=None):
    """The files under *folder* the scan reaches; a repository met on the way is added to *repositories*."""
    found = []
    for root, dirs, files in os.walk(folder):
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


def _git_touched_paths(workspace, notes=None, deadline=None, walk_deadline=None, take=lambda files: ()):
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
    """
    listing = _Listing(workspace, deadline if deadline is not None else time.monotonic() + _GIT_SECONDS,
                       notes if notes is not None else [], walk_deadline)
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
            _walk_unlisted(paths, listing, take)
            return paths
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
    _walk_unlisted(paths, listing, take)
    return paths


def _validation_files(workspace, notes=None, deadline=None, walk_deadline=None, check=None):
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
    """
    workspace = os.path.realpath(workspace)
    marked = len(notes) if notes is not None else 0
    selected = ([], [], [])

    def take(paths):
        """Select from *paths* and check what is selected; return the files the time was over for."""
        named, left = ([], [], []), []
        for path in paths:
            name = os.path.basename(path)
            kind = (0 if name.endswith(('.launch.py', '_launch.py')) else 1 if name == 'package.xml'
                    else 2 if name.endswith(('.yaml', '.yml')) else None)
            # Preserve the scan's directory/depth exclusions for direct Git paths.
            if kind is not None and not _should_skip(os.path.dirname(path), workspace):
                named[kind].append(path)  # the file system is not asked yet: a scan may list every file
        for kind, files in enumerate(named):
            for path in files:
                # A deleted file, directory, FIFO, or escaping link is not a candidate.
                if not left and not (os.path.isfile(path) and Path(os.path.realpath(path)).is_relative_to(workspace)):
                    continue
                selected[kind].append(path)
                if check is not None and not check(kind, path):
                    left.append(path)
        return left

    if notes is None and deadline is None:
        touched = _git_touched_paths(workspace)
        take(sorted(touched or ()))
    else:
        touched = _git_touched_paths(workspace, notes, deadline, walk_deadline, take)
    if touched is None:
        candidates, ended = [], False
        walk_deadline = deadline if walk_deadline is None else walk_deadline
        for root, dirs, files in os.walk(workspace):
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


def _manifest_in_scope(path, notes):
    """Whether an automatic run checks this package.xml (hook_contract.ros_manifest_shape).

    A package.xml of another kind (PEAR, PECL) is left alone. One whose kind
    the file does not tell is checked when something else marks a ROS
    package there, and otherwise named in *notes* as not checked.
    """
    contract = _contract()
    shape = contract.ros_manifest_shape(path) if contract is not None else True
    if shape is True or (shape is None and _ros_evidence(path)):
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
        return '1.10.0', lambda deadline: None
    finally:
        sys.path.pop(0)


def main():
    warnings.filterwarnings('ignore', category=SyntaxWarning)  # what Python says about the files under check
    start = time.monotonic()
    deadline = start + _STOP_SECONDS
    contract, release = _report_versions()
    workspace = _resolve_workspace()
    all_issues = []
    # Distinguish "no findings" from "check never ran": the key is always
    # present so consumers get a stable schema, and the PyYAML entry is
    # only added when there was actually YAML in scope to check.
    checks_skipped = []
    scope_root = None if _workspace_is_explicit() else os.path.realpath(workspace)
    checked, unchecked = [0, 0, 0], 0

    def check(kind, path):
        """Check one launch file (0), package.xml (1) or YAML file (2); False when the time is over."""
        nonlocal unchecked
        if time.monotonic() >= deadline:
            unchecked += 1
            return False
        if scope_root is not None and (kind == 0 and not _launch_file_in_scope(path, scope_root)
                                       or kind == 1 and not _manifest_in_scope(path, checks_skipped)):
            return True
        checked[kind] += 1
        for issue in (validate_launch_file_syntax, validate_package_xml, validate_nav2_yaml)[kind](path):
            if issue['severity'] == 'skipped':
                step = 'launch' if kind == 0 else 'nav2_yaml'
                checks_skipped.append(f"{step}: {_shown(issue['file'])}: {_text(issue['message'])}")
            else:
                all_issues.append(issue)
        return True

    notes = []
    yaml_files = _validation_files(
        workspace, notes, min(start + _GIT_SECONDS, deadline), deadline - _CHECK_SECONDS, check)[2]
    checks_skipped = notes + checks_skipped
    if yaml_files and not _HAVE_YAML:
        checks_skipped.append('nav2_yaml: PyYAML is not installed')
    if unchecked:
        # Not all of them need have changed when a note says that Git did not tell every change.
        files = 'files' if notes else 'changed files'
        checks_skipped.append(f'time limit reached: {unchecked} {files} were not checked')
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
    if log_path is not None:
        try:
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
            with open(log_path, 'a', encoding='utf-8') as lf:
                lf.write(json.dumps(log_entry) + '\n')
        except OSError:
            pass  # logging is best-effort; never fail the hook over it

    print(json.dumps(result, indent=2))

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


if __name__ == '__main__':
    main()
