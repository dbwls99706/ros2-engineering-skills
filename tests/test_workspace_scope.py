"""What the workspace check searches, what it leaves out, and how it says so.

A workspace often holds more than its sources: archived copies, symlinks,
generated trees. These tests pin down that the sources are checked first and
within the time limit, that what colcon skips is skipped, and that whatever
was not searched or not read is named instead of passing in silence.
"""

import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import workspace_checks as checks  # noqa: E402
from tests.test_workspace_checks import LAUNCH, NODE, make_package  # noqa: E402

BROKEN_LAUNCH = LAUNCH.replace("executable='driver'", "executable='other'")


@pytest.fixture(autouse=True)
def no_installed_sources(monkeypatch):
    monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


def archive(root, copies, name="demo"):
    """*copies* clean copies of a package under root/artifacts, as a run log keeps them."""
    for number in range(copies):
        make_package(root / "artifacts" / f"run_{number:03d}", name=name)


def source(root):
    """The package the session works on: src/demo, with a launch error."""
    return make_package(root / "src", installed=("launch",), files={"launch/demo.launch.py": BROKEN_LAUNCH})


def errors(issues):
    return [(issue["file"], issue["check"]) for issue in issues if issue["severity"] == "error"]


class TestSourcesFirst:
    def test_an_archive_that_sorts_first_does_not_use_up_the_package_limit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_PACKAGES", 3)
        archive(tmp_path, 5)
        source(tmp_path)
        issues, skipped, packages = checks.check_workspace(tmp_path, deadline=time.monotonic() + 30)
        assert packages[0].root == tmp_path / "src" / "demo"
        assert errors(issues) == [("src/demo/launch/demo.launch.py", "launch-executable")]
        cap, = [note for note in skipped if note.startswith("more than 3 packages")]
        # The rest is counted by top directory, not read: candidates, not packages.
        assert "not checked: 3 in artifacts/ (package.xml files counted, not read)" in cap

    def test_without_a_time_limit_the_rest_is_not_counted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_PACKAGES", 1)
        archive(tmp_path, 2)
        source(tmp_path)
        assert "more than 1 packages: only the first 1 were checked" in checks.check_workspace(tmp_path)[1]

    def test_the_count_stops_at_the_time_limit_and_says_so(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_PACKAGES", 1)
        archive(tmp_path, 4)
        source(tmp_path)
        scope, notes = checks.Scope(), ["more than 1 packages: only the first 1 were checked"]
        checks._discover(tmp_path, rest=scope.rest)
        checks.count_unsearched(tmp_path, scope, notes, time.monotonic() - 1)
        assert scope.rest == []  # counted once
        assert "not checked: at least 1 in artifacts/" in notes[0]
        assert "the count stopped at the time limit" in notes[0]

    def test_the_checks_run_before_the_count(self, tmp_path, monkeypatch):
        # Counting what was left out must not cost the findings of what was searched.
        monkeypatch.setattr(checks, "MAX_PACKAGES", 1)
        archive(tmp_path, 3)
        source(tmp_path)
        order = []
        original = checks.check_dependencies
        monkeypatch.setattr(checks, "check_dependencies", lambda package: order.append("check") or original(package))
        counted = checks._count_rest
        monkeypatch.setattr(checks, "_count_rest", lambda *args: order.append("count") or counted(*args))
        checks.check_workspace(tmp_path, deadline=time.monotonic() + 30)
        assert order == ["check", "count"]

    def test_the_search_leaves_time_for_the_checks(self, tmp_path, monkeypatch):
        source(tmp_path)
        seen = []
        original = checks._discover

        def discover(root, deadline=None, *args, **kwargs):
            seen.append(deadline)
            return original(root, deadline, *args, **kwargs)

        monkeypatch.setattr(checks, "_discover", discover)
        start = time.monotonic()
        checks.check_workspace(tmp_path, deadline=start + 8)
        assert seen[0] - start <= 8 * checks.SEARCH_SHARE + 0.5


class TestIgnoreMarkers:
    @pytest.mark.parametrize("marker", ["COLCON_IGNORE", "AMENT_IGNORE", "CATKIN_IGNORE"])
    def test_a_marked_directory_is_not_searched(self, tmp_path, marker):
        archive(tmp_path, 2)
        (tmp_path / "artifacts" / marker).write_text("")
        source(tmp_path)
        scope = checks.Scope()
        _issues, skipped, packages = checks.check_workspace(tmp_path, scope=scope)
        assert [package.root for package in packages] == [tmp_path / "src" / "demo"]
        assert skipped == []  # skipped on purpose: not a partial result
        assert scope.pruned == [f"artifacts/ ({marker})"]

    def test_a_marker_at_the_root_leaves_nothing_to_search(self, tmp_path):
        source(tmp_path)
        (tmp_path / "COLCON_IGNORE").write_text("")
        scope = checks.Scope()
        assert checks.check_workspace(tmp_path, scope=scope) == ([], [], [])
        assert scope.pruned == ["./ (COLCON_IGNORE)"]

    def test_a_broken_link_named_colcon_ignore_still_counts(self, tmp_path):
        # colcon tests COLCON_IGNORE with lexists: a dangling link is a marker.
        archive(tmp_path, 1)
        (tmp_path / "artifacts" / "COLCON_IGNORE").symlink_to(tmp_path / "nowhere")
        source(tmp_path)
        assert [package.name for package in checks.find_packages(tmp_path)] == ["demo"]
        assert len(checks.find_packages(tmp_path)) == 1

    def test_a_broken_link_named_ament_ignore_does_not(self, tmp_path):
        archive(tmp_path, 1)
        (tmp_path / "artifacts" / "AMENT_IGNORE").symlink_to(tmp_path / "nowhere")
        source(tmp_path)
        assert len(checks.find_packages(tmp_path)) == 2


class TestExclusions:
    def test_an_excluded_directory_is_not_searched(self, tmp_path):
        archive(tmp_path, 2)
        source(tmp_path)
        scope = checks.Scope()
        _issues, skipped, packages = checks.check_workspace(tmp_path, exclude=["./artifacts/"], scope=scope)
        assert [package.name for package in packages] == ["demo"] and skipped == []
        assert scope.pruned == ["artifacts/ (excluded)"]

    def test_an_exclusion_matches_a_path_not_a_name(self, tmp_path):
        archive(tmp_path, 1)
        source(tmp_path)
        # run_000 is not at the top: the name alone excludes nothing
        assert len(checks.check_workspace(tmp_path, exclude=["run_000"])[2]) == 2
        assert len(checks.check_workspace(tmp_path, exclude=["artifacts/run_000"])[2]) == 1
        assert len(checks.check_workspace(tmp_path, exclude=["artifacts\\run_000"])[2]) == 1

    @pytest.mark.parametrize("given", ["", ".", "/", "../elsewhere", "a/../b"])
    def test_an_exclusion_that_names_no_directory_is_ignored(self, given):
        assert checks._normalized([given]) == frozenset()

    def test_a_directory_inside_a_package_can_be_excluded(self, tmp_path):
        package = make_package(tmp_path / "src", files={"recordings/old/driver.py": NODE + "import cv_bridge\n"})
        assert checks.check_workspace(tmp_path)[0]
        scope = checks.Scope()
        issues, _skipped, _packages = checks.check_workspace(tmp_path, exclude=["src/demo/recordings"], scope=scope)
        assert issues == [] and scope.pruned == ["src/demo/recordings/ (excluded)"]
        assert package.exists()


class TestLinks:
    def test_a_link_inside_the_workspace_is_followed_once(self, tmp_path):
        make_package(tmp_path / "vendor", name="shared")
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "shared").symlink_to(tmp_path / "vendor" / "shared")
        packages = checks.find_packages(tmp_path)
        assert [package.name for package in packages] == ["shared"]
        assert packages[0].root == tmp_path / "src" / "shared"  # src/ first, so the link is the path shown

    def test_a_link_into_a_package_kept_elsewhere_in_the_tree_is_a_package(self, tmp_path):
        make_package(tmp_path / "packages", name="driver")
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "driver").symlink_to(Path("..") / "packages" / "driver")
        assert len(checks.find_packages(tmp_path)) == 1

    def test_a_link_out_of_the_workspace_is_named_not_followed(self, tmp_path):
        outside = make_package(tmp_path / "outside", name="far")
        root = tmp_path / "ws"
        source(root)
        (root / "src" / "far").symlink_to(outside)
        scope = checks.Scope()
        _issues, skipped, packages = checks.check_workspace(root, scope=scope)
        assert [package.name for package in packages] == ["demo"] and skipped == []
        assert scope.pruned == [f"src/far/ (a link to {os.path.realpath(outside)}, outside the workspace: "
                                "not followed)"]

    def test_a_loop_of_links_ends(self, tmp_path):
        source(tmp_path)
        (tmp_path / "src" / "again").symlink_to(tmp_path / "src")
        (tmp_path / "loop").symlink_to(tmp_path)
        assert [package.name for package in checks.find_packages(tmp_path)] == ["demo"]

    def test_a_directory_that_cannot_be_listed_is_named(self, tmp_path, monkeypatch):
        source(tmp_path)
        (tmp_path / "locked").mkdir()
        original = os.scandir

        def scandir(path):
            if str(path).endswith("locked"):
                raise PermissionError(13, "Permission denied")
            return original(path)

        monkeypatch.setattr(checks.os, "scandir", scandir)
        _issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert ("1 file could not be read or parsed, so what it declares was not checked: "
                "locked (directory that cannot be listed: Permission denied)") in skipped


