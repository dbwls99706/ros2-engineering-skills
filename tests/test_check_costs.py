"""What the checks do grows with what they are given, and what they say does not change with how they do it.

A check that did the same work again for each finding, node or name used up the
time of the workspace hook: its later checks then said nothing. The work is
counted here, not timed. Where a check now looks at fewer candidates, it is
held against the plain comparison of all of them.
"""

import ast
import errno
import json
import os
import random
import re
import shutil
import sys
import tempfile
import tokenize
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import claude_hook  # noqa: E402
import launch_validator  # noqa: E402
import skill_validate_hook as validate  # noqa: E402
import skill_workspace_hook as workspace_hook  # noqa: E402
import workspace_checks as checks  # noqa: E402
from tests.test_workspace_checks import found, make_package  # noqa: E402
from tests.timing import cpu_clock  # noqa: E402


@pytest.fixture
def count(monkeypatch):
    """count(owner, name) returns the list of the arguments of every later call of owner.name."""
    def start(owner, name):
        calls, real = [], getattr(owner, name)

        def counted(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)
        static = isinstance(vars(owner).get(name), staticmethod)
        monkeypatch.setattr(owner, name, staticmethod(counted) if static else counted)
        return calls
    return start


def module(body, header="import rclpy\nfrom std_msgs.msg import String\n\n\n"):
    return header + "def setup(node):\n" + "".join(f"    {line}\n" for line in body)


# ------------------------------------------------------------- endpoint names

def names_of(uses, offers):
    """The findings for nodes that use and offer these topics, as (name used, name offered)."""
    def endpoints(names, call):
        return module(call.format(name) for name in names)
    with tempfile.TemporaryDirectory() as folder:
        make_package(Path(folder), files={
            "demo/driver.py": endpoints(uses, "node.create_subscription(String, '{}', print, 10)"),
            "demo/other.py": endpoints(offers, "node.create_publisher(String, '{}', 10)")})
        issues, skipped = [], []
        issues = checks.check_names(checks.find_packages(Path(folder)), None, skipped)
    assert skipped == []
    return [tuple(re.findall(r"(?:topic|publishes) '([^']*)'", issue["message"])) for issue in issues]


def test_edits_of_two_characters_are_told_as_the_distance_tells_them():
    pick = random.Random(7)
    seen = set()
    for _ in range(20000):
        first = "".join(pick.choice("ab1_") for _ in range(pick.randint(0, 9)))
        second = list(first)
        for _ in range(pick.randint(0, 4)):
            at = pick.randint(0, len(second))
            second[at:at + pick.randint(0, 1)] = pick.choice(["", "a", "b", "1"])
        second = "".join(second)
        close = checks._close(first, second)
        assert close == (checks._distance(first, second) <= 2), (first, second)
        seen.add(close)
    assert seen == {True, False}


@pytest.mark.parametrize("alphabet, prefix, suffix", [
    ("ab", "", ""), ("abcd12", "", ""), ("abc", "fleet/robot/arm/left/", ""), ("abc1", "fleet/", "/joint/state"),
    ("0123456789", "sensor_", "_raw")], ids=["dense", "digits", "namespace", "both ends", "numbered"])
def test_the_same_names_are_reported_as_by_comparing_every_pair(alphabet, prefix, suffix):
    pick = random.Random(len(prefix) + len(alphabet))

    def name():
        return prefix + "".join(pick.choice(alphabet) for _ in range(pick.randint(1, 7))) + suffix
    reported = 0
    for _ in range(25):
        offers = [name() for _ in range(pick.randint(1, 12))]
        offers += pick.sample(offers, 1)  # offered twice: the first place is named
        uses = [name() for _ in range(4)]
        for _ in range(8):  # one or two edits anywhere, which moves what follows them
            text = list(pick.choice(offers))
            for _ in range(pick.randint(1, 2)):
                at = pick.randint(0, len(text))
                text[at:at + pick.randint(0, 1)] = pick.choice(["", *alphabet])
            uses.append("".join(text))
        uses = [use for use in uses if use and use not in offers and "//" not in use and use[0] != "/"]
        expected = []
        for use in uses:
            near = {offer for offer in offers if 1 <= checks._distance(use, offer) <= 2 and min(
                len(use), len(offer)) >= 5 and re.sub(r"\d", "", use) != re.sub(r"\d", "", offer)}
            expected += [(use, *near)] if len(near) == 1 else []
        assert names_of(uses, offers) == expected
        reported += len(expected)
    assert reported or alphabet == "0123456789"


def test_the_first_endpoint_that_offers_the_name_is_named(tmp_path):
    offer = module(["node.create_publisher(String, 'chatter', 10)"])
    make_package(tmp_path, files={"demo/a.py": module(["pass"]) + offer, "demo/b.py": offer,
                                  "demo/driver.py": module(["node.create_subscription(String, 'chater', print, 10)"])})
    issue, = found(tmp_path, "name-mismatch")
    first = next(path for path in checks.find_packages(tmp_path)[0].files if path.name in ("a.py", "b.py"))
    line = {"a.py": 12, "b.py": 6}[first.name]
    assert f"while demo/demo/{first.name}:{line} publishes 'chatter'" in issue["message"]


@pytest.mark.parametrize("use, offer, near", [
    ("abcde", "abcd", False), ("abcde", "abcdef", True), ("abcd", "abcde", False), ("abcde", "xbcdy", True),
    ("abcde", "xycde", True), ("abcde", "xyzde", False), ("a1cde", "a2cde", False), ("abcde", "deabc", False)])
def test_names_of_the_least_length(use, offer, near):
    assert names_of([use], [offer]) == ([(use, offer)] if near else [])


def test_numbered_names_are_not_compared_one_by_one(count):
    compared = count(checks, "_close")
    names = [f"sensor_channel_{number}_state" for number in range(60)]
    assert names_of([name + "s" for name in names], [f"other_channel_{name}" for name in names]) == []
    assert compared == []
    assert names_of([f"channel_{number}_raw" for number in range(60)],
                    [f"channel_{number}_raw" for number in range(60, 120)]) == []
    assert compared == []


def test_names_with_nothing_in_common_are_not_compared(count):
    pick = random.Random(3)
    names = ["".join(pick.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(12)) for _ in range(120)]
    compared = count(checks, "_close")
    assert names_of(names[:60], names[60:]) == [] and len(compared) <= 60  # of 3600 pairs


def test_the_comparison_of_names_stops_at_the_time_limit(tmp_path, monkeypatch):
    letters = "abcdefghijklmnopqrstuvwxyz"
    make_package(tmp_path, files={
        "demo/driver.py": module(["node.create_subscription(String, 'fleet/robot/zz_state', print, 10)"]),
        "demo/other.py": module(f"node.create_publisher(String, 'fleet/robot/{first}{second}_other', 10)"
                                for first in letters[:20] for second in letters)})
    packages = checks.find_packages(tmp_path)
    looks = []
    monkeypatch.setattr(checks, "_expired", lambda deadline: deadline == 1.0 and (looks.append(1) or len(looks) > 2))
    skipped = []
    # At the clock once for the package, once for the use, and then among the 520 names it is compared with.
    assert checks.check_names(packages, 1.0, skipped) == [] and len(looks) == 3
    assert skipped == ["time limit reached: endpoint names were only partly compared, and none is reported"]


