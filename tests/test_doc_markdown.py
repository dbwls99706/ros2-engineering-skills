"""tests/doc_markdown.py reads a document as GitHub shows it.

What is expected here was compared with cmark-gfm, the parser that GitHub publishes.
"""
import pytest

from tests.doc_markdown import (blocks, commands, elements, expand, fences, inline_code, leaves, linked_files, links,
                                outline, paragraphs, parts, pictures, prose, sections, steps, unread_links)


def shown(text):
    """The words and links of the text without code, the headings, and the fenced code."""
    return (' '.join(prose(text).split()), [target for _label, target in links(text)],
            [title for _level, title, _start, _end in outline(text)[1]], [code for _language, code in fences(text)])


@pytest.mark.parametrize('text,expected', [
    ('Run <!-- one --> this <!-- two --> now.', ('Run this now.', [], [], [])),
    ('Run <!-- one\ntwo\nthree --> this now.', ('Run this now.', [], [], [])),
    # A comment in a paragraph ends with it: this one is none, and all of it is shown.
    ('Run <!-- one\n\n[a](b)\n\n--> this.', ('Run <!-- one [a](b) --> this.', ['b'], [], [])),
    ('Before <!-- text\n[c](d)', ('Before <!-- text [c](d)', ['d'], [], [])),
    # At the start of a line it hides everything up to its end, and its last line is no Markdown.
    ('Before.\n<!--\n## Hidden\n\n[a](b)\n-->\nAfter [c](d).', ('Before. After [c](d).', ['d'], [], [])),
    ('<!-- a --> middle <!-- b --> [end](d) `x`', ('middle end (d) x', [], [], [])),
    ('Before.\n\n<!--\n## Hidden\n\nText', ('Before.', [], [], [])),
    # Code shows a comment.
    ('Use `<!--` and `-->` here [c](d).', ('Use and here [c](d).', ['d'], [], [])),
    ('Use `a <!-- b` c --> d.', ('Use c --> d.', [], [], [])),
    ('``a ` <!-- b`` [c](d)', ('[c](d)', ['d'], [], [])),
    ('Use <!-- ` --> x `y`.', ('Use x .', [], [], [])),
    ('```\n<!--\n```\n## Yes\n\n-->', ('## Yes -->', [], ['Yes'], ['<!--\n'])),
    # Fences: what is in them is no heading and no link.
    ('~~~\n## no\n[a](b)\n<!--\n~~~\n## Yes', ('## Yes', [], ['Yes'], ['## no\n[a](b)\n<!--\n'])),
    ('````md\n```\n## no\n```\n````\n## Yes', ('## Yes', [], ['Yes'], ['```\n## no\n```\n'])),
    ('```bash\necho 1\n`````\n[c](d)', ('[c](d)', ['d'], [], ['echo 1\n'])),
    ('   ```\n   ## no\n   ```\n## Yes', ('## Yes', [], ['Yes'], ['   ## no\n'])),
    ('```\n## no', ('', [], [], ['## no'])),
    ('<!--\n```bash\necho\n```\n-->\n## Yes', ('## Yes', [], ['Yes'], [])),
    ('## Title ##\n#No\n   ### Three <!-- 3 -->', ('## Title ## #No ### Three', [], ['Title', 'Three'], [])),
])
def test_a_document_is_read_as_it_is_shown(text, expected):
    assert shown(text) == expected


def test_a_linked_picture_is_a_picture_and_a_link():
    badge = '[![License](https://img.example/a-b.svg?style=flat)](LICENSE)'
    assert links(badge) == [('License', 'LICENSE')]
    assert pictures(badge) == [('License', ['https://img.example/a-b.svg?style=flat'])]
    text = f'[a](b.md#c "title") ![ ](d.png) {badge} [e [f]](<g h.md>) [i](j_(k).md)'
    assert [target for _label, target in links(text)] == ['b.md#c', 'LICENSE', 'g h.md', 'j_(k).md']
    assert pictures(text) == [(' ', ['d.png']), ('License', ['https://img.example/a-b.svg?style=flat'])]
    assert not links(f'`{badge}`') and not pictures(f'<!-- {badge} -->') and not links(f'```\n{badge}\n```\n')


