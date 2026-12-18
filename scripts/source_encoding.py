"""Decode source files the way the tools that read them do.

Python reads a module by its byte order mark or PEP 263 coding line and
strict UTF-8 otherwise; ROS 2 reads package.xml, YAML, CMake and the other
text files of a package as UTF-8, where a leading byte order mark is not part
of the content. A checker that read them differently would report a file
Python or ROS 2 reads without complaint.

Standard library only: the hooks, the workspace checks and the QoS audit all
import it, and none of them may fail to start for want of a package.
"""

import importlib.util
from pathlib import Path

BOM = '\ufeff'
# What decoding raises: undecodable bytes (UnicodeError), a coding line
# Python rejects or that contradicts a byte order mark (SyntaxError), or one
# that names a codec which is not a text encoding (LookupError).
DECODE_ERRORS = (UnicodeError, SyntaxError, LookupError)


def is_python(path) -> bool:
    return Path(str(path)).suffix.lower() in ('.py', '.pyw')


def decode(raw: bytes, python: bool) -> str:
    """The text of *raw*; raises one of DECODE_ERRORS when it cannot be read as its kind of file."""
    if python:
        try:
            return importlib.util.decode_source(raw)  # also turns \r\n and \r into \n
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
