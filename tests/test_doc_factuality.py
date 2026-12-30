"""Documentation factuality regression tests.

These pin previously discovered factual errors in the reference documents so
they cannot silently reappear. They are string-level regression checks, not
proof of correctness — see README "Current status" for the scope statement.

Background (found during a real Humble/Nav2 field diagnosis):
- navigation.md presented ``recoveries_server`` / ``nav2_recoveries/`` as the
  CURRENT Humble naming; the rename to ``behavior_server`` /
  ``nav2_behaviors/`` actually happened in the Galactic -> Humble migration,
  so the documented config did not exist on the installed Humble.
- The pre-Galactic ``default_bt_xml_filename`` parameter appeared in a config
  example as if current; Galactic+ uses ``default_nav_to_pose_bt_xml`` and
  the old name is silently ignored.
- Spin/BackUp motion recoveries were presented as a mandatory default; an
  unvalidated +1.57 rad Spin caused an unexpected in-place rotation on a
  quadruped in the field.
"""

import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), '..')
NAVIGATION_MD = os.path.join(ROOT, 'references', 'navigation.md')
TESTING_MD = os.path.join(ROOT, 'references', 'testing.md')
# Detailed tables moved intact out of the selected body; retain all regressions.
PRINCIPLES_MD = os.path.join(ROOT, 'references', 'engineering-principles.md')
NAV2_EXPECTED = os.path.join(ROOT, 'evals', 'expected',
                             'nav2-configuration.md')

# A line that names a legacy identifier must, on the same line, make clear
# that the identifier is legacy (migration notes, rename explanations).
_LEGACY_CONTEXT = re.compile(
    r'pre-Humble|pre-Galactic|Galactic|legacy|renamed', re.IGNORECASE)


def _read(path):
    with open(path, 'r', encoding='utf-8') as fh:
        return fh.read()


def _lines(path):
    return _read(path).splitlines()


def _md_section(path, heading):
    """Extract heading-to-next-heading from a markdown file, ignoring '#'
    lines inside fenced code blocks (bash comments are not headings)."""
    lines = _lines(path)
    start = next(i for i, line in enumerate(lines)
                 if re.match(r'#{1,6} ', line) and heading in line)
    in_fence = False
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith('```'):
            in_fence = not in_fence
        elif not in_fence and re.match(r'#{1,6} ', lines[i]):
            end = i
            break
    return '\n'.join(lines[start:end])


class TestNav2RecoveryNaming:
    """recoveries_server / nav2_recoveries must never be presented as
    current naming — only inside migration/legacy context."""

    def _assert_legacy_context_only(self, path, needles):
        for lineno, line in enumerate(_lines(path), start=1):
            if any(n in line for n in needles):
                assert _LEGACY_CONTEXT.search(line), (
                    f'{os.path.basename(path)}:{lineno} mentions legacy Nav2 '
                    f'recovery naming outside a migration/legacy context: '
                    f'{line.strip()!r}'
                )

    def test_navigation_md(self):
        self._assert_legacy_context_only(
            NAVIGATION_MD, ('recoveries_server', 'nav2_recoveries'))

    def test_detailed_principles(self):
        self._assert_legacy_context_only(
            PRINCIPLES_MD, ('recoveries_server', 'nav2_recoveries'))

    def test_nav2_expected_has_no_legacy_recovery_naming(self):
        content = _read(NAV2_EXPECTED)
        assert 'recoveries_server' not in content
        assert 'nav2_recoveries' not in content

    def test_navigation_md_documents_current_humble_naming(self):
        content = _read(NAVIGATION_MD)
        assert 'behavior_server:' in content, (
            'navigation.md must show a behavior_server config example')
        assert 'nav2_behaviors/Spin' in content, (
            'navigation.md must document the Humble/Iron plugin syntax')


class TestPluginTypeSeparator:
    """Nav2 plugin type strings use `/` on Humble/Iron and `::` on Jazzy+
    (some types like dwb_core::DWBLocalPlanner already used `::` earlier).
    Both syntaxes must stay documented, and each occurrence must sit in the
    right distro context — string presence alone would pass even if the
    syntaxes were attributed to the wrong distros."""

    _WINDOW = 3

    def _occurrence_windows(self, path, needle):
        lines = _lines(path)
        for idx, line in enumerate(lines):
            if needle in line:
                lo = max(0, idx - self._WINDOW)
                hi = min(len(lines), idx + self._WINDOW + 1)
                yield idx + 1, '\n'.join(lines[lo:hi])

    def test_humble_slash_syntax_in_humble_context(self):
        found = False
        for lineno, window in self._occurrence_windows(
                NAVIGATION_MD, 'nav2_behaviors/Spin'):
            found = True
            assert re.search(r'Humble|Iron|older', window, re.IGNORECASE), (
                f'navigation.md:{lineno} shows the / plugin syntax without '
                f'Humble/Iron context'
            )
        assert found, 'navigation.md must document nav2_behaviors/Spin'

    def test_jazzy_double_colon_syntax_in_jazzy_context(self):
        found = False
        for lineno, window in self._occurrence_windows(
                NAVIGATION_MD, 'nav2_behaviors::Spin'):
            found = True
            assert re.search(r'Jazzy|newer', window, re.IGNORECASE), (
                f'navigation.md:{lineno} shows the :: plugin syntax without '
                f'Jazzy+ context'
            )
        assert found, 'navigation.md must document nav2_behaviors::Spin'

    def test_jazzy_expected_uses_modern_plugin_separator(self):
        """The nav2 eval prompt targets Jazzy — its expected answer must use
        the :: types and carry no /-style behavior plugin strings."""
        content = _read(NAV2_EXPECTED)
        assert 'nav2_behaviors::Spin' in content
        assert 'nav2_behaviors/Spin' not in content


class TestBtNavigatorParameter:
    """default_bt_xml_filename is pre-Galactic (a DIFFERENT boundary from
    the recovery rename) and must only appear flagged as such."""

    def test_old_param_only_in_pre_galactic_context(self):
        marker = re.compile(r'pre-Galactic|Foxy', re.IGNORECASE)
        for path in (NAVIGATION_MD, PRINCIPLES_MD, NAV2_EXPECTED):
            for lineno, line in enumerate(_lines(path), start=1):
                if 'default_bt_xml_filename' in line:
                    assert marker.search(line), (
                        f'{os.path.basename(path)}:{lineno} presents the '
                        f'pre-Galactic default_bt_xml_filename without '
                        f'flagging it: {line.strip()!r}'
                    )

    def test_current_param_documented(self):
        for path in (NAVIGATION_MD, NAV2_EXPECTED):
            assert 'default_nav_to_pose_bt_xml' in _read(path), (
                f'{os.path.basename(path)} must document the Galactic+ '
                f'default_nav_to_pose_bt_xml parameter'
            )

    def test_old_default_bt_filename_gone(self):
        """The pre-Galactic default BT filename must not be presented; the
        Humble-era name is navigate_to_pose_w_replanning_and_recovery.xml
        (which does not contain the old token as a substring)."""
        for path in (NAVIGATION_MD, NAV2_EXPECTED):
            assert 'navigate_w_replanning_and_recovery' not in _read(path), (
                f'{os.path.basename(path)} still names the pre-Galactic '
                f'default BT file'
            )


class TestMotionRecoveryGating:
    """Motion recoveries (Spin/BackUp) must not be presented as a mandatory
    default anywhere in the docs or eval fixtures."""

    def test_expected_does_not_mandate_spin_backup(self):
        content = _read(NAV2_EXPECTED)
        assert 'Must configure recovery behaviors: spin' not in content
        assert re.search(r'gate|actuation-free', content), (
            'nav2 expected answer must require safety gating for motion '
            'recoveries'
        )

    def test_navigation_md_keeps_escalation_ladder(self):
        content = _read(NAVIGATION_MD)
        assert 'actuation-free' in content
        assert 'escalation ladder' in content

    def test_costmap_clear_caveat_present(self):
        """Costmap clearing is actuation-free but not automatically safe —
        the re-observation caveat must stay documented."""
        content = _read(NAVIGATION_MD)
        assert re.search(r'can erase \*?real\*? obstacles', content), (
            'navigation.md must keep the costmap-clearing re-observation '
            'caveat'
        )


class TestUseSimTimeExamples:
    """use_sim_time: True examples must always pair with a /clock source
    (ros2 bag play --clock or a simulator); a clockless example hangs
    timer-driven nodes."""

    _WINDOW = 15

    def test_testing_md_sim_time_examples_have_clock_source(self):
        lines = _lines(TESTING_MD)
        for idx, line in enumerate(lines):
            if "'use_sim_time': True" in line:
                lo = max(0, idx - self._WINDOW)
                hi = min(len(lines), idx + self._WINDOW + 1)
                window = '\n'.join(lines[lo:hi])
                assert '--clock' in window, (
                    f'testing.md:{idx + 1} sets use_sim_time without a '
                    f'/clock source nearby'
                )


HARDWARE_MD = os.path.join(ROOT, 'references', 'hardware-interface.md')


class TestDistroMatrix:
    """Row-scoped checks on the engineering-principles.md distro table.

    Deliberately anchored to specific table cells (not global string
    absence) so that changelog prose mentioning an old value never trips
    the check. Pinned errors: Kilted EOL was recorded as Nov 2025 (the release
    list says Dec 2026 and REP 2000 says Nov 2026), Kilted ros2_control was 4.x while
    hardware-interface.md said 5.x, and the pre-Lyrical EventsExecutor was
    labeled stable although it ships in rclcpp::experimental.
    """

    def _distro_table(self):
        lines = _lines(PRINCIPLES_MD)
        header_idx = next(
            i for i, line in enumerate(lines)
            if line.startswith('| Feature') and 'Humble' in line)
        headers = [c.strip() for c in
                   lines[header_idx].strip().strip('|').split('|')]
        rows = {}
        for line in lines[header_idx + 2:]:
            if not line.startswith('|'):
                break
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            rows[cells[0]] = dict(zip(headers[1:], cells[1:]))
        return rows

    def test_table_has_lyrical_column(self):
        rows = self._distro_table()
        assert 'Lyrical (LTS)' in rows['EOL'], (
            'engineering-principles.md distro table must carry a Lyrical (LTS) column')

    def test_kilted_eol_cell_records_the_end_of_life(self):
        # Kilted is past its end of life: the cell says it ended, and the
        # note names the final sync and the notice instead of a planned date.
        cell = self._distro_table()['EOL']['Kilted (non-LTS, EOL)']
        assert cell == 'Ended Nov 30, 2026 (end of life)'
        note = _read(PRINCIPLES_MD).split('**Kilted end of life:**', 1)[1].split('\n\n', 1)[0]
        flat = ' '.join(note.split())
        assert 'Kilted is end of life' in flat
        assert 'completed on November 30, 2026' in flat and 'December 1, 2026' in flat
        assert 'REP 2000 gives "May 2025 - November 2026"' in flat
        assert 'planned' not in flat and 'Confirm the final announcement' not in flat
        assert 'legacy regression target, not a supported distribution' in flat
        ci = ' '.join(_read(os.path.join(ROOT, 'docs', 'ROS_CI.md')).split())
        assert 'Kilted moved from the first group to the second' in ci and 'planned for' not in ci

    def test_distro_table_review_is_enforced_by_the_source_registry(self):
        # A comment date nothing checks is easily missed. The two sources for
        # the EOL row carry the same review date in docs/sources.json, where
        # the weekly Source review and the Release gate fail once it passes.
        import json
        from datetime import date
        text = _read(PRINCIPLES_MD)
        next_review = date.fromisoformat(
            re.search(r'<!-- NEXT_REVIEW: (\d{4}-\d{2}-\d{2}) -->', text).group(1))
        last_updated = date.fromisoformat(
            re.search(r'<!-- LAST_UPDATED: (\d{4}-\d{2}-\d{2}) ', text).group(1))
        eol_checked = date.fromisoformat(
            re.search(r'<!-- EOL_ROW_CHECKED: (\d{4}-\d{2}-\d{2}) ', text).group(1))
        assert last_updated <= eol_checked < next_review
        sources = {entry['id']: entry for entry in json.loads(
            _read(os.path.join(ROOT, 'docs', 'sources.json')))['sources']}
        for key in ('ros2-release-list', 'rep-2000-kilted'):
            entry = sources[key]
            assert 'references/engineering-principles.md' in entry['covers']
            assert date.fromisoformat(entry['reviewed_on']) == eol_checked
            assert next_review <= date.fromisoformat(entry['review_after'])
            assert entry['claims']

    def test_lyrical_eol_cell_is_may_2031(self):
        assert self._distro_table()['EOL']['Lyrical (LTS)'] == 'May 2031'

    def test_lyrical_ubuntu_cell_is_26_04(self):
        assert self._distro_table()['Ubuntu']['Lyrical (LTS)'] == '26.04'

    def test_ros2_control_versions_per_distro(self):
        row = self._distro_table()['ros2_control interface']
        assert row['Kilted (non-LTS, EOL)'] == '5.x'
        assert '6.x' in row['Lyrical (LTS)']

    def test_events_executor_cells(self):
        row = self._distro_table()['EventsExecutor']
        assert 'Experimental' in row['Kilted (non-LTS, EOL)']
        assert 'EventsCBGExecutor' in row['Lyrical (LTS)']

    def test_hardware_interface_agrees_on_kilted_5x(self):
        content = _read(HARDWARE_MD)
        assert re.search(r'Kilted \(5\.x\)', content), (
            'hardware-interface.md distro comparison must keep Kilted at '
            '5.x, matching the engineering-principles.md table')


