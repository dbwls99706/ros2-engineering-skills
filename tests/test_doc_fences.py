"""Controls for the shared fence helpers."""

from tests.doc_fences import brace_body, clauses, fences, join_continuations, strip_cpp


def test_fences_report_language_and_first_body_line(tmp_path):
    (tmp_path / 'a.md').write_text('# t\n\n```cpp\nint x;\n```\n\n- item\n\n  ```bash\n  echo hi\n  ```\n')
    found = fences(references=tmp_path)
    assert [(f.lang, f.line, f.code) for f in found] == [('cpp', 4, 'int x;\n'), ('bash', 10, 'echo hi\n')]
    assert [f.where for f in fences('bash', references=tmp_path)] == ['a.md:10']


def test_strip_cpp_keeps_lines_and_blanks_comments_and_strings():
    code = 'a(); // x {\n/* {\n} */ b("}{");\n'
    stripped = strip_cpp(code)
    assert stripped.count('\n') == code.count('\n')
    assert '{' not in stripped and '}' not in stripped and 'b(' in stripped


def test_brace_body_matches_nested_lambdas():
    code = 'void f() { auto g = [&]() { return 1; }; }'
    open_, close = brace_body(code, 0)
    assert code[open_] == '{' and close == len(code) - 1
    assert brace_body('no braces', 0) is None


def test_continuations_and_clauses():
    assert join_continuations('ros2 bag record \\\n   -a\n') == 'ros2 bag record -a\n'
    assert clauses('It throws rclcpp: always; rclpy: depends') == [
        ('', 'It throws '), ('rclcpp', ' always; '), ('rclpy', ' depends')]


def test_every_reference_fence_closes():
    assert len(fences()) > 100
