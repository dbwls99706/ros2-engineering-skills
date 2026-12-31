"""Decode source files the way the tools that read them do.

Python reads a module by its byte order mark or PEP 263 coding line and
strict UTF-8 otherwise; ROS 2 reads package.xml, YAML, CMake and the other
text files of a package as UTF-8, where a leading byte order mark is not part
of the content. A checker that read them differently would report a file
Python or ROS 2 reads without complaint.

Standard library only: the hooks, the workspace checks and the QoS audit all
import it, and none of them may fail to start for want of a package. The YAML
loader below imports PyYAML when it is called and says so when it is missing.
"""

import ast
import base64
import bisect
import codecs
import datetime
import importlib.util
import io
import math
import re
import tokenize
import warnings
from pathlib import Path
from typing import Any, Callable, Optional

BOM = '\ufeff'
# What decoding raises: undecodable bytes (UnicodeError), a coding line
# Python rejects or that contradicts a byte order mark (SyntaxError), or one
# that names a codec which is not a text encoding (LookupError).
DECODE_ERRORS = (UnicodeError, SyntaxError, LookupError)


def is_python(path) -> bool:
    return Path(str(path)).suffix.lower() in ('.py', '.pyw')


# PEP 263: a coding line is a comment on line 1, or on line 2 below a comment or an empty line.
_CODING = re.compile(rb'[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)')
_COMMENT_OR_EMPTY = re.compile(rb'[ \t\f]*(?:[#\r\n]|$)')


def _coding(raw: bytes) -> Optional[str]:
    """The codec the coding line of *raw* names; None without one."""
    for line in raw[:4096].splitlines()[:2]:
        match = _CODING.match(line)
        if match:
            return match.group(1).decode('ascii', 'replace')
        if not _COMMENT_OR_EMPTY.match(line):
            return None
    return None


def decode_source(raw: bytes) -> str:
    """importlib.util.decode_source(), for every file the compiler reads.

    Up to Python 3.13 that function refuses a first line that is not UTF-8
    before it looks for a coding line below it or behind it; the compiler and
    the import of the same release read such a file.
    """
    try:
        return importlib.util.decode_source(raw)  # also turns \r\n and \r into \n
    except SyntaxError as exc:
        name = None if raw.startswith(codecs.BOM_UTF8) else _coding(raw)
        if name is None or 'null bytes' in str(getattr(exc, 'msg', '') or exc):
            raise
        try:
            if codecs.lookup(name).name == 'utf-8':
                raise
        except LookupError:
            raise exc
        return raw.decode(name).replace('\r\n', '\n').replace('\r', '\n')


def decode(raw: bytes, python: bool) -> str:
    """The text of *raw*; raises one of DECODE_ERRORS when it cannot be read as its kind of file."""
    if python:
        try:
            return decode_source(raw)
        except SyntaxError as exc:
            # Python 3.14 refuses a NUL byte before it decodes, earlier releases
            # when they parse: decided as they do, every release gives the same answer.
            if 'null bytes' not in str(getattr(exc, 'msg', '') or exc):
                raise
    # Universal newlines, as a file opened in text mode reads them.
    return raw.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')


def decode_path(path, raw: bytes) -> str:
    """decode() for the file *path* names."""
    return decode(raw, is_python(path))


def comment_spans(text: str) -> list:
    """(line, start column, end column) of each comment of the Python source *text*; lines count from 1.

    Text that Python cannot read as tokens gives the comments before the place
    where the reading stops, or none.
    """
    found: list = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                found.append((token.start[0], token.start[1], token.end[1]))
    except (tokenize.TokenError, SyntaxError, ValueError):  # an IndentationError is a SyntaxError
        pass
    return found


def strip_bom(text: str) -> str:
    """*text* without a leading byte order mark, for text that arrives already decoded."""
    return text[1:] if text.startswith(BOM) else text


def reason(exc: BaseException) -> str:
    """Why a file could not be decoded, in words a report can show."""
    if isinstance(exc, SyntaxError):
        message = str(getattr(exc, 'msg', '') or exc)
        if 'invalid or missing encoding declaration' in message:
            return 'not valid UTF-8'  # bytes on the first two lines that no declaration explains
        return 'its coding line cannot be used (' + message[:80] + ')'
    if isinstance(exc, LookupError):
        return 'its coding line names a codec that is not a text encoding'
    if not isinstance(exc, UnicodeDecodeError):
        return 'its coding line names a codec that cannot decode it'
    encoding = str(exc.encoding or 'utf-8').lower().replace('_', '-')
    if encoding in ('utf-8', 'utf8', 'utf-8-sig'):
        return 'not valid UTF-8'
    return 'not valid ' + encoding


