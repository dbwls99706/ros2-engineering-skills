"""ROS 2 commands that can move hardware: what is detected, and what is not.

The analysis is advisory and name-based. These tests pin the difference
between a command the shell would run and the same text as data, the syntax
that is reported as not evaluated instead of clean, and the three delivery
modes of the Claude adapter.
"""

import argparse
import contextlib
import io
import itertools
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import time

import pytest
import yaml

from tests.timing import cpu_clock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import claude_hook as adapter  # noqa: E402
import skill_validate_hook as hook  # noqa: E402

TWIST = 'geometry_msgs/msg/Twist'
PUB = 'ros2 topic pub /cmd_vel ' + TWIST + " '{}'"
NAV = "ros2 action send_goal /navigate_to_pose nav2_msgs/action/NavigateToPose '{}'"
# The command string is produced when the command runs: nothing literal to read.
BUILT = 'bash -c "$(printf \'ros2 topic pub /cmd_vel ' + TWIST + ' {}\')"'


@pytest.fixture(autouse=True)
def default_mode(monkeypatch):
    monkeypatch.delenv(hook.ACTUATION_ENV, raising=False)
    # The time budget is per process; each test starts its own clock.
    monkeypatch.setattr(hook, '_PROCESS_START', getattr(hook, '_clock', time.monotonic)(),
                        raising=False)


def analyze(command, tool='Bash'):
    return hook.analyze_actuation(command, tool)


def judged(command, tool='Bash'):
    result = analyze(command, tool)
    return result['status'], result['confidence']


HIGH = ('detected', 'high')
LOW = ('detected', 'low')
NONE = ('none', None)
UNREAD = ('not_evaluated', None)
RUN_NOT_READ = 'the arguments of ros2 run could not be read'


@pytest.mark.parametrize('command', [
    PUB,
    'ros2 topic pub -r 10 /robot1/cmd_vel ' + TWIST + ' "{linear: {x: 2.0}}"',
    'ros2 topic pub --once cmd_vel ' + TWIST + ' {}',
    'ros2 topic pub --rate=10 /cmd_vel ' + TWIST + ' {}',
    'ros2 topic pub -t 3 --qos-reliability best_effort /base/cmd_vel_unstamped ' + TWIST + ' {}',
    'ros2 topic pub /drive geometry_msgs/msg/TwistStamped {}',
    'ros2 topic pub /arm_controller/joint_trajectory trajectory_msgs/msg/JointTrajectory {}',
    'ros2 topic pub /forward_position_controller/commands std_msgs/msg/Float64MultiArray {}',
    'ros2 topic pub /ackermann_cmd ackermann_msgs/msg/AckermannDriveStamped {}',
    '/opt/ros/jazzy/bin/ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    NAV,
    'ros2 action send_goal -f /robot/follow_joint_trajectory '
    'control_msgs/action/FollowJointTrajectory {}',
    'ros2 action send_goal /spin nav2_msgs/action/Spin "{target_yaw: 1.57}"',
    'ros2 action send_goal /custom my_pkg/action/DockRobot {}',
    'ros2 service call /emergency_stop/reset std_srvs/srv/Trigger',
    'ros2 service call /robot/clear_faults std_srvs/srv/Trigger',
    'ros2 service call /left_motor/enable std_srvs/srv/SetBool "{data: true}"',
    'ros2 service call /mavros/cmd/arming mavros_msgs/srv/CommandBool "{value: true}"',
    'ros2 service call /controller_manager/switch_controller '
    'controller_manager_msgs/srv/SwitchController {}',
    'ros2 service call -r 1 /brake/release std_srvs/srv/Trigger',
    'ros2 control switch_controllers --activate joint_trajectory_controller',
    'ros2 control set_controller_state jtc active',
    'ros2 control set_hardware_component_state arm active',
    'ros2 control load_controller --set-state active jtc',
    'ros2 control load_controller jtc --set-state=active',
    'ros2 param set /controller_server FollowPath.max_vel_x 5.0',
    'ros2 param set /velocity_smoother max_accel "[2.5, 0.0, 3.2]"',
    'ros2 param set /driver command_timeout 30.0',
    'ros2 param set /safety_node e_stop_enabled false',
    'ros2 run teleop_twist_keyboard teleop_twist_keyboard',
])
def test_commands_that_can_move_hardware_are_high_confidence(command):
    result = analyze(command)
    assert (result['status'], result['confidence']) == HIGH, command
    assert all(issue['severity'] == 'warning' and issue['category'] == 'actuation'
               for issue in result['issues'])
    assert 'Not blocked' in result['issues'][0]['message']


@pytest.mark.parametrize('command', [
    'ros2 action send_goal /do_thing my_pkg/action/Thing {}',
    'ros2 lifecycle set /motor_driver activate',
])
def test_commands_that_may_actuate_are_low_confidence(command):
    assert judged(command) == LOW
    assert analyze(command)['issues'][0]['message'].startswith('Possible actuation')


@pytest.mark.parametrize('command', [
    'ros2 topic list',
    'ros2 topic echo /cmd_vel',
    'ros2 topic info /cmd_vel -v',
    'ros2 topic hz /cmd_vel',
    'ros2 topic pub /chatter std_msgs/msg/String "data: hi"',
    'ros2 topic pub /turtle1/cmd_vel ' + TWIST + ' "{linear: {x: 2.0}}"',
    'ros2 action list',
    'ros2 action send_goal /fibonacci action_tutorials_interfaces/action/Fibonacci "{order: 5}"',
    'ros2 action send_goal /turtle1/rotate_absolute turtlesim/action/RotateAbsolute "{theta: 1}"',
    'ros2 service list',
    'ros2 service call /add_two_ints example_interfaces/srv/AddTwoInts "{a: 1, b: 2}"',
    'ros2 service call /reset std_srvs/srv/Empty',
    'ros2 service call /camera/set_exposure my_msgs/srv/SetExposure {}',
    'ros2 control list_controllers',
    'ros2 control load_controller jtc',
    'ros2 control load_controller --set-state inactive jtc',
    'ros2 lifecycle get /motor_driver',
    'ros2 lifecycle set /motor_driver deactivate',
    'ros2 param get /controller_server FollowPath.max_vel_x',
    'ros2 param set /camera exposure 10',
    'ros2 param list',
    'ros2 run demo_nodes_cpp talker',
    'ros2 launch my_robot bringup.launch.py',
    'ros2 bag play run1 --loop',
    'ros2',
    'ros2 doctor',
    'colcon build --symlink-install',
])
def test_commands_outside_the_declared_scope_report_nothing(command):
    assert judged(command) == NONE, command
    assert analyze(command)['reasons'] == []


@pytest.mark.parametrize('command', [
    'grep "ros2 topic pub /cmd_vel" notes.md',
    "grep -rn 'ros2 action send_goal /navigate_to_pose' docs/",
    'git commit -m "ros2 topic pub /cmd_vel ' + TWIST + '"',
    "echo 'ros2 topic pub /cmd_vel " + TWIST + "'",
    'printf "%s\\n" "never run ros2 topic pub /cmd_vel here" >> NOTES.md',
    'python3 -c "print(\'ros2 topic pub /cmd_vel\')"',
    'man ros2',
    'cat notes.md  # ros2 topic pub /cmd_vel ' + TWIST,
    'which ros2 && ros2 topic list',
    'command -v ros2',
    'rg "ros2 control switch_controllers" -g "*.md" > /tmp/hits.txt 2>&1',
])
def test_the_same_text_as_data_is_not_a_command(command):
    assert judged(command) == NONE, command


def test_quoting_decides_whether_a_substitution_runs():
    assert judged('echo "$(' + PUB + ')"') == HIGH
    assert judged("echo '$(" + PUB.replace("'", '') + ")'") == NONE
    assert judged('x=$(ros2 topic pub --once /cmd_vel ' + TWIST + ' {})') == HIGH
    assert judged('echo `ros2 topic pub /cmd_vel ' + TWIST + ' {}`') == HIGH
    assert judged("echo '`ros2 topic pub /cmd_vel " + TWIST + " {}`'") == NONE
    assert judged('diff <(ros2 topic pub -1 /cmd_vel ' + TWIST + ' {}) expected.txt') == HIGH
    assert judged('echo $((1 + 2)); ros2 topic list') == NONE
    assert judged('echo "${ROS_DISTRO}"; ros2 topic list') == NONE
    assert judged("echo $'ros2 topic pub /cmd_vel'") == NONE


@pytest.mark.parametrize('command', [
    'true;' + PUB,
    'true&&' + PUB,
    'false || ' + PUB,
    'ros2 topic list | head\n' + PUB,
    'sleep 1 & ' + PUB,
    '( ' + PUB + ' )',
    '{ ' + PUB + '; }',
    'if true; then ' + PUB + '; fi',
    'for i in 1 2; do ' + PUB + '; done',
    '! ' + PUB,
    'ros2 topic pub \\\n  /cmd_vel ' + TWIST + ' {}',
    PUB + ' > /tmp/out.log 2>&1',
    PUB + ' &> /dev/null',
    '2>/dev/null ' + PUB,
    PUB + ' <<< ignored',
])
def test_separators_grouping_and_redirections(command):
    assert judged(command) == HIGH, command


@pytest.mark.parametrize('command', [
    'sudo -E ' + PUB,
    'sudo -u robot -- ' + PUB,
    'ROS_DOMAIN_ID=3 ' + PUB,
    'env ROS_DOMAIN_ID=3 RMW_IMPLEMENTATION=rmw_zenoh_cpp ' + PUB,
    'timeout -s INT 5 ' + PUB,
    'nice -n 5 nohup ' + PUB,
    'stdbuf -oL ' + PUB,
    'chrt 50 ' + PUB,
    'taskset 0x1 ' + PUB,
    'time ' + PUB,
    'exec ' + PUB,
    'x=1; y=2 ' + PUB,
])
def test_wrappers_and_assignments_are_looked_through(command):
    assert judged(command) == HIGH, command


@pytest.mark.parametrize('command', [
    'bash -c "' + PUB.replace("'", '') + '"',
    "bash -lc 'source /opt/ros/humble/setup.bash && " + PUB.replace("'", '') + "'",
    "bash --login -c '" + NAV.replace("'", '') + "'",
    "sh -xec '" + PUB.replace("'", '') + "'",
    "bash --norc --noprofile -c '" + PUB.replace("'", '') + "'",
    "bash -o pipefail -c '" + PUB.replace("'", '') + "'",
    "bash -euo pipefail -c '" + PUB.replace("'", '') + "'",
    "bash -euxo pipefail -c '" + PUB.replace("'", '') + "'",
    "bash -eo pipefail -lc '" + PUB.replace("'", '') + "'",
    "bash -euoO pipefail extglob -c '" + PUB.replace("'", '') + "'",
    "bash +O extglob -co pipefail '" + PUB.replace("'", '') + "'",
    "docker exec nav bash -euo pipefail -c '" + PUB.replace("'", '') + "'",
    "docker exec nav bash -login -c '" + PUB.replace("'", '') + "'",
    "zsh -opipefail -c '" + PUB.replace("'", '') + "'",
    'bash -norc <<EOF\n' + PUB + '\nEOF',
    'bash -norc -euo pipefail <<EOF\n' + PUB + '\nEOF',
    'bash -euo pipefail - <<EOF\n' + PUB + '\nEOF',
    'bash -euo pipefail <<EOF\n' + PUB + '\nEOF',
    'ssh robot "' + PUB.replace("'", '') + '"',
    'ssh -p 2222 -i key user@robot ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    'docker exec -it nav ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    "docker exec -e ROS_DOMAIN_ID=3 nav bash -lc '" + PUB.replace("'", '') + "'",
    'docker run --rm -it ros:jazzy ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    "su robot -c '" + PUB.replace("'", '') + "'",
    "eval '" + PUB.replace("'", '') + "'",
    'tmux send-keys "' + PUB.replace("'", '') + '" Enter',
    'watch -n 1 "' + PUB.replace("'", '') + '"',
    'xargs ros2 topic pub /cmd_vel ' + TWIST,
])
def test_strings_handed_to_another_shell_are_scanned(command):
    assert judged(command) == HIGH, command


def test_shell_script_arguments_are_not_command_strings():
    # A script file's contents are not visible; its name is not a command.
    assert judged('bash ./drive.sh ros2') == NONE
    assert judged('bash -euo pipefail ./drive.sh ros2') == NONE
    assert judged('bash -login ./drive.sh <<EOF\n' + PUB + '\nEOF') == NONE
    assert judged('ros2 topic list | bash -login ./drive.sh') == NONE
    assert judged('ros2 topic list | bash -euo pipefail') == judged('ros2 topic list | bash') == UNREAD
    assert judged('bash -c "echo hi" ros2') == NONE


def test_here_documents_follow_the_receiver_and_the_delimiter():
    body = '\n' + NAV + '\nEOF'
    # A shell runs the body whether or not the delimiter is quoted.
    assert judged("bash <<'EOF'" + body) == HIGH
    assert judged('bash <<EOF' + body) == HIGH
    assert judged('bash -s <<EOF' + body) == HIGH
    assert judged('ssh robot <<EOF' + body) == HIGH
    assert judged('docker exec -i nav bash <<EOF' + body) == HIGH
    assert judged("sudo -u robot sh <<-'EOF'\n\t" + NAV + '\n\tEOF') == HIGH
    # Anything else receives data...
    assert judged("cat <<'EOF'" + body) == NONE
    assert judged('cat <<EOF' + body) == NONE
    assert judged("cat > drive.sh <<'EOF'" + body) == NONE
    assert judged("tee notes.md <<\\EOF" + body) == NONE
    # ...except that an unquoted delimiter still expands command substitutions.
    substituted = '\n$(' + PUB + ')\nEOF'
    assert judged('cat <<EOF' + substituted) == HIGH
    assert judged("cat <<'EOF'" + substituted) == NONE
    assert judged('cat <<"EOF"' + substituted) == NONE
    assert judged('cat <<EOF\n`ros2 topic pub /cmd_vel ' + TWIST + ' {}`\nEOF') == HIGH
    assert judged('cat <<EOF\n\\$(ros2 topic pub /cmd_vel x)\n$((1+1))\nEOF') == NONE
    # A body handed to a shell with -c is that command's input, not a script.
    assert judged('bash -c "cat" <<EOF' + body) == NONE
    # The command after the here-document is still read.
    assert judged('cat <<EOF\ntext\nEOF\n' + PUB) == HIGH
    assert judged('cat <<A <<B\nfirst\nA\nsecond\nB\n' + PUB) == HIGH


@pytest.mark.parametrize('command,reason', [
    ('eval "echo $CMD"; ros2 topic list', 'eval builds its command at run time'),
    ('eval "$CMD"; ros2 topic list', 'eval builds its command at run time'),
    (BUILT, 'the command name is a variable or substitution'),
    ('bash -c "$CMD"; ros2 topic list', 'the command name is a variable or substitution'),
    ('ssh robot "$CMD"; ros2 topic list', 'the command name is a variable or substitution'),
    ('su robot -c "$CMD"; ros2 topic list', 'the command name is a variable or substitution'),
    ('watch -n 1 "$CMD"; ros2 topic list', 'the command name is a variable or substitution'),
    ('$TOOL x; ros2 topic list', 'the command name is a variable or substitution'),
    ('"$(which tool)" x; ros2 topic list', 'the command name is a variable or substitution'),
    ('tmux send-keys "$CMD" Enter; ros2 topic list',
     'a command string built at run time is not inspected'),
    ("ros2 topic pub /drive $TYPE '{}'", 'ros2 topic pub target is not literal'),
    ('ros2 topic pub $TOPIC std_msgs/msg/String {}', 'ros2 topic pub target is not literal'),
    ('ros2 action send_goal /do $TYPE {}', 'ros2 action send_goal target is not literal'),
    ('ros2 service call /do $TYPE', 'ros2 service call target is not literal'),
    ('ros2 lifecycle set /driver $TRANSITION', 'ros2 lifecycle set target is not literal'),
    ('docker run --some-new-flag ros:jazzy ros2 topic pub /cmd_vel ' + TWIST,
     'an unrecognized docker option hides the command position'),
    ('docker --unknown exec nav ros2 topic list',
     'an unrecognized docker option hides the command position'),
    ('docker compose --unknown exec nav ros2 topic list',
     'an unrecognized docker option hides the command position'),
    ('docker compose exec -it nav ros2 topic pub /cmd_vel ' + TWIST,
     'an unrecognized docker option hides the command position'),
    ('xargs --unknown ros2 topic pub /cmd_vel ' + TWIST,
     'an unrecognized xargs option hides the command position'),
    ('watch --unknown "ros2 topic pub /cmd_vel x"',
     'an unrecognized watch option hides the command position'),
    ('tmux --unknown send-keys "ros2 topic pub /cmd_vel x"',
     'an unrecognized tmux option hides the command position'),
    ('kubectl exec pod ros2 topic pub /cmd_vel ' + TWIST,
     'an unrecognized kubectl option hides the command position'),
    ('parallel ros2 topic pub ::: /cmd_vel', 'arguments of parallel are not inspected'),
    ('screen -dmS drive ros2 topic pub /cmd_vel ' + TWIST,
     'arguments of screen are not inspected'),
    ('flock /tmp/l bash -c "ros2 topic list"', 'arguments of flock are not inspected'),
    ("ros2 topic pub /cmd_vel 'unterminated", 'unbalanced quote'),
    ('ros2 topic pub /cmd_vel "unterminated', 'unbalanced quote'),
    ('echo `ros2 topic list', 'unbalanced backtick'),
    ('echo $(ros2 topic list', 'unbalanced quote or parenthesis'),
    ('echo ${ROS_DISTRO; ros2 topic list', 'unbalanced parameter expansion'),
    ("echo $'ros2 topic list", 'unbalanced quote'),
    ('cat <<EOF\n`ros2 topic list\nEOF', 'unbalanced backtick'),
    ('bash <<EOF\nros2 topic list', 'a here-document is not terminated'),
    ('cat <<EOF\nros2 topic list', 'a here-document is not terminated'),
    ('ros2 topic list; cat <<EOF', 'a here-document is not terminated'),
    ('echo "' + PUB + '" | bash', 'commands fed to a shell on standard input are not inspected'),
    ('$PREFIX ros2 topic pub /cmd_vel ' + TWIST, 'the command name is a variable or substitution'),
    ('ros2 $VERB pub /cmd_vel ' + TWIST, 'ros2 verb is not literal'),
    ('ros2 topic pub $TOPIC $TYPE {}', 'ros2 topic pub target is not literal'),
    ('ros2 action send_goal $NAME my/action/T {}', 'ros2 action send_goal target is not literal'),
    ('ros2 service call "$SERVICE" std_srvs/srv/Trigger', 'ros2 service call target is not literal'),
    ('ros2 lifecycle set $NODE activate', 'ros2 lifecycle set target is not literal'),
    ('ros2 param set /node $NAME 1', 'ros2 param set target is not literal'),
    ('bash -c "bash -c \\"bash -c \\\\\\"bash -c ros2\\\\\\"\\""',
     'command nesting is deeper than the analysis follows'),
])
def test_uninterpreted_syntax_is_reported_not_passed(command, reason):
    result = analyze(command)
    assert result['status'] == 'not_evaluated' and result['issues'] == []
    assert reason in result['reasons'], result['reasons']


def test_a_finding_and_an_unread_part_are_both_reported():
    result = analyze(PUB + '; eval "ros2 topic pub /cmd_vel $MSG"')
    assert (result['status'], result['confidence']) == HIGH
    assert result['reasons'] == ['eval builds its command at run time']
    # The literal part classifies first, whichever half is dynamic.
    assert judged('ros2 topic pub $TOPIC ' + TWIST + ' {}') == HIGH
    assert judged('ros2 topic pub /$NS/cmd_vel $TYPE {}') == HIGH
    assert judged('ros2 action send_goal /navigate_to_pose $TYPE {}') == HIGH
    assert judged('ros2 action send_goal $NAME nav2_msgs/action/Spin {}') == HIGH
    assert judged('ros2 service call /emergency_stop/reset $TYPE') == HIGH
    assert judged('ros2 param set $NODE FollowPath.max_vel_x 5.0') == HIGH
    assert judged('ros2 param set /node max_vel_$AXIS 5.0') == HIGH
    # A type that looks harmless does not settle an unknown topic: controller
    # command topics carry plain std_msgs arrays.
    assert judged('ros2 topic pub $TOPIC std_msgs/msg/String {}') == UNREAD
    assert judged('ros2 topic pub /turtle1/cmd_vel $TYPE {}') == NONE