class TestCallbackGroupRule:
    """Service-from-callback semantics: synchronous waiting deadlocks a
    MutuallyExclusiveCallbackGroup; registering a response callback and
    returning is safe even in the same group. Pinned error: an anti-pattern
    row claimed the pattern 'Deadlocks even with async', prescribing group
    surgery where none was needed."""

    def _skill_table_row(self, needle):
        for line in _lines(PRINCIPLES_MD):
            if line.startswith('|') and needle in line:
                return line
        raise AssertionError(
            f'no engineering-principles.md table row containing {needle!r}')

    def test_service_future_row_states_async_is_safe(self):
        row = self._skill_table_row('service future')
        assert 'safe even in the same group' in row
        assert 'Deadlocks even with async' not in row

    def test_principle_bullet_distinguishes_sync_wait(self):
        lines = _lines(PRINCIPLES_MD)
        start = next(i for i, line in enumerate(lines)
                     if 'Calling a service from a callback' in line)
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].startswith('- ') or not lines[i].strip()),
                   len(lines))
        block = '\n'.join(lines[start:end])
        assert 'returns without waiting' in block
        assert 'add_done_callback' in block
        assert 'must** be in a separate' not in block


COMMUNICATION_MD = os.path.join(ROOT, 'references', 'communication.md')


class TestDefaultRmwVendor:
    """Fast DDS (rmw_fastrtps_cpp) is the default RMW on every current
    release; only Galactic defaulted to CycloneDDS. Pinned errors: a
    section heading called CycloneDDS the 'default vendor' and the vendor
    table credited CycloneDDS as default for Humble+."""

    def test_cyclonedds_heading_not_called_default(self):
        for lineno, line in enumerate(_lines(COMMUNICATION_MD), start=1):
            if line.startswith('#') and 'CycloneDDS tuning' in line:
                assert 'default vendor' not in line, (
                    f'communication.md:{lineno} still titles CycloneDDS as '
                    f'the default vendor'
                )
                return
        raise AssertionError('CycloneDDS tuning section heading not found')

    def test_vendor_table_default_row(self):
        row = next((line for line in _lines(COMMUNICATION_MD)
                    if line.startswith('|') and 'Default RMW' in line),
                   None)
        assert row is not None, 'vendor table must keep a Default RMW row'
        cells = [c.strip() for c in row.strip().strip('|').split('|')]
        # Column order: Aspect | CycloneDDS | FastDDS | Connext | Zenoh
        assert 'Galactic' in cells[1], (
            f'CycloneDDS default cell must say Galactic only: {cells[1]!r}')
        assert 'Default' in cells[2], (
            f'FastDDS cell must carry the Default marker: {cells[2]!r}')

    def test_vendor_table_separates_support_tier(self):
        """Default-RMW status and ROS support tier are different facts and
        must live in separate rows (the old combined row put Connext's
        Tier 2 in the default column)."""
        assert any(line.startswith('|') and 'ROS support tier' in line
                   for line in _lines(COMMUNICATION_MD))

    def test_default_rmw_stated_in_dds_section(self):
        content = _read(COMMUNICATION_MD)
        assert 'rmw_fastrtps_cpp' in content


class TestZeroCopyClaims:
    """Copy avoidance is conditional, split across three mechanisms
    (rclcpp intra-process, loaned messages/SHM, separate-process DDS).
    Pinned error: engineering-principles.md called separate-process intra-host DDS
    'zero-overhead' and presented intra-process transfer as unconditionally
    zero-copy."""

    def test_detailed_principles_only_negates_zero_overhead(self):
        """'zero-overhead' may appear only in its negation."""
        for lineno, line in enumerate(_lines(PRINCIPLES_MD), start=1):
            plain = line.replace('**', '')
            idx = 0
            while True:
                idx = plain.find('zero-overhead', idx)
                if idx == -1:
                    break
                assert plain[max(0, idx - 4):idx] == 'not ', (
                    f'engineering-principles.md:{lineno} asserts zero-overhead positively: '
                    f'{line.strip()!r}'
                )
                idx += 1

    def test_detailed_principles_states_dds_is_not_zero_overhead(self):
        assert 'not zero-overhead' in _read(PRINCIPLES_MD).replace('**', '')

    def test_nodes_executors_lists_three_mechanisms(self):
        content = _read(os.path.join(ROOT, 'references',
                                     'nodes-executors.md'))
        assert 'Loaned messages' in content
        assert 'standard DDS transport' in content
        assert 'subscriber count' in content.lower()

    def test_interprocess_copy_avoidance_not_absolutized(self):
        """Vendor SHM/PSMX and loaned messages CAN avoid copies across
        processes when their preconditions hold — the docs must not claim
        inter-process is 'never' zero-copy (pinned overcorrection)."""
        for path in (PRINCIPLES_MD,
                     os.path.join(ROOT, 'references', 'nodes-executors.md')):
            content = _read(path)
            assert 'never zero-overhead' not in content, path
            assert 'never zero-copy' not in content, path


class TestCrashSafetyFraming:
    """Destructors are best-effort cleanup, not crash safety: they never
    run on SIGKILL/power loss and are not guaranteed on segfaults. Crash
    safety lives downstream (command timeout, heartbeat/watchdog, hardware
    e-stop). Pinned error: pitfall 8 and the shutdown anti-pattern row
    presented on_deactivate + destructor as the fix for crashes, and
    hardware-interface.md called the destructor a crash safety net."""

    def _skill_row(self, needle):
        for line in _lines(PRINCIPLES_MD):
            if line.startswith('|') and needle in line:
                return line
        raise AssertionError(f'no engineering-principles.md table row containing {needle!r}')

    def test_pitfall_8_requires_downstream_failsafes(self):
        row = self._skill_row('Treating process-side cleanup')
        assert 'best-effort' in row
        assert re.search(r'watchdog|timeout', row)
        assert 'when the node crashes | Send zero-command' not in row

    def test_shutdown_antipattern_row_points_downstream(self):
        row = self._skill_row('No safe command on shutdown')
        assert 'best-effort' in row
        assert re.search(r'watchdog|timeout', row)
        assert 'safety-estop' in row

    def test_hardware_interface_destructor_not_a_safety_net(self):
        content = _read(HARDWARE_MD)
        assert 'NOT a crash safety net' in content
        assert 'destructor does not run' in content
        assert 'not guaranteed' in content
        assert 'safety-estop' in content


class TestBlockingWaitSemantics:
    """Blocking-wait examples must be split by client library. Pinned
    error: rclpy's Future.result() was listed as a synchronous wait — it
    does not block; it immediately returns whatever result is stored."""

    def _callback_bullet(self):
        lines = _lines(PRINCIPLES_MD)
        start = next(i for i, line in enumerate(lines)
                     if 'Calling a service from a callback' in line)
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].startswith('- ') or not lines[i].strip()),
                   len(lines))
        # Normalize hard-wrapped prose so phrase assertions are not broken
        # by line-wrap positions.
        return ' '.join('\n'.join(lines[start:end]).split())

    def test_rclpy_future_result_not_listed_as_blocking(self):
        block = self._callback_bullet()
        assert 'does not block' in block, (
            'the bullet must state that rclpy future.result() does not '
            'block')
        assert 'future.done()' in block

    def test_rclcpp_get_qualified_to_incomplete_futures(self):
        """future.get() is only a deadlock when called on a not-yet-complete
        future from the initiating callback; inside the response callback
        the future is complete and get() is safe (the examples use it)."""
        block = self._callback_bullet()
        assert 'not-yet-complete' in block
        assert '`get()`' in block
        assert 'response callback' in block


class TestKillTestSafetyConditions:
    """The kill -9 failsafe verification moves a real robot if the
    failsafe is broken; the instruction must carry its safety
    preconditions inline, not in another file."""

    def test_kill_test_paragraph_carries_safety_conditions(self):
        lines = _lines(HARDWARE_MD)
        idx = next(i for i, line in enumerate(lines) if 'kill -9' in line)
        window = '\n'.join(lines[max(0, idx - 3):idx + 10])
        for needle in ('never an automated', 'simulation', 'e-stop',
                       'torque limits'):
            assert needle in window, (
                f'kill-test instructions missing inline safety condition: '
                f'{needle!r}'
            )


SAFETY_ESTOP_MD = os.path.join(ROOT, 'references', 'safety-estop.md')


class TestFaultInjectionSafetyConsistency:
    """Fault injection and spoof tests on a real robot are operator-approved
    tests on a physically restrained platform, never unattended CI or an
    agent action. Pinned errors: the stop-path checklist said to automate
    items 1-6 'in CI-on-robot', and the SROS2 isolation check said 'Test
    this as part of CI-on-robot' — both contradicting hardware-interface.md.

    Scoped to the two sections that instruct hardware tests (heading to
    next heading), not a global string ban: conditional mentions of
    CI-on-robot elsewhere (e.g. 'do NOT run this in CI-on-robot') must stay
    legal."""

    def _section(self, heading):
        return _md_section(SAFETY_ESTOP_MD, heading)

    def test_isolation_check_requires_safety_conditions(self):
        section = _flat(self._section('Verify the isolation'))
        assert 'Test this as part of CI-on-robot' not in section
        # HIL can actuate real hardware; it is not automatically an isolated
        # simulation. Pin the actuation boundary as well as operator safeguards.
        for needle in ('actuation disconnected', 'HIL as physical',
                       'operator-approved', 'restrained',
                       'unattended CI', 'AI agent'):
            assert needle in section, (
                f'isolation-check section missing safety condition: '
                f'{needle!r}'
            )

    def test_stop_path_checklist_requires_safety_conditions(self):
        section = self._section('Stop-path checklist')
        assert 'Test this as part of CI-on-robot' not in section
        for needle in ('operator approval', 'physically restrained',
                       'unattended CI', 'AI agent'):
            assert needle in section, (
                f'stop-path checklist section missing safety condition: '
                f'{needle!r}'
            )


RUNTIME_PROVENANCE_MD = os.path.join(ROOT, 'references',
                                     'runtime-provenance.md')


def _flat(text):
    """Collapse whitespace so prose assertions survive hard wrapping.

    Reference files wrap at ~76 columns, so any asserted phrase longer than
    a few words straddles a newline. Without this, a test fails when a
    sentence is re-wrapped rather than when its meaning changes.
    """
    return ' '.join(text.split())


def _skill_row(needle):
    """The single engineering-principles.md table row containing `needle`.

    Row-scoped rather than whole-file: a global ban on a corrected phrase
    would also outlaw the migration note or test docstring that explains
    why the phrase was wrong.
    """
    rows = [line for line in _lines(PRINCIPLES_MD)
            if line.startswith('|') and needle in line]
    assert rows, f'no engineering-principles.md table row containing {needle!r}'
    assert len(rows) == 1, (
        f'{needle!r} matches {len(rows)} engineering-principles.md rows; tighten the needle')
    return rows[0]


class TestExecutorAntiPatternWording:
    """`spin(node)` creates an executor for that node only; other locally
    created nodes not added to another spinning executor get no
    executor-driven callbacks. Pinned errors: the row called this 'Starves
    other nodes' (a scheduling problem, sending readers to
    MultiThreadedExecutor as if concurrency were missing), and the first
    correction overshot to 'never spin at all', which is false for a node
    already added to another executor or spun on its own thread."""

    NEEDLE = 'in `main()` for a multi-node process'

    def test_row_does_not_claim_starvation(self):
        assert 'Starves other nodes' not in _skill_row(self.NEEDLE)

    def test_row_scopes_the_claim_to_unadded_nodes(self):
        row = _skill_row(self.NEEDLE)
        assert 'that node only' in row
        assert 'not added to another spinning executor' in _flat(row), (
            'the row must not claim other nodes never spin unconditionally')
        assert 'never spin at all' not in row

    def test_row_prescribes_one_executor(self):
        assert 'one executor' in _skill_row(self.NEEDLE)


class TestConstructorPublishQualified:
    """Publishing in a constructor is correct for TRANSIENT_LOCAL state
    intentionally retained for late joiners. Pinned overcorrection: a
    blanket 'Publishing in constructor' anti-pattern that forbade the
    pattern instead of the assumption behind it. The retained-sample
    precondition (live publisher, compatible subscriber QoS) must stay
    stated, so the exception is not read as a guarantee."""

    NEEDLE = 'one-shot VOLATILE message in the constructor'

    def test_row_targets_the_delivery_assumption(self):
        row = _skill_row(self.NEEDLE)
        assert 'VOLATILE' in row
        assert 'TRANSIENT_LOCAL' in row

    def test_row_keeps_the_retained_sample_precondition(self):
        row = _skill_row(self.NEEDLE)
        assert 'live publisher' in row
        assert 'compatible' in row


class TestCiCacheInvalidation:
    """build/ and install/ caches can serve artifacts whose sources were
    deleted, so CI links and tests code that no longer exists. Pinned
    errors: both engineering-principles.md Principle 10 and testing.md's CI section
    recommended caching build/ and install/ with no invalidation
    conditions; a first correction then called ccache and apt layers safe
    'unconditionally', which they are not.

    Scoped to the Principle 10 block and the named CI section — a global
    search would pass on an unrelated mention elsewhere in the file."""

    def _principle_10_block(self):
        lines = _lines(PRINCIPLES_MD)
        start = next(i for i, line in enumerate(lines)
                     if line.startswith('### ') and 'Build and CI hygiene'
                     in line)
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].startswith('### ')), len(lines))
        return '\n'.join(lines[start:end])

    def test_principle_10_conditions_the_build_install_cache(self):
        block = self._principle_10_block()
        assert 'Do not cache `build/`/`install/` by default' in _flat(block)
        assert 'restore-keys' in block, (
            'Principle 10 must warn against partial cache restores')
        for needle in ('toolchain', 'dependency resolution', 'source tree'):
            assert needle in block, (
                f'Principle 10 cache key missing input: {needle!r}')

    def test_principle_10_does_not_call_any_cache_unconditionally_safe(self):
        block = self._principle_10_block()
        assert 'freely' not in block and 'unconditionally' not in block, (
            'no cache layer is safe unconditionally — apt/rosdep layers go '
            'stale with distro and package-index state')

    def test_testing_md_conditions_the_build_install_cache(self):
        section = _md_section(TESTING_MD, 'Key CI practices')
        assert 'restore-keys' in section
        assert re.search(r'ccache', section)
        assert 'no longer in the repository' in _flat(section), (
            'testing.md must state the stale-artifact failure mode')

    def test_testing_md_does_not_call_any_cache_unconditionally_safe(self):
        """Same rule as Principle 10, pinned on the reference file too: an
        apt/rosdep or base-image layer also goes stale with the distro,
        package index, dependency declarations, and moving tags."""
        section = _flat(_md_section(TESTING_MD, 'Key CI practices'))
        for absolute in ('freely', 'cannot serve', 'unconditionally'):
            assert absolute not in section, (
                f'testing.md cache guidance is absolute again: '
                f'{absolute!r} — no cache layer is safe without explicit '
                f'invalidation inputs')
        assert 'not automatically fresh' in section, (
            'testing.md must say dependency layers are not automatically '
            'fresh')