def test_a_file_is_taken_apart_once_for_all_the_names(tmp_path, count):
    uses = [f"chater_{letter * 3}" for letter in "abcdefghijklmnopqrst"]
    make_package(tmp_path, files={
        "demo/driver.py": module(f"node.create_subscription(String, '{use}', print, 10)" for use in uses),
        "demo/other.py": module(f"node.create_publisher(String, '{use.replace('chater', 'chatter')}', 10)"
                                for use in uses),
        "config/a.yaml": "remap: '~/chater_bbb'\nlater: '~chater_sss'\n",
        "config/b.yaml": 'x: "/chater_ccc"\ny: "chater_ddd "\nz: chater_eee\nw: "chater_ttt"\n'})
    searched, taken_apart = count(checks.re, "search"), count(checks.re, "split")
    issues, _skipped, _packages = checks.check_workspace(tmp_path)
    named = {re.search(r"topic '([^']*)'", issue["message"])[1] for issue in issues
             if issue["check"] == "name-mismatch"}
    assert named == set(uses) - {"chater_bbb", "chater_ccc", "chater_sss", "chater_ttt"}
    files = [args[1] for args in taken_apart if args[0] == "['\"]"]
    assert files and len(files) == len(set(files)) <= 8
    assert len([args for args in searched if "chater" in str(args[0])]) <= 8 * len(uses) / 2


def test_only_the_names_that_are_asked_about_are_looked_for_in_the_files(tmp_path, count):
    """A name that is offered is not, whatever it holds."""
    names = [f"robot's_{number}" for number in range(30)]
    make_package(tmp_path, files={"demo/driver.py": module(
        [line for name in names for line in (f'node.create_subscription(String, "{name}", print, 10)',
                                             f'node.create_publisher(String, "{name}", 10)')]
        + ["node.create_subscription(String, 'camera_image', print, 10)",
           "node.create_publisher(String, 'camera_imagee', 10)"]),
        "config/a.yaml": "x: \"robot's camera_image\"\n"})
    asked = count(checks._Quotes, "elsewhere")
    issues, _skipped, _packages = checks.check_workspace(tmp_path)
    assert [issue["check"] for issue in issues].count("name-mismatch") == 1
    assert asked and {args[1] for args in asked} == {"camera_image"}


@pytest.mark.parametrize("asked_before", [0, checks._Quotes.FEW], ids=["few names", "many names"])
def test_a_quoted_name_is_found_as_by_a_search_for_it(monkeypatch, asked_before):
    names = ["it's_here", "plain", "", "/it's_here", "a.b", "~x"]
    for text in ('x = "it\'s_here"', "'plain'", "'~/plain\"", "'~plain'", "'/it's_here'", "'~//it's_here'",
                 "' plain'", "''", "plain", "'it's_here'", "\"it's\" + '_here'", "'a''plain'", "'a.b'", "'axb'",
                 "'~~x'", "'~/", "", "'//plain'", "'~/plain'"):
        read = []
        monkeypatch.setattr(checks, "_read", lambda path, text=text: read.append(path) or text)
        quotes = checks._Quotes(["f"], names)
        quotes._files[0].times = asked_before
        assert read == []  # what cannot be read is noted when the first name needs it
        for name in names:
            pattern = r"""['"]~?/?%s['"]""" % re.escape(name)
            assert quotes.elsewhere(name, set()) == bool(re.search(pattern, text)), (text, name)
        assert read == ["f"]
    assert not quotes.elsewhere("plain", {"f"})


def test_the_search_in_the_files_stops_at_the_time_limit(tmp_path, monkeypatch):
    make_package(tmp_path, files={
        "demo/driver.py": module(["node.create_subscription(String, 'chater', print, 10)",
                                  "node.create_publisher(String, 'chatter', 10)"]),
        "config/a.yaml": "a: 1\n", "config/b.yaml": "b: 1\n", "config/c.yaml": "c: 1\n"})
    packages = checks.find_packages(tmp_path)
    read, real = [], checks._read
    monkeypatch.setattr(checks, "_read", lambda path: read.append(path.name) or real(path))
    monkeypatch.setattr(checks, "_expired", lambda deadline: deadline == 1.0 and "b.yaml" in read)
    skipped = []
    assert checks.check_names(packages, 1.0, skipped) == []
    assert skipped == ["time limit reached: endpoint names were only partly compared, and none is reported"]
    assert "a.yaml" in read and "c.yaml" not in read


# ------------------------------------------------------- modules of a package

@pytest.fixture
def scope():
    """The scope of a run, as check_workspace() sets it."""
    checks._LOCAL.scope = checks.Scope()
    checks._resolve_module.cache_clear()
    yield checks._LOCAL.scope
    del checks._LOCAL.scope
    checks._resolve_module.cache_clear()


def resolved(roots, module_name, installed=()):
    """What a run finds, held against the search that asks every folder for the file."""
    key = (tuple(roots), tuple(installed), frozenset())
    checks._resolve_module.cache_clear()
    answer = checks._resolve_module(key, module_name)
    kept, checks._LOCAL.scope = checks._LOCAL.scope, None  # without a run nothing is listed
    try:
        assert answer == checks._resolve_module.__wrapped__(key, module_name)
    finally:
        checks._LOCAL.scope = kept
    return answer


def files(root, *names):
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("")


def test_a_module_is_looked_for_only_where_its_name_is(tmp_path, scope, count):
    roots = [tmp_path / f"p{number}" for number in range(12)]
    for number, root in enumerate(roots):
        files(root, "setup.py", f"mod{number}/__init__.py", f"mod{number}/part.py")
    key = (tuple(roots), (), frozenset())
    asked = count(checks.os, "stat")
    for number, root in enumerate(roots):
        assert checks._resolve_module(key, f"mod{number}.part") == root / f"mod{number}" / "part.py"
    assert len([args for args in asked if str(args[0]).startswith(str(tmp_path))]) <= 4 * len(roots)


@pytest.mark.parametrize("name, written, expected", [
    ("lib", ["lib.py"], "lib.py"), ("lib.a", ["lib/a.py"], "lib/a.py"), ("lib", ["lib/__init__.py"], "lib/__init__.py"),
    ("lib.a", ["lib/a/__init__.py"], "lib/a/__init__.py"),
    ("lib", ["lib/data.txt"], "installed/lib.py"),  # a namespace package holds no file: the installed one answers
    ("lib", ["python/lib/__init__.py"], None), ("lib", ["src/lib/x.py"], None),  # kept elsewhere: not judged
    ("", ["lib.py", "__init__.py"], "__init__.py"),  # `from . import x`
    ("démo", ["démo.py"], "démo.py"), ("other", ["lib.py"], "installed/other.py")])
def test_every_place_of_a_module_is_found_as_before(tmp_path, scope, name, written, expected):
    root, bystander, installed = tmp_path / "root", tmp_path / "bystander", tmp_path / "installed"
    files(root, *written)
    files(bystander, "setup.py", "config/lib.yaml", "naïve.txt")
    files(installed, "lib.py", "other.py")
    answer = resolved([bystander, root], name, [installed])
    if expected is None:
        assert answer is None
    else:
        assert answer == (tmp_path if expected.startswith("installed/") else root) / expected


