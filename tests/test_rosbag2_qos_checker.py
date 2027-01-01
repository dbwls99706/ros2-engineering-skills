"""Tests for rosbag2_qos_checker.py - rosbag2 QoS playback validation."""

import json
import math
import os
import subprocess
import sys

import pytest

from tests.timing import cpu_clock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from rosbag2_qos_checker import (
    _parse_yaml_qos, parse_metadata, check_playback_compatibility,
)
from qos_checker import (
    QoSProfile, Reliability, Durability, History, Liveliness, parse_qos_string,
)

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts",
                      "rosbag2_qos_checker.py")


def _write_yaml(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content)
    return str(path)


SAMPLE_METADATA = """\
rosbag2_bagfile_information:
  version: 8
  storage_identifier: sqlite3
  relative_file_paths:
    - bag_0.db3
  duration:
    nanoseconds: 5000000000
  starting_time:
    nanoseconds_since_epoch: 1000000000
  message_count: 100
  topics_with_message_count:
    - topic_metadata:
        name: /scan
        type: sensor_msgs/msg/LaserScan
        serialization_format: cdr
        offered_qos_profiles: |
          - reliability: best_effort
            durability: volatile
            history: keep_last
            depth: 5
      message_count: 50
    - topic_metadata:
        name: /map
        type: nav_msgs/msg/OccupancyGrid
        serialization_format: cdr
        offered_qos_profiles: |
          - reliability: reliable
            durability: transient_local
            history: keep_last
            depth: 1
      message_count: 1
"""

METADATA_NO_QOS = """\
rosbag2_bagfile_information:
  version: 8
  topics_with_message_count:
    - topic_metadata:
        name: /cmd_vel
        type: geometry_msgs/msg/Twist
        serialization_format: cdr
        offered_qos_profiles: ""
      message_count: 30
"""

METADATA_NUMERIC_QOS = """\
rosbag2_bagfile_information:
  version: 8
  topics_with_message_count:
    - topic_metadata:
        name: /odom
        type: nav_msgs/msg/Odometry
        serialization_format: cdr
        offered_qos_profiles: |
          - reliability: 1
            durability: 2
            history: 1
            depth: 10
      message_count: 100
"""


class TestParseYamlQoS:
    def test_basic_string_values(self):
        qos = _parse_yaml_qos({
            "reliability": "reliable",
            "durability": "volatile",
            "history": "keep_last",
            "depth": 10,
        }, "test")
        assert qos["reliability"].value == Reliability.RELIABLE
        assert qos["durability"].value == Durability.VOLATILE
        assert qos["history"].value == History.KEEP_LAST
        assert qos["depth"].value == 10
        assert qos.label == "test" and not qos.unreadable and not qos.empty

    def test_numeric_values(self):
        qos = _parse_yaml_qos({
            "reliability": 1,
            "durability": 1,
            "history": 2,
            "depth": 0,
        }, "num")
        assert qos["reliability"].value == Reliability.RELIABLE
        assert qos["durability"].value == Durability.TRANSIENT_LOCAL
        assert qos["history"].value == History.KEEP_ALL
        assert qos["reliability"].recorded == "reliable (1)"

    @pytest.mark.parametrize("change", [str.upper, str.title, " {} ".format, "{} ".format])
    def test_a_name_counts_only_as_rmw_writes_it(self, change):
        names = {"reliability": "best_effort", "durability": "volatile", "history": "keep_all",
                 "liveliness": "manual_by_topic"}
        exact = _parse_yaml_qos(names)
        other = _parse_yaml_qos({name: change(value) for name, value in names.items()})
        for name in names:
            assert exact[name].established
            assert not other[name].established and other[name].why == f"is not a {name} value"

    def test_nothing_is_filled_in_for_a_policy_that_is_not_recorded(self):
        qos = _parse_yaml_qos({})
        for name in ("reliability", "durability", "history", "liveliness", "depth",
                     "deadline", "lifespan", "liveliness_lease_duration"):
            assert not qos[name].established and qos[name].value is None
            assert qos[name].why == "is not recorded"
        assert qos.empty

    def test_a_profile_that_is_not_a_mapping_is_unreadable(self):
        for raw in ("reliable", 3, ["reliability"], None):
            qos = _parse_yaml_qos(raw)
            assert "not a mapping" in qos.unreadable
            assert not qos["reliability"].established

    # rmw numbers each policy on its own: 3 is UNKNOWN for reliability,
    # durability and history, and MANUAL_BY_TOPIC for liveliness.
    @pytest.mark.parametrize("policy, number, value", [
        ("reliability", 1, Reliability.RELIABLE),
        ("reliability", 2, Reliability.BEST_EFFORT),
        ("durability", 1, Durability.TRANSIENT_LOCAL),
        ("durability", 2, Durability.VOLATILE),
        ("history", 1, History.KEEP_LAST),
        ("history", 2, History.KEEP_ALL),
        ("liveliness", 1, Liveliness.AUTOMATIC),
        # Deprecated MANUAL_BY_NODE: like AUTOMATIC it does not satisfy a
        # MANUAL_BY_TOPIC subscriber.
        ("liveliness", 2, Liveliness.AUTOMATIC),
        ("liveliness", 3, Liveliness.MANUAL_BY_TOPIC),
    ])
    def test_numbers_that_say_what_was_offered(self, policy, number, value):
        read = _parse_yaml_qos({policy: number})[policy]
        assert read.established and read.value == value

    @pytest.mark.parametrize("policy, number, word", [
        ("reliability", 0, "system_default"), ("reliability", 3, "unknown"),
        ("reliability", 4, "best_available"),
        ("durability", 0, "system_default"), ("durability", 3, "unknown"),
        ("durability", 4, "best_available"),
        ("history", 0, "system_default"), ("history", 3, "unknown"),
        ("liveliness", 0, "system_default"), ("liveliness", 4, "unknown"),
        ("liveliness", 5, "best_available"),
    ])
    def test_numbers_that_do_not(self, policy, number, word):
        read = _parse_yaml_qos({policy: number})[policy]
        assert not read.established and read.value is None
        assert read.recorded == f"{word} ({number})"
        assert _parse_yaml_qos({policy: word})[policy].why == read.why

    @pytest.mark.parametrize("policy, raw", [
        ("reliability", 5), ("durability", 5), ("history", 4), ("liveliness", 6),
        ("reliability", -1), ("reliability", "invalid_value"), ("reliability", True),
        ("reliability", 1.0), ("durability", ["volatile"]), ("liveliness", None),
    ])
    def test_values_rmw_does_not_define(self, policy, raw):
        read = _parse_yaml_qos({policy: raw})[policy]
        assert not read.established and read.value is None and "is not" in read.why

    def test_a_damaged_policy_does_not_take_the_others_with_it(self):
        qos = _parse_yaml_qos({"reliability": "best_effort", "depth": "ten", "deadline": "soon"})
        assert qos["reliability"].value == Reliability.BEST_EFFORT
        assert not qos["depth"].established and not qos["deadline"].established


INFINITE = {"sec": 9223372036, "nsec": 854775807}
BEST_AVAILABLE = {"sec": 9223372036, "nsec": 854775806}


class TestDurations:
    """Durations are held in whole nanoseconds; five kinds are told apart."""

    def read(self, raw):
        return _parse_yaml_qos({"deadline": raw})["deadline"]

    @pytest.mark.parametrize("raw, nanoseconds, spelled", [
        ({"sec": 1, "nsec": 500_000_000}, 1_500_000_000, "1500 ms"),
        ({"sec": 0, "nanosec": 1_900_000}, 1_900_000, "1900000 ns"),
        (500_000_000, 500_000_000, "500 ms"),
        (100, 100, "100 ns"),
        (1_000_001, 1_000_001, "1000001 ns"),
        ({"sec": "1", "nsec": "0x10"}, 1_000_000_016, "1000000016 ns"),
    ])
    def test_finite(self, raw, nanoseconds, spelled):
        read = self.read(raw)
        assert read.established and read.value == nanoseconds and read.recorded == spelled

    @pytest.mark.parametrize("raw", [0, {"sec": 0, "nsec": 0}, {"sec": 0, "nanosec": 0}])
    def test_unspecified(self, raw):
        read = self.read(raw)
        assert read.established and read.value == 0 and read.recorded == "unspecified"

    @pytest.mark.parametrize("raw", [INFINITE, 9_223_372_036_854_775_807, {"sec": 2147483647, "nsec": 4294967295},
                                     {"sec": 2147483647, "nsec": 2147483647}])
    def test_infinite(self, raw):
        read = self.read(raw)
        assert read.established and read.value == math.inf and read.recorded == "infinite"

    @pytest.mark.parametrize("raw", [BEST_AVAILABLE, 9_223_372_036_854_775_806])
    def test_best_available_is_not_a_duration_the_publisher_offered(self, raw):
        read = self.read(raw)
        assert not read.established and read.recorded == "best_available"

    @pytest.mark.parametrize("raw", [
        "invalid", None, True, -1, 1.5, [1, 2], {}, {"sec": 1}, {"nsec": 5},
        {"sec": -1, "nsec": 0}, {"sec": 1, "nsec": -5}, {"sec": 1.0, "nsec": 0}, 5e6,
        {"sec": True, "nsec": 0}, {"sec": 9223372036, "nsec": 854775808},
    ])
    def test_damaged(self, raw):
        read = self.read(raw)
        assert not read.established and read.value is None and read.why == "is not a duration"

    def test_missing(self):
        read = _parse_yaml_qos({"reliability": "reliable"})["deadline"]
        assert not read.established and read.why == "is not recorded"

    def test_lifespan_and_lease_are_read_the_same_way(self):
        qos = _parse_yaml_qos({"lifespan": {"sec": 2, "nsec": 0},
                               "liveliness_lease_duration": INFINITE})
        assert qos["lifespan"].value == 2_000_000_000
        assert qos["liveliness_lease_duration"].value == math.inf

    @pytest.mark.parametrize("raw, good", [(10, True), (0, True), (-1, False), ("10", True),
                                           ("0x10", True), ("08", False),
                                           (True, False), (1.5, False), (10.0, False)])
    def test_depth(self, raw, good):
        assert _parse_yaml_qos({"depth": raw})["depth"].established is good

    @pytest.mark.parametrize("raw, value", [("10", 10), ("010", 8), ("0x10", 16), ("+7 ", 7), ("0", 0)])
    def test_a_number_in_quotes_is_read_like_one_without(self, raw, value):
        assert _parse_yaml_qos({"depth": raw})["depth"].value == value


class TestParseMetadata:
    def test_parse_sample_metadata(self, tmp_path):
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        topics = parse_metadata(path)
        assert len(topics) == 2
        assert topics[0]["topic"] == "/scan"
        assert len(topics[0]["qos_profiles"]) == 1
        assert topics[1]["topic"] == "/map"

    def test_parse_no_qos(self, tmp_path):
        path = _write_yaml(tmp_path, "metadata.yaml", METADATA_NO_QOS)
        topics = parse_metadata(path)
        assert len(topics) == 1
        assert len(topics[0]["qos_profiles"]) == 0

    def test_parse_numeric_qos(self, tmp_path):
        path = _write_yaml(tmp_path, "metadata.yaml", METADATA_NUMERIC_QOS)
        topics = parse_metadata(path)
        assert len(topics) == 1
        assert len(topics[0]["qos_profiles"]) == 1

    def test_nonexistent_file(self):
        with pytest.raises(SystemExit):
            parse_metadata("/nonexistent/metadata.yaml")

    def test_empty_yaml(self, tmp_path, capsys):
        path = _write_yaml(tmp_path, "metadata.yaml", "")
        with pytest.raises(SystemExit) as exc:
            parse_metadata(path)
        assert exc.value.code == 1
        assert "the file holds no document" in capsys.readouterr().err

    def test_explicit_empty_topic_list(self, tmp_path):
        path = _write_yaml(tmp_path, "metadata.yaml",
                           "rosbag2_bagfile_information:\n  topics_with_message_count: []\n")
        assert parse_metadata(path) == []