def test_eval_reports_the_literal_part_and_that_the_rest_is_unknown():
    # The topic is literal, so the finding stands; $MSG can still expand to a
    # separator and another command, so the result is also marked incomplete.
    result = analyze('eval "ros2 topic pub /cmd_vel $MSG"')
    assert (result['status'], result['confidence']) == HIGH
    assert result['reasons'] == ['eval builds its command at run time']
    literal = analyze("eval '" + PUB.replace("'", '') + "'")
    assert (literal['status'], literal['reasons']) == ('detected', [])
    assert judged('eval "echo $CMD"; ros2 topic list') == UNREAD
    # Without the literal text `ros2` the analysis does not start.
    assert judged('eval "$CMD"') == NONE


@pytest.mark.parametrize('command', [
    'ROS_DOMAIN_ID=$DOMAIN ' + PUB,
    'ROS_DOMAIN_ID="$DOMAIN" RMW_IMPLEMENTATION=$RMW ' + PUB,
    'A="$(date)" B=2 ' + PUB,
    'env ROS_DOMAIN_ID=$DOMAIN ' + PUB,
    'sudo -u $USER ' + PUB,
    'sudo -u "$(id -un)" -E ' + PUB,
    'timeout $LIMIT ' + PUB,
    'timeout -s INT "$LIMIT" ' + PUB,
    '$HOME/ros2_ws/install/bin/ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    '"${ROS_BIN}"/ros2 topic pub /cmd_vel ' + TWIST + ' {}',
])
def test_dynamic_values_around_a_literal_program_do_not_hide_it(command):
    result = analyze(command)
    assert (result['status'], result['confidence'], result['reasons']) == ('detected', 'high', [])


@pytest.mark.parametrize('command', [
    'bash -c "cd $DIR && make"; ros2 topic list',
    'bash -c "ros2 topic list $X"',
    'source "$WS/install/setup.bash" && ros2 topic list',
    '. $WS/install/setup.bash; ros2 topic echo /cmd_vel',
    'cd "$WS" && colcon build && ros2 topic list',
    'ROS_DOMAIN_ID=$DOMAIN ros2 topic list',
    'echo "$CMD" ros2',
])
def test_dynamic_arguments_of_literal_commands_are_not_unread(command):
    assert judged(command) == NONE, command
    assert analyze(command)['reasons'] == []


@pytest.mark.parametrize('command', [
    "docker exec nav echo ros2 topic pub /cmd_vel " + TWIST + " '{}'",
    'docker exec nav grep -r "ros2 topic pub /cmd_vel" /ws',
    'docker exec -it nav cat /ws/ros2_notes.txt',
    'docker run --rm ros:jazzy echo ros2 topic pub /cmd_vel',
    'docker run --rm --entrypoint echo img ros2 topic pub /cmd_vel ' + TWIST,
    'docker logs ros2',
    'docker ps --filter name=ros2',
    'docker compose logs ros2',
    'docker compose -f ros2.yml up -d',
    'kubectl logs ros2 topic pub /cmd_vel',
    'kubectl get pods -l app=ros2',
    'kubectl exec pod -- echo ros2 topic pub /cmd_vel',
    'xargs echo ros2 topic pub /cmd_vel ' + TWIST,
    'xargs -n 1 grep ros2',
    'find . -name ros2 -newer bash',
    'find . -name "*.py" -exec grep -l ros2 {} +',
    'watch -n 1 "grep ros2 notes.md"',
    'watch ros2 topic list',
    'tmux send-keys "grep ros2 notes.md" Enter',
    'tmux send-keys -t "$PANE" "ros2 topic list" Enter',
    'tmux new-session -d -s ros2 htop',
    'tmux kill-session -t ros2',
    'tmux ls',
    'docker run --some-new-flag img ls; ros2 topic list',
])
def test_arguments_of_a_program_that_is_not_ros2_are_data(command):
    assert judged(command) == NONE, command
    assert analyze(command)['reasons'] == []


@pytest.mark.parametrize('command', [
    'docker run --read-only ros:jazzy ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    'docker run --rm -it -v /ws:/ws --network host ros:jazzy ros2 topic pub /cmd_vel ' + TWIST,
    'docker run --network=host -e A=1 -eB=2 --name nav ros:jazzy ros2 topic pub /cmd_vel ' + TWIST,
    'docker run -d --privileged --init -P -w /ws -u robot ros:jazzy ros2 topic pub /cmd_vel '
    + TWIST,
    'docker run --rm --entrypoint ros2 img topic pub /cmd_vel ' + TWIST,
    'docker run --rm --entrypoint=ros2 img topic pub /cmd_vel ' + TWIST,
    'docker --context robot exec nav ros2 topic pub /cmd_vel ' + TWIST,
    'docker exec -e ROS_DOMAIN_ID=$DOMAIN "$CONTAINER" ros2 topic pub /cmd_vel ' + TWIST,
    'podman exec -it nav ros2 topic pub /cmd_vel ' + TWIST,
    'docker compose exec nav ros2 topic pub /cmd_vel ' + TWIST,
    'docker compose -f nav.yml exec -T nav ros2 topic pub /cmd_vel ' + TWIST,
    'docker compose run --rm nav ros2 topic pub /cmd_vel ' + TWIST,
    'docker-compose exec nav ros2 topic pub /cmd_vel ' + TWIST,
    'kubectl exec pod -- ros2 topic pub /cmd_vel ' + TWIST,
    'kubectl -n robots exec -it pod -c nav -- ros2 topic pub /cmd_vel ' + TWIST,
    'xargs -n 1 ros2 topic pub /cmd_vel ' + TWIST,
    'xargs -0 -I{} ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    'find . -name "*.yaml" -exec ros2 topic pub /cmd_vel ' + TWIST + ' {} \\;',
    'find . -execdir ros2 control switch_controllers --activate jtc +',
    'watch -n 1 ros2 topic pub -1 /cmd_vel ' + TWIST,
    'watch -d -n 1 "ros2 topic pub -1 /cmd_vel ' + TWIST + '"',
    'tmux new-window ros2 topic pub /cmd_vel ' + TWIST,
    'tmux -L robot send-keys -t nav "ros2 topic pub /cmd_vel ' + TWIST + '" Enter',
])
def test_the_program_a_launcher_runs_is_located_and_judged(command):
    assert judged(command) == HIGH, command


def test_documented_limits_are_not_detected():
    # No literal `ros2`: the analysis does not start, by design.
    assert judged('$CMD /cmd_vel') == NONE
    assert judged('./drive_forward.sh') == NONE
    assert judged('python3 teleop.py') == NONE
    # The Python string is data to the shell, whatever Python does with it.
    assert judged('python3 -c "import subprocess; subprocess.run([\'ros2\', \'topic\', \'pub\'])"') == NONE
    assert judged(None) == NONE and judged('') == NONE


@pytest.mark.parametrize('tool', ['PowerShell', 'pwsh', 'cmd', 'Write'])
def test_only_posix_shell_tools_are_parsed(tool):
    result = analyze('ros2 topic pub /cmd_vel ' + TWIST + ' {}', tool)
    assert result['status'] == 'not_evaluated'
    assert 'only POSIX shell commands are analyzed' in result['reasons'][0]
    assert analyze('Get-ChildItem', tool)['status'] == 'none'


@pytest.mark.parametrize('tool', ['Bash', 'bash', 'shell', 'mcp__server__bash', 'terminal'])
def test_posix_shell_tool_aliases_are_parsed(tool):
    assert judged(PUB, tool) == HIGH


def test_off_mode_disables_the_analysis(monkeypatch):
    monkeypatch.setenv(hook.ACTUATION_ENV, ' OFF ')
    assert analyze(PUB) == {'status': 'off', 'confidence': None, 'reasons': [], 'issues': []}


@pytest.mark.no_cover
def test_long_and_deep_input_stays_bounded():
    used = cpu_clock()
    long_command = 'ros2 topic list; ' + 'echo x; ' * 8000
    assert len(long_command) < hook._ACTUATION_MAX_CHARS
    assert judged(long_command) == NONE
    assert judged('echo ' + '$(' * 500 + 'ros2' + ')' * 500) == UNREAD
    too_long = analyze('ros2 topic list ' + 'x' * hook._ACTUATION_MAX_CHARS)
    assert too_long['reasons'] == ['the command is longer than the analysis reads']
    assert used() < 5.0


def test_repeated_findings_are_reported_once():
    result = analyze(PUB + '; ' + PUB)
    assert len(result['issues']) == 1


# --- validator output ---------------------------------------------------------

def _validator(*args, payload=None, env=None):
    environ = {key: value for key, value in os.environ.items()
               if key not in (hook.ACTUATION_ENV, 'TOOL_NAME', 'TOOL_INPUT')}
    environ.update(env or {})
    return subprocess.run(
        [sys.executable, '-B', str(ROOT / 'scripts/skill_validate_hook.py'), *args],
        input=json.dumps(payload) if payload is not None else None,
        capture_output=True, text=True, timeout=15, env=environ)


def _bash(command, tool='Bash'):
    return {'hook_event_name': 'PreToolUse', 'tool_name': tool,
            'tool_input': {'command': command}, 'cwd': '/ws'}


def test_report_carries_the_structured_result_in_both_modes():
    manual = _validator('--command', PUB)
    event = _validator(payload=_bash(PUB))
    assert manual.returncode == 0 and event.returncode == 0
    for result, mode in ((manual, 'manual'), (event, 'event')):
        report = json.loads(result.stdout)
        assert report['mode'] == mode and report['version'] == '1.10.0'
        assert report['status'] == 'pass'
        assert report['actuation'] == {'status': 'detected', 'confidence': 'high', 'reasons': []}
        assert report['issues'][0]['category'] == 'actuation'
        assert report['checks_skipped'] == []
    assert (json.loads(manual.stdout)['issues'] == json.loads(event.stdout)['issues'])


def test_unread_command_reaches_the_report_as_skipped():
    for result in (_validator('--command', BUILT), _validator(payload=_bash(BUILT))):
        report = json.loads(result.stdout)
        assert result.returncode == 0 and report['issues'] == []
        assert report['checks_skipped'] == [
            'actuation: the command name is a variable or substitution']
        assert report['actuation']['status'] == 'not_evaluated'


def test_finding_and_unread_part_both_reach_the_report():
    command = 'eval "ros2 topic pub /cmd_vel $MSG"'
    for result in (_validator('--command', command), _validator(payload=_bash(command))):
        report = json.loads(result.stdout)
        assert result.returncode == 0
        assert [issue['confidence'] for issue in report['issues']] == ['high']
        assert report['checks_skipped'] == ['actuation: eval builds its command at run time']
        assert report['actuation'] == {
            'status': 'detected', 'confidence': 'high',
            'reasons': ['eval builds its command at run time']}


def test_report_schema_is_stable_without_a_command():
    for result in (_validator(payload=_bash('ls')),
                   _validator(payload={'tool_name': 'Write', 'tool_input': {
                       'file_path': 'a.md', 'content': 'ros2 topic pub /cmd_vel'}})):
        report = json.loads(result.stdout)
        assert report['actuation'] == {'status': 'none', 'confidence': None, 'reasons': []}
    assert json.loads(_validator('--command', PUB, env={hook.ACTUATION_ENV: 'off'}).stdout)[
        'actuation']['status'] == 'off'


def test_destructive_commands_keep_their_exit_codes():
    both = PUB + '; rm -rf /'
    manual = _validator('--command', both)
    assert manual.returncode == 1
    report = json.loads(manual.stdout)
    assert report['status'] == 'fail'
    assert {issue['severity'] for issue in report['issues']} == {'error', 'warning'}
    event = _validator(payload=_bash(both))
    assert event.returncode == 2 and not event.stdout and 'rm -rf' in event.stderr
    # Actuation alone never produces a failing or blocking exit.
    assert _validator('--command', PUB).returncode == 0
    assert _validator(payload=_bash(PUB)).returncode == 0


def test_powershell_destructive_checks_are_unchanged():
    result = _validator(payload=_bash('Remove-Item -Recurse -Force C:/', 'PowerShell'))
    assert result.returncode == 2
    report = json.loads(_validator(payload=_bash('ros2 topic pub /cmd_vel x', 'pwsh')).stdout)
    assert report['actuation']['status'] == 'not_evaluated' and report['issues'] == []


# --- Claude adapter -----------------------------------------------------------

def _adapter(command, mode=None, tool='Bash'):
    environ = {key: value for key, value in os.environ.items() if key != hook.ACTUATION_ENV}
    if mode is not None:
        environ[hook.ACTUATION_ENV] = mode
    result = subprocess.run(
        [sys.executable, '-B', str(ROOT / 'scripts/claude_hook.py'), 'PreToolUse'],
        input=json.dumps(_bash(command, tool)), capture_output=True, text=True,
        timeout=15, env=environ)
    return result


@pytest.mark.parametrize('mode', [None, 'advise', 'unknown-value', ''])
def test_default_mode_adds_context_and_makes_no_permission_decision(mode):
    result = _adapter(PUB, mode)
    assert result.returncode == 0 and 'permissionDecision' not in result.stdout
    context = json.loads(result.stdout)['hookSpecificOutput']['additionalContext']
    assert 'Actuation command' in context and '/cmd_vel' in context


def test_default_mode_tells_the_model_what_was_not_evaluated():
    result = _adapter('eval "ros2 topic pub /cmd_vel $MSG"')
    context = json.loads(result.stdout)['hookSpecificOutput']['additionalContext']
    assert 'Actuation command' in context
    assert 'Skipped: actuation: eval builds its command at run time' in context
    assert 'permissionDecision' not in result.stdout
    unread = _adapter(BUILT)
    context = json.loads(unread.stdout)['hookSpecificOutput']['additionalContext']
    assert context.endswith('Skipped: actuation: the command name is a variable or substitution')
    assert 'permissionDecision' not in unread.stdout


def test_low_confidence_finding_beside_an_unread_part():
    # Advisory by default; in ask mode the unread part is reason enough.
    assert analyze(LOW_AND_UNREAD)['confidence'] == 'low'
    assert analyze(LOW_AND_UNREAD)['reasons'] == [
        'the command name is a variable or substitution']
    default = json.loads(_adapter(LOW_AND_UNREAD).stdout)['hookSpecificOutput']
    assert 'permissionDecision' not in default
    assert 'Possible actuation' in default['additionalContext']
    assert 'Skipped: actuation:' in default['additionalContext']
    asked = json.loads(_adapter(LOW_AND_UNREAD, 'ask').stdout)['hookSpecificOutput']
    assert asked['permissionDecision'] == 'ask'


LOW_AND_UNREAD = "ros2 action send_goal /do_thing my_pkg/action/Thing '{}'; bash -c \"$CMD\""


@pytest.mark.parametrize('command', [PUB, NAV, 'eval "ros2 topic pub /cmd_vel $MSG"',
                                     "bash -lc '" + PUB.replace("'", '') + "'", BUILT,
                                     LOW_AND_UNREAD])
def test_ask_mode_requests_confirmation_and_never_grants(command):
    result = _adapter(command, 'ask')
    assert result.returncode == 0
    output = json.loads(result.stdout)['hookSpecificOutput']
    assert output['permissionDecision'] == 'ask'
    assert 'not a safety function' in output['permissionDecisionReason']
    assert set(output) == {'hookEventName', 'permissionDecision',
                           'permissionDecisionReason', 'additionalContext'}
    assert output['additionalContext'].endswith(
        output['permissionDecisionReason'].split('\n', 1)[1])
    assert 'allow' not in result.stdout


@pytest.mark.parametrize('command', [
    'ros2 lifecycle set /driver activate',                     # low confidence
    'ros2 action send_goal /do_thing my_pkg/action/Thing {}',  # low confidence
])
def test_ask_mode_keeps_low_confidence_findings_advisory(command):
    result = _adapter(command, 'ask')
    assert 'permissionDecision' not in result.stdout
    assert 'Possible actuation' in json.loads(result.stdout)[
        'hookSpecificOutput']['additionalContext']


@pytest.mark.parametrize('command', [
    'ros2 topic list', 'grep "ros2 topic pub /cmd_vel" notes.md', 'ls -la',
    'ros2 topic pub /chatter std_msgs/msg/String "data: hi"'])
@pytest.mark.parametrize('mode', [None, 'ask'])
def test_clean_commands_stay_silent_in_every_mode(command, mode):
    result = _adapter(command, mode)
    assert result.returncode == 0 and json.loads(result.stdout) == {}


def test_off_mode_is_silent():
    result = _adapter(PUB, 'off')
    assert result.returncode == 0 and json.loads(result.stdout) == {}


def test_blocking_exit_takes_precedence_over_ask():
    result = _adapter(PUB + '; rm -rf /', 'ask')
    assert result.returncode == 2 and not result.stdout and 'rm -rf' in result.stderr


def test_unparsed_powershell_command_asks_instead_of_passing():
    result = _adapter('ros2 topic pub /cmd_vel x', 'ask', tool='PowerShell')
    output = json.loads(result.stdout)['hookSpecificOutput']
    assert output['permissionDecision'] == 'ask'
    assert 'only POSIX shell commands are analyzed' in output['permissionDecisionReason']


def test_adapter_reads_the_structured_field_not_the_message(monkeypatch):
    monkeypatch.setenv(adapter.ACTUATION_ENV, 'ask')
    base = {'status': 'pass', 'issues': [], 'checks_skipped': []}
    # A message that merely mentions actuation does not ask.
    worded = {**base, 'issues': [{'severity': 'warning', 'message': 'Actuation command: x'}]}
    assert not adapter.needs_confirmation(worded)
    assert not adapter.needs_confirmation(
        {**base, 'actuation': {'status': 'none', 'confidence': None, 'reasons': []}})
    assert not adapter.needs_confirmation(
        {**base, 'actuation': {'status': 'detected', 'confidence': 'low', 'reasons': []}})
    assert adapter.needs_confirmation(
        {**base, 'actuation': {'status': 'detected', 'confidence': 'low', 'reasons': ['r']}})
    assert adapter.needs_confirmation(
        {**base, 'actuation': {'status': 'detected', 'confidence': 'high', 'reasons': ['r']}})
    assert not adapter.needs_confirmation(
        {**base, 'actuation': {'status': 'off', 'confidence': None, 'reasons': []}})
    assert adapter.needs_confirmation(
        {**base, 'actuation': {'status': 'detected', 'confidence': 'high', 'reasons': []}})
    assert adapter.needs_confirmation(
        {**base, 'actuation': {'status': 'not_evaluated', 'confidence': None, 'reasons': ['r']}})


@pytest.mark.parametrize('actuation', [
    'detected', [], {'status': 'unknown', 'confidence': None, 'reasons': []},
    {'status': 'detected', 'confidence': 'certain', 'reasons': []},
    {'status': 'detected', 'confidence': 'high', 'reasons': 'text'},
    {'confidence': 'high', 'reasons': []}])
def test_malformed_actuation_result_is_reported_as_skipped(monkeypatch, actuation):
    report = {'status': 'pass', 'issues': [], 'checks_skipped': [], 'actuation': actuation}
    with pytest.raises(ValueError):
        adapter.needs_confirmation(report)
    monkeypatch.setattr(adapter.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess(
        args, 0, stdout=json.dumps(report), stderr=''))
    output, error, status = adapter.run_hook('PreToolUse', _bash(PUB))
    assert status == 0 and not error
    assert 'skipped: invalid validator output' in output['systemMessage']


def test_actuation_mode_parsing(monkeypatch):
    for raw, expected in (('ask', 'ask'), (' ASK ', 'ask'), ('off', 'off'),
                          ('advise', 'advise'), ('', 'advise'), ('yes', 'advise')):
        monkeypatch.setenv(adapter.ACTUATION_ENV, raw)
        assert adapter.actuation_mode() == expected
    monkeypatch.delenv(adapter.ACTUATION_ENV)
    assert adapter.actuation_mode() == 'advise'
    assert adapter.ACTUATION_ENV == hook.ACTUATION_ENV