@pytest.mark.parametrize('text,targets,images', [
    ('[a](b_(c(d)).md) [a](b(c)(d).md) ![a](b(c(d)).svg)', ['b_(c(d)).md', 'b(c)(d).md'], ['b(c(d)).svg']),
    ('[a](http://e.org/a_(b(c(d)))) [a](b\\(c.md) [a](b\\)c.md)', ['http://e.org/a_(b(c(d)))', 'b(c.md', 'b)c.md'], []),
    ('[![a](b(c(d)).svg)](e.md) [a\\]b](c.md) [a](b.md (c))', ['e.md', 'c.md', 'b.md'], ['b(c(d)).svg']),
    ('[a](b)c) \\[a](b.md) `[a](b(c(d)).md)` [a]\\(b)', ['b'], []),
])
def test_an_address_can_hold_parentheses(text, targets, images):
    assert [target for _label, target in links(text)] == targets
    assert [address for _words, addresses in pictures(text) for address in addresses] == images
    assert not unread_links(text)


@pytest.mark.parametrize('text', ['[a](b(c.md)', '![a](b(c.svg)', '[a](b c.md)', '[a [b](c.md) d](e.md)',
                                  '[a [b [c]] d](e.md)'])
def test_a_link_that_is_not_read_is_reported(text):
    assert len(unread_links(f'{text} and more.\n\n`[a](b(c)`')) == 1


@pytest.mark.parametrize('label,shown', [
    ('', False), (' ', False), ('&nbsp;', False), ('<!-- a -->', False), ('<b> </b>', False), ('![](a.svg)', False),
    ('a', True), ('**a**', True), ('`a`', True), ('`[]`', True), ('![a](b.svg)', True), ('<img src="b" alt="a">', True),
])
def test_a_file_is_linked_only_where_the_link_can_be_seen(label, shown):
    assert linked_files(f'[{label}](docs/a.md "title")') == ({'docs/a.md'} if shown else set())
    if '](' not in label:
        assert linked_files(f'<a href="docs/a.md">{label}</a>') == ({'docs/a.md'} if shown else set())


def test_html_elements_are_read_with_their_addresses():
    text = '''<picture>
  <source media="(min-width: 1012px)" srcset="wide.svg 1x, wider.svg 2x">
  <img src="narrow.svg" alt="A figure">
</picture>
<!-- <img src="hidden.svg"> -->
See `<img src="code.svg">` <img src="plain.svg"> <a href="x.md">x</a>'''
    assert pictures(text)[:2] == [(None, ['wide.svg', 'wider.svg']), ('A figure', ['narrow.svg'])]
    assert pictures(text)[2:] == [('', ['plain.svg'])]
    assert links(text) == [('x', 'x.md')]
    assert [tag for tag, _attributes in elements(text)] == ['picture', 'source', 'img', 'img', 'a']
    # A comment that is not closed in its paragraph is shown as text and hides nothing.
    assert pictures('Before <!-- text.\n\n<img src="a.svg">') == [('', ['a.svg'])]


def test_sections_have_the_names_that_github_gives_them():
    text = '''# <img src="a.svg" alt="Logo">Name

Top

## <a id="old"></a>What's `in` it?

One

### Same

```
## Not this
```

## Same

<!--
## Hidden
-->

Two
'''
    found = sections(text)
    assert list(found) == ['name', 'old', 'whats-in-it', 'same', 'same-1']
    assert found['old'] == found['whats-in-it'] and '## Not this' in found['same'] and 'Two' in found['same-1']
    assert [title for title, _body in parts(text, 2)] == [None, '<a id="old"></a>What\'s `in` it?', 'Same']
    assert 'Top' in parts(text, 2)[0][1] and 'Hidden' not in ''.join(found.values())


