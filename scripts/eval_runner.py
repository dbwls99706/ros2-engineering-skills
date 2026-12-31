#!/usr/bin/env python3
"""Skills 2.0 Eval Runner — Structural smoke check for skill evals.

Loads eval definitions from eval.yaml, validates that prompt/expected files
exist, and reports whether each expected file's text addresses the keywords
declared in its criteria. This is a *structural* check: it does not invoke
Claude, does not execute the skill, and does not measure model accuracy.

A criterion "passes" when at least 30% of its non-stop-word tokens appear
(case-insensitively) in the expected file. The threshold and matching are
deliberately permissive — the goal is to catch missing or empty fixtures,
not to score model output. Treat the pass rate as a fixture-quality
indicator, not a benchmark.

Usage:
    python eval_runner.py [--eval-dir DIR] [--eval-name NAME] [--json] [--verbose]
    python eval_runner.py --parity [--history-dir DIR] [--no-history] [--json]

Exit codes:
    0 - No scored failures; exploratory missing-data states are not a pass
    1 - Scored failure, invalid data, history failure, or required capture missing
    2 - Configuration error or lexical deprecation review signal (parity)
"""

__version__ = '1.3.0'

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
from fractions import Fraction
import hashlib
import math
import ntpath
import json
import os
import re
import stat
import sys
import time

if sys.platform == 'win32':
    import msvcrt
else:
    import fcntl


def _import_yaml():
    """Import PyYAML lazily, only on the execution path that needs it.

    Importing (or asking for --help from) this module must not require
    PyYAML: the module is imported by the test suite and the CLI should
    print usage on a bare environment. Only actually running evals needs
    the dependency, so the friendly failure lives here, not at module
    import time.
    """
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        print('Error: PyYAML is required to run evals — install the '
              'development dependencies first: '
              'pip install -r requirements-dev.txt', file=sys.stderr)
        sys.exit(2)
    return yaml


MAX_TEXT_BYTES = 20 * 1024 * 1024
NAME_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
DEVICE_PATTERN = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.I)
# One of these lies in the root of a copy made by an installer of this bundle.
# A file added to such a copy is a local change and stops its next update.
INSTALL_RECORDS = ('INSTALL_PROVENANCE.json', 'LEGACY_INSTALL.json')
HISTORY_LOCK_SECONDS = 10
# Windows locks bytes and keeps others from reading them, so this one is behind the end of any
# history file (see MAX_TEXT_BYTES).
HISTORY_LOCK_BYTE = 1 << 30


def _assessment_scope():
    """Lexical matches, including critical ones, never certify answer quality."""
    return {
        'scoring_method': 'lexical_coverage',
        'quality_verdict': 'not_assessed',
        'semantic_review_required': True,
    }


def _valid_name(value):
    return (isinstance(value, str) and NAME_PATTERN.fullmatch(value) is not None
            and not value.endswith('.') and DEVICE_PATTERN.match(value) is None)


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _exact(value):
    """The number as it was written: 0.1 is one tenth, not the nearest binary fraction."""
    return Fraction(repr(value)) if isinstance(value, float) else Fraction(value)


def _shown(value, digits, threshold=None):
    """*value* rounded for a report; only for reading, no decision may use it.

    It gets more digits while the rounded number would contradict the decision:
    4.996 against a threshold of 5 is not shown as 5.0.
    """
    number = float(value)
    for places in range(digits, 17):
        rounded = round(number, places)
        if threshold is None or (_exact(rounded) >= threshold) == (value >= threshold):
            return rounded
    return number


def _signed(number, digits):
    """A delta of a report as text, with at least *digits* decimals and none dropped."""
    text = f'{number:+.{digits}f}'
    return text if float(text) == number else f'{number:+}'


def _resolve_within(base_dir, rel_path):
    """Resolve a portable relative path, rejecting escapes and absolute paths.

    This is a snapshot check, not a sandbox against concurrent hostile writes.
    """
    if (not isinstance(rel_path, str) or not rel_path.strip()
            or '\x00' in rel_path or '\\' in rel_path
            or ntpath.splitdrive(rel_path)[0] or os.path.isabs(rel_path)):
        return None
    try:
        base = os.path.realpath(base_dir)
        candidate = os.path.realpath(os.path.join(base, rel_path))
        if os.path.commonpath([base, candidate]) != base:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return candidate


def _read_text(filepath, names=None):
    """Read bounded regular UTF-8 text; never turn an I/O error into a score.

    *names*, a set, receives what identifies the file that was read: its path and
    its inode, which a hard link or another letter case does not change. Some
    file systems report no inode.
    """
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    fd = os.open(filepath, flags)
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Not a regular file: {filepath}')
        if names is not None:
            names.add(os.path.normcase(os.path.realpath(filepath)))
            if info.st_ino:
                names.add((info.st_dev, info.st_ino))
        if info.st_size > MAX_TEXT_BYTES:
            raise ValueError(f'File exceeds {MAX_TEXT_BYTES} bytes: {filepath}')
        data = handle.read(MAX_TEXT_BYTES + 1)
        if len(data) > MAX_TEXT_BYTES:
            raise ValueError(f'File exceeds {MAX_TEXT_BYTES} bytes: {filepath}')
    return data.decode('utf-8')


