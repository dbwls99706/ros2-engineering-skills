"""Shared helpers that read fenced code out of references/*.md for executable checks.

Tests built on these helpers parse, compile or run what a reference shows; they
do not grep prose. Line numbers are 1-based and point at the first line of the
fence body in the Markdown file.
"""

from dataclasses import dataclass
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
REFERENCES = ROOT / 'references'
_FENCE = re.compile(r'^(?P<indent>[ \t]*)(?P<tick>`{3,}|~{3,})(?P<info>[^\n`]*)\n'
                    r'(?P<body>.*?)^(?P=indent)(?P=tick)[ \t]*$', re.S | re.M)


@dataclass(frozen=True)
class Fence:
    path: Path
    line: int
    lang: str
    code: str

    @property
    def where(self):
        return '%s:%d' % (self.path.name, self.line)


def fences(lang=None, files=None, references=None):
    """Every fenced block, in file order. lang filters on the first info word (None = all)."""
    base = Path(references or REFERENCES)
    paths = [base / name for name in files] if files else sorted(base.glob('*.md'))
    found = []
    for path in paths:
        text = path.read_text(encoding='utf-8')
        for match in _FENCE.finditer(text):
            info = match.group('info').strip().split()
            language = info[0].lower() if info else ''
            if lang is not None and language not in ((lang,) if isinstance(lang, str) else tuple(lang)):
                continue
            body = match.group('body')
            indent = match.group('indent')
            if indent:
                body = ''.join(line[len(indent):] if line.startswith(indent) else line
                               for line in body.splitlines(True))
            line = text.count('\n', 0, match.start()) + 2
            found.append(Fence(path, line, language, body))
    return found


def strip_cpp(code):
    """C/C++ code with comments and string/char literals blanked, line count preserved."""
    out = []
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if code.startswith('//', i):
            j = code.find('\n', i)
            j = n if j < 0 else j
            out.append(' ' * (j - i))
            i = j
        elif code.startswith('/*', i):
            j = code.find('*/', i + 2)
            j = n if j < 0 else j + 2
            out.append(''.join('\n' if ch == '\n' else ' ' for ch in code[i:j]))
            i = j
        elif c in '"\'':
            j = i + 1
            while j < n and code[j] != c and code[j] != '\n':
                j += 2 if code[j] == '\\' else 1
            j = min(j + 1, n)
            out.append(c + ' ' * max(0, j - i - 2) + (c if j - i >= 2 else ''))
            i = j
        else:
            out.append(c)
            i += 1
    return ''.join(out)


def brace_body(code, start):
    """(open, close) indices of the {...} block whose '{' is at or after start, or None."""
    i = code.find('{', start)
    if i < 0:
        return None
    depth = 0
    for j in range(i, len(code)):
        if code[j] == '{':
            depth += 1
        elif code[j] == '}':
            depth -= 1
            if depth == 0:
                return i, j
    return None


def join_continuations(text):
    """Shell text with backslash-newline continuations joined into one logical line."""
    return re.sub(r'[ \t]*\\\n[ \t]*', ' ', text)


def clauses(sentence):
    """Split a sentence at 'rclcpp:' / 'rclpy:' style markers into (marker, text) pairs."""
    parts = re.split(r'\b(rclcpp|rclpy):', sentence)
    result = [('', parts[0])] if parts[0].strip() else []
    for k in range(1, len(parts) - 1, 2):
        result.append((parts[k], parts[k + 1]))
    return result
