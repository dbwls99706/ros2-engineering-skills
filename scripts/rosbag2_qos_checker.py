#!/usr/bin/env python3
"""Compare the QoS recorded in a rosbag2 bag with a subscriber's QoS.

metadata.yaml records the QoS each publisher offered while the bag was
recorded. This tool compares those recorded profiles with a subscriber
profile by the request/offered rules of DDS, and says so when the metadata
does not establish the answer.

Scope: the recorded publisher QoS against the given subscriber. It is not
what `ros2 bag play` offers. The player adapts its publisher to the recorded
profiles only when they agree in reliability, durability, deadline and
liveliness; when they differ it falls back to its default publisher profile,
and a QoS override given for the topic replaces both. Confirm what the player
offers with `ros2 topic info -v <topic>` while it plays.

Verdicts per topic:
    compatible     every recorded profile is established to match the subscriber
    incompatible   an established policy of a recorded profile does not match
    inconclusive   no mismatch is established, and a policy that decides the
                   answer is not established (unknown, system_default,
                   best_available, missing, unreadable, or no profile at all)
Without --sub nothing is compared: the recorded profiles are listed.

Usage:
    python rosbag2_qos_checker.py path/to/metadata.yaml
    python rosbag2_qos_checker.py path/to/metadata.yaml --sub reliable,transient_local,keep_last,1
    python rosbag2_qos_checker.py path/to/metadata.yaml --sub reliable --strict
    python rosbag2_qos_checker.py path/to/metadata.yaml --json
"""

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NoReturn, Optional

try:
    import yaml  # type: ignore[import-untyped]
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

# Import QoS types from the main checker (sibling module in scripts/).
# Note: scripts/ is intentionally not packaged — these tools are designed to
# be invoked directly as scripts (`python scripts/rosbag2_qos_checker.py`)
# from CI and from the README. Converting to a proper package would require
# changing every documented invocation, so we use the sys.path trick here.
sys.path.insert(0, os.path.dirname(__file__))
from qos_checker import (  # noqa: E402
    NO_CONNECTION, QoSProfile, Reliability, Durability, History, Liveliness,
    check_compatibility,
)

__version__ = "0.2.0"

# The numbers rmw gives each policy (rmw/types.h). They differ by policy:
# 3 is UNKNOWN for reliability, durability and history but MANUAL_BY_TOPIC
# for liveliness, whose UNKNOWN is 4 and BEST_AVAILABLE 5.
_NUMBERS: dict[str, dict[int, str]] = {
    "reliability": {0: "system_default", 1: "reliable", 2: "best_effort",
                    3: "unknown", 4: "best_available"},
    "durability": {0: "system_default", 1: "transient_local", 2: "volatile",
                   3: "unknown", 4: "best_available"},
    "history": {0: "system_default", 1: "keep_last", 2: "keep_all", 3: "unknown"},
    "liveliness": {0: "system_default", 1: "automatic", 2: "manual_by_node",
                   3: "manual_by_topic", 4: "unknown", 5: "best_available"},
}

# The names that say what a publisher offered.
_VALUES: dict[str, dict[str, Any]] = {
    "reliability": {"reliable": Reliability.RELIABLE,
                    "best_effort": Reliability.BEST_EFFORT},
    "durability": {"transient_local": Durability.TRANSIENT_LOCAL,
                   "volatile": Durability.VOLATILE},
    "history": {"keep_last": History.KEEP_LAST, "keep_all": History.KEEP_ALL},
    # MANUAL_BY_NODE is deprecated and sits between AUTOMATIC and
    # MANUAL_BY_TOPIC in strictness: like AUTOMATIC it does not satisfy a
    # MANUAL_BY_TOPIC subscriber and satisfies an AUTOMATIC one.
    "liveliness": {"automatic": Liveliness.AUTOMATIC,
                   "manual_by_node": Liveliness.AUTOMATIC,
                   "manual_by_topic": Liveliness.MANUAL_BY_TOPIC},
}

# The names that do not.
_UNSETTLED = {
    "system_default": "leaves the value to the middleware's default",
    "unknown": "does not say what the publisher offered",
    "best_available": "is settled by the middleware when it matches endpoints",
}

_DURATIONS = ("deadline", "lifespan", "liveliness_lease_duration")

# The policies the request/offered rules read. rosbag2 compares recorded
# profiles by the same five when it chooses what to offer on playback.
_DECIDING = ("reliability", "durability", "deadline", "liveliness",
             "liveliness_lease_duration")

