"""Run the fleet certificate-rotation script from references/security.md.

The script runs unchanged against a fake sros2 keystore with the layout sros2
creates (sros2 0.10.9-0.17.1 keystore/_enclave.py: identity_ca.cert.pem,
permissions_ca.cert.pem and governance.p7s are relative symlinks in every enclave;
_keystore.py: public/*_ca.cert.pem and private/*_ca.key.pem link to ca.cert.pem and
ca.key.pem; governance.p7s lives in enclaves/). ros2, openssl, rsync and ssh are
shims; robots are directories. Cryptography is not checked here (Tier B does that
with the real CLI); what each robot receives, and how the switch behaves, is.
"""

import os
import re
import shutil
import subprocess

import pytest

from tests.doc_fences import fences

ENCLAVES = {'robot-a': ['/fleet/robot_a/driver', '/fleet/robot_a/planner'],
            'robot-b': ['/fleet/robot_b/driver']}

SHIMS = {
    # ros2 security create_enclave|create_permission <keystore> <enclave> [policy]
    'ros2': r'''#!/bin/bash
set -e
[ "$1" = security ] || exit 2
dir="$3/enclaves$4"
case "$2" in
  create_enclave)
    if [ ! -e "$dir/cert.pem" ] || [ ! -e "$dir/key.pem" ]; then
      head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$dir/cert.pem"
      cp "$dir/cert.pem" "$dir/key.pem"
      chmod 644 "$dir/key.pem"   # sros2 writes keys with the process umask
    fi ;;
  create_permission) echo signed > "$dir/permissions.p7s" ;;
  *) exit 2 ;;
esac
''',
    # Content-derived serial/enddate; verify succeeds when the files exist.
    'openssl': r'''#!/bin/bash
set -e
case "$1" in
  x509) in="$3"; sum=$(cksum < "$in" | cut -d' ' -f1)
        case "$*" in *-serial*) echo "serial=$sum" ;; *) echo "notAfter=$sum" ;; esac ;;
  verify) for f in "$@"; do :; done; test -f "$f" ;;
  smime) while [ $# -gt 0 ]; do [ "$1" = -in ] && test -f "$2"; shift; done ;;
  *) exit 2 ;;
esac
''',
    # rsync -a[vz] [--delete] SRC/ DEST/ ; DEST may be robot@host:/path/
    # LOCAL_SYNC makes the copy to a local DEST (the signing keystore) fail or be interrupted.
    'rsync': r'''#!/bin/bash
set -e
args=(); for a in "$@"; do case "$a" in -*) ;; *) args+=("$a") ;; esac; done
src="${args[0]}"; dest="${args[1]}"
if [[ "$dest" == *@*:* ]]; then
  host="${dest#*@}"; host="${host%%:*}"; host="${host%% *}"
  if [ "${UNREACHABLE:-}" = "$host" ]; then
    echo "ssh: connect to host $host port 22: No route to host" >&2
    echo "rsync error: unexplained error (code 255)" >&2; exit 255
  fi
  dest="$FAKE_FLEET/$host${dest#*:}"
elif [ "${LOCAL_SYNC:-}" = fails ]; then
  echo "rsync: write failed: No space left on device (28)" >&2; exit 11
elif [ "${LOCAL_SYNC:-}" = interrupted ]; then
  kill -INT 0; sleep 5; exit 20
fi
rm -rf "$dest"; mkdir -p "$dest"; cp -a "$src." "$dest"
''',
    # ssh [-n] robot@host 'commands' — /opt/robot is the host's directory; sudo is a no-op.
    # Like OpenSSH without -n, it reads its standard input (ssh(1): -n redirects stdin
    # from /dev/null). UNREACHABLE fails like a host without a route (exit 255);
    # INTERRUPT_HOST sends SIGINT to the job, as Ctrl-C in the operator's terminal does;
    # FAIL_RESTART_HOST makes the service restart fail.
    'ssh': r'''#!/bin/bash
if [ "$1" = -n ]; then shift; else cat > /dev/null; fi
host="${1#*@}"; host="${host%% *}"; shift
if [ "${UNREACHABLE:-}" = "$host" ]; then
  echo "ssh: connect to host $host port 22: No route to host" >&2; exit 255
fi
if [ "${INTERRUPT_HOST:-}" = "$host" ]; then kill -INT 0; sleep 5; exit 130; fi
restart="echo restarted >> $FAKE_FLEET/$host.restarts"
if [ "${FAIL_RESTART_HOST:-}" = "$host" ]; then
  restart="echo restart-failed >> $FAKE_FLEET/$host.restarts; false"
fi
cmd="${*//\/opt\/robot/$FAKE_FLEET/$host/opt/robot}"
cmd="${cmd//sudo systemctl restart ros2-robot/$restart}"
prefix=''
if [ "${FAIL_SWITCH_HOST:-}" = "$host" ]; then
  # Fail the final rename, the step that would switch this robot.
  prefix='mv() { case "$*" in *keystore.tmp*) return 1 ;; esac; command mv "$@"; }; '
fi
if [ "${CUT_AFTER_SWITCH:-}" = "$host" ] && [[ "$cmd" == *keystore.tmp* ]]; then
  # The robot's link has moved when the connection ends, or a signal reaches the job:
  # INT for the operator's Ctrl-C, HUP for a terminal that goes away.
  bash -c "$cmd"
  if [ -n "${CUT_BY:-}" ]; then kill -s "$CUT_BY" 0; sleep 5; fi
  exit 255
fi
exec bash -c "$prefix$cmd"
''',
    # rm, with INTERRUPT_CLEANUP: a second Ctrl-C reaches the job while the trap removes files.
    'rm': r'''#!/bin/bash
if [ -n "${INTERRUPT_CLEANUP:-}" ] && [ "$1" = -rf ]; then kill -INT 0; fi
exec /bin/rm "$@"
''',
    # paste, with SECOND_SIGNAL: that signal reaches the job once more while the script reports why it stops.
    'paste': r'''#!/bin/bash
if [ -n "${SECOND_SIGNAL:-}" ] && [ ! -e "$FAKE_FLEET/second" ]; then
  touch "$FAKE_FLEET/second"; kill -s "$SECOND_SIGNAL" 0
fi
for p in /usr/bin/paste /bin/paste; do [ ! -x "$p" ] || exec "$p" "$@"; done
''',
}


