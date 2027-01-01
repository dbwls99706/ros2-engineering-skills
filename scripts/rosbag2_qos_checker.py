#!/usr/bin/env python3
"""Compare the QoS recorded in a rosbag2 bag with a subscriber's QoS.

metadata.yaml records the QoS each publisher offered while the bag was
recorded. This tool compares those recorded profiles with a subscriber
profile by the request/offered rules of DDS, and says so when the metadata
does not establish the answer.

Scope: the recorded publisher QoS against the given subscriber. It is not
what `ros2 bag play` offers. A QoS override given for the topic comes first.
Without one, a player that reads the recorded profiles offers them only when
they agree in reliability, durability, deadline and liveliness, and falls
back to its default publisher profile when they differ. Confirm what the
player offers with `ros2 topic info -v <topic>` while it plays.

Verdicts per topic:
    compatible     every recorded profile is established to match the subscriber
    incompatible   an established policy of a recorded profile does not match
    inconclusive   no mismatch is established, and a policy that decides the
                   answer is not established (unknown, system_default,
                   best_available, missing, unreadable, or no profile at all)
Without --sub nothing is compared: the recorded profiles are listed.

Exit status: 1 when the metadata was read and compared and a topic is
incompatible, and with --strict when a topic is inconclusive; otherwise 0.
Metadata that cannot be read as a whole is 1 as well, with the reason on
stderr and nothing on stdout; a file without a list of topics, or with a key
written twice in one mapping, is such metadata, while an empty list is a bag
without topics. A value inside it that cannot be read is reported in the
result and never ends the run.

A policy counts as rosbag2 reads it: a number, quoted or not, or a lowercase
name, and all policies of a profile in the form of its history. Up to metadata
version 8 the profiles are a list inside a string, from version 9 on a list;
without a version both are read. A duration in whole nanoseconds or as
{sec, nanosec} is read here as well, although rosbag2 takes {sec, nsec} only.
The first field of a topic that rosbag2 cannot read is a warning.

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
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, NoReturn, Optional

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
import source_encoding  # noqa: E402

__version__ = "0.3.0"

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
    # MANUAL_BY_TOPIC subscriber and satisfies an AUTOMATIC one. rmw has a
    # number and no name for it, so rosbag2 reads the name as UNKNOWN. Some
    # writers record it, and then it is what the publisher offered.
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
# {sec, nsec} that Fast DDS and Connext recorded for infinite on Foxy. rosbag2 reads both as infinite.
_FOXY_INFINITE = {(0x7FFFFFFF, 0xFFFFFFFF), (0x7FFFFFFF, 0x7FFFFFFF)}
_INT_MAX = 2 ** 31 - 1

_NOT_RECORDED = "(not recorded)"
# Stands for a key the metadata does not hold, which is not a null value.
_ABSENT: Any = object()
_BOOLEANS = {"true", "false", "yes", "no", "on", "off", "y", "n"}  # as yaml-cpp reads them

# A recorded value is shown, never trusted: it is cut while it is walked, so
# that no alias, nesting, number or character of the file can end the report.
_SHOWN = 60          # characters of a value
_NAME_SHOWN = 256    # characters of a topic name or type
_WALK_DEPTH = 4      # levels of nesting
_WALK_ITEMS = 24     # entries, over the whole value
_INT_BITS = 128      # str() of a longer integer can raise
_SIZE_MAX = 2 ** 64 - 1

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

    *value* is the offered value as the request/offered rules read it, or
    None when the metadata does not establish it; *why* then says what stands
    in the way. A duration is held in nanoseconds: 0 when unspecified,
    math.inf when infinite.

    *key* is the recorded policy value as rosbag2 compares profiles with each
    other: the rmw name of an enum, the nanoseconds of a duration. It keeps
    apart what *value* does not (MANUAL_BY_NODE and AUTOMATIC) and is None
    when the metadata holds no rmw value for the policy.
    """
    value: Any = None
    recorded: str = _NOT_RECORDED
    why: str = ""
    key: Any = None

    @property
    def established(self) -> bool:
        return not self.why


