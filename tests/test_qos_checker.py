"""Tests for qos_checker.py - QoS compatibility checker."""

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import replace

import pytest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "qos_checker.py")


def run_script(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        capture_output=True, text=True,
    )


# Also import the module directly for unit-level testing
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from qos_checker import (
    QoSProfile, Reliability, Durability, History, Liveliness,
    check_compatibility, check_vendor_specific, parse_qos_string, _expand_qos_shorthand,
    DDSVendor, QOS_SHORTHANDS, PRESETS,
)


class TestQoSProfileParsing:
    def test_parse_basic_4_field(self):
        p = parse_qos_string("reliable,volatile,keep_last,10", "test")
        assert p.reliability == Reliability.RELIABLE
        assert p.durability == Durability.VOLATILE
        assert p.history == History.KEEP_LAST
        assert p.depth == 10

    def test_parse_extended_8_field(self):
        p = parse_qos_string("best_effort,transient_local,keep_all,0,100,200,manual_by_topic,300", "test")
        assert p.reliability == Reliability.BEST_EFFORT
        assert p.durability == Durability.TRANSIENT_LOCAL
        assert p.history == History.KEEP_ALL
        assert p.depth == 0
        assert p.deadline_ms == 100
        assert p.lifespan_ms == 200
        assert p.liveliness == Liveliness.MANUAL_BY_TOPIC
        assert p.liveliness_lease_ms == 300

    def test_invalid_field_count_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,volatile,keep_last", "test")

    def test_invalid_reliability_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("invalid,volatile,keep_last,5", "test")

    def test_negative_depth_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,volatile,keep_last,-1", "test")


class TestQoSShorthands:
    def test_reliable_shorthand(self):
        p = parse_qos_string("reliable", "test")
        assert p.reliability == Reliability.RELIABLE
        assert p.durability == Durability.VOLATILE
        assert p.depth == 10

    def test_best_effort_shorthand(self):
        p = parse_qos_string("best_effort", "test")
        assert p.reliability == Reliability.BEST_EFFORT

    def test_transient_local_shorthand(self):
        p = parse_qos_string("transient_local", "test")
        assert p.durability == Durability.TRANSIENT_LOCAL
        assert p.reliability == Reliability.RELIABLE

    def test_volatile_shorthand(self):
        p = parse_qos_string("volatile", "test")
        assert p.durability == Durability.VOLATILE

    def test_keep_all_shorthand(self):
        p = parse_qos_string("keep_all", "test")
        assert p.history == History.KEEP_ALL

    def test_expand_unknown_returns_unchanged(self):
        result = _expand_qos_shorthand("reliable,volatile,keep_last,5")
        assert result == "reliable,volatile,keep_last,5"

    def test_all_shorthands_registered(self):
        assert len(QOS_SHORTHANDS) >= 6

    def test_shorthand_cli(self):
        result = run_script("--pub", "reliable", "--sub", "best_effort")
        assert result.returncode == 0
        assert "COMPATIBLE" in result.stdout

    def test_shorthand_incompatible_cli(self):
        result = run_script("--pub", "best_effort", "--sub", "reliable")
        assert result.returncode != 0
        assert "INCOMPATIBLE" in result.stdout