def rotation_script():
    for fence in fences('bash', files=['security.md']):
        if 'rotate_certs.sh' in fence.code:
            return fence
    raise AssertionError('security.md shows no rotate_certs.sh')


def make_keystore(root):
    """A keystore with sros2's layout and relative symlinks, three enclaves."""
    public, private, enclaves = root / 'public', root / 'private', root / 'enclaves'
    for directory in (public, private, enclaves):
        directory.mkdir(parents=True)
    (public / 'ca.cert.pem').write_text('ca-cert\n')
    (private / 'ca.key.pem').write_text('ca-key\n')
    for name in ('identity_ca', 'permissions_ca'):
        os.symlink('ca.cert.pem', public / ('%s.cert.pem' % name))
        os.symlink('ca.key.pem', private / ('%s.key.pem' % name))
    (enclaves / 'governance.xml').write_text('<governance/>\n')
    (enclaves / 'governance.p7s').write_text('signed-governance\n')
    for names in ENCLAVES.values():
        for enclave in names:
            directory = enclaves / enclave.lstrip('/')
            directory.mkdir(parents=True)
            for leaf in ('cert.pem', 'key.pem'):
                (directory / leaf).write_text('old-%s-%s\n' % (enclave, leaf))
            (directory / 'permissions.p7s').write_text('old-permissions\n')
            for public_cert in ('identity_ca.cert.pem', 'permissions_ca.cert.pem'):
                os.symlink(os.path.relpath(public / public_cert, directory), directory / public_cert)
            os.symlink(os.path.relpath(enclaves / 'governance.p7s', directory),
                       directory / 'governance.p7s')