# RMW_DURATION_INFINITE is {9223372036 s, 854775807 ns}. One nanosecond less
# is reserved for BEST_AVAILABLE on deadline and liveliness lease.
_INFINITE_NS = 9_223_372_036_854_775_807
_BEST_AVAILABLE_NS = _INFINITE_NS - 1

_NOT_RECORDED = "(not recorded)"

# Stand-ins for a policy the metadata does not establish. A sentence of the
# shared comparison is kept only when it is produced with both, that is,
# whatever the publisher offered for that policy.
_STRONGEST = {"reliability": Reliability.RELIABLE, "durability": Durability.TRANSIENT_LOCAL,
              "history": History.KEEP_LAST, "liveliness": Liveliness.MANUAL_BY_TOPIC, "depth": 1}
_WEAKEST = {"reliability": Reliability.BEST_EFFORT, "durability": Durability.VOLATILE,
            "history": History.KEEP_ALL, "liveliness": Liveliness.AUTOMATIC, "depth": 2}


@dataclass
class Policy:
    """One policy of a recorded profile: what the metadata establishes.

    *value* is the offered value, or None when the metadata does not
    establish it; *why* then says what stands in the way. A duration is held
    in nanoseconds: 0 when unspecified, math.inf when infinite.
    """
    value: Any = None
    recorded: str = _NOT_RECORDED
    why: str = ""

    @property
    def established(self) -> bool:
        return not self.why


@dataclass
class RecordedProfile:
    """A QoS profile as metadata.yaml records it, policy by policy."""
    label: str = ""
    policies: dict[str, Policy] = field(default_factory=dict)
    unreadable: str = ""

    def __getitem__(self, name: str) -> Policy:
        return self.policies[name]

    @property
    def empty(self) -> bool:
        """True when none of the policies that decide a match is recorded."""
        return all(self.policies[name].recorded == _NOT_RECORDED for name in _DECIDING)

    def summary(self) -> dict[str, str]:
        return {name: policy.recorded for name, policy in self.policies.items()}

    def stand_in(self, fill: dict[str, Any]) -> QoSProfile:
        """A profile for the shared comparison, with *fill* where nothing is established.

        Deadline and lease are left out: they are compared in nanoseconds here."""
        def pick(name: str) -> Any:
            policy = self.policies[name]
            return policy.value if policy.established else fill[name]
        return QoSProfile(reliability=pick("reliability"), durability=pick("durability"),
                          history=pick("history"), depth=pick("depth"), label=self.label,
                          liveliness=pick("liveliness"))


def _show(raw: object) -> str:
    text = json.dumps(raw, default=str)
    return text if len(text) <= 60 else text[:57] + "..."


def _enum_policy(name: str, raw: object) -> Policy:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return Policy(recorded=_show(raw), why=f"is not a {name} value")
    if isinstance(raw, int):
        word = _NUMBERS[name].get(raw)
        if word is None:
            return Policy(recorded=str(raw), why=f"is not a number rmw defines for {name}")
        recorded = f"{word} ({raw})"
    else:
        word = raw.strip().lower()
        recorded = word
    if word in _VALUES[name]:
        return Policy(value=_VALUES[name][word], recorded=recorded)
    return Policy(recorded=recorded, why=_UNSETTLED.get(word, f"is not a {name} value"))


def _whole(raw: object) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    return None


def _spell_ns(nanoseconds: int) -> str:
    """Exact: a deadline of 1.9 ms must not read as 1 ms."""
    if nanoseconds % 1_000_000 == 0:
        return f"{nanoseconds // 1_000_000} ms"
    return f"{nanoseconds} ns"


def _duration_policy(raw: object) -> Policy:
    """A duration of the metadata: nanoseconds, or a {sec, nsec} mapping."""
    total: Optional[int] = None
    if isinstance(raw, dict):
        sec = _whole(raw.get("sec"))
        nsec = _whole(raw.get("nsec", raw.get("nanosec")))
        if sec is not None and nsec is not None and sec >= 0 and nsec >= 0:
            total = sec * 1_000_000_000 + nsec
    else:
        total = _whole(raw)
    if total is None or total < 0 or total > _INFINITE_NS:
        return Policy(recorded=_show(raw), why="is not a duration")
    if total == 0:
        return Policy(value=0, recorded="unspecified")
    if total == _INFINITE_NS:
        return Policy(value=math.inf, recorded="infinite")
    if total == _BEST_AVAILABLE_NS:
        return Policy(recorded="best_available", why=_UNSETTLED["best_available"])
    return Policy(value=total, recorded=_spell_ns(total))