def test_commands_come_from_visible_shell_blocks():
    text = '''```bash
one 'a b'  # comment
two \\
  --long && three; four | five
```

<!--
```bash
hidden
```
-->

```text
output
```

```
six a=b
```
'''
    assert commands(text) == [['one', 'a b'], ['two', '--long'], ['three'], ['four'], ['five'], ['six', 'a=b']]
    assert inline_code('Run `a\n b` <!-- `c` --> `` d ` ``.') == ['a b', 'd `']
    assert commands("```\n<!-- It isn't shown. -->\none two\n```\n") == [['one', 'two']]
    with pytest.raises(ValueError):
        commands("```bash\necho it isn't closed\n```\n")


def test_the_steps_of_a_block_keep_their_order_and_quotation_marks():
    code = 'one "a | b" && two \'c # d\' || three  # not; this\nfour \\\n  "$HOME/e f"; five \\&\n'
    assert [(step.words, step.after) for step in steps('bash', code)] == [
        (['one', 'a | b'], '&&'), (['two', 'c # d'], '||'), (['three'], ''), (['four', '$HOME/e f'], ';'),
        (['five', '&'], '')]
    assert [step.written[-1] for step in steps('bash', code)] == ['"a | b"', "'c # d'", 'three', '"$HOME/e f"', '\\&']
    assert steps('powershell', '& $HOME\\a.ps1 "c d" `\n  e\n$env:X = \'a;b\'') == [
        (['$HOME\\a.ps1', 'c d', 'e'], ['$HOME\\a.ps1', '"c d"', 'e'], ''),
        (['$env:X', '=', 'a;b'], ['$env:X', '=', "'a;b'"], '')]
    for language in ('bash', 'powershell'):
        with pytest.raises(ValueError):
            steps(language, "echo 'a")


@pytest.mark.parametrize('written,bash,powershell', [
    ('~/a', ['/h u/a'], ['~/a']), ('"~/a"', ['~/a'], ['~/a']), ("'~/a'", ['~/a'], ['~/a']),
    ('X=~/a', ['X=/h u/a'], ['X=~/a']), ('$HOME/a', ['/h', 'u/a'], ['/h u/a']),
    ('--x=~/a', ['--x=~/a'], ['--x=~/a']), ('a~/b', ['a~/b'], ['a~/b']), ('~', ['/h u'], ['~']),
    ('"$HOME/a b"', ['/h u/a b'], ['/h u/a b']), ('"${HOME}"/a', ['/h u/a'], ['/h u/a']),
    ("'$HOME/a'", ['$HOME/a'], ['$HOME/a']), ('$HOMES', ['$HOMES'], ['$HOMES']), ('"\\$HOME"', ['\\$HOME'], ['\\/h u']),
])
def test_the_home_directory_is_found_as_the_shell_finds_it(written, bash, powershell):
    assert expand(written, '/h u') == bash
    assert expand(written, '/h u', powershell=True) == powershell


def test_a_block_comes_with_the_text_before_it_and_a_heading_starts_a_part():
    text = '# A\nOne\n~~~bash\n# two\n~~~\nthree <!-- x -->\n```\nfour\n```\n## B\nfive\n'
    assert [(before.split(), language, code) for before, language, code in blocks(text)] == [
        (['#', 'A', 'One'], 'bash', '# two\n'), (['three'], '', 'four\n')]
    assert [part.split()[:2] for part in leaves(text)] == [[], ['#', 'A'], ['##', 'B']]


def test_paragraphs_and_list_items_are_separate():
    text = 'One\ntwo.\n- three\n  four\n- five `six`\n\n## Seven\nEight\n\n```\nnine\n```\nTen <!-- eleven -->.\n'
    assert paragraphs(text) == ['One two.', '- three four', '- five `six`', '## Seven', 'Eight', 'Ten .']