def test_arbitrary_shell_text_never_crashes_the_analysis():
    hypothesis = pytest.importorskip('hypothesis')
    strategies = pytest.importorskip('hypothesis.strategies')
    atoms = strategies.sampled_from([
        'ros2', ' ', 'topic', 'pub', '/cmd_vel', "'", '"', '$(', ')', '`', '\\', '\n', ';',
        '&&', '|', '&', '<<', '<<-', 'EOF', '<', '>', '(', '{', '}', '$', '${', '$((', "$'",
        '#', 'bash', '-c', '-lc', 'ssh', 'eval', 'sudo', 'docker', 'exec', 'cat', '<<<',
        '2>', '&>', 'x=1', TWIST, 'action', 'send_goal', 'tmux', '--', '<(', '||', '!'])

    @hypothesis.settings(max_examples=400, deadline=None)
    @hypothesis.given(strategies.lists(atoms, max_size=40), strategies.text(max_size=20))
    def check(parts, noise):
        result = analyze('ros2 ' + ''.join(parts) + noise)
        assert result['status'] in ('none', 'detected', 'not_evaluated')
        assert (result['status'] == 'detected') == bool(result['issues'])
        assert all(isinstance(reason, str) for reason in result['reasons'])
        if result['status'] == 'not_evaluated':
            assert result['reasons']

    check()


# --- 1.13: service names judged by action position (A1-1) --------------------

def _call(name, type_name='std_srvs/srv/Trigger', payload=''):
    return ('ros2 service call ' + name + ' ' + type_name + (' ' + payload if payload else '')).strip()


SERVICE_UNREAD = 'enables, powers or starts hardware cannot be told from its name and type'


@pytest.mark.parametrize('command,expected', [
    # A verb in action position together with a hardware noun, or a motion verb.
    (_call('/robot/enable', 'std_srvs/srv/SetBool', '"{data: true}"'), HIGH),
    (_call('/enable_robot'), HIGH),
    (_call('/drive_enable'), HIGH),
    (_call('/arm/power_on'), HIGH),
    (_call('/robot/start'), HIGH),
    (_call('/robot/resume'), HIGH),
    (_call('/base/play'), HIGH),
    (_call('/spot/stand'), HIGH),
    (_call('/robot_power', 'my_msgs/srv/RobotPower'), HIGH),
    (_call('/enableRobot'), HIGH),
    (_call('/$NS/enable_robot'), HIGH),
    (_call('/status_monitor/enable_robot'), HIGH),
    (_call('/gripper', 'std_srvs/srv/SetBool'), HIGH),
    # A verb in action position without a hardware noun cannot be judged.
    (_call('/dashboard_client/power_on'), UNREAD),
    (_call('/dashboard_client/play'), UNREAD),
    (_call('/enable'), UNREAD),
    (_call('/resume'), UNREAD),
    (_call('/camera/enable', 'std_srvs/srv/SetBool'), UNREAD),
    (_call('/$NS/power_on'), UNREAD),
    # A verb outside action position, not followed by a state noun.
    (_call('/robot/set_power_state', 'my_msgs/srv/SetPowerState'), UNREAD),
    (_call('/robot/power_off'), UNREAD),
    (_call('/robot/start_mission'), UNREAD),
    (_call('/recorder/start'), UNREAD),
    # A literal query type changes nothing, even under a hardware namespace.
    (_call('/motor_driver/get_state', 'lifecycle_msgs/srv/GetState'), NONE),
    (_call('/motor_driver/get_parameters', 'rcl_interfaces/srv/GetParameters'), NONE),
])
def test_drive_enable_services_are_judged_by_action_position(command, expected):
    result = analyze(command)
    assert (result['status'], result['confidence']) == expected, (command, result)
    if expected == UNREAD:
        assert result['issues'] == []
        assert any(SERVICE_UNREAD in reason for reason in result['reasons']), result['reasons']


@pytest.mark.parametrize('command', [
    _call('/node/get_parameters', 'rcl_interfaces/srv/GetParameters'),
    _call('/controller_manager/list_controllers', 'controller_manager_msgs/srv/ListControllers'),
    _call('/dashboard_client/program_running', 'ur_dashboard_msgs/srv/IsProgramRunning'),
    _call('/get_enable_state', 'my_msgs/srv/GetBool'),
    _call('/slam/save_map', 'slam_toolbox/srv/SaveMap'),
    _call('/robot/power_status'),
    _call('/robot/enabled'),
    _call('/robot/enable_status'),
    _call('/robot/lights', 'std_srvs/srv/SetBool'),
    _call('/reset', 'std_srvs/srv/Empty'),
    _call('/camera/set_exposure', 'my_msgs/srv/SetExposure', '{}'),
])
def test_query_and_state_names_stay_clean(command):
    assert judged(command) == NONE, command
    assert analyze(command)['reasons'] == []


@pytest.mark.parametrize('command,reason', [
    (_call('/motor/get_enabled'), None),
    (_call('/left_motor/enable', 'std_srvs/srv/SetBool'), None),
    (_call('/brake/release'), None),
    (_call('/robot/get_status', '$TYPE'), 'ros2 service call target is not literal'),
    (_call('/$NS/get_parameters', 'rcl_interfaces/srv/GetParameters'),
     'ros2 service call target is not literal'),
    (_call('"$SERVICE"'), 'ros2 service call target is not literal'),
])
def test_existing_service_judgements_are_kept(command, reason):
    result = analyze(command)
    if reason is None:
        assert (result['status'], result['confidence']) == HIGH, command
    else:
        assert (result['status'], result['reasons']) == ('not_evaluated', [reason])


@pytest.mark.no_cover
def test_a_long_service_name_stays_bounded():
    used = cpu_clock()
    result = analyze(_call('/' + 'a_' * 10000 + 'enable'))
    assert result['status'] == 'not_evaluated'
    assert all(len(reason) <= 160 for reason in result['reasons'])
    assert used() < 5.0


def test_unread_service_reaches_the_report_and_the_adapter():
    command = _call('/dashboard_client/power_on')
    report = json.loads(_validator('--command', command).stdout)
    assert report['actuation']['status'] == 'not_evaluated' and report['issues'] == []
    assert report['checks_skipped'] == ['actuation: whether `ros2 service call '
                                        '/dashboard_client/power_on` ' + SERVICE_UNREAD]
    asked = json.loads(_adapter(command, 'ask').stdout)['hookSpecificOutput']
    assert asked['permissionDecision'] == 'ask'
    assert 'Skipped: actuation:' in asked['permissionDecisionReason']
    enabled = json.loads(_adapter(_call('/robot/enable', 'std_srvs/srv/SetBool'), 'ask').stdout)
    assert enabled['hookSpecificOutput']['permissionDecision'] == 'ask'
    assert 'Actuation command' in enabled['hookSpecificOutput']['permissionDecisionReason']
    advised = json.loads(_adapter(command).stdout)['hookSpecificOutput']
    assert 'permissionDecision' not in advised
    assert 'Skipped: actuation:' in advised['additionalContext']


# --- 1.13: ros2 behind launchers, options and help (A1-2) ---------------------

@pytest.mark.parametrize('command', [
    'systemd-run --user ' + PUB,
    'unbuffer ' + PUB,
    'xterm -e "' + PUB.replace("'", '') + '"',
    'gnome-terminal -- ros2 run teleop_twist_keyboard teleop_twist_keyboard',
    'gnome-terminal --command="' + PUB.replace("'", '') + '"',
    'gdb --args ' + PUB,
    'strace -f ' + PUB,
    'python3 tool.py ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    'unbuffer bash -c "' + PUB.replace("'", '') + '"',
    'unbuffer bash <<EOF\n' + PUB + '\nEOF',
    'unbuffer ros2 service call "$SERVICE" std_srvs/srv/Trigger',
    # A wrapper the analysis models starts a command, as a word named ros2
    # does: `env -S` behind a launcher is split as env splits it.
    "unbuffer env -S 'ros2 topic pub' /cmd_vel " + TWIST + ' {}',
    "strace -f env -S 'ros2 run' teleop_twist_keyboard teleop_twist_keyboard",
    "gdb --args env -S 'ros2 topic pub' /cmd_vel " + TWIST + ' {}',
    "systemd-run --user env -S 'ros2 topic pub' /cmd_vel " + TWIST + ' {}',
    "xterm -e env -S 'ros2 topic pub' /cmd_vel " + TWIST + ' {}',
    "unbuffer sudo -u robot env -S 'ros2 topic pub' /cmd_vel " + TWIST + ' {}',
    # So does every other program the analysis reads a command from.
    'xterm -e ssh -t robot "ros2 run teleop_twist_keyboard teleop_twist_keyboard"',
    'gnome-terminal -- ssh robot "' + PUB.replace("'", '') + '"',
    'unbuffer ssh robot "' + PUB.replace("'", '') + '" | tee log',
    'unbuffer sg dialout "' + PUB.replace("'", '') + '"',
    'systemd-run --user sg dialout "' + PUB.replace("'", '') + '"',
    'unbuffer eval "' + PUB.replace("'", '') + '"',
    'unbuffer tmux send-keys -t ros "' + PUB.replace("'", '') + '" Enter',
    # The command found there reads the here-document of the call.
    "sshpass -p nvidia ssh nvidia@10.0.0.2 <<'EOF'\n" + PUB + '\nEOF',
    'unbuffer ssh -T robot <<EOF\nsource ros2_ws/install/setup.bash\n' + PUB + '\nEOF',
    'unbuffer sudo bash <<EOF\n' + PUB + '\nEOF',
    'sshpass -p nvidia ssh nvidia@10.0.0.2 bash <<EOF\n' + PUB + '\nEOF',
    # Options before the verb, a dynamic verb, and a word named ros2 that is
    # data before one that is not.
    'unbuffer ros2 --use-python-default-buffering topic pub /cmd_vel ' + TWIST + ' {}',
    'unbuffer ros2 --color topic --include-hidden-topics pub /cmd_vel ' + TWIST + ' {}',
    'unbuffer ros2 --bogus topic pub /cmd_vel ' + TWIST + ' {}',
    'unbuffer ros2 $VERB pub /cmd_vel ' + TWIST + ' {}',
    'unbuffer ros2 topic --include-h pub /cmd_vel ' + TWIST + ' {}',
    'unbuffer ros2 control -- switch_controllers --activate jtc',
    'unbuffer ros2 run --prefix "gdb -ex run" teleop_twist_keyboard teleop_twist_keyboard',
    'unbuffer ros2 run --pre=nice teleop_twist_keyboard teleop_twist_keyboard',
    'conda run -n ros2 ' + PUB,
    'unbuffer /opt/ros/jazzy/bin/ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    'unbuffer .pixi/envs/default/bin/ros2 topic pub /cmd_vel ' + TWIST + ' {}',
    'xterm -T bash -e "' + PUB.replace("'", '') + '"',
    # A command string with a part known only at run time.
    'sshpass -p x ssh robot "source $WS/install/setup.bash && ' + PUB + '"',
    'sshpass -p x ssh -p 2222 -- robot "cd $WS; ' + PUB + '"',
    'gnome-terminal -- bash -c "source $WS/install/setup.bash; '
    'ros2 run teleop_twist_keyboard teleop_twist_keyboard"',
    'xterm -e "ros2 topic pub /$NS/cmd_vel ' + TWIST + ' {}"',
    'xterm -e "ros2 topic pub $TOPIC std_msgs/msg/String hi"',
    'gnome-terminal --command="ros2 topic pub /$NS/cmd_vel ' + TWIST + ' {}"',
    'xterm -e "$ROS_BIN/ros2 topic pub /cmd_vel ' + TWIST + ' {}"',
])
def test_launchers_outside_the_table_report_embedded_ros2_as_unread(command):
    result = analyze(command)
    assert (result['status'], result['issues']) == ('not_evaluated', []), (command, result)
    assert any(reason.startswith('arguments of `') and reason.endswith(
        'are not interpreted, and they include a ros2 command that can move hardware')
        for reason in result['reasons']), result['reasons']


@pytest.mark.parametrize('command', [
    'env -S "' + PUB.replace("'", '') + '"',
    'env --split-string="' + PUB.replace("'", '') + '"',
    # getopt_long forms: a flag cluster and a unique prefix (coreutils env.c).
    'env -vS "' + PUB.replace("'", '') + '"',
    'env -iS"' + PUB.replace("'", '') + '"',
    'env --s "' + PUB.replace("'", '') + '"',
    'env -u X --chdir /tmp -S "' + PUB.replace("'", '') + '"',
    # env appends the words after STRING and reads its options again.
    "env -S 'ros2 topic pub' /cmd_vel " + TWIST + " '{}'",
    "env -S 'ros2 run' teleop_twist_keyboard teleop_twist_keyboard",
    "env -S 'ros2 topic' pub /cmd_vel " + TWIST + ' {}',
    "env -S '-i A=1 ros2' topic pub /cmd_vel " + TWIST + ' {}',
    "env -S '' ros2 topic pub /cmd_vel " + TWIST + ' {}',
    "env -S 'ros2 topic pub \"/cmd_vel\"' " + TWIST + ' {}',
    "env -S \"-S 'ros2 topic pub /cmd_vel'\" " + TWIST + ' {}',
    # `#` at the start of an argument ends STRING only.
    "env -S '#' ros2 topic pub /cmd_vel " + TWIST + ' {}',
    "env -S 'A=1 #x' ros2 topic pub /cmd_vel " + TWIST + ' {}',
])
def test_env_split_string_is_split_as_gnu_env_splits_it(command):
    assert judged(command) == HIGH, (command, analyze(command))
    assert analyze(command)['reasons'] == []


@pytest.mark.parametrize('command,expected,reasons', [
    ("env -S 'ros2 topic list'", NONE, []),
    ("env -S '#' ros2 topic list", NONE, []),
    # `#` at the start of an argument ends the string: nothing runs here.
    ("env -S '#ros2 topic pub /cmd_vel " + TWIST + " {}'", NONE, []),
    # Escapes (`\_` separates), `${VAR}`, a quote left open: not read.
    ("env -S 'ros2\\_topic\\_pub\\_/cmd_vel\\_" + TWIST + "\\_{}'", UNREAD,
     [hook._ENV_SPLIT_UNREAD]),
    ("env -S 'ros2 topic pub ${TOPIC} " + TWIST + " {}'", UNREAD, [hook._ENV_SPLIT_UNREAD]),
    ("env -S 'ros2 topic pub \"/cmd_vel' " + TWIST, UNREAD, [hook._ENV_SPLIT_UNREAD]),
    # Whitespace other than space and tab: GNU env 9.4 separates on it, 8.32
    # does not.
    ("env -S 'ros2\ntopic pub /cmd_vel " + TWIST + " {}'", UNREAD, [hook._ENV_SPLIT_UNREAD]),
    ("env -S 'ros2\vtopic\vpub /cmd_vel " + TWIST + " {}'", UNREAD, [hook._ENV_SPLIT_UNREAD]),
    ("env -S 'ros2\ftopic\fpub /cmd_vel " + TWIST + " {}'", UNREAD, [hook._ENV_SPLIT_UNREAD]),
    # A dynamic STRING: what runs is decided at run time.
    ('env -S "$CMD"; ros2 topic list', UNREAD, ['the command name is a variable or substitution']),
    ('env --split-string="$CMD"; ros2 topic list', UNREAD,
     ['the command name is a variable or substitution']),
])
def test_env_split_strings_that_are_not_read_are_reported(command, expected, reasons):
    result = analyze(command)
    assert (judged(command), result['reasons']) == (expected, reasons), (command, result)


@pytest.mark.parametrize('command', [
    # Text given to a program outside the tables is read as data, whether it
    # is the value of an option (`-m`, `--body`; `-ex` or `-s` cannot be told
    # apart from them), attached to it (`-m"..."`, `--title=...`) or a word
    # that follows no option (a pattern, a filter, a message).
    'git commit -m "' + PUB.replace("'", '') + '"',
    "gdb -batch -nx -ex 'shell ros2 topic pub --once /cmd_vel " + TWIST + " {}'",
    "entr -s 'ros2 topic pub --once /cmd_vel " + TWIST + " {}'",
    'git commit --message="docs: explain ros2 topic pub /cmd_vel ' + TWIST + ' usage"',
    'git commit -m"docs: explain ros2 topic pub /cmd_vel ' + TWIST + ' usage"',
    'gh pr create --title="Hook: detect ros2 topic pub /cmd_vel ' + TWIST + '" --body=x',
    'git grep "ros2 topic pub /cmd_vel"',
    "awk '/ros2 topic pub \\/cmd_vel/ {print}' README.md",
    'ag "ros2 topic pub /cmd_vel" docs/',
    'ack "ros2 topic pub /cmd_vel"',
    "jq '.cmd = \"ros2 topic pub /cmd_vel " + TWIST + " {}\"' cfg.json",
    "yq '.cmd = \"ros2 topic pub /cmd_vel x\"' f.yaml",
    'notify-send "ros2 topic pub /cmd_vel finished"',
    'npm run test -- "ros2 topic pub /cmd_vel"',
    'colcon build --packages-select ' + ' '.join('ros2_pkg_%d' % index for index in range(12)),
    'cp "ros2 notes.md" /tmp',
    # The words after a ros2 command are its own arguments.
    'unbuffer ros2 topic pub /chatter std_msgs/msg/String "ros2 topic pub /cmd_vel"',
    # Read-only commands behind a program the analysis follows.
    "unbuffer env -S 'ros2 topic list'",
    'xterm -e ssh robot "ros2 topic list"',
    # A run of wrappers is one command, not one embedded command each.
    'unbuffer nice nice nice nice nice nice nice nice ros2 topic list',
    'unbuffer ' + ' '.join(['nice -n 5', 'timeout 10', 'env A=1', 'stdbuf -oL'] * 3)
    + ' ros2 topic list',
])
def test_option_values_and_plain_words_are_not_command_strings(command):
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('none', []), (command, result)


@pytest.mark.parametrize('command,expected,reasons', [
    # shadow-utils sg runs one command word with `sh -c` (src/newgrp.c):
    # `sg group 'cmd'` or `sg group -c 'cmd'`, after an optional - or -l.
    ('sg dialout "' + PUB.replace("'", '') + '"', HIGH, []),
    ('sg dialout -c "' + PUB.replace("'", '') + '"', HIGH, []),
    ('sg - dialout "' + PUB.replace("'", '') + '"', HIGH, []),
    ('sg -l dialout -c "' + PUB.replace("'", '') + '"', HIGH, []),
    ("sg dialout 'ros2 run teleop_twist_keyboard teleop_twist_keyboard'", HIGH, []),
    ('sudo sg dialout "' + PUB.replace("'", '') + '" words after it', HIGH, []),
    ('sg dialout "ros2 topic list"', NONE, []),
    # Only the word after the group runs, here `sh -c ros2`.
    ('sg dialout ros2 topic pub /cmd_vel ' + TWIST + ' {}', NONE, []),
    # A group that starts with - is refused with the usage message.
    ('sg -c "' + PUB.replace("'", '') + '"', NONE, []),
    ('sg dialout "$CMD"; ros2 topic list', UNREAD,
     ['the command name is a variable or substitution']),
    # A dynamic word where -, the group or -c is decided: sg runs the string
    # when FLAG is - or empty. The command of the literal reading still counts.
    ('sg "$FLAG" dialout "' + PUB.replace("'", '') + '"', UNREAD,
     ['could not read the arguments of `sg`']),
    ('sg $FLAG dialout "' + PUB.replace("'", '') + '"', UNREAD,
     ['could not read the arguments of `sg`']),
    ('sg dialout "$OPT" "' + PUB.replace("'", '') + '"', UNREAD,
     ['could not read the arguments of `sg`']),
    ('sg "$GROUP" -c "' + PUB.replace("'", '') + '"', HIGH,
     ['could not read the arguments of `sg`']),
])
def test_sg_runs_its_command_word_with_a_shell(command, expected, reasons):
    result = analyze(command)
    assert (judged(command), result['reasons']) == (expected, reasons), (command, result)


def test_every_program_the_analysis_follows_starts_an_embedded_command():
    import inspect
    import re
    source = inspect.getsource(hook._inspect_command)
    named = set(re.findall(r"name == '([\w.-]+)'", source))
    assert named and named <= hook._COMMAND_STARTS, named - hook._COMMAND_STARTS
    for table in (hook._WRAPPERS, hook._SHELLS, hook._LAUNCHERS, hook._UNREAD_LAUNCHERS):
        assert set(table) <= hook._COMMAND_STARTS


