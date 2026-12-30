"""Shared helpers that read README.md and docs/ as a reader of the rendered page sees them.

Everything starts from visible(): what an HTML comment hides is not there, neither its
text nor its headings, links, pictures and commands. In code a comment is shown, so it stays.

This is not a Markdown parser. It covers what the documents use: headings that start
with #, fences of backticks or tildes, code in backticks, HTML comments and elements,
and links and images with their address in place. It does not cover indented code, fences
in lists or quotes, headings that are underlined, links that are defined elsewhere, a
backslash before a character outside the address of a link, and Markdown directly in an HTML
block. GitHub shows that last one as plain text, so leave an empty line after a tag such as
<p> or <details>.
"""
import html
from html.parser import HTMLParser
from pathlib import Path
import posixpath
import re
import shlex
from typing import NamedTuple
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELL = ('', 'bash', 'console', 'sh', 'shell', 'zsh')
POWERSHELL = ('powershell', 'ps1', 'pwsh')

# The first of these that starts in a text decides how the text up to its end is read. A fence that
# is not closed, and a comment at the start of a line, run to the end of the document.
_FENCE = (r'^ {0,3}(?P<mark>(?P<sign>[`~])(?P=sign){2,})[ \t]*(?P<language>[^\s`]*)[^\n`]*\n'
          r'(?P<code>.*?)(?:^ {0,3}(?P=mark)(?P=sign)*[ \t]*$|\Z)')
_CODE = r'(?<!`)(?P<ticks>`+)(?!`)(?P<inline>(?:(?!\n[ \t]*\n).)+?)(?<!`)(?P=ticks)(?!`)'
_LINE_COMMENT = r'^ {0,3}(?P<line_comment><!--.*?(?:-->|\Z))(?P<rest>[^\n]*)'
_COMMENT = r'(?P<comment><!--(?:(?!\n[ \t]*\n).)*?-->)'
_PART = re.compile('|'.join((_FENCE, _LINE_COMMENT, _COMMENT, _CODE)), re.M | re.S)
_HEADING = re.compile(r'^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*$', re.M)
# An address without <> may hold parentheses in pairs, also in each other; a backslash makes one a plain character.
_PLAIN = r'[^()\s\\]|\\\S'
_PAIRS = _PLAIN
for _depth in range(8):
    _PAIRS = rf'{_PLAIN}|\((?:{_PAIRS})*\)'
_ADDRESS = rf"""\(\s*(?:<(?P<quoted>[^>\n]*)>|(?P<plain>(?:{_PAIRS})*))(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)"""
_IMAGE = re.compile(rf'(?<!\\)!\[(?P<alt>(?:\\.|[^][\\])*)\]{_ADDRESS}')
_LINK = re.compile(r'(?<![!\\])\[(?P<label>(?:!\[[^][]*\]' + re.sub(r'\?P<\w+>', '?:', _ADDRESS)
                   + rf'|\[[^][]*\](?!\()|\\.|[^][\\])*)\]{_ADDRESS}')

# The words of a command as they are written: 'text', "text", a character after a backslash, and all else.
_PIECE = r''''[^']*'|"(?:\\.|[^"\\])*"|\\.|[^\s'"\\;|&]+'''
_POWERSHELL_PIECE = r''''[^']*'|"[^"`]*"|[^\s'"`;|&]+'''


def read(name, root=None):
    return ((root or ROOT) / name).read_text(encoding='utf-8')


def _parts_of(text, comment=None, fence=None, inline=None):
    """*text* with each comment, fence or code in backticks replaced by what the function for it returns."""
    def replace(match):
        if match.group('mark'):
            return fence(match) if fence else match.group()
        if match.group('ticks'):
            return inline(match) if inline else match.group()
        return comment(match) if comment else match.group()
    return _PART.sub(replace, text)


def visible(text):
    """*text* without HTML comments.

    GitHub shows what follows a comment that starts a line, on its last line, but not
    as Markdown: its words stay here, and its links and code do not.
    """
    def words(match):
        return ' ' if match.group('comment') else re.sub(r'<!--.*?-->|[][`]', ' ', match.group('rest'))
    return _parts_of(text, comment=words)


def blocks(text):
    """[(the visible text between the block before it and this one, language, code)] of the visible fenced blocks."""
    shown, found, end = visible(text), [], 0
    for match in _PART.finditer(shown):
        if match.group('mark'):
            found.append((shown[end:match.start()], match.group('language').lower(), match.group('code')))
            end = match.end()
    return found


def fences(text):
    """[(language, code)] of the visible fenced blocks."""
    return [(language, code) for _before, language, code in blocks(text)]


def inline_code(text):
    """The visible pieces of code in backticks, each on one line."""
    return [' '.join(match.group('inline').split())
            for match in _PART.finditer(visible(text)) if match.group('ticks')]