def load_eval_config(eval_dir):
    """Reject malformed manifests, including duplicate keys and ambiguous names."""
    yaml = _import_yaml()

    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(loader, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            try:
                if key in result:
                    raise ValueError(f'Duplicate YAML key: {key}')
                result[key] = loader.construct_object(value_node, deep=deep)
            except TypeError as exc:
                raise ValueError('YAML mapping keys must be scalar') from exc
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    # YAML implicitly types ISO dates/timestamps. Keep manifest metadata JSON
    # compatible, with the same spelling and hash as an explicitly quoted value.
    UniqueLoader.add_constructor('tag:yaml.org,2002:timestamp', UniqueLoader.construct_scalar)
    config_path = _resolve_within(eval_dir, 'eval.yaml')
    try:
        if config_path is None:
            raise ValueError('eval.yaml escapes eval directory')
        config = _load_config(yaml, _read_text(config_path), UniqueLoader)
        _validate_config_shape(config)
    except (OSError, UnicodeError, ValueError, RecursionError, yaml.YAMLError) as exc:
        print(f'Error: invalid eval.yaml: {exc}', file=sys.stderr)
        raise SystemExit(2) from exc
    return config


def _load_config(yaml, text, loader):
    """yaml.load() of eval.yaml; a value PyYAML cannot build is a ValueError, not a traceback.

    Only the load is inside this boundary: a defect of the shape check below
    must still surface. The words are those of source_encoding.load_yaml
    (tests/test_workspace_units.py), which this module does not import.
    """
    try:
        return yaml.load(text, Loader=loader)
    except (yaml.YAMLError, ValueError):
        raise  # 'invalid eval.yaml' with the parser's or this loader's own words
    except Exception as exc:  # noqa: BLE001 - PyYAML building a value (!!bool maybe: KeyError)
        raise ValueError('YAML value that cannot be read: ' + type(exc).__name__) from exc


def _validate_config_shape(config):
    if not isinstance(config, dict):
        raise ValueError('eval.yaml must be a YAML mapping')
    entries = config.get('evals')
    if not isinstance(entries, list) or not entries:
        raise ValueError('"evals" must be a non-empty list')
    names = set()
    for entry in entries:
        if not isinstance(entry, dict) or not _valid_name(entry.get('name')):
            raise ValueError('Each eval must have a portable, non-empty name')
        name = entry['name'].casefold()
        if name == 'readme':  # in any letter case: some file systems do not tell them apart
            raise ValueError(f'Eval name {entry["name"]!r} is reserved: outputs/README.md and '
                             'outputs_baseline/README.md are guides and would be scored as captured answers')
        if name in names:
            raise ValueError(f'Duplicate eval name: {entry["name"]}')
        names.add(name)
    try:
        json.dumps(config, sort_keys=True, allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError('Manifest must contain finite JSON-compatible values') from exc
    parity = config.get('parity_test')
    if parity is not None:
        if not isinstance(parity, dict):
            raise ValueError('parity_test must be a mapping')
        threshold = parity.get('threshold', 5.0)
        count = parity.get('consecutive_failures_for_deprecation', 3)
        if not _finite_number(threshold) or not -100 <= threshold <= 100:
            raise ValueError('parity threshold must be finite, in [-100, 100]')
        if type(count) is not int or not 1 <= count <= 1000:
            raise ValueError('consecutive_failures_for_deprecation must be an integer in [1, 1000]')


def validate_eval_entry(entry, eval_dir):
    """Validate fields and fixture paths without mutating the manifest."""
    if not isinstance(entry, dict):
        return ['Eval entry must be a mapping']
    errors = []
    for field in ('name', 'prompt', 'expected', 'criteria'):
        if field not in entry:
            errors.append(f'Missing required field: {field}')
    if not _valid_name(entry.get('name')):
        errors.append('Eval name must be a portable filename, not a path')
    for field in ('prompt', 'expected'):
        if field not in entry:
            continue
        path = _resolve_within(eval_dir, entry[field])
        if path is None:
            errors.append(f'{field.title()} path escapes eval dir or is not relative: {entry[field]!r}')
        elif not os.path.isfile(path):
            errors.append(f'{field.title()} file not found or not regular: {path}')
    criteria = entry.get('criteria')
    if not isinstance(criteria, list) or not criteria:
        errors.append('"criteria" must be a non-empty list')
    else:
        ids = set()
        for i, criterion in enumerate(criteria):
            if isinstance(criterion, dict):
                description = criterion.get('description')
                if not isinstance(description, str) or not description.strip():
                    errors.append(f'Criterion {i} missing "description" or empty text')
                if 'critical' in criterion and type(criterion['critical']) is not bool:
                    errors.append(f'Criterion {i} critical must be Boolean')
                if 'id' in criterion:
                    identifier = criterion['id']
                    if not _valid_name(identifier) or identifier in ids:
                        errors.append(f'Criterion {i} id must be unique and portable')
                    else:
                        ids.add(identifier)
            elif not isinstance(criterion, str) or not criterion.strip():
                errors.append(f'Criterion {i} must be a non-empty string or dict')
        try:
            pairs = _extract_criteria_with_weights(criteria)
            total = sum(_exact(weight) for _, weight in pairs)
            if not 0 < total <= sys.float_info.max:
                errors.append('Criteria must have a positive finite total weight')
        except ValueError as exc:
            errors.append(str(exc))
    if 'timeout' in entry:
        if not _finite_number(entry['timeout']):
            errors.append('"timeout" must be a finite number')
        elif entry['timeout'] <= 0:
            errors.append('"timeout" must be positive')
    return errors


def load_file_content(filepath):
    """Compatibility helper. Scoring uses _read_text to retain actual errors."""
    try:
        return _read_text(filepath)
    except (OSError, UnicodeError, ValueError):
        return ''


def extract_criteria_text(criteria):
    """Extract text descriptions from criteria list (supports str and dict)."""
    texts = []
    for c in criteria:
        if isinstance(c, str):
            texts.append(c)
        elif isinstance(c, dict):
            texts.append(c.get('description', str(c)))
    return texts


# Quotes, brackets and Markdown around a term.
_WRAPPING = '"\'`*.,;:!?()[]{}<>\u201c\u201d\u2018\u2019\u2026'
# A lower-case term like this is the name of something (--log-level, /cmd_vel, rclcpp::qos,
# best_effort, setup.py) and not a word: it has no inflections, and a part of it is another name.
_NAME_TERM = re.compile(r'^\W|::|_|[^\W\d]\w*\.\w')
# Only these characters continue a name, so that a particle of another script may follow it.
_NAME_CHAR = 'a-z0-9_'
_JOIN = r'(?:::|:=|->|[./=])'
# What may stand between two parts of a name in another notation: a join, or up to three words when
# nothing else is joined to the first part ("from rclpy.node import Node", "ROS_DOMAIN_ID to 42").
# The kind of an interface may be there or not (geometry_msgs/Twist, geometry_msgs/msg/Twist).
_NAME_GAP = (rf'(?:{_JOIN}(?:msg|srv|action)\b)?'
             rf'(?:{_JOIN}|(?!{_JOIN}\w)\W+(?:\w+\W+){{0,3}}?)')


def _name_matches(name, expected_lower):
    """Return True if *expected_lower* has *name*, a term of _NAME_TERM, and not just a part of it."""
    if not re.match(r'\w', name):
        # An option, a path, a substitution: --log is not --log-level, /scan is not /scan/filtered or ~/scan.
        return re.search(rf'(?<![{_NAME_CHAR}~-]){re.escape(name)}'
                         + (rf'(?![{_NAME_CHAR}]|[-/]\w)' if re.match(r'\w', name[-1]) else ''),
                         expected_lower) is not None
    parts = re.findall(r'\w+', name)
    if len(parts[-1]) > 3 and parts[-1].endswith('s') and not parts[-1].endswith('ss'):
        parts[-1] = parts[-1][:-1]
    # best_effort is also written best-effort and best effort.
    pattern = _NAME_GAP.join(re.sub('_+', r'[-_\\s]{1,20}', part) for part in parts)
    return re.search(rf'(?<![{_NAME_CHAR}]){pattern}s?(?![{_NAME_CHAR}])', expected_lower) is not None


def _term_matches(term, expected_lower):
    """Return True if *term* matches any word in *expected_lower*.

    A term that is a name must occur with all its parts, see _name_matches. For
    a word, matching is morphology-tolerant: a 4+ char term matches any word whose
    word boundary shares the first 4 chars AND where either side is a prefix
    of the other. This handles common inflections without a full stemmer:

        criterion 'paths'    -> matches 'path' / 'paths' / 'pathway' (no — 'paths' is not a prefix of 'pathway')
        criterion 'warnings' -> matches 'warn' / 'warning' / 'warnings' / 'warned'
        criterion 'service'  -> matches 'services' / 'serviced'
        criterion 'process'  -> 'proces' false-positive avoided (no 'proces' in real text)

    Words under 4 chars fall back to exact word-boundary matching so short
    common tokens (e.g. 'qos', 'tf') do not over-match.
    """
    if _NAME_TERM.search(term):
        return _name_matches(term, expected_lower)
    if len(term) < 4 and re.match(r'\w', term[-1]):
        return re.search(r'\b' + re.escape(term) + r'\b',
                         expected_lower) is not None
    if re.search(r'\b' + re.escape(term), expected_lower):
        return True  # also C++, 100% and compounds
    # 4-char prefix anchor: cheap pre-filter so we only run the prefix test
    # on candidate words, not on every word in the file.
    prefix = re.escape(term[:4])
    pattern = r'\b' + prefix + r'\w*\b'
    for match in re.finditer(pattern, expected_lower):
        word = match.group(0)
        # Bidirectional prefix check: morphological variant must share a stem.
        # 'paths' / 'path': 'path' (4) is prefix of both -> the shorter side
        # is always a prefix of the longer. Reject if neither is a prefix
        # of the other (e.g. 'paths' vs 'patient' — share 'pat' only).
        if word.startswith(term) or term.startswith(word):
            return True
    return False


def evaluate_criteria(expected_content, criteria_texts,
                      coverage_threshold=0.30, min_terms=3):
    """Evaluate criteria against expected content.

    This is a structural validation — it checks that the expected file
    contains content that addresses each criterion via morphology-tolerant
    keyword matching (see _term_matches).

    Args:
        expected_content: Text of the expected file.
        criteria_texts: List of criterion description strings.
        coverage_threshold: Fraction of key terms that must match for the
            criterion to pass. Default 0.30 (a permissive structural check,
            not a benchmark). Configurable via --min-coverage CLI flag.
        min_terms: Minimum number of meaningful key terms a criterion must
            have to be evaluated; shorter criteria are not informative enough
            to score and fail by default. Default 3.

    Returns:
        list[dict]: Results for each criterion with pass/fail and details.
    """
    results = []
    for criterion_text in criteria_texts:
        # Extract key terms from the criterion for matching
        key_terms = []
        words = criterion_text.lower().split()
        # Filter out common words to find meaningful key terms
        stop_words = {
            'must', 'should', 'the', 'a', 'an', 'is', 'are', 'for',
            'and', 'or', 'of', 'in', 'to', 'with', 'that', 'this',
            'be', 'have', 'has', 'not', 'from', 'at', 'by', 'on',
        }
        for word in words:
            cleaned = word.lstrip(_WRAPPING).rstrip(_WRAPPING + '-')
            # The length counts the markup: `tf` is a term, a plain tf is too short.
            if cleaned and cleaned not in stop_words and len(word.strip('"\'.,;:!?()[]{}')) > 2:
                key_terms.append(cleaned)

        expected_lower = expected_content.lower()
        matched_terms = [t for t in key_terms
                         if _term_matches(t, expected_lower)]
        coverage = Fraction(len(matched_terms), max(len(key_terms), 1))
        passed = (len(key_terms) >= min_terms
                  and coverage >= _exact(coverage_threshold))

        results.append({
            'criterion': criterion_text,
            'passed': passed,
            'coverage': _shown(coverage, 2, _exact(coverage_threshold)),
            'matched_terms': matched_terms,
            'total_terms': len(key_terms),
        })

    return results


def _extract_criteria_with_weights(criteria_entries):
    """Return declared weights; malformed values must never silently default."""
    pairs = []
    for criterion in criteria_entries:
        if isinstance(criterion, str):
            pairs.append((criterion, 1.0))
        elif isinstance(criterion, dict):
            text = criterion.get('description')
            weight = criterion.get('weight', 1.0)
            if not isinstance(text, str) or not text.strip():
                raise ValueError('Criterion must have a non-empty description')
            if not _finite_number(weight) or weight < 0:
                raise ValueError('Criterion weight must be a finite non-negative number')
            pairs.append((text, weight))
        else:
            raise ValueError('Criterion must be a string or dict')
    return pairs


def _content_path_for_source(eval_dir, eval_name, source):
    if source == 'expected':
        return None
    if not _valid_name(eval_name) or source not in ('output', 'baseline'):
        raise ValueError('Invalid capture name or source')
    sub = {'output': 'outputs', 'baseline': 'outputs_baseline'}[source]
    logical_root = os.path.join(eval_dir, sub)
    if os.path.lexists(logical_root) and not os.path.isdir(logical_root):
        raise ValueError(f'{sub} is not a readable directory')
    root = _resolve_within(eval_dir, sub)
    if root is None:
        raise ValueError(f'{sub} escapes eval directory')
    candidate = _resolve_within(root, f'{eval_name}.md')
    if candidate is None:
        raise ValueError(f'Capture escapes {sub} directory')
    return candidate


def _digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def run_eval(entry, eval_dir, verbose=False,
             coverage_threshold=0.30, pass_rate_threshold=80.0,
             content_source='expected', evidence=None):
    """Score valid text only; missing captures and damaged files are distinct.

    *evidence*, a dict, receives what a comparison needs and a report does not
    show: the exact 'pass_rate', and 'names' of the capture (see _read_text).
    """
    start = time.monotonic()
    name = entry.get('name', '<unknown>') if isinstance(entry, dict) else '<unknown>'

    def failure(errors, status='error'):
        return {**_assessment_scope(), 'name': name, 'status': status, 'errors': errors,
                'execution_time_ms': round((time.monotonic() - start) * 1000, 1),
                'criteria_results': [], 'pass_rate': 0.0,
                'content_source': content_source}

    errors = validate_eval_entry(entry, eval_dir)
    if content_source not in ('expected', 'output', 'baseline'):
        errors.append('Unknown content source')
    if (not _finite_number(coverage_threshold) or not 0 <= coverage_threshold <= 1
            or not _finite_number(pass_rate_threshold) or not 0 <= pass_rate_threshold <= 100):
        errors.append('Invalid scoring thresholds')
    if errors:
        return failure(errors)
    try:
        prompt_path = _resolve_within(eval_dir, entry['prompt'])
        expected_path = _resolve_within(eval_dir, entry['expected'])
        if prompt_path is None or expected_path is None:
            raise ValueError('Fixture path escapes eval directory')
        prompt_content = _read_text(prompt_path)
        fixture = _read_text(expected_path)
        if not prompt_content.strip():
            return failure([f'Empty prompt file: {prompt_path}'])
        if not fixture.strip():
            return failure([f'Empty expected file: {expected_path}'])
        content_path = expected_path
        if content_source == 'expected':
            content = fixture
        else:
            content_path = _content_path_for_source(eval_dir, name, content_source)
            # A dangling link is damaged input, not an absent capture.
            logical = os.path.join(eval_dir, {'output': 'outputs', 'baseline': 'outputs_baseline'}[content_source],
                                   f'{name}.md')
            if not os.path.exists(content_path) and not os.path.lexists(logical):
                result = failure([], 'skipped')
                result['reason'] = f'No {content_source} captured yet: {content_path}'
                return result
            names = set()
            if evidence is not None:
                evidence['names'] = names  # known also when the text is refused
            content = _read_text(content_path, names)
        if not content.strip():
            return failure([f'Empty {content_source} file: {content_path}'])
    except (OSError, UnicodeError, ValueError) as exc:
        return failure([f'Cannot read eval input: {exc}'])

    pairs = _extract_criteria_with_weights(entry['criteria'])
    criteria_results = evaluate_criteria(content, [text for text, _ in pairs],
                                         coverage_threshold=coverage_threshold)
    critical_failures = []
    for i, (result, (_, weight), criterion) in enumerate(zip(criteria_results, pairs, entry['criteria'])):
        result['weight'] = float(weight)
        critical = isinstance(criterion, dict) and criterion.get('critical', False)
        result['critical'] = critical
        if critical and not result['passed']:
            critical_failures.append(criterion.get('id', f'criterion_{i}'))
    # Exact numbers up to the decision. In binary fractions 29 of 50 is less than
    # 58 %, and a rounded rate can be on the other side of the threshold.
    total = sum(_exact(weight) for _, weight in pairs)
    passed_weight = sum(_exact(weight) for result, (_, weight) in zip(criteria_results, pairs)
                        if result['passed'])
    pass_rate = passed_weight * 100 / total
    needed = _exact(pass_rate_threshold)
    if evidence is not None:
        evidence['pass_rate'] = pass_rate
    lexical_status = 'pass' if pass_rate >= needed and not critical_failures else 'fail'
    # A matching response still needs an independent review of its meaning.
    # Keep fixture smoke checks usable as CI gates without promoting an
    # unreviewed model response (including a negated rubric) to a passing answer.
    status = ('needs_review' if content_source != 'expected' and lexical_status == 'pass'
              else lexical_status)
    result = {
        **_assessment_scope(),
        'name': name, 'status': status, 'lexical_status': lexical_status,
        'pass_rate': _shown(pass_rate, 1, needed),
        'passed_criteria': sum(result['passed'] for result in criteria_results),
        'total_criteria': len(criteria_results),
        'weighted_passed': _shown(passed_weight, 2), 'weighted_total': _shown(total, 2),
        'execution_time_ms': round((time.monotonic() - start) * 1000, 1),
        'token_estimate': (len(prompt_content) + len(content)) // 4,
        'criteria_results': criteria_results, 'critical_failures': critical_failures,
        'tags': entry.get('tags', []), 'content_source': content_source,
        'content_sha256': _digest(content), 'prompt_sha256': _digest(prompt_content),
        'fixture_sha256': _digest(fixture),
    }
    if verbose:
        result.update(prompt_path=prompt_path, expected_path=content_path,
                      prompt_length=len(prompt_content), expected_length=len(content))
    return result


def run_all_evals(config, eval_dir, eval_name=None, verbose=False,
                  coverage_threshold=0.30, pass_rate_threshold=80.0,
                  content_source='expected', evidence=None):
    """Run all evals (or a specific one) and return aggregate results.

    *evidence*, a dict, receives that of run_eval() for each eval name.

    Returns:
        dict: Aggregate results including per-eval and summary data.
    """
    _validate_config_shape(config)
    evals = config['evals']
    if eval_name is not None:
        evals = [e for e in evals if e.get('name') == eval_name]
        if not evals:
            print(f'Error: eval "{eval_name}" not found', file=sys.stderr)
            sys.exit(2)

    if evidence is None:
        evidence = {}
    results = []
    for entry in evals:
        result = run_eval(
            entry, eval_dir, verbose=verbose,
            coverage_threshold=coverage_threshold,
            pass_rate_threshold=pass_rate_threshold,
            content_source=content_source,
            evidence=evidence.setdefault(entry['name'], {}))
        results.append(result)

    total_evals = len(results)
    passed_evals = sum(1 for r in results if r.get('lexical_status') == 'pass')
    review_evals = sum(1 for r in results if r['status'] == 'needs_review')
    failed_evals = sum(1 for r in results if r['status'] == 'fail')
    error_evals = sum(1 for r in results if r['status'] == 'error')
    skipped_evals = sum(1 for r in results if r['status'] == 'skipped')
    scored_count = passed_evals + failed_evals
    avg_pass_rate = (
        sum(evidence[r['name']]['pass_rate'] for r in results
            if r['status'] in ('pass', 'fail', 'needs_review')) / scored_count
        if scored_count > 0 else 0.0
    )
    total_time = sum(r['execution_time_ms'] for r in results)

    # Overall: 'no_data' if everything skipped (no model outputs captured),
    # 'fail' if any scored eval failed or errored, otherwise 'pass'. The
    # 'no_data' state matters for judge mode in CI - we do not want a clean
    # green when the user simply has not pasted anything yet.
    if failed_evals == 0 and error_evals == 0:
        overall = ('no_data' if scored_count == 0 else 'partial') if skipped_evals else 'pass'
        if overall == 'pass' and review_evals:
            overall = 'needs_review'
    else:
        overall = 'fail'

    return {
        **_assessment_scope(),
        'skill': config.get('skill', '<unknown>'),
        'version': config.get('version', '<unknown>'),
        'classification': config.get('classification', '<unknown>'),
        'deprecation_risk': config.get('deprecation-risk', '<unknown>'),
        'content_source': content_source,
        'summary': {
            'total_evals': total_evals,
            'passed': passed_evals,
            'failed': failed_evals,
            'errors': error_evals,
            'skipped': skipped_evals,
            'needs_review': review_evals,
            'average_pass_rate': _shown(avg_pass_rate, 1),
            'total_execution_time_ms': round(total_time, 1),
            'overall_status': overall,
        },
        'evals': results,
        'parity_test': config.get('parity_test', None),
    }


def _installed_root(place):
    """The installed copy of this bundle that *place*, a real path, lies in, or None."""
    while True:
        if any(os.path.lexists(os.path.join(place, record)) for record in INSTALL_RECORDS):
            return place
        parent = os.path.dirname(place)
        if parent == place:
            return None
        place = parent


def _try_history_lock(fd, exclusive):
    """Lock an open history file, or raise OSError. The system frees the lock with the file."""
    if sys.platform == 'win32':
        os.lseek(fd, HISTORY_LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)


@contextmanager
def _open_history(path, flags, exclusive):
    """Open a history file so that no other run changes it at the same time.

    Yields the descriptor and whether it is locked; not every file system has locks.
    """
    # O_NONBLOCK avoids hanging on an accidentally supplied FIFO.
    fd = os.open(path, flags | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f'Not a regular file: {path}')
        deadline = time.monotonic() + HISTORY_LOCK_SECONDS
        locked = False
        while not locked:
            try:
                _try_history_lock(fd, exclusive)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                    break
            if time.monotonic() >= deadline:
                raise ValueError(f'Another run is using the history: {path}')
            time.sleep(0.02)
        yield fd, locked
    finally:
        os.close(fd)


def _append_history(history_dir, record):
    """Add *record* as a line of its own to the file of this month and return its path."""
    os.makedirs(history_dir, exist_ok=True)
    path = _resolve_within(history_dir, time.strftime('%Y-%m', time.gmtime()) + '.jsonl')
    if path is None:
        raise ValueError('History file escapes history directory')
    data = json.dumps(record, allow_nan=False).encode('utf-8') + b'\n'
    with _open_history(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, exclusive=True) as (fd, locked):
        size = os.fstat(fd).st_size
        if size:
            os.lseek(fd, -1, os.SEEK_END)
            if os.read(fd, 1) != b'\n':
                data = b'\n' + data  # the last record is complete without it, but not a line of its own
        if size + len(data) > MAX_TEXT_BYTES:
            raise ValueError(f'History file would exceed {MAX_TEXT_BYTES} bytes, which no run reads back; '
                             f'keep it and rename it, or use --history-dir: {path}')
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise OSError(errno.ENOSPC, 'Record was not written completely', path)
        except BaseException:
            if locked:  # Half a record would make the file unreadable for every later run.
                os.ftruncate(fd, size)
            raise
    return path


def _read_history(path):
    """Yield (line number, record) for each record of a history file; a damaged line raises ValueError."""
    with _open_history(path, os.O_RDONLY, exclusive=False):
        text = _read_text(path)
    # Not splitlines(): a JSON string may hold other line separators.
    for number, line in enumerate(text.split('\n'), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f'line {number}: {exc}') from exc
        if not isinstance(entry, dict):
            raise ValueError(f'line {number}: not a JSON object')
        yield number, entry


def _is_sound_record(entry, threshold):
    """Whether a record of the current scope has everything that a run of this version writes."""
    try:
        if _recorded_at(entry).tzinfo is None:
            return False
    except (KeyError, AttributeError, ValueError):
        return False
    return (isinstance(entry.get('capture_sha256'), str)
            and re.fullmatch(r'[0-9a-f]{64}', entry['capture_sha256']) is not None
            and _finite_number(entry.get('avg_delta'))
            and type(entry.get('threshold_met')) is bool
            and _finite_number(entry.get('threshold')) and entry['threshold'] == threshold
            and type(entry.get('scored_evals')) is int
            and entry['scored_evals'] > 0
            and entry['scored_evals'] == entry.get('total_evals')
            and entry.get('skipped_evals') == 0 and entry.get('error_evals') == 0)


def run_parity_test(config, eval_dir, verbose=False,
                    coverage_threshold=0.30, pass_rate_threshold=80.0,
                    history_dir=None, record_history=True):
    """Compare valid ON/OFF pairs, retaining absent and invalid evidence.

    The history is read from *history_dir*, by default history/ in *eval_dir*,
    and this run is added to it. Without *record_history*, and for the default
    place in an installed copy of the bundle, nothing is written; the review
    signal is the same, because this run counts as the newest one either way.
    """
    _validate_config_shape(config)
    parity_cfg = config.get('parity_test') or {}
    threshold = float(parity_cfg.get('threshold', 5.0))
    needed = _exact(parity_cfg.get('threshold', 5.0))
    consec = parity_cfg.get('consecutive_failures_for_deprecation', 3)
    evidence = {'output': {}, 'baseline': {}}
    reports = [run_all_evals(config, eval_dir, verbose=verbose,
                             coverage_threshold=coverage_threshold,
                             pass_rate_threshold=pass_rate_threshold, content_source=source,
                             evidence=evidence[source])
               for source in ('output', 'baseline')]
    # One file cannot be the answer with the skill and the answer without it,
    # whichever two evals it was captured for. Equal text in two files can.
    same_file = [(on, off) for on, output in evidence['output'].items()
                 for off, baseline in evidence['baseline'].items()
                 if output.get('names', set()) & baseline.get('names', set())]
    deltas, per_eval, captures, fixtures = [], [], [], []
    for on, off in zip(reports[0]['evals'], reports[1]['evals']):
        item = {'name': on['name']}
        shared = [f'outputs/{a}.md and outputs_baseline/{b}.md are the same file'
                  for a, b in same_file if on['name'] in (a, b)]
        if 'error' in (on['status'], off['status']) or shared:
            item.update(status='error', errors=on.get('errors', []) + off.get('errors', []) + shared)
        elif 'skipped' in (on['status'], off['status']):
            item.update(status='skipped', reason=on.get('reason') or off.get('reason'))
        elif (on['prompt_sha256'], on['fixture_sha256']) != (off['prompt_sha256'], off['fixture_sha256']):
            item.update(status='error', errors=['Fixtures changed between ON and OFF scoring'])
        else:
            delta = (evidence['output'][on['name']]['pass_rate']
                     - evidence['baseline'][on['name']]['pass_rate'])
            deltas.append(delta)
            item.update(status='scored', skill_on_pass_rate=on['pass_rate'],
                        skill_off_pass_rate=off['pass_rate'], delta=_shown(delta, 2, needed),
                        meets_threshold=delta >= needed)
            captures.append([on['name'], on['content_sha256'], off['content_sha256']])
            fixtures.append([on['name'], on['prompt_sha256'], on['fixture_sha256']])
        per_eval.append(item)
    errors = sum(item['status'] == 'error' for item in per_eval)
    skipped = sum(item['status'] == 'skipped' for item in per_eval)
    data_status = ('error' if errors else 'no_data' if not deltas
                   else 'partial' if skipped else 'complete')
    average = sum(deltas) / len(deltas) if deltas else None
    threshold_met = average is not None and average >= needed
    manifest = {key: value for key, value in config.items() if not key.startswith('_')}
    # Do not incorporate cached paths from older callers into the experiment ID.
    manifest['evals'] = [{key: value for key, value in entry.items() if not key.startswith('_')}
                         for entry in config['evals']]
    scope = _digest(json.dumps([__version__, manifest, fixtures, coverage_threshold,
                               pass_rate_threshold], sort_keys=True, allow_nan=False))
    capture_id = _digest(json.dumps(captures, sort_keys=True)) if deltas else None
    record = {
        **_assessment_scope(),
        'history_schema': 2, 'timestamp_utc': datetime.now(timezone.utc).isoformat(),
        'scope_sha256': scope, 'capture_sha256': capture_id, 'data_status': data_status,
        'avg_delta': _shown(average, 2, needed) if average is not None else None,
        'threshold': threshold, 'threshold_met': threshold_met,
        'scored_evals': len(deltas), 'skipped_evals': skipped, 'error_evals': errors,
        'total_evals': len(per_eval), 'per_eval': per_eval,
    }
    history_path = history_error = history_note = None
    deprecation = False
    if not record_history:
        history_note = '--no-history'
    try:
        if history_dir is None:
            history_dir = _resolve_within(eval_dir, 'history')
            if history_dir is None:
                raise ValueError('History directory escapes eval directory')
            installed = _installed_root(history_dir) if record_history else None
            if installed is not None:
                history_note = (f'{installed} is an installed copy, and a history file in it would stop its '
                                'next update; use --history-dir to keep a history')
        if os.path.lexists(history_dir) and not os.path.isdir(history_dir):
            raise ValueError(f'History location is not a directory: {history_dir}')
        if history_note is None:
            history_path = _append_history(history_dir, record)
        if data_status == 'complete':
            deprecation = _check_deprecation_streak(history_dir, threshold, consec, scope, record)
    except (OSError, UnicodeError, ValueError) as exc:
        history_error = str(exc)
    result = {**record, 'skill': config.get('skill', '<unknown>'),
              'version': config.get('version', '<unknown>'), 'mode': 'parity',
              'consecutive_failures_for_deprecation': consec,
              'deprecation_candidate': deprecation, 'history_file': history_path}
    if history_note:
        result['history_not_written'] = history_note
    if history_error:
        result['history_error'] = history_error
    return result


def _check_deprecation_streak(history_dir, threshold, consec_required, scope=None, current=None):
    """Require complete, distinct, same-scope captures. Legacy rows are not evidence.

    *current* is the record of this run, which need not be in the files. A
    history that cannot be trusted raises ValueError: it is not known to hold no
    newer success and no further failure, which is not the same as no streak.
    """
    if scope is None or type(consec_required) is not int or consec_required <= 0:
        return False
    entries = [] if current is None else [current]
    # Without a history yet, *current* is all there is.
    for name in sorted(os.listdir(history_dir)) if os.path.lexists(history_dir) else ():
        if not name.endswith('.jsonl'):
            continue
        path = _resolve_within(history_dir, name)
        if path is None:
            raise ValueError(f'History file escapes history directory: {name}')
        try:
            for number, entry in _read_history(path):
                if entry.get('history_schema') != 2 or entry.get('scope_sha256') != scope:
                    continue
                if entry.get('data_status') in ('partial', 'no_data', 'error'):
                    continue
                if entry.get('data_status') != 'complete' or not _is_sound_record(entry, threshold):
                    raise ValueError(f'line {number}: a record of this comparison with missing or wrong fields')
                entries.append(entry)
        except (OSError, ValueError) as exc:
            raise ValueError(f'History cannot be read: {name}: {exc}') from exc
    # Re-scoring old files must not move them ahead of a newer successful trial.
    first_seen = {}
    for entry in sorted(entries, key=_recorded_at):
        first_seen.setdefault(entry['capture_sha256'], entry)
    recent = sorted(first_seen.values(), key=_recorded_at, reverse=True)[:consec_required]
    return len(recent) == consec_required and all(not entry['threshold_met'] for entry in recent)


def _recorded_at(entry):
    return datetime.fromisoformat(entry['timestamp_utc'].replace('Z', '+00:00'))


def print_report(report):
    """Print a human-readable eval report."""
    print('=' * 70)
    print(f'  Lexical Eval Report: {report["skill"]} v{report["version"]}')
    print(f'  Classification: {report["classification"]}  |  '
          f'Deprecation Risk: {report["deprecation_risk"]}')
    print('=' * 70)
    print('  Quality verdict: NOT ASSESSED; semantic review needed for quality claims.')
    print('  Percentages measure keyword coverage, not accuracy or safety.')
    print()

    summary = report['summary']
    skipped = summary.get('skipped', 0)
    status_icon = {'pass': 'PASS', 'partial': 'PARTIAL', 'no_data': 'NODATA',
                   'needs_review': 'REVIEW'}.get(
        summary['overall_status'], 'FAIL')
    parts = [
        f'  Lexical checks: [{status_icon}]',
        f'{summary["passed"]}/{summary["total_evals"]} matched',
        f'({summary["average_pass_rate"]}% avg lexical score)',
        f'{summary["total_execution_time_ms"]:.0f}ms total',
    ]
    if skipped:
        parts.insert(2, f'skipped: {skipped}')
    print('  '.join(parts))
    source = report.get('content_source', 'expected')
    if source == 'expected':
        print('  Content source: expected fixtures; no model was invoked.')
    else:
        print(f'  Content source: {source} '
              f'(use --mode=structural for the fixture-only smoke check)')
    print()

    for ev in report['evals']:
        if ev['status'] == 'skipped':
            print(f'  [SKIP] {ev["name"]}')
            reason = ev.get('reason', 'no content available')
            print(f'         {reason}')
            print()
            continue
        icon = {'pass': 'PASS', 'fail': 'FAIL', 'needs_review': 'REVIEW'}.get(ev['status'], 'ERR ')
        print(f'  [{icon}] {ev["name"]}')
        print(f'         Lexical score: {ev["pass_rate"]}%  '
              f'({ev.get("passed_criteria", 0)}/{ev.get("total_criteria", 0)} criteria)  '
              f'{ev["execution_time_ms"]:.1f}ms')

        if ev.get('errors'):
            for err in ev['errors']:
                print(f'         ERROR: {err}')

        if ev.get('criteria_results'):
            for cr in ev['criteria_results']:
                cr_icon = '+' if cr['passed'] else '-'
                print(f'         [{cr_icon}] {cr["criterion"][:60]}...'
                      if len(cr['criterion']) > 60
                      else f'         [{cr_icon}] {cr["criterion"]}')
        print()

    if report.get('parity_test') and report['parity_test'].get('enabled'):
        pt = report['parity_test']
        print('-' * 70)
        print(f'  Parity Test: enabled (threshold: {pt.get("threshold", 5.0)}%)')
        print(f'  Consecutive failures for deprecation: '
              f'{pt.get("consecutive_failures_for_deprecation", 3)}')
        print()

    print('=' * 70)


def _print_parity_report(report):
    """Human-readable parity report (skill ON vs OFF)."""
    print('=' * 70)
    print(f'  Lexical Parity Test: {report["skill"]} v{report["version"]}')
    print(f'  Threshold: avg_delta >= {report["threshold"]}%  |  '
          f'Deprecation streak: {report["consecutive_failures_for_deprecation"]}')
    print('=' * 70)
    print('  Quality verdict: NOT ASSESSED; semantic review needed for quality claims.')
    print('  Deltas compare keyword coverage, not measured model improvement.')
    print()
    threshold_icon = 'MET' if report['threshold_met'] else 'MISS'
    delta_text = f'{_signed(report["avg_delta"], 2)}%' if report['avg_delta'] is not None else 'NODATA'
    print(f'  Average delta:        {delta_text}  [{threshold_icon}]')
    print(f'  Data status:          {report.get("data_status", "complete")}')
    if report.get('history_error'):
        print(f'  History ERROR:        {report["history_error"]}')
    print(f'  Scored evals:         {report["scored_evals"]}  '
          f'(skipped: {report["skipped_evals"]})')
    if report['deprecation_candidate']:
        print(f'  *** DEPRECATION CANDIDATE: most recent '
              f'{report["consecutive_failures_for_deprecation"]} runs all '
              f'below threshold ***')
    if report.get('history_not_written'):
        print(f'  History file:         not written ({report["history_not_written"]})')
    else:
        print(f'  History file:         {report["history_file"]}')
    print()
    print('-' * 70)
    for ev in report['per_eval']:
        if ev['status'] == 'skipped':
            print(f'  [SKIP] {ev["name"]:40s}  {ev["reason"]}')
        elif ev['status'] == 'error':
            print(f'  [ERR] {ev["name"]}: {ev.get("errors", [])}')
        else:
            icon = '+' if ev['meets_threshold'] else '-'
            print(f'  [{icon}]    {ev["name"]:40s}  '
                  f'on={ev["skill_on_pass_rate"]:5.1f}%  '
                  f'off={ev["skill_off_pass_rate"]:5.1f}%  '
                  f'delta={_signed(ev["delta"], 1)}%')
    print('=' * 70)


def main():
    parser = argparse.ArgumentParser(
        description='Skills 2.0 Eval Runner - Lexical fixture and capture checks')
    parser.add_argument(
        '--eval-dir', default=None,
        help='Directory containing eval.yaml (default: evals/ relative to skill root)')
    parser.add_argument(
        '--eval-name', default=None,
        help='Run a specific eval by name')
    parser.add_argument(
        '--json', action='store_true', dest='json_output',
        help='Output results as JSON')
    parser.add_argument(
        '--verbose', action='store_true',
        help='Include additional details in output')
    parser.add_argument(
        '--min-coverage', type=float, default=0.30,
        metavar='FRAC',
        help=('Per-criterion key-term coverage required to pass '
              '(default: 0.30 - permissive structural smoke check)'))
    parser.add_argument(
        '--min-pass-rate', type=float, default=80.0,
        metavar='PCT',
        help=('Overall weighted pass rate (0-100) required for an eval to '
              'be considered passing (default: 80.0)'))
    parser.add_argument(
        '--mode',
        choices=['structural', 'judge'],
        default=None,  # resolved to 'structural' below; None distinguishes
                       # an explicit --mode from the default for the
                       # --parity exclusivity check
        help=('structural (default): check expected fixtures. judge: check '
              'keyword coverage in captured outputs under evals/outputs/. '
              'Neither mode assesses answer quality; see docs/EVAL_WORKFLOW.md'))
    parser.add_argument(
        '--parity', action='store_true', default=False,
        help=('Run parity test: score skill ON (evals/outputs/) vs OFF '
              '(evals/outputs_baseline/), append delta to evals/history/ '
              '(not in an installed copy of this skill), '
              'and flag deprecation candidacy if recent runs miss threshold. '
              'Mutually exclusive with --mode.'))
    parser.add_argument(
        '--history-dir', default=None, metavar='PATH',
        help=('With --parity: directory of the history that is read and appended to, '
              'instead of evals/history/'))
    parser.add_argument(
        '--no-history', action='store_true',
        help=('With --parity: write no history file; earlier runs in the history '
              'directory still count'))
    parser.add_argument(
        '--require-complete', action='store_true',
        help='Fail judge/parity mode if any selected capture is missing')
    parser.add_argument(
        '--version', action='version',
        version=f'%(prog)s {__version__}')

    args = parser.parse_args()
    # An empty value is a variable that was not set, not an option left out.
    if args.eval_dir == '' or args.history_dir == '':
        parser.error('--eval-dir and --history-dir need a path, not an empty value')
    if args.eval_name is not None and not args.eval_name.strip():
        parser.error('--eval-name needs a name, not an empty value')
    if (args.history_dir is not None or args.no_history) and not args.parity:
        parser.error('--history-dir and --no-history require --parity')
    if not 0.0 <= args.min_coverage <= 1.0:
        print(
            f'Error: --min-coverage must be in [0.0, 1.0], '
            f'got: {args.min_coverage}', file=sys.stderr)
        sys.exit(2)
    if not 0.0 <= args.min_pass_rate <= 100.0:
        print(
            f'Error: --min-pass-rate must be in [0.0, 100.0], '
            f'got: {args.min_pass_rate}', file=sys.stderr)
        sys.exit(2)

    if hasattr(sys.stdout, 'reconfigure'):  # a path may hold what the terminal cannot show
        sys.stdout.reconfigure(errors='backslashreplace')

    # Determine eval directory
    if args.eval_dir is not None:
        eval_dir = args.eval_dir
    else:
        skill_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        eval_dir = os.path.join(skill_root, 'evals')

    config = load_eval_config(eval_dir)

    if args.parity:
        if args.mode is not None:
            print('Error: --parity and --mode are mutually exclusive; '
                  'parity is its own scoring mode.', file=sys.stderr)
            sys.exit(2)
        if args.eval_name is not None:
            print('Error: --parity does not support --eval-name; runs all '
                  'evals to compute aggregate delta.', file=sys.stderr)
            sys.exit(2)
        report = run_parity_test(
            config, eval_dir, verbose=args.verbose,
            coverage_threshold=args.min_coverage,
            pass_rate_threshold=args.min_pass_rate,
            history_dir=args.history_dir, record_history=not args.no_history)
        if args.json_output:
            print(json.dumps(report, indent=2))
        else:
            _print_parity_report(report)
        # Missing a lexical threshold once is informational. Damaged data or
        # history is an error; release mode also requires complete captures.
        if (report['data_status'] == 'error' or report.get('history_error')
                or (args.require_complete and report['data_status'] != 'complete')):
            sys.exit(1)
        sys.exit(2 if report['deprecation_candidate'] else 0)

    mode = args.mode or 'structural'
    content_source = 'output' if mode == 'judge' else 'expected'
    report = run_all_evals(config, eval_dir,
                           eval_name=args.eval_name,
                           verbose=args.verbose,
                           coverage_threshold=args.min_coverage,
                           pass_rate_threshold=args.min_pass_rate,
                           content_source=content_source)

    if args.json_output:
        print(json.dumps(report, indent=2))
    else:
        print_report(report)

    status = report['summary']['overall_status']
    # Exploratory missing data stays distinct from PASS. Release checks must
    # request complete captures explicitly; invalid data always fails.
    incomplete = report['summary']['skipped'] > 0
    sys.exit(1 if status == 'fail' or (args.require_complete and incomplete) else 0)


if __name__ == '__main__':
    main()
