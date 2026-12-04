"""Tests for rosbag2_qos_checker.py - rosbag2 QoS playback validation."""

import json
import math
import os
import subprocess
import sys

import pytest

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

    def test_names_are_read_whatever_their_case(self):
        qos = _parse_yaml_qos({"reliability": " Best_Effort ", "durability": "VOLATILE"})
        assert qos["reliability"].value == Reliability.BEST_EFFORT
        assert qos["durability"].value == Durability.VOLATILE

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
        (5_000_000.0, 5_000_000, "5 ms"),
    ])
    def test_finite(self, raw, nanoseconds, spelled):
        read = self.read(raw)
        assert read.established and read.value == nanoseconds and read.recorded == spelled

    @pytest.mark.parametrize("raw", [0, {"sec": 0, "nsec": 0}, {"sec": 0, "nanosec": 0}])
    def test_unspecified(self, raw):
        read = self.read(raw)
        assert read.established and read.value == 0 and read.recorded == "unspecified"

    @pytest.mark.parametrize("raw", [INFINITE, 9_223_372_036_854_775_807])
    def test_infinite(self, raw):
        read = self.read(raw)
        assert read.established and read.value == math.inf and read.recorded == "infinite"

    @pytest.mark.parametrize("raw", [BEST_AVAILABLE, 9_223_372_036_854_775_806])
    def test_best_available_is_not_a_duration_the_publisher_offered(self, raw):
        read = self.read(raw)
        assert not read.established and read.recorded == "best_available"

    @pytest.mark.parametrize("raw", [
        "invalid", None, True, -1, 1.5, [1, 2], {}, {"sec": 1}, {"nsec": 5},
        {"sec": -1, "nsec": 0}, {"sec": 1, "nsec": -5}, {"sec": "1", "nsec": 0},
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

    @pytest.mark.parametrize("raw, good", [(10, True), (0, True), (-1, False), ("10", False),
                                           (True, False), (1.5, False)])
    def test_depth(self, raw, good):
        assert _parse_yaml_qos({"depth": raw})["depth"].established is good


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

    def test_empty_yaml(self, tmp_path):
        path = _write_yaml(tmp_path, "metadata.yaml", "")
        topics = parse_metadata(path)
        assert topics == []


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

    def test_parse_metadata_dict_qos_profile(self, tmp_path):
        """Cover branch: offered_qos_profiles is a dict (not string/list)."""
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
        topics = parse_metadata(path)
        assert len(topics) == 1
        assert len(topics[0]["qos_profiles"]) == 1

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

    def test_parse_yaml_qos_single_dict_from_string(self, tmp_path):
        """Cover branch: YAML string parses to a single dict (not list)."""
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
        topics = parse_metadata(path)
        assert len(topics[0]["qos_profiles"]) == 1


class TestCLI:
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
        assert "0.2.0" in result.stdout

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
        "rosbag2_bagfile_information:\n  version: 4\n",
        "rosbag2_bagfile_information:\n  topics_with_message_count: []\n",
        "version: 4\n",
        "topics_with_message_count: []\n",
        "",
    ])
    def test_absent_or_empty_topic_list_is_an_empty_bag(self, tmp_path, text):
        meta = tmp_path / "metadata.yaml"
        meta.write_text(text, encoding="utf-8")
        result = self._run(meta, "--json")
        assert result.returncode == 0, (text, result.stderr)
        assert json.loads(result.stdout)["total_topics"] == 0

    def test_both_metadata_layouts_and_empty_file_still_parse(self, tmp_path):
        for text in (self.WRAPPED, self.UNWRAPPED, ""):
            meta = tmp_path / "metadata.yaml"
            meta.write_text(text, encoding="utf-8")
            result = self._run(meta, "--json")
            assert result.returncode == 0, (text, result.stderr)
            assert json.loads(result.stdout)["total_topics"] == (0 if text == "" else 1)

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
        # Present but mistyped is not "no topics": none of these may read as
        # an empty, passing bag.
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
                  "liveliness_lease_duration": INFINITE}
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

    @pytest.mark.parametrize("line", ['""', "[]", "~", '"   "'])
    def test_an_empty_recording_is_not_an_error(self, tmp_path, line):
        topic = self.parse(tmp_path, line)
        assert topic["qos_profiles"] == [] and topic["qos_error"] == ""

    def test_a_string_that_is_not_yaml_is_kept_apart_from_an_empty_one(self, tmp_path):
        topic = self.parse(tmp_path, '"- [unclosed"')
        assert topic["qos_profiles"] == []
        assert topic["qos_error"].startswith("offered_qos_profiles is not valid YAML")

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