@dataclass
class RecordedProfile:
    """A QoS profile as metadata.yaml records it, policy by policy."""
    label: str = ""
    policies: dict[str, Policy] = field(default_factory=dict)
    unreadable: str = ""
    refused: str = ""  # the first field that rosbag2 cannot read, and why

    def __getitem__(self, name: str) -> Policy:
        return self.policies[name]

    @property
    def empty(self) -> bool:
        """True when none of the policies that decide a match is recorded."""
        return all(self.policies[name].recorded == _NOT_RECORDED for name in _DECIDING)

    @property
    def incomplete(self) -> bool:
        """True when a policy is left out or holds no rmw value."""
        return bool(self.unreadable) or any(policy.key is None for policy in self.policies.values())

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


def _spell_int(number: int) -> str:
    """The digits, unless there are too many to matter: str() of a very long
    integer raises, and YAML reads a hexadecimal of any length."""
    if number.bit_length() > _INT_BITS:
        return f"<integer of {number.bit_length()} bits>"
    return str(number)


def _spell_text(text: str, limit: int = _SHOWN) -> str:
    """Bounded and printable: a lone surrogate or a control character would
    end text output where it stands, so it is written as its escape."""
    spelled = "".join(char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
                      for char in text[:limit])
    return spelled + "..." if len(text) > limit else spelled


def _plain(raw: object, budget: list[int], depth: int = 0) -> Any:
    """*raw* as JSON can write it, cut while it is walked.

    *budget* is shared by the whole value: a structure that aliases repeat
    is not expanded, and one that contains itself ends."""
    budget[0] -= 1
    if budget[0] < 0 or depth > _WALK_DEPTH:
        return "..."
    if raw is None or isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw if raw.bit_length() <= _INT_BITS else _spell_int(raw)
    if isinstance(raw, float):
        return raw if math.isfinite(raw) else str(raw)
    if isinstance(raw, str):
        return _spell_text(raw)
    if isinstance(raw, dict):
        mapping: dict[str, Any] = {}
        for key, value in raw.items():
            if budget[0] <= 0:
                mapping["..."] = "..."
                break
            mapping[_spell_key(key)] = _plain(value, budget, depth + 1)
        return mapping
    if isinstance(raw, (list, tuple, set, frozenset)):
        items: list[Any] = []
        for value in raw:
            if budget[0] <= 0:
                items.append("...")
                break
            items.append(_plain(value, budget, depth + 1))
        # A set has no order of its own; its members are scalars.
        return sorted(items, key=repr) if isinstance(raw, (set, frozenset)) else items
    return _spell_scalar(raw)


def _spell_scalar(raw: object) -> str:
    """A date, a timestamp, bytes: what YAML reads and JSON does not write."""
    if isinstance(raw, (bytes, bytearray)):
        return _spell_text(repr(bytes(raw[:_SHOWN])))
    return _spell_text(str(raw))


def _spell_key(key: object) -> str:
    """A mapping key of YAML is a scalar; JSON takes text only."""
    if isinstance(key, str):
        return _spell_text(key)
    if key is None or isinstance(key, bool):
        return json.dumps(key)
    if isinstance(key, int):
        return _spell_int(key)
    return _spell_scalar(key)


def _show(raw: object) -> str:
    """A recorded value for a message. Never raises."""
    text = json.dumps(_plain(raw, [_WALK_ITEMS]))
    return text if len(text) <= _SHOWN else text[:_SHOWN - 3] + "..."


def _name(raw: object) -> str:
    """A topic name or type as the report writes it."""
    return _spell_text(raw, _NAME_SHOWN) if isinstance(raw, str) else _show(raw)


# yaml-cpp reads a number from the text of a scalar with a C++ stream. Quotes
# make no difference; white space may follow the number, not come before it.
_NUMBER = re.compile(r"([+-]?)(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)\s*", re.ASCII)