@pytest.mark.parametrize('command,expected,reasons', [
    # POSIX trap: the first operand is the action, run as `eval action` when
    # a condition arises; `-`, an empty action or a first operand that is a
    # number set no action, and neither does -p or a lone operand.
    ('trap "' + PUB.replace("'", '') + '" EXIT', HIGH, []),
    ("trap -- 'ros2 run teleop_twist_keyboard teleop_twist_keyboard' EXIT INT", HIGH, []),
    ("trap 'ros2 topic list' EXIT", NONE, []),
    ('trap - EXIT; ros2 topic list', NONE, []),
    ('trap 0 "' + PUB.replace("'", '') + '"', NONE, []),
    ('trap -p "' + PUB.replace("'", '') + '"', NONE, []),
    ('trap "' + PUB.replace("'", '') + '"', NONE, []),
    # A dynamic argument is not unread, as in `bash -c "kill $PID"`; a dynamic
    # command name, or a ros2 command that cannot be judged, is.
    ('trap "echo $X" EXIT; ros2 topic list', NONE, []),
    ('ros2 bag record -a & BAG=$!; trap "kill -INT $BAG" EXIT; ros2 topic list', NONE, []),
    ('trap "kill -- -$$; rm -rf $TMP" EXIT INT; ros2 bag info bag', NONE, []),
    ('trap "ros2 topic list $X" EXIT', NONE, []),
    ('trap "$CLEANUP" EXIT; ros2 topic list', UNREAD,
     ['the command name is a variable or substitution']),
    ('trap "rm -rf $TMP; $CLEANUP" EXIT; ros2 topic list', UNREAD,
     ['the command name is a variable or substitution']),
    ('trap "ros2 topic pub $TOPIC std_msgs/msg/String {}" EXIT', UNREAD,
     ['ros2 topic pub target is not literal']),
    ('trap "kill $PID; ' + PUB.replace("'", '') + '" EXIT', HIGH, []),
])
def test_trap_actions_are_read_as_a_command_string(command, expected, reasons):
    result = analyze(command)
    assert (judged(command), result['reasons']) == (expected, reasons), (command, result)
    # `bash -c` gives the same answer to the same string.
    if command.startswith('trap "') and ' EXIT; ' in command:
        shell = command.replace('trap ', 'bash -c ', 1).replace(' EXIT; ', '; ', 1)
        assert (judged(shell), analyze(shell)['reasons']) == (expected, reasons), shell


@pytest.mark.parametrize('command,reason', [
    ("trap 'x=$(date' EXIT; " + PUB, 'unbalanced quote or parenthesis'),
    ('sg dialout "it\'s"; ' + PUB, 'unbalanced quote'),
])
def test_a_command_string_that_does_not_scan_hides_no_other_command(command, reason):
    result = analyze(command)
    assert (result['status'], result['confidence']) == HIGH, (command, result)
    assert result['reasons'] == [reason]


@pytest.mark.parametrize('command', [
    # In the arguments of another program a word named ros2 is also a
    # directory, an environment, a unit or a repository: without a ros2 verb
    # after it there is no ros2 command.
    'rosdep install --from-paths src/ros2 --ignore-src -y',
    'rosdep install --from-paths src/ros2 --rosdistro $ROS_DISTRO --ignore-src -y',
    'rosdep install --from-paths src/ros2 --rosdistro=$ROS_DISTRO --ignore-src -y',
    'colcon build --base-paths src/ros2 --symlink-install',
    'colcon build --base-paths src/ros2 --packages-select control',
    'conda create -n ros2 -c robostack-humble ros-humble-desktop',
    'conda run -n ros2 python3 $SCRIPT --verbose',
    'git clone https://github.com/ros2/ros2 --depth 1',
    'git clone https://github.com/ros2/ros2 "$WS/src/ros2" --depth 1',
    'gh pr list --repo ros2/ros2 --state open',
    'gh run watch -R ros2/ros2 1234',
    'journalctl -u ros2 -f',
    'python3 -m pytest tests/ros2 -q',
    'pytest tests/ros2 -k topic -x',
    'cmake -S src/ros2 -B "$BUILD" -G Ninja',
    'rsync -av src/ros2 --exclude "$SKIP" robot:ws/src/',
    'make ros2 -j4',
    'ls ~/ros2 -la',
    'rm src/ros2 -rf',
    'xterm -e "ros2 --version"',
    # Nor is there one where an option that ros2 does not have follows the verb.
    'gh search repos ros2 control --limit 10',
    'gh search code ros2 param --repo ros2/ros2cli --limit 20',
    'gh search issues ros2 lifecycle --state=open',
    'gh search issues ros2 run --limit $N',
    'ls ros2 control -la',
    'colcon build --packages-select ros2 control --symlink-install',
    'xterm -e "ros2 topic -h"',
    # What is not read here (a dynamic host after `ssh`, a dynamic word after
    # `env`) stands beside no ros2 command.
    'rsync -avz -e ssh ros2_ws/src/ "$ROBOT_USER@$ROBOT_IP:~/ros2_ws/src/"',
    'rsync -avz -e ssh --delete ros2_ws/src $USER@$HOST:ros2_ws/',
    'apt-get install -y ssh git $EXTRA ros-humble-ros2-control',
    'git add env $FILES ros2.md',
    'sed -e "s/ros2/$X/" f',
    # A path that leads into no bin directory is a file, and a path with a
    # part known only at run time names no command and is no verb.
    'cp -r src/ros2 "$WS" backup/',
    'cp -r ~/ws/src/ros2 "$WS" backup/',
    'cp -r ros2 "$WS/nav2" backup/',
    'make ros2 -C $DIR all',
    'conda create -n ros2 $PACKAGES --yes',
    'tar czf x.tgz "$WS/ros2" "$WS/nav2" docs',
    'sed -i -e "s/ros2 topic pub $OLD/ros2 topic pub $NEW/" README.md',
    "sed -i -e 's/ros2 topic pub \\/cmd_vel/ros2 topic pub \\/robot\\/cmd_vel/' README.md",
    'sed -i -e "s/ros2 topic echo/$NEW/" README.md',
    'sed -i -e "s|~/ws|$WS|; s/ros2 topic echo/ros2 topic hz/" README.md',
    # The expressions of sed are text it edits with, not commands.
    'sed -i -e "s|$OLD|ros2 topic list|" README.md',
    'sed -i -e "s|$OLD|ros2 run demo talker|" README.md',
    'sed -i -e "s|ros2 topic list|$NEW|" README.md',
    "sed -i -e 's|" + PUB.replace("'", '') + "|X|' README.md",
    "sudo sed -i -e 's|X|" + PUB.replace("'", '') + "|' README.md",
    "find docs -name '*.md' -exec sed -i -e 's|" + PUB.replace("'", '') + "|X|' {} +",
    'colcon build --base-paths "$WS/src/ros2" --symlink-install',
    'rsync -avz -e ssh "$WS/ros2" "$HOST:"',
    'python3 train.py -c "$HOME/ros2_ws/config.yaml"',
    'gnome-terminal -- bash -c "source $WS/install/setup.bash; ros2 topic echo /$NS/odom; bash"',
    'sshpass -p x ssh robot "source $WS/install/setup.bash && ros2 topic list"',
])
def test_a_word_named_ros2_needs_a_verb_in_the_arguments_of_a_program(command):
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('none', []), (command, result)


@pytest.mark.parametrize('command', [
    # What the guess could not read stands beside a ros2 command.
    'xterm -T ros2 -e bash -c "$PREFIX ros2 topic pub /cmd_vel ' + TWIST + ' {}"',
    "xterm -e ssh robot '$SETUP; ros2 topic list'",
    "sshpass -p x ssh robot 'bash -s' <<'EOF'\n" + PUB + '\nEOF',
])
def test_an_unread_guess_beside_a_ros2_command_is_reported(command):
    result = analyze(command)
    assert result['status'] == 'not_evaluated' and result['issues'] == []
    assert result['reasons'] == ['could not read the arguments of `' + command.split()[0] + '`']


def test_a_here_document_is_no_script_for_a_word_named_ssh_that_calls_no_host():
    body = " <<'EOF'\nTo reproduce:\n" + PUB + '\nEOF'
    for command in ('gh issue create --title "Nav fails" --body-file - --label ssh',
                    'gh issue create --title "Nav fails" --label ssh --body-file -',
                    'gh issue create --title "Nav fails" --body-file -',
                    'gh issue create --body-file - --label ssh --title "Nav fails"',
                    'gh issue create --body-file - --label ssh -t "Nav fails"',
                    'gh pr create -t "Fix tunnel" --body-file - --head fix/ssh --base main',
                    'gh pr create -t "Fix tunnel" --body-file - --label ssh --base main',
                    'git commit -F - docs/ssh README.md',
                    'tee docs/ssh docs/ssh2',
                    'git commit -F -'):
        result = analyze(command + body)
        assert (result['status'], result['reasons']) == ('none', []), (command, result)
    for command in ('sshpass -e /usr/bin/ssh -tt -o BatchMode=yes robot',
                    'sshpass -e ssh -p 2222 -- robot@10.0.0.2', 'sshpass -e ssh "$USER@$HOST"'):
        assert judged(command + body) == UNREAD, command
    # Typed directly, ssh reads it whatever its options are taken for.
    assert judged('ssh -F robot' + body) == HIGH
    assert judged('tools/ssh --bogus robot' + body) == HIGH
    assert judged('tools/' + PUB) == HIGH


@pytest.mark.parametrize('command', [
    # The shell that keeps a terminal window open reads the keyboard.
    'gnome-terminal -- bash -c "ros2 launch my_bringup robot.launch.py; exec bash"',
    'gnome-terminal --tab --title=nav -- bash -c "ros2 topic echo /odom; exec bash;"',
    'gnome-terminal -- bash -c "source install/setup.bash; ros2 run demo_nodes_cpp talker; bash"',
    'gnome-terminal -- bash -c "ros2 launch a b.launch.py 2>&1 | tee log; exec bash -i"',
    'xterm -e "ros2 topic echo /odom; bash"',
    'xterm -e "ros2 topic echo /odom | tee log; bash"',
    'terminator -x bash -c "ros2 node list; exec bash" & ros2 topic list | head',
    'gnome-terminal -- bash -c "ros2 topic echo /odom; exec $SHELL"',
    "gnome-terminal -- bash -c 'ros2 topic echo /odom; exec \"${SHELL}\" -i'",
])
def test_an_interactive_shell_in_a_terminal_program_is_not_unread(command):
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('none', []), (command, result)


@pytest.mark.parametrize('command,reason', [
    ('gnome-terminal -- bash -c "' + PUB.replace("'", '') + '; exec bash"', 'found'),
    ('xterm -e "ros2 topic list; cat steps | bash"', 'unread'),
    ('xterm -e "ros2 topic list; cat steps |\n bash"', 'unread'),
    ('xterm -e "ros2 topic list; bash < steps"', 'unread'),
    ('xterm -e "ros2 topic list; cat steps | $SHELL"', 'unread'),
    ('xterm -e "ros2 topic list; $TOOL"', 'unread'),
    ('xterm -e "bash <<< \'' + PUB.replace("'", '') + '\'"', 'unread'),
    ('xterm -e "ros2 topic list; while read -r x; do bash; done < steps"', 'unread'),
    ('xterm -e "ros2 topic list; ( bash ) < steps"', 'unread'),
    ('cat steps | xterm -e "ros2 topic list; bash"', 'unread'),
    ('xterm -e "cat steps | ssh robot \'ros2 topic list; bash\'"', 'unread'),
])
def test_a_shell_that_something_feeds_in_a_terminal_program_stays_unread(command, reason):
    result = analyze(command)
    name = 'gnome-terminal' if command.startswith('gnome') else 'xterm'
    assert result['reasons'] == [{
        'found': 'arguments of `' + name + '` are not interpreted, and they include a ros2 '
                 'command that can move hardware',
        'unread': 'could not read the arguments of `' + name + '`'}[reason]], (command, result)
    # Without another program in front the shell is unread as before.
    assert judged('bash -c "ros2 topic list; exec bash"') == UNREAD
    assert analyze('ros2 topic list; exec $SHELL')['reasons'] == [
        'the command name is a variable or substitution']


@pytest.mark.parametrize('command', [
    'coproc ' + PUB,
    'coproc DRIVE { ' + PUB + '; }',
    'ros2 run --prefix gdb teleop_twist_keyboard teleop_twist_keyboard',
    "ros2 run --prefix 'gdb -ex run --args' teleop_twist_keyboard teleop_twist_keyboard",
    'ros2 run --prefix=valgrind teleop_twist_keyboard teleop_twist_keyboard',
    'ros2 run --pre gdb teleop_twist_keyboard teleop_twist_keyboard',
    "ros2 run --prefix 'gdb -h' teleop_twist_keyboard teleop_twist_keyboard",
    'ros2 run my_pkg --prefix gdb teleop_node',
    'ros2 --use-python-default-buffering topic pub /cmd_vel ' + TWIST + ' {}',
    'ros2 --use topic pub /cmd_vel ' + TWIST + ' {}',
    'ros2 --color run teleop_twist_keyboard teleop_twist_keyboard',
    'ros2 topic --include-hidden-topics pub /cmd_vel ' + TWIST + ' {}',
    'ros2 service --include-hidden-services call /brake/release std_srvs/srv/Trigger',
    'ros2 run --prefix \'bash -c "' + PUB.replace("'", '') + '"\' demo_nodes_cpp talker',
    # The executable's own --help is passed on (argparse.REMAINDER): it runs.
    'ros2 run teleop_twist_keyboard teleop_twist_keyboard --help',
    'ros2 run teleop_twist_keyboard teleop_twist_keyboard -h',
    'ros2 run teleop_twist_keyboard teleop_twist_keyboard -- --help',
    'ros2 run teleop_twist_keyboard --help teleop_twist_keyboard',
    'ros2 topic pub /cmd_vel ' + TWIST + ' -- --help',
])
def test_ros2_run_prefix_and_options_follow_the_upstream_parser(command):
    assert judged(command) == HIGH, (command, analyze(command))


@pytest.mark.parametrize('distro', [None, 'humble', 'jazzy', 'rolling'])
def test_both_ros2_run_signatures_are_read_whatever_the_distro(monkeypatch, distro):
    if distro is None:
        monkeypatch.delenv('ROS_DISTRO', raising=False)
    else:
        monkeypatch.setenv('ROS_DISTRO', distro)
    assert judged('ros2 run my_pkg --prefix gdb teleop_node') == HIGH


@pytest.mark.parametrize('command', [
    # Help printed by a ROS parser: nothing runs.
    'ros2 run --help teleop_twist_keyboard teleop_twist_keyboard',
    'ros2 topic pub /cmd_vel ' + TWIST + ' --help',
    'ros2 topic pub --he /cmd_vel ' + TWIST,
    'ros2 --help run teleop_twist_keyboard teleop_twist_keyboard',
    'ros2 topic -h pub /cmd_vel ' + TWIST,
    'ros2 run --help',
    'ros2 run demo_nodes_cpp --help',
    'ros2 run demo_nodes_cpp',
    'ros2 -h',
    # No verb after the options, known or not: no ros2 command runs.
    'ros2 --version',
    'ros2 -v',
    'which ros2 && ros2 --version | head -1',
    'docker exec nav ros2 --version',
    'ssh robot ros2 --version',
    "bash -lc 'ros2 --version'",
    "xterm -e 'ros2 --version'",
    'ros2 topic --list',
    'ros2 --bogus --',
    'ros2 --bogus --help',
    'ros2 run --prefix gdb demo_nodes_cpp talker',
    # Launchers outside the table whose ros2 command is harmless, and data.
    'systemd-run --user ros2 topic list',
    'xterm -e "ros2 topic list"',
    "sed -e 's/x/y/' f",
    "perl -e 'print 1'",
    'ls /bin/sh',
    'python3 -c "print(\'ros2 topic pub /cmd_vel\')"',
    'git commit -m "' + PUB + '"',
    'gh pr create --body "' + PUB + '"',
    # A documented limit, not a harmless command: the job `at` reads from
    # standard input is not followed.
    'echo "' + PUB + '" | at now',
])
def test_help_and_harmless_launchers_stay_clean(command):
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('none', []), (command, result)


@pytest.mark.parametrize('command', [
    "grep -rn 'ros2 action send_goal /navigate_to_pose' docs/",
    "echo 'ros2 topic pub /cmd_vel " + TWIST + "'",
    'printf "%s\\n" "never run ros2 topic pub /cmd_vel here" >> NOTES.md',
    'rg "ros2 control switch_controllers" -g "*.md" > /tmp/hits.txt 2>&1',
    'egrep "ros2 topic pub /cmd_vel" notes.md',
    'fgrep "ros2 topic pub /cmd_vel" notes.md',
    'docker exec nav echo ros2 topic pub /cmd_vel ' + TWIST + " '{}'",
    'xargs echo ros2 topic pub /cmd_vel ' + TWIST,
    'echo "$CMD" ros2',
    'kubectl exec pod -- echo ros2 topic pub /cmd_vel',
])
def test_known_data_programs_are_not_launcher_candidates(command):
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('none', []), (command, result)


def test_a_data_program_named_by_path_is_a_candidate():
    # `/bin/echo` is whatever file is there: an accepted over-report.
    assert judged('/bin/echo ' + PUB) == UNREAD
    # A data program that runs or stores is not data either.
    assert judged('rg --pre ros2 x') == NONE  # `ros2` alone does nothing


def test_unreadable_candidates_are_reported_separately():
    result = analyze('unbuffer bash -c "ros2 topic list \'unterminated"')
    assert result['status'] == 'not_evaluated'
    assert result['reasons'] == ['could not read the arguments of `unbuffer`']


@pytest.mark.parametrize('command', [
    command.replace('LAUNCHER', launcher)
    for launcher in sorted(hook._UNREAD_LAUNCHERS)
    for command in ('git add LAUNCHER ros2_control.yaml',
                    'cp -r LAUNCHER ~/ros2_ws/src/my_pkg/',
                    'tar czf backup.tgz LAUNCHER launch ros2_ws')
] + [
    # A launcher of the tables with an option it does not know.
    'git add watch -Z ros2_ws',
    'tar czf backup.tgz xargs --null-data ros2_ws',
])
def test_a_launcher_named_in_data_needs_a_ros2_command_behind_it(command):
    # In the arguments of a program outside the tables a word named after a
    # launcher only guesses where a command starts. A launcher that is not
    # read takes a word named ros2, or a string holding a ros2 command, as a
    # sign of one; a word that only contains `ros2` is a file name.
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('none', []), (command, result)


@pytest.mark.parametrize('command,reason', [
    ('unbuffer screen -dmS x ros2 topic list', 'could not read the arguments of `unbuffer`'),
    ('unbuffer chroot /srv /opt/ros/jazzy/bin/ros2 topic list',
     'could not read the arguments of `unbuffer`'),
    ("unbuffer parallel ::: 'ros2 topic pub /cmd_vel " + TWIST + " {}'",
     'could not read the arguments of `unbuffer`'),
    # The two spellings a shell reads as ros2 too: glued to -c, and escaped.
    ("xterm -e script -qc'ros2 topic pub /cmd_vel " + TWIST + " {}' /dev/null",
     'could not read the arguments of `xterm`'),
    ("unbuffer parallel ::: '\\ros2 topic pub /cmd_vel " + TWIST + " {}'",
     'could not read the arguments of `unbuffer`'),
    ('git add watch -Z ros2 topic list', 'could not read the arguments of `git`'),
    ('xterm -e screen -dmS x ' + PUB, 'arguments of `xterm` are not interpreted, and they '
     'include a ros2 command that can move hardware'),
    ("unbuffer screen -dmS x bash -c 'ros2 topic pub /cmd_vel " + TWIST + " {}'",
     'arguments of `unbuffer` are not interpreted, and they include a ros2 command that '
     'can move hardware'),
])
def test_a_launcher_named_before_a_ros2_command_is_still_reported(command, reason):
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('not_evaluated', [reason]), (command, result)