# --------------------------------------------------------------- compiling

# The compiler writes a `finally` body once for each way out of its `try`, so
# nested ones double at every level: 18 levels are 3 s of work in 300 bytes.
_MAX_FINALLY_COPIES = 200_000


def _finally_copies(tree: ast.AST) -> int:
    """How many nodes the compiler reads again because a `finally` body is written more than once."""
    size: dict = {}   # id(node) -> nodes the compiler reads for it
    exits: dict = {}  # id(node) -> `return`, `break` and `continue` that may leave it
    nodes = list(ast.walk(tree))
    for node in reversed(nodes):  # ast.walk() gives parents first, so this is children first
        total, leaving = 1, int(isinstance(node, (ast.Return, ast.Break, ast.Continue)))
        for child in ast.iter_child_nodes(node):
            total += size[id(child)]
            leaving += exits[id(child)]
        final = getattr(node, 'finalbody', None)
        if final:
            inside = sum(exits[id(child)] for child in final)
            copies = 1 + leaving - inside  # beside the one counted: when it fails, and for each exit
            total += copies * sum(size[id(child)] for child in final)
            leaving += copies * inside
        size[id(node)] = total
        exits[id(node)] = 0 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else leaving
    return size[id(tree)] - len(nodes)


def compile_failure(source: str, tree: ast.Module, filename: str) -> Optional[Exception]:
    """What compile() raises for *tree*, the parsed *source*; None when it compiles. Nothing is run.

    ast.parse() accepts `await` in a plain def, `break` outside a loop, a
    repeated argument and more, which the import of the file then rejects. A
    SyntaxError or ValueError is such a defect. A RecursionError or MemoryError
    only says that this Python did not finish, or that it was not asked to:
    whether the file compiles is then not known.
    """
    if 'finally' in source and _finally_copies(tree) > _MAX_FINALLY_COPIES:
        return RecursionError('too many nested finally blocks')
    failure: Optional[Exception] = None
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')  # what Python says about the file is not for this output
        # The tree is there already and takes half the time; up to Python 3.11
        # the text of a long expression compiles where its tree is too deep.
        for code in (tree, source):
            try:
                compile(code, filename, 'exec', dont_inherit=True)
                return None
            except (SyntaxError, ValueError, MemoryError) as exc:
                return exc
            except RecursionError as exc:
                failure = exc
    return failure


# ------------------------------------------------------------------ YAML

# What every reader of a YAML value says when PyYAML parsed the file but could
# not build one of its values. validate_skill.py and eval_runner.py, which do
# not import this module, use the same words (tests/test_workspace_units.py).
YAML_VALUE_FAILURE = 'YAML value that cannot be read'
YAML_MISSING = 'PyYAML is not installed'


class YamlFailure(str):
    """Why a YAML text was not loaded, as the text a report shows.

    *syntax* is true when the text is not YAML at all (PyYAML's reader,
    scanner, parser or composer refused it): each caller keeps its own wording
    and severity for that case. Otherwise the text parsed and a value could not
    be built (an explicit tag such as `!!bool maybe`, a custom tag, a number
    too long for int()), or PyYAML is missing. *error* is the exception, *line*
    the 1-based line it points at, when known.
    """

    syntax: bool
    line: Optional[int]
    error: Optional[BaseException]

    def __new__(cls, text: str, syntax: bool = False, line: Optional[int] = None,
                error: Optional[BaseException] = None) -> 'YamlFailure':
        made = super().__new__(cls, text)
        made.syntax, made.line, made.error = syntax, line, error
        return made


_LOADERS: dict = {}


class RepeatedKeys(dict):
    """A mapping of a parameter file that has a key more than once. As a dict it holds
    the last value of each key; *earlier* has the values before it, per key."""

    def __init__(self):
        super().__init__()
        self.earlier: dict = {}


def every_pair(mapping: dict):
    """The pairs of a mapping that load_yaml() returned, those of a repeated key included."""
    earlier = getattr(mapping, 'earlier', {})
    for key, last in mapping.items():
        for value in earlier.get(key, ()):
            yield key, value
        yield key, last