class TestVerificationLevels:
    """"Tests pass" and "safe to drive" are different levels of evidence.
    The canonical ladder lives in testing.md; other entries route to it.
    Order matters: a shuffled or duplicated ladder is a structural defect."""

    def _skill_ladder_rows(self):
        section = _md_section(TESTING_MD, 'Verification levels')
        return re.findall(r'^\| \*\*(L\d)\*\*', section, re.M)

    def test_canonical_ladder_is_ordered_and_unique(self):
        rows = self._skill_ladder_rows()
        expected = [f'L{i}' for i in range(7)]
        assert rows == expected, (
            f'testing.md verification ladder must be L0..L6 in order, got '
            f'{rows}')

    def test_detailed_principles_routes_to_canonical_ladder(self):
        section = _md_section(PRINCIPLES_MD, 'Verification levels')
        assert '(testing.md#11-verification-levels)' in section

    def test_testing_md_expands_every_level_in_order(self):
        section = _md_section(TESTING_MD, 'Verification levels')
        levels = re.findall(r'\*\*(L\d)\*\*', section)
        assert levels[:7] == [f'L{i}' for i in range(7)], (
            f'testing.md must expand L0..L6 in order, got {levels[:7]}')
        assert 'Does NOT prove' in section, (
            'each level must state what it does not prove')


class TestEndToEndStopVerification:
    """A zero command on a topic is not a stopped robot: the driver may
    discard it, the vendor call may fail, or a competing publisher may
    overwrite it. All four links stay documented together, and the hardware
    link carries measurable criteria — "the feedback got smaller" passes an
    unquantified check while the robot is still moving."""

    def _section(self):
        """Prose section plus its criteria subsection.

        `_md_section` stops at the next heading of any level, so the
        'Acceptance criteria' subsection would otherwise fall outside the
        block that documents the links it quantifies.
        """
        return '\n'.join((
            _md_section(SAFETY_ESTOP_MD,
                        'Zero on a topic is not a stopped robot'),
            self._acceptance_criteria(),
        ))

    def test_all_four_links_documented(self):
        section = _flat(self._section())
        for needle in ('Command ownership matches the declared architecture',
                       'single-arbiter invariant',
                       'explicit stop', 'return code', 'encoder'):
            assert needle in section, (
                f'stop-verification section missing link evidence: '
                f'{needle!r}')

    def test_publisher_count_is_tied_to_declared_architecture(self):
        """Pinned overreach: "publisher count must be exactly 1" stated as a
        universal law. Redundant and hot-standby designs exist; the rule is
        that observation matches the *declared* ownership architecture, with
        the single-arbiter invariant called out as this guide's default."""
        section = _flat(self._section())
        assert 'match the command-ownership architecture you declared' in (
            section)
        assert ('more than one active driver-facing command publisher is a '
                'failure' in section)

    def _acceptance_criteria(self):
        """The criteria live in their own subsection, so read that — and
        confirm the heading is unique first, since `_md_section` matches on
        a substring and would silently pick the wrong block if a second
        'Acceptance criteria' heading were ever added."""
        headings = [line for line in _lines(SAFETY_ESTOP_MD)
                    if re.match(r'^#+ Acceptance criteria\s*$', line)]
        assert len(headings) == 1, (
            f'expected exactly one "Acceptance criteria" heading in '
            f'safety-estop.md, found {len(headings)}')
        return _md_section(SAFETY_ESTOP_MD, 'Acceptance criteria')

    def test_hardware_link_has_measurable_criteria(self):
        section = self._acceptance_criteria()
        for symbol in ('t0', 'T_send', 'T_ack', 'epsilon_stop', 'T_stop',
                       'T_hold'):
            assert symbol in section, (
                f'acceptance criteria missing {symbol!r} — without times and '
                f'tolerances "verified" is not reproducible')
        assert 'measured per' in _flat(section).lower(), (
            'the thresholds must be measured and recorded per platform')

    def test_local_return_is_not_remote_acceptance(self):
        """A successful SDK return commonly means "enqueued locally" or
        "socket write succeeded", not that the device received or applied
        the command. Pinned overclaim: submission and acceptance evidence
        were listed as interchangeable proof of transport success."""
        section = _flat(self._acceptance_criteria())
        assert 'submission evidence only' in section, (
            'a successful local return must be labelled submission evidence')
        for needle in ('acknowledgement', 'echoed sequence number'):
            assert needle in section, (
                f'remote-acceptance evidence missing: {needle!r}')
        assert 'no acknowledgement' in section, (
            'protocols without an acknowledgement must be handled — state '
            'that remote acceptance was not directly verified')
        assert 'must not be relabeled' in section, (
            'downstream hardware response must not be relabeled as a '
            'protocol acknowledgement')

    def test_sros2_claim_separates_observe_constrain_verify(self):
        section = self._section()
        for needle in ('observe', 'constrain', 'verify that'):
            assert needle in section.lower(), (
                f'stop section must distinguish {needle!r} — an unenforced '
                f'policy looks identical to an enforced one')
        assert 'point-in-time' in section, (
            'publisher-count observation must be marked point-in-time')

    def test_detailed_principles_pitfall_covers_the_topic_level_illusion(self):
        row = _skill_row('the robot stopped')
        assert 'safety-estop' in row

    def test_detailed_principles_summary_matches_the_detailed_chain(self):
        """The always-loaded summary must not re-merge what the reference
        file separates. Pinned error: Principle 12 and pitfall 15 said the
        vendor "call returns success" / "call succeeded", equating a local
        return with remote acceptance in exactly the sentence most readers
        will see."""
        content = _flat(_read(PRINCIPLES_MD))
        for merged in ('that call returns success', 'call succeeded'):
            assert merged not in content, (
                f'engineering-principles.md still equates a local return with acceptance: '
                f'{merged!r}')
        assert 'local submission plus any available remote-acceptance' in (
            content), 'Principle 12 must carry the split summary'
        assert 'submission/acceptance evidence' in _skill_row(
            'the robot stopped')


class TestTfAuthorityLimitation:
    """ROS 2 has no per-transform publisher identity: TransformListener
    stores the literal 'Authority undetectable', so view_frames/tf2_monitor
    cannot name a broadcaster. The replacement must not overshoot either:
    `ros2 topic info /tf -v` lists publisher endpoints, which is not the
    same as attributing an individual parent-child edge to one of them."""

    def _tf_section(self):
        return _md_section(RUNTIME_PROVENANCE_MD, 'TF provenance')

    def test_provenance_states_the_limitation(self):
        section = self._tf_section()
        assert 'Authority undetectable' in section
        assert 'ros2 topic info /tf -v' in section, (
            'runtime-provenance.md must give the working alternative')

    def test_topic_info_is_not_sold_as_edge_attribution(self):
        section = self._tf_section()
        assert 'does not by itself attribute' in _flat(section), (
            'the /tf endpoint listing must not be presented as per-edge '
            'broadcaster attribution')

    def test_tf_duplicate_semantics_match_ros2_tf2(self):
        # Replaces the old 'clue, not proof' pin, which required the ROS 1
        # TF_REPEATED_DATA warning to be presented as a ROS 2 signal. Every TF_*
        # token a reference names must be one ROS 2 tf2 prints, unless the same
        # sentence says it is ROS 1; the duplicate-sample behaviour must match the
        # cache model in TestTfCacheModel5a.
        bad = [(name, token) for name, token, sentence in _tf_token_sentences()
               if token not in ROS2_TF_TOKENS and 'ROS 1' not in sentence]
        assert not bad, bad
        claims = _tf_duplicate_claims(self._tf_section())
        assert claims == _tf_cache_model_duplicates(), claims

    def test_principles_row18_has_no_ros1_warning(self):
        row = _skill_row('Checking that a TF chain connects')
        assert not (set(re.findall(r'\bTF_[A-Z_]+\b', row)) - ROS2_TF_TOKENS)

    def test_freshness_is_checked_separately(self):
        assert 'tf2_monitor' in self._tf_section()


class TestProvenanceProofBoundaries:
    """`ros2 pkg prefix` and a fresh `python3 -c` import describe the shell
    that runs them, not an already-running node. Pinned error: both were
    filed under "which files did this process load", which is the exact
    overclaim this file exists to prevent."""

    def test_shell_and_process_sections_are_separate(self):
        content = _read(RUNTIME_PROVENANCE_MD)
        for heading in ('## 1. What the current shell resolves',
                        '## 2. What the running process actually inherited',
                        '## 3. Comparing the two'):
            assert heading in content, f'missing section: {heading!r}'

    def test_shell_section_states_what_it_cannot_prove(self):
        section = _md_section(RUNTIME_PROVENANCE_MD,
                              'What the current shell resolves')
        assert '**Does not prove:**' in section
        assert 'already-running process' in _flat(section)

    def test_process_section_flags_interpreter_and_namespace_limits(self):
        section = _md_section(RUNTIME_PROVENANCE_MD,
                              'What the running process actually inherited')
        assert 'interpreter for Python nodes' in _flat(section), (
            '/proc/<pid>/exe resolves to the interpreter, not the script')
        assert 'not 1:1' in section, (
            'node names and PIDs are not 1:1 — component containers and '
            'duplicate node names')
        assert 'namespace-scoped' in section, (
            '/proc inspection is Linux-only and PID-namespace-scoped')

    def test_checklist_carries_the_whole_file_limits(self):
        section = _md_section(RUNTIME_PROVENANCE_MD, 'Provenance checklist')
        for needle in ('not 1:1', 'PID-namespace-scoped', 'Point-in-time'):
            assert needle in section, (
                f'provenance checklist missing global limit: {needle!r}')


SYSTEM_DIAGNOSTICS_MD = os.path.join(ROOT, 'references',
                                     'system-diagnostics.md')


class TestBagSplittingIsNotRetention:
    """`--max-bag-duration` starts a new file every N seconds and keeps
    every previous one; it does not delete anything or bound disk use.
    Pinned error: it was presented as a "rolling bag", which on a robot
    ends as a full disk rather than a bounded recording."""

    def test_splitting_is_distinguished_from_retention(self):
        content = _flat(_read(SYSTEM_DIAGNOSTICS_MD))
        assert 'does not bound total disk use' in content
        assert 'Do not assume splitting is retention' in content

    def test_retention_option_is_version_checked_not_asserted(self):
        """Circular-retention flags arrived later in rosbag2's history, so
        the doc must send readers to --help on the installed version rather
        than promising a flag exists."""
        content = _flat(_read(SYSTEM_DIAGNOSTICS_MD))
        assert 'ros2 bag record --help' in content, (
            'retention options must be checked against the installed '
            'version (Principle 11), not asserted per distro')

    def test_failure_table_no_longer_calls_it_a_rolling_bag(self):
        section = _flat(_md_section(SYSTEM_DIAGNOSTICS_MD,
                                    'Common failures and fixes'))
        assert 'Rolling bag of the chain' not in section


class TestNoDefinedCommandPriority:
    """Multiple publishers on a command topic is a real hazard, but "last
    writer wins" describes a rule the middleware does not define. Pinned
    overclaim: the actuator "follows whichever arrived last", which reads
    as deterministic arbitration where there is none."""

    def test_safety_estop_states_there_is_no_defined_priority(self):
        section = _flat(_md_section(
            SAFETY_ESTOP_MD, 'Zero on a topic is not a stopped robot'))
        assert 'no defined command priority' in section
        assert 'arrived last' not in section
        assert 'processing timing' in section

    def test_navigation_matches(self):
        content = _flat(_read(NAVIGATION_MD))
        assert 'no defined command priority on the topic' in content
        assert 'last-writer-wins' not in content

    def test_safety_failure_table_does_not_claim_last_writer_wins(self):
        """The failures table is where the old phrasing survived a first
        pass: the prose section was corrected while the table still said
        "last writer wins at 20 Hz"."""
        section = _flat(_md_section(
            SAFETY_ESTOP_MD, 'Common failures and fixes'))
        assert 'last writer wins' not in section.lower()

    def test_runtime_provenance_states_no_defined_priority(self):
        section = _flat(_md_section(
            RUNTIME_PROVENANCE_MD, 'Who actually publishes this topic?'))
        assert 'last-writer-wins' not in section.lower()
        assert 'no defined command priority' in section.lower()


class TestSmootherDeadbandPitfallIsGeneric:
    """Upstream nav2_velocity_smoother assigns last_cmd_ from the
    rate-limited value BEFORE applying deadband_velocities_ (verified on
    humble and main), so the ramp still accumulates. The pitfall is about
    hand-rolled/open-loop smoothers and must not be written as an upstream
    defect."""

    def test_navigation_md_credits_upstream_ordering(self):
        content = _read(NAVIGATION_MD)
        assert 'last_cmd_' in content
        assert re.search(
            r'before.{0,40}`?deadband_velocities_`?', content), (
            'navigation.md must state that last_cmd_ is assigned before the '
            'deadband is applied')

    def test_pitfall_row_does_not_blame_upstream_nav2(self):
        row = _skill_row("open-loop smoother's feedback path")
        assert 'nav2_velocity_smoother' in row and 'before' in row, (
            'the row must cite upstream ordering as the correct reference')
        lowered = row.lower()
        for wrong in ('nav2 bug', 'nav2 defect', 'nav2 issue'):
            assert wrong not in lowered, (
                f'the deadband row must not describe upstream nav2 as '
                f'defective: {wrong!r}')