def test_two_packages_with_one_module_and_a_link_to_it(tmp_path, scope):
    files(tmp_path / "a", "lib/__init__.py")
    files(tmp_path / "b", "setup.py")
    try:
        (tmp_path / "b" / "lib").symlink_to(tmp_path / "a" / "lib")
        (tmp_path / "b" / "gone.py").symlink_to(tmp_path / "nowhere")
    except OSError:
        pytest.skip("no links here")
    roots = [tmp_path / "a", tmp_path / "b"]
    assert resolved(roots, "lib") == tmp_path / "a" / "lib" / "__init__.py"  # one file, by two names
    assert resolved(roots, "gone") is None
    files(tmp_path / "c", "lib.py")
    assert resolved([*roots, tmp_path / "c"], "lib") is None  # two files: not decided


def test_the_case_of_a_name_is_left_to_the_file_system(tmp_path, scope, monkeypatch):
    """As on a disk for which Lib.py and lib.py are one name: the listing gives only the spelling it was made with."""
    files(tmp_path, "Lib.py")
    real = os.stat
    monkeypatch.setattr(checks.os, "stat", lambda path, *args, **kwargs: real(
        str(path).replace(os.sep + "lib.py", os.sep + "Lib.py"), *args, **kwargs))
    assert resolved([tmp_path], "lib") == tmp_path / "lib.py"


def test_a_name_that_is_not_ascii_leaves_it_open(tmp_path, scope):
    files(tmp_path, "caf\u00e9.txt")
    assert checks._may_hold(tmp_path, "lib")  # a file system may take two spellings for one name
    assert checks._may_hold(tmp_path / "missing", "lib")
    files(tmp_path / "plain", "a.txt")
    assert not checks._may_hold(tmp_path / "plain", "lib") and checks._may_hold(tmp_path / "plain", "A.TXT")
    assert checks._may_hold(tmp_path / "plain", "libr\u00e9")


def test_a_folder_that_can_be_listed_but_not_searched_leaves_it_open(tmp_path, scope, monkeypatch):
    """The right to search is asked of the folder itself, with the dot that a Path would drop."""
    files(tmp_path / "locked", "setup.py")
    files(tmp_path / "installed", "lib.py")
    locked, real = str(tmp_path / "locked"), os.stat

    def refuse(path, *args, **kwargs):
        if str(path).startswith(locked + os.sep):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(checks.os, "stat", refuse)
    # The workspace may hold it, so the installed copy does not answer for it.
    assert resolved([tmp_path / "locked"], "lib", [tmp_path / "installed"]) == tmp_path / "locked" / "lib.py"


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="the permissions of POSIX")
def test_a_folder_without_the_right_to_search_it_for_an_ordinary_user(scope):
    """The same with the permissions themselves; root, which may search every folder, gives its rights up for it."""
    folder = Path(tempfile.mkdtemp(prefix="listed-", dir="/tmp"))  # one that another user can reach
    user = os.geteuid()
    try:
        files(folder / "locked", "setup.py")
        files(folder / "installed", "lib.py")
        for path in [folder, *folder.rglob("*")]:
            if user == 0:
                try:
                    os.chown(path, 65534, 65534)
                except OSError:
                    pytest.skip("this root cannot give a file to another user")
            path.chmod(0o755)
        (folder / "locked").chmod(0o400)
        if user == 0:
            os.seteuid(65534)
        try:
            assert os.listdir(folder / "locked") == ["setup.py"]
            os.stat(folder / "locked" / ".")  # a Path drops the dot: this asks for nothing in the folder
            with pytest.raises(PermissionError):
                os.stat(os.path.join(folder / "locked", "."))
            answer = resolved([folder / "locked"], "lib", [folder / "installed"])
        finally:
            if user == 0:
                os.seteuid(0)
        assert answer == folder / "locked" / "lib.py"
    finally:
        (folder / "locked").chmod(0o700)
        shutil.rmtree(folder)


def test_a_folder_is_listed_again_in_the_next_run(tmp_path):
    (tmp_path / "ws").mkdir()
    package = make_package(tmp_path / "ws", files={"demo/driver.py": "import rclpy\nfrom demo.late import thing\n"})
    scope = checks.Scope()
    checks.check_workspace(tmp_path / "ws", scope=scope)
    assert package in scope.listed
    files(package, "extra.py")
    checks.check_workspace(tmp_path / "ws", scope=scope)  # the same scope again
    assert "extra.py" in scope.listed[package]
    assert getattr(checks._LOCAL, "scope", None) is None


# --------------------------------------------- callbacks, timers, launch files

def test_a_shared_callback_and_its_definition_are_read_once(tmp_path, count):
    subscriptions = "".join(f"        self.create_subscription(State, 't{number}', self.on_state, 10)\n"
                            for number in range(20))
    make_package(tmp_path, name="demo_msgs", setup=False, files={
        "msg/State.msg": "int32 value\n", "demo_msgs/driver.py": ""})
    make_package(tmp_path, depends=("rclpy", "demo_msgs"), files={"demo/driver.py": (
        "import rclpy\nfrom demo_msgs.msg import State\nfrom rclpy.node import Node\n\n\nclass Driver(Node):\n"
        "    def __init__(self):\n        super().__init__('driver')\n" + subscriptions
        + "        self.create_subscription(State, 'last', self.on_other, 10)\n"
          "    def on_state(self, msg):\n        self.x = msg.valeu\n"
          "    def on_other(self, msg):\n        msg = msg.wrong\n")})
    uses, read = count(checks, "_field_uses"), count(checks, "_find_interface")
    issues = found(tmp_path, "interface-field")
    assert [issue["line"] for issue in issues] == [31] * 20  # a finding for each subscription, as before
    assert (len(uses), len(read)) == (2, 1)  # the second callback binds its parameter again: nothing is said


def test_names_and_stored_attributes_are_worked_out_once_for_all_the_calls(tmp_path, count):
    many = 200
    lines = ["import rclpy", "from rclpy.node import Node", "from std_msgs.msg import String", "from os import *",
             "", "Text = String", "", "", "def show(first, second, third):", "    pass", "", "", "class Driver(Node):",
             "    def __init__(self):", "        super().__init__('driver')", "        self.other = 1"]
    lines += [f"        self.create_subscription(Text, 't{number}', {callback}, 10)"
              for number in range(many) for callback in ("show", "self.on_text")]
    lines += ["", "    def on_text(self, first, second, third):", "        pass", ""]
    make_package(tmp_path, files={"demo/driver.py": "\n".join(lines)})
    followed, places = count(checks, "_follow_names"), count(checks, "_module_order")
    checks._stored_attributes.cache_clear()
    package = checks.find_packages(tmp_path)[0]
    path = tmp_path / "demo" / "demo" / "driver.py"
    tree = checks._source_tree(path)[1]
    assert len(checks._callback_signatures(package, path, tree)) == 2 * many  # each call is reported, as before
    assert checks._stored_attributes.cache_info().misses == 1
    assert [args[1].id for args in followed] == ["show"]
    places.clear()
    checks._star_names(package, path, tree)
    assert places == []  # what the star import brings was kept