class TestCompatibilityChecks:
    def test_matching_reliable_compatible(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 10)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 10)
        result = check_compatibility(pub, sub)
        assert result.compatible is True
        assert len(result.issues) == 0

    def test_best_effort_pub_reliable_sub_incompatible(self):
        pub = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 5)
        result = check_compatibility(pub, sub)
        assert result.compatible is False
        assert any("RELIABILITY" in i for i in result.issues)

    def test_transient_local_pub_volatile_sub_connects_without_history(self):
        # Compatible, but a late joiner gets nothing: this is how a web client
        # lost the latched /plan topic while the matrix said "Yes".
        pub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 1)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1)
        result = check_compatibility(pub, sub)
        assert result.compatible is True and result.issues == []
        assert any("late-joining subscriber receives no retained history" in w
                   for w in result.warnings)

    @pytest.mark.parametrize("publisher", [Reliability.RELIABLE, Reliability.BEST_EFFORT])
    def test_best_effort_transient_local_sub_gets_no_retained_sample(self, publisher):
        # Measured on Fast DDS 3.2 and Cyclone DDS 0.10 (Kilted): the pair connects and a late
        # joiner receives nothing published before it existed.
        pub = QoSProfile(publisher, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 1)
        sub = QoSProfile(Reliability.BEST_EFFORT, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 1)
        result = check_compatibility(pub, sub)
        assert result.compatible is True and result.issues == []
        warning, = [w for w in result.warnings if "TRANSIENT_LOCAL but BEST_EFFORT" in w]
        assert "does not receive the last sample" in warning and "rmw_zenoh_cpp delivers it" in warning

    @pytest.mark.parametrize("pub_durability,sub_reliability,sub_durability", [
        (Durability.TRANSIENT_LOCAL, Reliability.RELIABLE, Durability.TRANSIENT_LOCAL),
        (Durability.TRANSIENT_LOCAL, Reliability.BEST_EFFORT, Durability.VOLATILE),
        (Durability.VOLATILE, Reliability.BEST_EFFORT, Durability.VOLATILE),
    ])
    def test_other_pairs_carry_no_best_effort_late_joiner_warning(self, pub_durability, sub_reliability,
                                                                  sub_durability):
        pub = QoSProfile(Reliability.RELIABLE, pub_durability, History.KEEP_LAST, 1)
        sub = QoSProfile(sub_reliability, sub_durability, History.KEEP_LAST, 1)
        assert not any("TRANSIENT_LOCAL but BEST_EFFORT" in w for w in check_compatibility(pub, sub).warnings)

    def test_an_incompatible_pair_names_the_middlewares_it_holds_for(self):
        pub = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5,
                         deadline_ms=0, liveliness=Liveliness.AUTOMATIC)
        sub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 5,
                         deadline_ms=100, liveliness=Liveliness.MANUAL_BY_TOPIC, liveliness_lease_ms=500)
        result = check_compatibility(pub, sub)
        assert len(result.issues) == 5
        for issue in result.issues:
            assert issue.endswith("With a DDS middleware (Fast DDS, Cyclone DDS, Connext) the two do not "
                                  "connect and no data flows; rmw_zenoh_cpp matches them all the same.")

    def test_zenoh_matches_every_pair_and_lacks_three_policies(self):
        pub = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5,
                         deadline_ms=100, lifespan_ms=200, liveliness=Liveliness.MANUAL_BY_TOPIC)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 5)
        warnings = check_vendor_specific(pub, sub, DDSVendor.ZENOH)
        assert "no incompatible QoS" in warnings[0]
        assert [w.split(" ")[1] for w in warnings[1:]] == ["DEADLINE", "LIFESPAN", "MANUAL_BY_TOPIC"]
        plain = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 5)
        assert len(check_vendor_specific(plain, plain, DDSVendor.ZENOH)) == 1
        assert check_vendor_specific(plain, plain, DDSVendor.AUTO) == []

    def test_volatile_pub_transient_local_sub_incompatible(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1)
        sub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 1)
        result = check_compatibility(pub, sub)
        assert result.compatible is False
        assert any("DURABILITY" in i for i in result.issues)

    def test_reliable_pub_best_effort_sub_compatible_with_warning(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 5)
        sub = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5)
        result = check_compatibility(pub, sub)
        assert result.compatible is True
        assert len(result.warnings) > 0

    def test_keep_all_pub_warns(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_ALL, 0)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 10)
        result = check_compatibility(pub, sub)
        assert any("KEEP_ALL" in w for w in result.warnings)

    def test_sub_depth_less_than_pub_warns(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 20)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 5)
        result = check_compatibility(pub, sub)
        assert any("depth" in w.lower() for w in result.warnings)

    def test_deadline_incompatible(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         deadline_ms=200)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         deadline_ms=100)
        result = check_compatibility(pub, sub)
        assert result.compatible is False
        assert any("DEADLINE" in i for i in result.issues)

    def test_deadline_incompatible_pub_no_deadline(self):
        """Publisher has no deadline (infinite) but subscriber expects one."""
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         deadline_ms=0)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         deadline_ms=100)
        result = check_compatibility(pub, sub)
        assert result.compatible is False
        assert any("DEADLINE" in i for i in result.issues)

    def test_deadline_compatible_pub_has_sub_none(self):
        """Publisher has deadline, subscriber has none (infinite) — compatible."""
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         deadline_ms=100)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         deadline_ms=0)
        result = check_compatibility(pub, sub)
        assert result.compatible is True

    def test_liveliness_incompatible(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         liveliness=Liveliness.AUTOMATIC)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         liveliness=Liveliness.MANUAL_BY_TOPIC)
        result = check_compatibility(pub, sub)
        assert result.compatible is False
        assert any("LIVELINESS" in i for i in result.issues)

    def test_liveliness_lease_incompatible(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         liveliness=Liveliness.MANUAL_BY_TOPIC, liveliness_lease_ms=500)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         liveliness=Liveliness.MANUAL_BY_TOPIC, liveliness_lease_ms=200)
        result = check_compatibility(pub, sub)
        assert result.compatible is False

    def test_liveliness_lease_incompatible_pub_no_lease(self):
        """Publisher has no lease (infinite) but subscriber expects one."""
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         liveliness=Liveliness.MANUAL_BY_TOPIC, liveliness_lease_ms=0)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         liveliness=Liveliness.MANUAL_BY_TOPIC, liveliness_lease_ms=200)
        result = check_compatibility(pub, sub)
        assert result.compatible is False
        assert any("LIVELINESS LEASE" in i for i in result.issues)

    def test_depth_zero_keep_last_warns(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 0)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1)
        result = check_compatibility(pub, sub)
        assert any("depth=0" in w for w in result.warnings)

    def test_lifespan_shorter_than_deadline_warns(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         lifespan_ms=50)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                         deadline_ms=100)
        result = check_compatibility(pub, sub)
        assert any("lifespan" in w.lower() for w in result.warnings)