class TestCheckPlaybackCompatibility:
    def test_compatible_scan_topic(self):
        topics = [{
            "topic": "/scan",
            "type": "sensor_msgs/msg/LaserScan",
            "qos_profiles": [{
                "reliability": "best_effort",
                "durability": "volatile",
                "history": "keep_last",
                "depth": 5,
            }],
        }]
        sub = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE,
                         History.KEEP_LAST, 5)
        results = check_playback_compatibility(topics, sub)
        assert results["compatible_topics"] == 1
        assert results["incompatible_topics"] == 0

    def test_incompatible_reliability(self):
        topics = [{
            "topic": "/scan",
            "type": "sensor_msgs/msg/LaserScan",
            "qos_profiles": [{
                "reliability": "best_effort",
                "durability": "volatile",
                "history": "keep_last",
                "depth": 5,
            }],
        }]
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 5)
        results = check_playback_compatibility(topics, sub)
        assert results["incompatible_topics"] == 1

    def test_no_qos_produces_warning(self):
        topics = [{
            "topic": "/cmd_vel",
            "type": "geometry_msgs/msg/Twist",
            "qos_profiles": [],
        }]
        results = check_playback_compatibility(topics)
        assert results["compatible_topics"] == 0
        assert results["topics"][0]["verdict"] == "not_compared"
        assert len(results["warnings"]) > 0

    def test_transient_local_playback_warning(self):
        topics = [{
            "topic": "/map",
            "type": "nav_msgs/msg/OccupancyGrid",
            "qos_profiles": [{
                "reliability": "reliable",
                "durability": "transient_local",
                "history": "keep_last",
                "depth": 1,
            }],
        }]
        results = check_playback_compatibility(topics)
        topic = results["topics"][0]
        said = [w for w in topic["warnings"] if "TRANSIENT_LOCAL" in w]
        # Recorded is all the metadata establishes: what the player offers,
        # and so what a late subscriber receives, is not promised.
        assert len(said) == 1 and "was recorded" in said[0]
        assert "depends on the profile the player chooses" in said[0]
        assert "same durability" not in said[0] and "will receive" not in said[0]

    def test_without_a_subscriber_nothing_is_compared_or_counted(self):
        topics = [{
            "topic": "/scan",
            "type": "sensor_msgs/msg/LaserScan",
            "qos_profiles": [{
                "reliability": "best_effort",
                "durability": "volatile",
                "history": "keep_last",
                "depth": 5,
            }],
        }]
        results = check_playback_compatibility(topics, None)
        assert results["compared"] is False
        assert (results["compatible_topics"], results["incompatible_topics"],
                results["inconclusive_topics"]) == (0, 0, 0)
        topic = results["topics"][0]
        assert topic["verdict"] == "not_compared" and topic["inconclusive"] == []
        assert topic["profiles"][0]["reliability"] == "best_effort"

    def test_multiple_topics(self):
        topics = [
            {
                "topic": "/scan",
                "type": "sensor_msgs/msg/LaserScan",
                "qos_profiles": [{"reliability": "best_effort",
                                  "durability": "volatile",
                                  "history": "keep_last", "depth": 5}],
            },
            {
                "topic": "/map",
                "type": "nav_msgs/msg/OccupancyGrid",
                "qos_profiles": [{"reliability": "reliable",
                                  "durability": "transient_local",
                                  "history": "keep_last", "depth": 1}],
            },
        ]
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 10)
        results = check_playback_compatibility(topics, sub)
        assert results["total_topics"] == 2


class TestMainDirect:
    """Test main() directly for coverage (subprocess doesn't count)."""

    def test_main_basic(self, tmp_path, monkeypatch):
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        monkeypatch.setattr("sys.argv", ["rosbag2_qos_checker.py", path])
        from rosbag2_qos_checker import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0

    def test_main_json(self, tmp_path, monkeypatch, capsys):
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        monkeypatch.setattr("sys.argv",
                            ["rosbag2_qos_checker.py", path, "--json"])
        from rosbag2_qos_checker import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        data = json.loads(capsys.readouterr().out)
        assert "topics" in data

    def test_main_with_sub(self, tmp_path, monkeypatch):
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        monkeypatch.setattr("sys.argv",
                            ["rosbag2_qos_checker.py", path,
                             "--sub", "reliable,volatile,keep_last,10"])
        from rosbag2_qos_checker import main
        with pytest.raises(SystemExit) as exc:
            main()
        # /scan is best_effort, sub is reliable → incompatible → exit 1
        assert exc.value.code == 1

    def test_main_text_output_incompatible(self, tmp_path, monkeypatch, capsys):
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        monkeypatch.setattr("sys.argv",
                            ["rosbag2_qos_checker.py", path,
                             "--sub", "reliable,volatile,keep_last,10"])
        from rosbag2_qos_checker import main
        with pytest.raises(SystemExit):
            main()
        out = capsys.readouterr().out
        assert "INCOMPATIBLE" in out
        assert "Summary:" in out

    def test_main_text_output_with_warnings(self, tmp_path, monkeypatch, capsys):
        path = _write_yaml(tmp_path, "metadata.yaml", METADATA_NO_QOS)
        monkeypatch.setattr("sys.argv", ["rosbag2_qos_checker.py", path])
        from rosbag2_qos_checker import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "global warning" in out or "WARN" in out or "topic(s)" in out

    def test_main_version(self, monkeypatch):
        monkeypatch.setattr("sys.argv",
                            ["rosbag2_qos_checker.py", "--version"])
        from rosbag2_qos_checker import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0


class TestEdgeCases:
    """Cover remaining edge-case branches."""

    def test_parse_yaml_qos_does_not_guess_an_unknown_reliability(self):
        """An unrecognised reliability is not read as RELIABLE."""
        result = _parse_yaml_qos({"reliability": "invalid_value"})
        assert not result["reliability"].established
        assert result["reliability"].recorded == "invalid_value"

    def test_one_profile_that_is_in_no_list(self, tmp_path):
        """rosbag2 refuses it: "bad conversion"."""
        content = """\
rosbag2_bagfile_information:
  version: 8
  topics_with_message_count:
    - topic_metadata:
        name: /test
        type: std_msgs/msg/String
        serialization_format: cdr
        offered_qos_profiles:
          reliability: reliable
          durability: volatile
          history: keep_last
          depth: 1
      message_count: 10
"""
        path = _write_yaml(tmp_path, "metadata.yaml", content)
        topic, = parse_metadata(path)
        assert topic["qos_profiles"] == [] and "is one mapping" in topic["qos_error"]

    def test_parse_metadata_alternative_format(self, tmp_path):
        """Cover branch: no rosbag2_bagfile_information key."""
        content = """\
topics_with_message_count:
  - topic_metadata:
      name: /alt
      type: std_msgs/msg/String
      serialization_format: cdr
      offered_qos_profiles: ""
    message_count: 5
"""
        path = _write_yaml(tmp_path, "metadata.yaml", content)
        topics = parse_metadata(path)
        assert len(topics) == 1
        assert topics[0]["topic"] == "/alt"

    def test_a_string_with_one_profile_that_is_in_no_list(self, tmp_path):
        content = """\
rosbag2_bagfile_information:
  version: 8
  topics_with_message_count:
    - topic_metadata:
        name: /single
        type: std_msgs/msg/String
        serialization_format: cdr
        offered_qos_profiles: |
          reliability: reliable
          durability: volatile
          history: keep_last
          depth: 1
      message_count: 10
"""
        path = _write_yaml(tmp_path, "metadata.yaml", content)
        topic, = parse_metadata(path)
        assert topic["qos_profiles"] == [] and "is one mapping" in topic["qos_error"]