def test_the_scopes_of_a_file_are_not_worked_out_for_calls_of_what_it_imports(count):
    """A launch file is mostly calls of imported names with keywords; no function of the file is among them."""
    source = "from launch_ros.actions import Node\n\n\ndef build():\n    return [{}]\n"
    package = checks.Package(Path("demo"), "demo")
    scopes = count(checks, "_scope_bindings")
    for call, looked_up in (("Node(package='demo')", False), ("build(size=1)", True)):
        tree = checks._parse(source.format(", ".join([call] * 50)))
        scopes.clear()
        assert len(checks._local_keywords(package, Path("demo/demo.launch.py"), tree)) == 50 * looked_up
        assert bool(scopes) is looked_up


def test_the_comments_of_a_file_are_read_once_for_all_its_timers(tmp_path, count):
    make_package(tmp_path, files={
        "demo/driver.py": module(f"node.create_timer(5, print)  # {rate} Hz" for rate in range(1, 31)),
        "demo/quiet.py": module(["node.create_timer(node.period, print)  # 3 Hz"])})
    read = count(checks.tokenize, "generate_tokens")
    issues = found(tmp_path, "timer-period")
    assert len(read) == 1 and [issue["line"] for issue in issues] == list(range(6, 36))
    assert "says 30 Hz" in issues[-1]["message"]


@pytest.mark.parametrize("source, line, expected", [
    ("a = (1,  # one\n     2)  # two\n", 2, ["# two"]), ("x = '# no'  # yes\n", 1, ["# yes"]),
    ("x = 1  # a\r\ny = 2  # b\r\n", 2, ["# b"]), ("x = 1  # a\ry = 2  # b\n", 1, ["# a", "# b"]),
    ("x = (  # open\n", 1, []), ("  x\n y  # z\n", 2, [])])
def test_every_comment_keeps_its_line(source, line, expected):
    if "\r" in source and "\r\n" not in source:  # how many comments it is depends on the release of Python
        expected = [token.string for token in tokenize.generate_tokens(iter([source, ""]).__next__)
                    if token.type == tokenize.COMMENT]
    assert checks._comments(source).get(line, []) == expected


def parameter_workspace(root, nodes, yaml_text, source, **node):
    launch = "".join("        Node(package='demo', executable='driver', name='%s', parameters=['config/p.yaml'], "
                     "remappings=%r),\n" % (name, node.get("remappings", [])) for name in nodes)
    make_package(root, installed=("launch", "config"), files={
        "launch/demo.launch.py": "from launch import LaunchDescription\nfrom launch_ros.actions import Node\n\n\n"
                                 "def generate_launch_description():\n    return LaunchDescription([\n" + launch
                                 + "    ])\n", "config/p.yaml": yaml_text, "demo/driver.py": source})


DRIVER = ("import rclpy\nfrom rclpy.node import Node\nfrom std_msgs.msg import String\n\n\nclass Driver(Node):\n"
          "    def __init__(self):\n        super().__init__('driver')\n{body}\n\ndef main():\n    rclpy.init()\n"
          "    rclpy.spin(Driver())\n")


def test_a_node_is_held_against_the_sections_that_can_be_its(tmp_path, count):
    names = [f"n{number}" for number in range(25)]
    section = "{}:\n  ros__parameters:\n    rate: 1\n"
    parameter_workspace(tmp_path, names[1:] + ["other"], "".join(section.format(f"'{name}'") for name in names),
                        DRIVER.format(body="        self.declare_parameter('rate', 1)"))
    matched, declared = count(checks, "_section_matches"), count(checks, "_program_parameters")
    read = count(checks.source_encoding, "parameter_sections")
    issue, = found(tmp_path, "parameter-section")
    assert f"node 'other' is given config/p.yaml, which has no section for that name (sections: "\
           f"{', '.join(sorted(names))})" in issue["message"]
    assert (len(matched), len(declared), len(read)) == (2 * 24, 1, 1)


def test_the_sections_that_match_are_those_of_the_comparison_with_all():
    pick = random.Random(3)
    tokens = ["a", "b", "demo", "*", "**", "", "ns", "a.b", "demo*"]
    applied = 0
    for _ in range(3000):
        keys = ["/".join(pick.choice(tokens) for _ in range(pick.randint(1, 5))) for _ in range(pick.randint(1, 8))]
        sections = checks._Sections({key: {} for key in keys})
        name = pick.choice(["a", "b", "demo", "ns", "a/b", "", "*", "**"])
        namespace = pick.choice([None, "", "/", "ns", "/ns", "/a/b", "a/b", "//"])
        expected = [key for key in sections.values if checks._section_matches(key, name, namespace)]
        assert sections.matching(name, namespace) == expected
        applied += bool(expected)
    assert applied > 500


def test_the_line_of_a_parameter_is_the_one_it_was_written_on():
    # The writer of the file knows the lines; what the values and the comments say looks like a key as well.
    pick = random.Random(5)
    names = ["a", "b", "a b", "a.b", "\u00e9", "1", "on", "17", ".*", "driver"]
    values = [" 1", " 'a: 1'", " [1,\n{0}  2]", " |\n{0}  a: 1\n{0}  b: 2", "\n{0}  - 1\n{0}  - 2",
              "  # b: 1\n{0}    3"]
    for _ in range(1500):
        lines, expected = [], {}
        for _ in range(pick.randint(1, 6)):
            section = pick.choice(["driver", "robot/driver", "a"])
            lines += [f"{section}:", "  ros__parameters:"]
            for _ in range(pick.randint(1, 4)):
                lines += pick.choice([[], [], [""], ["# a: 1"], ["    # b:"]])
                name = pick.choice(names)
                expected.setdefault(section, {})[name] = len(lines) + 1
                lines += ("    " + pick.choice(["{}", "'{}'", '"{}"']).format(name) + pick.choice([":", " :"])
                          + pick.choice(values).format("    ")).split("\n")
        text = pick.choice(["\n", "\r\n"]).join(lines) + pick.choice(["", "\n"])
        assert checks.source_encoding.parameter_sections(text) == (expected, None), text


def test_undeclared_parameters_of_a_file_are_placed_together(tmp_path, count):
    listed = "".join(f"    p{number:02}: 1\n" for number in range(30))
    parameter_workspace(tmp_path, ["driver"], f"driver:\n  ros__parameters:\n{listed}    use_sim_time: true\n",
                        DRIVER.format(body="        self.declare_parameter('p03', 1)\n"
                                           "        self.declare_parameter('b', 1)\n"
                                           "        self.declare_parameters(self.ns, [('a.p04', 1)])"))
    read = count(checks.source_encoding, "parameter_sections")
    issues = found(tmp_path, "parameter-name")
    assert len(read) == 1
    assert [issue["line"] for issue in issues] == [number + 3 for number in range(30) if number != 3]
    # What the program declares, and not what every node accepts besides.
    assert all("does not declare (it declares: *.a.p04, a.p04, b, p03); the value" in issue["message"]
               for issue in issues)