def make_fleet(fleet, keystore):
    """robot-a still has the old full-copy directory; robot-b already uses a symlink."""
    old_a = fleet / 'robot-a/opt/robot/keystore'
    old_a.parent.mkdir(parents=True)
    shutil.copytree(keystore, old_a, symlinks=True)
    old_b = fleet / 'robot-b/opt/robot/keystore.gen-previous'
    old_b.parent.mkdir(parents=True)
    shutil.copytree(keystore, old_b, symlinks=True)
    os.symlink(str(old_b), fleet / 'robot-b/opt/robot/keystore')


@pytest.fixture
def rotation(tmp_path):
    if shutil.which('bash') is None:
        pytest.skip('bash is required to run the documented script')
    home, shims, fleet = tmp_path / 'home', tmp_path / 'shims', tmp_path / 'fleet'
    for directory in (home, shims, fleet):
        directory.mkdir()
    for name, body in SHIMS.items():
        (shims / name).write_text(body)
        (shims / name).chmod(0o755)
    keystore = home / 'sros2_keystore'
    make_keystore(keystore)
    make_fleet(fleet, keystore)
    (home / 'fleet_policy.xml').write_text('<policy/>\n')
    (home / 'fleet_robots.txt').write_text(
        ''.join('%s %s\n' % (robot, ' '.join(names)) for robot, names in ENCLAVES.items()))
    script = tmp_path / 'rotate_certs.sh'
    script.write_text(rotation_script().code)

    def run(output=subprocess.PIPE, **extra):
        env = dict(os.environ, HOME=str(home), FAKE_FLEET=str(fleet),
                   PATH='%s:%s' % (shims, os.environ['PATH']), **extra)
        # A session of its own: an interrupt reaches the script's job, not pytest.
        return subprocess.run(['bash', str(script)], env=env, stdin=subprocess.DEVNULL,
                              stdout=output, stderr=output, text=True, timeout=60,
                              start_new_session=True)
    return run, home, fleet


def deployed(fleet, robot):
    return (fleet / robot / 'opt/robot/keystore').resolve()


def test_rotation_ships_only_allowed_enclaves(rotation):
    run, _, fleet = rotation
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    for robot, allowed in ENCLAVES.items():
        root = deployed(fleet, robot)
        keys = sorted('/' + str(p.parent.relative_to(root / 'enclaves'))
                      for p in root.rglob('key.pem'))
        assert keys == sorted(allowed), (robot, keys)
        assert not list(root.rglob('ca.key.pem')) and not (root / 'private').exists(), robot
        for link in (p for p in root.rglob('*') if p.is_symlink()):
            target = link.resolve(strict=True)
            assert root in target.parents, (robot, link, target)
        for enclave in allowed:
            directory = root / 'enclaves' / enclave.lstrip('/')
            for leaf in ('cert.pem', 'key.pem', 'permissions.p7s', 'identity_ca.cert.pem',
                         'permissions_ca.cert.pem', 'governance.p7s'):
                assert (directory / leaf).is_file(), (robot, enclave, leaf)
            assert (directory / 'key.pem').stat().st_mode & 0o077 == 0, (robot, enclave)


def test_rollout_switches_every_listed_robot(rotation):
    """ssh reads stdin; the robot list must not be the loop's stdin, or only robot-a switches."""
    run, _, fleet = rotation
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    for robot in ENCLAVES:
        link = fleet / robot / 'opt/robot/keystore'
        assert re.search(r'keystore\.gen-\d', os.readlink(link)), (robot, os.readlink(link))
        assert (fleet / ('%s.restarts' % robot)).read_text().split() == ['restarted'], robot


def _keystore_layout(keystore):
    return (sorted(p.name for p in keystore.iterdir()),
            sorted(str(p.parent.relative_to(keystore)) for p in keystore.rglob('key.pem')))


