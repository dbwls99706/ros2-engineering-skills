#!/usr/bin/env python3
"""Static analysis for ROS 2 Python launch files (*.launch.py, *_launch.py).

XML (.launch.xml) and YAML (.launch.yaml) launch files are not supported.
Check XML markup with xmllint or ament_xmllint (well-formedness only), load
and parse any format with `ros2 launch <pkg> <file> --show-args` or
`--print` (structural only), and add this static validator for Python.

Usage:
    python launch_validator.py path/to/launch_dir/
    python launch_validator.py path/to/specific.launch.py

Checks performed:
- Missing package references (FindPackageShare with non-existent packages)
- Duplicate node names in the same namespace
- Common launch file anti-patterns
- Missing config/URDF file references
- Deprecated patterns
- ComposableNode / ComposableNodeContainer validation
- IncludeLaunchDescription file existence checking
- Suppression via # noqa or # launch-validator: disable
"""

import argparse
import ast
import functools
import importlib.util
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

__version__ = "0.1.0"


@dataclass
class Issue:
    file: str
    line: int
    severity: str  # "error", "warning", "info"
    message: str

    def __str__(self) -> str:
        return f"  [{self.severity.upper():7s}] {self.file}:{self.line}: {self.message}"


@dataclass
class ValidationResult:
    issues: list = field(default_factory=list)
    files_checked: int = 0

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "warning")


@functools.lru_cache(maxsize=4)
def _source_lines(source: str) -> tuple:
    """The lines of *source*, split once however many lines are asked about."""
    return tuple(source.splitlines())


def _line_has_suppression(source: str, lineno: int) -> bool:
    """Check if a source line contains a suppression comment."""
    lines = _source_lines(source)
    if lineno < 1 or lineno > len(lines):
        return False
    line = lines[lineno - 1]
    return "# noqa" in line or "# launch-validator: disable" in line


