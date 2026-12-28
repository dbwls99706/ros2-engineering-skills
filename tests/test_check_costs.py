"""What the checks do grows with what they are given, and what they say does not change with how they do it.

A check that did the same work again for each finding, node or name used up the
time of the workspace hook: its later checks then said nothing. The work is
counted here, not timed. Where a check now looks at fewer candidates, it is
held against the plain comparison of all of them.
"""

import random
import re
import sys
import tempfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import workspace_checks as checks  # noqa: E402
from tests.test_workspace_checks import found, make_package  # noqa: E402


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