def test_signing_keystore_keeps_its_own_layout(rotation):
    """The per-robot bundles must not be synced into the signing keystore."""
    run, home, _ = rotation
    keystore = home / 'sros2_keystore'
    before = _keystore_layout(keystore)
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert _keystore_layout(keystore) == before
    assert not [p for p in home.iterdir() if p.name.startswith('sros2_staging')], 'staging left behind'


def test_second_rotation_after_a_robot_drops_an_enclave(rotation):
    """A later rotation starts from the synced keystore; a robot whose enclave set
    shrank must still get a complete bundle with only its remaining enclave."""
    run, home, fleet = rotation
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    (home / 'fleet_robots.txt').write_text(
        'robot-a /fleet/robot_a/driver\nrobot-b /fleet/robot_b/driver\n')
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr
    root = deployed(fleet, 'robot-a')
    keys = sorted('/' + str(p.parent.relative_to(root / 'enclaves')) for p in root.rglob('key.pem'))
    assert keys == ['/fleet/robot_a/driver'], keys
    assert sorted(p.name for p in (root / 'public').iterdir()) == [
        'ca.cert.pem', 'identity_ca.cert.pem', 'permissions_ca.cert.pem'], 'nested or extra public/ content'


def test_first_migration_keeps_gen0_and_switches_by_symlink(rotation):
    run, _, fleet = rotation
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    link = fleet / 'robot-a/opt/robot/keystore'
    gen0 = fleet / 'robot-a/opt/robot/keystore.gen-0'
    assert link.is_symlink() and re.search(r'keystore\.gen-\d', os.readlink(link))
    # The old full copy is kept, not deleted, and is not readable by others.
    assert (gen0 / 'private/ca.key.pem').is_file()
    assert gen0.stat().st_mode & 0o077 == 0
    # robot-b's previous generation stays available for rollback.
    assert (fleet / 'robot-b/opt/robot/keystore.gen-previous').is_dir()


def test_failed_switch_keeps_old_generation_and_signing_keystore(rotation):
    run, home, fleet = rotation
    before = (home / 'sros2_keystore/enclaves/fleet/robot_a/driver/key.pem').read_text()
    old_b = os.readlink(fleet / 'robot-b/opt/robot/keystore')
    result = run(FAIL_SWITCH_HOST='robot-b')
    assert result.returncode != 0
    assert os.readlink(fleet / 'robot-b/opt/robot/keystore') == old_b
    assert (home / 'sros2_keystore/enclaves/fleet/robot_a/driver/key.pem').read_text() == before
    # The staging copy holds the CA private keys: it never outlives the run.
    assert not _left_behind(home), _left_behind(home)
    # A failed ssh does not tell whether the link moved.
    assert _switched(home) == ['robot-a', 'robot-b unconfirmed']


def _left_behind(home):
    """Staging directories, and private keys outside the signing keystore, under HOME."""
    keystore = home / 'sros2_keystore'
    found = [p for p in home.iterdir() if p.name.startswith('sros2_staging')]
    for path in home.rglob('*'):
        if (path.name == 'key.pem' or path.name.endswith('.key.pem')) and keystore not in path.parents:
            found.append(path)
    return sorted(str(p.relative_to(home)) for p in found)


def _switched(home):
    lists = [p for p in home.iterdir() if p.name.endswith('.switched')]
    assert len(lists) == 1, lists
    return lists[0].read_text().splitlines()


def _robots(home, text):
    (home / 'fleet_robots.txt').write_text(text)


ROBOT_LINES = ''.join('%s %s\n' % (robot, ' '.join(names)) for robot, names in ENCLAVES.items())


@pytest.mark.parametrize('scenario', ['success', 'unknown_enclave', 'unreachable', 'switch_fails',
                                      'restart_fails', 'interrupted'])