def prose(text):
    """The visible text without code, where a link is not a link."""
    return _parts_of(visible(text), fence=lambda match: '\n', inline=lambda match: ' ')


def outline(text):
    """(visible text, [(level, title, start, end)] of its headings); a heading in a fence is none."""
    shown = visible(text)
    masked = _parts_of(shown, fence=lambda match: re.sub(r'[^\n]', ' ', match.group()))
    found = [(len(match.group(1)), match.group(2), match.start(), match.end()) for match in _HEADING.finditer(masked)]
    return shown, found


def parts(text, level):
    """[(title, text)] of the visible sections of one level, each up to the next heading of that level or above.

    The first has the title None and is what comes before all of them, with any heading above that level.
    """
    shown, headings = outline(text)
    marks = [heading for heading in headings if heading[0] <= level]
    ends = [heading[2] for heading in marks] + [len(shown)]
    first = [start for depth, _title, start, _end in marks if depth == level] or [len(shown)]
    found = [(title, shown[end:ends[index + 1]])
             for index, (depth, title, _start, end) in enumerate(marks) if depth == level]
    return [(None, shown[:first[0]]), *found]


def sections(text):
    """{anchor: text of the section} as GitHub names the headings, with the ids of <a> elements.

    A section ends at the next heading of its own level or of a higher one.
    """
    shown, headings = outline(text)
    found, seen = {}, {}
    for index, (level, title, _start, end) in enumerate(headings):
        after = [start for other, _title, start, _end in headings[index + 1:] if other <= level]
        body = shown[end:after[0] if after else len(shown)]
        for anchor in anchors(title):  # a browser goes to the first place of that name
            found.setdefault(anchor, body)
        plain = _LINK.sub(lambda match: match.group('label'), re.sub(r'<[^>]+>', '', title))
        slug = re.sub(r'[^\w\- ]', '', plain.lower()).strip().replace(' ', '-')
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        found.setdefault(f'{slug}-{count}' if count else slug, body)
    return found


def leaves(text):
    """The visible text cut at every heading."""
    shown, headings = outline(text)
    cuts = [0, *(start for _level, _title, start, _end in headings), len(shown)]
    return [shown[start:end] for start, end in zip(cuts, cuts[1:])]


def paragraphs(text):
    """The visible paragraphs, list items and headings without fenced code, each on one line."""
    shown = _parts_of(visible(text), fence=lambda match: '\n\n')
    shown = re.sub(_HEADING.pattern, r'\n\g<0>\n', shown, flags=re.M)
    blocks = re.split(r'\n[ \t]*\n|\n(?= *(?:[-*+]|\d+[.)]) )', shown)
    return [' '.join(block.split()) for block in blocks if block.strip()]


def source_versions(text):
    """The versions that a reader sees after "Source version"; tags and Markdown signs do not count."""
    shown = re.sub(r'<[^>]*>', '', ' '.join(paragraphs(text)))
    return [version.rstrip('.') for version in re.findall(r'\bsource version\b[\W_]*v?(\d[\w.+-]*)', shown, re.I)]


class Step(NamedTuple):
    """One command of a block: its arguments, the same as they are written, and the operator that follows it."""
    words: list
    written: list
    after: str


def steps(language, code):
    """The commands of a block for Bash or PowerShell, in their order. Nothing here gives them to a shell.

    A block without a language can also hold output, so a line of it that is no command is left out.
    """
    powershell, found = language in POWERSHELL, []
    piece = _POWERSHELL_PIECE if powershell else _PIECE
    token = re.compile(rf'(?P<comment>#.*)|(?P<word>(?:{piece})+)|(?P<operator>[;|&]+)|\S')
    for line in code.replace('`\n' if powershell else '\\\n', ' ').splitlines():
        cut, written = [], []
        for match in token.finditer(line):
            if match.group('word'):
                written.append(match.group())
            elif match.group('operator'):
                cut.append((written, match.group()))
                written = []
            elif not match.group('comment'):  # a quotation mark without its other half
                if language:
                    raise ValueError(f'this line cannot be read as commands: {line}')
                cut, written = [], []
                break
        for some, after in [*cut, (written, '')]:
            if some:
                words = [re.sub(r"""'([^']*)'|"([^"]*)\"""", r'\1\2', word) if powershell else shlex.split(word)[0]
                         for word in some]
                found.append(Step(words, some, after))
    return found


def commands(text):
    """The commands of the visible shell blocks, each as a list of arguments. `a && b` is two commands."""
    return [step.words for language, code in fences(text) if language in SHELL for step in steps(language, code)]