class TestPresets:
    def test_all_presets_exist(self):
        expected = {"sensor", "command", "map", "diagnostics",
                    "parameter_events", "action_feedback", "safety_heartbeat"}
        assert set(PRESETS.keys()) == expected

    def test_sensor_preset_is_best_effort(self):
        assert PRESETS["sensor"]["pub"].reliability == Reliability.BEST_EFFORT
        assert PRESETS["sensor"]["sub"].reliability == Reliability.BEST_EFFORT

    def test_map_preset_is_transient_local(self):
        assert PRESETS["map"]["pub"].durability == Durability.TRANSIENT_LOCAL
        assert PRESETS["map"]["sub"].durability == Durability.TRANSIENT_LOCAL

    def test_safety_heartbeat_has_deadline(self):
        pub = PRESETS["safety_heartbeat"]["pub"]
        assert pub.deadline_ms == 500
        assert pub.lifespan_ms == 1000

    def test_command_preset_has_deadline_and_lifespan(self):
        """Command preset must match engineering-principles.md Principle 6.

        The Command velocity row declares deadline=100ms and lifespan=200ms for
        command topics (stale-command protection). The preset previously omitted
        both, so the written reference and `qos_checker.py --preset command`
        produced different QoS recommendations for the same task. Both pub and
        sub use the same values: DDS RxO requires offered<=requested for deadline
        and the symmetric pair keeps the preset self-compatible.
        """
        pub = PRESETS["command"]["pub"]
        sub = PRESETS["command"]["sub"]
        assert pub.deadline_ms == 100
        assert pub.lifespan_ms == 200
        assert sub.deadline_ms == 100
        assert sub.lifespan_ms == 200

    def test_command_preset_matches_skill_md_table(self):
        """Cross-document regression: parse engineering-principles.md's QoS defaults table and
        confirm the `command` preset values are still the same numbers as the
        "Command velocity" row. If a contributor edits one source without the
        other, this fails and points them at the drift.
        """
        skill_md_path = os.path.join(
            os.path.dirname(__file__), '..', 'references/engineering-principles.md')
        with open(skill_md_path, 'r', encoding='utf-8') as fh:
            skill = fh.read()
        # Find the "Command velocity" row of the QoS defaults table.
        row_match = re.search(
            r'\|\s*Command velocity\s*\|([^\n]+)\|',
            skill)
        assert row_match is not None, (
            'engineering-principles.md QoS defaults table is missing the Command velocity row'
        )
        cells = [c.strip() for c in row_match.group(1).split('|')]
        # Table columns: Reliability | Durability | History | Depth | Deadline | Lifespan
        assert len(cells) >= 6, (
            f'Command velocity row has unexpected shape: {cells!r}'
        )
        deadline_cell, lifespan_cell = cells[4], cells[5]
        deadline_match = re.search(r'(\d+)\s*ms', deadline_cell)
        lifespan_match = re.search(r'(\d+)\s*ms', lifespan_cell)
        assert deadline_match is not None, (
            f'Command velocity deadline cell unparseable: {deadline_cell!r}'
        )
        assert lifespan_match is not None, (
            f'Command velocity lifespan cell unparseable: {lifespan_cell!r}'
        )
        skill_deadline = int(deadline_match.group(1))
        skill_lifespan = int(lifespan_match.group(1))
        pub = PRESETS["command"]["pub"]
        assert pub.deadline_ms == skill_deadline, (
            f'qos_checker.py "command" preset deadline_ms={pub.deadline_ms} '
            f'drifted from engineering-principles.md table value {skill_deadline}'
        )
        assert pub.lifespan_ms == skill_lifespan, (
            f'qos_checker.py "command" preset lifespan_ms={pub.lifespan_ms} '
            f'drifted from engineering-principles.md table value {skill_lifespan}'
        )

    def test_parameter_events_depth(self):
        assert PRESETS["parameter_events"]["pub"].depth == 1000

    def test_all_presets_self_compatible(self):
        for name, profiles in PRESETS.items():
            result = check_compatibility(profiles["pub"], profiles["sub"])
            assert result.compatible is True, f"Preset '{name}' is not self-compatible"