def test_what_a_program_declares_is_told_apart_from_what_every_node_accepts():
    program = checks._Program([(Path("x.py"), "", ast.parse("node.declare_parameters(ns, [('gain', 1)])"))],
                              [], False, False)
    declared = checks._Declared(program)
    assert declared.names == {"gain", "*.gain"} and declared.listed == "*.gain, gain"
    assert [declared.holds(key) for key in ("gain", "arm.gain", "use_sim_time", "again", "*.gain", "rate")] == [
        True, True, True, False, True, False]
    nothing = checks._Declared(checks._Program([(Path("x.py"), "", ast.parse(""))], [], False, False))
    assert nothing.names == set() and nothing.listed == "nothing" and nothing.holds("use_sim_time")
    unknown = checks._Declared(checks._Program(
        [(Path("x.py"), "", ast.parse("node.declare_parameter(name)"))], [], False, False))
    assert unknown.names is None


@pytest.mark.parametrize("remappings, asked", [([], 0), ([("/nowhere", "/x")], 1)], ids=["none", "each"])
def test_names_a_program_uses_are_read_for_a_remapping_only(tmp_path, count, remappings, asked):
    parameter_workspace(tmp_path, [f"n{number}" for number in range(10)], "'*':\n  ros__parameters: {}\n",
                        DRIVER.format(body="        self.create_publisher(String, 'status', 10)"),
                        remappings=remappings)
    read = count(checks, "_names_used")
    assert len(found(tmp_path, "remapping")) == 10 * asked and len(read) == asked


def test_a_file_is_shown_once_for_all_its_qos_findings(tmp_path, count):
    pair = ("node.create_publisher(String, '/t{0}', QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT))",
            "node.create_subscription(String, '/t{0}', print, QoSProfile(depth=1, "
            "reliability=ReliabilityPolicy.RELIABLE))")
    make_package(tmp_path, files={"demo/driver.py": "from rclpy.qos import QoSProfile, ReliabilityPolicy\n" + module(
        line.format(number) for number in range(30) for line in pair)})
    shown = count(checks, "_relative")
    issues = found(tmp_path, "qos-incompatible")
    assert len(issues) == 30 and {issue["file"] for issue in issues} == {"demo/demo/driver.py"}
    assert len(shown) == 2  # by the check for the publishers it names, and for the findings


# ------------------------------------------------------ duplicate launch nodes

LAUNCH_HEAD = ("from launch import LaunchDescription\nfrom launch.actions import GroupAction\n"
               "from launch.conditions import IfCondition, UnlessCondition\nfrom launch_ros.actions import Node\n"
               "from launch.substitutions import LaunchConfiguration\nflag = LaunchConfiguration('flag')\n")


def duplicates(tmp_path, *items):
    path = tmp_path / "demo.launch.py"
    path.write_text(LAUNCH_HEAD + "def generate_launch_description():\n    return LaunchDescription([\n"
                    + "".join(f"        {item},\n" for item in items) + "    ])\n")
    return [(issue.line, issue.severity, issue.message) for issue in launch_validator.validate_file(str(path))
            if "Duplicate" in issue.message]


NODE = "Node(package='p', executable='foo', name='dup'{})"
UNLESS, IF, OTHER = (NODE.format(f", condition={text}") for text in (
    "UnlessCondition(flag)", "IfCondition(flag)", "IfCondition(LaunchConfiguration('b'))"))


def test_conditions_that_exclude_themselves_build_no_node(tmp_path):
    inside = f"GroupAction(condition=IfCondition(flag), actions=[{UNLESS}, {UNLESS}])"
    assert duplicates(tmp_path, inside) == []
    # An earlier node under other conditions is still compared with a later one that can be built.
    text = "Duplicate node name 'dup' in namespace '' (first defined at line {}){}"
    conditional = " (conditional; collides if the conditions are true simultaneously)"
    assert duplicates(tmp_path, inside, OTHER) == [
        (10, "warning", text.format(9, conditional))]
    assert duplicates(tmp_path, OTHER, inside, OTHER) == [
        (10, "warning", text.format(9, conditional)), (10, "warning", text.format(9, conditional)),
        (11, "error", text.format(9, " (both guarded by the same condition)"))]
    assert duplicates(tmp_path, IF, UNLESS, IF, UNLESS) == [
        (11, "error", text.format(9, " (both guarded by the same condition)")),
        (12, "error", text.format(10, " (both guarded by the same condition)"))]


class Judge(launch_validator.LaunchFileVisitor):
    """check_duplicates() over given (name, namespace, line, conditions)."""

    def __init__(self, node_names):
        self.node_names, self.said, self._on_humble = node_names, [], {}

    def _add_duplicate(self, *said):
        self.said.append(said)


class CompareAll(Judge):
    def _beside(self, earlier, conds):
        beside = [(line, others) for others, line in earlier.items()
                  if not self._conditions_mutually_exclusive(others, conds)]
        if not beside or any(others == conds for _line, others in beside):
            return self._verdict(beside, conds) if beside else None
        without_reach = launch_validator._without_reach
        if all(without_reach(others) == without_reach(conds) for _line, others in beside):
            remark = "different functions"
        elif all(self._flows_mutually_exclusive(others, conds) for _line, others in beside):
            remark = "different branches"
        else:
            remark = "conditional"
        return beside[0][0], "warning", remark


CONDITIONS = [("if", "a"), ("unless", "a"), ("if", "b"), ("unless", "b"), ("flow", "if-1@x"), ("flow", "if-2@x"),
              ("flow", "return@1@f"), ("flow", "return@2@f"), ("reach", "f"), ("reach", "g"), ("event", None)]


def test_the_verdict_on_a_duplicate_is_that_of_all_the_earlier_nodes():
    pick = random.Random(11)
    kinds = set()
    for _ in range(6000):
        nodes = [("n", pick.choice(["", "a"]), line, tuple(pick.sample(CONDITIONS, pick.randint(0, 4))))
                 for line in range(1, pick.randint(2, 14))]
        judges = Judge(nodes), CompareAll(nodes)
        for judge in judges:
            judge.check_duplicates()
        assert len(judges[0].said) == len(judges[1].said)
        for said, expected in zip(*(judge.said for judge in judges)):
            assert said[:-1] == expected[:-1] and expected[-1] in said[-1], nodes
        kinds.update((severity, extra) for *_node, severity, extra in judges[0].said)
    assert len(kinds) == 5


def test_a_settled_verdict_ends_the_comparison(count):
    def compared(size, conditions):
        calls = count(launch_validator.LaunchFileVisitor, "_conditions_mutually_exclusive")
        judge = Judge([("n", "", line, conditions(line)) for line in range(size)])
        judge.check_duplicates()
        assert len(judge.said) == size - 1
        return len(calls)
    assert compared(200, lambda line: (("if", f"c{line}"),)) == 199
    assert compared(200, lambda line: (("if", "c"),)) == 199
    assert compared(2, lambda line: ()) == 1