class TestCopiesOfOnePackage:
    def test_every_copy_is_checked_and_the_copies_are_named(self, tmp_path):
        make_package(tmp_path / "src", installed=(), files={"launch/demo.launch.py": BROKEN_LAUNCH})
        make_package(tmp_path / "backup", installed=(), files={"launch/demo.launch.py": BROKEN_LAUNCH})
        issues, skipped, packages = checks.check_workspace(tmp_path)
        assert len(packages) == 2
        assert sorted(errors(issues)) == [("backup/demo/launch/demo.launch.py", "launch-executable"),
                                          ("src/demo/launch/demo.launch.py", "launch-executable")]
        assert skipped == ["package name 'demo' is used by 2 directories (src/demo, backup/demo): colcon "
                           "refuses a workspace with two packages of one name, and checks that find a package "
                           "or module by name were not decided for it"]

    def test_a_long_list_of_copies_is_shortened(self, tmp_path):
        archive(tmp_path, 7)
        note, = checks.check_workspace(tmp_path)[1]
        assert note.startswith("package name 'demo' is used by 7 directories (artifacts/run_000/demo, ")
        assert "artifacts/run_004/demo and 2 more)" in note


class TestPathsAndPlaces:
    def test_a_finding_names_its_file_from_the_workspace(self, tmp_path):
        source(tmp_path)
        issue, = [issue for issue in checks.check_workspace(tmp_path)[0] if issue["severity"] == "error"]
        assert issue["file"] == "src/demo/launch/demo.launch.py"

    def test_a_package_given_directly_keeps_its_own_name_in_paths(self, tmp_path):
        package = source(tmp_path)
        issue, = [issue for issue in checks.check_workspace(package)[0] if issue["severity"] == "error"]
        assert issue["file"] == "demo/launch/demo.launch.py"

    def test_a_workspace_inside_a_test_directory_is_still_checked(self, tmp_path):
        root = tmp_path / "test" / "ws"
        make_package(root / "src", depends=("rclpy",))
        issue, = checks.check_workspace(root)[0]
        assert issue["check"] == "dependencies" and "imports std_msgs" in issue["message"]