class TestDistroDetectionOrder:
    """Detection comes before asking, and the latest-LTS default applies to
    greenfield projects only. Pinned error: Principle 1 told the agent to
    default to the latest LTS whenever the user did not specify, which pulls
    APIs an existing workspace does not have. Conflicting evidence must be
    reported rather than silently resolved — the shell's sourced distro and
    the workspace's build pin answer different questions."""

    def _principle_1_block(self):
        lines = _lines(PRINCIPLES_MD)
        start = next(i for i, line in enumerate(lines)
                     if line.startswith('### ') and 'Distro awareness' in line)
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].startswith('### ')), len(lines))
        return '\n'.join(lines[start:end])

    def test_detection_precedes_asking(self):
        block = self._principle_1_block()
        assert 'echo $ROS_DISTRO' in block
        assert block.index('echo $ROS_DISTRO') < block.index('Ask the user'), (
            'environment detection must come before asking the user')

    def test_latest_lts_default_is_greenfield_only(self):
        block = self._principle_1_block()
        assert 'Greenfield only' in block
        assert 'Never resolve an *existing* workspace to the newest LTS' in (
            _flat(block))

    def test_conflicting_evidence_is_reported_not_resolved(self):
        block = self._principle_1_block()
        assert 'Conflict rule' in block
        assert 'select neither silently' in _flat(block)
        assert 'inventory evidence' in block, (
            'ls /opt/ros lists what is installed; it is not a selection')


class TestQosDefaultsAreStartingPoints:
    """The QoS table matches rmw_qos_profile_sensor_data, but a preset is a
    starting point, not a verdict — and QoS compatibility says nothing about
    whether the delivered data is timely or safe to act on."""

    def _principle_6_block(self):
        lines = _lines(PRINCIPLES_MD)
        start = next(i for i, line in enumerate(lines)
                     if line.startswith('### ') and 'Quality of Service' in
                     line)
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].startswith('### ')), len(lines))
        return '\n'.join(lines[start:end])

    def test_table_is_marked_as_starting_points(self):
        block = self._principle_6_block()
        assert 'starting points, not verdicts' in _flat(block)

    def test_reliable_sensor_case_is_allowed(self):
        block = self._principle_6_block()
        assert 'RELIABLE' in block and 'safety' in block.lower(), (
            'the table must allow RELIABLE for sensor data on a safety path')

    def test_compatibility_is_not_validity(self):
        block = self._principle_6_block()
        assert 'compatibility alone does not prove' in _flat(block)


class TestLifecycleDefaultHasExceptions:
    """Lifecycle stays the default for resource-owning nodes, but the rule
    was absolute. Plain nodes are correct in named cases, and lifecycle has
    a cost — a manager plus new transition-failure states."""

    def _principle_9_block(self):
        lines = _lines(PRINCIPLES_MD)
        start = next(i for i, line in enumerate(lines)
                     if line.startswith('### ') and 'Lifecycle-first' in line)
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].startswith('### ')), len(lines))
        return '\n'.join(lines[start:end])

    def test_plain_node_exceptions_are_named(self):
        block = self._principle_9_block()
        assert 'A plain node is the right call' in _flat(block)
        for needle in ('outer supervisor', 'third-party', 'micro-ROS'):
            assert needle in block, (
                f'lifecycle exception missing case: {needle!r}')

    def test_lifecycle_cost_is_stated(self):
        block = self._principle_9_block()
        assert 'not free' in _flat(block)
        assert 'transition-failure' in _flat(block)


class TestAiPitfallTableGrowth:
    """The pitfall table is the skill's accumulated failure memory; rows are
    append-only and numbered sequentially. This pins the field-review batch
    (15-22) so a future edit cannot quietly drop them.

    Counted inside the AI-pitfalls section only — other tables in engineering-principles.md
    also start rows with a digit, and a whole-file count would drift with
    any of them."""

    _EXPECTED_MINIMUM = 22

    def _pitfall_section(self):
        return _md_section(PRINCIPLES_MD, 'AI pitfalls')

    def _pitfall_numbers(self):
        return [int(n) for n in
                re.findall(r'^\|\s*(\d+)\s*\|', self._pitfall_section(),
                           re.M)]

    def test_rows_are_sequential_and_complete(self):
        numbers = self._pitfall_numbers()
        assert numbers, 'no numbered pitfall rows found in the AI section'
        assert numbers == list(range(1, len(numbers) + 1)), (
            f'pitfall numbering must be sequential from 1: {numbers}')
        assert len(numbers) >= self._EXPECTED_MINIMUM, (
            f'pitfall table shrank below {self._EXPECTED_MINIMUM} rows')

    def test_field_review_pitfalls_present(self):
        section = self._pitfall_section()
        for needle in ('the robot stopped',
                       'assuming that is what runs',
                       'array-field semantics',
                       'TF chain connects',
                       'hardware verification',
                       'actuation-onset threshold',
                       "open-loop smoother's feedback path",
                       'stale daemon cache'):
            assert needle in section, (
                f'engineering-principles.md pitfall table missing: {needle!r}')


REALTIME_MD = os.path.join(ROOT, 'references', 'realtime.md')


class TestCyclictestProcedureSingleSource:
    """realtime.md defines ONE cyclictest measurement procedure (in the
    Benchmark reference numbers section); the tail-latency section
    references it instead of carrying a second recipe. Pinned error: the
    tail-latency section kept an older command (-l 100000, -h 400 — a
    histogram ceiling that overflows non-RT spikes) and a 'sort histogram'
    analysis that conflicted with the cumulative-count readout."""

    def test_tail_latency_section_references_the_procedure(self):
        section = _md_section(REALTIME_MD, 'Tail latency')
        assert '(#benchmark-reference-numbers)' in section, (
            'tail-latency section must link to the single measurement '
            'procedure')
        for stale in ('sort histogram', '-h 400', '-l 100000',
                      'sudo cyclictest'):
            assert stale not in section, (
                f'tail-latency section must not carry its own recipe: '
                f'{stale!r}'
            )

    def test_benchmark_section_keeps_the_procedure(self):
        section = _md_section(REALTIME_MD, 'Benchmark reference numbers')
        for needle in ('-D 10m', '-h 20000', 'cumulative'):
            assert needle in section, (
                f'benchmark procedure missing element: {needle!r}')
        assert re.search(r'overflows?', section), (
            'benchmark procedure must keep the overflow rerun note')


SECURITY_MD = os.path.join(ROOT, 'references', 'security.md')
MESSAGE_TYPES_MD = os.path.join(ROOT, 'references', 'message-types.md')
DEPLOYMENT_MD = os.path.join(ROOT, 'references', 'deployment.md')


class TestSros2ParticipantAndRotationFacts:
    """Pin source-reviewed SROS2 facts without treating prose as runtime proof."""

    def test_security_identity_is_participant_context_scoped(self):
        content = _flat(_read(SECURITY_MD))
        for needle in ('DomainParticipant', 'ROS context',
                       'does not have to equal a node name'):
            assert needle in content
        for stale in ('Mutual TLS authentication',
                      'each node gets its own enclave',
                      'defeats access control'):
            assert stale not in content

    def test_permissive_is_not_an_authorization_test_recipe(self):
        for path in (SECURITY_MD, DEPLOYMENT_MD):
            content = _read(path)
            assert 'export ROS_SECURITY_STRATEGY=Permissive' not in content
            assert 'access-control test' in content or (
                'cannot validate that an access-control denial works' in content)

    def test_rotation_reissues_only_in_staging(self):
        section = _md_section(SECURITY_MD, 'Certificate rotation at fleet scale')
        remove = 'rm -f -- "$staged/cert.pem" "$staged/key.pem"'
        create = 'ros2 security create_enclave "$STAGING" "$enclave"'
        assert remove in section and create in section
        assert section.index(remove) < section.index(create)
        assert 'create_enclave "$KEYSTORE" "$enclave"' not in section
        for evidence in ('old_serial', 'new_serial', 'old_end', 'new_end',
                         'openssl verify'):
            assert evidence in section

    def test_certificate_lifetime_and_signing_key_match_upstream(self):
        content = _read(SECURITY_MD)
        assert '3,650-day' in content
        assert '~2000-day' not in content
        signing = _md_section(SECURITY_MD, 'Signing and validating policy files')
        assert 'private/permissions_ca.key.pem' in signing
        assert 'private/ca.key.pem' not in signing


class TestMessageDefinitionFacts:
    """Pin corrected message semantics whose examples can corrupt sensor use."""

    def test_foxy_quaternion_uses_identity_default(self):
        section = _md_section(MESSAGE_TYPES_MD,
                              '`geometry_msgs/msg/Quaternion`')
        assert 'Foxy and current ROS 2' in section
        assert 'Foxy (EOL)' not in section
        assert 'Changed to 1.0 in Galactic+' not in section

    def test_image_stride_includes_padding(self):
        section = _md_section(MESSAGE_TYPES_MD, '`sensor_msgs/msg/Image`')
        assert 'full row length in bytes, including any padding' in _flat(section)
        assert 'Must equal `width × bytes_per_pixel`' not in section
        assert '`step × height` bytes' in section

    def test_camera_projection_is_not_unconditionally_k(self):
        content = _read(MESSAGE_TYPES_MD)
        assert 'Normally `R` is identity' in content
        assert 'may make' in content and 'differ from `K`' in content

    def test_depth_units_are_scoped_to_rep_118(self):
        section = _md_section(MESSAGE_TYPES_MD,
                              'Depth image unit exception')
        assert 'REP-118 depth-image stream' in section
        assert 'encoding strings alone do not assign physical units' in (
            _flat(section))


# ---------------------------------------------------------------------------
# Launch format guidance (v1.6.1)
#
# Background (Discourse review of v1.5.0): launch-system.md told agents to
# "Always use Python launch files for production systems". The ROS 2 migration
# guide states the opposite for typical use cases (prefer XML/YAML), and the
# launch format guide reserves Python for flexibility the frontends cannot
# express. The same section presented an unconditional OnProcessExit chain as
# proof that a controller spawner had succeeded.
# ---------------------------------------------------------------------------

LAUNCH_MD = os.path.join(ROOT, 'references', 'launch-system.md')
MIGRATION_MD = os.path.join(ROOT, 'references', 'migration-ros1.md')
LAUNCH_VALIDATOR = os.path.join(ROOT, 'scripts', 'launch_validator.py')


def _md_h2_section(path, heading):
    """Like _md_section, but runs to the next '## ' heading so that '###'
    subsections stay inside the slice."""
    lines = _lines(path)
    start = lines.index(heading)
    in_fence = False
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith('```'):
            in_fence = not in_fence
        elif not in_fence and lines[i].startswith('## '):
            end = i
            break
    return '\n'.join(lines[start:end])


