"""Literal module specifiers in JavaScript, TypeScript, and SFC script blocks."""

from __future__ import annotations

import re
from bisect import bisect_right
from html import unescape

from roam.parser_pack import DownloadError, LanguageNotFoundError, get_parser


class JsImportSyntaxUnavailable(RuntimeError):
    """The verifier could not inspect the source syntax."""

    def __init__(self, message, records=()):
        super().__init__(message)
        self.records = list(records)


_SCRIPT_GRAMMARS = {b"js": "javascript", b"jsx": "javascript", b"ts": "typescript", b"tsx": "tsx"}
_LEADING_SCRIPT = re.compile(rb'<script(?: setup)?(?: lang="(js|jsx|ts|tsx)")?>')


def script_regions_with_offsets(source: bytes, language: str):
    """Yield content, grammar, zero-based row and half-open byte span.

    For external or unsupported scripts the span identifies the opening
    tag. Only actual inline scripts have source bytes to copy into a mask.
    """
    if language not in {"vue", "svelte"}:
        yield source, {"jsx": "javascript"}.get(language, language), 0, 0, len(source)
        return
    # A single simple script at byte zero cannot be inside a comment,
    # template or attribute. Leave all other tags and block combinations
    # to the structural parser, including quoted '>' in generic constraints.
    leading = _LEADING_SCRIPT.match(source)
    if leading:
        start = leading.end()
        folded = source.lower()
        end = folded.find(b"</script", start)
        if end >= 0 and folded.startswith(b"</script>", end) and folded.find(b"<script", start) == -1:
            yield source[start:end], _SCRIPT_GRAMMARS[leading.group(1) or b"js"], 0, start, end
            return
    # Only direct script elements execute as SFC modules. An apparent script
    # in an HTML comment, template attribute, or CSS string is not a module.
    document = get_parser("html").parse(source)
    for element in document.root_node.named_children:
        if element.type != "script_element":
            continue
        tag = next((child for child in element.named_children if child.type == "start_tag"), None)
        body = next((child for child in element.named_children if child.type == "raw_text"), None)
        if tag is None:
            continue
        attributes = {}
        for attr in tag.named_children:
            if attr.type == "attribute" and len(attr.named_children) >= 2:
                key, value = attr.named_children[:2]
                attributes[key.text.lower()] = value.text.strip(b"'\"")
        lang = attributes.get(b"lang", b"js").lower()
        grammar = _SCRIPT_GRAMMARS.get(lang)
        script_type = attributes.get(b"type", b"").lower()
        if script_type not in (b"", b"module", b"text/javascript", b"application/javascript"):
            continue
        if attributes.get(b"src"):
            yield attributes[b"src"], "external", tag.start_point.row, tag.start_byte, tag.end_byte
        elif body is not None and grammar is None:
            yield lang, "unsupported", tag.start_point.row, tag.start_byte, tag.end_byte
        elif body is not None:
            yield body.text, grammar, body.start_point.row, body.start_byte, body.end_byte


def _script_regions(source, language):
    for content, grammar, row, _, _ in script_regions_with_offsets(source, language):
        yield content, grammar, row


_BLANK_MARKUP = bytes(b if b in (10, 13) else 32 for b in range(256))


def component_script_source(source: bytes, *, skipped: list[bytes] | None = None) -> tuple[bytes, str]:
    """Mask markup byte-for-byte, retaining original CR/LF and script offsets.

    The index and historical readers need one tree per component. Use the
    richest declared grammar for mixed blocks. Module checks parse each
    block separately and can also inspect external script paths. Only callers
    that report skipped languages may request a partial component.
    """
    masked = bytearray(source.translate(_BLANK_MARKUP))
    language = "javascript"
    for body, grammar, _, start, end in script_regions_with_offsets(source, "vue"):
        if grammar == "external":
            continue
        if grammar == "unsupported":
            if skipped is not None:
                skipped.append(body)
                continue
            raise ValueError(f"Unsupported component script language {body!r}")
        if grammar == "tsx" or (grammar == "typescript" and language == "javascript"):
            language = grammar
        masked[start:end] = body
    if skipped and not masked.strip():
        raise ValueError(f"Unsupported component script language {skipped[0]!r}")
    return bytes(masked), language