class TestCLI:
    def test_preset_sensor(self):
        result = run_script("--preset", "sensor")
        assert result.returncode == 0
        assert "COMPATIBLE" in result.stdout

    def test_incompatible_returns_nonzero(self):
        result = run_script(
            "--pub", "best_effort,volatile,keep_last,5",
            "--sub", "reliable,volatile,keep_last,5",
        )
        assert result.returncode != 0
        assert "INCOMPATIBLE" in result.stdout

    def test_json_output(self):
        result = run_script(
            "--pub", "reliable,volatile,keep_last,1",
            "--sub", "reliable,volatile,keep_last,1",
            "--json",
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data["compatible"] is True
        assert "publisher" in data
        assert "subscriber" in data

    def test_json_output_incompatible(self):
        result = run_script(
            "--pub", "best_effort,volatile,keep_last,5",
            "--sub", "reliable,volatile,keep_last,5",
            "--json",
        )
        data = json.loads(result.stdout)
        assert data["compatible"] is False
        assert len(data["errors"]) > 0

    def test_no_args_shows_help(self):
        result = run_script()
        assert result.returncode != 0

    def test_multiline_help_example_can_be_copied_and_run(self):
        help_text = run_script('--help').stdout
        example = help_text.split('Examples:\n', 1)[1].split('\n\n', 1)[0]
        lines = example.splitlines()[-2:]
        assert lines[0].endswith('\\')
        assert lines[1].lstrip().startswith('--sub ')
        argv = shlex.split('\n'.join(lines).replace('\\\n', ''))
        result = run_script(*argv[1:])
        assert result.returncode == 1
        report = json.loads(result.stdout)
        assert report['compatible'] is False
        assert report['publisher']['deadline_ms'] == 100.0
        assert report['subscriber']['deadline_ms'] == 50.0

    def test_preset_rejects_pub_sub(self):
        # --preset must not silently discard user-supplied profiles
        result = run_script("--preset", "sensor", "--sub", "reliable")
        assert result.returncode == 2
        assert "cannot be combined" in result.stderr
        result = run_script("--preset", "sensor",
                            "--pub", "best_effort,volatile,keep_last,5")
        assert result.returncode == 2
        assert "cannot be combined" in result.stderr

    @pytest.mark.parametrize("args", [("--sub", ""), ("--pub", ""), ("--pub=", "--sub=")])
    def test_preset_rejects_an_empty_pub_or_sub(self, args):
        # The option was given: an unset variable is not a reason to answer for the preset.
        result = run_script("--preset", "sensor", *args)
        assert result.returncode == 2 and result.stdout == ""
        assert "cannot be combined" in result.stderr

    @pytest.mark.parametrize("pub, sub, label", [("", "reliable", "''"), ("reliable", "", "''"), ("", "", "''"),
                                                 (" ", "reliable", "' '")])
    def test_an_empty_profile_is_an_invalid_profile(self, pub, sub, label):
        result = run_script("--pub", pub, "--sub", sub, "--json")
        assert result.returncode == 1 and result.stdout == ""
        assert "QoS profile must have 4 or 8" in result.stderr and f"Got: {label}" in result.stderr

    @pytest.mark.parametrize("args", [(), ("--pub", "reliable"), ("--sub", "reliable"), ("--sub", "")])
    def test_a_missing_profile_is_said(self, args):
        result = run_script(*args)
        assert result.returncode == 1 and "Provide either --preset or both" in result.stderr

    def test_extended_format_cli(self):
        result = run_script(
            "--pub", "reliable,volatile,keep_last,1,100,0,automatic,0",
            "--sub", "reliable,volatile,keep_last,1,200,0,automatic,0",
        )
        assert result.returncode == 0


class TestParsingErrorPaths:
    """Test error-handling paths in parse_qos_string for coverage."""

    def test_invalid_durability_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,invalid,keep_last,5", "test")

    def test_invalid_history_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,volatile,invalid,5", "test")

    def test_non_numeric_depth_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,volatile,keep_last,abc", "test")

    def test_negative_deadline_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,volatile,keep_last,5,-1,0,automatic,0", "test")

    def test_negative_lifespan_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,volatile,keep_last,5,0,-1,automatic,0", "test")

    def test_invalid_liveliness_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,volatile,keep_last,5,0,0,invalid,0", "test")

    def test_negative_liveliness_lease_exits(self):
        with pytest.raises(SystemExit):
            parse_qos_string("reliable,volatile,keep_last,5,0,0,automatic,-1", "test")


class TestMainFunction:
    """Test main() directly for coverage."""

    def test_main_preset(self, monkeypatch):
        from qos_checker import main
        monkeypatch.setattr(
            "sys.argv", ["qos_checker.py", "--preset", "sensor"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_custom_profiles(self, monkeypatch):
        from qos_checker import main
        monkeypatch.setattr(
            "sys.argv", ["qos_checker.py",
                         "--pub", "reliable,volatile,keep_last,1",
                         "--sub", "reliable,volatile,keep_last,1"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_incompatible(self, monkeypatch):
        from qos_checker import main
        monkeypatch.setattr(
            "sys.argv", ["qos_checker.py",
                         "--pub", "best_effort,volatile,keep_last,5",
                         "--sub", "reliable,volatile,keep_last,5"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1

    def test_main_json_output(self, monkeypatch):
        from qos_checker import main
        monkeypatch.setattr(
            "sys.argv", ["qos_checker.py",
                         "--preset", "command", "--json"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_no_args_exits(self, monkeypatch):
        from qos_checker import main
        monkeypatch.setattr("sys.argv", ["qos_checker.py"])
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1


class TestPrintFunctions:
    """Test print/display functions for coverage."""

    def test_print_result_compatible(self, capsys):
        from qos_checker import print_result
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1, "Pub")
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1, "Sub")
        result = check_compatibility(pub, sub)
        print_result(pub, sub, result)
        captured = capsys.readouterr()
        assert "COMPATIBLE" in captured.out

    def test_print_result_incompatible(self, capsys):
        from qos_checker import print_result
        pub = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE,
                         History.KEEP_LAST, 5, "Pub")
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 5, "Sub")
        result = check_compatibility(pub, sub)
        print_result(pub, sub, result)
        captured = capsys.readouterr()
        assert "INCOMPATIBLE" in captured.out
        assert "ERROR" in captured.out
        assert "Suggestions" in captured.out

    def test_print_result_json(self, capsys):
        from qos_checker import print_result_json
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1, "Pub")
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1, "Sub")
        result = check_compatibility(pub, sub)
        print_result_json(pub, sub, result)
        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["compatible"] is True


class TestVersion:
    def test_version_flag(self):
        result = run_script("--version")
        assert result.returncode == 0
        import qos_checker
        assert result.stdout.split() == ["qos_checker.py", qos_checker.__version__]


class TestQoSProfileDisplay:
    def test_str_representation(self):
        p = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 10, "Test")
        s = str(p)
        assert "[Test]" in s
        assert "reliable" in s
        assert "volatile" in s

    def test_to_dict(self):
        p = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 10, "Test")
        d = p.to_dict()
        assert d["reliability"] == "reliable"
        assert d["durability"] == "volatile"
        assert d["depth"] == 10


class TestPolicyPairWording:
    """A note about one pair of policies never says that the whole pair connects."""

    CONNECTS = ("connection is made", "This is compatible")

    def test_incompatible_pair_warnings_do_not_assert_a_connection(self):
        pub = QoSProfile(Reliability.BEST_EFFORT, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 1)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1)
        result = check_compatibility(pub, sub)
        assert result.compatible is False
        assert not any(phrase in w for w in result.warnings for phrase in self.CONNECTS)
        assert any("late-joining subscriber receives no retained history" in w for w in result.warnings)

    @pytest.mark.parametrize("pub,sub", [
        (QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 5),
         QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5, deadline_ms=100)),
        (QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 5),
         QoSProfile(Reliability.BEST_EFFORT, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 5,
                    liveliness_lease_ms=500)),
        (QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 5),
         QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 5,
                    liveliness=Liveliness.MANUAL_BY_TOPIC)),
    ])
    def test_three_incompatible_pairs_carry_no_connection_claim(self, pub, sub):
        result = check_compatibility(pub, sub)
        assert result.compatible is False and result.warnings
        assert not any(phrase in w for w in result.warnings for phrase in self.CONNECTS)

    @pytest.mark.parametrize("changed", [{"deadline_ms": 100}, {}])
    def test_the_wording_does_not_depend_on_the_verdict(self, changed):
        # compatible and incompatible variants of one pair say the same words (rosbag2 and
        # qos_audit intersect the warnings of several comparisons)
        base = check_compatibility(
            QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 5),
            QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5))
        other = check_compatibility(
            QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 5),
            QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 5, **changed))
        assert base.warnings == other.warnings

    def test_qos_audit_evaluation_carries_no_connection_claim(self):
        import qos_audit
        pub = qos_audit.AuditProfile(reliability=qos_audit.BEST_EFFORT, durability=qos_audit.TRANSIENT_LOCAL,
                                     history=qos_audit.KEEP_LAST, depth=1, liveliness=qos_audit.AUTOMATIC)
        sub = qos_audit.AuditProfile(reliability=qos_audit.RELIABLE, durability=qos_audit.VOLATILE,
                                     history=qos_audit.KEEP_LAST, depth=1, liveliness=qos_audit.AUTOMATIC)
        evaluation = qos_audit.evaluate(pub, sub)
        assert evaluation.status == qos_audit.INCOMPATIBLE
        assert evaluation.warnings
        assert not any(phrase in w for w in evaluation.warnings for phrase in self.CONNECTS)

    def test_rosbag2_without_recorded_reliability_keeps_the_note(self):
        import rosbag2_qos_checker
        results = rosbag2_qos_checker.check_playback_compatibility(
            [{"topic": "/sample", "type": "x/msg/Y", "qos_error": "",
              "qos_profiles": [{"durability": "transient_local"}]}],
            parse_qos_string("best_effort,volatile,keep_last,10", "Subscriber"))
        warnings = results["topics"][0]["warnings"]
        assert any("late-joining subscriber receives no retained history" in w for w in warnings)
        assert not any(phrase in w for w in warnings for phrase in self.CONNECTS)