@pytest.mark.parametrize("nodes, most", [
    # Each in its own branch: every pair once.
    ([(("flow", f"if-{line}@x"),) for line in range(60)], 60 * 59 / 2),
    # In functions that nothing shows to be called: the branches do not matter.
    ([(("flow", "else@x"), ("reach", f"f{line}")) for line in range(60)], 0),
    # Two of one name, each in its own branch.
    ([(("flow", "if-1@x"),), (("flow", "if-2@x"),)], 1),
], ids=["branches", "functions", "a pair"])
def test_no_two_branches_are_held_against_each_other_twice(count, nodes, most):
    compared = count(launch_validator.LaunchFileVisitor, "_flows_mutually_exclusive")
    reached = count(launch_validator, "_without_reach")
    judge = Judge([("n", "", line, conds) for line, conds in enumerate(nodes)])
    judge.check_duplicates()
    assert len(reached) <= len(nodes) * (len(nodes) - 1) / 2 + len(nodes)
    assert len(judge.said) == len(nodes) - 1 and {said[-2] for said in judge.said} == {"warning"}
    assert len(compared) == most


# ------------------------------------------------------- the hooks on each edit

def test_lines_are_counted_on_from_the_match_before(monkeypatch):
    source = ("import rclpy\nimport time\ntime.sleep(1); time.sleep(2)\n# time.sleep(3)\n\u00e9 = 1  # \u6587\n"
              "rclpy.spin_until_future_complete(a, b)\r\nROS_LOCALHOST_ONLY = 1\ntime.sleep(4)\n"
              "rclpy.spin_until_future_complete(a, b)\n")
    texts = [source, "\ufeff" + source, source.replace("\n", "\r\n"), source * 3, "    time.sleep(1)\n  time.sleep(2)"]
    for text in texts:
        plain = text.lstrip("\ufeff")
        expected = []
        for check in validate.ANTIPATTERN_CHECKS:
            if check.get("ast_check") is None:
                expected += [plain[:match.start()].count("\n") + 1 for match in re.finditer(
                    check["pattern"], plain, check.get("pattern_flags", 0))
                    if not validate._is_in_comment(plain, match.start())]
        monkeypatch.setenv("ROS_DISTRO", "humble")
        lines = [issue["line"] for issue in validate.check_content(text, "node.py")]
        assert [line for line in lines if line in expected] == lines and len(lines) >= 2
        assert sorted(lines) != lines or len(set(lines)) < 3  # each pattern starts at the top again


class Counted(str):
    """A text that notes how much of it is searched for line ends."""

    def __new__(cls, text, spent):
        self = super().__new__(cls, text)
        self.spent = spent
        return self

    def __getitem__(self, place):
        return Counted(str.__getitem__(self, place), self.spent)

    def count(self, wanted, *place):
        if wanted == "\n":
            start, end = (*place, len(self))[:2] if place else (0, len(self))
            self.spent.append(end - start)
        return super().count(wanted, *place)


def test_a_text_is_searched_for_line_ends_once(monkeypatch):
    monkeypatch.setattr(validate.source_encoding, "strip_bom", lambda text: text)  # which would copy it
    text = Counted("time.sleep(1)\n" * 200, [])
    assert [issue["line"] for issue in validate.check_content(text, "node.py")] == list(range(1, 201))
    assert 0 < sum(text.spent) <= len(text)


def test_the_place_of_an_edit_is_looked_up_among_the_later_replacements(tmp_path, count):
    path = tmp_path / "node.py"
    path.write_text("".join(f"u{number}_\n" for number in range(20)) + "zz\n" * 300)
    edits = [{"old_string": f"u{number}_\n", "new_string": f"v{number}__\n"} for number in range(20)]
    edits.append({"old_string": "zz", "new_string": "yyy", "replace_all": True})
    looked = count(validate.bisect, "bisect_right")
    text, places, _written = validate._apply_edits(str(path), edits)
    # The place of each of the 20 edits before, and the start of the 300 lines they left alone.
    assert len([args for args in looked if len(args[0]) == 300]) == 21
    assert [text[start:end] for start, end in places[:-1]] == [edit["new_string"] for edit in edits[:-1]]
    assert places[-1] is None and text.count("yyy") == 300


def moved_as_before(place, starts, old, new):
    """The rule for one place, over every replaced text in turn."""
    start, end, moved = *place, 0
    for at in starts:
        if at + old <= start:
            moved += new - old
        elif at < end or at == start == end:
            return None
    return start + moved, end + moved


def test_places_after_replace_all_are_those_of_going_through_every_replacement(tmp_path):
    path, pick = tmp_path / "node.py", random.Random(9)
    kept = 0
    for _ in range(1500):
        text = "".join(pick.choice(["a", "b", "ab", "\n", " ", "\u00e9"]) for _ in range(pick.randint(3, 16)))
        path.write_text(text, encoding="utf-8")
        spots = [spot for spot in ("a", "b", "ab", " ", "\n", "\u00e9") if text.count(spot) == 1]
        if not spots:
            continue
        first = {"old_string": pick.choice(spots), "new_string": pick.choice(["", "a", "ab", "xb", "\n"])}
        middle, (place, ), _written = validate._apply_edits(str(path), [first])
        old = pick.choice([spot for spot in ("a", "b", "ab", " ", "\n", "x") if spot in middle] or ["\0"])
        if old == "\0":
            continue
        new = pick.choice(["", "c", "ccc"])
        # Text that is removed takes the line break behind it along, where there is one.
        gone = old + "\n" if not new and old != "\n" and old + "\n" in middle else old
        starts, at = [], middle.find(gone)
        while at >= 0:
            starts.append(at)
            at = middle.find(gone, at + len(gone))
        _text, places, _written = validate._apply_edits(str(path), [
            first, {"old_string": old, "new_string": new, "replace_all": True}])
        assert places[0] == moved_as_before(place, starts, len(gone), len(new)), (text, first, old, new)
        kept += places[0] is not None
    assert kept > 200


def test_one_walk_serves_the_checks_that_read_the_syntax_tree(count):
    source = ("from launch_ros.actions import Node, LifecycleNode as L\nfrom other import Node as N\n"
              "def generate_launch_description():\n    global a\n    x = Node(node_name='a', node_executable='b')\n"
              "    return [L(node_name='b', node_namespace='c'), N(node_name='d'), dict(node_name='e'), x]\n")
    walked = count(validate.ast, "walk")
    issues = validate.check_content(source, "demo.launch.py")
    whole = [args for args in walked if isinstance(args[0], ast.Module)]
    assert [issue["line"] for issue in issues] == [4, 5, 5, 6, 6]
    # One for the four checks; the resolver of the launch actions reads the tree for itself.
    names = count(validate.ast, "walk")
    launch_validator.import_names(whole[0][0])
    assert len(whole) - len([args for args in names if isinstance(args[0], ast.Module)]) == 1


def test_the_syntax_tree_does_not_outlast_the_check():
    import gc
    import weakref
    made, real = [], validate._python_tree

    class Tree(ast.Module):
        pass

    def tree(*args, **kwargs):
        parsed = real(*args, **kwargs)
        parsed.__class__ = Tree
        made.append(weakref.ref(parsed))
        return parsed
    validate._python_tree = tree
    try:
        validate.check_content("import rclpy\ndef f():\n    global x\n", "node.py")
        validate.edit_antipatterns("node.py", ("def f():\n    global x\n", [(0, 5)], [(0, 25)]))
    finally:
        validate._python_tree = real
    gc.collect()
    assert len(made) == 2 and [reference() for reference in made] == [None, None]


