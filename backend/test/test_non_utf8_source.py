"""A source file that is not valid UTF-8 (for example Latin-1) must still yield
components. The language parsers decode the file strictly, so the wrapper hands
them a same-length, valid-UTF-8 copy instead of letting one stray byte drop the
whole file.
"""

import pytest

from src.core import tree_sitter_wrapper as tsw
from src.core.tree_sitter_wrapper import TreeSitterWrapper

# language -> (file name, source with a Latin-1 e-acute in a comment, expected name)
CASES = {
    "python": ("m.py", "# caf\xe9\ndef pay(x):\n    return x\n", "pay"),
    "java": ("A.java", "// caf\xe9\npublic class A {\n    public void run() {}\n}\n", "run"),
    "go": ("m.go", "package m\n// caf\xe9\nfunc Pay() {}\n", "Pay"),
    "javascript": ("m.js", "// caf\xe9\nfunction pay() {}\n", "pay"),
    "typescript": ("m.ts", "// caf\xe9\nfunction pay(): void {}\n", "pay"),
    "rust": ("m.rs", "// caf\xe9\nfn pay() {}\n", "pay"),
    "csharp": ("A.cs", "// caf\xe9\nclass A { void Run() {} }\n", "Run"),
    "kotlin": ("A.kt", "// caf\xe9\nfun pay() {}\n", "pay"),
    "php": ("a.php", "<?php\n// caf\xe9\nfunction pay() {}\n", "pay"),
    "terraform": ("main.tf", '# caf\xe9\nresource "aws_s3_bucket" "b" {\n}\n', "b"),
}


@pytest.fixture(scope="module")
def wrapper():
    return TreeSitterWrapper()


def _parse(wrapper, tmp_path, language, name, text):
    if language not in wrapper.parsers:
        pytest.skip(f"{language} grammar not available")
    path = tmp_path / name
    path.write_bytes(text.encode("latin-1"))
    return wrapper.parse_file(path, language)


@pytest.mark.parametrize("language", sorted(CASES))
def test_latin1_comment_does_not_drop_components(wrapper, tmp_path, language):
    name, text, expected = CASES[language]
    result = _parse(wrapper, tmp_path, language, name, text)

    assert result.parse_errors == []
    assert result.components
    assert any(expected in c.name for c in result.components)


def test_names_after_invalid_byte_on_same_line_are_intact(wrapper, tmp_path):
    # The invalid byte shares a line with the declaration, so a shifted byte
    # offset would show up as a truncated or displaced name.
    text = "/* caf\xe9 */ class First { void second() {} }\n"
    result = _parse(wrapper, tmp_path, "java", "B.java", text)

    names = {c.name.split(".")[-1] for c in result.components}
    assert {"First", "second"} <= names
    assert result.metadata["source_size"] == len(text)


def test_invalid_byte_inside_identifier_keeps_the_component(wrapper, tmp_path):
    result = _parse(wrapper, tmp_path, "python", "n.py", "def caf\xe9():\n    return 1\n")

    assert result.parse_errors == []
    assert [c.name.split(".")[-1] for c in result.components] == ["caf_"]


def test_valid_utf8_is_returned_unchanged():
    source = "# café 中文\ndef pay(): pass\n".encode("utf-8")
    assert tsw._ensure_valid_utf8(source) is source


@pytest.mark.parametrize(
    "raw",
    [b"a\xe9b", b"\xff\xfe", b"ok\xe2\x82", b"\xc3(\xa0\xa1", b"x\x80\x80\x80y"],
)
def test_repair_preserves_length_and_yields_valid_utf8(raw):
    fixed = tsw._ensure_valid_utf8(raw)

    assert len(fixed) == len(raw)
    fixed.decode("utf-8")