def _depth_policy(raw: object) -> Policy:
    depth = _whole(raw)
    if depth is None or depth < 0:
        return Policy(recorded=_show(raw), why="is not a depth")
    return Policy(value=depth, recorded=str(depth))


def _parse_yaml_qos(qos_dict: object, label: str = "") -> RecordedProfile:
    """Read one profile of rosbag2 metadata, policy by policy.

    Nothing is filled in: a policy the metadata leaves out, spells as
    unknown, system_default or best_available, or damages is returned as not
    established, with the reason, and the other policies are still read.
    """
    missing = Policy(why="is not recorded")
    if not isinstance(qos_dict, dict):
        names = (*_NUMBERS, *_DURATIONS, "depth")
        return RecordedProfile(label, {name: replace(missing) for name in names},
                               unreadable=f"{_show(qos_dict)} is not a mapping of QoS policies")
    policies: dict[str, Policy] = {}
    for name in _NUMBERS:
        policies[name] = _enum_policy(name, qos_dict[name]) if name in qos_dict else replace(missing)
    for name in _DURATIONS:
        policies[name] = _duration_policy(qos_dict[name]) if name in qos_dict else replace(missing)
    policies["depth"] = _depth_policy(qos_dict["depth"]) if "depth" in qos_dict else replace(missing)
    return RecordedProfile(label, policies)


def parse_metadata(metadata_path: str) -> list[dict]:
    """Parse rosbag2 metadata.yaml and extract topic QoS profiles.

    Returns a list of dicts with keys: topic, type, qos_profiles and
    qos_error, the reason the recorded QoS could not be read ("" otherwise).
    """
    if not HAS_YAML:
        print("Error: PyYAML is required. Install with: pip install pyyaml",
              file=sys.stderr)
        sys.exit(1)

    path = Path(metadata_path)
    if path.is_dir():
        # `ros2 bag info` and `ros2 bag play` take the bag directory.
        path = path / "metadata.yaml"
    if not path.is_file():
        print(f"Error: File not found: {path}", file=sys.stderr)
        sys.exit(1)

    def malformed(reason: str) -> NoReturn:
        # A structural error is a usage error, not a traceback, and never a
        # partial result: dropping a topic would make `--json` report fewer
        # topics than the bag holds with exit 0.
        print(f"Error: {path} is not rosbag2 metadata: {reason}", file=sys.stderr)
        sys.exit(1)

    # Bytes: PyYAML detects UTF-8/UTF-16 itself, while read_text() would use
    # the locale codec (cp949/cp1252 on Windows) and misread rosbag2's UTF-8.
    try:
        data = yaml.safe_load(path.read_bytes())
    except yaml.YAMLError as exc:
        print(f"Error: {path} is not valid YAML: {exc}", file=sys.stderr)
        sys.exit(1)

    if data is None:
        return []
    if not isinstance(data, dict):
        malformed("top level is not a mapping")

    # Handle both rosbag2 metadata formats: with the
    # rosbag2_bagfile_information wrapper and without it.
    bag_info = data.get("rosbag2_bagfile_information", data)
    if not isinstance(bag_info, dict):
        malformed("rosbag2_bagfile_information is not a mapping")

    topics_with_qos = []
    # Only an absent key means "no topics". null, "", {}, 0 or false is a
    # damaged file and must not read as an empty bag that passes.
    topics = bag_info.get("topics_with_message_count", [])
    if not isinstance(topics, list):
        malformed("topics_with_message_count is not a list")
    for index, topic_entry in enumerate(topics):
        if not isinstance(topic_entry, dict):
            malformed(f"topic entry {index} is not a mapping")
        topic_meta = topic_entry.get("topic_metadata", topic_entry)
        if not isinstance(topic_meta, dict):
            malformed(f"topic_metadata of entry {index} is not a mapping")
        topic_name = topic_meta.get("name", topic_meta.get("topic", ""))
        msg_type = topic_meta.get("type", "")

        # QoS profiles can be a YAML string or a list of dicts
        offered_qos = topic_meta.get(
            "offered_qos_profiles",
            topic_meta.get("qos_profile", ""))

        # A recording that cannot be read is kept apart from one that holds
        # no profile: the reason goes into the report.
        qos_error = ""
        if isinstance(offered_qos, str) and offered_qos:
            try:
                offered_qos = yaml.safe_load(offered_qos)
            except yaml.YAMLError as exc:
                problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
                qos_error = f"offered_qos_profiles is not valid YAML: {problem}"
                offered_qos = None
        qos_profiles: list = []
        if isinstance(offered_qos, list):
            qos_profiles = offered_qos
        elif isinstance(offered_qos, dict):
            qos_profiles = [offered_qos]
        elif offered_qos not in (None, "") and not qos_error:
            qos_error = (f"offered_qos_profiles holds {_show(offered_qos)}, "
                         "which is neither a list of profiles nor a profile")

        topics_with_qos.append({
            "topic": topic_name,
            "type": msg_type,
            "qos_profiles": qos_profiles,
            "qos_error": qos_error,
        })

    return topics_with_qos