class TestQosScope:
    PUBLISHER = NODE.replace("self.sub = self.create_subscription(String, 'command', self.on_command, 10)",
                             "self.sub = None")

    def test_only_the_packages_found_are_compared(self, tmp_path):
        make_package(tmp_path / "src", files={"demo/driver.py": NODE})
        hidden = tmp_path / "notes" / "listener.py"  # not in a package: colcon would not build it
        hidden.parent.mkdir()
        hidden.write_text("from rclpy.qos import QoSProfile, ReliabilityPolicy\n"
                          "node.create_subscription(String, 'status', cb, "
                          "QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE))\n")
        packages = checks.find_packages(tmp_path)
        assert checks.check_qos(tmp_path, packages) == ([], [])

    def test_the_time_limit_covers_the_pairing(self, tmp_path, monkeypatch):
        make_package(tmp_path / "src", files={"demo/driver.py": NODE})
        packages = checks.find_packages(tmp_path)
        import qos_audit
        asked = []

        def expired(deadline):
            # every file is read in time; the time runs out while the endpoints are paired
            asked.append(sys._getframe(1).f_code.co_name)
            return asked[-1] == "pair_endpoints"

        monkeypatch.setattr(qos_audit, "_expired", expired)
        issues, skipped = checks.check_qos(tmp_path, packages, deadline=time.monotonic() + 60)
        assert issues == [] and skipped == [
            "time limit reached: QoS declarations were only partly compared, and none is reported"]
        assert "scan" in asked and "pair_endpoints" in asked