def _number(raw: object) -> Optional[int]:
    """The integer yaml-cpp reads from a value, None when it reads none. 10.0 is no integer to it."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    found = _NUMBER.fullmatch(raw) if isinstance(raw, str) and len(raw) <= _SHOWN else None
    if found is None:
        return None
    sign, digits = found.groups()
    base = 16 if digits[1:2] in ("x", "X") else 8 if digits[0] == "0" else 10
    return int(sign + digits, base)


def _enum_policy(name: str, raw: object, history: object = _ABSENT) -> Policy:
    """A policy that is recorded as a number or a name. With a number from 0
    to 3 for the history rosbag2 reads the others as numbers, else as names."""
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return Policy(recorded=_show(raw), why=f"is not a {name} value")
    number = _number(raw)
    if number is not None:
        word = _NUMBERS[name].get(number)
        if word is None:
            return Policy(recorded=_spell_int(number), why=f"is not a number rmw defines for {name}")
        recorded = f"{word} ({number})"
    else:
        word = str(raw)
        recorded = _spell_text(word)
    if history is not _ABSENT and (number is not None) is not (_number(history) in _NUMBERS["history"]):
        if number is None:
            why = "is a name beside a history that is a number: rosbag2 after Humble reads numbers only there"
        elif _number(history) is None:
            why = "is a number beside a history that is a name: rosbag2 after Humble reads names only there"
        else:
            why = "is not established either: rosbag2 after Humble reads it as unknown beside that history number"
        return Policy(recorded=recorded, why=why)
    if word in _VALUES[name]:
        return Policy(value=_VALUES[name][word], recorded=recorded, key=word)
    if word in _NUMBERS[name].values():
        return Policy(recorded=recorded, why=_UNSETTLED[word], key=word)
    return Policy(recorded=recorded, why=f"is not a {name} value")


def _spell_ns(nanoseconds: int) -> str:
    """Exact: a deadline of 1.9 ms must not read as 1 ms."""
    if nanoseconds % 1_000_000 == 0:
        return f"{nanoseconds // 1_000_000} ms"
    return f"{nanoseconds} ns"


def _duration_policy(raw: object) -> Policy:
    """A duration of the metadata: nanoseconds, or a {sec, nsec} mapping."""
    total: Optional[int] = None
    if isinstance(raw, dict):
        sec = _number(raw.get("sec"))
        nsec = _number(raw.get("nsec", raw.get("nanosec")))
        if (sec, nsec) in _FOXY_INFINITE:
            total = _INFINITE_NS
        elif sec is not None and nsec is not None and sec >= 0 and nsec >= 0:
            total = sec * 1_000_000_000 + nsec
    else:
        total = _number(raw)
    if total is None or total < 0 or total > _INFINITE_NS:
        return Policy(recorded=_show(raw), why="is not a duration")
    if total == 0:
        return Policy(value=0, recorded="unspecified", key=0)
    if total == _INFINITE_NS:
        return Policy(value=math.inf, recorded="infinite", key=total)
    if total == _BEST_AVAILABLE_NS:
        return Policy(recorded="best_available", why=_UNSETTLED["best_available"], key=total)
    return Policy(value=total, recorded=_spell_ns(total), key=total)


def _depth_policy(raw: object) -> Policy:
    depth = _number(raw)
    if depth is None or depth < 0 or depth > _SIZE_MAX:
        return Policy(recorded=_show(raw), why="is not a depth")
    return Policy(value=depth, recorded=str(depth), key=depth)


def _refused(profile: dict) -> str:
    """The first field of a profile that rosbag2 after Humble cannot read, with the reason, "" when it reads all.

    In the order of its code: any scalar is a name to it, and the depth is read only for keep_last."""
    def problem(name: str, wanted: str, reads: Callable[[Any], bool]) -> str:
        if name not in profile:
            return f"{name} is missing"
        return "" if reads(profile[name]) else f"{name} `{_show(profile[name])}` is not {wanted}"

    def is_int(value: Any) -> bool:
        number = _number(value)
        return number is not None and -_INT_MAX - 1 <= number <= _INT_MAX

    def is_name(value: Any) -> bool:
        return not isinstance(value, (dict, list, set))

    def is_duration(value: Any) -> bool:
        parts = [_number(value.get(key)) for key in ("sec", "nsec")] if isinstance(value, dict) else [None]
        return all(part is not None and 0 <= part <= _SIZE_MAX for part in parts)

    def is_bool(value: Any) -> bool:
        return isinstance(value, bool) or isinstance(value, str) and value.lower() in _BOOLEANS

    history = profile.get("history")
    word = _NUMBERS["history"].get(_number(history), "")  # type: ignore[arg-type]
    enums = ("a number, as the history is", is_int) if word else ("a name", is_name)
    checks: list[tuple[str, str, Callable[[Any], bool]]] = [("history", "a number or a name", is_name)]
    checks += [(name, *enums) for name in ("reliability", "durability", "liveliness")]
    if "keep_last" in (word, history if isinstance(history, str) else ""):
        checks.append(("depth", "an integer of 32 bits", is_int))
    checks += [(name, "a mapping of sec and nsec", is_duration) for name in _DURATIONS]
    checks.append(("avoid_ros_namespace_conventions", "true or false", is_bool))
    return next(filter(None, (problem(*check) for check in checks)), "")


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
        policies[name] = (_enum_policy(name, qos_dict[name], qos_dict.get("history", _ABSENT))
                          if name in qos_dict else replace(missing))
    for name in _DURATIONS:
        policies[name] = _duration_policy(qos_dict[name]) if name in qos_dict else replace(missing)
    policies["depth"] = _depth_policy(qos_dict["depth"]) if "depth" in qos_dict else replace(missing)
    return RecordedProfile(label, policies, refused=_refused(qos_dict))


# What loading YAML raises besides its own error: an integer too long to
# convert (ValueError) and nesting deeper than the interpreter's stack.
_UNLOADABLE: tuple[type[BaseException], ...] = (
    (yaml.YAMLError, ValueError, RecursionError) if HAS_YAML else (ValueError, RecursionError))


def _load(text: Any, whole: bool = False) -> Any:
    """The YAML document of *text*, as yaml-cpp and PyYAML type it; raises _Unloadable.

    A key written twice in one mapping is refused: rosbag2 would read the first
    value and PyYAML the last, so neither is reported as the recorded one.
    Every exception PyYAML raises while it builds a value is caught by
    source_encoding.load_yaml: an explicit `!!bool maybe` (KeyError) or
    `!!timestamp x` (AttributeError) is a file or string that cannot be read,
    never a traceback.
    """
    data, failure = source_encoding.load_yaml(text, "generic", single=True)
    if failure is None:
        return data
    error = failure.error
    if error is not None and isinstance(error, _UNLOADABLE):
        raise _Unloadable(_why_unloadable(error, whole))
    raise _Unloadable(str(failure))


class _Unloadable(Exception):
    """YAML that cannot be loaded; str() is the reason, as _why_unloadable() gives it."""


def _why_unloadable(exc: BaseException, whole: bool = False) -> str:
    """Why YAML did not load. For the file as a whole the lines that say
    where are kept; for a QoS string of one topic the problem alone."""
    if isinstance(exc, RecursionError):
        return "it is nested too deeply to read"
    lines = str(exc).splitlines() or [type(exc).__name__]
    if whole:
        return "\n".join(_spell_text(line, 200) for line in lines[:8])
    return _spell_text(str(getattr(exc, "problem", None) or lines[0]), 200)


def parse_metadata(metadata_path: str) -> list[dict]:
    """Parse rosbag2 metadata.yaml and extract topic QoS profiles.

    Returns a list of dicts with keys: topic, type, qos_profiles and
    qos_error, the reason the recorded QoS could not be read ("" otherwise).
    """
    if not HAS_YAML:
        print("Error: PyYAML is required. Install with: pip install pyyaml",
              file=sys.stderr)
        sys.exit(1)

    if not metadata_path:  # Path("") would be the current directory
        print("Error: the path of the metadata is empty", file=sys.stderr)
        sys.exit(1)
    path = Path(metadata_path)
    if os.path.isdir(path):  # Path.is_dir() raises up to Python 3.13 when it cannot be told
        # `ros2 bag info` and `ros2 bag play` take the bag directory.
        path = path / "metadata.yaml"
    if not os.path.isfile(path):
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
        content = path.read_bytes()
    except OSError as exc:
        print(f"Error: cannot read {path}: {exc}", file=sys.stderr)
        sys.exit(1)
    try:
        data = _load(content, whole=True)
    except _Unloadable as exc:
        print(f"Error: {path} is not valid YAML: {exc}", file=sys.stderr)
        sys.exit(1)

    if data is None:
        malformed("the file holds no document")
    if not isinstance(data, dict):
        malformed("top level is not a mapping")

    # Handle both rosbag2 metadata formats: with the
    # rosbag2_bagfile_information wrapper and without it.
    bag_info = data.get("rosbag2_bagfile_information", data)
    if not isinstance(bag_info, dict):
        malformed("rosbag2_bagfile_information is not a mapping")

    # Metadata older than version 4 has no recorded QoS to read.
    version = _number(bag_info.get("version"))
    before_qos = version is not None and version < 4
    topics_with_qos = []
    # rosbag2 reads the list without a default. Only an explicit empty list
    # is a bag without topics: a file that leaves the list out, or holds
    # null, "", {}, 0 or false there, must not read as an empty bag that
    # passes.
    if "topics_with_message_count" not in bag_info:
        malformed("topics_with_message_count is missing")
    topics = bag_info["topics_with_message_count"]
    if not isinstance(topics, list):
        malformed("topics_with_message_count is not a list")
    for index, topic_entry in enumerate(topics):
        if not isinstance(topic_entry, dict):
            malformed(f"topic entry {index} is not a mapping")
        topic_meta = topic_entry.get("topic_metadata", topic_entry)
        if not isinstance(topic_meta, dict):
            malformed(f"topic_metadata of entry {index} is not a mapping")
        topic_name = _name(topic_meta.get("name", topic_meta.get("topic", "")))
        msg_type = _name(topic_meta.get("type", ""))

        # A list of profiles, up to version 8 inside a string.
        offered_qos = topic_meta.get(
            "offered_qos_profiles",
            topic_meta.get("qos_profile", _ABSENT))

        # A recording that cannot be read is kept apart from one that holds
        # no profile: the reason goes into the report. rosbag2 takes an
        # empty string as an empty list at once and decodes every other
        # string as a YAML sequence, so only what is written as empty is an
        # empty recording. What a string holds after it is loaded does not
        # make it one: 'null', '   ' and "''" are strings rosbag2 refuses.
        qos_error = ""
        qos_profiles: list = []
        if offered_qos is _ABSENT:
            if not before_qos:
                qos_error = ("the topic has no offered_qos_profiles entry, which "
                             "rosbag2 reads from metadata version 4 on")
        elif offered_qos is None:
            qos_error = "offered_qos_profiles is null"
        elif version is not None and version >= 4 and isinstance(offered_qos, str if version > 8 else list):
            qos_error = (f"offered_qos_profiles is {'a string' if version > 8 else 'a list'}, and rosbag2 after "
                         f"Humble does not read this form in metadata of version {version}")
        elif offered_qos != "":
            held = offered_qos
            if isinstance(offered_qos, str):
                try:
                    held = _load(offered_qos)
                except _Unloadable as exc:
                    held = _ABSENT
                    qos_error = f"offered_qos_profiles is not valid YAML: {exc}"
            if isinstance(held, list):
                qos_profiles = held
            elif isinstance(held, dict):
                qos_error = "offered_qos_profiles is one mapping, and rosbag2 reads a list of profiles only"
            elif held is None:
                qos_error = ("offered_qos_profiles is a non-empty string that "
                             "holds no list of profiles")
            elif held is not _ABSENT:
                qos_error = (f"offered_qos_profiles holds {_show(held)}, "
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


def _differing(profiles: list[RecordedProfile]) -> tuple[list[str], list[str]]:
    """The deciding policies in which the recorded profiles differ, and those
    of which it cannot be told.

    Compared are the recorded policy values, as rosbag2 compares them: 1 and
    `reliable` are one value, AUTOMATIC and MANUAL_BY_NODE are two. A
    difference is one between two established values. Where a profile does
    not establish the policy and the profiles do not record the same thing,
    nothing is known of whether the publishers agreed."""
    if len(profiles) < 2:
        return [], []
    differ: list[str] = []
    untold: list[str] = []
    for name in _DECIDING:
        found = [profile[name] for profile in profiles if not profile.unreadable]
        if len({policy.key for policy in found if policy.established}) > 1:
            differ.append(name)
        elif len(found) < len(profiles) or (
                not all(policy.established for policy in found)
                and len({policy.key if policy.key is not None else ("?", policy.recorded)
                         for policy in found}) > 1):
            untold.append(name)
    return differ, untold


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
        topic_name = _name(topic_info["topic"])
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

        refused = next(((index, profile.refused) for index, profile in enumerate(profiles) if profile.refused), None)
        if refused is not None:
            warnings.append(
                "rosbag2 after Humble cannot read profile #{}: {}. It does not open the bag then, or drops the "
                "recorded QoS of the topic.".format(*refused))
        differ, untold = _differing(profiles)
        if differ:
            warnings.append(
                f"The recorded publishers offered different QoS ({', '.join(differ)}). A player "
                "that reads the recorded profiles does not choose among them: without a QoS "
                "override for the topic it falls back to its default publisher profile."
                + (" A recorded profile leaves out or damages a field, so the player may not "
                   "be able to read it." if any(profile.incomplete for profile in profiles)
                   else "")
                + " Confirm what the player offers with `ros2 topic info -v` while it plays.")
        elif untold:
            warnings.append(
                "Whether the recorded publishers offered the same QoS cannot be told: not "
                f"every recorded profile establishes {', '.join(untold)}. What the player "
                "offers depends on it: confirm with `ros2 topic info -v` while it plays.")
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
            "type": _name(topic_info["type"]),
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


def _say(line: str = "") -> None:
    """Write a line whatever the stream can encode: a character it cannot is
    written as its escape, so that the lines after it are still written."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    sys.stdout.write(line.encode(encoding, "backslashreplace").decode(encoding) + "\n")