def test_a_python_file_is_parsed_once_for_its_ros_context_and_its_checks(tmp_path, monkeypatch, count):
    path = tmp_path / "node.py"
    path.write_text("import os, rclpy\nend = 1\ndef f():\n    global x\n")
    edit = {"old_string": "end = 1", "new_string": "global end"}

    def parsed(tool, **tool_input):
        monkeypatch.setattr(validate, "_read_hook_payload", lambda: (
            tool, {"file_path": str(path), **tool_input}, str(tmp_path), {}))
        calls = count(validate.ast, "parse")
        return len(validate._event_mode_issues()[0]), len(calls)
    assert parsed("Edit", **edit) == (1, 1)
    assert parsed("Write", content=path.read_text()) == (1, 1)
    # Text without the name of a ROS module is not parsed to find out that it imports none.
    path.write_text("import os\nend = 1\n")
    assert parsed("Edit", **edit) == parsed("Write", content="import time\nglobal end\n") == (0, 0)
    # The file as edited, then as it is on disk.
    path.write_text('"""\nimport rclpy\n"""\nend = 1\n')
    assert parsed("Edit", **edit) == (0, 2)
    # A manifest answers before either is read.
    (tmp_path / "package.xml").write_text("<package><buildtool_depend>ament_python</buildtool_depend></package>")
    assert parsed("Edit", **edit) == (1, 1)


@pytest.mark.no_cover
@pytest.mark.parametrize("part", [
    "a, ", "import ", "import a, \\\n", ";import ", "from a import (\n", "if :", "if;", "\\\n", "; ",
    '\\"""', "''' ", '"', "\"'", "# '\n", " ", "x"])