def test_no_staging_or_private_key_outlives_the_run(rotation, scenario):
    """Staging is a full keystore copy (private/ca.key.pem included) plus every robot's
    bundle: every exit path removes it, and the signing keystore changes only on success."""
    run, home, _ = rotation
    keystore = home / 'sros2_keystore'
    before = _keystore_layout(keystore), (keystore / 'enclaves/fleet/robot_a/driver/key.pem').read_text()
    extra = {'unreachable': {'UNREACHABLE': 'robot-b'},
             'switch_fails': {'FAIL_SWITCH_HOST': 'robot-b'},
             'restart_fails': {'FAIL_RESTART_HOST': 'robot-b'},
             'interrupted': {'INTERRUPT_HOST': 'robot-b'}}.get(scenario, {})
    if scenario == 'unknown_enclave':
        _robots(home, ROBOT_LINES + 'robot-c /fleet/robot_c/driver\n')
    result = run(**extra)
    assert (result.returncode == 0) is (scenario == 'success'), (result.returncode, result.stderr)
    if scenario == 'interrupted':
        assert result.returncode == 130, result.stderr
    assert not _left_behind(home), _left_behind(home)
    after = _keystore_layout(keystore), (keystore / 'enclaves/fleet/robot_a/driver/key.pem').read_text()
    assert (after == before) is (scenario != 'success'), scenario


def test_a_second_interrupt_during_cleanup_leaves_nothing(rotation):
    run, home, _ = rotation
    result = run(INTERRUPT_HOST='robot-b', INTERRUPT_CLEANUP='1')
    assert result.returncode == 130, (result.returncode, result.stderr)
    assert not _left_behind(home), _left_behind(home)


@pytest.mark.parametrize('first, second, status', [
    ('INT', 'INT', 130), ('HUP', 'HUP', 129), ('TERM', 'TERM', 143), ('INT', 'TERM', 130), ('HUP', 'INT', 129)])
def test_a_second_signal_during_the_report_does_not_cut_it_short(rotation, first, second, status):
    """The report runs sed and paste in a subshell: one that a signal reaches ends early or never."""
    run, home, fleet = rotation
    result = run(CUT_AFTER_SWITCH='robot-b', CUT_BY=first, SECOND_SIGNAL=second)
    assert (fleet / 'second').exists()
    assert result.returncode == status, (result.returncode, result.stderr)
    assert result.stderr.count('rollout stopped') == 1, result.stderr
    assert re.search(r'switched to gen-\S+ so far: robot-a \(', result.stderr), result.stderr
    assert re.search(r'robot-b: .*check where its /opt/robot/keystore points', result.stderr), result.stderr
    assert not _left_behind(home), _left_behind(home)


@pytest.mark.skipif(not hasattr(os, 'geteuid') or os.geteuid() == 0,
                    reason='root removes files from a read-only directory')
def test_a_read_only_private_directory_is_still_cleaned_up(rotation):
    run, home, _ = rotation
    (home / 'sros2_keystore/private').chmod(0o500)
    result = run(UNREACHABLE='robot-b')
    assert result.returncode == 1, (result.returncode, result.stderr)
    assert not _left_behind(home), _left_behind(home)


# What ends the switch (CUT_BY), and the exit status the script then has.
CUTS = [pytest.param('', 1, id='connection lost'), ('INT', 130), ('TERM', 143), ('HUP', 129)]


@pytest.mark.parametrize('cut_by, status', CUTS)
def test_a_switch_cut_short_names_the_robot_to_check(rotation, cut_by, status):
    """The link may have moved although the switch was never reported back."""
    run, home, fleet = rotation
    result = run(CUT_AFTER_SWITCH='robot-b', CUT_BY=cut_by)
    assert result.returncode == status, (result.returncode, result.stderr)
    assert re.search(r'keystore\.gen-\d', os.readlink(fleet / 'robot-b/opt/robot/keystore'))
    assert _switched(home) == ['robot-a', 'robot-b unconfirmed']
    assert re.search(r'switched to gen-\S+ so far: robot-a \(', result.stderr), result.stderr
    assert re.search(r'robot-b: .*check where its /opt/robot/keystore points', result.stderr), result.stderr
    assert not _left_behind(home), _left_behind(home)