class TestLaunchFormatGuidance:
    """Declarative-first guidance must be stated positively and the absolute
    Python rule must not return."""

    def test_absolute_python_rule_is_gone(self):
        text = _read(LAUNCH_MD)
        assert 'Always use Python launch files' not in text
        assert 'lack the full power' not in text

    def test_first_section_is_format_selection(self):
        lines = _lines(LAUNCH_MD)
        assert '1. Launch format selection' in lines
        assert '## 1. Launch format selection' in lines

    def test_preference_and_frontend_mapping_are_stated(self):
        section = _md_section(LAUNCH_MD, '## 1. Launch format selection')
        assert 'Prefer declarative XML or YAML for straightforward launch' in section
        assert ('Use\nPython when the required launch behavior cannot be expressed '
                'cleanly through the\ndeclarative frontends' in section)
        assert ('XML and YAML frontends map to the\nsame underlying launch '
                'action/substitution model' in section)

    def test_decision_table_routes_both_ways(self):
        section = _md_section(LAUNCH_MD, '### Format decision table')
        assert '| Ordinary robot bringup composition | XML/YAML first |' in section
        assert ('| Low-level launch features not exposed by the frontends '
                '| Python |' in section)
        assert 'Weak justification on its own' in section

    def test_minimal_example_exists_in_three_formats(self):
        section = _md_section(
            LAUNCH_MD, '### The same minimal launch in three formats')
        assert '```xml' in section and '```yaml' in section and '```python' in section
        assert 'exec="driver_node"' in section
        assert 'exec: driver_node' in section
        assert "executable='driver_node'" in section

    def test_cross_format_include_sources(self):
        section = _md_section(LAUNCH_MD, '### IncludeLaunchDescription sources')
        for name in ('PythonLaunchDescriptionSource', 'XMLLaunchDescriptionSource',
                     'YAMLLaunchDescriptionSource', 'AnyLaunchDescriptionSource'):
            assert name in section, name
        assert 'launch_xml.launch_description_sources' in section
        assert 'launch_yaml.launch_description_sources' in section
        assert 'specific subclass when the format is known' in section

    def test_python_expression_is_a_conditioned_fallback(self):
        table = _md_section(LAUNCH_MD, '### Common substitutions')
        row = next(line for line in table.splitlines()
                   if line.startswith('| `PythonExpression('))
        assert 'when no dedicated substitution exists' in row
        conditions = _md_section(
            LAUNCH_MD, '### Compound conditions: dedicated substitutions first')
        assert 'Prefer dedicated substitutions supported by the target ROS' in conditions
        assert 'EqualsSubstitution' in conditions and 'AndSubstitution' in conditions
        assert 'inspect the installed\nlaunch version' in conditions
        assert '### PythonExpression as the fallback' in _lines(LAUNCH_MD)

    def test_checking_section_states_its_limits_positively(self):
        section = _md_section(
            LAUNCH_MD, '### Checking a launch file without running the robot')
        assert 'load/parse smoke' in section
        assert 'structural inspection' in section
        assert 'None of them\nverifies resolved parameter values or runtime behavior' in section
        assert '--show-args' in section and '--print' in section
        assert 'XML markup is well-formed; not launch semantics' in section
        assert 'ships no static validator for XML or YAML' in section
        python_row = next(line for line in section.splitlines()
                          if 'launch_validator.py' in line)
        assert python_row.startswith('| Python |')

    def test_validator_docstring_separates_checks_by_format(self):
        head = '\n'.join(_lines(LAUNCH_VALIDATOR)[:12])
        assert 'XML (.launch.xml) and YAML (.launch.yaml) launch files are not supported.' in head
        assert 'well-formedness only' in head
        assert '--show-args' in head and 'structural only' in head

    def test_sources_are_technical_only(self):
        section = _md_h2_section(LAUNCH_MD, '## 1. Launch format selection')
        assert '**Technical sources:**' in section
        assert 'Migrating-Launch-Files' in section
        text = _read(LAUNCH_MD)
        assert 'Community review context' not in text
        assert 'discourse.openrobotics.org' not in text

    def test_launch_stays_focused_on_orchestration(self):
        section = _md_h2_section(LAUNCH_MD, '## 1. Launch format selection')
        assert 'Keep launch files focused on orchestration' in section
        assert ('move that logic into nodes or configuration rather than using '
                'Python merely to\nmake launch programmable' in section)
        table = _md_section(LAUNCH_MD, '### Format decision table')
        assert ('| Application logic or substantial computation '
                '| Move it into a node or configuration, not launch |' in table)

    def test_justified_python_stays_declarative_as_a_guideline(self):
        section = _md_section(
            LAUNCH_MD, '### When Python is justified, stay declarative')
        assert 'launch-time configurable or context-dependent' in section
        assert 'Eager Python resolution is fine' in section
        assert 'This is a maintainability guideline, not a lint\nrule.' in section

    def test_migration_reference_is_xml_first(self):
        lines = _lines(MIGRATION_MD)
        assert '### ROS 1 XML → ROS 2 declarative launch (XML example)' in lines
        assert '**ROS 2 (XML):**' in lines
        assert '**ROS 2 (Python, when justified):**' in lines
        assert '| ROS 1 | ROS 2 XML | Python when justified |' in lines
        table = _md_section(MIGRATION_MD, '### Key conversion patterns')
        assert '`$(var x)`' in table and '`$(find-pkg-share pkg)`' in table
        assert '<push-ros-namespace' in table
        see_also = next(line for line in lines if line.startswith('**See also:**'))
        assert 'launch format selection and cross-format include' in see_also
        assert 'XML-to-Python' not in see_also


class TestOnProcessExitCompletionGate:
    """OnProcessExit is termination ordering; exit-code gating is limited to
    processes with a failure contract, and section 7 defers to section 4."""

    def test_canonical_warning_once_in_section_4(self):
        text = _read(LAUNCH_MD)
        sentence = ('`OnProcessExit` only establishes process termination ordering. '
                    'It does not\nprove that the previous controller was successfully '
                    'loaded or activated.')
        assert text.count(sentence) == 1
        assert sentence in _md_section(
            LAUNCH_MD, '### OnProcessExit — termination ordering, not readiness')

    def test_gate_checks_returncode_and_fails_fast(self):
        section = _md_section(
            LAUNCH_MD, '### OnProcessExit — termination ordering, not readiness')
        assert 'if event.returncode == 0:' in section
        assert "Shutdown(reason='controller spawner failed')" in section
        assert "LogInfo(msg='ERROR: joint_state_broadcaster spawner failed')" in section
        assert 'It is not a general readiness proof' in section
        assert 'on_exit=after_jsb_spawner' in section

    def test_no_loaded_before_comment_survives(self):
        for lineno, line in enumerate(_lines(LAUNCH_MD), start=1):
            stripped = line.strip()
            if stripped.startswith('#'):
                assert 'after joint_state_broadcaster is loaded' not in stripped, lineno
                assert 'is up before' not in stripped, lineno

    def test_ros2_control_section_states_non_atomicity_and_defers(self):
        section = _md_h2_section(LAUNCH_MD, '## 7. Launch for ros2_control')
        assert ('One spawner avoids launch-level process-exit sequencing, but does '
                'not make the\nentire multi-controller operation atomic.' in section)
        assert '`--activate-as-group` groups\nonly the activation step' in section
        assert 'exit-code-gated `OnProcessExit` handler from section 4' in section
        assert "arguments=['joint_state_broadcaster', 'arm_controller'," in section
        assert '--controller-manager-timeout' in section
        # The complete launch file is in one place, and this spawner does not activate anything either.
        assert "'--inactive'," in section
        assert '`references/hardware-interface.md` section 8' in section
        assert 'def generate_launch_description' not in section


# ---------------------------------------------------------------------------
# Field-learned guidance (v1.6.2)
#
# Background: patterns observed during robot field work that produced wrong
# conclusions when generalized guidance was missing. Each class pins the
# generalized rule, not the site-specific incident.
# ---------------------------------------------------------------------------

EVIDENCE_MD = os.path.join(ROOT, 'references', 'evidence-progression.md')
SAFETY_MD = os.path.join(ROOT, 'references', 'safety-estop.md')
PROVENANCE_MD = os.path.join(ROOT, 'references', 'runtime-provenance.md')
EXECUTORS_MD = os.path.join(ROOT, 'references', 'nodes-executors.md')
DEBUGGING_MD = os.path.join(ROOT, 'references', 'debugging.md')
LINEAGE_MD = os.path.join(ROOT, 'references', 'artifact-lineage.md')


class TestMotionPermitOwnership:
    """A lost status link is not, by itself, evidence about the motion permit."""

    def test_evidence_progression_separates_policy_from_permit(self):
        section = _md_section(EVIDENCE_MD, '### Availability policy and motion permits are separate')
        flat = _flat(section)
        assert 'not by itself about the motion permit' in flat
        assert 'identify the path that owns the motion permit and the final command gate' in flat
        assert 'an intended degraded mode is not reclassified as a defect' in flat
        assert 'A loss that violates the documented availability policy is reported as such' in flat

    def test_safety_estop_points_at_permit_owner(self):
        flat = _flat(_read(SAFETY_MD))
        assert 'identify which component owns the permit before concluding that motion was or was not allowed' in flat
        assert flat.count('Acceptance criteria') >= 1


class TestDeploymentChronology:
    """A historical report describes its own moment, not the current installation."""

    def test_four_claims_are_distinguished(self):
        flat = _flat(_md_section(PROVENANCE_MD, '## 4. Source tree vs installed copy'))
        assert 'Deployment chronology.' in flat
        assert 'four different claims' in flat
        assert 'it is not evidence about the current installation' in flat
        assert 'does not establish that runtime node or config bytes changed' in flat
        assert 'a commit alone does not establish that any artifact was deployed' in flat
        assert 're-read the installed files on the target and record their current hashes' in flat

    def test_checklist_row_reads_current_installation(self):
        rows = [line for line in _lines(PROVENANCE_MD)
                if line.startswith('| 11 |') and 'installed on the target right now' in line]
        assert len(rows) == 1
        assert 'that the last report or commit describes it' in rows[0]


class TestHarnessFailureIsNotBehaviorFailure:
    """Collection, import, and fixture failures mean the check did not run."""

    def test_rule_is_in_the_ladder_rules(self):
        section = _md_section(TESTING_MD, '## 11. Verification levels')
        flat = _flat(section)
        assert 'Separate a harness failure from a behavior failure.' in flat
        assert 'missing prerequisite supplied by the test harness' in flat
        assert 'report it as an unperformed check' in flat
        assert 'do not report a repaired fixture as verified behavior' in flat
        assert 'that is the behavior under test' in flat
        assert section.count('| **L') == 7


class TestRclpySignalCleanup:
    """Signals record a request; cleanup runs once at a control-flow boundary."""

    def test_subsection_states_the_rule(self):
        section = _md_section(EXECUTORS_MD, '### Shutdown signals and idempotent cleanup')
        flat = _flat(section)
        assert 'converge on one idempotent cleanup path' in flat
        assert 'do not raise an asynchronous exception into a running callback' in flat
        assert 'Let the handler record a shutdown request only' in flat
        assert 'a repeated signal must not re-enter it' in flat
        assert 'A sent cleanup command is not a physical stop' in flat
        assert 'Foxy predates `SignalHandlerOptions`' in flat
        assert 'Publishing a stop message alone is not proof that it was delivered' in flat
        assert 'When `signal_handler_options` is omitted' in flat
        assert 'installs its own SIGINT and SIGTERM handlers on Humble and later' in flat
        assert 'terminal SIGINT only' not in _read(EXECUTORS_MD)

    def test_example_catches_external_shutdown_and_cleans_once(self):
        section = _md_section(EXECUTORS_MD, '### Shutdown signals and idempotent cleanup')
        assert 'from rclpy.executors import ExternalShutdownException' in section
        assert 'from rclpy.signals import SignalHandlerOptions' in section
        assert 'signal_handler_options=SignalHandlerOptions.NO' in section
        assert 'except ExternalShutdownException:' in section
        assert 'rclpy.try_shutdown()' in section
        assert 'publish_stop' not in section
        assert section.index('cleanup_once()') < section.index('node.destroy_node()')

    def test_failure_table_row_present(self):
        rows = [line for line in _lines(EXECUTORS_MD) if 'Cleanup skipped or run twice on SIGTERM' in line]
        assert len(rows) == 1 and 'Record the request in the handler' in rows[0]


class TestFinalizedBagCapture:
    """A bag still being written is not a finalized recording artifact."""

    def test_subsection_and_conditions(self):
        section = _md_section(DEBUGGING_MD, '### Finalize the recording before you copy or judge it')
        flat = _flat(section)
        assert 'not a finalized recording artifact' in flat
        assert 'writes `metadata.yaml` when the writer closes' in flat
        assert 'may be incomplete or inconsistent' in flat
        assert 'per-topic message counts with `ros2 bag info`' in flat
        assert 'If a recording must survive an interactive SSH disconnect' in flat
        assert 'nohup' not in flat and 'setsid' not in flat and 'WAL' not in flat

    def test_failure_row_and_mcap_default_agree(self):
        text = _read(DEBUGGING_MD)
        assert 'Copied while the recorder was still writing' in text
        assert 'default format since Iron' in text
        assert 'default since Jazzy' not in text and 'default in Jazzy+' not in text
        assert 'MCAP became the default bag format in Iron' in text


class TestBlackBoxDecisionEvidence:
    """A vendor controller's reason is in its own log, aligned by timestamp."""

    def test_paragraph_and_table_row(self):
        flat = _flat(_md_section(SYSTEM_DIAGNOSTICS_MD, '## 3. Instrument the boundaries'))
        assert 'Do not infer why it stopped or diverted from the graph alone' in flat
        assert 'align it with the recorded ROS data by timestamp' in flat
        assert 'which internal check or transition the log reports as firing' in flat
        rows = [line for line in _lines(SYSTEM_DIAGNOSTICS_MD)
                if line.startswith('| Robot stops or diverts; topics show only the effect')]
        assert len(rows) == 1 and 'timestamp-align the vendor decision log' in rows[0]


class TestCounterfactualBaseline:
    """Replay compares against what the executor actually received."""

    def test_paragraph_keeps_positive_control_and_start_event(self):
        flat = _flat(_md_section(LINEAGE_MD, '## 2. Backend execution is not artifact adoption'))
        assert 'what the executor actually received in that execution' in flat
        assert 'not against the first candidate or an upstream intermediate artifact' in flat
        assert 'State the event the replay starts from' in flat
        assert 'reacted to the real trajectory, not the simulated one' in flat
        assert 'check the instrument and its inputs with a positive control' in flat
        assert _read(LINEAGE_MD).count('```python') == 1


class TestSelfContainedTreeCopy:
    """The symlink check compares whole path components, not a string prefix."""

    @staticmethod
    def _run(tmp_path, link_target):
        if not shutil.which('sh') or not shutil.which('readlink'):
            pytest.skip('POSIX shell tools unavailable')
        section = _md_section(PROVENANCE_MD, '## 4. Source tree vs installed copy')
        block = section.split('**Copying a symlinked install tree.**', 1)[1]
        script = block.split('```bash\n', 1)[1].split('```', 1)[0]
        share = tmp_path / 'share'
        (share / 'lib').mkdir(parents=True)
        (share / 'lib' / 'node.py').write_text('x = 1\n')
        (tmp_path / 'share-outside').mkdir()
        (tmp_path / 'share-outside' / 'key').write_text('secret\n')
        (share / 'link').symlink_to(link_target)
        return subprocess.run(['sh', '-c', script.replace('/tmp/share_copy', '"$copy"')],
                              env={**os.environ, 'share': str(share), 'copy': str(tmp_path / 'copy')},
                              capture_output=True, text=True, timeout=30)

    def test_sibling_with_the_same_prefix_is_outside(self, tmp_path):
        result = self._run(tmp_path, '../share-outside/key')
        assert result.returncode != 0 and 'leave the tree' in result.stdout
        assert not (tmp_path / 'copy').exists()

    def test_dangling_link_is_refused(self, tmp_path):
        result = self._run(tmp_path, 'missing')
        assert result.returncode != 0 and '(unresolved)' in result.stdout
        assert not (tmp_path / 'copy').exists()

    def test_link_inside_the_tree_is_copied_as_a_file(self, tmp_path):
        result = self._run(tmp_path, 'lib/node.py')
        assert result.returncode == 0, result.stdout + result.stderr
        copied = tmp_path / 'copy' / 'link'
        assert copied.is_file() and not copied.is_symlink()


