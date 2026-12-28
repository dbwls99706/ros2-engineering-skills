"""Upstream fact models for the deployment, testing, rosbag2 and simulation references.

Every model names the release tag and lines it was built from; the bracketed ids
are entries in docs/sources.json. Tier A tests (tests/test_reference_examples_5d.py,
tests/test_doc_factuality.py) and the Tier B checkers (tests/check_reference_*_5d.py)
share these models, so a documented example and a live ROS 2 run are judged by the
same parser.
"""
import argparse
import re
import shlex

DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')


class ArgvError(Exception):
    """A command line the modelled upstream parser rejects."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ArgvError(message)


def _parser(prog):
    return _Parser(prog=prog, add_help=False)


# ros2 bag record [rosbag2-record-cli-humble, rosbag2-record-cli-jazzy,
# rosbag2-record-cli-kilted, rosbag2-record-cli-lyrical, rosbag2-record-cli-rolling].
# Only options the references use are modelled; anything else is rejected like an
# unknown option.
#   humble  0.15.17 record.py: topics positional L54, -a L56, -e L59, -o L77, -s L81,
#           -b L97, -d L103, --compression-mode L119, --compression-format L124,
#           --start-paused L164, --use-sim-time L167, --node-name L175 (added in 0.15.17:
#           ros2bag CHANGELOG.rst L5-7 [rosbag2-record-node-name-humble]); no --topics.
#   jazzy   0.26.11: -o L58, -s L62, topics_positional (deprecated) L68, --topics L71,
#           -a L80, -e L89, -b L141, -d L146, --disable-keyboard-controls L160,
#           --start-paused L163, --node-name L170, compression L212/L216; L240 needs a topic.
#   kilted  0.32.0: -o L55, -s L59, topics_positional L65, --topics L68, -a L80, -e L92,
#           -b L149, -d L154, --disable-keyboard-controls L168, --start-paused L171,
#           --node-name L178, compression L220/L224; L249 needs a topic.
#   lyrical 0.33.5: no positional; -o L98, -s L102, --topics L107, -a L127, -e L139,
#           -b L196, -d L201, --disable-keyboard-controls L229, --start-paused L232,
#           --node-name L239, compression L300/L304; L325 needs a topic.
#   rolling 0.36.0: no positional; -o L99, -s L103, --topics L108, -a L128, -e L140,
#           -b L197, -d L202, --disable-keyboard-controls L230, --start-paused L233,
#           --node-name L240, compression L301/L305; L326 needs a topic.
# No tag has --max-duration (-d is --max-bag-duration, a file split).
def record_parser(distro):
    p = _parser('ros2 bag record')
    if distro == 'humble':
        p.add_argument('topics', nargs='*')
    else:
        if distro in ('jazzy', 'kilted'):
            p.add_argument('topics_positional', nargs='*')
        p.add_argument('--topics', nargs='+')
        p.add_argument('--disable-keyboard-controls', action='store_true')
    p.add_argument('-a', '--all', action='store_true')
    p.add_argument('-e', '--regex')
    p.add_argument('-o', '--output')
    p.add_argument('-s', '--storage')
    p.add_argument('-b', '--max-bag-size', type=int)
    p.add_argument('-d', '--max-bag-duration', type=int)
    p.add_argument('--compression-mode')
    p.add_argument('--compression-format')
    p.add_argument('--start-paused', action='store_true')
    p.add_argument('--use-sim-time', action='store_true')
    p.add_argument('--node-name')
    return p


def parse_record(argv, distro):
    """Namespace for `ros2 bag record <argv>` on distro, or ArgvError."""
    args = record_parser(distro).parse_args(argv)
    selected = args.all or args.regex or args.topics or getattr(args, 'topics_positional', None)
    if distro != 'humble' and not selected:
        raise ArgvError('Need to specify at least one option out of --all, --regex or topics')
    return args


def humble_variant(argv):
    """The Humble spelling the references describe: drop --topics, topics positional last."""
    out, topics, i = [], [], 0
    while i < len(argv):
        if argv[i] == '--topics':
            i += 1
            while i < len(argv) and not argv[i].startswith('-'):
                topics.append(argv[i])
                i += 1
            continue
        out.append(argv[i])
        i += 1
    return out + topics


# ros2 lifecycle [ros2lifecycle-list-humble, ros2lifecycle-get-humble,
# ros2lifecycle-set-humble, ros2lifecycle-list-rolling, ros2lifecycle-get-rolling].
#   humble 0.18.21: list node_name required L33-34, -a L40-41; get node_name nargs='?'
#   L32-34; set node_name + transition L35-43; nodes -a/-c L26-31. list.py is identical in
#   jazzy 0.32.14 and kilted 0.38.6; lyrical 0.40.11 and rolling 0.43.0 add --timeout
#   (list L43-44, get L40-41, set L46-47). Every verb takes --no-daemon
#   (ros2cli/node/strategy.py 0.18.21 L74-80).
def lifecycle_parser(verb, distro):
    p = _parser('ros2 lifecycle ' + verb)
    p.add_argument('--no-daemon', action='store_true')
    timeout = distro in ('lyrical', 'rolling')
    if verb == 'list':
        p.add_argument('node_name')
        p.add_argument('--include-hidden-nodes', action='store_true')
        p.add_argument('-a', '--all', action='store_true')
    elif verb == 'get':
        p.add_argument('node_name', nargs='?')
        p.add_argument('--include-hidden-nodes', action='store_true')
    elif verb == 'set':
        p.add_argument('node_name')
        p.add_argument('--include-hidden-nodes', action='store_true')
        p.add_argument('transition')
    elif verb == 'nodes':
        timeout = False
        p.add_argument('-a', '--all', action='store_true')
        p.add_argument('-c', '--count-nodes', action='store_true')
    else:
        raise ArgvError('unknown lifecycle verb ' + verb)
    if timeout:
        p.add_argument('--timeout', type=float)
    return p


def parse_lifecycle(argv, distro):
    if not argv:
        raise ArgvError('missing verb')
    return lifecycle_parser(argv[0], distro).parse_args(argv[1:])


# ros2 doctor [ros2doctor-cli-humble, ros2doctor-cli-jazzy]: 0.18.21 doctor.py offers
# --report/-r, --report-failed/-rf (mutually exclusive) and --include-warnings/-iw;
# jazzy 0.32.14 and later add --exclude-packages/-ep. Five checks on every tag
# (setup.py ros2doctor.checks): platform, network, topic, middleware (QoS
# compatibility), package. The summary prints '{fail}/{total} check(s) failed' and
# 'Failed modules: <categories>' or 'All {total} checks passed' (0.18.21 L59-62,
# 0.32.14 L66-69, 0.40.11 L69-72); main returns None, so the exit status is 0 either way.
def doctor_parser(distro):
    p = _parser('ros2 doctor')
    group = p.add_mutually_exclusive_group()
    group.add_argument('--report', '-r', action='store_true')
    group.add_argument('--report-failed', '-rf', action='store_true')
    if distro != 'humble':
        p.add_argument('--exclude-packages', '-ep', action='store_true')
    p.add_argument('--include-warnings', '-iw', action='store_true')
    return p


DOCTOR_CHECK_COUNT = 5
DOCTOR_CATEGORIES = frozenset({'platform', 'network', 'topic', 'middleware', 'package'})
# Report headings (Report('...') in ros2doctor/api/*.py) [ros2doctor-reports-humble,
# ros2doctor-reports-lyrical]. Lyrical 0.40.11 and Rolling 0.43.0 add SERVICE LIST,
# ACTION LIST and ROS ENVIRONMENT (setup.py ros2doctor.report L51-61).
DOCTOR_REPORTS = {
    d: {'NETWORK CONFIGURATION', 'PLATFORM INFORMATION', 'ROS 2 INFORMATION', 'RMW MIDDLEWARE',
        'TOPIC LIST', 'QOS COMPATIBILITY LIST', 'PACKAGE VERSIONS'}
    for d in DISTROS}
for _d in ('lyrical', 'rolling'):
    DOCTOR_REPORTS[_d] = DOCTOR_REPORTS[_d] | {'SERVICE LIST', 'ACTION LIST', 'ROS ENVIRONMENT'}


def doctor_padding(names):
    """ros2doctor/api/format.py compute_padding (0.32.14 L33-45)."""
    longest = max(len(n) for n in names)
    return longest + 4 if longest >= 8 else 8


def parse_doctor_report(text):
    """[(heading, [(name, value)])] from `ros2 doctor --report` text; ValueError if malformed.

    format_print (format.py L20-30) prints '\\n   HEADING' then
    '{name:{padding}}: {value}' for every item.
    """
    sections = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        if raw.startswith('   ') and ':' not in raw:
            sections.append((raw.strip(), []))
            continue
        if not sections or ': ' not in raw:
            raise ValueError('item outside a report section: %r' % raw)
        name_part, value = raw.split(': ', 1)
        sections[-1][1].append((name_part, value))
    for heading, items in sections:
        width = doctor_padding([n.rstrip() for n, _ in items]) if items else 0
        for name_part, _ in items:
            if len(name_part) != width or name_part != name_part.rstrip().ljust(width):
                raise ValueError('%s: item %r is not padded to %d' % (heading, name_part, width))
    return [(h, [(n.rstrip(), v) for n, v in items]) for h, items in sections]


# ros2 bag info [rosbag2-info-format-humble, rosbag2-info-format-jazzy,
# rosbag2-info-format-kilted]: format_bag_metadata.cpp prints fixed 19-column labels.
# Humble 0.15.17 has no 'ROS Distro' line and prints topics in metadata order; Jazzy
# 0.26.11 adds 'ROS Distro', sorts topics by name (InfoSortingMethod::NAME default)
# and always prints 'Service:'/'Service information:'; Kilted 0.32.0 L378-414 prints
# 'Services:'/'Service information:' and 'Actions:'/'Action information:'.
# Topic line: 'Topic: N | Type: T | Count: C | Serialization Format: F'.
_INFO_LABEL = re.compile(r'^(Files|Bag size|Storage id|ROS Distro|Duration|Start|End|Messages|'
                         r'Topic information|Service|Services|Service information|Actions|'
                         r'Action information): *(.*)$')
_TOPIC = re.compile(r'^Topic: (\S+) \| Type: (\S+) \| Count: (\d+) \| '
                    r'(?:Size Contribution: [^|]+ \| )?Serialization Format: (\S+)$')


def parse_bag_info(text):
    """Fields and topic rows of `ros2 bag info` output; ValueError on an unknown line."""
    fields, topics, section = {}, [], None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _INFO_LABEL.match(line)
        if m:
            label, rest = m.group(1), m.group(2).strip()
            if label == 'Topic information':
                section = 'topics'
                if rest:
                    topics.append(_topic_row(rest))
                continue
            section = label
            fields[label] = rest
            continue
        if section == 'topics':
            topics.append(_topic_row(line))
        elif section in ('Service information', 'Action information', 'Files'):
            continue  # service/action rows and extra file names are not modelled
        else:
            raise ValueError('unexpected bag info line: %r' % raw)
    return fields, topics


def _topic_row(line):
    m = _TOPIC.match(line)
    if not m:
        raise ValueError('not an upstream topic row: %r' % line)
    return {'name': m.group(1), 'type': m.group(2), 'count': int(m.group(3)), 'format': m.group(4)}


# Default storage plugin, rosbag2_storage/src/rosbag2_storage/default_storage_id.cpp L21:
# humble 0.15.17 'sqlite3' [rosbag2-default-storage-humble-sqlite3]; jazzy 0.26.11 and
# lyrical 0.33.5 'mcap' [rosbag2-default-storage-lyrical-mcap].
DEFAULT_STORAGE = {'humble': 'sqlite3', 'jazzy': 'mcap', 'kilted': 'mcap', 'lyrical': 'mcap',
                   'rolling': 'mcap'}
STORAGE_SUFFIX = {'sqlite3': '.db3', 'mcap': '.mcap'}

# rosbag2_py SequentialReader read API (_reader.cpp) [rosbag2-reader-api-humble,
# rosbag2-reader-api-jazzy, rosbag2-reader-api-kilted, rosbag2-reader-api-lyrical,
# rosbag2-reader-api-rolling]:
# humble 0.15.17 L60-66, jazzy 0.26.11 L48-54, kilted 0.32.0 L48-54: read_next() 3-tuple;
# lyrical 0.33.5 L48-72: read_next() warns DeprecationWarning, read_next_ext() 4-tuple;
# rolling 0.36.0 L50-56, L94: read_next_ext() only.
READER_API = {
    'humble': {'read_next'}, 'jazzy': {'read_next'}, 'kilted': {'read_next'},
    'lyrical': {'read_next', 'read_next_ext'}, 'rolling': {'read_next_ext'},
}
READER_DEPRECATED = {'lyrical': {'read_next'}}

# rcutils logging.c [rcutils-colorized-output-humble, rcutils-colorized-output-rolling]:
# g_colorized_output defaults to RCUTILS_COLORIZED_OUTPUT_AUTO (5.1.11 L108, 7.2.4 L108);
# '1' forces color, '0' disables it (5.1.11 L239-251); AUTO colors only when the output
# stream is a TTY (IS_STREAM_A_TTY, 5.1.11 L796-807); the stream is stderr unless
# RCUTILS_LOGGING_USE_STDOUT=1 (5.1.11 L191-193).
ENV_DEFAULT_BEHAVIOUR = {'RCUTILS_COLORIZED_OUTPUT': 'auto-tty'}


def normalise_env_default(cell):
    """'unset: <behaviour>' grammar for an environment-table default cell."""
    text = cell.strip().strip('`').lower()
    m = re.match(r'^unset:\s*(.+)$', text)
    body = m.group(1) if m else text
    if re.match(r'^auto\b', body) and ('terminal' in body or 'tty' in body):
        return 'auto-tty'
    if body in ('1', 'on', 'enabled', 'true'):
        return 'on'
    if body in ('0', 'off', 'disabled', 'false'):
        return 'off'
    return body


# Gazebo pairings. gazebosim/docs 81835c5 common/ros_installation.md
# [gazebo-ros-installation-81835c5]: recommended new-user pairing L27-31 (Lyrical +
# Jetty), previous LTS L33-36 (Jazzy + Harmonic), matrix L44-58 (OK, caution, no),
# Rolling L63-65 (prereleases from Gazebo main, Rotary), packages.ros.org pairings
# L117-127, non-default pairings L139-163 (non-official osrfoundation binaries or a
# source build; official Gazebo-dependent ROS packages become unusable), Humble +
# Harmonic binaries L165-177 (ros-humble-ros-gzharmonic, conflicts with
# ros-humble-ros-gz*). ros_gz 0.244.27 ros_gz_sim/package.xml L30-34: Humble binaries
# depend on ignition-gazebo6 (Fortress) [ros-gz-sim-humble-fortress]. gz_sim_vendor
# 0.5.5 CMakeLists L5-9: Rolling vendors gz-sim 11.0.0-pre3 [gz-sim-vendor-rolling].
GAZEBO_DEFAULT = {'humble': 'fortress', 'jazzy': 'harmonic', 'kilted': 'ionic',
                  'lyrical': 'jetty', 'rolling': 'rotary'}
GAZEBO_RECOMMENDED_NEW = 'lyrical'
GAZEBO_CAUTION = {('humble', 'harmonic'), ('kilted', 'harmonic'), ('lyrical', 'harmonic'),
                  ('lyrical', 'ionic')}
GAZEBO_OSRF_BINARIES = {('humble', 'harmonic'): 'ros-humble-ros-gzharmonic'}
GAZEBO_NAMES = ('fortress', 'harmonic', 'ionic', 'jetty', 'rotary', 'garden')


def gazebo_pairing_status(distro, gazebo):
    """'default', 'caution' or 'incompatible' for a ROS distro and Gazebo release."""
    if GAZEBO_DEFAULT.get(distro) == gazebo:
        return 'default'
    if (distro, gazebo) in GAZEBO_CAUTION:
        return 'caution'
    return 'incompatible'


def apt_install_targets(line):
    """Package names of an `apt install`/`apt-get install` command line, else []."""
    try:
        words = shlex.split(line, comments=True)
    except ValueError:
        return []
    while words and words[0] in ('sudo', '-E'):
        words = words[1:]
    if len(words) < 2 or words[0] not in ('apt', 'apt-get') or words[1] != 'install':
        return []
    return [w for w in words[2:] if not w.startswith('-')]


# gz_ros2_control hardware plugin and system plugin names, identical in the release
# tags of every distro [gz-ros2-control-plugins-humble, gz-ros2-control-plugins-rolling,
# gz-ros2-control-system-plugin-humble, gz-ros2-control-system-plugin-rolling]:
# gz_hardware_plugins.xml L4 'gz_ros2_control::GazeboSimSystem' (0.7.21 humble, 1.2.20
# jazzy, 2.0.17 kilted, 3.0.9 lyrical, 4.0.2 rolling); GZ_ADD_PLUGIN
# gz_ros2_control::GazeboSimROS2ControlPlugin (0.7.21 L586, 4.0.2 L342).
GZ_ROS2_CONTROL_DISTROS = frozenset(DISTROS)


# Where a running node's files come from (runtime-provenance.md section 3 table)
# [launch-executable-env-humble, launch-executable-env-rolling,
# ros2launch-path-or-package-humble, ros2launch-path-or-package-rolling,
# launch-ros-node-params-humble, rclcpp-components-ament-index-jazzy]:
#   launch 1.0.16 executable.py L195-206 / 3.11.0 L196-206: env copies the launch
#   context environment unless env= replaces it; additional_env adds to it.
#   ros2launch 0.19.14 command/launch.py L125-145: an existing file path is launched as
#   given, otherwise the package's share directory is looked up.
#   launch_ros 0.19.14 node.py L202: the executable is ExecutableInPackage (ament index);
#   L434-437: a parameter file is opened by its absolute path.
#   rclcpp 28.1.24 rclcpp_components component_manager.cpp L87: the container resolves
#   component libraries through ament_index_cpp::get_resource in its own process.
PROVENANCE_ROWS = {
    'launch file': {'index': True, 'decider': 'ros2 launch'},
    'node executable': {'index': True, 'decider': 'launch'},
    'parameter yaml': {'index': False, 'decider': 'path'},
    'plugin xml': {'index': True, 'decider': 'loading process'},
}