@pytest.mark.parametrize('cut_by, status', CUTS)
@pytest.mark.parametrize('reader', ['pipe', 'terminal'])
def test_a_closed_output_does_not_cut_the_stop_short(rotation, reader, cut_by, status):
    """`| tee` dies of the same Ctrl-C, and a terminal is gone when it hangs up: writing fails."""
    run, home, _ = rotation
    ours, output = os.pipe() if reader == 'pipe' else os.openpty()
    os.close(ours)
    try:
        result = run(output=output, CUT_AFTER_SWITCH='robot-b', CUT_BY=cut_by)
    finally:
        os.close(output)
    assert result.returncode == status
    assert _switched(home) == ['robot-a', 'robot-b unconfirmed']
    assert not _left_behind(home), _left_behind(home)


def test_a_robot_is_on_the_list_before_its_link_moves(rotation):
    """SIGKILL leaves no handler to run: what the file says by then is all there is."""
    run, home, fleet = rotation
    result = run(CUT_AFTER_SWITCH='robot-b', CUT_BY='KILL')
    assert result.returncode == -9, (result.returncode, result.stderr)
    assert re.search(r'keystore\.gen-\d', os.readlink(fleet / 'robot-b/opt/robot/keystore'))
    assert _switched(home) == ['robot-a', 'robot-b unconfirmed']


@pytest.mark.parametrize('text, robot', [
    ('robot-a\nrobot-b\n', 'robot-a'),
    ('robot-a /fleet/robot_a/driver /fleet/robot_a/planner\nrobot-b\n', 'robot-b'),
    ('robot-a /fleet/robot_a/driver /fleet/robot_a/planner\nrobot-b  ', 'robot-b'),
], ids=['hostnames only', 'one line without enclaves', 'no final newline'])
def test_a_robot_without_an_enclave_stops_the_run_before_any_robot_changes(rotation, text, robot):
    """A keystore without the robot's enclaves would leave its nodes without an identity."""
    run, home, fleet = rotation
    _robots(home, text)
    keystore = home / 'sros2_keystore'
    signing = (keystore / 'enclaves/fleet/robot_a/driver/key.pem').read_text()
    old_b = os.readlink(fleet / 'robot-b/opt/robot/keystore')
    result = run()
    assert result.returncode == 1, (result.returncode, result.stderr)
    assert re.search(r'^%s: no enclave listed in \S+/fleet_robots\.txt' % robot, result.stderr, re.M), result.stderr
    assert not (fleet / 'robot-a/opt/robot/keystore').is_symlink()
    assert os.readlink(fleet / 'robot-b/opt/robot/keystore') == old_b
    assert not list(fleet.glob('*/opt/robot/keystore.gen-2*')) and not list(fleet.glob('*.restarts'))
    assert (keystore / 'enclaves/fleet/robot_a/driver/key.pem').read_text() == signing
    assert not _left_behind(home), _left_behind(home)


def test_unreachable_robot_stops_the_rollout_with_the_switched_robots(rotation):
    run, home, fleet = rotation
    old_b = os.readlink(fleet / 'robot-b/opt/robot/keystore')
    result = run(UNREACHABLE='robot-b')
    assert result.returncode == 1, (result.returncode, result.stderr)
    assert 'rollout stopped' in result.stderr and 'robot-b' in result.stderr, result.stderr
    assert re.search(r'switched to gen-\S+ so far: robot-a\b', result.stderr), result.stderr
    assert os.readlink(fleet / 'robot-b/opt/robot/keystore') == old_b
    assert _switched(home) == ['robot-a']


def test_restart_failure_after_the_switch_lists_the_robot_as_switched(rotation):
    run, home, fleet = rotation
    result = run(FAIL_RESTART_HOST='robot-b')
    assert result.returncode == 1, (result.returncode, result.stderr)
    assert re.search(r'keystore\.gen-\d', os.readlink(fleet / 'robot-b/opt/robot/keystore'))
    assert _switched(home) == ['robot-a', 'robot-b']
    assert re.search(r'robot-b switched to gen-\S+ but its restart failed', result.stderr), result.stderr