class TestClockDomains:
    """A message stamp is never compared with the steady clock."""

    def test_executor_freshness_uses_receipt_time(self):
        flat = _flat(_read(EXECUTORS_MD))
        assert 'message stamp against the steady clock' not in flat
        assert 'time out on monotonic time since that receipt' in flat
        assert "The stamp's own age belongs on the node's ROS clock" in flat

    def test_time_sources_separate_data_age_from_receipt_time(self):
        flat = _flat(_read(MESSAGE_TYPES_MD))
        assert 'Compute ages and timeouts on the steady clock' not in flat
        assert "compute on the node's own ROS clock" in flat
        assert 'Time since receipt, timeouts, executor delay.' in flat
        assert '`time.monotonic()` against a stamp is meaningless' in flat


SIMULATION_MD = os.path.join(ROOT, 'references', 'simulation.md')
PERCEPTION_MD = os.path.join(ROOT, 'references', 'perception.md')


class TestNitrosSupersededByRosidlBuffer:
    """Isaac ROS 5.0 (Lyrical) removed the NITROS packages and moved GPU
    transport to rosidl::Buffer. Pinned errors: simulation.md called NITROS
    nodes "drop-in replacements", perception.md presented NITROS as the
    current zero-copy path, and its package list named isaac_ros_visual_slam
    and isaac_ros_depth_segmentation, which the 5.0 package list does not
    carry as packages; communication.md said the type "guarantees no
    zero-copy", which reads as the opposite of the intended non-guarantee."""

    def test_simulation_separates_node_and_source_migration(self):
        section = _flat(_md_section(SIMULATION_MD, 'NVIDIA NITROS')).lower()
        assert 'drop-in replacement' not in section
        assert 'node interfaces' in section
        assert 'source-level migration' in section
        assert '4.x' in section and '5.0' in section
        assert 'removed' in section and 'deprecated' in section

    def test_perception_isaac_section_matches_5_0_packages(self):
        section = _flat(_md_section(PERCEPTION_MD, 'Isaac ROS for GPU-accelerated'))
        assert 'These use NITROS for zero-copy' not in section
        assert '`rosidl::Buffer`' in section
        assert '`isaac_ros_cuvslam`' in section
        assert '`isaac_ros_rtdetr`' in section and '`isaac_ros_yolov8`' in section
        assert '`isaac_ros_visual_slam`' not in section
        assert 'isaac_ros_depth_segmentation' not in section

    def test_rosidl_buffer_section_keeps_opt_in_and_evidence_rules(self):
        section = _flat(_md_section(COMMUNICATION_MD, 'GPU-resident fields')).lower()
        assert 'guarantees no zero-copy' not in section
        assert 'does not guarantee zero-copy' in section
        assert 'looking for both host-device memcpy and cpu-side copies' not in section
        for keyword in ('acceptable_buffer_backends', 'conversion package',
                        'separate process', 'profile', 'pointer values',
                        '"any"', 'cuda_buffer_api.hpp', 'transport segment',
                        'cpu-to-cpu', 'nvtx', 'explicit instrumentation'):
            assert keyword in section, keyword

    def test_cuda_backend_handle_contract(self):
        section = _flat(_md_section(COMMUNICATION_MD, 'GPU-resident fields'))
        # Both handle factories take the CUDA stream the work runs on.
        assert '`from_output_buffer(buffer, stream)`' in section
        assert '`from_input_buffer(buffer, stream)`' in section
        assert '`cudaStream_t`' in section
        # The read handle exposes a read-only device pointer.
        assert re.search(r'`ReadHandle`.{0,80}`get_ptr\(\)`.{0,80}read-only `const uint8_t\*`',
                         section)
        # Lifetime: the event is recorded when the handle is destroyed; there is
        # no public release, so advice to release handles explicitly is wrong.
        assert 'records its own event on that stream when it is destroyed' in section
        assert 'no public release call' in section
        assert 'release a handle only after' not in section
        # A CPU-backed output field is promoted and must go back into the message.
        assert re.search(r'`get_promoted_buffer\(\)`.{0,40}must be put back into the message',
                         section)

    def test_cpu_fallback_policy_is_conditional(self):
        section = _flat(_md_section(COMMUNICATION_MD, 'GPU-resident fields')).lower()
        # A consumer that supports fallback processes CPU-backed frames; logging
        # a frame and returning is a drop, not a fallback.
        assert 'supports cpu fallback must not drop cpu-backed frames' in section
        assert 'process them on the cpu' in section
        # GPU work on a CPU-backed field pays a host-to-device promotion, and
        # those frames are fallback, not zero-copy.
        assert re.search(r'promote them with `from_input_buffer`.{0,20}host-to-device copy',
                         section)
        assert 'count those frames as fallback, not zero-copy' in section
        # The upstream GPU relay test node skips non-CUDA frames by design, so a
        # GPU-only consumer may reject them, provided the limit is documented.
        assert re.search(r'explicitly gpu-only may reject cpu-backed frames.{0,40}'
                         r'must document that limitation', section)


# ---------------------------------------------------------------------------
# 5a: communication, executor, build and migration references.
# Shared helpers first; the classes follow.

# Every TF_* token ROS 2 tf2 prints (tf2/src/buffer_core.cpp at 0.25.24, 0.36.23
# and 0.47.0). TF_REPEATED_DATA exists only in ROS 1 (ros/geometry2 noetic-devel
# tf2/src/cache.cpp).
ROS2_TF_TOKENS = frozenset({'TF_SELF_TRANSFORM', 'TF_NO_CHILD_FRAME_ID', 'TF_NO_FRAME_ID',
                            'TF_NAN_INPUT', 'TF_DENORMALIZED_QUATERNION', 'TF_OLD_DATA'})
_SENTENCE = re.compile(r'(?<=[.!?])\s+(?=[A-Z`*(])')


def _tf_token_sentences():
    found = []
    for name in sorted(os.listdir(os.path.join(ROOT, 'references'))):
        if not name.endswith('.md'):
            continue
        for paragraph in re.split(r'\n\s*\n', _read(os.path.join(ROOT, 'references', name))):
            for sentence in _SENTENCE.split(' '.join(paragraph.split())):
                for cell in sentence.split(' | '):
                    for token in set(re.findall(r'\bTF_[A-Z_]+\b', cell)):
                        found.append((name, token, cell))
    return found


class _TimeCache:
    """tf2 TimeCache insert/prune/lookup as in tf2/src/cache.cpp.

    0.36.23 insertData (L248-288): reject a sample older than the newest stamp
    minus the cache time (TF_OLD_DATA in buffer_core.cpp), insert before the
    stored samples with the same stamp (newest first), skip a sample equal to a
    stored one (the check exists from 0.25.6; 0.25.0 has none), then prune
    relative to the newest stamp. getData at time 0 returns storage_.front().
    """

    def __init__(self, cache_time=10.0, duplicate_check=True):
        self.cache_time, self.duplicate_check, self.items = cache_time, duplicate_check, []

    def insert(self, stamp, value):
        if self.items and stamp < self.items[0][0] - self.cache_time:
            return 'TF_OLD_DATA'
        index = 0
        while index < len(self.items) and self.items[index][0] > stamp:
            index += 1
        if self.duplicate_check and (stamp, value) in self.items:
            return None
        self.items.insert(index, (stamp, value))
        newest = self.items[0][0]
        self.items = [item for item in self.items if item[0] >= newest - self.cache_time]
        return None

    def latest(self):
        return self.items[0]

    def covers(self, stamp):
        return self.items[-1][0] <= stamp <= self.items[0][0]


def _tf_cache_model_duplicates():
    cache = _TimeCache()
    warnings = {cache.insert(1.0, 'A'), cache.insert(1.0, 'B'), cache.insert(1.0, 'B')} - {None}
    old = _TimeCache(duplicate_check=False)
    for value in 'ABB':
        old.insert(1.0, value)
    since = '0.25.6' if len(cache.items) == 2 and len(old.items) == 3 else None
    return {
        'same_stamp_different_value': 'stored' if len(cache.items) == 2 else 'dropped',
        'latest_returns': 'last_arrival' if cache.latest()[1] == 'B' else 'first_arrival',
        'identical_dropped_since': since,
        'duplicate_warning': 'warns' if warnings else 'none',
    }


def _tf_cache_model_freshness():
    # Both edges publish from t=0; one stops after t=5, the other keeps going.
    stopped, live = _TimeCache(), _TimeCache()
    for tick in range(6):
        stopped.insert(float(tick), 'stopped')
        live.insert(float(tick), 'live')
    single_ok = all(stopped.latest()[0] == 5.0 for _wall in range(100))  # no insert, no prune
    results = {}
    for tick in range(6, 30):
        live.insert(float(tick), 'live')
        common = min(stopped.latest()[0], live.latest()[0])  # getLatestCommonTime
        results[tick] = live.covers(common)
    first_failure = min(tick for tick, ok in results.items() if not ok)
    return {
        'stopped_edge_alone': 'resolves' if single_ok else 'fails',
        'chain_with_live_edge': ('fails_after_cache_time'
                                 if first_failure - 5 == pytest.approx(10, abs=1) else 'other'),
    }


def _tf_old_data_model():
    cache = _TimeCache()
    cache.insert(20.0, 'x')
    inside, outside = cache.insert(15.0, 'y'), cache.insert(5.0, 'z')
    return 'window' if inside is None and outside == 'TF_OLD_DATA' else 'any_older'


def _bullet(section, title):
    flat = ' '.join(section.split())
    match = re.search(r'\*\*%s\.?\*\*(.*?)(?= - \*\*|$)' % re.escape(title), flat)
    return match.group(1) if match else ''


def _tf_duplicate_claims(section):
    claims = {'same_stamp_different_value': None, 'latest_returns': None,
              'identical_dropped_since': None, 'duplicate_warning': None}
    for sentence in _SENTENCE.split(_bullet(section, 'Duplicate edges')):
        if claims['same_stamp_different_value'] is None and re.search(
                r'identical timestamp|timestamp is already|redundant timestamp|same stamp', sentence):
            claims['same_stamp_different_value'] = (
                'stored' if 'is stored' in sentence else
                'dropped' if re.search(r'ignor|dropped', sentence) else None)
        if 'time 0' in sentence and 'arrived last' in sentence:
            claims['latest_returns'] = 'last_arrival'
        match = re.search(r'identical in every field is dropped.*?tf2 (\d+\.\d+\.\d+)', sentence)
        if match:
            claims['identical_dropped_since'] = match.group(1)
        if 'TF_REPEATED_DATA' in sentence:
            claims['duplicate_warning'] = 'none' if 'ROS 1' in sentence else 'warns'
    return claims


def _tf_freshness_claims(text):
    claims = {}
    for sentence in _SENTENCE.split(' '.join(text.split())):
        for part in re.split(r'[:;] ', sentence):
            if re.search(r'single stopped edge|edge alone|stopped updating|broadcaster stops', part):
                if re.search(r'until[^.]*fail|eventually fail|stale within', part):
                    outcome = 'fails'
                elif re.search(r'keeps (resolving|succeeding)|still resolves|indefinitely', part):
                    outcome = 'resolves'
                else:
                    outcome = 'fails' if 'fail' in part else None
                if outcome:
                    claims.setdefault('stopped_edge_alone', outcome)
            if re.search(r'chain', part) and re.search(r'\blive\b', part):
                claims.setdefault('chain_with_live_edge',
                                  'fails_after_cache_time'
                                  if 'extrapolation' in part and 'cache time' in part else 'other')
    return claims


class TestTfCacheModel5a:
    """D06/D07/D06-S1: TF claims are compared with a model of tf2's cache."""

    def test_duplicate_claims_match_the_cache_model(self):
        claims = _tf_duplicate_claims(_md_section(RUNTIME_PROVENANCE_MD, 'TF provenance'))
        assert claims == _tf_cache_model_duplicates()

    def test_freshness_claims_match_the_cache_model(self):
        model = _tf_cache_model_freshness()
        provenance = _tf_freshness_claims(
            _bullet(_md_section(RUNTIME_PROVENANCE_MD, 'TF provenance'), 'Freshness'))
        assert provenance == model
        for path in (MESSAGE_TYPES_MD, PROVENANCE_MD):
            for paragraph in re.split(r'\n\s*\n', _read(path)):
                claims = _tf_freshness_claims(paragraph)
                assert all(model[key] == value for key, value in claims.items()), (path, claims)

    def test_old_data_claims_name_the_cache_window(self):
        assert _tf_old_data_model() == 'window'
        for name, token, sentence in _tf_token_sentences():
            if token == 'TF_OLD_DATA':
                assert 'cache time' in sentence, (name, sentence)

    def test_failure_rows_do_not_describe_freshness_as_cache_expiry(self):
        rows = [line for line in _lines(PROVENANCE_MD) if line.startswith('| Pose looks right')]
        assert len(rows) == 1
        claims = _tf_freshness_claims(rows[0].replace('|', '.'))
        assert claims.get('stopped_edge_alone', 'resolves') == 'resolves'
        assert 'cache window' not in rows[0]


def _distros_in(text):
    names = {name for name in ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')
             if re.search(r'\b%s\b' % name, text, re.I)}
    if re.search(r'\bJazzy\+', text):
        names |= {'jazzy', 'kilted', 'lyrical', 'rolling'}
    return names


_FILES_5A = ('communication.md', 'nodes-executors.md', 'engineering-principles.md', 'deployment.md',
             'lifecycle-components.md', 'migration-ros1.md', 'multi-robot.md', 'debugging.md',
             'runtime-provenance.md', 'realtime.md', 'workspace-build.md', 'launch-system.md',
             'message-types.md')
_CURRENT_LIST = re.compile(r'\b(?:every|all|the)\s+(?:current|supported)\s+(?:releases?|distros?|distributions?)',
                           re.I)
_EOL_MARK = re.compile(r'end of life|\bEOL\b', re.I)