def _loader(profile: str):
    """The PyYAML loader class of *profile*, made once per process.

    'ros_params' reads a file as rcl_yaml_param_parser does: a mapping key is
    the scalar as written (`on:` is the key 'on', `017:` is '017'), and an
    unquoted date stays a string because rcl has no timestamp type. Values keep
    the YAML 1.1 bool/int/float/null typing PyYAML gives them. A mapping with a
    key written twice is a RepeatedKeys. 'generic' is
    PyYAML's safe loader for a file that another program reads with yaml-cpp:
    a key written twice in one mapping is refused, because yaml-cpp returns the
    first value and PyYAML the last. Like yaml-cpp, it compares the text of the
    keys, so `on` and `yes` are two keys. A key that overrides a merged one
    (`<<`) is not written twice. `0_1`, `0b1` and `1:30` are text: they are
    integers in YAML 1.1 and not for yaml-cpp.
    The shared yaml.SafeLoader is never changed: each class has its own copy
    of the resolvers.
    """
    if profile in _LOADERS:
        return _LOADERS[profile]
    import yaml  # type: ignore[import-untyped]

    class Tracked(yaml.SafeLoader):
        """Remembers the node it builds last, so a failure can name its line."""
        last_node = None

        def construct_object(self, node, deep=False):
            self.last_node = node
            return super().construct_object(node, deep=deep)

        def compose_mapping_node(self, anchor):
            # Checked as written: a merge key adds its keys to the node later on.
            node = super().compose_mapping_node(anchor)
            seen = set()
            for key, _value in node.value:
                if isinstance(key, yaml.ScalarNode):
                    if key.value in seen:
                        self.key_repeated(node, key)
                    seen.add(key.value)
            return node

    if profile == 'generic':
        integer = 'tag:yaml.org,2002:int'
        written = re.compile(r'[-+]?(?:0[0-7]*|[1-9][0-9]*|0x[0-9a-fA-F]+)\Z')

        class Unrepeated(Tracked):
            yaml_implicit_resolvers = {
                first: [(tag, written if tag == integer else pattern) for tag, pattern in resolvers]
                for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}

            def key_repeated(self, node, key):
                raise yaml.constructor.ConstructorError(
                    'while constructing a mapping', node.start_mark,
                    f'found the key {key.value!r} a second time', key.start_mark)

        _LOADERS[profile] = Unrepeated
        return Unrepeated
    if profile != 'ros_params':
        raise ValueError('unknown YAML profile: ' + profile)
    timestamp = 'tag:yaml.org,2002:timestamp'

    class RosParams(Tracked):
        yaml_implicit_resolvers = {
            first: [(tag, pattern) for tag, pattern in resolvers if tag != timestamp]
            for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}
        aliased = False  # an alias (`*name`) was read

        def fetch_alias(self):
            self.aliased = True
            super().fetch_alias()

        def key_repeated(self, node, key):
            node.written = list(node.value)

    def mapping(loader, node):
        # Built the way SafeConstructor builds a map (the empty dict first, so
        # a recursive alias still resolves), with the key as written.
        written = getattr(node, 'written', ())
        data: dict = RepeatedKeys() if written else {}
        yield data
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None, None, 'expected a mapping node, but found %s' % node.id, node.start_mark)
        loader.flatten_mapping(node)  # merge keys (<<) as PyYAML applies them
        for key_node, value_node in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                raise yaml.constructor.ConstructorError(
                    'while constructing a mapping', node.start_mark,
                    'found a key that is not a scalar', key_node.start_mark)
            data[key_node.value] = loader.construct_object(value_node)
        last = {key_node.value: value_node for key_node, value_node in written}
        for key_node, value_node in written:
            if value_node is not last[key_node.value]:
                data.earlier.setdefault(key_node.value, []).append(loader.construct_object(value_node))

    RosParams.add_constructor('tag:yaml.org,2002:map', mapping)
    _LOADERS[profile] = RosParams
    return RosParams


def _mark_line(mark) -> Optional[int]:
    return mark.line + 1 if mark is not None and getattr(mark, 'line', None) is not None else None


def _all_documents(loader) -> list:
    documents = []
    while loader.check_data():
        documents.append(loader.get_data())
    return documents