@pytest.mark.parametrize('how, status', [('fails', 1), ('interrupted', 130)])
def test_a_keystore_sync_that_stops_is_not_called_unchanged(rotation, how, status):
    """Every robot already runs the new generation when the signing keystore is synced."""
    run, home, _ = rotation
    result = run(LOCAL_SYNC=how)
    assert result.returncode == status, (result.returncode, result.stderr)
    assert 'signing keystore may be partly updated' in result.stderr, result.stderr
    assert 'unchanged' not in result.stderr, result.stderr
    assert _switched(home) == list(ENCLAVES)
    assert not _left_behind(home), _left_behind(home)


@pytest.mark.parametrize('text', [ROBOT_LINES.rstrip('\n'),
                                  '# fleet\n\n' + ROBOT_LINES.replace('\n', '\n  \n') + '\n',
                                  ROBOT_LINES + '# robot-c is retired\n\n'],
                         ids=['no-final-newline', 'blank-lines', 'trailing-comment'])
def test_every_robot_line_is_rotated(rotation, text):
    run, home, fleet = rotation
    _robots(home, text)
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    for robot in ENCLAVES:
        assert re.search(r'keystore\.gen-\d', os.readlink(fleet / robot / 'opt/robot/keystore')), robot
        assert (fleet / ('%s.restarts' % robot)).read_text().split() == ['restarted'], robot


def _check_bundle_function():
    code = rotation_script().code
    match = re.search(r'^check_bundle\(\) \{\n.*?^\}\n', code, re.S | re.M)
    assert match, 'rotate_certs.sh defines no check_bundle()'
    return match.group(0)


@pytest.mark.parametrize('damage', ['dangling', 'outside', 'foreign_key', 'ca_key', 'mode', 'none'])
def test_bundle_check_rejects_incomplete_or_leaking_bundles(tmp_path, damage):
    shims = tmp_path / 'shims'
    shims.mkdir()
    (shims / 'openssl').write_text(SHIMS['openssl'])
    (shims / 'openssl').chmod(0o755)
    keystore = tmp_path / 'ks'
    make_keystore(keystore)
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    shutil.copytree(keystore / 'public', bundle / 'public', symlinks=True)
    (bundle / 'enclaves').mkdir()
    shutil.copy2(keystore / 'enclaves/governance.p7s', bundle / 'enclaves/governance.p7s')
    enclave = 'fleet/robot_a/driver'
    shutil.copytree(keystore / 'enclaves' / enclave, bundle / 'enclaves' / enclave, symlinks=True)
    (bundle / 'enclaves' / enclave / 'key.pem').chmod(0o600)
    if damage == 'dangling':  # what copying only the enclave directory produces
        (bundle / 'enclaves/governance.p7s').unlink()
    elif damage == 'outside':
        target = bundle / 'enclaves' / enclave / 'identity_ca.cert.pem'
        target.unlink()
        os.symlink(str(keystore / 'public/identity_ca.cert.pem'), target)
    elif damage == 'foreign_key':
        other = bundle / 'enclaves/fleet/robot_b/driver'
        other.mkdir(parents=True)
        (other / 'key.pem').write_text('robot-b key\n')
    elif damage == 'ca_key':
        (bundle / 'public/ca.key.pem').write_text('ca-key\n')
    elif damage == 'mode':
        (bundle / 'enclaves' / enclave / 'key.pem').chmod(0o644)
    body = _check_bundle_function() + 'check_bundle "%s" /%s\n' % (bundle, enclave)
    env = dict(os.environ, PATH='%s:%s' % (shims, os.environ['PATH']))
    result = subprocess.run(['bash', '-c', 'set -euo pipefail\n' + body], env=env,
                            capture_output=True, text=True, timeout=30)
    assert (result.returncode == 0) is (damage == 'none'), (damage, result.stderr)