def _current_list_claims(text):
    """(sentence, distros named, kilted qualified as EOL) for every 'current/supported' list."""
    found = []
    for paragraph in re.split(r'\n\s*\n', text):
        for sentence in _SENTENCE.split(' '.join(paragraph.split())):
            if _CURRENT_LIST.search(sentence) and len(_distros_in(sentence)) >= 2:
                found.append((sentence, _distros_in(sentence), bool(_EOL_MARK.search(sentence))))
    return found


class TestDistroStatusTables:
    """ADJ-K2, ADJ-K3: a 'current' or 'supported' list matches rosdistro's status
    (tests/distro_status.py, index-v4 8bb5ae4): it names Lyrical, and names
    Kilted only as end of life."""

    def test_current_lists_match_the_distribution_status(self):
        from tests.distro_status import END_OF_LIFE
        checked = 0
        for name in _FILES_5A:
            for sentence, names, eol_marked in _current_list_claims(
                    _read(os.path.join(ROOT, 'references', name))):
                checked += 1
                assert 'lyrical' in names, (name, sentence)
                assert not (names & END_OF_LIFE) or eol_marked, (name, sentence)
        assert checked >= 2

    def test_kilted_is_never_current_latest_or_recommended(self):
        for name in _FILES_5A:
            for paragraph in re.split(r'\n\s*\n', _read(os.path.join(ROOT, 'references', name))):
                for sentence in _SENTENCE.split(' '.join(paragraph.split())):
                    for part in re.split(r'[;:] |, (?=and )', sentence):
                        if 'Kilted' in part and re.search(r'\b(current|latest|recommended)\b', part, re.I):
                            assert _EOL_MARK.search(part) or re.search(r'\bnot\b', part), (name, part)

    def test_rule_flags_the_old_lists(self):
        assert _current_list_claims('Fast DDS is the default in every current release — Humble, Jazzy, '
                                    'Kilted, Lyrical, and Rolling.')[0][2] is False
        assert 'lyrical' not in _current_list_claims(
            'It stays experimental across all current distros (Jazzy, Kilted, Rolling).')[0][1]


# rclcpp executors.hpp includes the EventsCBGExecutor header from 28.1.20 (Jazzy),
# 29.5.9 (Kilted) and 32.0.0 (Lyrical; 31.0.3 has none), and in Rolling 33.2.2;
# never in Humble 16.0.23.
EVENTS_CBG_FIRST = {'jazzy': '28.1.20', 'kilted': '29.5.9', 'lyrical': '32.0.0'}
# REP 2000 (rep-2000-kilted): rmw_zenoh_cpp is Tier 1 in the Kilted table and absent from
# the Humble and Jazzy tables; Lyrical supported-platforms.rst lists it as Tier 1; Rolling
# has no tier table.
ZENOH_TIER = {'humble': None, 'jazzy': None, 'kilted': 'Tier 1', 'lyrical': 'Tier 1', 'rolling': None}
# ament_cmake_target_dependencies: DEPRECATION message in 2.7.6 (Kilted); the extras
# file no longer includes the function in 2.8.10 (Lyrical) and 2.9.4 (Rolling).
AMENT_TARGET_DEPS = {'humble': 'works', 'jazzy': 'works', 'kilted': 'deprecated', 'lyrical': 'removed',
                     'rolling': 'removed'}


class TestDistroTableFacts5a:
    """ADJ-9 and A5-4/A5-5/R13/R31 cells of the engineering-principles.md table."""

    _table = TestDistroMatrix._distro_table

    def _row(self, feature):
        """{distro: cell} for one row, keyed by the distro name that starts each header."""
        row = {column.split()[0].lower(): cell for column, cell in self._table()[feature].items()}
        assert set(row) == set(ZENOH_TIER), sorted(row)
        return row

    def test_events_cbg_cells(self):
        for distro, cell in self._row('EventsExecutor').items():
            present = 'EventsCBGExecutor' in cell
            assert present == (distro != 'humble'), (distro, cell)
            versions = re.findall(r'(\d+\.\d+\.\d+)\+', cell.partition('EventsCBGExecutor')[2])
            if distro in EVENTS_CBG_FIRST:
                assert versions == [EVENTS_CBG_FIRST[distro]], (distro, cell)

    def test_zenoh_cells(self):
        for distro, cell in self._row('Zenoh support').items():
            tier = re.search(r'Tier \d', cell)
            assert (tier.group(0) if tier else None) == ZENOH_TIER[distro], (distro, cell)

    def test_cmake_cells(self):
        for distro, cell in self._row('CMake recommendation').items():
            status = re.search(r'ament_target_deps (works|deprecated|removed)', cell)
            assert status and status.group(1) == AMENT_TARGET_DEPS[distro], (distro, cell)
            assert cell.startswith('target_link_libs'), (distro, cell)

    def test_kilted_eol_date_matches_the_release_list(self):
        # ros2_documentation rolling source/Releases.rst gives "November 30, 2026"
        # (registered as ros2-release-list).
        import json
        note = ' '.join(_read(PRINCIPLES_MD).split('**Kilted end of life:**', 1)[1].split('\n\n', 1)[0].split())
        quoted = re.search(r'release list (?:gives|prints)[^.]*?((?:January|February|March|April|May|June|July|'
                           r'August|September|October|November|December) \d+, \d{4})', note).group(1)
        sources = {entry['id']: entry for entry in json.loads(
            _read(os.path.join(ROOT, 'docs', 'sources.json')))['sources']}
        claim = ' '.join(sources['ros2-release-list']['claims'])
        assert '"%s"' % quoted in claim and quoted == 'November 30, 2026'

    def test_reference_sources_of_this_review_pin_a_revision(self):
        # A review certifies the revision it read; a branch keeps moving after the
        # review date. A GitHub source for a reference that was (re)viewed with the EOL
        # row names a release tag or a commit (rosdistro release tags for packages).
        import json
        from datetime import date
        checked = date.fromisoformat(
            re.search(r'<!-- EOL_ROW_CHECKED: (\d{4}-\d{2}-\d{2}) ', _read(PRINCIPLES_MD)).group(1))
        sources = json.loads(_read(os.path.join(ROOT, 'docs', 'sources.json')))['sources']
        pinned, moving = [], []
        for entry in sources:
            ref = _github_revision(entry['url'])
            if (ref is None or date.fromisoformat(entry['reviewed_on']) < checked
                    or not any(path.startswith('references/') for path in entry['covers'])):
                continue
            (pinned if ref[1] else moving).append((entry['id'], ref[0]))
        assert pinned, 'no reference source of this review was found'
        assert moving == [], moving

    @pytest.mark.parametrize('url, expected', [
        ('https://github.com/ros/rosdistro/blob/humble/2026-11-23/humble/distribution.yaml',
         ('humble/2026-11-23', True)),
        ('https://github.com/ros2/rclcpp/blob/28.1.24/rclcpp/include/rclcpp/timer.hpp', ('28.1.24', True)),
        ('https://github.com/ros/rosdistro/blob/' + '0' * 40 + '/index-v4.yaml', ('0' * 40, True)),
        ('https://github.com/ros2/rclcpp/blob/rolling/rclcpp/CMakeLists.txt', ('rolling', False)),
        ('https://github.com/ros/rosdistro/blob/humble/humble/distribution.yaml', ('humble', False)),
        ('https://github.com/ros-perception/vision_opencv/blob/ros2/cv_bridge/package.xml', ('ros2', False)),
        ('https://github.com/eProsima/Fast-DDS/blob/v2.14.8/include/fastdds/dds/core/policy/QosPolicies.hpp',
         ('v2.14.8', True)),
        ('https://docs.ros.org/en/jazzy/index.html', None),
    ])
    def test_github_revision_tells_a_release_tag_from_a_branch(self, url, expected):
        # rosdistro release tags are named <distro>/<date>; a bare distro name is a branch.
        assert _github_revision(url) == expected

    def test_process_exited_returncode_cites_the_event_class(self):
        # launch-system.md gates on event.returncode. on_process_exit.py only types the
        # callback; ProcessExited defines returncode in launch/events/process/process_exited.py.
        import json
        sources = json.loads(_read(os.path.join(ROOT, 'docs', 'sources.json')))['sources']
        claims = [(entry['url'], claim) for entry in sources for claim in entry.get('claims', [])
                  if 'ProcessExited' in claim and 'returncode' in claim]
        assert claims, 'no source shows where ProcessExited defines returncode'
        for url, claim in claims:
            assert url.endswith('/launch/events/process/process_exited.py'), (url, claim)


def _github_revision(url):
    """(revision, pinned) of a github.com blob/tree URL, or None for another URL.

    A revision is pinned when it is a commit, a dotted version tag (`1.2.3`, `v2.6.13`)
    or a rosdistro release tag `<distro>/<YYYY-MM-DD>`; any other first path part,
    such as the `ros2` branch many ROS packages use, is a branch.
    """
    match = re.match(r'https://github\.com/[^/]+/[^/]+/(?:blob|tree)/([a-z]+/\d{4}-\d{2}-\d{2}(?=/)|[^/]+)/', url)
    if match is None:
        return None
    revision = match.group(1)
    pinned = re.fullmatch(r'[0-9a-f]{40}|v?\d+(?:\.\d+)+|[a-z]+/\d{4}-\d{2}-\d{2}', revision)
    return revision, bool(pinned)


def _status_sets(text, subject):
    """{'deprecated': {...}, 'removed': {...}} from sentences about `subject`."""
    found = {'deprecated': set(), 'removed': set()}
    distro = r'(?:Humble|Jazzy|Kilted|Lyrical|Rolling)'
    names = r'(%s(?:(?:,|\s+and|\s+or)\s+%s)*)' % (distro, distro)
    for paragraph in re.split(r'\n\s*\n', text):
        flat = ' '.join(re.sub(r'^\s*>\s?', '', paragraph, flags=re.M).split())
        if subject not in flat:
            continue
        for status in found:
            for match in re.finditer(r'%s in %s' % (status, names), flat, re.I):
                found[status] |= {n.lower() for n in re.findall(r'[A-Z]\w+', match.group(1))}
    return found


class TestStaticExecutorStatus5a:
    """A5-5/DEC6: StaticSingleThreadedExecutor is [[deprecated]] in rclcpp 29.5.12
    (Kilted) only and absent from 32.0.7/33.2.2; it re-collects entities when a
    node reports an added or removed entity (executor_entities_collector.cpp)."""

    def test_status_sets_match_rclcpp(self):
        for path in (PRINCIPLES_MD, EXECUTORS_MD):
            sets = _status_sets(_read(path), 'StaticSingleThreadedExecutor')
            assert sets == {'deprecated': {'kilted'}, 'removed': {'lyrical', 'rolling'}}, (path, sets)

    def test_no_claim_that_new_entities_are_never_collected(self):
        for path in (PRINCIPLES_MD, EXECUTORS_MD):
            for line in _lines(path):
                if 'StaticSingleThreadedExecutor' in line:
                    assert not re.search(r'never (picked up|collected)|pre-computes', line), (path, line)


class TestLaunchMigrationLinks5a:
    """DC-sources-14: the rolling migration page is gone (404); the references link
    the Lyrical page that docs/sources.json registers."""

    def test_launch_migration_links_are_not_rolling(self):
        import json
        sources = {entry['id']: entry for entry in json.loads(
            _read(os.path.join(ROOT, 'docs', 'sources.json')))['sources']}
        lyrical = sources['ros2-launch-migration-lyrical']['url']
        for path in (LAUNCH_MD, MIGRATION_MD):
            links = re.findall(r'\]\((\S*Migrating-Launch-Files\S*)\)', _read(path))
            assert links, path
            assert not [link for link in links if '/rolling/' in link], (path, links)
            assert lyrical in links, (path, links)


class TestSecurityEnvironmentReader:
    """5b: who reads the ROS_SECURITY_* variables (claim vs. upstream fact).

    rcl security.c (rcl 5.3.14 Humble and 9.2.12 Jazzy L74/L94, 10.6.3 Rolling
    L79/L99) reads ROS_SECURITY_ENABLE and ROS_SECURITY_STRATEGY;
    rcl_get_secure_root (L149-208) reads ROS_SECURITY_KEYSTORE and
    ROS_SECURITY_ENCLAVE_OVERRIDE and the result reaches the RMW as
    security_options->security_root_path (L57; Rolling L62).
    """

    READER = {'ROS_SECURITY_ENABLE': 'rcl', 'ROS_SECURITY_STRATEGY': 'rcl',
              'ROS_SECURITY_KEYSTORE': 'rcl', 'ROS_SECURITY_ENCLAVE_OVERRIDE': 'rcl'}
    CLAIM = re.compile(r'(?:^|(?<=[.;] ))(?P<subject>[A-Za-z][\w` ]{0,40}?)'
                       r'(?:, not [^,]{1,30},)? reads?\b')

    @classmethod
    def claims(cls, text):
        """(subject, variables) for each 'X reads ...' claim in a paragraph naming variables."""
        found = []
        for paragraph in re.split(r'\n\s*\n', text):
            flat = ' '.join(paragraph.split())
            names = set(re.findall(r'ROS_SECURITY_[A-Z_]+', flat)) & set(cls.READER)
            if not names:
                continue
            for match in cls.CLAIM.finditer(flat):
                subject = match.group('subject').replace('`', '').strip().lower()
                subject = re.sub(r'^(?:the|a|an)\s+', '', subject)
                found.append((subject, names))
        return found

    def test_security_env_is_read_by_rcl(self):
        section = _md_section(SECURITY_MD, 'How SROS2 configures the plugins')
        claims = self.claims(section)
        assert claims, 'the section no longer says which layer reads ROS_SECURITY_*'
        for subject, names in claims:
            for name in names:
                assert subject == self.READER[name], (subject, name)

    def test_reader_claim_controls(self):
        assert self.claims('The RMW reads `ROS_SECURITY_KEYSTORE`.') == [
            ('rmw', {'ROS_SECURITY_KEYSTORE'})]
        assert self.claims('rcl, not the RMW, reads `ROS_SECURITY_ENABLE`.') == [
            ('rcl', {'ROS_SECURITY_ENABLE'})]
        assert self.claims('Set `ROS_SECURITY_ENABLE=true` in every launch file.') == []