_NEEDS = {
    "reliability": "a RELIABLE subscriber connects only to a RELIABLE publisher",
    "durability": "a TRANSIENT_LOCAL subscriber connects only to a TRANSIENT_LOCAL publisher",
    "liveliness": "a MANUAL_BY_TOPIC subscriber connects only to a MANUAL_BY_TOPIC publisher",
    "deadline": "a subscriber that requests a deadline of {} ms connects only to a publisher "
                "that offers one no longer",
    "liveliness_lease_duration": "a subscriber that requests a liveliness lease of {} ms "
                                 "connects only to a publisher that offers one no longer",
}

_DURATION_WORDS = {"deadline": ("DEADLINE", "deadline"),
                   "liveliness_lease_duration": ("LIVELINESS LEASE", "liveliness lease")}


def _requested(subscriber: QoSProfile) -> dict[str, int]:
    """The policies the subscriber requests something of, with the duration in ms.

    A policy that is absent here cannot change the answer: a BEST_EFFORT,
    VOLATILE, AUTOMATIC subscriber without deadline or lease matches every
    publisher."""
    wanted: dict[str, int] = {}
    if subscriber.reliability == Reliability.RELIABLE:
        wanted["reliability"] = 0
    if subscriber.durability == Durability.TRANSIENT_LOCAL:
        wanted["durability"] = 0
    if subscriber.deadline_ms > 0:
        wanted["deadline"] = subscriber.deadline_ms
    if subscriber.liveliness == Liveliness.MANUAL_BY_TOPIC:
        wanted["liveliness"] = 0
    if subscriber.liveliness_lease_ms > 0:
        wanted["liveliness_lease_duration"] = subscriber.liveliness_lease_ms
    return wanted


def _shared_findings(profile: RecordedProfile, subscriber: QoSProfile) -> tuple[list[str], list[str]]:
    """Issues and warnings of the shared comparison that hold whatever the
    policies the metadata does not establish are."""
    plain = replace(subscriber, deadline_ms=0, liveliness_lease_ms=0)
    strong = check_compatibility(profile.stand_in(_STRONGEST), plain)
    weak = check_compatibility(profile.stand_in(_WEAKEST), plain)
    return ([text for text in strong.issues if text in weak.issues],
            [text for text in strong.warnings if text in weak.warnings])


def _duration_findings(profile: RecordedProfile, subscriber: QoSProfile) -> tuple[list[str], list[str]]:
    """Deadline and lease by the request/offered rule, in whole nanoseconds."""
    issues: list[str] = []
    warnings: list[str] = []
    wanted = _requested(subscriber)
    for name, (title, word) in _DURATION_WORDS.items():
        offered = profile[name]
        if name not in wanted or not offered.established:
            continue
        if offered.value == 0 or offered.value == math.inf:
            issues.append(
                f"INCOMPATIBLE {title}: the recorded publisher offers no {word} "
                f"({offered.recorded}) but the subscriber requires {wanted[name]} ms. "
                f"DDS requires offered <= requested. " + NO_CONNECTION)
        elif offered.value > wanted[name] * 1_000_000:
            issues.append(
                f"INCOMPATIBLE {title}: the recorded publisher offers a {word} of "
                f"{offered.recorded}, which exceeds the {wanted[name]} ms the subscriber "
                f"requests. DDS requires offered <= requested. " + NO_CONNECTION)
    lifespan = profile["lifespan"]
    if (lifespan.established and lifespan.value and subscriber.deadline_ms > 0
            and lifespan.value < subscriber.deadline_ms * 1_000_000):
        warnings.append(
            f"Recorded publisher lifespan ({lifespan.recorded}) is shorter than the subscriber "
            f"deadline ({subscriber.deadline_ms} ms). Messages may expire before the "
            f"subscriber's deadline triggers, causing missed deadline events.")
    return issues, warnings