def expand(written, home, powershell=False):
    """What a program gets for a word of a command: a list, as a space in *home* can make several of one.

    Only the home directory is followed: ~/ in Bash where it is not quoted, and $HOME where it
    is not in single quotes. PowerShell does not follow ~ for a program and divides nothing.
    """
    divided = home if powershell or re.match(r'\w+=', written) else home.replace(' ', '\0')
    value = ''
    for piece in re.findall(_POWERSHELL_PIECE if powershell else _PIECE, written):
        if piece[0] == "'":
            value += piece[1:-1]
        elif piece[0] == '\\' and not powershell:
            value += piece[1]
        else:
            quoted = piece[0] == '"'
            if not quoted and not powershell and re.fullmatch(r'(?:\w+=)?', value):
                piece = re.sub(r'^((?:\w+=)?)~(?=/|$)', lambda match: match.group(1) + home, piece)
            value += re.sub((r'' if powershell else r'(?<!\\)') + r'\$(?:HOME\b|\{HOME\})',
                            lambda _match: home if quoted else divided, piece[1:-1] if quoted else piece)
    return value.split('\0')


def _words(text):
    """The visible text, with the words of code in backticks but nothing in them that could be a link or an element."""
    return _parts_of(visible(text), fence=lambda match: '\n',
                     inline=lambda match: re.sub(r'[][()<>!&\\]', '_', ' '.join(match.group('inline').split())))


class _Elements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found, self.labels, self.link = [], [], None

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, dict(attrs)))
        self.labels.append('')
        if tag == 'a':
            self.link = len(self.found) - 1
        elif tag == 'img':
            self.handle_data(dict(attrs).get('alt') or '')

    def handle_data(self, data):
        if self.link is not None:
            self.labels[self.link] += data

    def handle_endtag(self, tag):
        if tag == 'a':
            self.link = None


def _parsed(text):
    parser = _Elements()
    parser.feed(text.replace('<!--', '&lt;!--'))  # a comment that is still here is shown as text
    parser.close()
    return parser


def elements(text):
    """[(tag, attributes)] of the visible HTML elements."""
    return _parsed(_words(text)).found


def anchors(text):
    """The names that <a> elements give to places in *text*."""
    return [attributes[key] for tag, attributes in elements(text) if tag == 'a'
            for key in ('id', 'name') if attributes.get(key)]


def _address(match):
    quoted, plain = match.group('quoted', 'plain')
    return re.sub(r'\\([!-/:-@[-`{-~])', r'\1', plain) if quoted is None else quoted


def _label(text):
    """What a reader sees of the label of a link: the text of its pictures, and nothing of its elements."""
    text = _IMAGE.sub(lambda image: image.group('alt'), text)
    text = re.sub(r'<img\b[^>]*?\balt="([^"]*)"[^>]*>', r'\1', text)
    return html.unescape(re.sub(r'</?\w[^>]*>', '', text))


def links(text):
    """[(label, target)] of the visible links. The label of a linked picture is the text of the picture."""
    shown = _words(text)
    parsed = _parsed(shown)
    return ([(_label(match.group('label')), _address(match)) for match in _LINK.finditer(shown)]
            + [(label, attributes['href']) for (_tag, attributes), label in zip(parsed.found, parsed.labels)
               if attributes.get('href') is not None])


def unread_links(text):
    """What looks like a link or a picture and is not read as one, such as one with half a pair of parentheses.

    GitHub makes a link of a label with brackets in brackets. links() does not, so it is reported here.
    """
    rest = _LINK.sub(' ', _IMAGE.sub(' ', _words(text)))
    return re.findall(r'(?<!\\)\[(?:\\.|\[(?:\[[^][]*\]|[^][])*\]|[^][\\])*\]\([^\n]*', rest)


def needs(found, what):
    """Skip a trial edit of a document that no longer has the text to change: its wording is free.

    The check of the document itself does not depend on this.
    """
    if not found:
        pytest.skip(f'the document does not say this any more: {what}')


def linked_files(text, whole=False):
    """The files of the repository that the links of a document in its root lead to. A link without a label is none.

    whole: only the links to a file as such, not those to one of its sections.
    """
    paths = [unquote(re.split('[?#]', target)[0]) for label, target in links(text)
             if any(sign.isprintable() and not sign.isspace() for sign in label) and not (whole and '#' in target)]
    return {posixpath.normpath(path.lstrip('/')) for path in paths if path}


def pictures(text):
    """[(text alternative or None, [addresses])] of the visible pictures, also in links.

    A <source> has no alternative of its own: it is given with None and is not a picture for a reader.
    """
    found = [(match.group('alt'), [_address(match)]) for match in _IMAGE.finditer(_words(text))]
    for tag, attributes in elements(text):
        if tag in ('img', 'source'):
            several = [part.split()[0] for part in (attributes.get('srcset') or '').split(',') if part.strip()]
            one = [attributes['src'] or ''] if 'src' in attributes else []
            found.append((attributes.get('alt') or '' if tag == 'img' else None, one + several))
    return found
