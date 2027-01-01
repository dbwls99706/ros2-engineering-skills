#!/usr/bin/env python3
"""Check the integrity and completeness of externally collected A/B captures.

Does not call a model, grade answers, or establish that a claimed model/client
produced the files. A valid bundle is a prerequisite for human review, not a
performance claim. No data, missing pairs, and changed files are failures.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import stat
from pathlib import Path, PurePosixPath
import re
import sys

SHA256 = re.compile(r'[0-9a-f]{64}\Z')
REVISION = re.compile(r'[0-9a-f]{40}\Z')
HELPER_VERSION = re.compile(r'(\d{1,9})\.(\d{1,9})\.(\d{1,9})\Z')
# benchmark_capture.py records the prompt digests at init, and refuses a prompt that is no text,
# since this version.
PROMPTS_SINCE = (0, 2, 0)
MAX_FILE_BYTES = 20 * 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_regular_bytes(path):
    """Read one bounded snapshot, rejecting FIFOs/devices before reading.

    O_NONBLOCK prevents a POSIX FIFO open from waiting for a writer. This is
    input validation, not a sandbox against hostile concurrent filesystem edits.
    """
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        require(stat.S_ISREG(info.st_mode), 'Input must be a regular file: ' + str(path))
        require(info.st_size <= MAX_FILE_BYTES, 'Input file exceeds 20 MiB')
        data = handle.read(MAX_FILE_BYTES + 1)
        require(len(data) <= MAX_FILE_BYTES, 'Input file exceeds 20 MiB')
    return data


def parse_object(data):
    def unique(pairs):
        out = {}
        for key, value in pairs:
            require(key not in out, 'Duplicate JSON key: ' + key)
            out[key] = value
        return out

    def constant(value):
        raise ValueError('Nonstandard JSON value: ' + value)
    result = json.loads(data.decode('utf-8'), object_pairs_hook=unique, parse_constant=constant)
    require(isinstance(result, dict), 'JSON root must be an object')
    return result


def load_object(path):
    return parse_object(read_regular_bytes(path))


def local_file(root, relative, allow_empty=False):
    require(isinstance(relative, str) and bool(relative), 'Artifact path is empty')
    path = PurePosixPath(relative)
    require(not path.is_absolute() and '..' not in path.parts
            and '\\' not in relative and ':' not in relative,
            'Artifact paths must stay inside their bundle')
    target = (root / relative).resolve()
    require(target.is_relative_to(root.resolve()) and target.is_file(),
            'Artifact is missing or escapes the bundle: ' + relative)
    require((0 if allow_empty else 1) <= target.stat().st_size <= MAX_FILE_BYTES,
            'Artifact is empty or exceeds 20 MiB: ' + relative)
    return target


def digest(path):
    return hashlib.sha256(read_regular_bytes(path)).hexdigest()


def is_blank(text):
    """Whether *text* shows nothing: some editors write a byte order mark even into an empty file."""
    return not text.removeprefix('\ufeff').strip()


def artifact(root, spec, allow_empty=False, strict=False):
    require(isinstance(spec, dict), 'Artifact must contain path and sha256')
    sha = spec.get('sha256')
    require(isinstance(sha, str) and SHA256.fullmatch(sha), 'Invalid artifact SHA-256')
    path = local_file(root, spec.get('path'), allow_empty=allow_empty)
    data = read_regular_bytes(path)
    require(hashlib.sha256(data).hexdigest() == sha, 'Artifact hash mismatch: ' + spec['path'])
    text = data.decode('utf-8')
    blank = is_blank(text) if strict else not text.strip()
    require(allow_empty or not blank, 'Blank text artifact')
    return path


def file_identity(path):
    """What makes two names one file: a hard link has another path but the same inode.

    Some file systems report no inode; there the path has to do.
    """
    info = os.stat(path)
    return (info.st_dev, info.st_ino) if info.st_ino else str(path)


def nonempty(value, field):
    require(isinstance(value, str) and bool(value.strip()), field + ' must be a string')


def execution_state(run, schema, condition):
    """Availability is the treatment; loading and execution are observed outcomes."""
    loaded = run.get('skill_loaded')
    if schema == 1:
        require(run.get('execution_status', 'completed') == 'completed',
                'Schema 1 cannot record failed attempts; use schema 2')
        require(type(loaded) is bool and loaded == (condition == 'on'),
                'skill_loaded contradicts the run condition')
        return 'completed'
    status = run.get('execution_status')
    require(status in ('completed', 'failed', 'timed_out'), 'Invalid execution_status')
    require('skill_loaded' in run and (type(loaded) is bool or loaded is None),
            'skill_loaded must record true, false, or an explicit null observation')
    require(not (condition == 'off' and loaded is True), 'Control run loaded the skill')
    if status != 'completed':
        nonempty(run.get('error'), 'error for failed/timed_out attempt')
    if 'duration_seconds' in run:
        duration = run['duration_seconds']
        require((type(duration) is int or (type(duration) is float and math.isfinite(duration))) and duration >= 0,
                'duration_seconds must be finite and nonnegative')
    require('output' in run, 'Output must be recorded explicitly, even when null')
    require(run['output'] is not None or status != 'completed',
            'A completed attempt requires its output artifact, even when empty')
    return status


# benchmark_capture.py uses the checks from here to validate() too, so that it refuses at once
# what this verifier would refuse after all sessions have been run.

def check_suite_schema(suite):
    require(type(suite.get('schema_version')) is int
            and suite['schema_version'] == 1, 'Unsupported suite schema')


def check_identity(manifest):
    """Check who ran the experiment, with what, and where."""
    for field in ('model', 'client', 'client_version'):
        nonempty(manifest.get(field), field)
    environment = manifest.get('environment')
    require(isinstance(environment, dict) and bool(environment),
            'A reproducible environment description is required')
    for field in ('os', 'ros_distro', 'rmw', 'workspace_revision', 'tool_permissions'):
        nonempty(environment.get(field), 'environment.' + field)
    require(isinstance(manifest.get('generation_parameters'), dict),
            'generation_parameters must be recorded, even when empty')
    if 'skill_revision_binding' in manifest:
        require(manifest['skill_revision_binding'] in ('verified_checkout', 'asserted'),
                'skill_revision_binding must be verified_checkout or asserted')


def check_suite_size(suite):
    trials = suite.get('trials')
    require(type(trials) is int and 1 <= trials <= 100, 'Suite trials must be an integer between 1 and 100')
    cases = suite.get('cases')
    require(isinstance(cases, list) and 1 <= len(cases) <= 100,
            'Suite must declare between 1 and 100 cases before capture')


def check_case(case, known):
    """Check one case of the suite; *known* holds the ids of the cases before it."""
    require(isinstance(case, dict), 'Case must be an object')
    case_id = case.get('id')
    nonempty(case_id, 'case.id')
    require(case_id not in known, 'Duplicate suite case')
    criteria = case.get('criteria')
    require(isinstance(criteria, list) and bool(criteria)
            and all(isinstance(c, str) and c.strip() for c in criteria),
            'Each case needs a preregistered rubric')


def prompt_digest(suite_dir, case, as_text=True):
    """Return the SHA-256 of the exact bytes of a prompt; with *as_text* they must be text in UTF-8.

    No encoding is guessed: text in another one can look right in an editor, but
    these bytes would not say what the session was asked.
    """
    name = case.get('prompt')
    data = read_regular_bytes(local_file(suite_dir, name))
    if as_text:
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError:
            raise ValueError('Prompt is not UTF-8 text, save it as UTF-8: ' + name) from None
        # UTF-16 without a byte order mark can be valid UTF-8 with these characters.
        require('\0' not in text, 'Prompt has NUL characters, save it as UTF-8: ' + name)
        require(not is_blank(text), 'Prompt is blank: ' + name)
    return hashlib.sha256(data).hexdigest()


def records_prompts(manifest):
    """Whether init of the helper that wrote this manifest recorded the prompt digests.

    A manifest of an older helper (harness_version 0.1.0) and one written by hand
    (no harness_version) have none, and stay valid without them.
    """
    version = manifest.get('harness_version')
    match = HELPER_VERSION.match(version) if isinstance(version, str) else None
    return match is not None and tuple(map(int, match.groups())) >= PROMPTS_SINCE


def check_prompts(manifest, digests):
    """Compare the prompt files with the digests that init recorded, when there have to be some."""
    if 'prompts' not in manifest:
        require(not records_prompts(manifest),
                'The prompts field is missing, but harness_version %s records it'
                % manifest.get('harness_version'))
        return
    recorded = manifest['prompts']
    require(isinstance(recorded, dict) and all(
        isinstance(sha, str) and SHA256.match(sha) for sha in recorded.values()),
        'prompts must map each case id to a SHA-256')
    require(set(recorded) == set(digests), 'prompts must name exactly the cases of the suite')
    for case_id, sha in digests.items():
        require(recorded[case_id] == sha, 'Prompt changed since init: ' + case_id)


def slots(suite):
    return {(case['id'], trial, condition) for case in suite['cases']
            for trial in range(1, suite['trials'] + 1) for condition in ('on', 'off')}


def check_run(run, schema, expected, digests, observed, sessions, now=None):
    """Check a run apart from its artifacts and return its execution status.

    *observed* and *sessions* hold the slots and the session ids of the runs
    before it. Without *now*, a date in the future is not refused.
    """
    require(isinstance(run, dict), 'Run must be an object')
    case, trial, condition = run.get('case_id'), run.get('trial'), run.get('condition')
    require(isinstance(case, str) and type(trial) is int
            and isinstance(condition, str), 'Invalid run key types')
    key = (case, trial, condition)
    require(key in expected and key not in observed, 'Unexpected or duplicate run: ' + str(key))
    observed.add(key)
    nonempty(run.get('session_id'), 'session_id')
    require(run['session_id'] not in sessions, 'Sessions must be isolated across runs')
    sessions.add(run['session_id'])
    status = execution_state(run, schema, condition)
    nonempty(run.get('captured_at'), 'captured_at')
    captured = datetime.fromisoformat(run['captured_at'].replace('Z', '+00:00'))
    require(captured.tzinfo is not None and (now is None or captured <= now),
            'captured_at needs a timezone and cannot be in the future')
    require(run.get('prompt_sha256') == digests[case], 'Prompt differs from the suite')
    return status


def validate(manifest_path, suite_path, now=None):
    errors = []
    pairs_checked = 0
    outcomes = {'completed': 0, 'failed': 0, 'timed_out': 0}
    unknown_loading = 0
    try:
        manifest_path, suite_path = Path(manifest_path), Path(suite_path)
        manifest = load_object(manifest_path)
        suite_data = read_regular_bytes(suite_path)
        suite = parse_object(suite_data)
        require(type(manifest.get('schema_version')) is int
                and manifest['schema_version'] in (1, 2), 'Unsupported capture schema')
        schema = manifest['schema_version']
        check_suite_schema(suite)
        revision = manifest.get('skill_revision')
        require(isinstance(revision, str) and REVISION.fullmatch(revision),
                'skill_revision must be a full commit SHA')
        require(manifest.get('suite_sha256') == hashlib.sha256(suite_data).hexdigest(),
                'Suite hash mismatch')
        check_identity(manifest)
        check_suite_size(suite)
        recorded = records_prompts(manifest)  # a record of an older helper keeps the result that it had
        digests = {}
        for case in suite['cases']:
            check_case(case, digests)
            digests[case['id']] = prompt_digest(suite_path.parent, case, as_text=recorded)
        check_prompts(manifest, digests)
        runs = manifest.get('runs')
        require(isinstance(runs, list) and 1 <= len(runs) <= 20000,
                'No captured runs or too many runs')
        expected = slots(suite)
        observed, sessions, trace_files, output_files = set(), set(), set(), set()
        now = now or datetime.now(timezone.utc)
        for run in runs:
            outcomes[check_run(run, schema, expected, digests, observed, sessions, now)] += 1
            unknown_loading += int(run.get('skill_loaded') is None)
            output = (None if schema == 2 and run['output'] is None else
                      file_identity(artifact(manifest_path.parent, run.get('output'), allow_empty=schema == 2)))
            trace = file_identity(artifact(manifest_path.parent, run.get('trace'), strict=recorded))
            require(output != trace, 'Answer and execution trace must be separate files')
            require(trace not in trace_files and trace not in output_files
                    and (output is None or (output not in output_files and output not in trace_files)),
                    'Each run needs its own output and trace artifacts')
            trace_files.add(trace)
            if output is not None:
                output_files.add(output)
        require(observed == expected, 'Missing paired runs: ' + str(sorted(expected - observed)))
        pairs_checked = len(expected) // 2
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        errors.append(str(exc))
    return {'status': 'invalid' if errors else 'integrity_valid',
            'pairs_checked': pairs_checked, 'errors': errors,
            'execution_outcomes': outcomes if not errors else None,
            'unknown_loading_observations': unknown_loading if not errors else None,
            'boundary': 'File integrity only; model authenticity, trigger behavior, '
                        'answer quality, and safety require separate review.'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--suite', type=Path, required=True)
    args = parser.parse_args(argv)
    result = validate(args.manifest, args.suite)
    print(json.dumps(result, indent=2))
    return int(bool(result['errors']))


if __name__ == '__main__':
    sys.exit(main())