class TestCLI:
    def test_a_path_longer_than_a_file_name_is_not_found(self, tmp_path):
        result = subprocess.run([sys.executable, SCRIPT, str(tmp_path / ("a" * 300))], capture_output=True, text=True)
        assert result.returncode == 1 and result.stderr.startswith("Error: File not found"), result.stderr

    def test_basic_run(self, tmp_path):
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        result = subprocess.run(
            [sys.executable, SCRIPT, path],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        assert "topic(s)" in result.stdout

    def test_json_output(self, tmp_path):
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        result = subprocess.run(
            [sys.executable, SCRIPT, path, "--json"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert "topics" in data
        assert data["total_topics"] == 2

    def test_with_subscriber_qos(self, tmp_path):
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        result = subprocess.run(
            [sys.executable, SCRIPT, path,
             "--sub", "reliable,volatile,keep_last,10"],
            capture_output=True, text=True,
        )
        # /scan is best_effort, sub is reliable → incompatible
        assert result.returncode != 0

    def test_version(self):
        result = subprocess.run(
            [sys.executable, SCRIPT, "--version"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        import rosbag2_qos_checker
        assert result.stdout.split() == ["rosbag2_qos_checker.py", rosbag2_qos_checker.__version__]

    def test_shorthand_subscriber_qos(self, tmp_path):
        """Test that --sub accepts shorthand like 'reliable'."""
        path = _write_yaml(tmp_path, "metadata.yaml", SAMPLE_METADATA)
        result = subprocess.run(
            [sys.executable, SCRIPT, path, "--sub", "reliable"],
            capture_output=True, text=True,
        )
        # /scan is best_effort, sub=reliable → incompatible
        assert result.returncode != 0

    def test_shorthand_best_effort_compatible(self, tmp_path):
        """Test that --sub best_effort is compatible with best_effort recorded."""
        path = _write_yaml(tmp_path, "metadata.yaml", METADATA_NUMERIC_QOS)
        result = subprocess.run(
            [sys.executable, SCRIPT, path, "--sub", "reliable"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0


class TestMetadataInput:
    WRAPPED = (
        "rosbag2_bagfile_information:\n"
        "  topics_with_message_count:\n"
        "    - topic_metadata:\n"
        "        name: /라이다/scan\n"
        "        type: sensor_msgs/msg/LaserScan\n"
        "        offered_qos_profiles: \"- reliability: 2\\n  durability: 2\"\n"
        "      message_count: 1\n")
    UNWRAPPED = (
        "topics_with_message_count:\n"
        "  - topic_metadata:\n"
        "      name: /scan\n"
        "      type: sensor_msgs/msg/LaserScan\n"
        "      offered_qos_profiles: ''\n"
        "    message_count: 1\n")

    def _run(self, *args, env=None):
        return subprocess.run([sys.executable, SCRIPT, *map(str, args)],
                              capture_output=True, text=True, env=env)

    def test_bag_directory_is_accepted(self, tmp_path):
        (tmp_path / "metadata.yaml").write_text(self.WRAPPED, encoding="utf-8")
        result = self._run(tmp_path, "--json")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["total_topics"] == 1

    @pytest.mark.parametrize("text", [
        "rosbag2_bagfile_information:\n  topics_with_message_count: []\n",
        "topics_with_message_count: []\n",
    ])
    def test_an_explicit_empty_topic_list_is_an_empty_bag(self, tmp_path, text):
        meta = tmp_path / "metadata.yaml"
        meta.write_text(text, encoding="utf-8")
        result = self._run(meta, "--json")
        assert result.returncode == 0, (text, result.stderr)
        assert json.loads(result.stdout)["total_topics"] == 0

    def test_both_metadata_layouts_parse(self, tmp_path):
        for text in (self.WRAPPED, self.UNWRAPPED):
            meta = tmp_path / "metadata.yaml"
            meta.write_text(text, encoding="utf-8")
            result = self._run(meta, "--json")
            assert result.returncode == 0, (text, result.stderr)
            assert json.loads(result.stdout)["total_topics"] == 1

    def test_utf8_metadata_is_read_independently_of_the_locale(self, tmp_path):
        meta = tmp_path / "metadata.yaml"
        meta.write_text(self.WRAPPED, encoding="utf-8")
        env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}
        result = self._run(meta, "--json", env=env)
        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr

    def test_invalid_yaml_is_an_error_message_not_a_traceback(self, tmp_path):
        meta = tmp_path / "metadata.yaml"
        meta.write_text("a: [unclosed\n", encoding="utf-8")
        result = self._run(meta)
        assert result.returncode == 1
        assert "not valid YAML" in result.stderr and "Traceback" not in result.stderr

    @pytest.mark.parametrize("text", [
        "- a\n- b\n",
        "just a string\n",
        "rosbag2_bagfile_information: 3\n",
        "topics_with_message_count: 'x'\n",
        # Neither a list that is left out nor one that is mistyped is "no
        # topics": none of these may read as an empty, passing bag.
        "",
        "# nothing recorded\n",
        "{}\n",
        "version: 4\n",
        "rosbag2_bagfile_information: {}\n",
        "rosbag2_bagfile_information:\n  version: 4\n",
        "topics_with_message_count: null\n",
        "topics_with_message_count: ''\n",
        "topics_with_message_count: {}\n",
        "topics_with_message_count: 0\n",
        "topics_with_message_count: false\n",
        "rosbag2_bagfile_information:\n  topics_with_message_count: null\n",
        "topics_with_message_count:\n  - just_a_string\n",
        "topics_with_message_count:\n  - topic_metadata: 7\n",
    ])
    def test_malformed_structure_is_an_error_not_a_partial_result(self, tmp_path, text):
        # Skipping a bad entry would let --json report fewer topics than the
        # bag holds with exit 0.
        meta = tmp_path / "metadata.yaml"
        meta.write_text(text, encoding="utf-8")
        result = self._run(meta, "--json")
        assert result.returncode == 1, result.stdout
        assert "not rosbag2 metadata" in result.stderr and "Traceback" not in result.stderr
        assert result.stdout == ""


def _topic(*profiles, error=""):
    return [{"topic": "/sample", "type": "sensor_msgs/msg/LaserScan",
             "qos_profiles": list(profiles), "qos_error": error}]


def _verdict(sub, *profiles, error=""):
    results = check_playback_compatibility(_topic(*profiles, error=error),
                                           parse_qos_string(sub, "Subscriber"))
    topic = results["topics"][0]
    counts = (results["compatible_topics"], results["incompatible_topics"],
              results["inconclusive_topics"])
    assert counts == {"compatible": (1, 0, 0), "incompatible": (0, 1, 0),
                      "inconclusive": (0, 0, 1)}[topic["verdict"]]
    assert results["compared"] is True
    return topic


WEAKEST = "best_effort,volatile,keep_last,10"
DEADLINE_5MS = "best_effort,volatile,keep_last,10,5,0,automatic,0"
LEASE_5MS = "best_effort,volatile,keep_last,10,0,0,automatic,5"
MANUAL = "best_effort,volatile,keep_last,10,0,0,manual_by_topic,0"


class TestVerdicts:
    """Three directions: established and matching, established and not
    matching, and not established where the policy decides the answer."""

    @pytest.mark.parametrize("value", ["reliable", 1])
    def test_established_and_matching_is_compatible(self, value):
        topic = _verdict("reliable", {"reliability": value})
        assert topic["verdict"] == "compatible"
        assert topic["issues"] == [] and topic["inconclusive"] == []

    @pytest.mark.parametrize("value", ["best_effort", 2])
    def test_established_and_not_matching_is_incompatible(self, value):
        topic = _verdict("reliable", {"reliability": value})
        assert topic["verdict"] == "incompatible"
        assert len(topic["issues"]) == 1 and "RELIABILITY" in topic["issues"][0]

    @pytest.mark.parametrize("value", ["unknown", "system_default", "best_available",
                                       0, 3, 4, 7, "invalid_value", None])
    def test_not_established_is_inconclusive(self, value):
        topic = _verdict("reliable", {"reliability": value, "durability": "volatile"})
        assert topic["verdict"] == "inconclusive" and topic["issues"] == []
        (entry,) = topic["inconclusive"]
        assert entry["profile"] == 0 and entry["policy"] == "reliability"
        assert "a RELIABLE subscriber connects only to a RELIABLE publisher" in entry["reason"]

    def test_a_policy_that_is_left_out_is_inconclusive(self):
        topic = _verdict("reliable", {"durability": "volatile"})
        assert topic["verdict"] == "inconclusive"
        assert topic["inconclusive"][0]["recorded"] == "(not recorded)"

    @pytest.mark.parametrize("profile", [
        {"reliability": "unknown", "durability": "volatile"},
        {"reliability": 0, "durability": 3, "liveliness": 4, "deadline": BEST_AVAILABLE,
         "liveliness_lease_duration": "soon"},
        {"durability": "volatile"},
        {"history": 3, "depth": 0, "reliability": 2, "durability": 2},
    ])
    def test_a_policy_that_cannot_change_the_answer_does_not_make_it_inconclusive(self, profile):
        """A BEST_EFFORT, VOLATILE, AUTOMATIC subscriber without deadline or
        lease matches whatever the publisher offered."""
        topic = _verdict(WEAKEST, profile)
        assert topic["verdict"] == "compatible" and topic["inconclusive"] == []

    @pytest.mark.parametrize("sub, policy, good, bad, unsettled", [
        ("reliable,transient_local,keep_last,1", "durability", "transient_local", "volatile", 3),
        ("reliable,transient_local,keep_last,1", "durability", 1, 2, 4),
        (MANUAL, "liveliness", "manual_by_topic", "automatic", "unknown"),
        (MANUAL, "liveliness", 3, 1, 4),
        (MANUAL, "liveliness", 3, 2, 5),
    ])
    def test_durability_and_liveliness_the_same_three_ways(self, sub, policy, good, bad, unsettled):
        base = {"reliability": "reliable"}
        assert _verdict(sub, {**base, policy: good})["verdict"] == "compatible"
        assert _verdict(sub, {**base, policy: bad})["verdict"] == "incompatible"
        topic = _verdict(sub, {**base, policy: unsettled})
        assert topic["verdict"] == "inconclusive"
        assert [entry["policy"] for entry in topic["inconclusive"]] == [policy]

    def test_an_established_mismatch_stands_when_another_profile_is_inconclusive(self):
        topic = _verdict("reliable", {"reliability": "best_effort"}, {"reliability": "unknown"})
        assert topic["verdict"] == "incompatible" and len(topic["issues"]) == 1
        assert [entry["profile"] for entry in topic["inconclusive"]] == [1]

    def test_an_established_mismatch_stands_when_another_policy_of_the_profile_is_damaged(self):
        topic = _verdict("reliable,volatile,keep_last,10,5,0,automatic,0",
                         {"reliability": "best_effort", "deadline": "soon"})
        assert topic["verdict"] == "incompatible"
        assert len(topic["issues"]) == 1 and "RELIABILITY" in topic["issues"][0]
        assert [entry["policy"] for entry in topic["inconclusive"]] == ["deadline"]

    def test_every_profile_must_be_established_for_compatible(self):
        topic = _verdict("reliable", {"reliability": "reliable"}, {"reliability": "unknown"})
        assert topic["verdict"] == "inconclusive"
        assert _verdict("reliable", {"reliability": "reliable"},
                        {"reliability": 1})["verdict"] == "compatible"

    @pytest.mark.parametrize("sub", ["reliable", WEAKEST])
    def test_no_profile_is_inconclusive_whatever_the_subscriber(self, sub):
        topic = _verdict(sub)
        assert topic["verdict"] == "inconclusive"
        assert "no QoS profile is recorded" in topic["inconclusive"][0]["reason"]

    @pytest.mark.parametrize("sub", ["reliable", WEAKEST])
    @pytest.mark.parametrize("profile", [{}, {"history": "keep_last", "depth": 10},
                                         {"avoid_ros_namespace_conventions": False}])
    def test_a_profile_without_a_deciding_policy_is_inconclusive_whatever_the_subscriber(
            self, sub, profile):
        topic = _verdict(sub, profile)
        assert topic["verdict"] == "inconclusive"
        (entry,) = topic["inconclusive"]
        assert entry["policy"] is None and "records none of" in entry["reason"]

    @pytest.mark.parametrize("sub", ["reliable", WEAKEST])
    def test_an_entry_that_is_not_a_profile_is_inconclusive(self, sub):
        topic = _verdict(sub, "reliable")
        assert topic["verdict"] == "inconclusive"
        assert "is not a mapping" in topic["inconclusive"][0]["reason"]

    def test_recorded_qos_that_could_not_be_read_keeps_its_reason(self):
        topic = _verdict(WEAKEST, error="offered_qos_profiles is not valid YAML: boom")
        assert topic["verdict"] == "inconclusive"
        assert "could not be read: offered_qos_profiles is not valid YAML: boom" in (
            topic["inconclusive"][0]["reason"])
        assert "rosbag2 will use default QoS" not in " ".join(topic["warnings"])


class TestDeadlineAndLease:
    """Offered <= requested, in whole nanoseconds. An explicit unspecified
    deadline is an answer; a missing one is not."""

    @pytest.mark.parametrize("sub, key", [(DEADLINE_5MS, "deadline"),
                                          (LEASE_5MS, "liveliness_lease_duration")])
    @pytest.mark.parametrize("raw, verdict", [
        ({"sec": 0, "nsec": 5_000_000}, "compatible"),
        ({"sec": 0, "nsec": 4_999_999}, "compatible"),
        (1, "compatible"),
        ({"sec": 0, "nsec": 5_000_001}, "incompatible"),
        ({"sec": 1, "nsec": 0}, "incompatible"),
        ({"sec": 0, "nsec": 0}, "incompatible"),
        (0, "incompatible"),
        (INFINITE, "incompatible"),
        (BEST_AVAILABLE, "inconclusive"),
        ("soon", "inconclusive"),
        ({"sec": 1}, "inconclusive"),
    ])
    def test_when_the_subscriber_requests_one(self, sub, key, raw, verdict):
        topic = _verdict(sub, {"reliability": "reliable", key: raw})
        assert topic["verdict"] == verdict
        if verdict == "incompatible":
            assert len(topic["issues"]) == 1 and "offered <= requested" in topic["issues"][0]
        if verdict == "inconclusive":
            assert [entry["policy"] for entry in topic["inconclusive"]] == [key]

    @pytest.mark.parametrize("sub, key", [(DEADLINE_5MS, "deadline"),
                                          (LEASE_5MS, "liveliness_lease_duration")])
    def test_a_missing_one_is_inconclusive_where_an_unspecified_one_is_incompatible(self, sub, key):
        assert _verdict(sub, {"reliability": "reliable"})["verdict"] == "inconclusive"
        assert _verdict(sub, {"reliability": "reliable",
                              key: {"sec": 0, "nsec": 0}})["verdict"] == "incompatible"

    @pytest.mark.parametrize("key", ["deadline", "liveliness_lease_duration"])
    @pytest.mark.parametrize("raw", [{"sec": 0, "nsec": 5_000_001}, {"sec": 0, "nsec": 0}, INFINITE,
                                     BEST_AVAILABLE, "soon", None])
    def test_when_the_subscriber_requests_none_it_does_not_decide(self, key, raw):
        profile = {"reliability": "reliable"}
        if raw is not None:
            profile[key] = raw
        topic = _verdict("reliable", profile)
        assert topic["verdict"] == "compatible" and topic["inconclusive"] == []

    def test_a_deadline_of_1_9_ms_does_not_satisfy_a_request_of_1_ms(self):
        topic = _verdict("reliable,volatile,keep_last,10,1,0,automatic,0",
                         {"reliability": "reliable", "deadline": 1_900_000})
        assert topic["verdict"] == "incompatible"
        assert "1900000 ns" in topic["issues"][0] and "1 ms" in topic["issues"][0]

    def test_a_short_lifespan_is_warned_of_and_does_not_decide(self):
        topic = _verdict(DEADLINE_5MS, {"reliability": "reliable", "deadline": 1_000_000,
                                        "lifespan": 2_000_000})
        assert topic["verdict"] == "compatible"
        assert any("lifespan (2 ms) is shorter" in text for text in topic["warnings"])
        for lifespan in (INFINITE, 0, 9_000_000, "soon"):
            quiet = _verdict(DEADLINE_5MS, {"reliability": "reliable", "deadline": 1_000_000,
                                            "lifespan": lifespan})
            assert not any("lifespan" in text for text in quiet["warnings"])


class TestWhatIsSaidBesidesTheVerdict:
    def test_a_warning_is_made_only_of_what_is_established(self):
        """Humble records history as unknown and depth 0: that is no
        KEEP_LAST depth-0 publisher."""
        humble = {"history": 3, "depth": 0, "reliability": 1, "durability": 2,
                  "deadline": INFINITE, "lifespan": INFINITE, "liveliness": 1,
                  "liveliness_lease_duration": INFINITE, "avoid_ros_namespace_conventions": False}
        topic = _verdict("reliable,volatile,keep_last,10", humble)
        assert topic["verdict"] == "compatible" and topic["warnings"] == []
        known = _verdict("reliable,volatile,keep_last,10", {**humble, "history": 1})
        assert any("depth=0" in text for text in known["warnings"])

    def test_a_warning_that_does_not_depend_on_the_unknown_policy_is_kept(self):
        topic = _verdict("best_effort,volatile,keep_last,1",
                         {"reliability": "reliable", "durability": "unknown"})
        assert any("Publisher is RELIABLE but subscriber is BEST_EFFORT" in text
                   for text in topic["warnings"])
        assert any("Subscriber depth is 1" in text for text in topic["warnings"])
        assert not any("TRANSIENT_LOCAL" in text for text in topic["warnings"])

    @pytest.mark.parametrize("reliability", ["reliable", "best_effort", "system_default", "unknown"])
    def test_the_note_on_the_last_sample_does_not_send_the_user_to_a_pair_without_data(self, reliability):
        profile = {"reliability": reliability, "durability": "transient_local"}
        topic = _verdict("best_effort,transient_local,keep_last,1", profile)
        note, = [text for text in topic["warnings"] if "does not receive the last sample" in text]
        assert "the publisher has to offer RELIABLE and the subscriber has to request it" in note

    def test_profiles_that_differ_are_said_to_leave_the_player_its_default(self):
        topic = _verdict(WEAKEST, {"reliability": "reliable", "durability": "volatile"},
                         {"reliability": "best_effort", "durability": "volatile"})
        (said,) = [text for text in topic["warnings"] if "different QoS" in text]
        assert "(reliability)" in said and "default publisher profile" in said
        assert "QoS override" in said and "ros2 topic info -v" in said

    @pytest.mark.parametrize("second", [
        {"reliability": 1, "durability": "volatile"},
        # The player leaves history, depth and lifespan out of the comparison.
        {"reliability": "reliable", "durability": "volatile", "history": "keep_all",
         "depth": 50, "lifespan": 5},
    ])
    def test_profiles_that_agree_in_what_the_player_compares_are_not(self, second):
        topic = _verdict(WEAKEST, {"reliability": "reliable", "durability": "volatile"}, second)
        assert not any("different QoS" in text for text in topic["warnings"])

    def test_the_same_sentence_is_said_once_for_a_topic(self):
        profile = {"reliability": "best_effort", "durability": "transient_local"}
        topic = _verdict("reliable", profile, dict(profile))
        assert len(topic["issues"]) == 1
        assert len([text for text in topic["warnings"] if "TRANSIENT_LOCAL publisher" in text]) == 1

    def test_without_a_subscriber_a_profile_that_says_nothing_is_pointed_out(self):
        results = check_playback_compatibility(_topic({}, "x", {"reliability": "reliable"}))
        topic = results["topics"][0]
        assert topic["verdict"] == "not_compared" and topic["inconclusive"] == []
        assert [text for text in topic["warnings"] if "Could not read" in text] == [
            "Could not read QoS profile #0.", "Could not read QoS profile #1."]


class TestParseMetadataKeepsTheReason:
    def parse(self, tmp_path, qos_line):
        text = ("rosbag2_bagfile_information:\n  topics_with_message_count:\n"
                "    - topic_metadata:\n        name: /t\n        type: x/msg/Y\n"
                f"        offered_qos_profiles: {qos_line}\n      message_count: 1\n")
        return parse_metadata(_write_yaml(tmp_path, "metadata.yaml", text))[0]

    @pytest.mark.parametrize("line", ['""', "''", "[]", '"[]"', "'[ ]'"])
    def test_an_empty_recording_is_not_an_error(self, tmp_path, line):
        topic = self.parse(tmp_path, line)
        assert topic["qos_profiles"] == [] and topic["qos_error"] == ""

    # rosbag2 takes an empty string as an empty list at once and decodes every
    # other string as a YAML sequence: what the string holds after it is
    # loaded does not make the recording an empty one.
    @pytest.mark.parametrize("line", ['"null"', "'~'", '"   "', "'# x'", "'---'", '"\\n"'])
    def test_a_string_that_holds_nothing_is_not_an_empty_recording(self, tmp_path, line):
        topic = self.parse(tmp_path, line)
        assert topic["qos_profiles"] == []
        assert topic["qos_error"] == (
            "offered_qos_profiles is a non-empty string that holds no list of profiles")

    @pytest.mark.parametrize("line", ["\"''\"", "'\"\"'"])
    def test_a_string_that_holds_an_empty_string_is_not_an_empty_recording(self, tmp_path, line):
        topic = self.parse(tmp_path, line)
        assert topic["qos_profiles"] == []
        assert "neither a list of profiles nor a profile" in topic["qos_error"]

    @pytest.mark.parametrize("line", ["~", "null", ""])
    def test_null_is_not_an_empty_recording(self, tmp_path, line):
        topic = self.parse(tmp_path, line)
        assert topic["qos_profiles"] == []
        assert topic["qos_error"] == "offered_qos_profiles is null"

    def without_the_entry(self, tmp_path, version_line):
        text = (f"rosbag2_bagfile_information:\n{version_line}  topics_with_message_count:\n"
                "    - topic_metadata:\n        name: /t\n        type: x/msg/Y\n"
                "      message_count: 1\n")
        return parse_metadata(_write_yaml(tmp_path, "metadata.yaml", text))[0]

    @pytest.mark.parametrize("version", ["4", "8", "9", "true", "'4'", "3.0", "~", "[3]"])
    def test_an_entry_left_out_is_not_an_empty_recording(self, tmp_path, version):
        topic = self.without_the_entry(tmp_path, f"  version: {version}\n")
        assert topic["qos_profiles"] == []
        assert topic["qos_error"] == ("the topic has no offered_qos_profiles entry, which "
                                      "rosbag2 reads from metadata version 4 on")

    def test_an_entry_left_out_without_a_version_is_not_an_empty_recording(self, tmp_path):
        topic = self.without_the_entry(tmp_path, "")
        assert "has no offered_qos_profiles entry" in topic["qos_error"]

    @pytest.mark.parametrize("version", ["1", "3", "0", "'3'"])
    def test_metadata_older_than_recorded_qos_has_no_entry_to_read(self, tmp_path, version):
        topic = self.without_the_entry(tmp_path, f"  version: {version}\n")
        assert topic["qos_profiles"] == [] and topic["qos_error"] == ""

    def test_a_string_that_is_not_yaml_is_kept_apart_from_an_empty_one(self, tmp_path):
        topic = self.parse(tmp_path, '"- [unclosed"')
        assert topic["qos_profiles"] == []
        assert topic["qos_error"].startswith("offered_qos_profiles is not valid YAML")

    @pytest.mark.parametrize("line", ['"- reliability: !!bool maybe"', '"- deadline: !!timestamp x"'])
    def test_offered_qos_string_value_cannot_build_sets_qos_error(self, tmp_path, line):
        topic = self.parse(tmp_path, line)
        assert topic["qos_profiles"] == []
        assert topic["qos_error"].startswith(
            "offered_qos_profiles is not valid YAML: YAML value that cannot be read (line 1): ")

    @pytest.mark.parametrize("line", ['"reliable"', "5", "true", '"5"'])
    def test_a_value_that_holds_no_profile(self, tmp_path, line):
        topic = self.parse(tmp_path, line)
        assert topic["qos_profiles"] == []
        assert "neither a list of profiles nor a profile" in topic["qos_error"]

    def test_readable_profiles_carry_no_error(self, tmp_path):
        topic = self.parse(tmp_path, '"- reliability: 1\\n  durability: 2"')
        assert topic["qos_profiles"] == [{"reliability": 1, "durability": 2}]
        assert topic["qos_error"] == ""


def _run(tmp_path, profiles, *args):
    meta = {"name": "/sample", "type": "sensor_msgs/msg/LaserScan",
            "offered_qos_profiles": profiles}
    path = tmp_path / "metadata.yaml"
    path.write_text(json.dumps({"rosbag2_bagfile_information": {
        "topics_with_message_count": [{"topic_metadata": meta, "message_count": 1}]}}))
    return subprocess.run([sys.executable, SCRIPT, str(path), *args],
                          capture_output=True, text=True)


class TestExitAndOutput:
    @pytest.mark.parametrize("profiles, verdict, plain, strict", [
        ([{"reliability": "reliable"}], "compatible", 0, 0),
        ([{"reliability": "best_effort"}], "incompatible", 1, 1),
        ([{"reliability": "unknown"}], "inconclusive", 0, 1),
        ([{"reliability": "system_default"}], "inconclusive", 0, 1),
        ([{"reliability": 0}], "inconclusive", 0, 1),
        ([{"reliability": 4}], "inconclusive", 0, 1),
        ([], "inconclusive", 0, 1),
        ([{}], "inconclusive", 0, 1),
        ("- [unclosed", "inconclusive", 0, 1),
        ([{"reliability": "best_effort"}, {"reliability": "unknown"}], "incompatible", 1, 1),
    ])
    def test_exit_status_and_json(self, tmp_path, profiles, verdict, plain, strict):
        result = _run(tmp_path, profiles, "--sub", "reliable", "--json")
        data = json.loads(result.stdout)
        assert result.returncode == plain
        assert data["compared"] is True and data["topics"][0]["verdict"] == verdict
        assert data[f"{verdict}_topics"] == 1
        assert (data["compatible_topics"] + data["incompatible_topics"]
                + data["inconclusive_topics"]) == data["total_topics"] == 1
        assert _run(tmp_path, profiles, "--sub", "reliable", "--strict").returncode == strict

    def test_text_says_inconclusive_with_the_topic_and_the_reason(self, tmp_path):
        out = _run(tmp_path, [{"reliability": "unknown", "durability": "volatile"}],
                   "--sub", "reliable").stdout
        assert "[INCONCLUSIVE] /sample" in out
        assert "[UNKNOWN] profile #0: reliability `unknown` does not say" in out
        assert "#0: reliability=unknown, durability=volatile" in out
        assert "Summary: 0 compatible, 0 incompatible, 1 inconclusive" in out
        assert "Scope: the QoS recorded for each publisher" in out

    def test_text_keeps_the_error_beside_what_is_unknown(self, tmp_path):
        out = _run(tmp_path, [{"reliability": "best_effort"}, {"reliability": "unknown"}],
                   "--sub", "reliable").stdout
        assert "[INCOMPATIBLE] /sample" in out and "[ERROR] INCOMPATIBLE RELIABILITY" in out
        assert "[UNKNOWN] profile #1" in out
        assert "Summary: 0 compatible, 1 incompatible, 0 inconclusive" in out

    def test_without_a_subscriber_the_profiles_are_listed_and_nothing_is_counted(self, tmp_path):
        result = _run(tmp_path, [{"reliability": "unknown"}, {}])
        assert result.returncode == 0
        assert "[LISTED] /sample" in result.stdout and "#1: no policy recorded" in result.stdout
        assert "1 topic(s) listed" in result.stdout and "nothing was compared" in result.stdout
        assert "compatible," not in result.stdout and "Scope:" not in result.stdout
        data = json.loads(_run(tmp_path, [{"reliability": "unknown"}], "--json").stdout)
        assert data["compared"] is False
        assert (data["compatible_topics"], data["incompatible_topics"],
                data["inconclusive_topics"]) == (0, 0, 0)
        assert data["topics"][0]["verdict"] == "not_compared"

    def test_strict_needs_a_subscriber(self, tmp_path):
        result = _run(tmp_path, [{"reliability": "reliable"}], "--strict")
        assert result.returncode == 2 and "--strict requires --sub" in result.stderr

    @pytest.mark.parametrize("extra", [[], ["--json"], ["--strict"], ["--strict", "--json"]])
    @pytest.mark.parametrize("sub", [["--sub", ""], ["--sub="], ["--sub", " "], ["--sub", ","]])
    def test_an_empty_subscriber_is_an_invalid_profile(self, tmp_path, sub, extra):
        # An empty shell variable must not turn a comparison into a listing with exit 0.
        result = _run(tmp_path, [{"reliability": "best_effort"}], *sub, *extra)
        assert result.returncode == 1 and result.stdout == ""
        assert "Got: " + repr(sub[-1].replace("--sub=", "")) in result.stderr
        assert "Traceback" not in result.stderr

    def test_main_strict_in_process(self, tmp_path, monkeypatch, capsys):
        from rosbag2_qos_checker import main
        path = _write_yaml(tmp_path, "metadata.yaml", METADATA_NO_QOS)
        for extra, code in ((["--sub", "reliable"], 0), (["--sub", "reliable", "--strict"], 1),
                            (["--strict"], 2)):
            monkeypatch.setattr("sys.argv", ["rosbag2_qos_checker.py", path, *extra])
            with pytest.raises(SystemExit) as exc:
                main()
            assert exc.value.code == code
        assert "[INCONCLUSIVE] /cmd_vel" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Values that are not QoS at all: the report is written to its end
# ---------------------------------------------------------------------------

BIG_HEX = "0x" + "f" * 5000          # loads; str() of the integer raises
BIG_DECIMAL = "9" * 5000             # does not load: int() of the text raises
# The limit on integer text came with a security release; without it the
# decimal loads and there is nothing to refuse.
needs_int_limit = pytest.mark.skipif(
    not getattr(sys, "get_int_max_str_digits", lambda: 0)(),
    reason="this interpreter converts an integer of any length")
DEEP = "[" * 5000 + "]" * 5000       # does not load: deeper than the stack
HEAD = "rosbag2_bagfile_information:\n  version: 9\n  topics_with_message_count:\n"
FULL = {"history": "keep_last", "depth": 10, "reliability": "reliable",
        "durability": "transient_local", "deadline": 1_000_000, "lifespan": 0,
        "liveliness": "manual_by_topic", "liveliness_lease_duration": 1_000_000}
FULL_NUMBERS = {**FULL, "history": 1, "reliability": 1, "durability": 1, "liveliness": 3}
EVERYTHING = "reliable,transient_local,keep_last,10,1,0,manual_by_topic,1"


def _full(**change):
    """The complete profile in the form, numbers or names, that the changed policy has."""
    enums = [value for name, value in change.items() if name in ("reliability", "durability", "liveliness")]
    numbers = any(str(value).strip().lower().removeprefix("0x").isdigit() for value in enums)
    return {**(FULL_NUMBERS if numbers else FULL), **change}


def _entry(name, *profiles, kind="x/msg/Y"):
    """One topic in raw YAML, so that a profile can hold what JSON cannot."""
    listed = "".join(f"\n          - {profile}" for profile in profiles)
    return (f"    - topic_metadata:\n        name: {name}\n        type: {kind}\n"
            f"        offered_qos_profiles:{listed}\n      message_count: 1\n")


def _bag(tmp_path, text):
    path = tmp_path / "metadata.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


LEFT_OUT = object()                  # a topic without the offered_qos_profiles entry


def _bag_of(tmp_path, version=None, **topics):
    """Topics given as Python values; a string is the QoS string Humble writes."""
    entries = []
    for name, qos in topics.items():
        meta = {"name": "/" + name, "type": "x/msg/Y"}
        if qos is not LEFT_OUT:
            meta["offered_qos_profiles"] = qos
        entries.append({"topic_metadata": meta, "message_count": 1})
    info = {} if version is None else {"version": version}
    return _bag(tmp_path, json.dumps({"rosbag2_bagfile_information": {
        **info, "topics_with_message_count": entries}}))


def _said(topic, phrase):
    return [text for text in topic["warnings"] if phrase in text]


def _main(monkeypatch, capsys, path, *args, encoding="utf-8"):
    """main() in this process: (exit status, stdout, stderr)."""
    import io
    from rosbag2_qos_checker import main
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding)
    monkeypatch.setattr("sys.argv", ["rosbag2_qos_checker.py", path, *args])
    monkeypatch.setattr("sys.stdout", stream)
    with pytest.raises(SystemExit) as exc:
        main()
    stream.flush()
    return exc.value.code, raw.getvalue().decode(encoding), capsys.readouterr().err


ODD_VALUES = [
    pytest.param("{2024-01-01: 5}", id="date-key"),
    pytest.param("2024-01-01", id="date"),
    pytest.param("2024-01-01T10:00:00Z", id="timestamp"),
    pytest.param("!!binary aGVsbG8=", id="binary"),
    pytest.param("!!set {a, b}", id="set"),
    pytest.param("{null: 1, true: 2, 1.5: 3}", id="scalar-keys"),
    pytest.param("[[[[[[[[[[[[1]]]]]]]]]]]]", id="nested"),
    pytest.param(BIG_HEX, id="long-integer"),
    pytest.param("{sec: " + BIG_HEX + ", nsec: 0}", id="long-integer-seconds"),
    pytest.param("{? " + BIG_HEX + " : 1}", id="long-integer-key"),
    pytest.param('"\\ud800 \\x07"', id="lone-surrogate"),
    pytest.param(".nan", id="nan"),
]


class TestAValueThatIsNotQoSDoesNotEndTheReport:
    """A mismatch that is established is still reported, in JSON and in text,
    when another value of the same profile cannot even be shown as it is."""

    def test_a_date_key_in_the_deadline_keeps_the_reliability_mismatch(
            self, tmp_path, monkeypatch, capsys):
        path = _bag(tmp_path, HEAD + _entry(
            "/t", "{reliability: best_effort, deadline: {2024-01-01: 5}}"))
        code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable", "--json")
        topic = json.loads(out)["topics"][0]
        assert code == 1 and err == ""
        assert topic["verdict"] == "incompatible" and topic["inconclusive"] == []
        (issue,) = topic["issues"]
        assert "INCOMPATIBLE RELIABILITY" in issue and "BEST_EFFORT" in issue
        assert topic["profiles"][0]["deadline"] == '{"2024-01-01": 5}'

    @pytest.mark.parametrize("policy", ["deadline", "liveliness_lease_duration", "lifespan",
                                        "depth", "history", "liveliness", "durability"])
    @pytest.mark.parametrize("odd", ODD_VALUES)
    def test_json_and_text_hold_the_mismatch(self, tmp_path, monkeypatch, capsys, policy, odd):
        path = _bag(tmp_path, HEAD + _entry("/t", f"{{reliability: best_effort, {policy}: {odd}}}"))
        code, out, err = _main(monkeypatch, capsys, path, "--sub", EVERYTHING, "--json")
        topic = json.loads(out)["topics"][0]
        assert code == 1 and err == ""
        assert topic["verdict"] == "incompatible"
        assert any("INCOMPATIBLE RELIABILITY" in text for text in topic["issues"])
        if policy in ("deadline", "liveliness_lease_duration", "liveliness", "durability"):
            assert policy in [entry["policy"] for entry in topic["inconclusive"]]
        assert len(topic["profiles"][0][policy]) <= 60
        for encoding in ("utf-8", "cp1252", "ascii"):
            code, out, err = _main(monkeypatch, capsys, path, "--sub", EVERYTHING,
                                   encoding=encoding)
            assert code == 1 and err == ""
            assert "[ERROR] INCOMPATIBLE RELIABILITY" in out
            assert out.rstrip().splitlines()[-1].startswith("Scope: ")

    @pytest.mark.parametrize("odd", [BIG_HEX, '"\\ud800"', "{2024-01-01: 5}", "[1]"])
    def test_a_reliability_that_cannot_be_read_leaves_the_durability_mismatch(
            self, tmp_path, monkeypatch, capsys, odd):
        path = _bag(tmp_path, HEAD + _entry("/t", f"{{reliability: {odd}, durability: volatile}}"))
        sub = "reliable,transient_local,keep_last,10"
        code, out, err = _main(monkeypatch, capsys, path, "--sub", sub, "--json")
        topic = json.loads(out)["topics"][0]
        assert code == 1 and err == ""
        assert topic["verdict"] == "incompatible"
        (issue,) = topic["issues"]
        assert "INCOMPATIBLE DURABILITY" in issue
        (unknown,) = topic["inconclusive"]
        assert unknown["policy"] == "reliability" and "reliability" in unknown["reason"]
        code, out, err = _main(monkeypatch, capsys, path, "--sub", sub)
        assert code == 1 and err == ""
        assert "[ERROR] INCOMPATIBLE DURABILITY" in out
        assert "[UNKNOWN] profile #0: reliability" in out
        assert out.rstrip().splitlines()[-1].startswith("Scope: ")

    def test_a_long_integer_is_named_by_its_size(self):
        number = int(BIG_HEX, 16)
        for name in ("reliability", "liveliness"):
            policy = _parse_yaml_qos({name: number})[name]
            assert policy.recorded == "<integer of 20000 bits>" and not policy.established
        for name in ("depth", "deadline"):
            policy = _parse_yaml_qos({name: number})[name]
            assert policy.recorded == '"<integer of 20000 bits>"' and not policy.established
        assert _parse_yaml_qos({"depth": 2 ** 64})["depth"].why == "is not a depth"
        assert _parse_yaml_qos({"depth": 2 ** 64 - 1})["depth"].value == 2 ** 64 - 1

    @pytest.mark.parametrize("name, kind", [
        ('"/t\\ud800"', '"x\\udfff"'), ("2024-01-01", "2024-01-01"),
        ("{a: 1}", "[x, y]"), (BIG_HEX, BIG_HEX), ('"/\\x1b[31mred"', "~"),
    ])
    def test_a_topic_name_or_type_that_is_not_text(self, tmp_path, monkeypatch, capsys,
                                                   name, kind):
        path = _bag(tmp_path, HEAD + _entry(name, "{reliability: best_effort}", kind=kind))
        code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable", "--json")
        topic = json.loads(out)["topics"][0]
        assert code == 1 and err == ""
        assert topic["verdict"] == "incompatible"
        for shown in (topic["topic"], topic["type"]):
            assert isinstance(shown, str) and shown.isprintable() and len(shown) <= 259
        for encoding in ("utf-8", "cp1252"):
            code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable",
                                   encoding=encoding)
            assert code == 1 and "[ERROR] INCOMPATIBLE RELIABILITY" in out
            assert out.rstrip().splitlines()[-1].startswith("Scope: ")

    def test_a_name_is_written_as_it_is_when_it_is_text(self, tmp_path, monkeypatch, capsys):
        path = _bag(tmp_path, HEAD + _entry("/로봇/scan", "{reliability: best_effort}"))
        code, out, _ = _main(monkeypatch, capsys, path, "--sub", "reliable", "--json")
        assert json.loads(out)["topics"][0]["topic"] == "/로봇/scan"
        code, out, _ = _main(monkeypatch, capsys, path, "--sub", "reliable")
        assert "[INCOMPATIBLE] /로봇/scan" in out
        # A stream that cannot encode the name writes its escape and goes on.
        code, out, _ = _main(monkeypatch, capsys, path, "--sub", "reliable", encoding="cp1252")
        assert "[INCOMPATIBLE] /\\ub85c\\ubd07/scan" in out
        assert out.rstrip().splitlines()[-1].startswith("Scope: ")

    def test_a_value_that_contains_itself_ends(self, tmp_path, monkeypatch, capsys):
        path = _bag(tmp_path, HEAD + _entry(
            "/t", "&a {reliability: best_effort, deadline: [*a, *a]}"))
        code, out, err = _main(monkeypatch, capsys, path, "--sub", EVERYTHING, "--json")
        topic = json.loads(out)["topics"][0]
        assert code == 1 and topic["verdict"] == "incompatible"
        assert topic["profiles"][0]["deadline"].endswith("...")

    @pytest.mark.no_cover
    def test_a_structure_that_aliases_repeat_is_not_expanded(self, tmp_path, monkeypatch, capsys):
        # Twelve levels of ten references each: 10**13 leaves when written out.
        levels = "  a: &a [x, x, x, x, x, x, x, x, x, x]\n" + "".join(
            f"  {chr(98 + i)}: &{chr(98 + i)} [{', '.join(['*' + chr(97 + i)] * 10)}]\n"
            for i in range(12))
        path = _bag(tmp_path, "anchors:\n" + levels + HEAD + _entry(
            "*m", "{reliability: best_effort, deadline: *m, depth: *m}", kind="*m"))
        used = cpu_clock()
        code, out, err = _main(monkeypatch, capsys, path, "--sub", EVERYTHING, "--json")
        topic = json.loads(out)["topics"][0]
        assert code == 1 and topic["verdict"] == "incompatible"
        assert len(topic["topic"]) <= 60 and len(topic["type"]) <= 60
        code, out, err = _main(monkeypatch, capsys, path, "--sub", EVERYTHING)
        assert "[ERROR] INCOMPATIBLE RELIABILITY" in out
        assert used() < 10

    def test_what_is_shown_is_cut_while_it_is_walked(self):
        from rosbag2_qos_checker import _show, _spell_text
        wide = list(range(100_000))
        assert len(_show(wide)) <= 60 and _show(wide).startswith("[0, 1, 2")
        assert len(_show({str(i): i for i in range(100_000)})) <= 60
        assert len(_show("x" * 100_000)) <= 70
        assert _show(b"\x00" * 100_000).startswith('"b\'\\\\x00')
        assert _show(float("inf")) == '"inf"' and _show(None) == "null"
        assert _show({1: {2: {3: {4: {5: {6: 7}}}}}}).count("...") == 1
        assert _spell_text("a\ud800b\n") == "a\\ud800b\\n"
        assert _spell_text("x" * 61) == "x" * 60 + "..."

    def test_text_is_written_to_a_stream_that_names_no_encoding(self, monkeypatch):
        import io
        from rosbag2_qos_checker import _say
        stream = io.StringIO()
        monkeypatch.setattr("sys.stdout", stream)
        _say("/로봇")
        assert stream.getvalue() == "/로봇\n"


class TestMetadataThatCannotBeRead:
    """The whole file: exit status 1, the reason on stderr, nothing on stdout."""

    CASES = [
        pytest.param("name: [unclosed", "is not valid YAML", id="not-yaml"),
        pytest.param("a: " + BIG_DECIMAL, "is not valid YAML", id="long-decimal",
                     marks=needs_int_limit),
        pytest.param("a: " + DEEP, "nested too deeply", id="nested-too-deeply"),
        # PyYAML fails to build these values with KeyError and AttributeError, not a YAML error.
        pytest.param("a: !!bool maybe", "is not valid YAML: YAML value that cannot be read (line 1): KeyError",
                     id="bool-maybe"),
        pytest.param("a: !!timestamp x", "is not valid YAML: YAML value that cannot be read (line 1): "
                     "AttributeError", id="timestamp-garbage"),
        pytest.param(HEAD.replace("topics_with_message_count:", "topics_with_message_count: 5"),
                     "is not rosbag2 metadata", id="structure"),
        pytest.param("- a\n- b\n", "is not rosbag2 metadata", id="not-a-mapping"),
        # rosbag2 reads the list of topics without a default: a file that
        # leaves it out is not a bag without topics.
        pytest.param("", "the file holds no document", id="empty-file"),
        pytest.param("# nothing recorded\n", "the file holds no document", id="only-a-comment"),
        pytest.param("~\n", "the file holds no document", id="null-document"),
        pytest.param("{}\n", "topics_with_message_count is missing", id="empty-mapping"),
        pytest.param("version: 9\n", "topics_with_message_count is missing", id="no-list"),
        pytest.param("rosbag2_bagfile_information: {}\n", "topics_with_message_count is missing",
                     id="empty-information"),
        pytest.param("rosbag2_bagfile_information:\n  version: 9\n",
                     "topics_with_message_count is missing", id="no-list-in-information"),
    ]

    @pytest.mark.parametrize("extra", [[], ["--json"], ["--sub", "reliable", "--json"],
                                       ["--sub", "reliable", "--strict"],
                                       ["--sub", "reliable", "--strict", "--json"]])
    @pytest.mark.parametrize("text, reason", CASES)
    def test_no_result_is_written(self, tmp_path, monkeypatch, capsys, text, reason, extra):
        code, out, err = _main(monkeypatch, capsys, _bag(tmp_path, text), *extra)
        assert code == 1 and out == ""
        assert err.startswith("Error: ") and reason in err and "Traceback" not in err
        assert len(err) < 2000

    @pytest.mark.parametrize("text", [
        "rosbag2_bagfile_information:\n  version: 9\n  topics_with_message_count: []\n",
        "topics_with_message_count: []\n",
    ])
    def test_an_explicit_empty_list_is_a_bag_without_topics(self, tmp_path, monkeypatch, capsys,
                                                            text):
        path = _bag(tmp_path, text)
        for extra in ([], ["--sub", "reliable"], ["--sub", "reliable", "--strict"]):
            code, out, err = _main(monkeypatch, capsys, path, "--json", *extra)
            data = json.loads(out)
            assert code == 0 and err == ""
            assert data["topics"] == [] and data["total_topics"] == 0
            assert (data["compatible_topics"], data["incompatible_topics"],
                    data["inconclusive_topics"]) == (0, 0, 0)
        code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable", "--strict")
        assert code == 0 and err == "" and "0 topic(s)" in out

    @pytest.mark.parametrize("extra", [[], ["--json"], ["--sub", "reliable", "--json"]])
    def test_a_file_that_is_not_there(self, tmp_path, monkeypatch, capsys, extra):
        for path in (tmp_path / "absent.yaml", tmp_path):
            code, out, err = _main(monkeypatch, capsys, str(path), *extra)
            assert code == 1 and out == "" and err.startswith("Error: File not found")

    @pytest.mark.parametrize("extra", [[], ["--json"], ["--sub", "reliable", "--json"]])
    def test_an_empty_path_is_not_the_current_directory(self, tmp_path, monkeypatch, capsys, extra):
        _bag(tmp_path, HEAD + _entry("/t", "{reliability: reliable}"))
        monkeypatch.chdir(tmp_path)
        code, out, err = _main(monkeypatch, capsys, "", *extra)
        assert code == 1 and out == "" and err == "Error: the path of the metadata is empty\n"
        code, out, err = _main(monkeypatch, capsys, ".", *extra)
        assert code == 0 and "/t" in out and err == ""

    @pytest.mark.parametrize("extra", [[], ["--json"], ["--sub", "reliable", "--json"]])
    def test_a_file_that_cannot_be_opened(self, tmp_path, monkeypatch, capsys, extra):
        from pathlib import Path
        path = _bag(tmp_path, HEAD + _entry("/t", "{reliability: reliable}"))

        def denied(self):
            raise PermissionError(13, "Permission denied", str(self))
        monkeypatch.setattr(Path, "read_bytes", denied)
        code, out, err = _main(monkeypatch, capsys, path, *extra)
        assert code == 1 and out == ""
        assert err.startswith("Error: cannot read ") and "Permission denied" in err
        assert "Traceback" not in err


class TestAQoSStringThatCannotBeRead:
    """One topic: the result is written, the topic is inconclusive, and the
    other topics keep their answer."""

    CASES = [
        pytest.param("- [unclosed", "is not valid YAML", id="not-yaml"),
        pytest.param("- {reliability: 1, depth: " + BIG_DECIMAL + "}", "is not valid YAML",
                     id="long-decimal", marks=needs_int_limit),
        pytest.param(DEEP, "nested too deeply", id="nested-too-deeply"),
        pytest.param("5", "neither a list of profiles nor a profile", id="no-profile"),
        # A string that is not empty is decoded as a list of profiles, so
        # one that holds nothing is not a recording without a profile.
        pytest.param("null", "non-empty string that holds no list of profiles", id="null-string"),
        pytest.param("~", "non-empty string that holds no list of profiles", id="tilde-string"),
        pytest.param("   ", "non-empty string that holds no list of profiles", id="blank-string"),
        pytest.param("# x", "non-empty string that holds no list of profiles", id="comment-string"),
        pytest.param("---", "non-empty string that holds no list of profiles", id="marker-string"),
        pytest.param("''", "neither a list of profiles nor a profile", id="quoted-empty-string"),
        pytest.param('""', "neither a list of profiles nor a profile", id="quoted-empty-string-2"),
        pytest.param(None, "offered_qos_profiles is null", id="null"),
        pytest.param(LEFT_OUT, "the topic has no offered_qos_profiles entry", id="left-out"),
    ]

    @pytest.mark.parametrize("text, reason", CASES)
    def test_alone_it_fails_only_with_strict(self, tmp_path, monkeypatch, capsys, text, reason):
        path = _bag_of(tmp_path, damaged=text, sound=[dict(FULL)])
        code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable", "--json")
        data = json.loads(out)
        damaged, sound = data["topics"]
        assert code == 0 and err == ""
        assert damaged["verdict"] == "inconclusive" and sound["verdict"] == "compatible"
        (entry,) = damaged["inconclusive"]
        assert reason in entry["reason"] and len(entry["reason"]) < 400
        assert entry["reason"].startswith("the recorded QoS could not be read: ")
        # Nothing is said of what the player does with a recording it cannot read.
        assert _said(damaged, "default QoS") == []
        assert len(_said(damaged, "could not be read")) == 1
        assert data["warnings"] == ["Topic '/damaged': recorded QoS could not be read."]
        assert (data["compatible_topics"], data["incompatible_topics"],
                data["inconclusive_topics"]) == (1, 0, 1)
        code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable", "--strict", "--json")
        assert code == 1 and json.loads(out)["topics"][0]["verdict"] == "inconclusive"
        code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable")
        assert code == 0 and "[INCONCLUSIVE] /damaged" in out and "[OK] /sound" in out
        assert reason in out and "default QoS" not in out
        assert out.rstrip().splitlines()[-1].startswith("Scope: ")

    @pytest.mark.parametrize("text, reason", CASES)
    def test_beside_a_mismatch_the_run_fails_either_way(self, tmp_path, monkeypatch, capsys,
                                                        text, reason):
        path = _bag_of(tmp_path, damaged=text, wrong=[{**FULL, "reliability": "best_effort"}])
        for extra in ([], ["--strict"]):
            code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable", "--json", *extra)
            data = json.loads(out)
            assert code == 1 and err == ""
            assert [topic["verdict"] for topic in data["topics"]] == ["inconclusive", "incompatible"]
            assert reason in data["topics"][0]["inconclusive"][0]["reason"]
            assert any("INCOMPATIBLE RELIABILITY" in text for text in data["topics"][1]["issues"])


class TestARepeatedKey:
    """rosbag2 reads the metadata through yaml-cpp, which returns the first of
    two equal keys; PyYAML keeps the last. rosbag2 never writes a key twice, so
    the file was edited and neither value is taken for the recorded one."""

    BOTH = ["{reliability: best_effort, reliability: reliable}",
            "{reliability: reliable, reliability: best_effort}",
            "{reliability: reliable, 'reliability': reliable}"]

    @pytest.mark.parametrize("extra", [[], ["--json"], ["--sub", "reliable", "--json"],
                                       ["--sub", "best_effort", "--strict"]])
    @pytest.mark.parametrize("text, key, line", [
        *((HEAD + _entry("/t", both), "reliability", 8) for both in BOTH),
        (HEAD + _entry("/t", "{reliability: reliable}") + "  topics_with_message_count: []\n",
         "topics_with_message_count", 10),
        (HEAD + _entry("/t", "{reliability: reliable}") + "rosbag2_bagfile_information: {}\n",
         "rosbag2_bagfile_information", 10),
        # A place that the tool does not read still makes the file one that rosbag2 did not write.
        ("version: 9\ntopics_with_message_count: []\nversion: 3\n", "version", 3),
        ("topics_with_message_count: []\nduration: {nanoseconds: 1, nanoseconds: 2}\n", "nanoseconds", 2),
        # Two merge keys: the second one is a repeated key like any other.
        ("a: &a {x: 1}\nb: &b {y: 1}\nc:\n  <<: *a\n  <<: *b\ntopics_with_message_count: []\n", "<<", 5),
    ])
    def test_in_the_file_it_is_an_input_error(self, tmp_path, monkeypatch, capsys, text, key, line,
                                              extra):
        code, out, err = _main(monkeypatch, capsys, _bag(tmp_path, text), *extra)
        assert code == 1 and out == "" and "Traceback" not in err
        assert "is not valid YAML" in err and f"found the key {key!r} a second time" in err
        assert f"line {line}, column" in [said for said in err.splitlines() if ", column " in said][-1]

    @pytest.mark.parametrize("both", BOTH)
    def test_in_a_qos_string_the_topic_is_inconclusive(self, tmp_path, monkeypatch, capsys, both):
        path = _bag_of(tmp_path, damaged="- " + both, sound=[dict(FULL)])
        for sub in ("reliable", "best_effort"):
            code, out, err = _main(monkeypatch, capsys, path, "--sub", sub, "--json")
            damaged, sound = json.loads(out)["topics"]
            assert code == 0 and err == ""
            assert (damaged["verdict"], sound["verdict"]) == ("inconclusive", "compatible")
            assert damaged["inconclusive"][0]["reason"].endswith("found the key 'reliability' a second time")
            assert _main(monkeypatch, capsys, path, "--sub", sub, "--strict")[0] == 1

    def test_keys_that_only_the_typing_makes_equal_are_not_repeated(self, tmp_path, monkeypatch, capsys):
        # yaml-cpp compares the text; a custom_data map may hold any of these beside each other.
        text = ("custom_data: {on: a, yes: b, 1: c, 0x1: d}\n"
                "topics_with_message_count: []\n")
        code, out, err = _main(monkeypatch, capsys, _bag(tmp_path, text), "--json")
        assert code == 0 and err == "" and json.loads(out)["total_topics"] == 0

    @pytest.mark.parametrize("profile, sub, code", [
        ("*base", "reliable", 0),
        ("{<<: *base, depth: 3}", "reliable", 0),
        ("{<<: *base, reliability: best_effort}", "reliable", 1),
        ("{<<: [*base, *extra]}", "reliable", 0),
    ])
    def test_aliases_and_merge_keys_are_read_as_before(self, tmp_path, monkeypatch, capsys,
                                                       profile, sub, code):
        # `other` overrides a key that it merges, and it is read again through another merge.
        text = ("defaults:\n  base: &base {reliability: reliable, depth: 1}\n  extra: &extra {history: keep_all}\n"
                "  nested: {other: &other {<<: *base, reliability: best_effort}}\n"
                "again: {<<: *other}\n" + HEAD + _entry("/t", profile))
        got, out, err = _main(monkeypatch, capsys, _bag(tmp_path, text), "--sub", sub, "--json")
        assert got == code and err == "" and json.loads(out)["compared"] is True

    def test_other_keys_keep_their_own_error(self, tmp_path, monkeypatch, capsys):
        for text, reason in (("? [1, 2]\n: 1\n? [1, 2]\n: 2\n", "found unhashable key"),
                             ("a: &a {self: *a}\ntopics_with_message_count: []\n", "")):
            code, out, err = _main(monkeypatch, capsys, _bag(tmp_path, text), "--json")
            assert (code == 1 and out == "" and reason in err) if reason else (code == 0 and err == "")


class TestARecordingWrittenAsEmpty:
    """Only what is written as empty is a recording without a profile, and
    only of that is it said that the player uses its default QoS."""

    CASES = [
        pytest.param({"damaged": ""}, id="empty-string"),
        pytest.param({"damaged": "[]"}, id="empty-list-in-a-string"),
        pytest.param({"damaged": []}, id="empty-list"),
        pytest.param({"damaged": LEFT_OUT, "version": 3}, id="before-recorded-qos"),
    ]

    @pytest.mark.parametrize("bag", CASES)
    def test_it_is_inconclusive_and_the_default_is_named(self, tmp_path, monkeypatch, capsys, bag):
        path = _bag_of(tmp_path, **bag, sound=[dict(FULL)])
        code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable", "--json")
        data = json.loads(out)
        damaged, sound = data["topics"]
        assert code == 0 and err == ""
        assert damaged["verdict"] == "inconclusive" and sound["verdict"] == "compatible"
        (entry,) = damaged["inconclusive"]
        assert entry["reason"] == "no QoS profile is recorded for the topic"
        assert len(_said(damaged, "rosbag2 will use default QoS")) == 1
        assert _said(damaged, "could not be read") == []
        code, out, err = _main(monkeypatch, capsys, path, "--sub", "reliable", "--strict", "--json")
        assert code == 1 and json.loads(out)["topics"][0]["verdict"] == "inconclusive"


# ---------------------------------------------------------------------------
# Profiles compared with each other, as rosbag2 compares them
# ---------------------------------------------------------------------------


class TestProfilesComparedAsRecorded:
    def test_policies_that_different_profiles_leave_out_are_not_a_difference(self):
        topic = _verdict("reliable", {"reliability": "reliable"}, {"durability": "volatile"})
        assert topic["verdict"] == "inconclusive"
        assert _said(topic, "different QoS") == [] and _said(topic, "default publisher") == []
        (said,) = _said(topic, "cannot be told")
        assert "not every recorded profile establishes reliability, durability." in said
        assert "ros2 topic info -v" in said

    @pytest.mark.parametrize("first, second", [(1, 2), ("automatic", "manual_by_node"),
                                               ("automatic", 2), (2, 3)])
    def test_manual_by_node_is_not_automatic_to_the_player(self, first, second):
        topic = _verdict(WEAKEST, _full(liveliness=first), _full(liveliness=second))
        (said,) = _said(topic, "different QoS")
        assert "(liveliness)" in said and _said(topic, "cannot be told") == []
        # For a subscriber the two are one answer.
        assert topic["verdict"] == "compatible"

    @pytest.mark.parametrize("policy, first, second", [
        ("reliability", 1, "reliable"), ("reliability", "1", "0x1 "),
        ("durability", 2, "volatile"), ("liveliness", 3, "manual_by_topic"),
        ("deadline", 1_000_000, {"sec": 0, "nsec": 1_000_000}),
        ("deadline", INFINITE, 9_223_372_036_854_775_807),
        ("liveliness_lease_duration", 0, {"sec": 0, "nanosec": 0}),
    ])
    def test_two_spellings_of_one_value_are_one_value(self, policy, first, second):
        topic = _verdict(WEAKEST, _full(**{policy: first}), _full(**{policy: second}))
        assert _said(topic, "different QoS") == [] and _said(topic, "cannot be told") == []

    def test_a_difference_between_complete_profiles(self):
        topic = _verdict(WEAKEST, dict(FULL), {**FULL, "reliability": "best_effort",
                                               "deadline": 2_000_000})
        (said,) = _said(topic, "different QoS")
        assert "(reliability, deadline)" in said
        assert "A player that reads the recorded profiles does not choose among them" in said
        assert "without a QoS override for the topic it falls back to its default" in said
        assert "may not be able to read" not in said and "ros2 topic info -v" in said

    @pytest.mark.parametrize("damage", [{"deadline": "soon"}, {"depth": "invalid"},
                                        {"history": 9}, {"lifespan": None}])
    def test_a_difference_beside_a_field_the_player_may_not_read(self, damage):
        topic = _verdict(WEAKEST, {**FULL, **damage}, {**FULL, "reliability": "best_effort"})
        (said,) = _said(topic, "different QoS")
        assert "(reliability)" in said and _said(topic, "cannot be told") == []
        assert "leaves out or damages a field, so the player may not be able to read it" in said
        missing = {key: value for key, value in FULL.items() if key != "lifespan"}
        topic = _verdict(WEAKEST, missing, {**FULL, "reliability": "best_effort"})
        assert "may not be able to read" in _said(topic, "different QoS")[0]

    @pytest.mark.parametrize("first, second", [
        ("unknown", 3), ("unknown", "unknown"), ("system_default", 0), ("bogus", "bogus")])
    def test_profiles_that_record_the_same_unsettled_value_say_nothing(self, first, second):
        topic = _verdict(WEAKEST, _full(reliability=first), _full(reliability=second))
        assert _said(topic, "different QoS") == [] and _said(topic, "cannot be told") == []

    @pytest.mark.parametrize("first, second", [
        ("reliable", "unknown"), ("best_effort", 0), ("unknown", "system_default"),
        ("reliable", "bogus"), ("bogus", "other"), ("reliable", [1])])
    def test_an_unsettled_value_beside_another_is_not_called_a_difference(self, first, second):
        topic = _verdict(WEAKEST, {**FULL, "reliability": first}, {**FULL, "reliability": second})
        assert _said(topic, "different QoS") == []
        (said,) = _said(topic, "cannot be told")
        assert "not every recorded profile establishes reliability." in said

    def test_a_profile_that_cannot_be_read_beside_one_that_can(self):
        topic = _verdict(WEAKEST, "oops", dict(FULL))
        assert _said(topic, "different QoS") == []
        (said,) = _said(topic, "cannot be told")
        assert ("establishes reliability, durability, deadline, liveliness, "
                "liveliness_lease_duration.") in said

    def test_an_established_difference_is_said_alone(self):
        topic = _verdict(WEAKEST, {**FULL, "durability": "unknown"},
                         {**FULL, "reliability": "best_effort", "durability": "volatile"})
        (said,) = _said(topic, "different QoS")
        assert "(reliability)" in said and _said(topic, "cannot be told") == []

    @pytest.mark.parametrize("profiles", [[dict(FULL)], [{"reliability": "unknown"}], ["oops"],
                                          [dict(FULL), dict(FULL)], [{}, {}], []])
    def test_nothing_is_said_of_one_profile_or_of_equal_ones(self, profiles):
        topic = _verdict(WEAKEST, *profiles)
        assert _said(topic, "different QoS") == [] and _said(topic, "cannot be told") == []

    def test_the_verdict_is_not_changed_by_what_is_said(self):
        topic = _verdict("reliable", {"reliability": "best_effort"}, {"reliability": "unknown"})
        assert topic["verdict"] == "incompatible" and len(topic["inconclusive"]) == 1
        assert len(_said(topic, "cannot be told")) == 1


# ---------------------------------------------------------------------------
# Exit status where it differs from the checker of 1.9.1
# ---------------------------------------------------------------------------

class TestExitStatusThatChanged:
    """Without --strict the exit status is 1 for an established mismatch only.
    What is established changed, so the status of one bag can differ."""

    @pytest.mark.parametrize("change, sub, verdict, plain, strict", [
        # 0 -> 1: a duration longer than requested below the millisecond.
        ({"deadline": 1_900_000}, "best_effort,volatile,keep_last,10,1,0,automatic,0",
         "incompatible", 1, 1),
        ({"deadline": {"sec": 0, "nsec": 1_900_000}},
         "best_effort,volatile,keep_last,10,1,0,automatic,0", "incompatible", 1, 1),
        ({"liveliness_lease_duration": 1_900_000},
         "best_effort,volatile,keep_last,10,0,0,automatic,1", "incompatible", 1, 1),
        # 0 -> 1: a mismatch beside a damaged value, which used to drop the profile.
        ({"reliability": "best_effort", "depth": "invalid"}, "reliable", "incompatible", 1, 1),
        ({"reliability": "best_effort", "deadline": {"sec": "x"}}, "reliable",
         "incompatible", 1, 1),
        ({"durability": "volatile", "reliability": [1]}, "reliable,transient_local,keep_last,10",
         "incompatible", 1, 1),
        # 1 -> 0: a duration under a millisecond that satisfies the request.
        ({"deadline": 500_000}, "best_effort,volatile,keep_last,10,1,0,automatic,0",
         "compatible", 0, 0),
        ({"liveliness_lease_duration": 500_000},
         "best_effort,volatile,keep_last,10,0,0,automatic,1", "compatible", 0, 0),
        # 1 -> 0: a policy that is not established used to be read as the weaker value.
        ({"durability": "unknown"}, "reliable,transient_local,keep_last,10", "inconclusive", 0, 1),
        ({"durability": 0}, "reliable,transient_local,keep_last,10", "inconclusive", 0, 1),
        ({"durability": "bogus"}, "reliable,transient_local,keep_last,10", "inconclusive", 0, 1),
        ({"durability": None}, "reliable,transient_local,keep_last,10", "inconclusive", 0, 1),
        ({"liveliness": "unknown"}, MANUAL, "inconclusive", 0, 1),
        ({"liveliness": 5}, MANUAL, "inconclusive", 0, 1),
        ({"liveliness": None}, MANUAL, "inconclusive", 0, 1),
        ({"deadline": None}, "best_effort,volatile,keep_last,10,1,0,automatic,0",
         "inconclusive", 0, 1),
        ({"deadline": "bogus"}, "best_effort,volatile,keep_last,10,1,0,automatic,0",
         "inconclusive", 0, 1),
        ({"deadline": BEST_AVAILABLE}, "best_effort,volatile,keep_last,10,1,0,automatic,0",
         "inconclusive", 0, 1),
        ({"liveliness_lease_duration": None},
         "best_effort,volatile,keep_last,10,0,0,automatic,1", "inconclusive", 0, 1),
    ])
    def test_status_and_verdict(self, tmp_path, monkeypatch, capsys, change, sub, verdict,
                                plain, strict):
        profile = {key: value for key, value in {**FULL, **change}.items() if value is not None}
        path = _bag_of(tmp_path, sample=[profile])
        code, out, err = _main(monkeypatch, capsys, path, "--sub", sub, "--json")
        assert json.loads(out)["topics"][0]["verdict"] == verdict
        assert code == plain and err == ""
        code, out, err = _main(monkeypatch, capsys, path, "--sub", sub, "--strict", "--json")
        assert code == strict

    @pytest.mark.parametrize("text", [
        "",
        "rosbag2_bagfile_information:\n  version: 9\n",
        "version: 9\n",
    ])
    @pytest.mark.parametrize("extra", [[], ["--strict"]])
    def test_metadata_without_a_list_of_topics_no_longer_passes(self, tmp_path, monkeypatch,
                                                                capsys, text, extra):
        # 0 -> 1: it used to read as a bag without topics.
        code, out, err = _main(monkeypatch, capsys, _bag(tmp_path, text),
                               "--sub", "reliable", "--json", *extra)
        assert code == 1 and out == "" and "is not rosbag2 metadata" in err


RECORDED = {"history": "1", "depth": "10", "reliability": "1", "durability": "2", "deadline": "{sec: 0, nsec: 0}",
            "lifespan": "{sec: 0, nsec: 0}", "liveliness": "1", "liveliness_lease_duration": "{sec: 0, nsec: 0}",
            "avoid_ros_namespace_conventions": "false"}
RECORDED_NAMES = {**RECORDED, "history": "keep_last", "reliability": "reliable", "durability": "volatile",
                  "liveliness": "automatic"}
# What MetadataIo::read_metadata() of rosbag2_storage 0.26.11 (Jazzy), 0.32.0 (Kilted), 0.33.3 (Lyrical) and
# 0.34.0 (Rolling) makes of each change to a profile, as YAML text: the reliability, or None for "bad conversion"
# and other exceptions. The second value is the field that is refused.
READ_BY_ROSBAG2 = [
    (RECORDED, {}, "reliable", ""), (RECORDED_NAMES, {}, "reliable", ""),
    (RECORDED, {"reliability": "2"}, "best_effort", ""), (RECORDED, {"reliability": '"2"'}, "best_effort", ""),
    (RECORDED, {"reliability": "!!str 2"}, "best_effort", ""), (RECORDED, {"history": '"1"'}, "reliable", ""),
    (RECORDED, {name: f'"{value}"' for name, value in RECORDED.items() if value.isdigit()}, "reliable", ""),
    (RECORDED, {"reliability": "0x1"}, "reliable", ""), (RECORDED, {"reliability": "01"}, "reliable", ""),
    (RECORDED, {"reliability": "+1"}, "reliable", ""), (RECORDED, {"reliability": '"1 "'}, "reliable", ""),
    (RECORDED, {"reliability": '" 1"'}, None, "reliability"), (RECORDED, {"reliability": "1.0"}, None, "reliability"),
    (RECORDED, {"reliability": "0_1"}, None, "reliability"), (RECORDED, {"reliability": "0b1"}, None, "reliability"),
    (RECORDED, {"reliability": "0o1"}, None, "reliability"), (RECORDED, {"reliability": "~"}, None, "reliability"),
    (RECORDED, {"reliability": "4294967297"}, None, "reliability"),
    (RECORDED, {"reliability": "reliable"}, None, "reliability"),
    (RECORDED, {"durability": "volatile"}, None, "durability"),
    (RECORDED, {"liveliness": "automatic"}, None, "liveliness"),
    (RECORDED, {"history": "7"}, "unknown", ""), (RECORDED, {"history": "keep_last"}, "unknown", ""),
    (RECORDED_NAMES, {"history": "7"}, "reliable", ""), (RECORDED_NAMES, {"history": "1"}, None, "reliability"),
    (RECORDED_NAMES, {"reliability": "best_effort"}, "best_effort", ""),
    (RECORDED_NAMES, {"reliability": '"reliable"'}, "reliable", ""),
    (RECORDED_NAMES, {"reliability": "RELIABLE"}, "unknown", ""),
    (RECORDED_NAMES, {"reliability": "Reliable"}, "unknown", ""),
    (RECORDED_NAMES, {"reliability": '" reliable "'}, "unknown", ""),
    (RECORDED_NAMES, {"reliability": "2"}, "unknown", ""), (RECORDED_NAMES, {"reliability": '"1"'}, "unknown", ""),
    (RECORDED_NAMES, {"reliability": "~"}, "unknown", ""), (RECORDED_NAMES, {"reliability": "yes"}, "unknown", ""),
    (RECORDED, {"depth": '"10"'}, "reliable", ""), (RECORDED, {"depth": "0xA"}, "reliable", ""),
    (RECORDED, {"depth": "-1"}, "reliable", ""), (RECORDED, {"depth": "10.0"}, None, "depth"),
    (RECORDED, {"depth": "1e1"}, None, "depth"), (RECORDED, {"depth": "1_0"}, None, "depth"),
    (RECORDED, {"depth": "1:30"}, None, "depth"), (RECORDED, {"depth": "3000000000"}, None, "depth"),
    (RECORDED_NAMES, {"depth": "10.0"}, None, "depth"), (RECORDED_NAMES, {"depth": None}, None, "depth"),
    (RECORDED, {"depth": None}, None, "depth"), (RECORDED, {"depth": None, "history": "2"}, "reliable", ""),
    (RECORDED_NAMES, {"depth": None, "history": "keep_all"}, "reliable", ""),
    (RECORDED, {"history": None}, None, "history"), (RECORDED, {"deadline": None}, None, "deadline"),
    (RECORDED, {"lifespan": None}, None, "lifespan"), (RECORDED, {"lifespan": "0"}, None, "lifespan"),
    (RECORDED, {"deadline": "{sec: 0, nanosec: 5}"}, None, "deadline"),
    (RECORDED, {"deadline": "{sec: -1, nsec: 0}"}, None, "deadline"),
    (RECORDED, {"deadline": "{sec: 0.0, nsec: 0}"}, None, "deadline"),
    (RECORDED, {"deadline": '{sec: "0", nsec: "1000000"}'}, "reliable", ""),
    (RECORDED, {"avoid_ros_namespace_conventions": None}, None, "avoid_ros_namespace_conventions"),
    (RECORDED, {"avoid_ros_namespace_conventions": "maybe"}, None, "avoid_ros_namespace_conventions"),
]
WEAK, STRONG = "best_effort", "reliable,volatile,keep_last,10"


class TestReadAsRosbag2Reads:
    def bag(self, tmp_path, version, *profiles, inside=None):
        """Metadata with a topic for each profile, in the form of its version or *inside* a string or not."""
        lines = [f"rosbag2_bagfile_information:\n  version: {version}\n  topics_with_message_count:"]
        inside = str(version).strip('"') < "9" if inside is None else inside
        for number, profile in enumerate(profiles):
            given = [f"{name}: {value}" for name, value in profile.items() if value is not None]
            text = "\n            ".join(("- " if n == 0 else "  ") + line for n, line in enumerate(given))
            lines.append(f"    - topic_metadata:\n        name: /t{number}\n        type: x/msg/Y\n"
                         f"        offered_qos_profiles:{' |-' if inside else ''}\n            {text}\n"
                         "      message_count: 1")
        return _bag(tmp_path, "\n".join(lines) + "\n")

    @pytest.mark.parametrize("version", [8, 9])
    @pytest.mark.parametrize("base, change, reliability, refused", READ_BY_ROSBAG2)
    def test_what_the_library_reads(self, tmp_path, version, base, change, reliability, refused):
        topics = parse_metadata(self.bag(tmp_path, version, {**base, **change}))
        assert topics[0]["qos_error"] == ""
        topic, = check_playback_compatibility(topics, parse_qos_string(STRONG, "sub"))["topics"]
        said = [text for text in topic["warnings"] if "cannot read profile" in text]
        assert [f"cannot read profile #0: {refused} " in text for text in said] == ([True] if refused else [])
        if reliability is not None:
            expected = {"reliable": "compatible", "best_effort": "incompatible", "unknown": "inconclusive"}
            assert topic["verdict"] == expected[reliability]
        elif refused == "reliability":  # a reliable subscriber depends on it
            assert topic["verdict"] == "inconclusive"
        else:  # the reliability itself is there
            assert topic["verdict"] == "compatible"

    @pytest.mark.parametrize("version, profile, exits", [
        (8, {**RECORDED, "reliability": '"2"'}, (1, 1)), (9, {**RECORDED, "reliability": '"2"'}, (1, 1)),
        (8, {**RECORDED, "reliability": '"1"'}, (0, 0)), (9, RECORDED_NAMES, (0, 0)),
        (9, {**RECORDED_NAMES, "reliability": "RELIABLE"}, (0, 1)), (9, {**RECORDED, "history": "7"}, (0, 1)),
        (8, {**RECORDED, "history": "keep_last"}, (0, 1)), (9, {**RECORDED_NAMES, "history": "1"}, (0, 1))])
    def test_the_exit_status(self, tmp_path, monkeypatch, capsys, version, profile, exits):
        path = self.bag(tmp_path, version, profile)
        for strict, status in zip(([], ["--strict"]), exits):
            assert _main(monkeypatch, capsys, path, "--sub", "reliable", *strict)[0] == status

    @pytest.mark.parametrize("version", ["4", "8", "9", "10", '"8"', '"9"', "0x9"])
    @pytest.mark.parametrize("inside", [True, False])
    def test_the_form_of_the_version(self, tmp_path, version, inside):
        topic, = parse_metadata(self.bag(tmp_path, version, RECORDED, inside=inside))
        if inside == (version.strip('"') in ("4", "8")):
            assert topic["qos_error"] == "" and len(topic["qos_profiles"]) == 1
        else:
            assert topic["qos_profiles"] == []
            assert topic["qos_error"] == (
                f"offered_qos_profiles is {'a string' if inside else 'a list'}, and rosbag2 after Humble does not "
                f"read this form in metadata of version {int(version.strip(chr(34)), 0)}")

    @pytest.mark.parametrize("version", ["", "  version: 8.0\n", "  version: ~\n"])
    @pytest.mark.parametrize("given", ['"[{reliability: 1}]"', "[{reliability: 1}]"])
    def test_without_a_version_both_forms_are_read(self, tmp_path, version, given):
        text = (f"rosbag2_bagfile_information:\n{version}  topics_with_message_count:\n    - topic_metadata:\n"
                f"        name: /t\n        type: x/msg/Y\n        offered_qos_profiles: {given}\n")
        topic, = parse_metadata(_bag(tmp_path, text))
        assert topic["qos_error"] == "" and topic["qos_profiles"] == [{"reliability": 1}]

    @pytest.mark.parametrize("version, given, error", [
        ("8", "''", ""), ("9", "[]", ""), ("9", "''", "is a string"), ("8", "[]", "is a list")])
    def test_an_empty_recording(self, tmp_path, version, given, error):
        text = (f"rosbag2_bagfile_information:\n  version: {version}\n  topics_with_message_count:\n"
                f"    - topic_metadata:\n        name: /t\n        type: x/msg/Y\n"
                f"        offered_qos_profiles: {given}\n")
        topic, = parse_metadata(_bag(tmp_path, text))
        assert topic["qos_profiles"] == [] and error in topic["qos_error"] and bool(error) == bool(topic["qos_error"])

    @pytest.mark.parametrize("version, liveliness", [(8, "2"), (9, "manual_by_node")])
    def test_manual_by_node_is_what_the_publisher_offered(self, tmp_path, monkeypatch, capsys, version, liveliness):
        """The rosbags writer 0.11.11 records the name. rosbag2 has none for it; the publisher is known all the same."""
        profile = {**(RECORDED if version == 8 else RECORDED_NAMES), "liveliness": liveliness}
        wants_topic = "reliable,volatile,keep_last,10,0,0,manual_by_topic,0"
        assert _main(monkeypatch, capsys, self.bag(tmp_path, version, profile), "--sub", wants_topic)[0] == 1
        assert _main(monkeypatch, capsys, self.bag(tmp_path, version, profile), "--sub", STRONG, "--strict")[0] == 0

    @pytest.mark.parametrize("change, part", [
        ({"history": "7", "reliability": "1"}, "beside that history number"),
        ({"history": "keep_last", "reliability": "1"}, "is a number beside a history that is a name"),
        ({"history": "1", "reliability": "reliable"}, "is a name beside a history that is a number")])
    def test_the_reason_names_the_history(self, tmp_path, change, part):
        topics = parse_metadata(self.bag(tmp_path, 9, {**RECORDED, **change}))
        entry, = check_playback_compatibility(topics, parse_qos_string(STRONG, "sub"))["topics"][0]["inconclusive"]
        assert part in entry["reason"]

    def test_a_policy_without_a_history_is_read_alone(self):
        for value in (1, "reliable"):
            assert _parse_yaml_qos({"reliability": value})["reliability"].value == Reliability.RELIABLE

    def test_the_warning_is_on_the_topic_that_has_the_field(self, tmp_path, monkeypatch, capsys):
        path = self.bag(tmp_path, 9, RECORDED, {**RECORDED, "depth": "10.0", "lifespan": "0"}, RECORDED_NAMES)
        for arguments in ((), ("--sub", WEAK)):
            status, out, _err = _main(monkeypatch, capsys, path, "--json", *arguments)
            said = [[text for text in topic["warnings"] if "cannot read" in text]
                    for topic in json.loads(out)["topics"]]
            assert status == 0 and said[0] == said[2] == []
            assert said[1] == [
                "rosbag2 after Humble cannot read profile #0: depth `10.0` is not an integer of 32 bits. "
                "It does not open the bag then, or drops the recorded QoS of the topic."]
        assert "[WARN]  rosbag2 after Humble cannot read" in _main(monkeypatch, capsys, path)[1]

    def test_a_long_text_is_no_number(self):
        assert not _parse_yaml_qos({"depth": "1" * 5000})["depth"].established
        assert not _parse_yaml_qos({"reliability": "0" * 5000 + "1"})["reliability"].established
