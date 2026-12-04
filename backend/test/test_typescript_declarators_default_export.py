"""TypeScript parser: every declarator of a declaration and the default export are extracted.

Component ids and names carry a hash of the file path, so these tests strip it and compare
the bare name, type and line numbers instead of pinning literal ids.
"""

from pathlib import Path
from typing import List, Tuple

from src.core.tree_sitter_wrapper import TreeSitterWrapper

MULTI = (
    "const f = () => 1, g = () => 2;\nexport default function () { return 1; }\nconst after = 2;\n"
)


def _parse(tmp_path: Path, source: str, ext: str = "ts", language: str = "typescript"):
    path = tmp_path / f"module.{ext}"
    path.write_text(source)
    return TreeSitterWrapper().parse_file(path, language).components


def _summary(components) -> List[Tuple[str, str, int, int]]:
    """(bare name, type, first line, last line) for each component."""
    return [
        (c.name.split(".", 1)[-1], c.type.value, c.line_number, c.end_line_number)
        for c in components
    ]


def test_every_declarator_is_a_component(tmp_path):
    names = [row[0] for row in _summary(_parse(tmp_path, MULTI))]
    assert names == ["f", "g", "default", "after"]


def test_default_export_function_is_extracted(tmp_path):
    rows = _summary(_parse(tmp_path, MULTI))
    assert ("default", "function", 2, 2) in rows


def test_default_export_arrow_is_named_default(tmp_path):
    rows = _summary(_parse(tmp_path, "export default () => 1;\n"))
    assert rows == [("default", "function", 1, 1)]


def test_no_two_components_share_an_id(tmp_path):
    components = _parse(tmp_path, MULTI)
    ids = [c.id for c in components]
    assert len(ids) == len(set(ids))
    assert not any(c.name.endswith(".anonymous") for c in components)


def test_private_declarator_does_not_hide_its_siblings(tmp_path):
    rows = _summary(_parse(tmp_path, "const _hidden = 1, shown = 2;\n"))
    assert rows == [("shown", "constant", 1, 1)]


def test_same_source_gives_same_components_in_typescript_and_javascript(tmp_path):
    ts = _summary(_parse(tmp_path, MULTI))
    js = _summary(_parse(tmp_path, MULTI, ext="js", language="javascript"))
    assert ts == js


def test_ordinary_file_is_unchanged(tmp_path):
    source = (
        "interface Shape { area(): number }\n"
        "export class Box {\n"
        "  size = 1;\n"
        "  grow() { return this.size; }\n"
        "}\n"
        "export function build() { return new Box(); }\n"
        "export const LIMIT = 3;\n"
        "let counter = 0;\n"
    )
    rows = _summary(_parse(tmp_path, source))
    assert rows == [
        ("Shape", "interface", 1, 1),
        ("Box", "class", 2, 5),
        ("Box.grow", "method", 4, 4),
        ("build", "function", 6, 6),
        ("LIMIT", "constant", 7, 7),
        ("counter", "variable", 8, 8),
    ]


def test_single_arrow_declaration_is_one_function(tmp_path):
    rows = _summary(_parse(tmp_path, "export const run = async (n: number) => n + 1;\n"))
    assert rows == [("run", "function", 1, 1)]