def _unsettled(index: int, profile: RecordedProfile, subscriber: QoSProfile) -> list[dict]:
    """The policies of one profile that decide the answer and are not established."""
    if profile.unreadable:
        return [{"profile": index, "policy": None, "recorded": None,
                 "reason": f"profile #{index}: {profile.unreadable}"}]
    if profile.empty:
        return [{"profile": index, "policy": None, "recorded": None,
                 "reason": f"profile #{index} records none of {', '.join(_DECIDING)}: "
                           "it does not say what a publisher offered"}]
    found = []
    for name, amount in _requested(subscriber).items():
        policy = profile[name]
        if policy.established:
            continue
        found.append({
            "profile": index, "policy": name, "recorded": policy.recorded,
            "reason": f"profile #{index}: {name} `{policy.recorded}` {policy.why}; "
                      + _NEEDS[name].format(amount)})
    return found


def _differing(profiles: list[RecordedProfile]) -> list[str]:
    """The deciding policies in which the recorded profiles differ."""
    readable = [profile for profile in profiles if not profile.unreadable]
    return [name for name in _DECIDING
            if len({policy.value if policy.established else ("?", policy.recorded)
                    for policy in (profile[name] for profile in readable)}) > 1]


def check_playback_compatibility(
    topics_qos: list[dict],
    subscriber_qos: Optional[QoSProfile] = None,
) -> dict:
    """Compare the recorded profiles of each topic with *subscriber_qos*.

    Returns a dict with per-topic results and an overall summary. Without a
    subscriber nothing is compared and no topic is counted compatible.
    """
    topic_results: list[dict] = []
    global_warnings: list[str] = []
    counts = {"compatible": 0, "incompatible": 0, "inconclusive": 0}

    for topic_info in topics_qos:
        topic_name = topic_info["topic"]
        qos_error = topic_info.get("qos_error", "")
        profiles = [_parse_yaml_qos(qos_dict, label=f"Recorded[{topic_name}][{i}]")
                    for i, qos_dict in enumerate(topic_info["qos_profiles"])]

        issues: list[str] = []
        warnings: list[str] = []
        unsettled: list[dict] = []

        if not profiles:
            reason = (f"the recorded QoS could not be read: {qos_error}" if qos_error
                      else "no QoS profile is recorded for the topic")
            unsettled.append({"profile": None, "policy": None, "recorded": None, "reason": reason})
            warnings.append(
                "The recorded QoS could not be read, so nothing is known of what the "
                "publishers offered." if qos_error else
                "No QoS profile recorded. rosbag2 will use default QoS for playback, which "
                "may not match the original publisher.")
            global_warnings.append(
                f"Topic '{topic_name}': " + ("recorded QoS could not be read."
                                             if qos_error else "no recorded QoS profile."))

        for index, profile in enumerate(profiles):
            if subscriber_qos is None:
                if profile.unreadable or profile.empty:
                    warnings.append(f"Could not read QoS profile #{index}.")
                continue
            unsettled.extend(_unsettled(index, profile, subscriber_qos))
            if profile.unreadable:
                continue
            for found_issues, found_warnings in (_shared_findings(profile, subscriber_qos),
                                                 _duration_findings(profile, subscriber_qos)):
                issues.extend(text for text in found_issues if text not in issues)
                warnings.extend(text for text in found_warnings if text not in warnings)

        differing = _differing(profiles)
        if differing:
            warnings.append(
                f"The recorded publishers offered different QoS ({', '.join(differing)}). "
                "On playback rosbag2 does not choose among them: it falls back to its default "
                "publisher profile unless a QoS override is given for the topic. Confirm what "
                "the player offers with `ros2 topic info -v` while it plays.")
        if any(profile["durability"].value == Durability.TRANSIENT_LOCAL for profile in profiles):
            warnings.append(
                "A TRANSIENT_LOCAL publisher was recorded. Whether the player offers "
                "TRANSIENT_LOCAL, and so whether a subscriber that joins after the message was "
                "played receives it, depends on the profile the player chooses and on any QoS "
                "override: confirm with `ros2 topic info -v` while it plays.")

        if subscriber_qos is None:
            verdict = "not_compared"
        elif issues:
            verdict = "incompatible"
        elif unsettled:
            verdict = "inconclusive"
        else:
            verdict = "compatible"
        if verdict in counts:
            counts[verdict] += 1
        topic_results.append({
            "topic": topic_name,
            "type": topic_info["type"],
            "recorded_profiles": len(profiles),
            "profiles": [profile.summary() for profile in profiles],
            "verdict": verdict,
            "issues": issues,
            "inconclusive": unsettled if subscriber_qos is not None else [],
            "warnings": warnings,
        })

    return {
        "topics": topic_results,
        "total_topics": len(topics_qos),
        "compared": subscriber_qos is not None,
        "compatible_topics": counts["compatible"],
        "incompatible_topics": counts["incompatible"],
        "inconclusive_topics": counts["inconclusive"],
        "warnings": global_warnings,
    }