def test_the_imports_of_a_large_text_that_does_not_parse_are_found_in_linear_time(part):
    seconds = cpu_clock()
    for before in ("", "import ", "if ", '"""', "x = '"):
        text = "def broken(:\nrclpy\n" + before + part * (400000 // len(part)) + "\\"
        code = validate._Code(text)
        code.__dict__["tree"] = None  # the parser is not what is measured
        assert not validate._has_ros_marker(text, "node.py", code)
    assert seconds() < 3


# ---------------------------------------------------------- the workspace hook

def test_what_follows_from_the_packages_is_worked_out_once(tmp_path, count):
    for number in range(8):
        make_package(tmp_path / f"ws{number}" / "src", name=f"demo{number}")
    record = workspace_hook._Record()
    grouped, external = count(checks, "units"), count(checks, "external_test")
    snapshots, publish = [], record.publish
    record.publish = lambda **values: publish(**values) or snapshots.append(record.snapshot())
    workspace_hook._collect(str(tmp_path), workspace_hook.time.monotonic() + 60, record)
    grouped = [args for args in grouped if args]
    # The check itself asks for them too, once each: 3 and 3, however many packages there are.
    assert len(grouped) <= 3 and len(external) <= 3
    full = [snapshot for snapshot in snapshots if snapshot["packages"] == 8]
    assert len(full) > 8 and all(snapshot["workspaces"] == [f"ws{number}" for number in range(8)] for snapshot in full)
    first = full[0]
    assert first["issues"] == [] and first["workspaces"] is not full[-1]["workspaces"]


def test_the_directories_left_out_are_listed_once(tmp_path, count):
    for number in range(20):
        make_package(tmp_path / "src", name=f"demo{number}")
        (tmp_path / "old" / str(number)).mkdir(parents=True)
        (tmp_path / "old" / str(number) / "COLCON_IGNORE").write_text("")
    listed, record = count(workspace_hook, "left_out"), workspace_hook._Record()
    workspace_hook._collect(str(tmp_path), workspace_hook.time.monotonic() + 60, record)
    # Before the search, and when it is finished: not for each package that is checked.
    assert len(listed) <= 3 and [item["path"] for item in record.snapshot()["left_out"]] == sorted(
        f"old/{number}" for number in range(20))


def test_packages_found_later_are_told_apart_from_those_before(tmp_path, monkeypatch):
    for number in range(3):
        make_package(tmp_path / f"ws{number}" / "src", name=f"demo{number}")
    packages = checks.find_packages(tmp_path)

    def survey(_workspace, _deadline, scope, record):
        for known in (packages[:1], packages[:2], packages):
            scope.progress([], [], known)
            seen.append(record.snapshot()["workspaces"])
        return [], [], packages[1:]
    seen, record = [], workspace_hook._Record()
    monkeypatch.setattr(workspace_hook, "_survey", survey)
    workspace_hook._collect(str(tmp_path), workspace_hook.time.monotonic() + 60, record)
    assert seen + [record.snapshot()["workspaces"]] == [["ws0"], ["ws0", "ws1"], ["ws0", "ws1", "ws2"], ["ws1", "ws2"]]


def finding(file, message, line=1):
    return {"file": file, "line": line, "severity": "warning", "check": "c", "message": message}


def kept_as_before(issues, ranked, scope, states, contract):
    """The rule, with the package of every finding looked up."""
    now = contract.package_states({"package_state": states})
    changed = contract.changed_packages(scope["packages"], now, scope["packages_complete"])
    groups = {}
    for number in ranked:
        groups.setdefault(contract.finding_key(issues[number]), []).append(number)
    kept = []
    for key, numbers in groups.items():
        held = contract.package_of(issues[numbers[0]].get("file"), now) in changed or (
            scope["baseline"] is not None and key not in scope["baseline"])
        room = workspace_hook.MAX_ISSUES - len(kept)
        if key in scope["shown"] or not held or room <= 0:
            continue
        if len(numbers) <= room:
            kept.extend(numbers)
        elif not kept:
            kept.extend(numbers[:room])
    return kept + [number for number in ranked if number not in kept][:workspace_hook.MAX_ISSUES - len(kept)]


def test_the_findings_that_are_kept_are_those_of_looking_every_package_up():
    contract, pick = workspace_hook._modules()[2], random.Random(2)
    for _ in range(1500):
        paths = ["."] if pick.random() < .1 else [f"src/p{number}" for number in range(pick.randint(1, 4))]
        paths += pick.choice([[], ["src/p0/inner"]])
        states = [{"package": "p", "path": path, "fingerprint": pick.choice("ab"), "tests": None} for path in paths]
        issues = [finding(pick.choice([f"{pick.choice(paths)}/x{pick.randint(0, 3)}.py", "other/y.py", None, 7,
                                       "src/p0"]), str(pick.randint(0, pick.choice([2, 40]))))
                  for _ in range(pick.randint(0, 90))]
        keys = sorted({contract.finding_key(issue) for issue in issues})
        some = [[key for key in keys if pick.random() < share] for share in (.3, .8)]
        scope = {"packages": {path: pick.choice("ab") for path in paths if pick.random() < .7},
                 "packages_complete": pick.random() < .5, "baseline": pick.choice([None, *some]),
                 "shown": pick.choice([[], *some])}
        ranked = pick.sample(range(len(issues)), len(issues))
        assert workspace_hook._kept(issues, ranked, scope, states, contract) == kept_as_before(
            issues, ranked, scope, states, contract)


@pytest.mark.parametrize("changed, asked", [("p9", 200), (None, 0)], ids=["the last package", "none"])
def test_the_package_of_a_file_is_looked_up_once(count, changed, asked):
    contract = workspace_hook._modules()[2]
    states = [{"package": f"p{number}", "path": f"p{number}", "fingerprint": "b", "tests": None}
              for number in range(10)]
    issues = [finding(f"p{number % 10}/f{number % 200}.py", str(number)) for number in range(1000)]
    scope = {"packages": {f"p{number}": "a" if f"p{number}" == changed else "b" for number in range(10)},
             "packages_complete": True, "baseline": [contract.finding_key(issue) for issue in issues], "shown": []}
    looked = count(contract, "package_of")
    kept = workspace_hook._kept(issues, list(range(1000)), scope, states, contract)
    assert len(looked) <= asked and kept == ([number for number in range(1000) if number % 10 == 9][:40] if changed
                                             else list(range(40)))


def test_no_package_is_looked_up_once_the_report_is_full(count):
    contract = workspace_hook._modules()[2]
    issues = [finding(f"p/f{number}.py", str(number)) for number in range(500)]
    scope = {"packages": {"p": "a"}, "packages_complete": True, "shown": [],
             "baseline": [contract.finding_key(issue) for issue in issues]}
    looked = count(contract, "package_of")
    assert workspace_hook._kept(issues, list(range(500)), scope, [
        {"package": "p", "path": "p", "fingerprint": "b", "tests": None}], contract) == list(range(40))
    assert len(looked) == 40


# --------------------------------------------------- test runs of the session

def test_a_command_is_read_and_a_path_resolved_once_for_all_the_packages(tmp_path, monkeypatch, count):
    paths = [f"src/p{number}" for number in range(12)]
    for path in paths:
        files(tmp_path, f"{path}/test/test_a.py")
    runs = [json.dumps({"kind": "pytest", "args": ["-q", f"{path}/test"], "cwd": str(tmp_path)}) for path in paths[:8]]
    runs += ["{", "[]", json.dumps({"kind": "pytest", "args": [], "cwd": str(tmp_path / "gone")}),
             json.dumps({"kind": "pytest", "args": ["src/p9/test", "--ignore=src/p9"], "cwd": str(tmp_path)}),
             json.dumps({"kind": "colcon", "args": ["--packages-select", "p10", "p11"], "cwd": str(tmp_path)})]
    states = [{"package": path[4:], "path": path, "fingerprint": "b", "tests": f"{path}/test", "workspace": ".",
               "same_name": []} for path in paths]
    monkeypatch.setattr(claude_hook, "_log_lines", lambda _log: runs)
    monkeypatch.setattr(claude_hook, "_session_log", lambda *_args: None)
    view = {"packages": {path: "a" for path in paths}, "whole": True, "packages_complete": True, "tests_shown": []}
    resolved_paths, parsed = count(claude_hook.os.path, "realpath"), count(claude_hook.json, "loads")
    asked = claude_hook.untested_packages({}, None, {"package_state": states, "not_searched": []}, view=view,
                                          root=str(tmp_path))
    # Only what no command reaches, one that leaves the tests out included.
    assert [path for path, _name, _tests in asked] == ["src/p8", "src/p9"]
    assert len({args[0] for args in resolved_paths}) == len(resolved_paths)
    assert len([args for args in parsed if args[0] != "{"]) == len(runs) - 1


def test_launch_files_are_searched_only_for_directories_without_an_install_rule(tmp_path, count):
    launch = "from launch import LaunchDescription\nFILES = ['launch/a.launch.py', 'config/a.yaml', 'rviz/a.rviz']\n"
    searched = count(checks, "_mentions")
    for installed, reported, asked in ((("launch", "config", "rviz"), [], set()),
                                       (("config", "rviz"), ["launch"], set()),
                                       (("launch", "rviz"), ["config"], {"config"})):
        root = tmp_path / "-".join(installed)
        make_package(root, installed=installed, files={
            "launch/a.launch.py": launch, "config/a.yaml": "", "rviz/a.rviz": ""})
        package, = checks.find_packages(root)
        searched.clear()
        assert [issue["message"].split("/")[0] for issue in checks.check_install_rules(package)] == reported
        assert {directory for directory, _texts in searched} == asked


def test_what_a_package_ships_is_looked_up_once_for_all_its_files(tmp_path, count):
    code = "from robot_msgs.msg import State\nfrom library_msgs import x\nimport serial\n"
    make_package(tmp_path, files={
        **{f"demo/part{number}.py": code for number in range(60)}, "code/library_msgs/__init__.py": ""})
    setup = tmp_path / "demo" / "setup.py"
    setup.write_text(setup.read_text().replace("packages=", "package_dir=find_dirs(), packages="))
    package, = checks.find_packages(tmp_path)
    listed, asked = count(os, "listdir"), count(checks._OwnModules, "provides")
    read = count(checks._OwnModules, "read_build_files")
    messages = [issue["message"] for issue in checks.check_dependencies(package)]
    assert [name for name in ("robot_msgs", "library_msgs", "serial")
            if any(name in message for message in messages)] == ["robot_msgs", "serial"]
    assert len(asked) == 3 and len(read) == 1
    folders = [str(path) for path, in listed]
    assert len(folders) == len(set(folders)) < 20


def test_a_condition_is_read_once_for_all_the_imports_below_it(count):
    lines = [f"    import part{number}_msgs\n" for number in range(200)]
    tree = ast.parse("from typing import TYPE_CHECKING as TC\nif ready and TC:\n" + "".join(lines))
    read = count(checks, "_at_runtime")
    assert [kind for _names, kind in checks._runtime_imports(tree)] == ["required"] + ["typing"] * 200
    assert len(read) == 3  # the condition and its two parts


def test_a_long_row_of_names_is_not_followed_for_each_condition(count):
    lines = [f"n{number + 1} = n{number}\nif n{number + 1}:\n    import part{number}_msgs\n" for number in range(300)]
    tree = ast.parse("from typing import TYPE_CHECKING as n0\n" + "".join(lines))
    checks._written_bindings(tree)
    looked_up = count(checks, "_name_owner")
    kinds = [kind for _names, kind in checks._runtime_imports(tree)]
    assert kinds[1:9] == ["typing"] * 8 and kinds[-1] == "required"
    assert len(looked_up) < 300 * 20


def test_an_except_branch_is_read_once_for_all_the_imports_it_guards(count):
    tried = [f"    import part{number}_msgs\n" for number in range(200)]
    given = [f"    part{number}_msgs = None\n" for number in range(199)]
    tree = ast.parse("try:\n" + "".join(tried) + "except ImportError:\n" + "".join(given))
    read = count(checks, "_handled")
    assert [kind for _names, kind in checks._runtime_imports(tree)] == ["optional"] * 199 + ["unsure"]
    assert len(read) == 1


def test_nothing_is_remembered_from_one_look_to_the_next(tmp_path):
    run = json.dumps({"kind": "pytest", "args": ["src/p/test"], "cwd": str(tmp_path)})
    files(tmp_path, "src/p/setup.py")
    question = (run, str(tmp_path), "src/p", "p", "src/p/test")
    assert not claude_hook._run_reaches(*question)  # the path is not there: pytest ran nothing
    files(tmp_path, "src/p/test/test_a.py")
    assert claude_hook._run_reaches(*question)