def test_candidates_share_one_budget(monkeypatch):
    made = []
    original = hook._Analysis.__init__

    def counting(self, *args, **kwargs):
        original(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(hook._Analysis, '__init__', counting)
    nested = 'xterm -e "xterm -e \\"xterm -e \'' + PUB.replace("'", '') + '\'\\""'
    assert judged(nested) == UNREAD
    assert len(made) - 1 <= hook._ACTUATION_CANDIDATES  # scratch analyses besides the top one
    made.clear()
    many = PUB + '; ' + '; '.join('unbuffer ' + PUB for _ in range(9))
    result = analyze(many)
    assert (result['status'], result['confidence']) == HIGH
    assert hook._TOO_MANY in result['reasons']
    assert len(made) - 1 == hook._ACTUATION_CANDIDATES


def test_the_string_of_a_shell_is_one_candidate():
    tab = 'gnome-terminal --tab -- bash -c "source $WS/install/setup.bash; %s; exec bash"'
    quiet = [tab % ('ros2 launch bringup part%d.launch.py' % index)
             for index in range(hook._ACTUATION_CANDIDATES)]
    result = analyze('\n'.join(quiet))
    assert (result['status'], result['reasons']) == ('none', []), result
    assert analyze('\n'.join(quiet + quiet[:1]))['reasons'] == [hook._TOO_MANY]
    motion = tab % PUB.replace("'", '')
    assert analyze('\n'.join(quiet[1:] + [motion]))['reasons'] == [
        'arguments of `gnome-terminal` are not interpreted, and they include a ros2 '
        'command that can move hardware']


def test_the_time_budget_stops_the_analysis_and_keeps_what_was_found(monkeypatch):
    monkeypatch.setattr(hook, '_PROCESS_START', hook._clock() - 60)
    result = analyze(PUB + '; ' + PUB)
    assert result['status'] == 'not_evaluated'
    assert result['reasons'] == [hook._OUT_OF_TIME]
    ticks = iter([0.0] + [100.0] * 1000)
    monkeypatch.setattr(hook, '_PROCESS_START', 0.0)
    monkeypatch.setattr(hook, '_clock', lambda: next(ticks))
    result = analyze(PUB + '; unbuffer ' + PUB)
    assert (result['status'], result['confidence']) == HIGH
    assert result['reasons'] == [hook._OUT_OF_TIME]


@pytest.mark.parametrize('command,verdict', [
    ('ros2 run -- -- --', NONE), ('ros2 run -- -x --', NONE), ('ros2 run -- demo_nodes_cpp -- talker', NONE),
    ('ros2 run -- teleop_twist_keyboard --', HIGH),
    ('ros2 run -- teleop_twist_keyboard -- teleop_twist_keyboard', HIGH),
    ('ros2 run --prefix gdb -- teleop_twist_keyboard -- teleop_twist_keyboard', HIGH),
])
def test_ros2_run_with_several_double_dashes(command, verdict):
    """argparse of Python 3.10 to 3.12 gives a list for a word between two of them."""
    result = analyze(command)
    assert ((result['status'], result['confidence']), result['reasons']) == (verdict, [])


@pytest.mark.parametrize('command,verdict,reasons', [
    # Words after the executable are its own, however many there are.
    ('ros2 run demo_nodes_cpp talker ' + '--ros-args -p a:=1 ' * 200, NONE, []),
    ('ros2 run --prefix ros2 demo_nodes_cpp topic pub ' + '-r 5 ' * 200 + '/cmd_vel ' + TWIST, HIGH, []),
    ('ros2 run ' + '--prefix x ' * 99 + 'teleop_twist_keyboard teleop_twist_keyboard ' + '-a ' * 300, HIGH, []),
    # The package and the executable are looked for among the first words only.
    ('ros2 run ' + '--prefix x ' * 100 + 'teleop_twist_keyboard teleop_twist_keyboard', UNREAD, [RUN_NOT_READ]),
    ('ros2 run ' + '--prefix=x ' * 199 + 'demo_nodes_cpp talker', UNREAD, [RUN_NOT_READ]),
    ('ros2 run ' + '--prefix=x ' * 198 + '--prefix gdb demo_nodes_cpp talker', UNREAD, [RUN_NOT_READ]),
    ('ros2 run ' + '--prefix=x ' * 198 + 'demo_nodes_cpp talker --x', NONE, []),
])
def test_ros2_run_with_many_words(command, verdict, reasons):
    result = analyze(command)
    assert ((result['status'], result['confidence']), result['reasons']) == (verdict, reasons)


@pytest.mark.no_cover
@pytest.mark.parametrize('command', [
    'ros2 ' * 12000,
    'unbuffer ' + 'ros2 ' * 12000,
    'ros2 run ' + '--prefix x ' * 5000,
    'ros2 run a ' + '--x ' * 16000,
    'ros2 topic pub /a B;' * 2500,
    'ros2 run a b;' * 2500,
])
def test_long_inputs_stay_within_the_time_budget(command):
    assert len(command) <= hook._ACTUATION_MAX_CHARS
    used = cpu_clock()
    analyze(command)
    hook._check_dangerous_commands(command)
    assert used() < 5.0
    if command.startswith('unbuffer'):
        # Each candidate is the rest of the command: the text runs out first.
        assert analyze(command)['reasons'] == [hook._TOO_MUCH_TEXT]


@pytest.mark.no_cover
def test_a_large_request_payload_is_not_parsed():
    payload = '"{parameters: [' + ', '.join(['{name: x}'] * 5600) + ']}"'
    command = _call('/ctl/set_parameters', 'rcl_interfaces/srv/SetParameters', payload)
    assert len(command) > 56 * 1024 > hook._PAYLOAD_MAX_CHARS
    used = cpu_clock()
    hook._check_dangerous_commands(command)
    result = analyze(command)
    assert used() < 5.0
    assert result['reasons'] == ['the request to /ctl/set_parameters is not read: '
                                 'it is longer than the analysis reads']


def test_launcher_and_help_through_the_adapter():
    for command in ('systemd-run --user ' + PUB, 'unbuffer ' + PUB, 'gdb --args ' + PUB,
                    'strace -f ' + PUB, 'xterm -e "' + PUB.replace("'", '') + '"',
                    'gnome-terminal -- ros2 run teleop_twist_keyboard teleop_twist_keyboard'):
        asked = json.loads(_adapter(command, 'ask').stdout)['hookSpecificOutput']
        assert asked['permissionDecision'] == 'ask', command
        advised = json.loads(_adapter(command).stdout)['hookSpecificOutput']
        assert 'Skipped: actuation: arguments of' in advised['additionalContext']
        assert json.loads(_adapter(command, 'off').stdout) == {}
    assert json.loads(_adapter('ros2 run --help teleop_twist_keyboard teleop_twist_keyboard',
                               'ask').stdout) == {}


def test_names_and_read_only_commands_are_silent_through_the_adapter():
    for command in ('rosdep install --from-paths src/ros2 --ignore-src -y',
                    'rsync -avz -e ssh ros2_ws/src/ "$ROBOT_USER@$ROBOT_IP:~/ros2_ws/src/"',
                    'gnome-terminal -- bash -c "ros2 launch my_bringup robot.launch.py; exec bash"',
                    'trap "rm -rf $TMP" EXIT; ros2 bag info bag',
                    'ros2 control switch_controllers --help'):
        for mode in (None, 'ask'):
            assert json.loads(_adapter(command, mode).stdout) == {}, (command, mode)


def test_most_notes_stay_within_the_adapter_limits():
    long_name = 'x' * 60
    parts = ['ros2 topic pub --bogus /a std_msgs/msg/String {}']
    parts += ['prog%d%s ros2 topic pub /cmd_vel %s {}' % (index, long_name, TWIST)
              for index in range(9)]
    parts += ['ros2 param load /n f%d%s.yaml' % (index, long_name) for index in range(5)]
    command = '; '.join(parts)
    result = analyze(command)
    assert hook._TOO_MANY in result['reasons'] and len(result['reasons']) > 12
    for mode in ('ask', 'advise'):
        output = json.loads(_adapter(command, mode).stdout)['hookSpecificOutput']
        for field in ('additionalContext', 'permissionDecisionReason'):
            assert len(output.get(field, '')) <= 4000
        context = output['additionalContext']
        assert context.count('Skipped: actuation:') == 12
        assert context.endswith('Additional findings omitted; run the validator manually.')
    report = json.loads(_validator('--command', command).stdout)
    assert report['checks_skipped'] == ['actuation: ' + reason for reason in result['reasons']]


def test_the_adapter_finishes_well_inside_the_pretooluse_timeout():
    start = time.monotonic()
    _adapter('unbuffer ' + 'ros2 ' * 12000, 'ask')
    _adapter('ros2 topic pub /a B;' * 2500, 'ask')
    assert time.monotonic() - start < 8.0


def test_gate_parameter_names_match_as_the_pattern_matches():
    parts = ['max', 'MAX', 'Min', 'mi', 'ma', 'x', 'vel', 'Acc', 'de', 'cel', 'speed', 'jerk',
             'effort', 'torque', 'cur', 'rent', '_', '.', '-', ' ', '/', '1', 'a', 'v', 'e', 'l',
             '\u017f', '\u0130', '\u00e9', 'limit', 'time', 'out', 'e_stop', 'safe', 'ty']
    rng = random.Random(2026)
    for _ in range(20000):
        name = ''.join(rng.choice(parts) for _ in range(rng.randint(0, 10)))
        assert hook._gate_parameter(name) == bool(hook._GATE_PARAMETER.search(name)), name


@pytest.mark.no_cover
@pytest.mark.parametrize('name,expected', [
    ('max' * 10000, NONE),
    ('max' * 10000 + 'vel', HIGH),
    ('max.' * 7500 + 'vel', HIGH),
    ('min_' * 7500, NONE),
])
def test_a_long_parameter_name_is_judged_within_the_time_budget(name, expected):
    command = 'ros2 param set /ctl ' + name + ' 1'
    used = cpu_clock()
    assert judged(command) == expected
    assert hook._check_dangerous_commands(command) == []
    assert used() < 2.0


@pytest.mark.no_cover
@pytest.mark.parametrize('word', ['-/ros2 ', '-cros2 '])
def test_options_named_ros2_are_read_in_linear_time(word):
    options = 'xterm ssh h unbuffer watch --zz ' + word * 8000
    used = cpu_clock()
    assert judged(options + 'ros2 topic list; ' + PUB) == HIGH
    assert judged(options + PUB) == UNREAD
    assert used() < 2.0
    result = _adapter('rm -rf / ; ' + options + 'ros2 topic list', 'ask')
    assert result.returncode == 2 and 'Refusing to remove root filesystem' in result.stderr


@pytest.mark.parametrize('mode', ['ask', 'off'])
def test_a_long_parameter_name_does_not_cost_the_refusal(mode):
    # Past the adapter's timeout the validator's verdict, refusal included,
    # would be lost.
    command = 'rm -rf --no-preserve-root /; ros2 param set /ctl ' + 'max' * 10000 + ' 1'
    result = _adapter(command, mode)
    assert result.returncode == 2 and 'Refusing to remove root filesystem' in result.stderr


# --- 1.13: parameter and lifecycle requests (A1-3) ----------------------------

SET_PARAMETERS = 'rcl_interfaces/srv/SetParameters'
CHANGE_STATE = 'lifecycle_msgs/srv/ChangeState'


@pytest.mark.parametrize('command,expected', [
    (_call('/controller/set_parameters', SET_PARAMETERS,
           '"{parameters: [{name: max_velocity, value: {type: 3, double_value: 0.5}}]}"'), HIGH),
    (_call('/safety/set_parameters_atomically', 'rcl_interfaces/srv/SetParametersAtomically',
           '"{parameters: [{name: safety_enabled}]}"'), HIGH),
    (_call('/$NS/set_parameters', SET_PARAMETERS, '"{parameters: [{name: max_velocity}]}"'), HIGH),
    ('ros2 service call --rat 1 /controller/set_parameters ' + SET_PARAMETERS
     + ' "{parameters: [{name: use_sim_time}, {name: max_velocity}]}"', HIGH),
    ('ros2 service call --rat 1 /left_motor/enable std_srvs/srv/SetBool', HIGH),
    ('ros2 topic pub --rat 10 /cmd_vel ' + TWIST, HIGH),
    ('ros2 param set --timeout 5 /ctl max_velocity 5.0', HIGH),
    ('ros2 param set /ctl --timeout 5 max_velocity 5.0', HIGH),
    ('ros2 param set --service-timeout 2 /ctl max_velocity 5.0', HIGH),
    ('ros2 param set --time 5 /ctl max_velocity 5.0', HIGH),
    ('ros2 param set /ctl use_sim_time true max_velocity 5.0', HIGH),
    ('ros2 param set --atomic /ctl use_sim_time true max_velocity 5.0', HIGH),
    (_call('/driver/change_state', CHANGE_STATE, '"{transition: {id: 3}}"'), LOW),
    (_call('/driver/change_state', CHANGE_STATE, '"{transition: {label: activate}}"'), LOW),
    (_call('/driver/change_state', CHANGE_STATE, '"{transition: {id: 4, label: activate}}"'), LOW),
    ('ros2 service call --ra 1 /driver/change_state ' + CHANGE_STATE + ' "{transition: {id: 3}}"',
     LOW),
    ('ros2 lifecycle set --timeout 5 /driver activate', LOW),
    ('ros2 lifecycle set /driver 3', LOW),
])
def test_parameter_and_lifecycle_requests_are_read(command, expected):
    assert judged(command) == expected, (command, analyze(command))


@pytest.mark.parametrize('command,reason', [
    ('ros2 service call --stdin /ctl/set_parameters ' + SET_PARAMETERS,
     'the request to /ctl/set_parameters is not read: it comes from standard input'),
    (_call('/ctl/set_parameters', SET_PARAMETERS, '"$P"'),
     'the request to /ctl/set_parameters is not read: it is not literal'),
    (_call('/ctl/set_parameters', SET_PARAMETERS, '"{parameters: ["'),
     'the request to /ctl/set_parameters is not read: it is not valid YAML'),
    (_call('/ctl/set_parameters', SET_PARAMETERS, '"{a: ' + 'x' * 4092 + '}"'),  # 4097 characters
     'the request to /ctl/set_parameters is not read: it is longer than the analysis reads'),
    (_call('/ctl/set_parameters', SET_PARAMETERS, '"{parameters: {name: max_velocity}}"'),
     'the request to /ctl/set_parameters is not read: it does not have the fields of the request'),
    (_call('/driver/change_state', CHANGE_STATE, '"[3]"'),
     'the request to /driver/change_state is not read: it does not have the fields of the request'),
    ('ros2 param load /controller limits.yaml', 'parameters loaded from limits.yaml are not read'),
    # --all-nodes is in no ros2cli release (0.18.21 to 0.43.0).
    ('ros2 param load --all-nodes limits.yaml', 'unrecognized option --all-nodes of ros2 param load'),
    ('ros2 param set --bogus 5 /ctl max_velocity 5', 'unrecognized option --bogus of ros2 param set'),
])
def test_unreadable_requests_are_reported(command, reason):
    result = analyze(command)
    assert (result['status'], result['issues']) == ('not_evaluated', []), result
    assert result['reasons'] == [reason]


def test_a_missing_yaml_module_is_reported(monkeypatch):
    monkeypatch.setitem(sys.modules, 'yaml', None)
    result = analyze(_call('/ctl/set_parameters', SET_PARAMETERS, '"{parameters: [{name: x}]}"'))
    assert result['reasons'] == ['the request to /ctl/set_parameters is not read: '
                                 'PyYAML is not available']


@pytest.mark.parametrize('command', [
    _call('/ctl/set_parameters', SET_PARAMETERS),
    _call('/ctl/set_parameters', SET_PARAMETERS, '"{parameters: [{name: use_sim_time}]}"'),
    _call('/ctl/get_parameters', 'rcl_interfaces/srv/GetParameters', '"{names: [max_velocity]}"'),
    _call('/ctl/list_parameters', 'rcl_interfaces/srv/ListParameters'),
    _call('/ctl/describe_parameters', 'rcl_interfaces/srv/DescribeParameters'),
    _call('/driver/change_state', CHANGE_STATE),
    _call('/driver/change_state', CHANGE_STATE, '"{transition: {id: 4}}"'),
    _call('/driver/change_state', CHANGE_STATE, '"{transition: {label: deactivate, id: 3}}"'),
    _call('/driver/get_state', 'lifecycle_msgs/srv/GetState'),
    _call('/driver/get_available_transitions', 'lifecycle_msgs/srv/GetAvailableTransitions'),
    'ros2 lifecycle set /driver 4',
    'ros2 lifecycle set /driver deactivate',
    'ros2 param set /camera exposure 10',
    'ros2 param set /ctl note max_velocity',
    'ros2 param set /ctl gain -5.0',
    'ros2 param dump /ctl',
    'ros2 param get /ctl max_velocity',
])
def test_requests_that_change_no_gate_stay_clean(command):
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('none', []), (command, result)


def test_request_controls_keep_their_existing_results():
    assert analyze(_call('/$NS/change_state', CHANGE_STATE, '"{transition: {id: 3}}"'))[
        'reasons'] == ['ros2 service call target is not literal']
    assert judged('ros2 param set /ctl max_velocity 5 --bogus') == HIGH
    assert judged('ros2 topic pub -r10 /cmd_vel ' + TWIST) == HIGH
    assert judged('ros2 topic pub --rate 1 /cmd_vel ' + TWIST) == HIGH


def test_an_unknown_option_is_noted_beside_the_finding():
    noted = analyze('ros2 param set /ctl max_velocity 5 --bogus')
    assert (noted['status'], noted['confidence']) == HIGH
    assert noted['reasons'] == ['unrecognized option --bogus of ros2 param set']
    message = analyze(_call('/ctl/set_parameters', SET_PARAMETERS,
                            '"{parameters: [{name: max_velocity}]}"'))['issues'][0]['message']
    assert '`ros2 service call` SetParameters of max_velocity on /ctl/set_parameters' in message


def test_requests_through_the_adapter():
    high = _call('/ctl/set_parameters', SET_PARAMETERS, '"{parameters: [{name: max_velocity}]}"')
    assert json.loads(_adapter(high, 'ask').stdout)['hookSpecificOutput'][
        'permissionDecision'] == 'ask'
    advised = json.loads(_adapter(high).stdout)['hookSpecificOutput']
    assert 'permissionDecision' not in advised and 'Actuation command' in advised['additionalContext']
    assert json.loads(_adapter(high, 'off').stdout) == {}
    low = _call('/driver/change_state', CHANGE_STATE, '"{transition: {id: 3}}"')
    output = json.loads(_adapter(low, 'ask').stdout)['hookSpecificOutput']
    assert 'permissionDecision' not in output and 'Possible actuation' in output['additionalContext']


# --- 1.13: types that say what the call does, behind any service name ---------
# A service can be remapped to any name, so an explicit type of this kind is
# judged before a name that reports nothing.

SET_ATOMICALLY = 'rcl_interfaces/srv/SetParametersAtomically'
GATE = '"{parameters: [{name: safety_limit, value: {type: 3, double_value: 9.0}}]}"'
SIM_TIME = '"{parameters: [{name: use_sim_time}]}"'
ACTIVATE = '"{transition: {id: 3}}"'
DEACTIVATE = '"{transition: {id: 4}}"'
SWITCH_CONTROLLER = 'controller_manager_msgs/srv/SwitchController'
CONTROLLER_TYPES = ('SwitchController', 'LoadController', 'UnloadController', 'ConfigureController',
                    'CleanupController', 'SetHardwareComponentState')
RELOAD = 'controller_manager_msgs/srv/ReloadControllerLibraries'
FORCED = "'{force_kill: true}'"


@pytest.mark.parametrize('command,expected,reasons', [
    (_call('/test/get_config', SET_PARAMETERS, GATE), HIGH, []),
    (_call('/test/get_limits', SET_ATOMICALLY, GATE), HIGH, []),
    (_call('/list', 'rcl_interfaces/SetParameters', GATE), HIGH, []),
    (_call('/robot/get_power', 'SetParameters', GATE), HIGH, []),
    (_call('/driver/get_state', CHANGE_STATE, ACTIVATE), LOW, []),
    (_call('/driver/is_active', CHANGE_STATE, '"{transition: {label: activate}}"'), LOW, []),
    (_call('/driver/get_state', 'ChangeState', ACTIVATE), LOW, []),
    (_call('/test/get_config', SET_PARAMETERS, '"$P"'), UNREAD,
     ['the request to /test/get_config is not read: it is not literal']),
    ('ros2 service call --stdin /test/get_config ' + SET_PARAMETERS, UNREAD,
     ['the request to /test/get_config is not read: it comes from standard input']),
    (_call('/test/get_config', SET_PARAMETERS, '"[3]"'), UNREAD,
     ['the request to /test/get_config is not read: it does not have the fields of the request']),
    (_call('/test/get_config', SET_PARAMETERS, '"{parameters: ["'), UNREAD,
     ['the request to /test/get_config is not read: it is not valid YAML']),
    (_call('/driver/get_state', CHANGE_STATE, '"$P"'), UNREAD,
     ['the request to /driver/get_state is not read: it is not literal']),
    ('docker exec nav ' + _call('/test/get_config', SET_PARAMETERS, GATE), HIGH, []),
    ('unbuffer ' + _call('/test/get_config', SET_PARAMETERS, GATE), UNREAD,
     ['arguments of `unbuffer` are not interpreted, and they include a ros2 command that can move hardware']),
])
def test_an_explicit_request_type_is_judged_behind_a_query_name(command, expected, reasons):
    result = analyze(command)
    assert (result['status'], result['confidence']) == expected, (command, result)
    assert result['reasons'] == reasons


@pytest.mark.parametrize('verb', sorted(hook._QUERY))
def test_a_query_verb_in_the_name_never_changes_the_verdict_of_a_request(verb):
    for type_name in (SET_PARAMETERS, SET_ATOMICALLY, CHANGE_STATE):
        for payload in ('', GATE, SIM_TIME, '"$P"', '"[3]"', ACTIVATE, DEACTIVATE):
            command = _call('/x/' + verb + '_config', type_name, payload)
            assert judged(command) == judged(_call('/x/config', type_name, payload)), command


def test_a_request_adds_to_a_name_that_cannot_be_judged():
    high = analyze(_call('/enable', SET_PARAMETERS, GATE))
    assert (high['status'], high['confidence'], high['reasons']) == (*HIGH, []), high
    low = analyze(_call('/enable', CHANGE_STATE, ACTIVATE))
    assert (low['status'], low['confidence']) == LOW, low
    # The note on the name stays: without it `ask` would no longer ask.
    assert low['reasons'] == ['whether `ros2 service call /enable` ' + SERVICE_UNREAD]
    assert adapter.needs_confirmation({'actuation': low})


@pytest.mark.parametrize('command,expected', [
    (_call('/test/set_parameters', SET_PARAMETERS, GATE), HIGH),
    (_call('/enable', SET_PARAMETERS), UNREAD),
    (_call('/enable', SET_PARAMETERS, SIM_TIME), UNREAD),
    (_call('/enable', SET_PARAMETERS, '"$P"'), UNREAD),
    (_call('/dashboard_client/power_on', CHANGE_STATE, DEACTIVATE), UNREAD),
    (_call('/robot/enable', SET_PARAMETERS, SIM_TIME), HIGH),
    (_call('/robot/enable', CHANGE_STATE, DEACTIVATE), HIGH),
    (_call('/motor/get_config', SET_PARAMETERS, SIM_TIME), HIGH),
    (_call('/robot/power_state', CHANGE_STATE, ACTIVATE), LOW),
    (_call('/robot/power_state', CHANGE_STATE, DEACTIVATE), NONE),
    (_call('/robot/start_mission', CHANGE_STATE, DEACTIVATE), NONE),
    (_call('/$NS/get_config', SET_PARAMETERS, SIM_TIME), UNREAD),
    (_call('/$NS/get_state', CHANGE_STATE, ACTIVATE), UNREAD),
])
def test_a_request_never_clears_or_lowers_the_verdict_of_a_name(command, expected):
    assert judged(command) == expected, (command, analyze(command))


@pytest.mark.parametrize('command', [
    _call('/test/get_config', 'rcl_interfaces/srv/GetParameters', '"{names: [safety_limit]}"'),
    _call('/motor_driver/get_config', 'rcl_interfaces/srv/GetParameters'),
    _call('/driver/get_state', 'lifecycle_msgs/srv/GetState'),
    _call('/test/get_config', 'controller_manager_msgs/srv/ListControllers'),
    _call('/test/get_config', 'controller_manager_msgs/srv/ListHardwareComponents'),
    _call('/test/get_config', SET_PARAMETERS),
    _call('/test/get_config', SET_PARAMETERS, SIM_TIME),
    _call('/driver/get_state', CHANGE_STATE, DEACTIVATE),
    _call('/robot/get_power'),
    # A type of the same name in another package says nothing.
    _call('/test/get_config', 'my_msgs/srv/SetParameters', GATE),
    _call('/test/get_config', 'my_msgs/srv/SwitchController'),
    _call('/test/get_config', 'my_msgs/srv/CleanupController'),
    _call('/cm/cleanup_controller', 'my_msgs/srv/CleanupController'),
    _call('/cm/get_state', 'my_msgs/srv/ReloadControllerLibraries', FORCED),
    _call('/cm/reload_controller_libraries', 'my_msgs/srv/ReloadControllerLibraries', FORCED),
    _call('/cm/get_state', RELOAD, FORCED) + ' --help',
    _call('/driver/get_state', 'my_msgs/srv/ChangeState', ACTIVATE),
    _call('/test/get_config', SET_PARAMETERS, GATE) + ' --help',
    _call('/test/get_config', SWITCH_CONTROLLER) + ' --help',
])
def test_read_only_types_and_harmless_requests_behind_a_query_name_stay_clean(command):
    result = analyze(command)
    assert (result['status'], result['reasons']) == ('none', []), (command, result)


@pytest.mark.parametrize('type_name', CONTROLLER_TYPES)
def test_a_controller_manager_type_is_high_whatever_the_service_is_called(type_name):
    for package in ('controller_manager_msgs/srv/', 'controller_manager_msgs/', ''):
        for name in ('/test/get_config', '/cm/swap', '/cm/status', '/enable', '/$NS/swap', '"$SERVICE"'):
            result = analyze(_call(name, package + type_name, '"$REQUEST"'))
            assert (result['status'], result['confidence'], result['reasons']) == (*HIGH, []), (
                name, package, result)
            assert '`ros2 service call` ' + type_name + ' on ' in result['issues'][0]['message']


def test_the_controller_names_and_types_that_are_not_literal_keep_their_results():
    named = analyze(_call('/controller_manager/switch_controller', SWITCH_CONTROLLER))
    assert (named['status'], named['confidence']) == HIGH
    assert '`ros2 service call` to /controller_manager/switch_controller' in named['issues'][0]['message']
    assert judged(_call('/controller_manager/switch_controller', '$TYPE')) == HIGH
    assert analyze(_call('/cm/swap', 'controller_manager_msgs/srv/$TYPE'))['reasons'] == [
        'ros2 service call target is not literal']


@pytest.mark.parametrize('type_name,payload', [
    (SET_PARAMETERS, GATE), (SET_ATOMICALLY, GATE), (CHANGE_STATE, ACTIVATE), (SWITCH_CONTROLLER, ''),
    (RELOAD, FORCED)])
def test_turtlesim_names_are_an_exemption_from_every_service_type(type_name, payload):
    # A documented exemption by name (/turtle1/...), not a judgement that the
    # call is harmless. The node itself (/turtlesim) is outside it.
    for name in ('/turtle1/get_config', '/turtle1/set_parameters', '/turtle2/controller_server/get_state'):
        assert judged(_call(name, type_name, payload)) == NONE, name
    assert judged(_call('/turtlesim/set_parameters', SET_PARAMETERS, GATE)) == HIGH


# --- 1.13: a reload of the controller libraries --------------------------------
# With force_kill it stops every active controller and unloads all of them;
# without it the controller manager refuses while a controller is active.

WRONG_FIELDS = 'it does not have the fields of the request'


@pytest.mark.parametrize('payload,expected,why', [
    (FORCED, HIGH, None),
    ("'{force_kill: yes}'", HIGH, None),  # a bool of YAML 1.1
    ("'force_kill: true'", HIGH, None),
    # Only a bool is one. 1 == True and 0 == False in Python, and ros2cli hands
    # bool() what it is given, so the text "false" would force the reload.
    ("'{force_kill: 1}'", UNREAD, WRONG_FIELDS),
    ("'{force_kill: \"true\"}'", UNREAD, WRONG_FIELDS),
    ("'{force_kill: \"false\"}'", UNREAD, WRONG_FIELDS),
    ("'{force_kill: 0}'", UNREAD, WRONG_FIELDS),
    ("'{force_kill: null}'", UNREAD, WRONG_FIELDS),
    ("'{force_kill: [true]}'", UNREAD, WRONG_FIELDS),
    ("'[true]'", UNREAD, WRONG_FIELDS),
    ('"$REQUEST"', UNREAD, 'it is not literal'),
    ('"{force_kill: $FORCE}"', UNREAD, 'it is not literal'),
    ("'{force_kill: ['", UNREAD, 'it is not valid YAML'),
    ('--stdin', UNREAD, 'it comes from standard input'),
    ("'{force_kill: false}'", NONE, None),
    ("'{}'", NONE, None),
    ('', NONE, None),
])
def test_a_reload_is_judged_by_its_request_whatever_the_service_is_called(payload, expected, why):
    for type_name in (RELOAD, 'controller_manager_msgs/ReloadControllerLibraries', 'ReloadControllerLibraries'):
        for name in ('/cm/reload_controller_libraries', '/cm/get_state', '/cm/swap'):
            result = analyze(_call(name, type_name, payload))
            assert (result['status'], result['confidence']) == expected, (name, type_name, result)
            assert result['reasons'] == (['the request to ' + name + ' is not read: ' + why] if why else [])
            if expected == HIGH:
                assert 'ReloadControllerLibraries with force_kill on ' + name in result['issues'][0]['message']


# RATE='1 --stdin' becomes two words when it is not quoted.
@pytest.mark.parametrize('option', ['-r $RATE', '-r "$RATE"', '--rate $RATE', '--qos-depth $DEPTH', '--timeout "$T"'])
def test_an_option_value_known_at_run_time_leaves_a_reload_unread(option):
    why = 'the request to /cm/get_state is not read: an argument is not literal'
    for payload in ('', "'{force_kill: false}'"):
        for command in (_call('/cm/get_state', RELOAD, payload) + ' ' + option,
                        'ros2 service call ' + option + ' /cm/get_state ' + RELOAD + ' ' + payload):
            result = analyze(command)
            assert (result['status'], result['reasons']) == ('not_evaluated', [why]), (command, result)
    assert judged(_call('/cm/get_state', RELOAD, FORCED) + ' ' + option) == HIGH
    assert judged(_call('/cm/get_state', 'ReloadControllerLibraries') + ' ' + option) == UNREAD
    # The verdict of the other calls is as it was.
    for command in (_call('/cm/get_state', RELOAD) + ' -r 3',
                    _call('/cm/get_state', 'controller_manager_msgs/srv/ListControllers') + ' ' + option,
                    _call('/cm/get_state', 'Trigger') + ' ' + option,
                    _call('/cm/get_state', 'my_msgs/srv/ReloadControllerLibraries') + ' ' + option,
                    _call('/driver/get_config', 'std_srvs/srv/Trigger') + ' ' + option):
        assert judged(command) == NONE, command


@pytest.mark.parametrize('arguments', [
    '-r $RATE -r 3', '-r 3 -r $RATE', '-r$RATE', '--rate=$RATE', "'{force_kill: false}' --rate=$RATE",
    "'{force_kill: false}' -r$RATE", "'{}' $MORE"])
def test_a_reload_is_unread_wherever_the_word_known_at_run_time_stands(arguments):
    assert judged(_call('/cm/get_state', RELOAD, arguments)) == UNREAD, arguments


@pytest.mark.parametrize('payload,why', [('--stdin', 'it comes from standard input'),
                                         ("'{force_kill: 1}'", WRONG_FIELDS)])
def test_an_unread_reload_is_noted_once_whatever_its_name_says(payload, why):
    for name in ('/cm/start_reload', '/enable_reload', '/cm/reload'):
        assert analyze(_call(name, RELOAD, payload))['reasons'] == [
            'the request to ' + name + ' is not read: ' + why], name


@pytest.mark.parametrize('verb', sorted(hook._QUERY))
def test_a_query_verb_in_the_name_never_changes_the_verdict_of_a_reload(verb):
    for payload in ('', FORCED, "'{force_kill: false}'", "'{force_kill: 1}'", '"$P"', '--stdin'):
        command = _call('/x/' + verb + '_state', RELOAD, payload)
        assert judged(command) == judged(_call('/x/config', RELOAD, payload)), command


@pytest.mark.parametrize('payload', ['', "'{force_kill: false}'"])
def test_a_reload_that_is_not_forced_keeps_the_verdict_of_the_name(payload):
    for name, expected in (('/cm/start_reload', UNREAD), ('/enable', UNREAD), ('/$NS/reload', UNREAD),
                           ('"$SERVICE"', UNREAD), ('/robot/enable', HIGH), ('/cm/get_state', NONE)):
        command = _call(name, RELOAD, payload)
        assert judged(command) == expected, (command, analyze(command))
        assert judged(_call(name, RELOAD, FORCED)) == HIGH, name


RELOAD_VERB = 'ros2 control reload_controller_libraries'
RELOAD_UNREAD = ['whether `' + RELOAD_VERB + '` forces the reload cannot be told: an argument is not literal']


@pytest.mark.parametrize('arguments,expected,reasons', [
    ('--force-kill', HIGH, []),
    ('--force', HIGH, []),  # a unique prefix
    ('-c /cm --force-kill', HIGH, []),
    ('-s --spin-time 3 --force-kill --include-hidden-nodes', HIGH, []),
    ('', NONE, []),
    ('-c /cm', NONE, []),
    ('--controller-manager=/cm --spin-time 3', NONE, []),
    ('--help', NONE, []),
    ('--force-kill --help', NONE, []),
    ('--force-kill -sh', NONE, []),
    # An unquoted expansion may become several words (CM='cm --force-kill'),
    # and nothing here tells a quoted one from it.
    ('$OPTIONS', UNREAD, RELOAD_UNREAD),
    ('"$OPTIONS"', UNREAD, RELOAD_UNREAD),
    ('--controller-manager=$CM', UNREAD, RELOAD_UNREAD),
    ('--controller-manager="$CM"', UNREAD, RELOAD_UNREAD),
    ('--controller-manager $CM', UNREAD, RELOAD_UNREAD),
    ('-c $CM', UNREAD, RELOAD_UNREAD),
    ('-c "$CM"', UNREAD, RELOAD_UNREAD),
    ('-c$CM', UNREAD, RELOAD_UNREAD),
    ('-c /$NS/cm', UNREAD, RELOAD_UNREAD),
    ('-c $(cat cm.txt)', UNREAD, RELOAD_UNREAD),
    ('--spin-time $T', UNREAD, RELOAD_UNREAD),
    ('--spin-time=${T}', UNREAD, RELOAD_UNREAD),
    # It may even hold --force-kill --ros-args, which takes the --help.
    ('-c $CM --help', UNREAD, RELOAD_UNREAD),
    ('$OPTIONS --help', UNREAD, RELOAD_UNREAD),
    ('--force-kill -c $CM --help', UNREAD, RELOAD_UNREAD),
    # argparse prints help as soon as it reads a --help before such a word.
    ('--help "$X"', NONE, []),
    ('-h $X', NONE, []),
    ('--help -c $CM', NONE, []),
    ('-sh --controller-manager=$CM', NONE, []),
    ('--force-kill --help $X', NONE, []),
    ('-c --help $X', UNREAD, RELOAD_UNREAD),  # the value of -c, not an option
    # What is literal is judged first.
    ('-c $CM --force-kill', HIGH, []),
    ('--force-kill -c "$CM"', HIGH, []),
    # --ros-args takes every word after it (Jazzy on); with `=` it takes one.
    ('--force-kill --ros-args --log-level warn --help', HIGH, []),
    ('--force-kill --ros --help', HIGH, []),
    ('--ros-args --log-level warn --force-kill', NONE, []),
    ('--ros-args --log-level $LEVEL', NONE, []),
    ('-c $CM --ros-args --log-level warn', UNREAD, RELOAD_UNREAD),
    ('--ros-args=x --force-kill', HIGH, []),
    ('--ros-args=$X', UNREAD, RELOAD_UNREAD),
    ('--ros-args --help', NONE, []),
    # After `--` it is an argument, which argparse refuses.
    ('-- --ros-args "$X"', UNREAD, RELOAD_UNREAD),
])
def test_a_reload_command_is_read_as_its_parser_reads_it(arguments, expected, reasons):
    result = analyze(RELOAD_VERB + ' ' + arguments)
    assert (result['status'], result['confidence'], result['reasons']) == (*expected, reasons), result


class _RosArguments(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, 'argv', [option_string] + values)


@pytest.mark.parametrize('command', [
    "bash -euo pipefail <<EOF\necho 'x: $(" + PUB.replace("'", '') + ")'\nEOF",
    "zsh -c -O \"it's\" '" + PUB.replace("'", '') + "'",
    # What the first string queues does not use up the budget of the second.
    ("bash -euo pipefail -c '" + 'unbuffer ros2 topic list; ' * 9 + "'; "
     "bash -c \"env -S '" + PUB.replace("'", '') + "'\""),
])
def test_reading_the_options_exactly_only_adds_findings(command):
    assert analyze(command)['status'] == 'detected'


def test_an_unknown_launcher_of_a_shell_with_bundled_options_is_unread():
    for shell in ('bash', 'bash -euo pipefail', 'zsh -opipefail'):
        assert judged('unbuffer ' + shell + ' <<EOF\n' + PUB + '\nEOF') == UNREAD, shell
        assert judged('unbuffer ' + shell + ' <<EOF\nros2 topic list\nEOF') == NONE, shell


def _upstream_parser(name, ros_arguments):
    """The parser of the verb: reload_controller_libraries.py or load_controller.py,
    and api add_controller_mgr_parsers.

    ros2_control 2.54.4 (Humble) has no --ros-args; 4.50.0, 5.21.0 and 6.14.0 have it.
    """
    root = argparse.ArgumentParser(prog='ros2')
    control = root.add_subparsers(dest='_command').add_parser('control')
    verb = control.add_subparsers(dest='_verb').add_parser(name)
    verb.add_argument('--spin-time', type=float, default=0.5)
    verb.add_argument('-s', '--use-sim-time', action='store_true')
    if name == 'load_controller':
        verb.add_argument('controller_name')
        if ros_arguments:
            verb.add_argument('param_file', nargs=argparse.OPTIONAL, default=None)
        verb.add_argument('--set-state', default=None,
                          choices=(['configured'] if not ros_arguments else []) + ['inactive', 'active'])
    else:
        verb.add_argument('--force-kill', action='store_true')
    verb.add_argument('-c', '--controller-manager', default='/controller_manager', required=False)
    verb.add_argument('--include-hidden-nodes', action='store_true')
    if ros_arguments:
        verb.add_argument('--ros-args', nargs=argparse.REMAINDER, action=_RosArguments)
    return root


def _upstream_outcome(parser, *words):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            arguments = parser.parse_args(['control', *words])
        except SystemExit as exc:
            return 'refused' if exc.code else 'help'
    if words[0] == 'load_controller':
        return 'activated' if arguments.set_state == 'active' else 'not activated'
    return 'forced' if arguments.force_kill else 'not forced'


@pytest.fixture
def no_time_limit(monkeypatch):
    # Thousands of commands in one test: a busy machine would use up the time
    # of one process, and the rest would be reported as not evaluated.
    monkeypatch.setattr(hook, '_ACTUATION_SECONDS', float('inf'))


def test_a_reload_command_agrees_with_the_upstream_parsers(no_time_limit):
    parsers = [_upstream_parser('reload_controller_libraries', ros_arguments) for ros_arguments in (False, True)]
    seen = {outcome: 0 for outcome in ('forced', 'not forced', 'help', 'refused')}
    words = ('--force-kill', '--force', '--help', '-sh', '-s', '-c', '/cm', '--controller-manager=/cm',
             '--ros-args', '--ros', '--ros-args=x', 'warn', '--')
    for count in range(4):
        for chosen in itertools.product(words, repeat=count):
            outcomes = [_upstream_outcome(parser, 'reload_controller_libraries', *chosen) for parser in parsers]
            for outcome in outcomes:
                seen[outcome] += 1
            verdict = judged(' '.join((RELOAD_VERB, *chosen)))
            if 'forced' in outcomes:
                assert verdict == HIGH, (chosen, outcomes)
            elif set(outcomes) != {'refused'}:
                assert verdict == NONE, (chosen, outcomes)
    assert all(seen.values()), seen


def test_an_activation_agrees_with_the_upstream_parsers(no_time_limit):
    parsers = [_upstream_parser('load_controller', ros_arguments) for ros_arguments in (False, True)]
    seen = {outcome: 0 for outcome in ('activated', 'not activated', 'help', 'refused')}
    words = ('--help', '-sh', '-s', '-c', '/cm', '--set-state=inactive', '--ros-args', '--ros', '--ros-args=x',
             'warn', '--')
    for base in (('jtc', '--set-state', 'active'), ('--set=active', 'jtc')):
        for count in range(4):
            for chosen in itertools.product(words, repeat=count):
                for line in ((*base, *chosen), (*chosen, *base)):
                    outcomes = [_upstream_outcome(parser, 'load_controller', *line) for parser in parsers]
                    for outcome in outcomes:
                        seen[outcome] += 1
                    verdict = judged(' '.join(('ros2 control load_controller', *line)))
                    if 'activated' in outcomes:
                        assert verdict == HIGH, (line, outcomes)
                    elif set(outcomes) == {'help'}:
                        assert verdict == NONE, (line, outcomes)
    assert all(seen.values()), seen


@pytest.mark.parametrize('command,text', [
    (_call('/test/get_config', SET_PARAMETERS, GATE), 'SetParameters of safety_limit on /test/get_config'),
    (_call('/test/get_limits', SET_ATOMICALLY, GATE),
     'SetParametersAtomically of safety_limit on /test/get_limits'),
    ('ros2 service call --stdin /test/get_config ' + SET_PARAMETERS,
     'Skipped: actuation: the request to /test/get_config is not read'),
    (_call('/driver/get_state', CHANGE_STATE, '"$P"'),
     'Skipped: actuation: the request to /driver/get_state is not read'),
    (_call('/test/get_config', SWITCH_CONTROLLER, '"{activate_controllers: [jtc]}"'),
     'SwitchController on /test/get_config'),
    (_call('/cm/get_hw', 'controller_manager_msgs/srv/SetHardwareComponentState'),
     'SetHardwareComponentState on /cm/get_hw'),
    (_call('/cm/get_state', RELOAD, FORCED), 'ReloadControllerLibraries with force_kill on /cm/get_state'),
    (_call('/cm/get_state', RELOAD, '"$REQUEST"'),
     'Skipped: actuation: the request to /cm/get_state is not read'),
    (_call('/cm/get_state', RELOAD, "'{force_kill: \"false\"}'"),
     'Skipped: actuation: the request to /cm/get_state is not read'),
    (_call('/cm/get_state', 'controller_manager_msgs/srv/CleanupController', "'{name: jtc}'"),
     'CleanupController on /cm/get_state'),
    (RELOAD_VERB + ' --force-kill', '`' + RELOAD_VERB + ' --force-kill`'),
    (RELOAD_VERB + ' --force-kill --ros-args --log-level warn --help', '`' + RELOAD_VERB + ' --force-kill`'),
    (RELOAD_VERB + ' --controller-manager=$CM', 'Skipped: actuation: whether `' + RELOAD_VERB),
    (RELOAD_VERB + ' -c $CM', 'Skipped: actuation: whether `' + RELOAD_VERB),
    (_call('/cm/get_state', RELOAD) + ' -r $RATE',
     'Skipped: actuation: the request to /cm/get_state is not read: an argument is not literal'),
    ("bash -euo pipefail -c '" + RELOAD_VERB + " --force-kill'", '`' + RELOAD_VERB + ' --force-kill`'),
    ('ros2 control load_controller jtc --set-state active --ros-args --log-level warn --help',
     '`ros2 control load_controller --set-state active`'),
    ('docker exec robot ' + RELOAD_VERB + ' --force-kill', '`' + RELOAD_VERB + ' --force-kill`'),
    ('ros2 control cleanup_controller jtc', '`ros2 control cleanup_controller`'),
    ('ros2 control unload_controller jtc', '`ros2 control unload_controller`'),
])
def test_a_change_behind_a_query_name_asks_through_the_adapter(command, text):
    output = json.loads(_adapter(command, 'ask').stdout).get('hookSpecificOutput', {})
    assert output.get('permissionDecision') == 'ask', output
    assert text in output['permissionDecisionReason']
    advice = json.loads(_adapter(command).stdout).get('hookSpecificOutput', {})
    assert 'permissionDecision' not in advice and text in advice['additionalContext']
    assert json.loads(_adapter(command, 'off').stdout) == {}


def test_an_activation_behind_a_query_name_is_advised_through_the_adapter():
    command = _call('/driver/get_state', CHANGE_STATE, ACTIVATE)
    output = json.loads(_adapter(command, 'ask').stdout).get('hookSpecificOutput', {})
    assert 'Possible actuation' in output.get('additionalContext', ''), output
    assert 'permissionDecision' not in output


@pytest.mark.parametrize('command,asks', [
    (_call('/test/set_parameters', SET_PARAMETERS, GATE), True),
    (_call('/enable', CHANGE_STATE, ACTIVATE), True),
    (_call('/controller_manager/switch_controller', SWITCH_CONTROLLER), True),
    (_call('/test/get_config', 'rcl_interfaces/srv/GetParameters', '"{names: [safety_limit]}"'), False),
    (_call('/driver/get_state', 'lifecycle_msgs/srv/GetState'), False),
    (_call('/test/get_config', 'controller_manager_msgs/srv/ListControllers'), False),
    (_call('/cm/get_state', RELOAD, "'{force_kill: false}'"), False),
    (_call('/cm/get_state', 'my_msgs/srv/ReloadControllerLibraries', FORCED), False),
    (RELOAD_VERB, False),
    (RELOAD_VERB + ' --force-kill --help', False),
    (RELOAD_VERB + ' --help "$X"', False),
    (RELOAD_VERB + ' --ros-args --log-level warn --force-kill', False),
    ('ros2 control list_controllers', False),
    ('ros2 control cleanup_controller --help', False),
    ('ros2 control unload_controller -sh', False),
    ('ros2 control load_controller jtc --set-state active --help', False),
    ('ros2 control load_controller jtc', False),
])
def test_calls_that_asked_or_stayed_silent_still_do_through_the_adapter(command, asks):
    answer = json.loads(_adapter(command, 'ask').stdout)
    if asks:
        assert answer['hookSpecificOutput']['permissionDecision'] == 'ask'
    else:
        assert answer == {}


@pytest.mark.parametrize('command', [
    _call('/test/get_config', SET_PARAMETERS, GATE), _call('/test/get_config', SWITCH_CONTROLLER),
    _call('/cm/get_state', RELOAD, FORCED), RELOAD_VERB + ' --force-kill'])
def test_a_change_behind_a_query_name_reaches_the_report(command):
    report = json.loads(_validator('--command', command).stdout)
    assert report['actuation'] == {'status': 'detected', 'confidence': 'high', 'reasons': []}
    assert [issue['category'] for issue in report['issues']] == ['actuation']
    assert (report['status'], report['version']) == ('pass', '1.10.0')


def _merging(parameters, depth=7):
    """A request (450 characters for 7 levels) in which each level merges the one before it 10 times.

    PyYAML before 6.0.4 makes 3 * 10**depth pairs of it.
    """
    levels = ''.join(', a%d: &a%d {<<: [%s]}' % (level, level, ','.join(['*a%d' % (level - 1)] * 10))
                     for level in range(1, depth + 1))
    return '"{a0: &a0 {k0: 1, k1: 1, k2: 1}' + levels + ', parameters: [' + parameters + ']}"'


@pytest.mark.parametrize('name,type_name', [
    ('/x/config', SET_PARAMETERS), ('/x/get_config', SET_PARAMETERS), ('/enable', SET_PARAMETERS),
    ('/driver/get_state', CHANGE_STATE)])
def test_nested_merges_in_a_request_do_not_lose_the_refusal_beside_it(name, type_name):
    result = _adapter(_call(name, type_name, _merging('')) + '; rm -rf /')
    assert result.returncode == 2, result.stdout
    assert 'Refusing to remove root filesystem' in result.stderr


@pytest.mark.parametrize('command,text', [
    (_call('/x/config', SET_PARAMETERS, _merging('{name: safety_limit}')),
     'SetParameters of safety_limit on /x/config'),
    (_call('/x/get_config', SET_PARAMETERS, _merging('{name: safety_limit}')),
     'SetParameters of safety_limit on /x/get_config'),
    (_call('/x/config', SET_PARAMETERS, _merging('')) + '; ' + PUB, '/cmd_vel'),
    (_call('/x/get_config', SET_PARAMETERS, _merging('')) + '; ' + PUB, '/cmd_vel'),
], ids=['request', 'request behind a query name', 'command after it', 'command after a query name'])
def test_nested_merges_in_a_request_do_not_lose_the_question(command, text):
    output = json.loads(_adapter(command, 'ask').stdout).get('hookSpecificOutput', {})
    assert output.get('permissionDecision') == 'ask', output
    assert text in output['permissionDecisionReason']


def test_nested_merges_do_not_multiply_with_an_older_pyyaml(monkeypatch):
    sizes = []

    def flatten_mapping(self, node):
        """As in PyYAML up to 6.0.3, for requests without an error."""
        merged = []
        for pair in list(node.value):
            if pair[0].tag == 'tag:yaml.org,2002:merge':
                node.value.remove(pair)
                sources = pair[1].value if isinstance(pair[1], yaml.SequenceNode) else [pair[1]]
                for source in sources:
                    self.flatten_mapping(source)
                for source in reversed(sources):
                    merged.extend(source.value)
        node.value = merged + node.value
        sizes.append(len(node.value))

    monkeypatch.setattr(yaml.constructor.SafeConstructor, 'flatten_mapping', flatten_mapping)
    monkeypatch.setattr(yaml, '__version__', '6.0.3')
    assert judged(_call('/x/config', SET_PARAMETERS, _merging('{name: safety_limit}', depth=4))) == HIGH
    assert max(sizes) == 30  # one level: 10 times the 3 pairs of the anchor
    # The first mapping of a merge list wins there, also when it is named again.
    again = '"{x: &x {name: safety_limit}, y: &y {name: gain}, parameters: [{<<: [*x, *y, *x]}]}"'
    assert judged(_call('/x/config', SET_PARAMETERS, again)) == HIGH


# An anchor that merges itself, and a mapping that merges it again. PyYAML 6.0.4 reads safety_limit for the parameter.
OWN_MERGE = '{x: &x {<<: [*x, {name: safety_limit, <<: *x}], name: gain}, parameters: [{<<: *x}]}'


def test_an_anchor_merged_into_itself_is_read_as_pyyaml_6_0_4_reads_it(monkeypatch):
    sizes = []

    def flatten_mapping(self, node):
        """As in PyYAML 6.0.4, for requests without an error: a merge takes the first copy of each pair."""
        merged, index = {}, 0
        while index < len(node.value):
            if node.value[index][0].tag != 'tag:yaml.org,2002:merge':
                index += 1
                continue
            sources = node.value.pop(index)[1]
            for source in sources.value if isinstance(sources, yaml.SequenceNode) else [sources]:
                self.flatten_mapping(source)
                for pair in source.value:
                    merged.setdefault(id(pair[0].value), pair)
        node.value = list(merged.values()) + node.value
        sizes.append(len(node.value))

    monkeypatch.setattr(yaml.constructor.SafeConstructor, 'flatten_mapping', flatten_mapping)
    monkeypatch.setattr(yaml, '__version__', '6.0.4')
    assert yaml.safe_load(OWN_MERGE)['parameters'] == [{'name': 'safety_limit'}]
    assert judged(_call('/x/config', SET_PARAMETERS, '"' + OWN_MERGE + '"')) == HIGH
    # Without a limit on the copies each of these merges would add the 50 pairs once more.
    many = '"{x: &x {' + '<<: *x, ' * 100 + ','.join('k%d' % number for number in range(50)) + '}, '
    assert judged(_call('/x/config', SET_PARAMETERS, many + 'parameters: [{name: safety_limit}]}"')) == HIGH
    assert max(sizes) <= 150


@pytest.mark.parametrize('request_text', [
    '{parameters: [{<<: {name: safety_limit}}]}',
    '{x: &x {name: safety_limit}, y: &y {name: gain}, parameters: [{<<: [*x, *y, *x]}]}',
    '{x: &x {name: gain}, parameters: [{<<: [*x, *x], name: safety_limit}]}',
    '{x: &x {<<: *x, <<: *x, name: safety_limit}, parameters: [*x]}',
    '{x: &x {name: gain}, y: &y {<<: [*x, *y], name: safety_limit}, parameters: [{<<: *y}]}',
    OWN_MERGE,
    '{x: &x {' + ','.join('k%d' % number for number in range(700)) + '}, '
    'parameters: [{<<: [*x, *x], name: safety_limit}]}',
    '{parameters: [{name: safety_limit}]' + ',a' * 1500 + '}',
], ids=['one merge', 'order of a merge list', 'own key', 'merge of itself', 'merge of itself and another',
        'merge of itself in between', '700 pairs twice', '1500 pairs'])
def test_a_request_with_merges_or_many_pairs_is_read_as_safe_load_reads_it(request_text):
    data = yaml.safe_load(request_text)
    assert hook._load_yaml(request_text) == (data, None)
    # Which mapping of a merge list wins is not the same in each release of PyYAML.
    gate = any(entry['name'] == 'safety_limit' for entry in data['parameters'])
    assert judged(_call('/x/config', SET_PARAMETERS, '"' + request_text + '"')) == (HIGH if gate else NONE)


@pytest.mark.parametrize('depth', [100, 400, 600])
def test_a_request_of_nested_merges_is_read_as_deep_as_the_parser_goes(depth):
    request_text = '{parameters: [' + '{<<: ' * depth + '{name: safety_limit}' + '}' * depth + ']}'
    try:
        yaml.load(request_text, Loader=getattr(yaml, 'CSafeLoader', yaml.SafeLoader))
        expected = HIGH
    except RecursionError:
        expected = UNREAD
    assert judged(_call('/x/config', SET_PARAMETERS, '"' + request_text + '"')) == expected


# --- 1.13: Bool enable topics (A1-4) and tutorial packages (A1-5) -------------

BOOL_UNREAD = 'enables hardware cannot be told from its name and type'


@pytest.mark.parametrize('command', [
    'ros2 topic pub /enable std_msgs/msg/Bool "{data: true}"',
    'ros2 topic pub /robot/enable std_msgs/msg/Bool "{data: true}"',
    'ros2 topic pub /motor_enable std_msgs/Bool "{data: true}"',
    'ros2 topic pub /drive/engage std_msgs/msg/Bool "{data: true}"',
    'ros2 topic pub /enable example_interfaces/msg/Bool "{data: true}"',
])
def test_bool_enable_topics_are_unread_never_high(command):
    result = analyze(command)
    assert (result['status'], result['issues']) == ('not_evaluated', []), result
    assert len(result['reasons']) == 1 and BOOL_UNREAD in result['reasons'][0]


@pytest.mark.parametrize('command,expected', [
    ('ros2 topic echo /enable', NONE),
    ('ros2 topic pub /robot/enabled std_msgs/msg/Bool "{data: true}"', NONE),
    ('ros2 topic pub /recording std_msgs/msg/Bool "{data: true}"', NONE),
    ('ros2 topic pub /enable std_msgs/msg/String "{data: x}"', NONE),
    ('ros2 topic pub $TOPIC std_msgs/msg/Bool "{data: true}"', UNREAD),
])
def test_bool_controls(command, expected):
    assert judged(command) == expected
    if expected == UNREAD:
        assert analyze(command)['reasons'] == ['ros2 topic pub target is not literal']


def test_bool_enable_topic_through_the_adapter():
    command = 'ros2 topic pub /enable std_msgs/msg/Bool "{data: true}"'
    assert json.loads(_adapter(command, 'ask').stdout)['hookSpecificOutput'][
        'permissionDecision'] == 'ask'
    context = json.loads(_adapter(command).stdout)['hookSpecificOutput']['additionalContext']
    assert context.count('Skipped: actuation:') == 1
    assert json.loads(_adapter(command, 'off').stdout) == {}


@pytest.mark.parametrize('command,expected', [
    (_call('/left_motor/enable', 'example_interfaces/srv/SetBool'), HIGH),
    ('ros2 topic pub /cmd_vel example_interfaces/msg/Float64 "{data: 1.0}"', HIGH),
    (_call('$SVC', 'example_interfaces/srv/SetBool'), UNREAD),
    ('ros2 topic pub /enable example_interfaces/msg/Bool "{data: true}"', UNREAD),
    ('ros2 topic pub $TOPIC example_interfaces/msg/Bool "{data: true}"', UNREAD),
    # Controls: tutorial names and types keep their exemption.
    (_call('/add_two_ints', 'example_interfaces/srv/AddTwoInts', '"{a: 1, b: 2}"'), NONE),
    ('ros2 action send_goal /fibonacci action_tutorials_interfaces/action/Fibonacci '
     '"{order: 5}"', NONE),
    ('ros2 topic pub /turtle1/cmd_vel ' + TWIST + ' "{linear: {x: 2.0}}"', NONE),
    ('ros2 topic pub /turtle1/cmd_vel $TYPE {}', NONE),
    (_call('$SVC', 'example_interfaces/srv/AddTwoInts'), NONE),
])
def test_tutorial_packages_no_longer_hide_hardware_types(command, expected):
    assert judged(command) == expected, (command, analyze(command))


def test_new_actuation_atoms_never_crash_the_analysis():
    hypothesis = pytest.importorskip('hypothesis')
    strategies = pytest.importorskip('hypothesis.strategies')
    atoms = strategies.sampled_from([
        'ros2', ' ', 'run', 'service', 'call', 'topic', 'pub', 'param', 'set', 'load',
        'lifecycle', '/enable', '/robot/power_on', 'enable', 'power_on', 'std_srvs/srv/SetBool',
        'SetBool', '--help', '-h', '--prefix', '--prefix=', '--', 'coproc', 'NAME', '{', '}', ';',
        'unbuffer', 'xterm', '-e', 'env', '-S', '"', "'", '$X', '3', 'activate',
        SET_PARAMETERS, CHANGE_STATE, '"{parameters: [{name: max_velocity}]}"', '{transition: ',
        '[', ']', 'std_msgs/msg/Bool', '--rat', '-r10', '--stdin', '--timeout', '\n', '-1'])

    @hypothesis.settings(max_examples=300, deadline=None)
    @hypothesis.given(strategies.lists(atoms, max_size=30))
    def check(parts):
        result = analyze('ros2 ' + ' '.join(parts))
        assert result['status'] in ('none', 'detected', 'not_evaluated')
        assert (result['status'] == 'detected') == bool(result['issues'])
        assert len(result['reasons']) == len(set(result['reasons']))
        if result['status'] == 'not_evaluated':
            assert result['reasons']
        hook._check_dangerous_commands('ros2 ' + ' '.join(parts))

    check()


# --- 1.13: parser details and budget edges ------------------------------------

@pytest.mark.parametrize('command,expected,reasons', [
    # Name tokens: a plural folds to vocabulary; separators give no token.
    ('ros2 service call /enable_motors std_srvs/srv/Trigger', HIGH, []),
    ('ros2 service call /_enable std_srvs/srv/Trigger', UNREAD, [
        'whether `ros2 service call /_enable` enables, powers or starts hardware cannot be '
        'told from its name and type']),
    ('ros2 service call / std_srvs/srv/Trigger', NONE, []),
    ('ros2 service call /robot/get_power std_srvs/srv/Trigger', NONE, []),
    ('ros2 service call /wheels/start std_srvs/srv/Trigger', HIGH, []),
    ('ros2 service call /turtle1/enable std_srvs/srv/Trigger', NONE, []),
    # Global and command options, `--` and clusters, as argparse reads them.
    ('ros2 -- topic pub /cmd_vel ' + TWIST, HIGH, []),
    ('ros2 --bogus topic pub /cmd_vel ' + TWIST, HIGH, ['unrecognized option --bogus of ros2']),
    ('ros2 --bogus -- topic pub /cmd_vel ' + TWIST, HIGH, ['unrecognized option --bogus of ros2']),
    ('ros2 topic --bogus pub /cmd_vel ' + TWIST, HIGH, ['unrecognized option --bogus of ros2 topic']),
    ('ros2 --bogus $VERB', UNREAD, ['unrecognized option --bogus of ros2']),
    ('ros2 topic --include-hidden-topics pub /cmd_vel ' + TWIST, HIGH, []),
    ('ros2 topic --include-hidden-topics $SUB /cmd_vel ' + TWIST, UNREAD,
     ['ros2 verb is not literal']),
    ('ros2 topic --include-hidden-topics', NONE, []),
    ('ros2 topic pub -- /cmd_vel ' + TWIST, HIGH, []),
    ('ros2 topic pub -r=10 /cmd_vel ' + TWIST, HIGH, []),
    ('ros2 topic pub -1x /cmd_vel ' + TWIST, HIGH, ['unrecognized option -1x of ros2 topic pub']),
    ('ros2 topic pub -z /cmd_vel ' + TWIST, HIGH, ['unrecognized option -z of ros2 topic pub']),
    # A word with a space that names no option is a positional: here the topic.
    ('ros2 topic pub "--x y" /cmd_vel ' + TWIST, NONE, []),
    ('ros2 topic pub "-x y" /cmd_vel ' + TWIST, NONE, []),
    # -h inside a cluster, and help of every verb read here: nothing runs.
    ('ros2 topic pub -1h /cmd_vel ' + TWIST, NONE, []),
    ('ros2 service call /robot/enable std_srvs/srv/Trigger --help', NONE, []),
    ('ros2 action send_goal -h /navigate_to_pose nav2_msgs/action/NavigateToPose {}', NONE, []),
    ('ros2 param set --help /ctl max_velocity 5', NONE, []),
    ('ros2 param load -h /ctl f.yaml', NONE, []),
    ('ros2 lifecycle set -h /driver activate', NONE, []),
    # ros2 run --prefix: dynamic, unsplittable, and nested beyond the depth limit.
    ('ros2 run --prefix "$P" demo_nodes_cpp talker', UNREAD,
     ['the command name is a variable or substitution']),
    ('ros2 run --prefix "$ROS2 topic pub /cmd_vel ' + TWIST + ' x" demo_nodes_cpp talker', UNREAD,
     ['the command name is a variable or substitution']),
    ('ros2 run --prefix "$BIN/ros2 topic pub /cmd_vel ' + TWIST + '" demo_nodes_cpp talker', UNREAD,
     ['the command name is a variable or substitution']),
    ('ros2 run --prefix "$BIN/gdb" teleop_twist_keyboard teleop_twist_keyboard', HIGH,
     ['the command name is a variable or substitution']),
    # A literal program: a part of its arguments may be known only at run time.
    ('ros2 run --prefix "valgrind --leak-check=full --log-file=$HOME/vg.log" demo_nodes_cpp talker', NONE, []),
    ('ros2 run --prefix "valgrind --log-file=$LOG" demo_nodes_cpp talker', NONE, []),
    ('ros2 run --prefix "gdb -x $HOME/.gdbinit --args" demo_nodes_cpp talker', NONE, []),
    ('ros2 run --prefix "gdb -x $HOME/.gdbinit --args" teleop_twist_keyboard teleop_twist_keyboard', HIGH, []),
    ('ros2 run --prefix "bash -c \'$CMD\'" demo_nodes_cpp talker', UNREAD,
     ['the command name is a variable or substitution']),
    ('ros2 run --prefix "ros2 topic pub /$NS/cmd_vel ' + TWIST + '" demo_nodes_cpp talker', HIGH, []),
    ('ros2 run --prefix \'/usr/bin/gdb --args\' demo_nodes_cpp talker', NONE, []),
    ('ros2 run --prefix \'$BIN/gdb --args\' demo_nodes_cpp talker', NONE, []),
    ('ros2 run --prefix \'/opt/ros/humble/bin/ros2 topic pub /cmd_vel ' + TWIST + '\' demo_nodes_cpp talker',
     HIGH, []),
    # An open quote is ros2run's to refuse, unless a run-time part may close it.
    ('ros2 run --prefix "gdb \\"$X/c" demo_nodes_cpp talker', UNREAD,
     ['the command name is a variable or substitution']),
    # ros2run splits --prefix with shlex.split too: an unbalanced quote fails there.
    ('ros2 run --prefix \'gdb "x\' teleop_twist_keyboard teleop_twist_keyboard', NONE, []),
    ('ros2 run --prefix \'gdb "x\' demo_nodes_cpp talker', NONE, []),
    ('ros2 run --prefix gdb demo_nodes_cpp "$EXE"', NONE, []),
    ('ros2 run --prefix \'ros2 run --prefix "ros2 run --prefix \\"ros2 run --prefix x a b\\" a b" '
     'a b\' a b', UNREAD, ['command nesting is deeper than the analysis follows']),
    # Requests: an empty YAML document is the default request.
    (_call('/ctl/set_parameters', SET_PARAMETERS, '""'), NONE, []),
    (_call('/ctl/set_parameters', SET_PARAMETERS, 'null'), NONE, []),
    (_call('/$NS/set_parameters', SET_PARAMETERS, '"{parameters: [{name: exposure}]}"'), UNREAD,
     ['ros2 service call target is not literal']),
    (_call('/ctl/set_parameters', SET_PARAMETERS, '"{parameters: [3]}"'), UNREAD,
     ['the request to /ctl/set_parameters is not read: it does not have the fields of the request']),
    (_call('/driver/change_state', CHANGE_STATE, '"{transition: 3}"'), UNREAD,
     ['the request to /driver/change_state is not read: it does not have the fields of the request']),
    (_call('/driver/change_state', CHANGE_STATE, '"{transition: {id: true}}"'), UNREAD,
     ['the request to /driver/change_state is not read: it does not have the fields of the request']),
    # env whose options take every word runs no command.
    ('env -u ros2', NONE, []),
    # ros2 control: options as the ros2controlcli parsers read them.
    ('ros2 control load_controller --set active jtc', HIGH, []),
    ('ros2 control load_controller jtc --set-s=active', HIGH, []),
    ('ros2 control load_controller -c /cm --set-state active jtc', HIGH, []),
    ('ros2 control load_controller jtc --set-state configured', NONE, []),
    ('ros2 control load_controller -h --set-state active jtc', NONE, []),
    # --help after --ros-args is an argument of the node (Jazzy on).
    ('ros2 control load_controller jtc --set-state active --ros-args --help', HIGH, []),
    ('ros2 control load_controller jtc --set-state active --ros-args --log-level warn --help', HIGH, []),
    ('ros2 control load_controller jtc --set-state active --ros x -h', HIGH, []),
    ('ros2 control load_controller jtc --set-state active --ros-args x --set-state inactive', HIGH, []),
    # Reported as before, although nothing after --ros-args is an option.
    ('ros2 control load_controller jtc --ros-args x --set-state active', HIGH, []),
    ('ros2 control load_controller jtc --set-state "$STATE" --ros-args --log-level warn --help', UNREAD,
     ['ros2 control load_controller target is not literal']),
    ('ros2 control load_controller jtc --ros-args --log-level warn --help', NONE, []),
    ('ros2 control load_controller jtc --set-state active --help --ros-args --log-level warn', NONE, []),
    ('ros2 control load_controller --s active jtc', UNREAD,
     ['unrecognized option --s of ros2 control load_controller']),
    ('ros2 control switch_controllers --help', NONE, []),
    ('ros2 control switch_controllers --activate jtc -h', NONE, []),
    ('ros2 control set_controller_state -h', NONE, []),
    ('ros2 control set_controller_state jtc active --he', NONE, []),
    ('ros2 control set_hardware_component_state --help', NONE, []),
    ('ros2 control cleanup_controller jtc', HIGH, []),
    ('ros2 control cleanup_controller -c /cm "$CTRL"', HIGH, []),
    ('ros2 control cleanup_controller --help', NONE, []),
    ('ros2 control cleanup_controller jtc --ros-args --help', HIGH, []),
    ('ros2 control unload_controller jtc', HIGH, []),
    ('ros2 control unload_controller --all-inactive', HIGH, []),
    ('ros2 control unload_controller -h', NONE, []),
    ('ros2 control unload_controller -sh', NONE, []),
    ('ros2 control cleanup_controller jtc -hs', NONE, []),
    ('ros2 control switch_controllers --activate jtc -sh', NONE, []),
    ('ros2 control unload_controller jtc -s', HIGH, []),
    ('ros2 control unload_controller jtc -c h', HIGH, []),
    ('ros2 control unload_controller jtc -ch', HIGH, []),  # -c h
    ('ros2 control unload_controller jtc --ros-args -sh', HIGH, []),
    ('ros2 control unload_controller jtc --ros-args=x --help', NONE, []),  # `=` takes one word
    ('ros2 control cleanup_controller jtc --ros-args x --help', HIGH, []),
    ('ros2 control list_controllers', NONE, []),
    ('ros2 control list_controllers -c "$CM"', NONE, []),
    ('ros2 control list_hardware_components --ros-args --log-level warn', NONE, []),
    # After `--` and after --ros-args, whose arguments are an
    # argparse.REMAINDER, --help is an argument.
    ('ros2 control set_controller_state jtc active -- --help', HIGH, []),
    ('ros2 control switch_controllers --activate jtc --ros-args --help', HIGH, []),
    ('ros2 control switch_controllers --activate jtc --ros --help', HIGH, []),
    ('ros2 control switch_controllers --activate help', HIGH, []),
    ('ros2 control -- switch_controllers --activate jtc', HIGH, []),
    ('ros2 control --bogus switch_controllers --activate jtc', HIGH,
     ['unrecognized option --bogus of ros2 control']),
    # A state that is not literal (a dynamic word is read as a positional, so
    # `--set-state=$STATE` is one too); a dynamic controller name is not.
    ('ros2 control load_controller --set-state "$STATE" jtc', UNREAD,
     ['ros2 control load_controller target is not literal']),
    ('ros2 control load_controller --set-state=$STATE jtc', UNREAD,
     ['ros2 control load_controller target is not literal']),
    ('ros2 control load_controller --set-state active "$CTRL"', HIGH, []),
    ('ros2 control load_controller "$CTRL"', NONE, []),
])
def test_parser_details(command, expected, reasons):
    result = analyze(command)
    assert (judged(command), result['reasons']) == (expected, reasons), (command, result)


def test_a_candidate_is_not_taken_after_the_deadline(monkeypatch):
    monkeypatch.setattr(hook, '_PROCESS_START', hook._clock() - 60)
    out = hook._Analysis(actuation=True, budget=hook._Budget())
    assert out.budget.spend(1, out) is False
    assert out.notes == [hook._OUT_OF_TIME]


def test_a_payload_counts_towards_the_text_budget(monkeypatch):
    original = hook._Budget.__init__

    def small(self):
        original(self)
        self.chars_left = 10

    monkeypatch.setattr(hook._Budget, '__init__', small)
    result = analyze(_call('/ctl/set_parameters', SET_PARAMETERS,
                           '"{parameters: [{name: max_velocity}]}"'))
    assert result['status'] == 'not_evaluated' and result['reasons'] == [hook._TOO_MUCH_TEXT]


def test_a_budget_note_from_a_candidate_reaches_the_report(monkeypatch):
    # Time runs out once the candidate is being analyzed on its own.
    original, made = hook._Analysis.__init__, []

    def counting(self, *args, **kwargs):
        original(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(hook._Analysis, '__init__', counting)
    monkeypatch.setattr(hook, '_PROCESS_START', 0.0)
    monkeypatch.setattr(hook, '_clock', lambda: 100.0 if len(made) > 1 else 0.0)
    result = analyze('unbuffer xterm -e "' + PUB.replace("'", '') + '"')
    assert result['reasons'] == [hook._OUT_OF_TIME, 'could not read the arguments of `unbuffer`']
    assert result['status'] == 'not_evaluated'


def test_an_emulation_failure_is_reported_not_passed(monkeypatch):
    def broken(_optional):
        raise TypeError('emulation failure')

    monkeypatch.setattr(hook, '_run_parser', broken)
    result = analyze('ros2 run teleop_twist_keyboard teleop_twist_keyboard')
    assert result['reasons'] == [RUN_NOT_READ]
    assert result['status'] == 'not_evaluated'


def test_a_failure_of_the_analysis_keeps_the_refusal_of_the_same_command(monkeypatch, capsys):
    def broken(_command, _out):
        raise AttributeError('no such thing')

    monkeypatch.setattr(hook, '_traverse', broken)
    command = 'rm -rf / ; ros2 topic list'
    result = analyze(command)
    assert result['status'] == 'not_evaluated'
    assert result['reasons'] == ['the analysis of the command failed (AttributeError)']
    monkeypatch.setattr(hook, '_read_hook_payload', lambda: ('Bash', {'command': command}, None, None))
    with pytest.raises(SystemExit) as exit_status:
        hook.main([])
    assert exit_status.value.code == 2
    assert 'Refusing to remove root filesystem' in capsys.readouterr().err


def test_a_request_the_parser_cannot_finish_is_reported(monkeypatch):
    class Failing:
        class YAMLError(Exception):
            pass
        SafeLoader = object

        @staticmethod
        def load(_text, Loader=None):
            raise RecursionError

    monkeypatch.setitem(sys.modules, 'yaml', Failing)
    result = analyze(_call('/ctl/set_parameters', SET_PARAMETERS, '"{parameters: []}"'))
    assert result['reasons'] == ['the request to /ctl/set_parameters is not read: it could not be parsed']


def test_a_candidate_that_cannot_be_scanned_is_reported(monkeypatch):
    def deep(*_args):
        raise RecursionError

    monkeypatch.setattr(hook, '_scan_commands', deep)
    out = hook._Analysis(actuation=True, budget=hook._Budget())
    hook._inspect_other('xterm', [('-e', False), (PUB, False)], [], 0, out)
    assert out.notes == ['could not read the arguments of `xterm`']
    out = hook._Analysis(actuation=True, budget=hook._Budget())
    hook._inspect_other('xterm', [('-e', False), (PUB, False)], [], hook._ACTUATION_MAX_DEPTH, out)
    assert out.notes == ['could not read the arguments of `xterm`']


# --- controllers: the programs of controller_manager and the topics of ros2_controllers ----------------------------

SPAWN = 'ros2 run controller_manager '


@pytest.mark.parametrize('command', [
    SPAWN + 'spawner joint_trajectory_controller',
    SPAWN + 'spawner joint_state_broadcaster',
    SPAWN + "'spawner' jtc -c /arm/controller_manager",
    SPAWN + 'spawner jtc --inactive',
    SPAWN + 'spawner jtc --load-only',
    SPAWN + 'spawner --help',
    SPAWN + 'unspawner jtc',
    SPAWN + 'hardware_spawner arm --activate',
    SPAWN + 'ros2_control_node --ros-args --params-file c.yaml',
    'ros2 run --prefix "gdb --args" controller_manager ros2_control_node',
    'ros2 run --prefix "taskset -c 1" controller_manager ros2_control_node',
    'sudo -E ' + SPAWN + 'spawner jtc',
    'docker exec nav ' + SPAWN + 'spawner jtc',
    'kubectl exec pod -- ' + SPAWN + 'unspawner jtc',
    'bash -c "' + SPAWN + 'spawner jtc"',
    'for c in a b; do ' + SPAWN + 'spawner $c; done',
    'echo a | xargs -I{} ' + SPAWN + 'spawner {}',
])
def test_the_programs_of_controller_manager_are_high(command):
    assert judged(command) == HIGH


def test_a_controller_program_behind_a_program_that_is_not_read_is_asked_about():
    # unbuffer is judged as for every other ros2 command.
    assert judged('unbuffer ' + SPAWN + 'spawner jtc') == judged('unbuffer ' + PUB) == UNREAD


@pytest.mark.parametrize('command, verdict', [
    (SPAWN + '"$PROGRAM"', UNREAD),
    (SPAWN + 'spawner$SUFFIX jtc', UNREAD),
    ('ros2 run "$PACKAGE" spawner jtc', UNREAD),
    (SPAWN, NONE),
    (SPAWN + 'other_program', NONE),
    ('ros2 run --help controller_manager spawner', NONE),
    ('ros2 run my_robot spawner jtc', NONE),
    ('ros2 run demo_nodes_cpp "$PROGRAM"', NONE),
    ('ros2 run --prefix gdb demo_nodes_cpp "$PROGRAM"', NONE),
    ('ros2 pkg executables controller_manager', NONE),
    ('ros2 control list_controllers', NONE),
    ('echo ' + SPAWN + 'spawner jtc', NONE),
    ('grep -rn "' + SPAWN + 'spawner" docs', NONE),
])
def test_other_programs_and_text_are_no_controller_command(command, verdict):
    assert judged(command) == verdict


def _publish(topic, type_name):
    return 'ros2 topic pub ' + topic + ' ' + type_name + " '{}'"


@pytest.mark.parametrize('topic, type_name', [
    ('/gpio/commands', 'control_msgs/msg/DynamicInterfaceGroupValues'),
    ('/gripper/commands', 'std_msgs/msg/Float64MultiArray'),
    ('/$ROBOT/arm/commands', 'std_msgs/msg/Float64MultiArray'),
    ('/pid/reference', 'control_msgs/msg/MultiDOFCommand'),
    ('/pid/reference', 'control_msgs/MultiDOFCommand'),
    ('/admittance_controller/joint_references', 'trajectory_msgs/msg/JointTrajectoryPoint'),
    ('/admittance_controller/wrench_reference', 'geometry_msgs/msg/WrenchStamped'),
    ('/gpio_controller/commands', 'std_msgs/msg/Float64MultiArray'),
])
def test_the_command_topics_of_a_controller_are_high(topic, type_name):
    assert judged(_publish(topic, type_name)) == HIGH


@pytest.mark.parametrize('topic, type_name', [
    ('/plot/reference', 'std_msgs/msg/Float64MultiArray'),  # each type belongs to one of the two topics
    ('/plot/commands', 'control_msgs/msg/MultiDOFCommand'),
    ('/arm/command', 'std_msgs/msg/Float64MultiArray'),
    ('/arm/commands', 'example_interfaces/msg/Float64MultiArray'),
    ('/my_app/commands', 'std_msgs/msg/String'),
    ('/commands', 'std_msgs/msg/Float64MultiArray'),  # a controller's topic is in the controller's namespace
    ('/plot/wrench_reference', 'geometry_msgs/msg/WrenchStamped'),
    ('/chatter', 'std_msgs/msg/String'),
])
def test_other_topics_of_these_names_or_types_are_none(topic, type_name):
    assert judged(_publish(topic, type_name)) == NONE


def test_a_controller_program_is_asked_about_in_ask_mode_only():
    for mode, asked in (('ask', True), ('advise', False)):
        output = json.loads(_adapter(SPAWN + 'spawner jtc', mode).stdout)['hookSpecificOutput']
        assert (output.get('permissionDecision') == 'ask') is asked
        assert '`ros2 run controller_manager spawner`' in output['additionalContext']


def test_the_contract_names_the_gaps_that_are_left():
    text = ' '.join((ROOT / 'docs/SKILL_CONTRACT.md').read_text(encoding='utf-8').split())
    gaps = text[text.index('Known gaps, where `status` is `none`'):text.index('So `none` is no permission')]
    for command in ('/opt/ros/jazzy/lib/controller_manager/spawner jtc',
                    _publish('/safety/motion_permit', 'std_msgs/msg/Bool'),
                    'bash -c "$CMD"', 'ros2 run my_package "$EXE"'):
        assert judged(command) == NONE, command
    assert '`.../lib/controller_manager/spawner`' in gaps and '`/safety/motion_permit`' in gaps
    # The list of what is never counted as clean says that it is about commands with the text `ros2`.
    assert 'In a command that contains the text `ros2`, what cannot be judged is listed in `checks_skipped`' in text
    assert '(without that text, `bash -c "$CMD"` gives `none`)' in text
    assert '`ros2 run my_package "$EXE"` is `none`' in text