# --- 5c: distro coverage claims (ADJ-K4) and static_transform_publisher positional
# arguments (A5-6). Facts: tests/distro_status.py (rosdistro index-v4 8bb5ae4) and
# geometry2 static_transform_broadcaster_program.cpp (0.41.10 L257-258 warn and
# accept; 0.45.12 rejects: "Frame id must not be empty").
SENSOR_MD = os.path.join(ROOT, 'references', 'sensor-integration.md')
_DISTRO_ORDER = ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')


def _distros_in_clause(clause):
    """Distro names a clause refers to, expanding "X through Y" and "X+"."""
    text = clause.lower()
    found = set()
    for start, end in re.findall(r'(\w+) through (\w+)', text):
        if start in _DISTRO_ORDER and end in _DISTRO_ORDER:
            found.update(_DISTRO_ORDER[_DISTRO_ORDER.index(start):_DISTRO_ORDER.index(end) + 1])
    for start in re.findall(r'(\w+)\+', text):
        if start in _DISTRO_ORDER:
            found.update(_DISTRO_ORDER[_DISTRO_ORDER.index(start):])
    found.update(d for d in _DISTRO_ORDER if re.search(r'\b%s\b' % d, text))
    return found


def _logical_blocks(path):
    """Paragraphs, list items and table rows outside code fences, whitespace-collapsed."""
    text = re.sub(r'^```.*?^```', '', _read(path), flags=re.S | re.M)
    blocks = []
    for chunk in re.split(r'\n\s*\n', text):
        for item in re.split(r'\n(?=\s*(?:[-*] |\d+\. |\|))', chunk):
            blocks.append(_flat(item.replace('>', ' ')))
    return blocks


class TestSensorDistroCoverage5C:
    def test_coverage_note_lists_supported_distros_and_marks_end_of_life(self):
        from tests import distro_status
        note = next(b for b in _logical_blocks(SENSOR_MD) if 'Distro' in b and 'Humble' in b)
        named = _distros_in_clause(note)
        assert distro_status.SUPPORTED <= named, sorted(distro_status.SUPPORTED - named)
        for clause in re.split(r'[;.]', note):
            eol = 'end-of-life' in clause.lower()
            for distro in re.findall(r'\b(\w+) \(end-of-life', clause.lower()):
                assert distro in distro_status.END_OF_LIFE, clause
            if not eol:
                assert not (_distros_in_clause(clause) & distro_status.END_OF_LIFE
                            and re.search(r'\b(current|latest|stable across)\b', clause.lower())), clause
        assert all(re.search(r'%s \(end-of-life' % d, note.lower()) for d in distro_status.END_OF_LIFE), note

    def test_positional_static_transform_arguments_rejected_only_on_lyrical_and_rolling(self):
        rejected, deprecated = {'lyrical', 'rolling'}, {'humble', 'jazzy', 'kilted'}
        checked = 0
        for block in _logical_blocks(SENSOR_MD):
            if 'positional' not in block.lower():
                continue
            for clause in re.split(r'[;|]|, where', block):
                low = clause.lower()
                if ('rejected' in low or 'removed' in low) and _distros_in_clause(low):
                    part = low.split('rejected' if 'rejected' in low else 'removed', 1)[1]
                    head = low.split('deprecated', 1)[1] if 'deprecated' in low else ''
                    if 'deprecated' in low:
                        assert _distros_in_clause(head.split('rejected')[0].split('removed')[0]) == deprecated, clause
                    checked += 1
                    assert _distros_in_clause(part) == rejected, clause
        assert checked >= 3


# 5d: Gazebo pairings, plugin-name distro lists and environment defaults
# (sources: tests/reference_models_5d.py comments and tests/distro_status.py)
# ---------------------------------------------------------------------------

_GAZEBO_CODENAMES = ('fortress', 'garden', 'harmonic', 'ionic', 'jetty', 'rotary')


def _md_table_after(path, heading):
    """Rows of the first table in a section, as lists of stripped cells (header first)."""
    rows = []
    for line in _md_section(path, heading).splitlines():
        if line.startswith('|'):
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            if not all(set(c) <= set('-: ') for c in cells):
                rows.append(cells)
        elif rows:
            break
    return rows


def _distro_of(cell):
    from tests import distro_status
    word = cell.split()[0].lower() if cell.split() else ''
    return word if word in distro_status.DISTROS else None


def _gazebo_matrix(path=SIMULATION_MD):
    rows = _md_table_after(path, 'Gazebo version matrix')
    header, body = rows[0], rows[1:]
    out = {}
    for cells in body:
        row = dict(zip(header, cells))
        distro = _distro_of(cells[0])
        gazebo = [c for c in _GAZEBO_CODENAMES if c in cells[1].lower()]
        notes = row.get('Notes', '').lower()
        negated = re.search(r'\bnot (?:recommended|for new projects)', notes)
        out[distro] = {'gazebo': gazebo,
                       'recommended': ('recommended' in notes or 'new projects' in notes) and not negated,
                       'eol': 'end-of-life' in notes or 'end of life' in notes or '(eol)' in cells[0].lower()}
    return out


def _greenfield_distro():
    m = re.search(r'greenfield project with no constraint, the latest LTS is \*\*(\w+)', _read(PRINCIPLES_MD))
    return m.group(1).lower()


class TestGazeboMatrix5d:
    """simulation.md §1 against the Gazebo installation guide and rosdistro status."""

    def test_gazebo_matrix_matches_released_pairing(self):
        from tests import reference_models_5d as models
        matrix = _gazebo_matrix()
        assert set(matrix) == set(models.DISTROS)
        for distro, row in matrix.items():
            assert row['gazebo'] == [models.GAZEBO_DEFAULT[distro]], (distro, row)

    def test_gazebo_matrix_status_consistent_with_rosdistro_and_greenfield(self):
        from tests import distro_status, reference_models_5d as models
        matrix = _gazebo_matrix()
        assert _greenfield_distro() == models.GAZEBO_RECOMMENDED_NEW
        assert [d for d, row in matrix.items() if row['recommended']] == [models.GAZEBO_RECOMMENDED_NEW]
        for distro in distro_status.END_OF_LIFE:
            assert matrix[distro]['eol'] and not matrix[distro]['recommended'], distro
        assert not any(matrix[d]['eol'] for d in distro_status.SUPPORTED)

    def test_matrix_parser_control(self, tmp_path):
        doc = tmp_path / 'sim.md'
        doc.write_text('## 1. Gazebo version matrix\n\n| ROS 2 Distro | Gazebo Version | Notes |\n|---|---|---|\n'
                       '| Jazzy | Harmonic (LTS) | Recommended for new projects |\n'
                       '| Kilted | Ionic | end-of-life; not for new projects |\n'
                       '| Rolling | Jetty / latest | Tracks latest Gazebo |\n')
        assert _gazebo_matrix(str(doc)) == {
            'jazzy': {'gazebo': ['harmonic'], 'recommended': True, 'eol': False},
            'kilted': {'gazebo': ['ionic'], 'recommended': False, 'eol': True},
            'rolling': {'gazebo': ['jetty'], 'recommended': False, 'eol': False}}


def _install_claims(path):
    """(distro or None, package targets, forbidden) per apt install line in simulation.md §1."""
    from tests import reference_models_5d as models
    section = _md_section(path, 'Gazebo version matrix')
    claims = []
    for block in re.findall(r'```bash\n(.*?)```', section, re.S):
        for line in block.splitlines():
            targets = models.apt_install_targets(line)
            if not targets:
                continue
            comment = line.split('#', 1)[1] if '#' in line else ''
            forbidden = bool(re.search(r'\bDO NOT\b|\bWRONG\b|\bnever\b', comment, re.I))
            distro = next((d for d in models.DISTROS if re.search(rf'\b{d}\b', comment, re.I)), None)
            claims.append((distro, targets, forbidden))
    return claims


def _pairing_problems(claims):
    from tests import reference_models_5d as models
    problems = []
    for distro, targets, forbidden in claims:
        for target in targets:
            gz = re.fullmatch(r'gz-(\w+)', target)
            ros = re.fullmatch(r'ros-(\w+)-ros-gz(\w*)', target)
            if gz and forbidden and distro:
                status = models.gazebo_pairing_status(distro, gz.group(1))
                if status != 'incompatible':
                    problems.append(f'{distro}+{gz.group(1)} is "{status}", not forbidden')
            elif ros and not forbidden:
                d, suffix = ros.group(1), ros.group(2)
                if suffix and suffix in models.GAZEBO_NAMES:
                    if models.GAZEBO_OSRF_BINARIES.get((d, suffix)) != target:
                        problems.append(f'{target}: no such binary for {d}+{suffix}')
                elif suffix:
                    problems.append(f'{target}: unknown ros_gz package')
    return problems


class TestGazeboNonDefaultPairings5d:
    """Humble + Harmonic is a caution pairing with non-official binaries, not a forbidden one."""

    def test_gazebo_caution_pairings_are_not_forbidden(self):
        claims = _install_claims(SIMULATION_MD)
        assert claims
        assert _pairing_problems(claims) == []

    def test_gazebo_nondefault_pairing_names_replacement(self):
        from tests import reference_models_5d as models
        section = _md_section(SIMULATION_MD, 'Gazebo version matrix')
        flat = ' '.join(section.split())
        named = {(d, g) for d, g in models.GAZEBO_CAUTION
                 if re.search(rf'\b{d}\b \+ \b{g}\b', flat, re.I)}
        assert named, 'the section names no caution pairing'
        for pairing in named:
            binary = models.GAZEBO_OSRF_BINARIES.get(pairing)
            # A pairing with OSRF binaries names them; any other one names the source build.
            assert (binary and binary in section) or 'from source' in flat, pairing
        installed = {t for _, targets, forbidden in _install_claims(SIMULATION_MD) if not forbidden for t in targets}
        assert set(models.GAZEBO_OSRF_BINARIES.values()) <= installed | set(re.findall(r'ros-\w+-ros-gz\w+', section))

    def test_pairing_rule_controls(self):
        assert _pairing_problems([('humble', ['gz-harmonic'], True)]) == ['humble+harmonic is "caution", not forbidden']
        assert _pairing_problems([('jazzy', ['gz-fortress'], True)]) == []       # an incompatible pairing
        assert _pairing_problems([(None, ['ros-humble-ros-gzharmonic'], False)]) == []
        assert _pairing_problems([(None, ['ros-jazzy-ros-gzionic'], False)]) == [
            'ros-jazzy-ros-gzionic: no such binary for jazzy+ionic']


_DISTRO_WORD = re.compile(r'\b(Humble|Jazzy|Kilted|Lyrical|Rolling)\b(\s*\((?:end-of-life|EOL)\))?')


def _plugin_name_lists(path=SIMULATION_MD):
    """Distro lists attached to the gz_ros2_control plugin names (prose and SDF comment)."""
    text = _read(path)
    lists = []
    m = re.search(r'\*\*Distro-specific plugin names\*\*:(.*?)`gz_ros2_control/GazeboSimSystem`', text, re.S)
    if m:
        lists.append(m.group(1))
    lists += re.findall(r'<!--([^>]*)-->\s*\n<plugin filename="gz_ros2_control-system"', text)
    return lists


def _distro_list_problems(segment):
    from tests import distro_status, reference_models_5d as models
    mentioned = {w.lower(): bool(eol) for w, eol in _DISTRO_WORD.findall(segment)}
    problems = [f'{d}: unverified plugin name' for d in mentioned if d not in models.GZ_ROS2_CONTROL_DISTROS]
    problems += [f'{d} is end-of-life but listed without a mark' for d, marked in mentioned.items()
                 if d in distro_status.END_OF_LIFE and not marked]
    if re.search(r'\bcurrent\b', segment, re.I):
        current = {d for d, marked in mentioned.items() if not marked}
        problems += [f'"current" list omits {d}' for d in sorted(distro_status.SUPPORTED - current)]
    return problems


class TestPluginNameDistroLists5d:
    def test_plugin_name_distro_lists_follow_rosdistro_status(self):
        lists = _plugin_name_lists()
        assert len(lists) == 2
        assert [p for seg in lists for p in _distro_list_problems(seg)] == []

    def test_controls(self):
        assert _distro_list_problems('All current distros (Humble, Jazzy, Kilted) now use') == [
            'kilted is end-of-life but listed without a mark',
            '"current" list omits lyrical', '"current" list omits rolling']
        assert _distro_list_problems(' Humble / Jazzy / Kilted (end-of-life) / Lyrical / Rolling ') == []


class TestEnvironmentDefaults5d:
    """deployment.md environment table: the Default column describes the unset behaviour."""

    def test_env_table_rcutils_color_default_matches_rcutils(self):
        from tests import reference_models_5d as models
        rows = _md_table_after(DEPLOYMENT_MD, 'Essential ROS 2 environment variables')
        header, body = rows[0], rows[1:]
        assert header == ['Variable', 'Purpose', 'Default']
        table = {cells[0].strip('`'): cells[2] for cells in body}
        assert table['ROS_DOMAIN_ID'] == '0'  # parser control on another row
        for var, behaviour in models.ENV_DEFAULT_BEHAVIOUR.items():
            assert models.normalise_env_default(table[var]) == behaviour, (var, table[var])

    def test_normaliser_controls(self):
        from tests import reference_models_5d as models
        assert models.normalise_env_default('`1` (enabled)') != 'auto-tty'
        assert models.normalise_env_default('1') == 'on'
        assert models.normalise_env_default('unset: auto, color only on a terminal') == 'auto-tty'