class TestFull:
    def big(self, root):
        files = {f"data/item_{number:03d}.yaml": "" for number in range(12)}
        files["zz_late/driver.py"] = NODE + "import cv_bridge\n"
        return make_package(root / "src", files=files)

    def test_the_file_limit_is_lifted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", 10)
        self.big(tmp_path)
        issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert issues == [] and skipped == ["demo: more than 10 files, not all were read"]
        issues, skipped, _packages = checks.check_workspace(tmp_path, full=True)
        assert [issue["check"] for issue in issues] == ["dependencies"] and skipped == []

    def test_the_package_limit_is_lifted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_PACKAGES", 2)
        for name in ("alpha", "beta", "gamma"):
            make_package(tmp_path, name=name)
        assert len(checks.check_workspace(tmp_path, full=True)[2]) == 3

    def test_exclusions_and_the_size_limit_still_apply(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", 10)
        self.big(tmp_path)
        assert checks.check_workspace(tmp_path, full=True, exclude=["src/demo/zz_late"])[0] == []
        monkeypatch.setattr(checks, "MAX_FILE_BYTES", 2048)
        (tmp_path / "src" / "demo" / "zz_late" / "driver.py").write_text(NODE + "import cv_bridge\n" + "#" * 4096)
        issues, skipped, _packages = checks.check_workspace(tmp_path, full=True)
        assert issues == []
        assert skipped == ["1 file could not be read or parsed, so what it declares was not checked: "
                           "src/demo/zz_late/driver.py (larger than 2 KiB)"]


class TestUnread:
    def test_files_that_do_not_parse_are_named(self, tmp_path):
        make_package(tmp_path / "src", files={
            "demo/broken.py": "def (:\n", "config/params.yaml": "a: [\n", "demo/latin.py": "x = 1\n"})
        (tmp_path / "src" / "demo" / "demo" / "latin.py").write_bytes(b"# \xe9\n")
        _issues, skipped, _packages = checks.check_workspace(tmp_path)
        note, = skipped
        assert note.startswith("2 files could not be read or parsed, so what they declare was not checked: ")
        assert "src/demo/demo/broken.py (Python that does not parse)" in note
        assert "src/demo/demo/latin.py (not valid UTF-8)" in note

    def test_a_long_list_is_shortened_in_the_note_and_given_whole_by_the_command(self, tmp_path, capsys):
        make_package(tmp_path / "src", files={f"demo/broken_{number}.py": "def (:\n" for number in range(7)})
        note, = checks.check_workspace(tmp_path)[1]
        assert note.startswith("7 files") and note.endswith(" and 2 more")
        assert checks.main([str(tmp_path)]) == 0
        out = capsys.readouterr().out
        assert out.count("[UNREAD] src/demo/demo/broken_") == 7
        assert checks.main([str(tmp_path), "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert len(report["unread"]) == 7 and report["unread"][0] == {
            "file": "src/demo/demo/broken_0.py", "reason": "Python that does not parse"}


class TestCommandLine:
    def test_exclude_and_not_searched(self, tmp_path, capsys):
        archive(tmp_path, 1)
        source(tmp_path)
        assert checks.main([str(tmp_path), "--exclude", "artifacts"]) == 1
        out = capsys.readouterr().out
        assert "Checked 1 package(s)" in out and "[NOT SEARCHED] artifacts/ (excluded)" in out
        checks.main([str(tmp_path), "--exclude", "artifacts", "--json"])
        report = json.loads(capsys.readouterr().out)
        assert report["not_searched"] == ["artifacts/ (excluded)"] and report["unread"] == []

    def test_full_flag(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(checks, "MAX_PACKAGES", 1)
        archive(tmp_path, 2)
        source(tmp_path)
        checks.main([str(tmp_path), "--full"])
        assert "Checked 3 package(s)" in capsys.readouterr().out


class TestFileLimitWithinOneDirectory:
    """The limit counts files, not directories: one directory can hold more than all of it."""

    def package(self, root):
        # 301 files in demo/: __init__.py, driver.py, 298 modules, and last the defect.
        files = {f"demo/item_{number:03d}.py": "VALUE = 1\n" for number in range(298)}
        files["demo/zz_late.py"] = "import go2_msgs\n"
        return make_package(root / "src", files=files)

    def test_the_301st_file_of_one_directory_is_not_read_and_that_is_said(self, tmp_path):
        package = self.package(tmp_path)
        assert len(list((package / "demo").iterdir())) == 301
        issues, skipped, (loaded,) = checks.check_workspace(tmp_path)
        assert loaded.truncated and len(loaded.files) == checks.MAX_FILES_PER_PACKAGE
        assert issues == [] and skipped == ["demo: more than 300 files, not all were read"]

    def test_full_reads_it(self, tmp_path):
        self.package(tmp_path)
        issues, skipped, (loaded,) = checks.check_workspace(tmp_path, full=True)
        assert not loaded.truncated and skipped == []
        issue, = issues
        assert issue["check"] == "dependencies" and "imports go2_msgs" in issue["message"]

    def test_exactly_the_limit_is_whole(self, tmp_path, monkeypatch):
        package = make_package(tmp_path)
        count = sum(1 for path in package.rglob("*") if path.is_file())
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", count)
        loaded, = checks.find_packages(tmp_path)
        assert not loaded.truncated and len(loaded.files) == count
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", count - 1)
        assert checks.find_packages(tmp_path)[0].truncated


class TestQosPairingWithinOneTopic:
    def test_a_crowded_topic_is_cut_at_the_deadline(self, tmp_path):
        import qos_audit
        lines = ["from std_msgs.msg import String", "def setup(node):"]
        lines += [f"    node.create_publisher(String, '/crowded', 10)  # {number}" for number in range(450)]
        lines += [f"    node.create_subscription(String, '/crowded', cb, 10)  # {number}"
                  for number in range(450)]
        (tmp_path / "crowd.py").write_text("\n".join(lines) + "\n")
        report = qos_audit.scan(tmp_path)
        assert len(report.pairs) == 450 * 450 and not report.cut_short
        report.pairs = []
        start = time.monotonic()
        qos_audit.pair_endpoints(report, deadline=start + 0.01)
        assert report.cut_short and len(report.pairs) < 450 * 450
        assert time.monotonic() - start < 0.5