def load_yaml(text, profile: str = 'ros_params', single: bool = False):
    """(documents, None) for the YAML *text*, or (None, YamlFailure).

    *text* is str or bytes (bytes are decoded by PyYAML, which reports an
    encoding error as a syntax error). With *single* the first document alone
    is returned, None for an empty text.
    """
    return _read_yaml(text, profile, (lambda loader: loader.get_single_data()) if single else _all_documents)


def _read_yaml(text, profile: str, read: Callable):
    """(what *read* makes with the loader of *text*, None), or (None, YamlFailure).

    Every exception PyYAML raises while it builds values is caught here and only
    here: the try body is PyYAML's own code running on data nobody vetted, and
    what it raises for a bad value (KeyError, AttributeError, ValueError,
    RecursionError, ConstructorError) is not a defect of the caller.
    """
    try:
        import yaml.reader  # type: ignore[import-untyped]  # a plain directory named yaml has no reader
    except ImportError:
        return None, YamlFailure(YAML_MISSING)
    syntax_errors = (yaml.reader.ReaderError, yaml.scanner.ScannerError, yaml.parser.ParserError,
                     yaml.composer.ComposerError)
    loader = None
    try:
        loader = _loader(profile)(text)  # bytes: the encoding is read here (ReaderError)
        return read(loader), None
    except syntax_errors as exc:
        mark = getattr(exc, 'problem_mark', None) or getattr(exc, 'context_mark', None)
        return None, YamlFailure(str(exc), syntax=True, line=_mark_line(mark), error=exc)
    except Exception as exc:  # noqa: BLE001 - see the docstring: PyYAML building untrusted values
        mark = getattr(exc, 'problem_mark', None) or getattr(getattr(loader, 'last_node', None), 'start_mark', None)
        line = _mark_line(mark)
        where = f' (line {line})' if line is not None else ''
        return None, YamlFailure(f'{YAML_VALUE_FAILURE}{where}: {type(exc).__name__}', line=line, error=exc)
    finally:
        if loader is not None:
            loader.dispose()


def parameter_sections(text: str):
    """(sections, None) for the parameter file *text*, or (None, YamlFailure).

    *sections* is {node name with its namespaces: {parameter: line}} as
    rcl_yaml_param_parser reads the file (parse.c; docs/sources.json): the keys
    above `ros__parameters` are namespaces and the node name, to any depth, a
    node may stand below another, and what a repeated key holds is added to the
    first. The line is the one of the last key that gives the parameter a value;
    a group of parameters (`limits: {max: 1}`) is left out. *sections* is None
    for a file rcl does not take because of its form: one that is not a mapping,
    or that holds an alias.

    The text is parsed once, and its values are built too, so that a value that
    cannot be built makes the file one that cannot be read, as load_yaml() says.
    """
    ends: list = []  # where each line ends, for a text with a line break of YAML that an editor does not count
    if any(mark in text for mark in '\x85\u2028\u2029'):
        ends = [index for index, mark in enumerate(text) if mark == '\n']

    def line_of(mark) -> int:
        return (bisect.bisect_left(ends, mark.index) if ends else mark.line) + 1

    def read(loader):
        root = loader.get_single_node()
        if root is None:
            return None
        # Read first: a merge key is resolved in the nodes themselves when the values are built.
        found = None if loader.aliased or root.id != 'mapping' else _sections_below(root, line_of)
        loader.construct_document(root)
        return found
    return _read_yaml(text, 'ros_params', read)


def _sections_below(root, line_of: Callable) -> dict:
    """The sections of a file, named as rcl names them (add_name_to_ns and rem_name_from_ns in namespace.c)."""
    sections: dict = {}
    above = ''
    open_maps = [iter(root.value)]  # a list of its own, however deep the file nests
    while open_maps:
        pair = next(open_maps[-1], None)
        if pair is None:
            open_maps.pop()
            # rcl takes the last part off the name, not the last key: behind a
            # nested key `a/b`, what follows it is still below `a`.
            above = above.rpartition('/')[0] if len(open_maps) > 1 else ''
            continue
        key, value = pair
        if key.id != 'scalar':
            continue  # building the values fails on it
        if key.value.startswith('ros__parameters'):  # as rcl compares it
            if len(open_maps) == 1 or value.id != 'mapping':
                continue
            parameters = sections.setdefault(above, {})
            for name, given in value.value:
                if name.id == 'scalar':
                    parameters.pop(name.value, None)  # the last one counts
                    if given.id != 'mapping':
                        parameters[name.value] = line_of(name.start_mark)
        elif value.id == 'mapping':
            above = key.value if len(open_maps) == 1 else f"{above}{'' if above.endswith('/') else '/'}{key.value}"
            open_maps.append(iter(value.value))
    return sections


