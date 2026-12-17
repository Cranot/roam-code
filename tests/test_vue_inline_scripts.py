"""Regression coverage for script code sharing Vue SFC tag lines."""

import pytest

from roam.index.parser import _preprocess_vue


@pytest.mark.parametrize(
    "tag,language",
    [
        ('<script lang="ts">', "typescript"),
        ("<script>", "javascript"),
        ('<script setup lang="ts">', "typescript"),
    ],
)
@pytest.mark.parametrize("body", ["export default {}", "const value = compute();\nexport { value };"])
def test_script_body_on_tag_lines_is_preserved(tag, language, body):
    source = f"<template><div>outside</div></template>\n{tag}{body}</script>\n<style>outside</style>"

    processed, actual_language = _preprocess_vue(source.encode())
    text = processed.decode()

    assert text.split() == body.split()
    assert actual_language == language
    assert text.count("\n") == source.count("\n")
    # Retain source line numbers for downstream symbol locations.
    for line_number, line in enumerate(body.splitlines(), start=1):
        assert line in text.split("\n")[line_number]


def test_multiline_script_blocks_keep_both_bodies():
    source = (
        b"<template>outside</template>\n"
        b"<script>\nexport default {};\n</script>\n"
        b'<script setup lang="ts">\nconst value: number = 1;\n</script>\n'
        b"<style>outside</style>"
    )
    processed, language = _preprocess_vue(source)

    assert processed.split() == b"export default {}; const value: number = 1;".split()
    assert language == "typescript"
    assert processed.count(b"\n") == source.count(b"\n")
    assert b"export default {};" in processed.split(b"\n")[2]
    assert b"const value: number = 1;" in processed.split(b"\n")[5]


@pytest.mark.parametrize("ext", ["vue", "svelte"])
@pytest.mark.parametrize(
    "attrs,body,expected",
    [
        ('setup lang = "ts" generic="T extends Record<string, unknown>"', "const value: number = 1", "typescript"),
        ("lang='tsx'", "export function render() { return <span/> }", "tsx"),
        ("", "export function compute() { return 1 }", "javascript"),
    ],
)
def test_component_regions_agree_at_original_bytes(ext, attrs, body, expected, tmp_path):
    from roam.catalog.clones_rename_invariant import _parse_for_catalog_isolated_clone_scan
    from roam.commands.changed_files import parse_source_with_grammar
    from roam.index.parser import parse_file

    raw = (
        "<!-- <script>function commented() {}</script> -->\r\n"
        '<template><div title="α😀">π</div><script>void fake()</script></template>\r\n'
        '<script type="application/json">{"k":1}</script>'
        f"<script {attrs}>{body}</script>\r\n"
        '<style>.box{content:"<script>bogus()</script>"}</style>'
    ).encode()
    file = tmp_path / f"Widget.{ext}"
    file.write_bytes(raw)
    offset = raw.index(body.encode())
    for tree, source, lang in (parse_file(file), parse_source_with_grammar(raw, ext)):
        assert lang == expected
        assert source.strip() == body.encode()
        assert len(source) == len(raw) and source.count(b"\r\n") == 3
        assert source.index(body.encode()) == offset
        assert not tree.root_node.has_error
        node = tree.root_node.named_children[0]
        assert node.start_byte == offset
        assert raw[node.start_byte : node.end_byte] == body.encode()
    clone_tree, masked = _parse_for_catalog_isolated_clone_scan(file, ext)
    assert masked == source and not clone_tree.root_node.has_error


def test_component_mixed_blocks_do_not_parse_external_or_data_bodies():
    source = (
        b'<script src="./external.ts">function ignored(){}</script>\n'
        b'<script type="application/json">{"ghost":true}</script>\n'
        b"<script>export const root = 1</script>\n"
        b'<script setup lang="ts">const child: number = root</script>'
    )
    masked, language = _preprocess_vue(source)
    assert language == "typescript"
    assert masked.split() == b"export const root = 1 const child: number = root".split()
    assert masked.index(b"child") == source.index(b"child")


def test_common_component_header_skips_only_unambiguous_html_parse(monkeypatch):
    from roam.languages import js_imports

    calls = []
    real_parser = js_imports.get_parser

    def counted(grammar):
        calls.append(grammar)
        return real_parser(grammar)

    monkeypatch.setattr(js_imports, "get_parser", counted)
    source = b'<script setup lang="ts">const name = 1</script>\n<template>Test</template>'
    masked, lang = _preprocess_vue(source)
    assert masked.strip() == b"const name = 1" and lang == "typescript"
    assert calls == []
    # Prefix alone cannot rule out a second block, even with mixed case.
    together, lang = _preprocess_vue(source + b'\n<script lang="ts">export const count = 2</script>')
    assert together.split() == b"const name = 1 export const count = 2".split()
    assert calls == ["html"]
    # A noncanonical closing tag must not cause markup to become code.
    _preprocess_vue(source.replace(b"</script>", b"</script >"))
    assert calls == ["html", "html"]


def test_template_only_has_no_script_code():
    source = b"<template>\n<div>outside</div>\n</template>\n"
    processed, language = _preprocess_vue(source)

    assert not processed.strip()
    assert processed.count(b"\n") == source.count(b"\n")
    assert language == "javascript"


def test_partial_component_keeps_supported_script_offsets():
    from pathlib import Path

    from roam.index.parser import active_parse_issues, parse_file

    source = (
        b'<script lang="coffee">hidden = 1</script>\n'
        b'<script setup lang="ts">\nexport function visible() { return 1 }\n</script>\n'
    )
    issues = {}
    token = active_parse_issues.set(issues)
    try:
        tree, raw, grammar = parse_file(Path("Mixed.vue"), "vue", source=source)
        assert tree is not None and not tree.root_node.has_error
        assert grammar == "typescript" and len(raw) == len(source)
        assert raw.splitlines()[2] == source.splitlines()[2]
        assert b"hidden" not in raw
        assert "parse_error" in issues.values()
        unsupported = parse_file(Path("Skipped.vue"), "vue", source=source.splitlines()[0])
        assert unsupported == (None, None, None)
    finally:
        active_parse_issues.reset(token)