def _print_text(results: dict) -> None:
    _say(f"Rosbag2 QoS Check: {results['total_topics']} topic(s)")
    _say("=" * 60)
    for topic in results["topics"]:
        _say(f"\n  [{_STATUS[topic['verdict']]}] {topic['topic']} ({topic['type']})")
        _say(f"         Recorded QoS profiles: {topic['recorded_profiles']}")
        for index, profile in enumerate(topic["profiles"]):
            spelled = ", ".join(f"{name}={value}" for name, value in profile.items()
                                if value != _NOT_RECORDED)
            _say(f"         #{index}: {spelled or 'no policy recorded'}")
        for issue in topic["issues"]:
            _say(f"         [ERROR] {issue}")
        for entry in topic["inconclusive"]:
            _say(f"         [UNKNOWN] {entry['reason']}")
        for warn in topic["warnings"]:
            _say(f"         [WARN]  {warn}")
    _say()
    if results["compared"]:
        _say(f"Summary: {results['compatible_topics']} compatible, "
             f"{results['incompatible_topics']} incompatible, "
             f"{results['inconclusive_topics']} inconclusive")
    else:
        _say(f"Summary: {results['total_topics']} topic(s) listed. No subscriber profile was "
             "given (--sub), so nothing was compared.")
    if results["warnings"]:
        _say(f"         {len(results['warnings'])} global warning(s)")
    if results["compared"]:
        _say(_SCOPE)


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

Exit status: 1 when the metadata was read and compared and a topic is
incompatible; with --strict also when a topic is inconclusive; otherwise 0.
Metadata that cannot be read as a whole is 1 too, with the reason on stderr
and nothing on stdout. A file without a list of topics, or with a key written
twice in one mapping, is such metadata; an empty list is a bag without topics.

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
    if args.strict and args.sub is None:
        parser.error("--strict requires --sub: without a subscriber nothing is compared")

    topics_qos = parse_metadata(args.metadata)

    sub_qos = None
    if args.sub is not None:  # an empty value is an invalid profile, not a missing option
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