def _declaration_specifier(node):
    spec = node.child_by_field_name("source")
    if spec is None:
        # TypeScript's import name = require("module") has its own grammar node.
        clause = next((child for child in node.named_children if child.type == "import_require_clause"), None)
        return next((child for child in clause.named_children if child.type == "string"), None) if clause else None
    return spec


def literal_module_call(node):
    func = node.child_by_field_name("function")
    if func is None or (func.type != "import" and (func.type != "identifier" or func.text != b"require")):
        return None, None
    args = node.child_by_field_name("arguments")
    if args is None:
        return None, None
    first = next((child for child in args.named_children if child.type != "comment"), None)
    if first is None or first.type not in ("string", "template_string"):
        return None, None
    if first.type == "template_string" and any(c.type == "template_substitution" for c in first.named_children):
        return None, None
    return first, "dynamic_import" if func.type == "import" else "require"


_ESCAPE = re.compile(r"\\(?:u\{([0-9a-fA-F]{1,6})\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|\r\n|[\s\S])")
_ESCAPE_VALUES = {
    "0": "\0",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "\n": "",
    "\r": "",
    "\r\n": "",
    "\u2028": "",
    "\u2029": "",
}


def _literal_value(raw):
    if "\\" not in raw:
        return raw

    def decode(match):
        if match.lastindex:
            number = int(match[match.lastindex], 16)
            return chr(number) if number <= 0x10FFFF else match[0]
        char = match[0][1:]
        return _ESCAPE_VALUES.get(char, char)

    return _ESCAPE.sub(decode, raw)


_RECOVERY_KEYWORD = re.compile(r"(?<![\w$.])\b(?:import|require)\b")
_MODULE_KEYWORD = re.compile(rb"\b(?:import|export|require)\b")
_RECOVERY_CALL = re.compile(r"""(?:import|require)\s*\(\s*(['"])([^'"\n]+)\1\s*\)""")
_RECOVERY_DECL = re.compile(r"""import\s+(?:\{[^{};]*\}|[\w$]+)\s+from\s*(['"])([^'"\n]+)\1""")


def _recover_imports(source, tree, line_offset):
    """The TS grammar can lose later declarations after a generic import-type argument.

    Keep the already supported simple forms in recovered code, while excluding
    string, comment and regex text. Member calls never denote a module import.
    """
    from roam.catalog.js_idioms import _strip_js_strings_and_comments

    text = source.decode("utf-8", errors="replace")
    code = _strip_js_strings_and_comments(text)
    starts = [0, *(match.end() for match in re.finditer("\n", text))]
    byte_starts = [0, *(match.end() for match in re.finditer(b"\n", source))]
    for word in _RECOVERY_KEYWORD.finditer(code):
        pos = word.start()
        prev = pos - 1
        while prev >= 0 and code[prev].isspace():
            prev -= 1
        if prev >= 0 and code[prev] == ".":
            continue
        call = _RECOVERY_CALL.match(text, pos)
        match = call or _RECOVERY_DECL.match(text, pos)
        if not match:
            continue
        line = bisect_right(starts, pos) - 1
        col = len(text[starts[line] : pos].encode("utf-8"))
        leaf = tree.root_node.descendant_for_point_range((line, col), (line, col + 1))
        if leaf is None or leaf.type not in ("import", "identifier", "require"):
            continue
        form = "dynamic_import" if call and word.group() == "import" else word.group()
        spec_pos = match.start(1)
        spec_line = bisect_right(starts, spec_pos) - 1
        spec_col = len(text[starts[spec_line] : spec_pos].encode("utf-8"))
        begin = byte_starts[line] + col
        span = begin, begin + len(match[0].encode("utf-8"))
        yield line + line_offset + 1, match[2], form, (spec_line + line_offset + 1, spec_col), span