# What an advice of the checker asks for, as the changes that a user makes: (publisher, subscriber).
ADVICE = {
    "change the subscriber to RELIABLE": ({}, {"reliability": Reliability.RELIABLE}),
    "change both sides to RELIABLE": ({"reliability": Reliability.RELIABLE}, {"reliability": Reliability.RELIABLE}),
    "request TRANSIENT_LOCAL on the subscriber. Over Fast DDS and Cyclone DDS both sides then also have to be RELIABLE":
        ({"reliability": Reliability.RELIABLE},
         {"reliability": Reliability.RELIABLE, "durability": Durability.TRANSIENT_LOCAL}),
}


class TestAdviceForTheLastSample:
    """Following an advice must not end in a pair that does not connect."""

    @staticmethod
    def pair(pub_reliability, pub_durability, sub_reliability, sub_durability):
        return (QoSProfile(pub_reliability, pub_durability, History.KEEP_LAST, 1),
                QoSProfile(sub_reliability, sub_durability, History.KEEP_LAST, 1))

    @pytest.mark.parametrize("sub_durability", list(Durability))
    @pytest.mark.parametrize("sub_reliability", list(Reliability))
    @pytest.mark.parametrize("pub_durability", list(Durability))
    @pytest.mark.parametrize("pub_reliability", list(Reliability))
    def test_every_advice_leads_to_a_pair_that_gets_the_sample(self, pub_reliability, pub_durability,
                                                               sub_reliability, sub_durability):
        pub, sub = self.pair(pub_reliability, pub_durability, sub_reliability, sub_durability)
        result = check_compatibility(pub, sub)
        texts = result.warnings + result.suggestions
        assert not any("Request RELIABLE on the subscriber." in text for text in texts)
        followed = [change for advice, change in ADVICE.items() if any(advice in text for text in texts)]
        # The publisher keeps its last sample and this subscriber does not get it over DDS.
        lost = pub_durability == Durability.TRANSIENT_LOCAL and result.compatible and (
            Reliability.BEST_EFFORT in (pub_reliability, sub_reliability) or sub_durability == Durability.VOLATILE)
        assert bool(followed) == (lost or pub_durability == Durability.TRANSIENT_LOCAL
                                  and sub_durability == Durability.VOLATILE)
        for pub_change, sub_change in followed:
            after = check_compatibility(replace(pub, **pub_change), replace(sub, **sub_change))
            assert after.compatible, after.issues
            assert not any("last sample" in text for text in after.warnings + after.suggestions)
            # "the publisher first": the pair also connects between the two changes
            assert not result.compatible or check_compatibility(replace(pub, **pub_change), sub).compatible

    @pytest.mark.parametrize("publisher", list(Reliability))
    def test_the_warning_is_the_same_for_every_publisher(self, publisher):
        # qos_audit shows only the warnings, and the bag checker only those that hold for
        # every reliability the metadata may stand for.
        pub, sub = self.pair(publisher, Durability.TRANSIENT_LOCAL, Reliability.BEST_EFFORT,
                             Durability.TRANSIENT_LOCAL)
        warning, = [w for w in check_compatibility(pub, sub).warnings if "last sample" in w]
        assert "the publisher has to offer RELIABLE and the subscriber has to request it" in warning
        assert "Over DDS a RELIABLE subscriber does not connect to a BEST_EFFORT publisher" in warning
        assert "rmw_zenoh_cpp delivers it" in warning

    @pytest.mark.parametrize("publisher,advice", [
        ("reliable", "change the subscriber to RELIABLE"), ("best_effort", "change both sides to RELIABLE")])
    def test_the_command_line_shows_the_advice_for_a_compatible_pair(self, publisher, advice):
        profiles = ("--pub", f"{publisher},transient_local,keep_last,1",
                    "--sub", "best_effort,transient_local,keep_last,1")
        text, data = run_script(*profiles), run_script(*profiles, "--json")
        assert (text.returncode, data.returncode) == (0, 0)
        assert advice in text.stdout
        suggestion, = json.loads(data.stdout)["suggestions"]
        assert advice in suggestion
        assert ("If the publisher cannot be changed" in suggestion) == (publisher == "best_effort")

    def test_a_pair_that_gets_the_sample_has_no_advice(self):
        result = check_compatibility(*self.pair(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL,
                                                Reliability.RELIABLE, Durability.TRANSIENT_LOCAL))
        assert result.compatible and result.suggestions == []
        assert not any("last sample" in w for w in result.warnings)
