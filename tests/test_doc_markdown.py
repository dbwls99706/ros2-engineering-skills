"""tests/doc_markdown.py reads a document as GitHub shows it.

What is expected here was compared with cmark-gfm, the parser that GitHub publishes.
"""
import pytest

from tests.doc_markdown import (commands, elements, fences, inline_code, links, outline, paragraphs, parts, pictures,
                                prose, sections)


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


def test_html_elements_are_read_with_their_addresses():
    text = '''<picture>
  <source media="(min-width: 1012px)" srcset="wide.svg 1x, wider.svg 2x">
  <img src="narrow.svg" alt="A figure">
</picture>
<!-- <img src="hidden.svg"> -->
See `<img src="code.svg">` <img src="plain.svg"> <a href="x.md">x</a>'''
    assert pictures(text)[:2] == [(None, ['wide.svg', 'wider.svg']), ('A figure', ['narrow.svg'])]
    assert pictures(text)[2:] == [('', ['plain.svg'])]
    assert links(text) == [('', 'x.md')]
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


def test_paragraphs_and_list_items_are_separate():
    text = 'One\ntwo.\n- three\n  four\n- five `six`\n\n## Seven\nEight\n\n```\nnine\n```\nTen <!-- eleven -->.\n'
    assert paragraphs(text) == ['One two.', '- three four', '- five `six`', '## Seven', 'Eight', 'Ten .']