_STATUS = {"compatible": "OK", "incompatible": "INCOMPATIBLE",
           "inconclusive": "INCONCLUSIVE", "not_compared": "LISTED"}

_SCOPE = ("Scope: the QoS recorded for each publisher against the given subscriber. What "
          "`ros2 bag play` offers can differ (mixed recorded profiles, QoS overrides): "
          "confirm with `ros2 topic info -v` while it plays.")


def _print_text(results: dict) -> None:
    print(f"Rosbag2 QoS Check: {results['total_topics']} topic(s)")
    print("=" * 60)
    for topic in results["topics"]:
        print(f"\n  [{_STATUS[topic['verdict']]}] {topic['topic']} ({topic['type']})")
        print(f"         Recorded QoS profiles: {topic['recorded_profiles']}")
        for index, profile in enumerate(topic["profiles"]):
            spelled = ", ".join(f"{name}={value}" for name, value in profile.items()
                                if value != _NOT_RECORDED)
            print(f"         #{index}: {spelled or 'no policy recorded'}")
        for issue in topic["issues"]:
            print(f"         [ERROR] {issue}")
        for entry in topic["inconclusive"]:
            print(f"         [UNKNOWN] {entry['reason']}")
        for warn in topic["warnings"]:
            print(f"         [WARN]  {warn}")
    print()
    if results["compared"]:
        print(f"Summary: {results['compatible_topics']} compatible, "
              f"{results['incompatible_topics']} incompatible, "
              f"{results['inconclusive_topics']} inconclusive")
    else:
        print(f"Summary: {results['total_topics']} topic(s) listed. No subscriber profile was "
              "given (--sub), so nothing was compared.")
    if results["warnings"]:
        print(f"         {len(results['warnings'])} global warning(s)")
    if results["compared"]:
        print(_SCOPE)


def main():
    parser = argparse.ArgumentParser(
        description="Compare the QoS recorded in a rosbag2 bag with a subscriber's QoS",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  %(prog)s path/to/metadata.yaml
  %(prog)s path/to/metadata.yaml --sub reliable,transient_local,keep_last,1
  %(prog)s path/to/metadata.yaml --sub reliable --strict
  %(prog)s path/to/metadata.yaml --json

Exit status: 0, or 1 when a topic is incompatible. With --strict a topic
whose answer the metadata does not establish is 1 as well.

The comparison is of the recorded publisher QoS. What `ros2 bag play` offers
can differ (mixed recorded profiles, QoS overrides): confirm with
`ros2 topic info -v <topic>` while it plays.
        """)
    parser.add_argument("--version", action="version",
                        version=f"%(prog)s {__version__}")
    parser.add_argument("metadata", help="Path to rosbag2 metadata.yaml, or the bag directory")
    parser.add_argument(
        "--sub",
        help="Subscriber QoS to check against: "
             "reliability,durability,history,depth"
             "[,deadline_ms,lifespan_ms,liveliness,liveliness_lease_ms] "
             "or shorthand: reliable, best_effort, transient_local, volatile. "
             "Without it the recorded profiles are listed and nothing is compared")
    parser.add_argument("--strict", action="store_true", default=False,
                        help="Exit 1 also when a topic is inconclusive (requires --sub)")
    parser.add_argument("--json", action="store_true", default=False,
                        help="Output results as JSON")
    args = parser.parse_args()
    if args.strict and not args.sub:
        parser.error("--strict requires --sub: without a subscriber nothing is compared")

    topics_qos = parse_metadata(args.metadata)

    sub_qos = None
    if args.sub:
        from qos_checker import parse_qos_string
        sub_qos = parse_qos_string(args.sub, "Subscriber")

    results = check_playback_compatibility(topics_qos, sub_qos)

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        _print_text(results)

    failed = results["incompatible_topics"] > 0 or (args.strict and results["inconclusive_topics"] > 0)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