def _module_nodes(content, root):
    """Visit module declarations and calls in source order without walking every expression."""
    if root.has_error:
        # A recovered declaration can contain missing keywords or split tokens.
        pending = [root]
        while pending:
            node = pending.pop()
            if node.type in {"import_statement", "export_statement", "call_expression"}:
                yield node
            pending.extend(reversed(node.named_children))
        return
    for match in _MODULE_KEYWORD.finditer(content):
        start, end = match.span()
        token = root.descendant_for_byte_range(start, end)
        if token is None or token.start_byte != start or token.end_byte != end:
            continue
        # Some grammars wrap the anonymous import keyword in a named import
        # node with the same span. Quotes, comments and properties must never
        # manufacture a declaration or call.
        while token is not None and token.start_byte == start and token.end_byte == end:
            parent = token.parent
            if parent is not None and parent.type in {"import_statement", "export_statement", "call_expression"}:
                if parent.start_byte == start or (parent.type == "export_statement" and token.type == "export"):
                    yield parent
                break
            token = parent


def js_module_specifiers(
    source: str, language: str, *, spellings=None, module_uses=None, declaration_file=False, observe_tree=None
) -> list[tuple[int, str, str]]:
    """Return original (line, specifier, form) records; optionally annotate their module use."""
    found = {}
    incomplete = []

    def record(line, raw, form):
        name = _literal_value(raw)
        found[line, name, form] = None
        if spellings is not None and name != raw:
            spellings[line, name] = raw
        return line, name, form

    def annotate(key, use):
        if declaration_file and use not in {"explicit_type_only", "inline_type_only", "type_query"}:
            use = "declaration_only"
        if module_uses.get(key, use) != use:
            use = "declaration_only" if declaration_file else "unknown"
        module_uses[key] = use

    try:
        for content, grammar, offset in _script_regions(source.encode("utf-8"), language):
            if grammar == "external":
                key = offset + 1, unescape(content.decode("utf-8")), "import"
                found[key] = None
                if module_uses is not None:
                    annotate(key, "side_effect_import")
                continue
            if grammar == "unsupported":
                incomplete.append(f"unsupported script language {content.decode('utf-8')}")
                continue
            try:
                tree = get_parser(grammar).parse(content)
            except (DownloadError, LanguageNotFoundError, RuntimeError, LookupError, ValueError) as exc:
                incomplete.append(str(exc))
                continue
            located = set()
            sites = []
            for node in _module_nodes(content, tree.root_node):
                spec = None
                if node.type in ("import_statement", "export_statement"):
                    spec = _declaration_specifier(node)
                    form = "import" if node.type == "import_statement" else "export"
                    if any(c.type == "type" for c in node.children):
                        form += "_type"
                elif node.type == "call_expression":
                    spec, form = literal_module_call(node)
                if spec is not None:
                    key = record(node.start_point.row + offset + 1, spec.text[1:-1].decode("utf-8"), form)
                    if module_uses is not None:
                        sites.append((key, form, node, (node.start_byte, node.end_byte)))
                    located.add((spec.start_point.row + offset + 1, spec.start_point.column))
            if tree.root_node.has_error:
                for line, raw, form, location, span in _recover_imports(content, tree, offset):
                    if location not in located:
                        key = record(line, raw, form)
                        if module_uses is not None:
                            sites.append((key, form, None, span))
            if module_uses is not None or observe_tree is not None:
                from roam.languages.js_module_use import module_use_tree, region_module_uses

                root = module_use_tree(
                    content, grammar, tree, sites=sites if module_uses is not None else None
                ).root_node
                if observe_tree is not None and language not in {"vue", "svelte"}:
                    observe_tree(tree, root if tree.root_node.has_error else tree.root_node)
                if module_uses is not None:
                    for key, use in region_module_uses(content, grammar, language in {"vue", "svelte"}, root, sites):
                        annotate(key, use)
    except (DownloadError, LanguageNotFoundError, RuntimeError, LookupError, ValueError) as exc:
        incomplete.append(str(exc))
    records = sorted(found, key=lambda row: row[0])
    if incomplete:
        raise JsImportSyntaxUnavailable("; ".join(incomplete), records)
    return records