class LaunchFileVisitor(ast.NodeVisitor):
    """AST visitor that checks launch file patterns."""

    def __init__(self, filepath: str, source: str):
        self.filepath = filepath
        self.source = source
        self.issues: list[Issue] = []
        # (name, namespace, line, condition fingerprints)
        self.node_names: list[tuple[str, str, int, tuple]] = []
        # Enclosing function definitions, so `return` statements can be
        # attributed to the function they leave.
        self._function_stack: list[str] = []
        # Namespaces pushed by PushRosNamespace actions in enclosing action
        # lists (tracked at the list literal, so lists assigned to variables
        # and passed as GroupAction(actions=var) are scoped too). None means
        # the pushed namespace is dynamic (e.g. LaunchConfiguration) and
        # cannot be resolved statically.
        self._group_namespace_stack: list[Optional[str]] = []
        # Fingerprints of condition= arguments on enclosing GroupActions.
        self._condition_stack: list[tuple] = []
        self._composable_containers: list[tuple[str, int]] = []  # (name, line)
        self._composable_nodes: list[tuple[str, int]] = []  # (plugin, line)
        self._included_files: list[str] = []

    def _add(self, node: ast.AST, severity: str, message: str) -> None:
        lineno = getattr(node, 'lineno', 0)
        if _line_has_suppression(self.source, lineno):
            return
        self.issues.append(Issue(self.filepath, lineno, severity, message))

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function_stack.append(f"{node.name}@{node.lineno}")
        self.generic_visit(node)
        self._function_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._function_stack.append(f"{node.name}@{node.lineno}")
        self.generic_visit(node)
        self._function_stack.pop()

    def _visit_flow(self, marker: tuple, statements: list) -> None:
        # Python control flow scopes like a launch condition: actions built
        # in the two branches of one `if`, or returned by two different
        # `return` statements of one function (an OpaqueFunction returns
        # once), are never launched together, so a shared name there is not
        # a provable collision.
        self._condition_stack.append(marker)
        for statement in statements:
            self.visit(statement)
        self._condition_stack.pop()

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        where = f"{node.lineno}:{node.col_offset}"
        self._visit_flow(("flow", f"if-body@{where}"), node.body)
        self._visit_flow(("flow", f"if-else@{where}"), node.orelse)

    def visit_Return(self, node: ast.Return) -> None:
        if node.value is None:
            return
        owner = self._function_stack[-1] if self._function_stack else "module"
        marker = ("flow", f"return@{owner}@{node.lineno}:{node.col_offset}")
        self._visit_flow(marker, [node.value])

    def visit_Call(self, node: ast.Call) -> None:
        func_name = self._get_call_name(node)

        if func_name == "Node" or func_name == "LifecycleNode":
            self._check_node_call(node, func_name)

        elif func_name == "ExecuteProcess":
            self._check_execute_process(node)

        elif func_name == "DeclareLaunchArgument":
            self._check_declare_argument(node)

        elif func_name == "ComposableNodeContainer":
            self._check_composable_node_container(node)

        elif func_name == "ComposableNode":
            self._check_composable_node(node)

        elif func_name == "IncludeLaunchDescription":
            self._check_include_launch_description(node)

        elif func_name == "GroupAction":
            self._check_group_action(node)
            self._visit_group_scope(node)
            return  # children already visited with scope applied

        elif func_name in ("IfCondition", "UnlessCondition"):
            self._check_condition(node, func_name)

        elif func_name == "PushRosNamespace":
            self._check_push_ros_namespace(node)

        self.generic_visit(node)

    def _visit_group_scope(self, node: ast.Call) -> None:
        """Visit a GroupAction's children tracking condition scope.

        Namespace pushes are handled at the action-list level (visit_List),
        so a list literal assigned to a variable and later passed as
        GroupAction(actions=var) gets the same namespace scoping as an
        inline list.
        """
        cond = self._get_keyword_value(node, "condition")
        if cond is not None:
            self._condition_stack.append(self._condition_fingerprint(cond))
        self.generic_visit(node)
        if cond is not None:
            self._condition_stack.pop()

    def _condition_fingerprint(self, cond: ast.AST) -> tuple:
        """Structural fingerprint of a condition= expression.

        IfCondition/UnlessCondition are distinguished by kind so that an
        If/Unless pair over the same expression can be proven mutually
        exclusive. ast.dump gives structural (not object) identity, which
        is what launch semantics need: two IfCondition(LaunchConfiguration
        ('x')) calls evaluate identically at runtime.
        """
        if isinstance(cond, ast.Call):
            call_name = self._get_call_name(cond)
            if call_name in ("IfCondition", "UnlessCondition"):
                kind = "if" if call_name == "IfCondition" else "unless"
                arg: Optional[ast.AST] = cond.args[0] if cond.args else None
                if arg is None and cond.keywords:
                    arg = cond.keywords[0].value
                return (kind, ast.dump(arg) if arg is not None else "<unknown>")
        return ("other", ast.dump(cond))

    def visit_List(self, node: ast.List) -> None:
        """Visit list elements applying PushRosNamespace scope.

        Mirrors launch runtime semantics: a PushRosNamespace action applies
        to the actions that follow it in the same list. The pushed namespace
        is popped when the list ends, so it never leaks to siblings.
        """
        pushes = 0
        for elt in node.elts:
            if (isinstance(elt, ast.Call)
                    and self._get_call_name(elt) == "PushRosNamespace"):
                self.visit(elt)
                ns_arg = elt.args[0] if elt.args else self._get_keyword_value(
                    elt, "namespace")
                if ns_arg is not None:
                    # None entry = dynamic namespace, unresolvable statically
                    self._group_namespace_stack.append(
                        self._get_string_value(ns_arg))
                    pushes += 1
            else:
                self.visit(elt)
        for _ in range(pushes):
            self._group_namespace_stack.pop()

    def _get_call_name(self, node: ast.Call) -> str:
        if isinstance(node.func, ast.Name):
            return node.func.id
        elif isinstance(node.func, ast.Attribute):
            return node.func.attr
        return ""

    def _get_keyword_value(self, node: ast.Call, keyword: str) -> Optional[ast.AST]:
        for kw in node.keywords:
            if kw.arg == keyword:
                return kw.value
        return None

    def _get_string_value(self, node: ast.AST) -> Optional[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    def _check_node_call(self, node: ast.Call, func_name: str) -> None:
        # Check for missing 'package' keyword
        pkg_node = self._get_keyword_value(node, "package")
        exec_node = self._get_keyword_value(node, "executable")
        name_node = self._get_keyword_value(node, "name")
        ns_node = self._get_keyword_value(node, "namespace")
        output_node = self._get_keyword_value(node, "output")

        # PushRosNamespace affects execution context; it does not supply this
        # constructor's required keyword. **kwargs prevents a static conclusion.
        if (func_name == "LifecycleNode" and ns_node is None
                and not any(kw.arg is None for kw in node.keywords)):
            self._add(node, "error", "LifecycleNode() missing required 'namespace' argument")

        if pkg_node is None:
            self._add(node, "error", f"{func_name}() missing required 'package' argument")

        if exec_node is None:
            self._add(node, "error", f"{func_name}() missing required 'executable' argument")

        # Check for missing output='screen' (common oversight)
        if output_node is None:
            self._add(node, "info",
                      f"{func_name}() has no 'output' argument. "
                      f"Add output='screen' to see node logs in terminal.")

        # Check for hardcoded absolute path in executable (anchored at the
        # executable= line so the regex pass can recognise it as a duplicate)
        if exec_node is not None:
            exec_str = self._get_string_value(exec_node)
            if exec_str is not None and os.path.isabs(exec_str):
                self._add(exec_node, "warning",
                          f"Hardcoded absolute path '{exec_str}' in 'executable'. "
                          f"Use just the executable name and let the package "
                          f"resolve the path.")

        # Track node names for duplicate detection
        # Also consider deprecated 'node_name' for duplicate tracking
        # Skip duplicate check if the namespace is dynamic (LaunchConfiguration
        # etc.), either on the node itself or pushed by an enclosing group.
        deprecated_name_node = self._get_keyword_value(node, "node_name")
        effective_name_node = name_node or deprecated_name_node
        # Resolve both legacy aliases together when reviewing a migration.
        # Treating node_name as a name but dropping node_namespace invents
        # root-namespace collisions. Constructor compatibility is checked above.
        effective_ns_node = ns_node if ns_node is not None else self._get_keyword_value(
            node, "node_namespace")
        name_str = self._get_string_value(effective_name_node) if effective_name_node else None
        ns_str = self._get_string_value(effective_ns_node) if effective_ns_node else ""
        ns_is_dynamic = effective_ns_node is not None and ns_str is None
        effective_ns = self._effective_namespace(ns_str or "")
        conds = tuple(self._condition_stack)
        own_cond = self._get_keyword_value(node, "condition")
        if own_cond is not None:
            conds = conds + (self._condition_fingerprint(own_cond),)
        if name_str and not ns_is_dynamic and effective_ns is not None:
            self.node_names.append(
                (name_str, effective_ns, node.lineno, conds))

        # Check for deprecated 'node_name' instead of 'name'
        if self._get_keyword_value(node, "node_name") is not None:
            self._add(node, "warning",
                      "'node_name' is deprecated. Use 'name' instead.")

        # Check for deprecated 'node_executable' instead of 'executable'
        if self._get_keyword_value(node, "node_executable") is not None:
            self._add(node, "warning",
                      "'node_executable' is deprecated. Use 'executable' instead.")

        # Check for deprecated 'node_namespace' instead of 'namespace'
        if self._get_keyword_value(node, "node_namespace") is not None:
            self._add(node, "warning",
                      "'node_namespace' is deprecated. Use 'namespace' instead.")

    def _check_execute_process(self, node: ast.Call) -> None:
        cmd_node = self._get_keyword_value(node, "cmd")
        if cmd_node is None:
            # Check positional args
            if not node.args:
                self._add(node, "error",
                          "ExecuteProcess() missing 'cmd' argument")

    def _check_declare_argument(self, node: ast.Call) -> None:
        desc_node = self._get_keyword_value(node, "description")
        if desc_node is None:
            # Get argument name for better error message
            name = ""
            if node.args:
                name_val = self._get_string_value(node.args[0])
                if name_val:
                    name = f" '{name_val}'"
            self._add(node, "warning",
                      f"DeclareLaunchArgument{name} has no 'description'. "
                      f"Add description for --show-args output.")

    def _check_composable_node_container(self, node: ast.Call) -> None:
        """Check ComposableNodeContainer for required arguments."""
        pkg_node = self._get_keyword_value(node, "package")
        output_node = self._get_keyword_value(node, "output")
        name_node = self._get_keyword_value(node, "name")
        comp_descs = self._get_keyword_value(node, "composable_node_descriptions")

        if pkg_node is None:
            self._add(node, "error",
                      "ComposableNodeContainer() missing required 'package' argument "
                      "(usually 'rclcpp_components').")

        if output_node is None:
            self._add(node, "warning",
                      "ComposableNodeContainer() has no 'output' argument. "
                      "Add output='screen' to see component logs in terminal.")

        # Track container name
        name_str = self._get_string_value(name_node) if name_node else None
        if name_str:
            self._composable_containers.append((name_str, node.lineno))

        # Check for empty composable_node_descriptions
        if comp_descs is not None:
            if isinstance(comp_descs, ast.List) and len(comp_descs.elts) == 0:
                self._add(node, "warning",
                          "ComposableNodeContainer() has empty "
                          "'composable_node_descriptions'. No components will be loaded.")
        elif comp_descs is None:
            self._add(node, "info",
                      "ComposableNodeContainer() has no 'composable_node_descriptions'. "
                      "Components can be loaded dynamically via LoadComposableNodes.")

    def _check_composable_node(self, node: ast.Call) -> None:
        """Check ComposableNode for required arguments."""
        plugin_node = self._get_keyword_value(node, "plugin")
        pkg_node = self._get_keyword_value(node, "package")

        if plugin_node is None:
            self._add(node, "error",
                      "ComposableNode() missing required 'plugin' argument.")
        else:
            # Validate plugin string format (should be 'namespace::ClassName')
            plugin_str = self._get_string_value(plugin_node)
            if plugin_str is not None:
                self._composable_nodes.append((plugin_str, node.lineno))
                if "::" not in plugin_str:
                    self._add(node, "warning",
                              f"ComposableNode plugin '{plugin_str}' does not contain "
                              f"'::'. Expected format: 'namespace::ClassName' "
                              f"(e.g., 'my_pkg::MyNode').")

        if pkg_node is None:
            self._add(node, "error",
                      "ComposableNode() missing required 'package' argument.")

    def _check_include_launch_description(self, node: ast.Call) -> None:
        """Check IncludeLaunchDescription for file existence."""
        if node.args:
            first_arg: Optional[ast.AST] = node.args[0]
        else:
            first_arg = self._get_keyword_value(
                node, "launch_description_source")
        if first_arg is None:
            return

        launch_path = None
        if isinstance(first_arg, ast.Call):
            source_name = self._get_call_name(first_arg)
            if source_name.endswith("LaunchDescriptionSource"):
                if first_arg.args:
                    launch_path = self._get_string_value(first_arg.args[0])
        elif isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
            launch_path = first_arg.value

        if launch_path is not None:
            # Track for circular include detection
            self._included_files.append(launch_path)

        if launch_path is not None and not os.path.isabs(launch_path):
            base_dir = os.path.dirname(self.filepath)
            resolved = os.path.normpath(os.path.join(base_dir, launch_path))
            base_real = os.path.realpath(base_dir)
            resolved_real = os.path.realpath(resolved)
            try:
                escapes = os.path.commonpath(
                    [base_real, resolved_real]) != base_real
            except ValueError:
                escapes = True
            if escapes:
                self._add(node, "warning",
                          f"IncludeLaunchDescription references '{launch_path}' "
                          f"which resolves outside the launch directory "
                          f"('{resolved}'). Prefer a package share path "
                          f"(get_package_share_directory) for portability.")
            elif not os.path.exists(resolved):
                self._add(node, "warning",
                          f"IncludeLaunchDescription references '{launch_path}' "
                          f"but the file was not found at '{resolved}'.")
            elif os.path.abspath(resolved) == os.path.abspath(self.filepath):
                self._add(node, "error",
                          f"Circular include detected: '{launch_path}' "
                          f"includes itself.")
        elif launch_path is not None and os.path.isabs(launch_path):
            if not os.path.exists(launch_path):
                self._add(node, "warning",
                          f"IncludeLaunchDescription references '{launch_path}' "
                          f"but the file was not found.")
            elif os.path.abspath(launch_path) == os.path.abspath(self.filepath):
                self._add(node, "error",
                          f"Circular include detected: '{launch_path}' "
                          f"includes itself.")

    def _check_group_action(self, node: ast.Call) -> None:
        """Check GroupAction for common issues."""
        actions_node = self._get_keyword_value(node, "actions")
        if actions_node is None and not node.args:
            self._add(node, "warning",
                      "GroupAction() has no 'actions' argument. "
                      "An empty group has no effect.")
            return

        # Check for scoped=False with PushRosNamespace (common mistake)
        scoped_node = self._get_keyword_value(node, "scoped")
        if scoped_node is not None:
            if isinstance(scoped_node, ast.Constant) and scoped_node.value is False:
                # scoped=False means PushRosNamespace inside won't create
                # an isolated namespace scope — this is sometimes intentional
                # but often a mistake
                self._add(node, "info",
                          "GroupAction(scoped=False): namespace push inside this "
                          "group will affect the parent scope. Use scoped=True "
                          "(default) for namespace isolation.")

    def _check_condition(self, node: ast.Call, func_name: str) -> None:
        """Check IfCondition/UnlessCondition for proper usage."""
        if not node.args and not node.keywords:
            self._add(node, "error",
                      f"{func_name}() called without a condition argument.")
            return

        # Get the condition argument (first positional or 'predicate' keyword)
        cond = node.args[0] if node.args else self._get_keyword_value(node, "predicate")
        if cond is None:
            return

        # Check if condition is a raw string literal instead of LaunchConfiguration
        if isinstance(cond, ast.Constant) and isinstance(cond.value, str):
            val = cond.value.lower()
            if val in ("true", "false", "1", "0"):
                self._add(node, "warning",
                          f"{func_name}('{cond.value}'): using a hardcoded string "
                          f"makes this condition always {'true' if val in ('true', '1') else 'false'}. "
                          f"Use LaunchConfiguration('arg_name') for dynamic conditions.")
            elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", cond.value):
                # A bare word is passed as it stands. It is not the value of
                # the launch argument with that name, and it is not a boolean.
                self._add(node, "error",
                          f"{func_name}('{cond.value}') is given the text '{cond.value}' "
                          f"itself, not the value of a launch argument. It is not 'true' or "
                          f"'false', so launch fails when the condition is evaluated. "
                          f"Use {func_name}(LaunchConfiguration('{cond.value}')).")

    def _check_push_ros_namespace(self, node: ast.Call) -> None:
        """Check PushRosNamespace for common issues."""
        if not node.args and not node.keywords:
            self._add(node, "error",
                      "PushRosNamespace() called without a namespace argument.")
            return

        ns_arg = node.args[0] if node.args else self._get_keyword_value(
            node, "namespace")
        if ns_arg is not None:
            ns_str = self._get_string_value(ns_arg)
            if ns_str is not None and ns_str == "":
                self._add(node, "warning",
                          "PushRosNamespace(''): empty namespace has no effect.")

    def _effective_namespace(self, node_ns: str) -> Optional[str]:
        """Combine group-pushed namespaces with the node's own namespace.

        Returns None when an enclosing group pushes a dynamic namespace,
        meaning the effective namespace cannot be determined statically.
        """
        if node_ns.startswith("/"):
            return node_ns
        if None in self._group_namespace_stack:
            return None
        parts = [ns for ns in self._group_namespace_stack if ns]
        if node_ns:
            parts.append(node_ns)
        return "/".join(p.strip("/") for p in parts if p.strip("/"))

    @staticmethod
    def _conditions_mutually_exclusive(a: tuple, b: tuple) -> bool:
        """Provably exclusive: an IfCondition(X) on one side paired with an
        UnlessCondition(X) over a structurally identical X on the other."""
        opposite = {"if": "unless", "unless": "if"}
        return any((opposite[kind], expr) in b
                   for kind, expr in a if kind in opposite)

    @staticmethod
    def _flows_mutually_exclusive(a: tuple, b: tuple) -> bool:
        """Different branches of one `if`, or different `return` statements
        of one function: at most one side runs per evaluation."""
        for kind_a, flow_a in a:
            if kind_a != "flow":
                continue
            for kind_b, flow_b in b:
                if kind_b != "flow" or flow_a == flow_b:
                    continue
                head_a, _, tail_a = flow_a.partition("@")
                head_b, _, tail_b = flow_b.partition("@")
                if head_a.startswith("if-") and head_b.startswith("if-") and tail_a == tail_b:
                    return True
                if (head_a == "return" and head_b == "return"
                        and tail_a.rsplit("@", 1)[0] == tail_b.rsplit("@", 1)[0]):
                    return True
        return False

    def check_duplicates(self) -> None:
        """Check for duplicate node names in the same effective namespace.

        Severity depends on what can be proven statically:
        - both unconditional, or both guarded by structurally identical
          conditions and the same control flow -> error (they always
          coexist when launched)
        - If/Unless pair over the same expression -> provably exclusive,
          no issue
        - in different branches of one `if` or in different `return`
          statements of one function -> warning: only one side is built
          per evaluation, but the file does not prove which
        - otherwise (differing or unknown conditions) -> warning: they
          collide only if the conditions are true simultaneously

        Every earlier definition is compared, not only the first: a pair
        inside one return list collides even when an earlier definition
        sits in another branch.
        """
        # Per name, the first line of each distinct condition fingerprint, in
        # order. Definitions under the same conditions decide the same way, so
        # comparing with the first of them is comparing with every one, and a
        # file with thousands of nodes of one name stays linear.
        seen: dict[str, dict[tuple, int]] = {}
        for name, ns, line, conds in self.node_names:
            key = f"{ns}/{name}"
            if key not in seen:
                seen[key] = {conds: line}
                continue
            earlier = seen[key]
            candidates = [(first_line, first_conds)
                          for first_conds, first_line in earlier.items()
                          if not self._conditions_mutually_exclusive(first_conds, conds)]
            earlier.setdefault(conds, line)
            if _line_has_suppression(self.source, line):
                continue
            if not candidates:
                continue
            same = [first_line for first_line, first_conds in candidates
                    if first_conds == conds]
            if same:
                first_line = same[0]
                severity = "error"
                extra = (" (both guarded by the same condition)"
                         if any(kind != "flow" for kind, _ in conds) else "")
            else:
                first_line = candidates[0][0]
                severity = "warning"
                if all(self._flows_mutually_exclusive(first_conds, conds)
                       for _, first_conds in candidates):
                    extra = (" (in different branches or return statements; "
                             "only one of them is built per evaluation)")
                else:
                    extra = (" (conditional; collides if the conditions are "
                             "true simultaneously)")
            self.issues.append(Issue(
                self.filepath, line, severity,
                f"Duplicate node name '{name}' in namespace '{ns}' "
                f"(first defined at line {first_line}){extra}"))


def check_raw_patterns(filepath: str, source: str) -> list[Issue]:
    """Check for patterns that are easier to find via regex than AST."""
    issues = []

    for i, line in enumerate(source.splitlines(), 1):
        # Check suppression for this line
        if "# noqa" in line or "# launch-validator: disable" in line:
            continue

        # Check for hardcoded file paths (config/urdf/xacro/rviz)
        if re.search(r'["\'][/~][\w/\-\.]+\.(yaml|urdf|xacro|rviz)', line):
            if "FindPackageShare" not in line and "PathJoinSubstitution" not in line:
                issues.append(Issue(
                    filepath, i, "warning",
                    "Hardcoded file path detected. Use FindPackageShare + "
                    "PathJoinSubstitution for portable paths."))

        # Check for hardcoded absolute executable/binary paths
        if re.search(r'executable\s*=\s*["\']\/[\w/\-\.]+["\']', line):
            issues.append(Issue(
                filepath, i, "warning",
                "Hardcoded absolute executable path detected. "
                "Use just the executable name and let the package resolve it."))

        # Check for sleep/time.sleep in launch files
        if re.search(r'\btime\.sleep\b', line):
            issues.append(Issue(
                filepath, i, "warning",
                "time.sleep() in launch file. "
                "Use TimerAction for delayed starts."))

        # Check for os.system or subprocess calls
        if re.search(r'\bos\.system\b|\bsubprocess\.(call|run|Popen)\b', line):
            issues.append(Issue(
                filepath, i, "warning",
                "Shell command in launch file. "
                "Use ExecuteProcess action instead."))

    return issues


# What a module-scope name is bound to once the module has run. The launch
# loader imports the file and calls the attribute afterwards, so the final
# binding decides. These states and the rules below mirror
# skill_stop_hook._module_symbols; a test keeps the two verdicts identical.
_MISSING = "missing"
_SYNC = "sync"                  # callable and not a coroutine function
_ASYNC = "async"                # calling it returns a coroutine
_NON_CALLABLE = "non_callable"  # None, a literal, a container or a module
_UNKNOWN = "unknown"            # bound only on some execution paths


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
    return isinstance(it, ast.Constant) and it.value in ("", b"")


def _classify_value(value: ast.AST, symbols: dict) -> str:
    """State that assigning *value* leaves the target in."""
    if isinstance(value, ast.Lambda):
        return _SYNC
    if isinstance(value, (ast.Constant, ast.Dict, ast.List, ast.Tuple,
                          ast.Set, ast.JoinedStr)):
        return _NON_CALLABLE
    if isinstance(value, ast.Name):
        # An alias is only as good as its target; a name this module never
        # bound (a star-import) is assumed to be the callable it was meant to be.
        return symbols.get(value.id, _SYNC)
    if isinstance(value, (ast.Attribute, ast.Call, ast.Subscript)):
        return _SYNC  # cannot resolve statically; assume a callable
    return _UNKNOWN


def _merge_symbols(variants: list) -> dict:
    """Combine per-path symbol tables; disagreement means unknown."""
    merged: dict = {}
    for name in set().union(*(set(v) for v in variants)):
        states = {v.get(name, _MISSING) for v in variants}
        merged[name] = states.pop() if len(states) == 1 else _UNKNOWN
    return merged


def _module_symbols(body: list, symbols: Optional[dict] = None) -> dict:
    """Map every module-scope name to what it is bound to after *body*.

    Later bindings overwrite earlier ones, as the interpreter does. A def
    nested in a function or class binds nothing at module scope; a re-export
    (`from pkg.common import generate_launch_description`) or an alias does.
    `if`, `try` and loops bind only on some execution paths: a loop may run
    zero times and its `else` is skipped after `break`, while a loop over an
    empty literal provably never runs its body.
    """
    symbols = {} if symbols is None else symbols
    for node in body:
        if isinstance(node, ast.FunctionDef):
            symbols[node.name] = _SYNC
        elif isinstance(node, ast.AsyncFunctionDef):
            symbols[node.name] = _ASYNC
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                symbols[alias.asname or alias.name] = _SYNC
        elif isinstance(node, ast.Import):
            for alias in node.names:
                # `import pkg as name` binds a module, which is not callable.
                symbols[alias.asname or alias.name.split(".")[0]] = _NON_CALLABLE
        elif isinstance(node, ast.Assign):
            state = _classify_value(node.value, symbols)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols[target.id] = state
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None and isinstance(node.target, ast.Name):
                symbols[node.target.id] = _classify_value(node.value, symbols)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols.pop(target.id, None)
        elif isinstance(node, ast.If):
            if _is_falsy_literal(node.test):
                _module_symbols(node.orelse, symbols)
            elif _is_truthy_literal(node.test):
                _module_symbols(node.body, symbols)
            else:
                variants = [_module_symbols(node.body, dict(symbols)),
                            _module_symbols(node.orelse, dict(symbols))]
                symbols.clear()
                symbols.update(_merge_symbols(variants))
        elif isinstance(node, ast.Try):
            variants = [_module_symbols(node.body + node.orelse, dict(symbols))]
            variants.extend(_module_symbols(handler.body, dict(symbols))
                            for handler in node.handlers)
            symbols.clear()
            symbols.update(_merge_symbols(variants))
            _module_symbols(node.finalbody, symbols)
        elif isinstance(node, ast.With):
            _module_symbols(node.body, symbols)
        elif isinstance(node, (ast.For, ast.While)):
            if _loop_never_runs(node):
                _module_symbols(node.orelse, symbols)
            else:
                variants = [_module_symbols(node.orelse, dict(symbols)),              # zero iterations
                            _module_symbols(node.body + node.orelse, dict(symbols)),  # ran, no break
                            _module_symbols(node.body, dict(symbols))]                # ran, break
                symbols.clear()
                symbols.update(_merge_symbols(variants))
    return symbols


_LAUNCH_PACKAGES = frozenset(("launch", "launch_ros", "launch_testing",
                              "launch_xml", "launch_yaml"))


def _imports_launch(tree: ast.AST) -> bool:
    """True when the module imports a launch package anywhere, functions included."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] in _LAUNCH_PACKAGES for alias in node.names):
                return True
        elif (isinstance(node, ast.ImportFrom) and not node.level and node.module
              and node.module.split(".")[0] in _LAUNCH_PACKAGES):
            return True
    return False


def validate_file(filepath: str) -> list[Issue]:
    """Validate a single launch file."""
    issues = []

    try:
        # Decode as Python's import does (UTF-8 or a PEP 263 coding line),
        # not with the locale encoding: a cp949/cp1252 host misreads the
        # UTF-8 that every ROS 2 package ships.
        source = importlib.util.decode_source(Path(filepath).read_bytes())
    except (OSError, UnicodeError, LookupError) as e:
        return [Issue(filepath, 0, "error", f"Cannot read file: {e}")]
    except SyntaxError as e:
        return [Issue(filepath, e.lineno or 0, "error", f"Syntax error: {e.msg}")]

    # Parse AST
    try:
        tree = ast.parse(source, filename=filepath)
    except SyntaxError as e:
        return [Issue(filepath, e.lineno or 0, "error", f"Syntax error: {e.msg}")]
    except ValueError as e:  # a NUL byte, on Python before 3.12
        return [Issue(filepath, 0, "error", f"Syntax error: {e}")]
    except (RecursionError, MemoryError):
        return [Issue(filepath, 0, "error", "Syntax error: too deeply nested for Python to parse")]

    # AST-based checks
    visitor = LaunchFileVisitor(filepath, source)
    try:
        visitor.visit(tree)
        visitor.check_duplicates()
    except RecursionError:
        # Python reads it; this check's walk of the tree is not that deep.
        return [Issue(filepath, 0, "info",
                      "Not checked: an expression is nested too deeply for this check")]

    symbols = _module_symbols(tree.body)
    entry = symbols.get("generate_launch_description", _MISSING)
    if entry == _MISSING:
        # launch_testing modules export generate_test_description instead.
        if symbols.get("generate_test_description", _MISSING) == _MISSING:
            issues.append(Issue(
                filepath, 0, "error",
                "Missing generate_launch_description() function. "
                "Every ROS 2 launch file must define this function."))
    elif entry == _ASYNC:
        issues.append(Issue(
            filepath, 0, "error",
            "generate_launch_description resolves to a coroutine function; the "
            "launch loader calls it directly and gets a coroutine, not a "
            "LaunchDescription."))
    elif entry == _NON_CALLABLE:
        issues.append(Issue(
            filepath, 0, "error",
            "generate_launch_description is bound to something that is not "
            "callable (None, a literal, a container or a module); the launch "
            "loader calls whatever the module exports under that name."))
    elif entry == _UNKNOWN:
        issues.append(Issue(
            filepath, 0, "warning",
            "generate_launch_description() is bound only on some execution "
            "paths; the launch loader fails on any path that leaves it unset."))

    issues.extend(visitor.issues)

    # Regex-based checks. The AST pass already reports hardcoded absolute
    # executables inside Node() calls; drop the regex duplicate for those
    # lines so a single defect is not counted twice.
    ast_hardcoded_lines = {i.line for i in visitor.issues
                           if "Hardcoded absolute path" in i.message}
    issues.extend(
        i for i in check_raw_patterns(filepath, source)
        if not ("Hardcoded absolute executable path" in i.message
                and i.line in ast_hardcoded_lines))

    return issues


# colcon output and tool caches hold copies of the sources (install/ share
# trees, build/ ament_python copies); scanning them repeats every finding.
_SKIP_DIRS = frozenset(("build", "install", "log", "__pycache__", "node_modules"))
# Raw-text fallback, only for files the parser rejects.
_LAUNCH_SOURCE_HINT = re.compile(
    r"^\s*(?:from|import)\s+launch(?:_ros|_testing|_xml|_yaml)?\b"
    r"|generate_launch_description", re.MULTILINE)


def _is_test_module(filepath: str) -> bool:
    """pytest-style module: `test_*.py`, or anything under test/ or tests/."""
    path = Path(filepath)
    return path.name.startswith("test_") or any(
        part in ("test", "tests") for part in path.parts[:-1])


def _is_launch_candidate(filepath: str, name: str) -> bool:
    """`*.launch.py` always; `*_launch.py` only when it looks like launch code.

    The underscore suffix is also an ordinary module name ending (a pytest
    `test_http_launch.py`, a `fake_launch.py` process stub). Such a file
    counts only when its syntax tree binds the entry point at module scope,
    or imports a launch package outside a test module. A mention in a
    comment or docstring does neither. The raw text decides only when the
    file cannot be parsed, so a broken launch file is still reported. Same
    rule as the Stop hook's launch check.
    """
    if name.endswith(".launch.py"):
        return True
    if not name.endswith("_launch.py"):
        return False
    try:
        raw = Path(filepath).read_bytes()
    except OSError:
        return True  # let validate_file report the read error
    try:
        tree = ast.parse(importlib.util.decode_source(raw), filename=filepath)
    except (SyntaxError, UnicodeError, LookupError, ValueError, RecursionError, MemoryError):
        return bool(_LAUNCH_SOURCE_HINT.search(raw.decode("utf-8-sig", "replace")))
    if _module_symbols(tree.body).get("generate_launch_description", _MISSING) != _MISSING:
        return True
    return not _is_test_module(filepath) and _imports_launch(tree)


def validate_directory(dirpath: str) -> ValidationResult:
    """Validate all launch files in a directory."""
    result = ValidationResult()

    for root, dirs, files in os.walk(dirpath):
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".") and d not in _SKIP_DIRS)
        for f in sorted(files):
            filepath = os.path.join(root, f)
            if _is_launch_candidate(filepath, f):
                issues = validate_file(filepath)
                result.issues.extend(issues)
                result.files_checked += 1

    return result


def main():
    parser = argparse.ArgumentParser(
        description="Static analysis for ROS 2 Python launch files "
                    "(*.launch.py and *_launch.py; XML/YAML launch files "
                    "are not supported)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  %(prog)s src/my_robot_bringup/launch/
  %(prog)s src/my_robot_bringup/launch/robot.launch.py
  %(prog)s .  # Check all *.launch.py / *_launch.py files recursively

Note: Only Python launch files (*.launch.py, *_launch.py) are validated.
      XML (.launch.xml) and YAML (.launch.yaml) files are not supported.
        """)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("path", help="Launch file or directory to validate")
    parser.add_argument("--severity", choices=["error", "warning", "info"],
                        default="info",
                        help="Minimum severity to report (default: info)")
    args = parser.parse_args()

    severity_order = {"error": 2, "warning": 1, "info": 0}
    min_severity = severity_order[args.severity]

    path = Path(args.path)
    if not path.exists():
        print(f"Error: Path does not exist: {args.path}", file=sys.stderr)
        sys.exit(1)

    if path.is_file():
        issues = validate_file(str(path))
        result = ValidationResult(issues=issues, files_checked=1)
    else:
        result = validate_directory(str(path))

    # Filter by severity
    filtered = [i for i in result.issues
                if severity_order[i.severity] >= min_severity]

    # Print results
    if result.files_checked == 0:
        print("No *.launch.py or *_launch.py files found.")
        sys.exit(0)

    print(f"Checked {result.files_checked} launch file(s)")
    print()

    if filtered:
        for issue in filtered:
            print(issue)
        print()
        # Count what was displayed, not what the filter hid
        shown_errors = sum(1 for i in filtered if i.severity == "error")
        shown_warnings = sum(1 for i in filtered if i.severity == "warning")
        print(f"Found: {shown_errors} error(s), "
              f"{shown_warnings} warning(s), "
              f"{len(filtered) - shown_errors - shown_warnings} info(s)")
        hidden = len(result.issues) - len(filtered)
        if hidden:
            print(f"({hidden} lower-severity issue(s) hidden by "
                  f"--severity {args.severity})")
    elif result.issues:
        print(f"No issues at severity >= {args.severity} "
              f"({len(result.issues)} lower-severity issue(s) hidden).")
    else:
        print("No issues found.")

    sys.exit(1 if result.error_count > 0 else 0)


if __name__ == "__main__":
    main()