class ValueBudgetExceeded(ValueError):
    """A value is cyclic, nested deeper than JSON output holds, or has more parts than a caller allows."""


# Containers a converted value may nest. json.dumps goes one call deeper per
# level, so a value much deeper stops it at the recursion limit (with indent,
# before Python 3.13; the caller's own frames count as well). A QoS policy
# value nests one level or two.
JSON_DEPTH_LIMIT = 100


def json_value(value: Any, budget: list) -> tuple:
    """(value as strict JSON can hold it, YAML types that were converted).

    A date or datetime becomes its ISO text, bytes (!!binary) base64 text, a set
    a sorted list, an infinite or NaN float the YAML spelling ('.inf', '-.inf',
    '.nan'), a key that is not a string its str(). The second item names each
    YAML type that was converted, sorted. *budget* is a one-item list with the
    number of parts left to visit, shared by every value of one file; a cyclic
    value (a recursive alias), one nested more than JSON_DEPTH_LIMIT containers
    deep (json.dumps could not write it out) or one that uses up the budget
    raises ValueBudgetExceeded.

    The value is walked with a stack of its own, not by recursion: aliases
    let a short file nest a value deeper than Python's recursion limit, and
    the walk must reach the limit to refuse it. The containers around the
    part being visited are one set, which a container joins when it is
    reached and leaves when its parts are done, so the walk takes time in
    proportion to the parts it visits, however deep they lie.
    """
    types: set = set()
    root: list = [None]
    sets: list = []  # converted sets, in the order they were reached: each is sorted once it is full
    ancestors: set = set()  # ids of the containers around the part being visited
    done = object()  # (done, None, id): the parts of the container with that id are visited
    # (part, the container its result goes in, the index or key there)
    stack: list = [(value, root, 0)]
    while stack:
        item, holder, slot = stack.pop()
        if item is done:
            ancestors.discard(slot)
            continue
        budget[0] -= 1
        if budget[0] < 0:
            raise ValueBudgetExceeded('value is larger than the budget')
        if isinstance(item, (dict, list, tuple, set, frozenset)):
            if id(item) in ancestors:
                raise ValueBudgetExceeded('value refers to itself (a recursive alias)')
            ancestors.add(id(item))
            if len(ancestors) > JSON_DEPTH_LIMIT:
                raise ValueBudgetExceeded(f'value is nested more than {JSON_DEPTH_LIMIT} containers deep')
            stack.append((done, None, id(item)))  # below its parts: taken once they are
        if isinstance(item, bool) or item is None or isinstance(item, (int, str)):
            holder[slot] = item
        elif isinstance(item, float):
            if math.isfinite(item):
                holder[slot] = item
            else:
                types.add('float')
                holder[slot] = '.nan' if math.isnan(item) else ('.inf' if item > 0 else '-.inf')
        elif isinstance(item, (datetime.date, datetime.datetime)):
            types.add('timestamp')
            holder[slot] = item.isoformat()
        elif isinstance(item, (bytes, bytearray)):
            types.add('binary')
            holder[slot] = base64.b64encode(bytes(item)).decode('ascii')
        elif isinstance(item, (set, frozenset, list, tuple)):
            if isinstance(item, (set, frozenset)):
                types.add('set')
            parts = list(item)
            result: Any = [None] * len(parts)
            if isinstance(item, (set, frozenset)):
                sets.append(result)
            holder[slot] = result
            stack.extend((part, result, index) for index, part in reversed(list(enumerate(parts))))
        elif isinstance(item, dict):
            result = {}
            later = []
            for key, part in item.items():
                if not isinstance(key, str):
                    types.add('key')
                    key = str(key)
                result[key] = None  # the place of the key among the others, as the dict keeps it
                later.append((part, result, key))
            holder[slot] = result
            stack.extend(reversed(later))
        else:
            types.add(type(item).__name__)
            holder[slot] = str(item)
    # A set reached later lies inside one reached earlier, or beside it: sorted
    # last first, each set is sorted after the sets it holds.
    for result in reversed(sets):
        result.sort(key=repr)
    return root[0], sorted(types)
